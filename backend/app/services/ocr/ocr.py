"""M3. Printed OCR Engine (PaddleOCR detection + VietOCR Vietnamese recognition with safe fallback)."""

import logging
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import numpy as np

from .preprocessing import load_image

logger = logging.getLogger(__name__)

try:
    from paddleocr import PaddleOCR
    HAS_PADDLE = True
except (ImportError, OSError):
    HAS_PADDLE = False

try:
    from vietocr.tool.config import Cfg as VietOcrCfg
    from vietocr.tool.predictor import Predictor as VietOcrPredictor
    HAS_VIETOCR = True
except (ImportError, OSError):
    VietOcrCfg = None
    VietOcrPredictor = None
    HAS_VIETOCR = False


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
_VIETOCR_CACHE: Dict[str, Any] = {}
_VIETOCR_LOCK = threading.Lock()


_REPEAT_LOOP_RE = re.compile(r"\b(\w+)(?:\s+\1){2,}\b", re.IGNORECASE)


def _accept_vietocr_text(viet_text: str, viet_conf: float, paddle_text: str, paddle_conf: float) -> bool:
    """Reject seq2seq repetition loops or runaway hallucinations; fall back to PaddleOCR CTC text."""
    if not viet_text:
        return False
    if _REPEAT_LOOP_RE.search(viet_text):
        return False
    if paddle_text and len(viet_text) > max(int(len(paddle_text) * 1.6), len(paddle_text) + 12):
        return False
    if paddle_text and viet_conf < 0.65 and paddle_conf >= 0.85:
        return False
    return True


def _needs_vietocr(paddle_text: str, paddle_conf: float) -> bool:
    """Run VietOCR on every text line except trivial pure-number/date/code boxes with high PaddleOCR confidence."""
    if not paddle_text:
        return True
    alpha_count = sum(ch.isalpha() for ch in paddle_text)
    if alpha_count < 2 and paddle_conf >= 0.90:
        return False
    return True


def _crop_bbox(img: Any, bbox: Any, pad: int = 3) -> Optional[Any]:
    """Crop a polygon or [x1, y1, x2, y2] bbox from a PIL Image with small padding."""
    if not bbox:
        return None
    if isinstance(bbox[0], (list, tuple)):
        xs = [float(p[0]) for p in bbox]
        ys = [float(p[1]) for p in bbox]
        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
    elif len(bbox) >= 4:
        x1, y1, x2, y2 = map(float, bbox[:4])
    else:
        return None
    w, h = img.size
    left = max(0, int(round(x1)) - pad)
    top = max(0, int(round(y1)) - pad)
    right = min(w, int(round(x2)) + pad)
    bottom = min(h, int(round(y2)) + pad)
    if right - left < 4 or bottom - top < 4:
        return None
    return img.crop((left, top, right, bottom))


class PrintedOCREngine:
    """Hybrid OCR engine: PaddleOCR text detection + VietOCR Vietnamese recognition (fallback to PaddleOCR)."""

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
        self._vietocr = None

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

    def _init_vietocr(self):
        if self._vietocr is not None or self.lang != "vi" or not HAS_VIETOCR or self.use_mock:
            return
        cache_key = f"vgg_seq2seq:{self.device}"
        with _VIETOCR_LOCK:
            if cache_key not in _VIETOCR_CACHE:
                try:
                    cfg = VietOcrCfg.load_config_from_name("vgg_seq2seq")
                    cfg["cnn"]["pretrained"] = False
                    cfg["device"] = "cuda:0" if self.device.startswith("gpu") else "cpu"
                    _VIETOCR_CACHE[cache_key] = VietOcrPredictor(cfg)
                except Exception as exc:
                    logger.warning("VietOCR initialization failed, falling back to PaddleOCR rec: %s", exc)
                    _VIETOCR_CACHE[cache_key] = None
            self._vietocr = _VIETOCR_CACHE[cache_key]

    def _recognize_crops_vietocr_batch(self, crops: List[Any]) -> List[Optional[Tuple[str, float]]]:
        if self._vietocr is None or not crops:
            return [None] * len(crops)
        try:
            with _VIETOCR_LOCK:
                if hasattr(self._vietocr, "predict_batch"):
                    texts, probs = self._vietocr.predict_batch(crops, return_prob=True)
                else:
                    texts, probs = [], []
                    for crop in crops:
                        t, p = self._vietocr.predict(crop, return_prob=True)
                        texts.append(t)
                        probs.append(p)
            out: List[Optional[Tuple[str, float]]] = []
            for text, prob in zip(texts, probs):
                cleaned = str(text or "").strip()
                if cleaned:
                    conf = float(prob) if prob is not None and np.isfinite(float(prob)) else 0.9
                    out.append((cleaned, max(0.0, min(1.0, conf))))
                else:
                    out.append(None)
            return out
        except Exception as exc:
            logger.debug("VietOCR batch recognition failed, keeping PaddleOCR texts: %s", exc)
            return [None] * len(crops)

    def extract_lines(self, image_source: Union[str, Path, Any]) -> List[Dict[str, Any]]:
        """Run OCR on an image and return detected text lines with confidence scores."""
        img = load_image(image_source)

        if self.use_mock:
            return list(DEFAULT_MOCK_LINES)

        self._init_paddle()
        self._init_vietocr()
        img_np = np.array(img)
        with _PADDLE_LOCK:
            result = self._ocr.predict(input=img_np)

        raw_entries: List[Dict[str, Any]] = []
        if not result:
            return _sort_lines_reading_order(raw_entries)

        for page in result:
            page_json = page.json
            page_result = page_json.get("res", page_json)
            texts = page_result.get("rec_texts", [])
            confidences = page_result.get("rec_scores", [])
            boxes = page_result.get("rec_polys", page_result.get("rec_boxes", []))
            for index, text in enumerate(texts):
                conf = float(confidences[index]) if index < len(confidences) else 0.0
                bbox = boxes[index].tolist() if index < len(boxes) and hasattr(boxes[index], "tolist") else (boxes[index] if index < len(boxes) else None)
                raw_entries.append({
                    "text": str(text).strip() if text else "",
                    "confidence": conf,
                    "bbox": bbox,
                })

        if self._vietocr is not None and raw_entries:
            batch_indices: List[int] = []
            batch_crops: List[Any] = []
            for idx, entry in enumerate(raw_entries):
                if entry["bbox"] is not None and _needs_vietocr(entry["text"], entry["confidence"]):
                    crop = _crop_bbox(img, entry["bbox"])
                    if crop is not None:
                        batch_indices.append(idx)
                        batch_crops.append(crop)

            if batch_crops:
                v_results = self._recognize_crops_vietocr_batch(batch_crops)
                for idx, v_res in zip(batch_indices, v_results):
                    if v_res is not None and _accept_vietocr_text(
                        v_res[0], v_res[1], raw_entries[idx]["text"], raw_entries[idx]["confidence"]
                    ):
                        raw_entries[idx]["text"], raw_entries[idx]["confidence"] = v_res

        lines: List[Dict[str, Any]] = []
        for entry in raw_entries:
            if entry["text"]:
                lines.append({
                    "text": entry["text"],
                    "confidence": round(float(entry["confidence"]), 4),
                    "bbox": entry["bbox"],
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
