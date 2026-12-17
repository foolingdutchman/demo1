# COO Information Extraction Skill (Python)

## Purpose

Extract structured information from Certificate of Origin (COO) PDFs or scanned images using Python, PaddleOCR, OpenCV, and optional fixed-layout regions.

This skill is designed first for a Sudan Certificate of Origin layout. It is a template-assisted parser, not a universal certificate parser.

## Workflow

1. Render PDF pages to images using pypdfium2.
2. Detect and perspective-correct the certificate border with OpenCV for the V2 template.
3. On the rectified V2 image, align the 11 regions to nearby long table rules. Align the seven columns within the adjusted goods table. Each missing rule retains its template position.
4. Run PaddleOCR independently on the crops and retain text, confidence, and crop-local bounding boxes.
5. Parse known labels and the goods table. For V2, a complete unlabeled sea route can supply the date, vessel, voyage and ports. Check both marks and description for package counts, and the description for a labeled bill number. Preserve wrapped invoice references with a space between prefix and suffix.
6. Preserve raw OCR text and raw date/HS-code values. Never silently infer ambiguous values.
7. Export the structured result to JSON and Excel.
8. Flag low-confidence or missing fields for human review.

## Inputs

- PDF, PNG, JPG, JPEG, TIFF
- One or more pages (the initial Sudan COO template is intended for one-page certificates).

## Outputs

- `*.json`: structured fields, source region, confidence where available, and raw OCR text.
- `*.xlsx`: field/value review sheet and raw OCR sheet.
- Optional region images under `regions/` for debugging.

## Installation

Use the project's Python 3.12 OCR environment and install dependencies from `docs_analysis/requirements-ocr.txt`.
PaddlePaddle and PaddleOCR installation can vary by operating system, CPU/GPU and Python version. Follow the official PaddleOCR installation matrix if `pip install` fails.

```bash
py -3.12 -m venv .venv-ocr
.\.venv-ocr\Scripts\python.exe -m pip install -r .\docs_analysis\requirements-ocr.txt
```

Then install the compatible PaddlePaddle runtime and PaddleOCR version as described at:
<https://www.paddleocr.ai/latest/en/version3.x/installation.html>

## Run

```bash
.\.venv-ocr\Scripts\python.exe -m docs_analysis.coo_parser.exporter "path\to\coo.pdf" --out output --template sudan_coo_v2 --debug-regions
```

For an image:

```bash
.\.venv-ocr\Scripts\python.exe -m docs_analysis.coo_parser.exporter "path\to\coo.png" --out output --template sudan_coo_v2
```

## Important limitations

- The V2 template coordinates apply to the detected border; recognition fails if the border cannot be detected. Adjust `document.py` for different layouts. The legacy V1 template uses full-page coordinates.
- OCR confidence is not the same as field correctness.
- Stamps, signatures, QR codes and handwriting require separate verification. Do not treat OCR output from seals as authoritative.
- Dates such as `11/5/2026` are retained as raw strings because day/month order is ambiguous.
- The sample certificate shows HS code text `5201000001`; preserve it exactly and flag it for verification rather than truncating it to six digits.
- The parser does not certify origin, customs compliance, authenticity, or legal validity.
- For production multi-user use, add authentication, file-size limits, malware scanning, private object storage, database persistence, task queue, audit logging and access controls.
