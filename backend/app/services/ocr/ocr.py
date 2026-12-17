"""M3. Printed OCR Engine (PaddleOCR detection + VietOCR Vietnamese recognition with safe fallback)."""

import logging
import os
import re
import threading
import time
import unicodedata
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
_CLEAN_SL_LINE_RE = re.compile(
    r"^\s*(?:sl|so\s*luong)\s*:?\s*\d{1,4}\s*(?:vien|hop|goi|ong|lo|chai|tuyp|vi)\s*$",
    re.IGNORECASE,
)
_EXPLICIT_MED_INDEX_RE = re.compile(
    r"^\s*(?:0?[1-9]|[1-2]\d)\s*(?:[\.\):/\-])\s*[A-Za-zÀ-ỹ(]",
)
_MED_START_RE = re.compile(
    r"^\s*(?:(?:0?[1-9]|[1-2]\d)\s*(?:[\.\):/\-])\s*[A-Za-zÀ-ỹ(])|\b\d+(?:[.,]\d+)?\s*(?:mg|g|mcg|ml|iu|ui|mmol|%)\b",
    re.IGNORECASE,
)
# Vowel-drop-tolerant regexes on accent-stripped text (handles PaddleOCR latin rec dropping Vietnamese vowels)
_FOOTER_FUZZY_RE = re.compile(
    r"\b(?:"
    r"c[o]?ng\s*kho[a]?n"
    r"|l[o]?i\s*d[a]?n"
    r"|ng[a]?y\s*h[e]?n"
    r"|b[e]?nh\s*nh[a]?n\s*k[y]"
    r"|b[a]?c\s*s[iy]\s*d[i]?[e]?u\s*tr[i]?"
    r"|t[a]?i\s*kh[a]?m"
    r"|k[y]\s*t[e]?n"
    r")\b",
    re.IGNORECASE,
)
_KEEP_HEADER_FUZZY_RE = re.compile(
    r"\b(?:"
    r"ch[a]?n\s*do[a]?n"
    r"|b[e]?nh\s*vi[e]?n"
    r"|ph[o]?ng\s*kh[a]?m"
    r"|d[o]?n\s*thu[o]?c"
    r")\b",
    re.IGNORECASE,
)
_THUOC_DIEU_TRI_RE = re.compile(r"\bthu[o]?c\s*di[e]?u\s*tr[i]?\b", re.IGNORECASE)
_SKIP_HEADER_ASCII_KEYWORDS = (
    "ma so nguoi benh",
    "so phieu",
    "toa thuoc",
    "the bao hiem",
    "bao hiem y te",
    "dia chi",
    "dien thoai",
    "can nang",
    "chieu cao",
    "huyet ap",
    "nhip tim",
    "mach",
    "than nhiet",
    "can lam sang",
    "xet nghiem",
    "dinh luong",
    "do hoat do",
    "tong phan tich",
    "sieu am",
    "x-quang",
    "(mau)",
    "[mau]",
    "gioi tinh",
)


