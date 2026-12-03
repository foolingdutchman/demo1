from pathlib import Path
import cv2
import numpy as np

def load_pages(path: str, dpi: int = 250):
    """Load the first PDF page or raster image as a BGR OpenCV array."""
    p = Path(path)
    suffix = p.suffix.lower()
    pages = []
    if suffix == ".pdf":
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(p))
        try:
            if len(doc):
                page = doc[0]
                try:
                    image = page.render(scale=dpi / 72.0).to_pil().convert("RGB")
                    pages.append(cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR))
                finally:
                    page.close()
        finally:
            doc.close()
    else:
        image = cv2.imread(str(p))
        if image is None:
            raise ValueError(f"Cannot read input file: {path}")
        pages.append(image)
    if not pages:
        raise ValueError("No pages found in input")
    return pages

def preprocess(image):
    """Light denoise and contrast enhancement; avoid aggressive binarization."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    denoised = cv2.fastNlMeansDenoising(gray, None, 8, 7, 21)
    enhanced = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8)).apply(denoised)
    return cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)

def crop_region(image, box):
    h, w = image.shape[:2]
    x1, y1, x2, y2 = box
    xa, ya = max(0, int(x1*w)), max(0, int(y1*h))
    xb, yb = min(w, int(x2*w)), min(h, int(y2*h))
    return image[ya:yb, xa:xb].copy()
