import json
import os
from pathlib import Path
import sys
import tempfile

os.environ.setdefault("FLAGS_use_mkldnn", "0")

from paddleocr import PaddleOCR


def main():
    if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] not in ("--coo", "--red")):
        raise SystemExit("Usage: paddleocr_worker.py IMAGE OUTPUT [--coo|--red]")
    source_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])
    ocr = PaddleOCR(
        lang="ch",
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
    )
    if len(sys.argv) == 4 and sys.argv[3] == "--coo":
        from coo_parser import parse_sudan_coo
        from coo_parser.parser import load_pages
        from coo_parser.templates import PaddleOCREngine

        pages = load_pages(str(source_path))
        engine = PaddleOCREngine(engine=ocr)
        results = [parse_sudan_coo(page, engine) for page in pages]
        if not any(
            text.strip()
            for result in results
            for text in result["raw_ocr_by_region"].values()
        ):
            raise RuntimeError("Certificate OCR returned no text")
        output_path.write_text(
            json.dumps({"pages": results}, ensure_ascii=False),
            encoding="utf-8",
        )
        return
    if len(sys.argv) == 4 and sys.argv[3] == "--red":
        from coo_parser.parser import load_pages
        from docs_analysis.phytosanitary_ocr import red_text_image

        text_lines = []
        for page in load_pages(str(source_path)):
            image = red_text_image(page)
            if image is None:
                continue
            for result in ocr.predict(image):
                lines = result.get("rec_texts") if hasattr(result, "get") else []
                if lines:
                    text_lines.extend(str(line).strip() for line in lines if str(line).strip())
        output_path.write_text(json.dumps({"lines": text_lines}, ensure_ascii=False), encoding="utf-8")
        return
    text_lines = []
    if source_path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium

        document = pdfium.PdfDocument(str(source_path))
        try:
            with tempfile.TemporaryDirectory() as rendered_dir:
                rendered_root = Path(rendered_dir)
                if len(document):
                    page = document[0]
                    try:
                        image_path = rendered_root / "page-1.png"
                        page.render(scale=2).to_pil().save(image_path)
                        for result in ocr.predict(str(image_path)):
                            lines = result.get("rec_texts") if hasattr(result, "get") else []
                            if lines:
                                text_lines.extend(
                                    str(line).strip() for line in lines if str(line).strip()
                                )
                    finally:
                        page.close()
        finally:
            document.close()
    else:
        for result in ocr.predict(str(source_path)):
            lines = result.get("rec_texts") if hasattr(result, "get") else []
            if lines:
                text_lines.extend(
                    str(line).strip() for line in lines if str(line).strip()
                )
    output_path.write_text(
        json.dumps({"text": "\n".join(text_lines)}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
