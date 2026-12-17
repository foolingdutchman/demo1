import json
import os
import base64
from io import BytesIO
from pathlib import Path
import sys
import tempfile
from html.parser import HTMLParser

os.environ.setdefault("FLAGS_use_mkldnn", "0")

from paddleocr import PaddleOCR, PPStructureV3
import cv2
import numpy as np
from PIL import Image


def _bbox(value):
    array = np.asarray(value, dtype=float)
    if array.size == 0:
        return None
    if array.ndim == 1 and len(array) == 4:
        # Paddle's rec_boxes and block_bbox already contain right/bottom coordinates.
        return array.tolist()
    if array.ndim == 2 and array.shape[1] >= 2:
        return [
            float(array[:, 0].min()), float(array[:, 1].min()),
            float(array[:, 0].max()), float(array[:, 1].max()),
        ]
    return None


class _TableHtmlParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"}:
            values = dict(attrs)
            self._cell = {
                "tag": tag,
                "text": "",
                "rowspan": int(values.get("rowspan") or 1),
                "colspan": int(values.get("colspan") or 1),
            }

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"] += data

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self._cell is not None:
            self._cell["text"] = " ".join(self._cell["text"].split())
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


def _table_rows(table_result):
    parser = _TableHtmlParser()
    parser.feed(str(table_result.get("pred_html") or ""))
    boxes = table_result.get("cell_box_list") or []
    ocr = table_result.get("table_ocr_pred") or {}
    ocr_boxes = ocr.get("rec_boxes") or []
    ocr_scores = ocr.get("rec_scores") or []
    cell_index = 0
    rows = []
    for parsed_row in parser.rows:
        cells = []
        for cell in parsed_row:
            box = _bbox(boxes[cell_index]) if cell_index < len(boxes) else None
            confidence = 0.0
            if box:
                matched = [
                    float(score)
                    for score, item_box in zip(ocr_scores, ocr_boxes)
                    if (candidate := _bbox(item_box))
                    and candidate[0] >= box[0] - 3 and candidate[1] >= box[1] - 3
                    and candidate[2] <= box[2] + 3 and candidate[3] <= box[3] + 3
                ]
                confidence = min(matched) if matched else 0.0
            cells.append({**cell, "bbox": box, "confidence": round(confidence, 3)})
            cell_index += max(1, cell["colspan"])
        rows.append({
            "text": " | ".join(cell["text"] for cell in cells),
            "cells": cells,
            "bbox": None,
        })
    for row in rows:
        row_boxes = [cell["bbox"] for cell in row["cells"] if cell["bbox"]]
        if row_boxes:
            row["bbox"] = [
                min(box[0] for box in row_boxes), min(box[1] for box in row_boxes),
                max(box[2] for box in row_boxes), max(box[3] for box in row_boxes),
            ]
    return rows


def _review_crop(image, bbox, label, text=""):
    if image is None or image.size == 0 or bbox is None:
        return None
    height, width = image.shape[:2]
    left, top, right, bottom = [int(value) for value in bbox]
    padding_x = max(12, int((right - left) * .08))
    padding_y = max(12, int((bottom - top) * .08))
    left, top = max(0, left - padding_x), max(0, top - padding_y)
    right, bottom = min(width, right + padding_x), min(height, bottom + padding_y)
    if right <= left or bottom <= top:
        return None
    crop = cv2.cvtColor(image[top:bottom, left:right], cv2.COLOR_BGR2RGB)
    picture = Image.fromarray(crop)
    picture.thumbnail((1600, 1600))
    output = BytesIO()
    picture.save(output, format="JPEG", quality=88, optimize=True)
    encoded = output.getvalue()
    if len(encoded) > 1200 * 1024:
        return None
    return {
        "type": label,
        "source_bbox": [float(left), float(top), float(right), float(bottom)],
        "original_bbox": [float(value) for value in bbox],
        "text": str(text or "")[:2000],
        "mime_type": "image/jpeg",
        "image_base64": base64.b64encode(encoded).decode("ascii"),
    }


