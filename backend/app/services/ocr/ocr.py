"""M3. Printed OCR Engine (PaddleOCR wrapper with safe fallback)."""

from pathlib import Path
from typing import Any, Dict, List, Union
import numpy as np
import threading

from .preprocessing import load_image

try:
    from paddleocr import PaddleOCR
    HAS_PADDLE = True
except (ImportError, OSError):
    HAS_PADDLE = False


DEFAULT_MOCK_LINES = [
    {"text": "ĐƠN THUỐC: M.1457500.1108", "confidence": 0.98},
    {"text": "Chẩn đoán: Viêm dạ dày - Nhiễm khuẩn hô hấp", "confidence": 0.95},
    {"text": "1. Omeprazole 20mg - Số lượng: 6 Viên - Uống trước khi ăn 30 phút", "confidence": 0.96},
    {"text": "2. Erythromycin 500mg - Số lượng: 10 Viên - Sáng 1 viên, Chiều 1 viên", "confidence": 0.94},
    {"text": "3. Canxi D3 K2 - Số lượng: 1 Hộp - Uống buổi sáng", "confidence": 0.97},
    {"text": "4. Augmentine 375mg - Số lượng: 14 Viên - Uống sau ăn", "confidence": 0.92},
]


_PADDLE_CACHE: Dict[tuple, Any] = {}
_PADDLE_LOCK = threading.Lock() 

class PrintedOCREngine:
    """Wrapper for PaddleOCR 3.x to recognize printed prescription text."""

    def __init__(self, lang: str = "vi", device: str = "cpu", use_mock: bool = False):
        self.lang = lang
        self.device = device
        self.use_mock = use_mock
        if not self.use_mock and not HAS_PADDLE:
            raise RuntimeError(
                "PaddleOCR is unavailable. Install backend/requirements-ocr.txt "
                "or explicitly enable USE_MOCK_AI for development."
            )
        self._ocr = None

    def _init_paddle(self):
        if self._ocr is None and HAS_PADDLE and not self.use_mock:
            cache_key = (id(PaddleOCR), self.lang, self.device)
            with _PADDLE_LOCK:
                if cache_key not in _PADDLE_CACHE:
                    _PADDLE_CACHE[cache_key] = PaddleOCR(
                        lang=self.lang,
                        device=self.device,
                        use_doc_orientation_classify=False,
                        use_doc_unwarping=False,
                        use_textline_orientation=False,
                    )
                self._ocr = _PADDLE_CACHE[cache_key]

    def extract_lines(self, image_source: Union[str, Path, Any]) -> List[Dict[str, Any]]:
        """Run OCR on an image and return detected text lines with confidence scores."""
        img = load_image(image_source)

        if self.use_mock:
            return list(DEFAULT_MOCK_LINES)

        self._init_paddle()
        img_np = np.array(img)
        with _PADDLE_LOCK:
            result = self._ocr.predict(input=img_np)

        lines: List[Dict[str, Any]] = []
        if not result:
            return _sort_lines_reading_order(lines)

        for page in result:
            page_json = page.json
            page_result = page_json.get("res", page_json)
            texts = page_result.get("rec_texts", [])
            confidences = page_result.get("rec_scores", [])
            boxes = page_result.get("rec_polys", page_result.get("rec_boxes", []))
            for index, text in enumerate(texts):
                conf = confidences[index] if index < len(confidences) else 0.0
                bbox = boxes[index].tolist() if index < len(boxes) and hasattr(boxes[index], "tolist") else (boxes[index] if index < len(boxes) else None)
                if text and str(text).strip():
                    lines.append({
                        "text": str(text).strip(),
                        "confidence": round(float(conf), 4),
                        "bbox": bbox,
                    })
        return _sort_lines_reading_order(lines)

   
    def extract_text(self, image_source: Union[str, Path, Any]) -> str:
        """Return newline-joined text extracted from the prescription image."""
        lines = self.extract_lines(image_source)
        return "\n".join(line["text"] for line in lines)

def _bbox_metrics(bbox: Any):
    if not bbox:
        return None
    if isinstance(bbox[0], (list, tuple)):
        xs = [float(p[0]) for p in bbox]
        ys = [float(p[1]) for p in bbox]
        return min(xs), (min(ys) + max(ys)) / 2.0, max(ys) - min(ys)
    if len(bbox) >= 4:
        x1, y1, x2, y2 = map(float, bbox[:4])
        return min(x1, x2), (y1 + y2) / 2.0, abs(y2 - y1)
    return None


def _sort_lines_reading_order(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    heights = [m[2] for line in lines if (m := _bbox_metrics(line.get("bbox"))) and m[2] > 0]
    row_tol = max(10.0, (sorted(heights)[len(heights) // 2] * 0.6)) if heights else 15.0

    def sort_key(pair):
        idx, line = pair
        m = _bbox_metrics(line.get("bbox"))
        if m is None:
            return (1, idx, 0.0)
        x_min, y_center, _ = m
        return (0, int(y_center // row_tol), x_min)

    return [line for _, line in sorted(enumerate(lines), key=sort_key)]
