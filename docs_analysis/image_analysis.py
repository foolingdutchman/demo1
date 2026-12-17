from pathlib import Path
from typing import Any, Callable
import json
import hashlib
import os
import subprocess
import tempfile
import threading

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
_LAST_OCR = threading.local()
DOCUMENT_OCR_TIMEOUT_SECONDS = 900
COO_OCR_TIMEOUT_SECONDS = 1200


def ocr_timeout_seconds(coo=False):
	name = "COO_OCR_TIMEOUT_SECONDS" if coo else "DOCUMENT_OCR_TIMEOUT_SECONDS"
	default = COO_OCR_TIMEOUT_SECONDS if coo else DOCUMENT_OCR_TIMEOUT_SECONDS
	try:
		timeout = int(os.environ.get(name, str(default)))
	except ValueError as error:
		raise RuntimeError(f"Invalid {name}") from error
	if timeout <= 0:
		raise RuntimeError(f"Invalid {name}")
	return timeout


def build_image_preview(upload_id: int) -> dict[str, str]:
	return {"type": "image", "url": f"/api/uploads/{upload_id}/content"}


def build_image_analysis(locale: str) -> dict[str, str]:
	from i18n import translate

	return {
		"type": "image",
		"message": translate(locale, "analysis.image_pending"),
	}


def _run_document_ocr(document_bytes, extension, coo=False, red=False, phyto=False, receipt=False):
	global _LAST_OCR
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
		elif phyto:
			command.append("--phyto")
		elif receipt:
			command.append("--receipt")
		result = subprocess.run(
			command,
			capture_output=True,
			timeout=ocr_timeout_seconds(coo),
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
		if not coo and not red and not phyto and not receipt:
			_LAST_OCR.value = (hashlib.sha256(document_bytes).hexdigest(), extension, parsed)
	return parsed


def extract_receipt_ocr_data(document_bytes, extension):
	return _run_document_ocr(document_bytes, extension, receipt=True)


def extract_document_ocr_text(document_bytes, extension):
	parsed = _run_document_ocr(document_bytes, extension)
	return str(parsed.get("text") or "")


def extract_document_ocr_data(document_bytes, extension):
	global _LAST_OCR
	text = extract_document_ocr_text(document_bytes, extension)
	key = hashlib.sha256(document_bytes).hexdigest()
	cached = getattr(_LAST_OCR, "value", None)
	parsed = cached[2] if cached and cached[:2] == (key, extension) else {"text": text}
	pages = parsed.get("pages")
	if not isinstance(pages, list):
		pages = [{
			"page": 1, "items": [
				{"text": line, "bbox": None, "confidence": 0.0, "source": "ocr"}
				for line in text.splitlines() if line.strip()
			],
		}] if text else []
	return {"text": text, "pages": pages}


def extract_coo_document(document_bytes, extension):
	return _run_document_ocr(document_bytes, extension, coo=True)


def extract_phytosanitary_document(document_bytes, extension):
	return _run_document_ocr(document_bytes, extension, phyto=True)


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
	ocr_result = extract_document_ocr_data(image_bytes, extension)
	text = str(ocr_result.get("text") or "")
	pages = ocr_result.get("pages") or []
	if not text.strip():
		raise RuntimeError("OCR returned no text")
	analysis = analyze_shipping_document_text(text, pages)
	if analysis["category"] == "bill_of_lading":
		from docs_analysis.bill_of_lading_ocr import enrich_bill_of_lading
		analysis = enrich_bill_of_lading(analysis, pages)
	elif analysis["category"] == "certificate_of_origin":
		from docs_analysis.pdf_analysis import enrich_origin_certificate
		analysis = enrich_origin_certificate(
			analysis, extract_coo_document(image_bytes, extension)
		)
	elif analysis["category"] == "phytosanitary_certificate":
		from docs_analysis.phytosanitary_ocr import enrich_phytosanitary_certificate
		analysis = enrich_phytosanitary_certificate(
			analysis, extract_phytosanitary_document(image_bytes, extension)
		)
	from docs_analysis.vision_analysis import review_missing_fields
	analysis = review_missing_fields(analysis, pages)
	from docs_analysis.llm.ollama_client import analyze_document_with_qwen
	analysis["qwen"] = analyze_document_with_qwen(text, pages=pages)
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
