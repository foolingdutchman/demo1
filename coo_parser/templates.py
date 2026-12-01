class PaddleOCREngine:
    """
    PaddleOCR 3.x adapter.
    The parser keeps raw OCR text and confidence scores where returned.
    """
    def __init__(self, lang="en", engine=None):
        if engine is not None:
            self.engine = engine
            return
        try:
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise RuntimeError(
                "PaddleOCR is not installed. Install a compatible PaddlePaddle "
                "runtime and paddleocr using the official installation guide."
            ) from exc

        self.engine = PaddleOCR(
            lang=lang,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )

    def recognize(self, image):
        result = self.engine.predict(image)
        items = []
        for page_result in result:
            data = page_result
            if not isinstance(data, dict) and hasattr(page_result, "json"):
                data = page_result.json
                if callable(data):
                    data = data()

            if isinstance(data, dict) and "res" in data and isinstance(data["res"], dict):
                data = data["res"]

            if isinstance(data, dict):
                texts = data.get("rec_texts")
                scores = data.get("rec_scores")
                boxes = data.get("rec_polys")
                if boxes is None:
                    boxes = data.get("dt_polys")
                texts = [] if texts is None else texts
                scores = [] if scores is None else scores
                boxes = [] if boxes is None else boxes
                for i, text in enumerate(texts):
                    score = float(scores[i]) if i < len(scores) else None
                    box = boxes[i].tolist() if i < len(boxes) and hasattr(boxes[i], "tolist") else (
                        boxes[i] if i < len(boxes) else None
                    )
                    items.append({
                        "text": str(text),
                        "confidence": score,
                        "bbox": box,
                    })
            else:
                raise ValueError("Unsupported PaddleOCR result format")
        return items