def _strip_accents_ocr(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return stripped.replace("đ", "d").replace("Đ", "D")


def _accept_vietocr_text(viet_text: str, viet_conf: float, paddle_text: str, paddle_conf: float) -> bool:
    """Reject seq2seq repetition loops, punctuation-only noise, or runaway hallucinations; fall back to PaddleOCR CTC text."""
    if not viet_text or not viet_text.strip():
        return False
    if paddle_text and not any(ch.isalnum() for ch in viet_text) and any(ch.isalnum() for ch in paddle_text):
        return False
    if _REPEAT_LOOP_RE.search(viet_text):
        return False
    if paddle_text and len(viet_text) > max(int(len(paddle_text) * 1.6), len(paddle_text) + 12):
        return False
    if paddle_text and viet_conf < 0.65 and paddle_conf >= 0.85:
        return False
    return True


def _needs_vietocr(paddle_text: str, paddle_conf: float) -> bool:
    """Run VietOCR on Vietnamese text lines, skipping pure numbers/dates and clean CTC SL quantity lines.

    Keeping PaddleOCR CTC for clean `SL: <digits> <unit>` lines avoids seq2seq digit-repetition
    hallucinations (e.g., 40->44, 30->33, 120->220) and reduces CPU latency.
    """
    if not paddle_text:
        return True
    alpha_count = sum(ch.isalpha() for ch in paddle_text)
    if alpha_count < 2 and paddle_conf >= 0.90:
        return False
    if paddle_conf >= 0.80 and _CLEAN_SL_LINE_RE.match(_strip_accents_ocr(paddle_text).lower()):
        return False
    return True


def _select_vietocr_indices(sorted_entries: List[Dict[str, Any]]) -> List[int]:
    """Select reading-order entry indices that should be refined by VietOCR using strict zone slicing.

    Pass 1 locates the prescription body `[first_med_idx, footer_idx)`.
    - Above `first_med_idx`: only core metadata (`Chẩn đoán`, `Bệnh viện`, `Phòng khám`, `Đơn thuốc`)
      is sent to VietOCR, skipping all administrative/lab/insurance lines even if PaddleOCR dropped vowels.
    - Inside `[first_med_idx, footer_idx)`: every line needing VietOCR (skipping clean CTC `SL:` lines)
      is refined.
    - At and after `footer_idx`: all footer/signature lines are skipped.
    If no explicit medication index is found (e.g. unfamiliar table layout), falls back to non-boilerplate lines.
    """
    ascii_lines = [_strip_accents_ocr(entry.get("text", "")).lower().strip() for entry in sorted_entries]

    first_med_idx: Optional[int] = None
    for idx, entry in enumerate(sorted_entries):
        text = entry.get("text", "")
        if _EXPLICIT_MED_INDEX_RE.match(text) or _THUOC_DIEU_TRI_RE.search(ascii_lines[idx]):
            first_med_idx = idx
            break

    footer_idx: Optional[int] = None
    if first_med_idx is not None:
        for idx in range(first_med_idx + 1, len(sorted_entries)):
            if _FOOTER_FUZZY_RE.search(ascii_lines[idx]):
                footer_idx = idx
                break

    selected: List[int] = []
    for idx, entry in enumerate(sorted_entries):
        if entry.get("bbox") is None:
            continue
        text = entry.get("text", "")
        conf = float(entry.get("confidence", 0.0))
        ascii_low = ascii_lines[idx]

        if first_med_idx is not None:
            if footer_idx is not None and idx >= footer_idx:
                continue
            if idx < first_med_idx:
                if not _KEEP_HEADER_FUZZY_RE.search(ascii_low):
                    continue
        else:
            # Fallback when prescription has no explicit numbered index (e.g. table/handwritten)
            if conf >= 0.75 and not _KEEP_HEADER_FUZZY_RE.search(ascii_low):
                if ascii_low in {"nam", "nu", "nam x n", "nam x nu"} or any(
                    kw in ascii_low for kw in _SKIP_HEADER_ASCII_KEYWORDS
                ):
                    continue

        if _needs_vietocr(text, conf):
            selected.append(idx)

    return selected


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
    crop_w = right - left
    crop_h = bottom - top
    aspect = crop_w / float(crop_h)
    if aspect > 45.0 or aspect < 0.05:
        return None
    return img.crop((left, top, right, bottom))


class PrintedOCREngine:
    """Hybrid OCR engine: PaddleOCR text detection + VietOCR Vietnamese recognition (fallback to PaddleOCR)."""

    def __init__(
        self,
        lang: str = "vi",
        device: str = "cpu",
        use_mock: bool = False,
        det_model_name: Optional[str] = None,
        rec_model_name: Optional[str] = None,
        cpu_threads: Optional[int] = None,
    ):
        self.lang = lang
        self.device = device
        self.use_mock = use_mock
        if det_model_name is None and not device.startswith("gpu"):
            env_det = os.environ.get("OCR_DET_MODEL", "PP-OCRv5_mobile_det").strip()
            det_model_name = env_det if env_det and env_det.lower() != "default" else None
        self.det_model_name = det_model_name
        if rec_model_name is None and self.det_model_name:
            # PaddleOCR 3.x ignores `lang` when `text_detection_model_name` is set and defaults
            # recognition to `PP-OCRv5_server_rec` unless `text_recognition_model_name` is explicit.
            env_rec = os.environ.get("OCR_REC_MODEL", "").strip()
            if env_rec and env_rec.lower() != "default":
                rec_model_name = env_rec
            elif lang == "vi":
                rec_model_name = "latin_PP-OCRv5_mobile_rec"
            elif lang == "en":
                rec_model_name = "en_PP-OCRv5_mobile_rec"
        self.rec_model_name = rec_model_name
        if cpu_threads is None:
            env_threads = os.environ.get("OCR_CPU_THREADS", "").strip()
            if env_threads.isdigit() and int(env_threads) > 0:
                cpu_threads = int(env_threads)
            else:
                cpu_threads = min(4, max(1, (os.cpu_count() or 4) // 2))
        self.cpu_threads = max(1, int(cpu_threads))
        if not self.use_mock and not HAS_PADDLE:
            raise RuntimeError(
                "PaddleOCR is unavailable. Install backend/requirements-ocr.txt "
                "or explicitly enable USE_MOCK_AI for development."
            )
        self._ocr = None
        self._vietocr = None
        self.last_timings_ms: Dict[str, float] = {}

    def _init_paddle(self):
        if self._ocr is None and HAS_PADDLE and not self.use_mock:
            cache_key = (
                id(PaddleOCR),
                self.lang,
                self.device,
                self.det_model_name,
                self.rec_model_name,
                self.cpu_threads,
            )
            with _PADDLE_LOCK:
                if cache_key not in _PADDLE_CACHE:
                    paddle_kwargs: Dict[str, Any] = {
                        "lang": self.lang,
                        "device": self.device,
                        "use_doc_orientation_classify": False,
                        "use_doc_unwarping": False,
                        "use_textline_orientation": False,
                    }
                    if self.det_model_name:
                        paddle_kwargs["text_detection_model_name"] = self.det_model_name
                    if self.rec_model_name:
                        paddle_kwargs["text_recognition_model_name"] = self.rec_model_name
                    if not self.device.startswith("gpu"):
                        paddle_kwargs["cpu_threads"] = self.cpu_threads
                    _PADDLE_CACHE[cache_key] = PaddleOCR(**paddle_kwargs)
                self._ocr = _PADDLE_CACHE[cache_key]

    def _init_vietocr(self):
        if self._vietocr is not None or self.lang != "vi" or not HAS_VIETOCR or self.use_mock:
            return
        cache_key = f"vgg_seq2seq:{self.device}:{self.cpu_threads}"
        with _VIETOCR_LOCK:
            if cache_key not in _VIETOCR_CACHE:
                try:
                    if not self.device.startswith("gpu"):
                        try:
                            import torch
                            torch.set_num_threads(self.cpu_threads)
                        except Exception:
                            pass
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
        t_start = time.perf_counter()
        img = load_image(image_source)
        img_w, img_h = img.size

        if self.use_mock:
            self.last_timings_ms = {
                "init_ms": 0.0,
                "paddle_ms": 0.0,
                "sort_ms": 0.0,
                "crop_ms": 0.0,
                "vietocr_ms": 0.0,
                "paddle_lines": float(len(DEFAULT_MOCK_LINES)),
                "vietocr_crops": 0.0,
                "img_w": float(img_w),
                "img_h": float(img_h),
            }
            return list(DEFAULT_MOCK_LINES)

        t_init0 = time.perf_counter()
        self._init_paddle()
        self._init_vietocr()
        init_ms = (time.perf_counter() - t_init0) * 1000.0

        img_np = np.array(img)
        raw_entries: List[Dict[str, Any]] = []
        t_pad0 = time.perf_counter()
        with _PADDLE_LOCK:
            result = self._ocr.predict(input=img_np)
        paddle_ms = (time.perf_counter() - t_pad0) * 1000.0
        if result:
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

        if not raw_entries:
            self.last_timings_ms = {
                "init_ms": round(init_ms, 2),
                "paddle_ms": round(paddle_ms, 2),
                "sort_ms": 0.0,
                "crop_ms": 0.0,
                "vietocr_ms": 0.0,
                "paddle_lines": 0.0,
                "vietocr_crops": 0.0,
                "img_w": float(img_w),
                "img_h": float(img_h),
            }
            return _sort_lines_reading_order(raw_entries)

        t_sort0 = time.perf_counter()
        raw_entries = _sort_lines_reading_order(raw_entries)
        sort_ms = (time.perf_counter() - t_sort0) * 1000.0

        crop_ms = 0.0
        vietocr_ms = 0.0
        vietocr_crops = 0
        if self._vietocr is not None and raw_entries:
            t_crop0 = time.perf_counter()
            batch_indices: List[int] = []
            batch_crops: List[Any] = []
            for idx in _select_vietocr_indices(raw_entries):
                entry = raw_entries[idx]
                crop = _crop_bbox(img, entry["bbox"])
                if crop is not None:
                    batch_indices.append(idx)
                    batch_crops.append(crop)
            crop_ms = (time.perf_counter() - t_crop0) * 1000.0
            vietocr_crops = len(batch_crops)

            if batch_crops:
                t_viet0 = time.perf_counter()
                v_results = self._recognize_crops_vietocr_batch(batch_crops)
                vietocr_ms = (time.perf_counter() - t_viet0) * 1000.0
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
        self.last_timings_ms = {
            "init_ms": round(init_ms, 2),
            "paddle_ms": round(paddle_ms, 2),
            "sort_ms": round(sort_ms, 2),
            "crop_ms": round(crop_ms, 2),
            "vietocr_ms": round(vietocr_ms, 2),
            "paddle_lines": float(len(raw_entries)),
            "vietocr_crops": float(vietocr_crops),
            "img_w": float(img_w),
            "img_h": float(img_h),
            "extract_total_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
        }
        return lines

   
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
    """Sort OCR boxes top-to-bottom by vertical row clustering, then left-to-right within each row.

    Clustering consecutive boxes by vertical distance avoids fixed-grid boundary bugs where two
    boxes on the same physical line fall on opposite sides of a `y // row_tol` multiple.
    """
    heights = [m[2] for line in lines if (m := _bbox_metrics(line.get("bbox"))) and m[2] > 0]
    row_tol = max(10.0, (sorted(heights)[len(heights) // 2] * 0.6)) if heights else 15.0

    with_bbox: List[Tuple[float, float, int, Dict[str, Any]]] = []
    without_bbox: List[Dict[str, Any]] = []
    for idx, line in enumerate(lines):
        m = _bbox_metrics(line.get("bbox"))
        if m is None:
            without_bbox.append(line)
        else:
            x_min, y_center, _ = m
            with_bbox.append((y_center, x_min, idx, line))

    with_bbox.sort(key=lambda item: (item[0], item[1], item[2]))

    rows: List[List[Tuple[float, float, int, Dict[str, Any]]]] = []
    row_mean_ys: List[float] = []
    for entry in with_bbox:
        y_center = entry[0]
        if rows and abs(y_center - row_mean_ys[-1]) <= row_tol:
            rows[-1].append(entry)
            row_mean_ys[-1] = sum(item[0] for item in rows[-1]) / len(rows[-1])
        else:
            rows.append([entry])
            row_mean_ys.append(y_center)

    ordered: List[Dict[str, Any]] = []
    for row in rows:
        row.sort(key=lambda item: (item[1], item[2]))
        ordered.extend(item[3] for item in row)
    ordered.extend(without_bbox)
    return ordered