def _structure_page(engine, image_path, page_number):
    results = list(engine.predict(
        str(image_path),
        use_ocr_results_with_table_cells=True,
        use_e2e_wireless_table_rec_model=True,
    ))
    if not results:
        raise RuntimeError("PP-StructureV3 returned no result")
    raw = results[0].json["res"]
    ocr = raw.get("overall_ocr_res") or {}
    texts = ocr.get("rec_texts") or []
    boxes = ocr.get("rec_boxes") or ocr.get("rec_polys") or []
    scores = ocr.get("rec_scores") or []
    items = [
        {
            "text": str(text).strip(),
            "bbox": _bbox(boxes[index]) if index < len(boxes) else None,
            "confidence": float(scores[index]) if index < len(scores) else 0.0,
            "source": "pp_structure_v3",
        }
        for index, text in enumerate(texts)
        if str(text).strip()
    ]
    layout_boxes = (raw.get("layout_det_res") or {}).get("boxes") or []
    layout_by_bbox = {
        tuple(round(float(value), 2) for value in box.get("coordinate") or []): box
        for box in layout_boxes if box.get("coordinate")
    }
    blocks = []
    for index, block in enumerate(raw.get("parsing_res_list") or []):
        bbox = _bbox(block.get("block_bbox"))
        raw_bbox = tuple(round(float(value), 2) for value in block.get("block_bbox") or [])
        match = layout_by_bbox.get(raw_bbox)
        blocks.append({
            "role": block.get("block_label") or "text",
            "text": str(block.get("block_content") or "").strip(),
            "bbox": bbox,
            "reading_order": block.get("block_order") if block.get("block_order") is not None else index,
            "confidence": float(match.get("score") or 0.0) if match else 0.0,
            "id": block.get("block_id"),
        })
    tables = []
    for table in raw.get("table_res_list") or []:
        rows = _table_rows(table)
        table_boxes = [cell["bbox"] for row in rows for cell in row["cells"] if cell["bbox"]]
        tables.append({
            "rows": rows,
            "bbox": (
                [min(box[0] for box in table_boxes), min(box[1] for box in table_boxes),
                 max(box[2] for box in table_boxes), max(box[3] for box in table_boxes)]
                if table_boxes else None
            ),
            "html": str(table.get("pred_html") or ""),
            "confidence": min(
                (cell["confidence"] for row in rows for cell in row["cells"] if cell["confidence"] > 0),
                default=0.0,
            ),
        })
    image = cv2.imread(str(image_path))
    review_crops = []
    for table_index, table in enumerate(tables):
        crop = _review_crop(
            image, table.get("bbox"), "table",
            "\n".join(row.get("text", "") for row in table.get("rows") or []),
        )
        if crop:
            crop["table_index"] = table_index
            review_crops.append(crop)
    for block in blocks:
        if block.get("role") not in {"text", "paragraph", "title", "table", "seal", "figure"}:
            continue
        if block.get("role") == "table":
            continue
        crop = _review_crop(image, block.get("bbox"), "layout_block", block.get("text"))
        if crop:
            review_crops.append(crop)
    review_crops = review_crops[:6]
    regions = _visual_regions(image, [item["bbox"] for item in items if item["bbox"]])
    regions.extend({
        "type": block["role"], "bbox": block["bbox"],
        "confidence": block["confidence"], "source": "layout_detection",
    } for block in blocks if block["bbox"] and block["role"] in {
        "seal", "image", "figure", "chart", "table", "header", "footer",
    })
    return {
        "page": page_number,
        "width": int(raw.get("width") or (image.shape[1] if image is not None else 0)) or None,
        "height": int(raw.get("height") or (image.shape[0] if image is not None else 0)) or None,
        "items": items, "blocks": blocks, "tables": tables,
        "visual_regions": regions, "review_crops": review_crops,
        "layout_provider": "PP-StructureV3",
    }


