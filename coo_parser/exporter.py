import argparse
import json
from pathlib import Path
from .parser import load_pages
from .templates import PaddleOCREngine
from . import parse_sudan_coo
from .ocr_engine import export_excel

def main():
    parser = argparse.ArgumentParser(description="COO OCR and structured extraction")
    parser.add_argument("input", help="Input PDF or image")
    parser.add_argument("--out", default="output", help="Output directory")
    parser.add_argument("--template", default="sudan_coo_v2")
    parser.add_argument("--dpi", type=int, default=250)
    parser.add_argument("--debug-regions", action="store_true")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    pages = load_pages(args.input, dpi=args.dpi)
    engine = PaddleOCREngine(lang="en")

    # Initial release: parse first page using the Sudan COO template.
    # Extend to loop over pages when handling multi-page certificates.
    debug_dir = out / "regions" if args.debug_regions else None
    result = parse_sudan_coo(
        pages[0], engine,
        template_name=args.template,
        debug_dir=str(debug_dir) if debug_dir else None
    )

    json_path = out / "coo_result.json"
    excel_path = out / "coo_result.xlsx"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    export_excel(result, excel_path)

    print(f"JSON:  {json_path.resolve()}")
    print(f"Excel: {excel_path.resolve()}")
    if len(pages) > 1:
        print("WARNING: This initial template parser processed page 1 only.")

if __name__ == "__main__":
    main()
