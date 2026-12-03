from pathlib import Path
from typing import Any, Callable
import json
import os
import subprocess
import tempfile

IMAGE_MIME_TYPES = {
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".png": "image/png",
	".gif": "image/gif",
	".bmp": "image/bmp",
	".webp": "image/webp",
	".tif": "image/tiff",
	".tiff": "image/tiff",
}
IMAGE_EXTENSIONS = set(IMAGE_MIME_TYPES)


def build_image_preview(upload_id: int) -> dict[str, str]:
	return {"type": "image", "url": f"/api/uploads/{upload_id}/content"}


def build_image_analysis(locale: str) -> dict[str, str]:
	from i18n import translate

	return {
		"type": "image",
		"message": translate(locale, "analysis.image_pending"),
	}


def _run_document_ocr(document_bytes, extension, coo=False, red=False):
	workspace = Path(__file__).resolve().parent.parent
	python = workspace / ".venv-ocr" / "Scripts" / "python.exe"
	if not python.is_file():
		raise FileNotFoundError(
			"PaddleOCR environment is missing; recreate .venv-ocr"
		)
	with tempfile.TemporaryDirectory() as temp_dir:
		input_path = Path(temp_dir) / f"document{extension}"
		output_path = Path(temp_dir) / "result.json"
		input_path.write_bytes(document_bytes)
		command = [str(python), "-m", "docs_analysis.paddleocr_worker", str(input_path), str(output_path)]
		if coo:
			command.append("--coo")
		elif red:
			command.append("--red")
		result = subprocess.run(
			command,
			capture_output=True,
			timeout=900 if coo else 300,
			check=False,
			cwd=workspace,
			env={**os.environ, "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True"},
		)
		if result.returncode != 0 or not output_path.is_file():
			stderr = (result.stderr or b"").decode(
				"utf-8", errors="replace"
			).strip()
			raise RuntimeError(stderr or "PaddleOCR failed")
		parsed = json.loads(output_path.read_text(encoding="utf-8"))
	return parsed


def extract_document_ocr_text(document_bytes, extension):
	parsed = _run_document_ocr(document_bytes, extension)
	return str(parsed.get("text") or "")


def extract_coo_document(document_bytes, extension):
	return _run_document_ocr(document_bytes, extension, coo=True)


def extract_red_document_text(document_bytes, extension):
	parsed = _run_document_ocr(document_bytes, extension, red=True)
	lines = parsed.get("lines")
	if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
		raise ValueError("Invalid red text OCR result")
	return lines


def extract_image_text(image_bytes, extension):
	return extract_document_ocr_text(image_bytes, extension)


def analyze_image_shipping_document(filename, image_bytes, locale):
	from docs_analysis.pdf_analysis import analyze_shipping_document_text

	extension = Path(filename).suffix.lower()
	if extension not in IMAGE_MIME_TYPES:
		analysis = analyze_shipping_document_text("")
		analysis.update({
			"source": "image",
			"status": "unsupported_image",
		})
		return analysis
	text = extract_document_ocr_text(image_bytes, extension)
	if not text.strip():
		raise RuntimeError("OCR returned no text")
	analysis = analyze_shipping_document_text(text)
	if analysis["category"] == "certificate_of_origin":
		from docs_analysis.pdf_analysis import enrich_origin_certificate
		analysis = enrich_origin_certificate(
			analysis, extract_coo_document(image_bytes, extension)
		)
	elif analysis["category"] == "phytosanitary_certificate":
		from docs_analysis.phytosanitary_ocr import apply_red_certificate_number
		analysis = apply_red_certificate_number(
			analysis, extract_red_document_text(image_bytes, extension)
		)
	analysis.update({
		"source": "image",
		"status": "recognized" if analysis["matched"] else "unrecognized",
	})
	return analysis


def is_image_file(uploaded_file: Any) -> bool:
	"""Check whether an uploaded file is a supported image format."""
	if isinstance(uploaded_file, (str, Path)):
		filename = str(uploaded_file)
	else:
		filename = getattr(uploaded_file, "name", None) or getattr(
			uploaded_file, "filename", ""
		)
	return Path(filename).suffix.lower() in IMAGE_EXTENSIONS


def process_upload(uploaded_file: Any, image_analysis: Callable[[Any], Any]) -> Any:
	"""Pass image uploads to image_analysis; return None for other file types."""
	if is_image_file(uploaded_file):
		return image_analysis(uploaded_file)
	return None