def _visual_regions(image, text_boxes=()):
    if image is None or image.size == 0:
        return []
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    masks = (
        ("red_mark", cv2.inRange(hsv, (0, 80, 70), (12, 255, 255))
         | cv2.inRange(hsv, (168, 80, 70), (179, 255, 255))),
        ("blue_mark", cv2.inRange(hsv, (90, 70, 70), (135, 255, 255))),
    )
    height, width = image.shape[:2]
    regions = []
    for region_type, mask in masks:
        count, _ = cv2.connectedComponents(mask)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if count <= 1:
            continue
        for contour in contours:
            x, y, region_width, region_height = cv2.boundingRect(contour)
            area = region_width * region_height
            if area < max(400, width * height * 0.0002):
                continue
            regions.append({
                "type": region_type, "bbox": [
                    float(x), float(y), float(x + region_width), float(y + region_height),
                ],
                "confidence": min(0.99, 0.55 + area / max(1.0, width * height)),
            })
    text_mask = np.zeros((height, width), dtype=np.uint8)
    for box in text_boxes:
        if box is None:
            continue
        left, top, right, bottom = box
        padding = max(2, int((bottom - top) * .25))
        cv2.rectangle(
            text_mask,
            (max(0, int(left) - padding), max(0, int(top) - padding)),
            (min(width - 1, int(right) + padding), min(height - 1, int(bottom) + padding)),
            255, -1,
        )
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    image_mask = cv2.inRange(gray, 0, 225)
    image_mask[text_mask > 0] = 0
    image_mask = cv2.morphologyEx(
        image_mask, cv2.MORPH_CLOSE, np.ones((3, 3), dtype=np.uint8),
    )
    contours, _ = cv2.findContours(image_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        x, y, region_width, region_height = cv2.boundingRect(contour)
        area = region_width * region_height
        contour_area = cv2.contourArea(contour)
        if area < max(1200, width * height * 0.002) or contour_area / max(1, area) < .15:
            continue
        if max(region_width / max(1, region_height), region_height / max(1, region_width)) > 8:
            continue
        regions.append({
            "type": "image_candidate", "bbox": [
                float(x), float(y), float(x + region_width), float(y + region_height),
            ],
            "confidence": round(min(.9, .5 + contour_area / max(1.0, area)), 3),
        })
    return regions


def _ocr_page(ocr, image_path, page_number):
    items = []
    image = cv2.imread(str(image_path))
    for result in ocr.predict(str(image_path)):
        texts = result.get("rec_texts") if hasattr(result, "get") else []
        boxes = result.get("rec_boxes")
        if boxes is None:
            boxes = result.get("dt_polys")
        if boxes is None:
            boxes = []
        scores = result.get("rec_scores")
        if scores is None:
            scores = []
        for index, text in enumerate(texts or []):
            items.append({
                "text": str(text).strip(),
                "bbox": _bbox(boxes[index]) if index < len(boxes) else None,
                "confidence": float(scores[index]) if index < len(scores) else 0.0,
                "source": "ocr",
            })
    items = [item for item in items if item["text"]]
    return {
        "page": page_number,
        "width": int(image.shape[1]) if image is not None else None,
        "height": int(image.shape[0]) if image is not None else None,
        "items": items,
        "visual_regions": _visual_regions(
            image, [item["bbox"] for item in items if item["bbox"]],
        ),
    }


def main():
    modes = ("--coo", "--phyto", "--red", "--receipt")
    if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] not in modes):
        raise SystemExit("Usage: paddleocr_worker.py IMAGE OUTPUT [--coo|--phyto|--red|--receipt]")
    source_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])
    if len(sys.argv) == 4 and sys.argv[3] in ("--coo", "--phyto"):
        ocr = PaddleOCR(
            lang="ch", use_doc_orientation_classify=False,
            use_doc_unwarping=False, use_textline_orientation=False,
        )
        from docs_analysis.coo_parser import parse_sudan_coo
        from docs_analysis.coo_parser.parser import load_pages
        from docs_analysis.coo_parser.templates import PaddleOCREngine

        pages = load_pages(str(source_path))
        engine = PaddleOCREngine(engine=ocr)
        if sys.argv[3] == "--phyto":
            from docs_analysis.phytosanitary_ocr import parse_phytosanitary_document

            result = parse_phytosanitary_document(pages[0], engine)
            output_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            return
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
        ocr = PaddleOCR(
            lang="ch", use_doc_orientation_classify=False,
            use_doc_unwarping=False, use_textline_orientation=False,
        )
        from docs_analysis.coo_parser.parser import load_pages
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
    pages = []
    layout_error = None
    structure = None
    try:
        if sys.argv[3:] != ["--receipt"]:
            structure = PPStructureV3(
                lang="ch", use_doc_orientation_classify=False,
                use_doc_unwarping=False, use_textline_orientation=True,
                use_seal_recognition=False, use_table_recognition=True,
                use_chart_recognition=False, use_formula_recognition=False,
                use_region_detection=True, layout_threshold=0.25,
                layout_nms=True, layout_unclip_ratio=1.0,
                text_det_limit_side_len=1920, text_det_limit_type="max",
                text_det_thresh=0.2, text_det_box_thresh=0.4,
                text_det_unclip_ratio=1.5, text_rec_score_thresh=0.3,
            )
    except Exception as error:
        layout_error = f"{type(error).__name__}: {error}"
    if structure is not None:
        analyze_page = lambda path, number: _structure_page(structure, path, number)
    else:
        ocr = PaddleOCR(
            lang="ch", use_doc_orientation_classify=False,
            use_doc_unwarping=False, use_textline_orientation=False,
        )
        analyze_page = lambda path, number: _ocr_page(ocr, path, number)
    try:
        with tempfile.TemporaryDirectory() as rendered_dir:
            if source_path.suffix.lower() == ".pdf":
                import pypdfium2 as pdfium

                document = pdfium.PdfDocument(str(source_path))
                try:
                    if len(document):
                        page = document[0]
                        try:
                            image_path = Path(rendered_dir) / "page-1.png"
                            page.render(scale=2).to_pil().save(image_path)
                            pages.append(analyze_page(image_path, 1))
                        finally:
                            page.close()
                finally:
                    document.close()
            else:
                pages.append(analyze_page(source_path, 1))
        if structure is not None and pages and not pages[0].get("items"):
            raise RuntimeError("PP-StructureV3 returned no OCR items")
    except Exception as error:
        if structure is None:
            raise
        layout_error = f"{type(error).__name__}: {error}"
        ocr = PaddleOCR(
            lang="ch", use_doc_orientation_classify=False,
            use_doc_unwarping=False, use_textline_orientation=False,
        )
        if source_path.suffix.lower() == ".pdf":
            with tempfile.TemporaryDirectory() as rendered_dir:
                import pypdfium2 as pdfium

                document = pdfium.PdfDocument(str(source_path))
                try:
                    page = document[0]
                    try:
                        image_path = Path(rendered_dir) / "page-1.png"
                        page.render(scale=2).to_pil().save(image_path)
                        pages = [_ocr_page(ocr, image_path, 1)]
                    finally:
                        page.close()
                finally:
                    document.close()
        else:
            pages = [_ocr_page(ocr, source_path, 1)]
    text_lines = [
        item["text"] for page in pages for item in page.get("items", [])
    ]
    for page in pages:
        page.setdefault("layout_provider", "PaddleOCR")
        if layout_error:
            page["layout_error"] = layout_error
    output_path.write_text(
        json.dumps({"text": "\n".join(text_lines), "pages": pages}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
