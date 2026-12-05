"""M3. Printed OCR Engine (PaddleOCR 3.x wrapper optimized for < 3s CPU latency)."""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
import numpy as np

from .preprocessing import load_image_array

# Skip PaddleX's external model-host ping on import/init (prevents 10-15s startup delay
# and offline "No available model hosting platforms detected" errors when models are cached).
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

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


_LATIN_LANGS = {"vi", "en", "latin", "fr", "de", "es", "it", "pt", "nl", "sv", "pl", "ro", "id", "ms"}


def _default_det_model() -> Optional[str]:
    val = os.getenv("OCR_DET_MODEL")
    if val is not None:
        return val.strip() or None
    try:
        from app.core.config import settings

        return getattr(settings, "OCR_DET_MODEL", "PP-OCRv5_mobile_det")
    except Exception:
        return "PP-OCRv5_mobile_det"


def _default_rec_model(lang: str) -> Optional[str]:
    """Explicit recognition model paired with `OCR_DET_MODEL`.

    In PaddleOCR 3.3+, specifying `text_detection_model_name` causes `lang` to be ignored;
    if `text_recognition_model_name` is left None, PaddleOCR falls back to the 81 MB Chinese
    `PP-OCRv5_server_rec` model instead of `latin_PP-OCRv5_mobile_rec`.
    """
    val = os.getenv("OCR_REC_MODEL")
    if val is not None:
        return val.strip() or None
    if (lang or "").strip().lower() in _LATIN_LANGS:
        try:
            from app.core.config import settings

            return getattr(settings, "OCR_REC_MODEL", "latin_PP-OCRv5_mobile_rec")
        except Exception:
            return "latin_PP-OCRv5_mobile_rec"
    return None


def _default_max_side() -> int:
    try:
        from app.core.config import settings

        return int(getattr(settings, "OCR_MAX_SIDE", 1280))
    except Exception:
        return 1280


def _default_cpu_threads() -> int:
    try:
        from app.core.config import settings

        return int(getattr(settings, "OCR_CPU_THREADS", max(4, min(8, os.cpu_count() or 4))))
    except Exception:
        return max(4, min(8, os.cpu_count() or 4))


def _default_enable_mkldnn() -> bool:
    try:
        from app.core.config import settings

        return bool(getattr(settings, "OCR_ENABLE_MKLDNN", True))
    except Exception:
        return True


class PrintedOCREngine:
    """Wrapper for PaddleOCR 3.x tuned for low-latency printed prescription text recognition."""

    def __init__(
        self,
        lang: str = "vi",
        device: str = "cpu",
        use_mock: bool = False,
        det_model_name: Optional[str] = None,
        rec_model_name: Optional[str] = None,
        max_side: Optional[int] = None,
        cpu_threads: Optional[int] = None,
        enable_mkldnn: Optional[bool] = None,
    ):
        self.lang = lang
        self.device = device
        self.use_mock = use_mock
        is_cpu = str(device).lower().startswith("cpu")
        self.det_model_name = det_model_name if det_model_name is not None else (_default_det_model() if is_cpu else None)
        self.rec_model_name = (
            rec_model_name
            if rec_model_name is not None
            else (_default_rec_model(lang) if self.det_model_name else None)
        )
        self.max_side = max_side or _default_max_side()
        self.cpu_threads = cpu_threads or _default_cpu_threads()
        self.enable_mkldnn = _default_enable_mkldnn() if enable_mkldnn is None else enable_mkldnn

        if not self.use_mock and not HAS_PADDLE:
            raise RuntimeError(
                "PaddleOCR is unavailable. Install backend/requirements-ocr.txt "
                "or explicitly enable USE_MOCK_AI for development."
            )
        self._ocr = None

    def _build_paddle_instance(self) -> Any:
        base_kwargs: Dict[str, Any] = {
            "lang": self.lang,
            "device": self.device,
            "use_doc_orientation_classify": False,
            "use_doc_unwarping": False,
            "use_textline_orientation": False,
        }
        fast_kwargs: Dict[str, Any] = dict(base_kwargs)
        if self.det_model_name:
            fast_kwargs["text_detection_model_name"] = self.det_model_name
        if self.rec_model_name:
            fast_kwargs["text_recognition_model_name"] = self.rec_model_name
        if self.max_side:
            fast_kwargs["text_det_limit_side_len"] = self.max_side
            fast_kwargs["text_det_limit_type"] = "max"

        is_cpu = str(self.device).lower().startswith("cpu")
        if is_cpu:
            cpu_kwargs = dict(fast_kwargs)
            cpu_kwargs["enable_mkldnn"] = self.enable_mkldnn
            cpu_kwargs["cpu_threads"] = self.cpu_threads
            try:
                return PaddleOCR(**cpu_kwargs)
            except (TypeError, ValueError):
                pass

        try:
            return PaddleOCR(**fast_kwargs)
        except (TypeError, ValueError):
            return PaddleOCR(**base_kwargs)

    def _init_paddle(self) -> None:
        if self._ocr is None and HAS_PADDLE and not self.use_mock:
            cache_key = (
                id(PaddleOCR),
                self.lang,
                self.device,
                self.det_model_name,
                self.rec_model_name,
                self.max_side,
                self.cpu_threads,
                self.enable_mkldnn,
            )
            if cache_key not in _PADDLE_CACHE:
                _PADDLE_CACHE[cache_key] = self._build_paddle_instance()
            self._ocr = _PADDLE_CACHE[cache_key]

    def extract_lines(self, image_source: Union[str, Path, Any]) -> List[Dict[str, Any]]:
        """Run OCR on an image and return detected text lines with confidence scores."""
        img_np = load_image_array(image_source)

        if self.use_mock:
            return list(DEFAULT_MOCK_LINES)

        self._init_paddle()
        result = self._ocr.predict(input=img_np)

        lines: List[Dict[str, Any]] = []
        if not result:
            return lines

        for page in result:
            page_json = page.json
            page_result = page_json.get("res", page_json)
            texts = page_result.get("rec_texts", [])
            confidences = page_result.get("rec_scores", [])
            boxes = page_result.get("rec_polys", page_result.get("rec_boxes", []))
            for index, text in enumerate(texts):
                conf = confidences[index] if index < len(confidences) else 0.0
                bbox = (
                    boxes[index].tolist()
                    if index < len(boxes) and hasattr(boxes[index], "tolist")
                    else (boxes[index] if index < len(boxes) else None)
                )
                if text and str(text).strip():
                    lines.append({
                        "text": str(text).strip(),
                        "confidence": round(float(conf), 4),
                        "bbox": bbox,
                    })
        return lines

    def extract_text(self, image_source: Union[str, Path, Any]) -> str:
        """Return newline-joined text extracted from the prescription image."""
        lines = self.extract_lines(image_source)
        return "\n".join(line["text"] for line in lines)
