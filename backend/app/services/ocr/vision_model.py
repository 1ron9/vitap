"""M3. Vision-Language Model (VLM) for Handwriting & Mixed Prescription Recognition."""

from collections import deque
from datetime import datetime, timezone
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from .preprocessing import load_image

SYSTEM_PROMPT = """Bạn là hệ thống AI chuyên nhận dạng đơn thuốc y tế Việt Nam (chữ in và chữ viết tay bác sĩ).
Hãy đọc ảnh đơn thuốc và trích xuất chính xác sang định dạng JSON theo cấu trúc sau:
{
  "prescription_code": "Mã đơn thuốc nếu có hoặc null",
  "facility_name": "Tên bệnh viện/phòng khám hoặc null",
  "diagnosis": "Chẩn đoán bệnh hoặc null",
  "raw_text": "Toàn bộ văn bản đọc được trên đơn theo đúng thứ tự từ trên xuống dưới, không tóm tắt hay bỏ bớt dòng",
  "medications": [
    {
      "drug_name": "Tên thuốc đúng nguyên văn như in trên đơn (GIỮ NGUYÊN số định danh trong tên biệt dược như 'LENINARTO 10', 'KAVASDIN 5', 'NOVOXIM-500' và GIỮ NGUYÊN phần tên trong ngoặc như 'Atorvastatin (Atoris)', 'Cefalexin (Firstlexin 500)'; chỉ tách phần định lượng có đơn vị như 500mg, 0,5g, 10mg sang trường strength)",
      "strength": "Hàm lượng kèm đơn vị (VD: 20mg, 500mg, 0,5g, 40mg+12,5mg) hoặc null",
      "quantity": 6,
      "unit": "Đơn vị (VD: Viên, Hộp, Gói, Ống)",
      "instructions": "Hướng dẫn uống đúng theo đơn (ngăn cách các buổi bằng dấu phẩy, VD: 'Sáng 1 Viên, Chiều 1 Viên')",
      "confidence": 0.95
    }
  ]
}
Quy tắc bắt buộc:
- Tuyệt đối KHÔNG tự rút gọn tên biệt dược, KHÔNG xóa hậu tố số gắn liền tên thương mại (VD: giữ 'LENINARTO 10', 'NOVOXIM-500'), và KHÔNG xóa tên biệt dược trong ngoặc đơn (VD: giữ 'Metformin (Metformin 500)', 'Loxoprofen (Mezafen)').
- Giải nghĩa chữ viết tắt y khoa phổ biến: 'v' -> 'Viên', 'ng' -> 'ngày', 'u' -> 'uống', 'S-T-C' -> 'Sáng - Trưa - Chiều'.
- Không tự suy diễn thêm thuốc không có trên đơn. Nếu chữ viết tay mờ không rõ, giảm điểm confidence (< 0.7).
- Chỉ trả về chuỗi JSON hợp lệ, không kèm markdown giải thích."""


DEFAULT_MOCK_VLM_RESPONSE: Dict[str, Any] = {
    "prescription_code": "M.1457500.1108",
    "facility_name": "Phòng khám Đa khoa",
    "diagnosis": "Viêm dạ dày - Nhiễm khuẩn hô hấp",
    "raw_text": (
        "Đơn thuốc M.1457500.1108\n"
        "1. Omeprazole 20mg (uống trước khi ăn 30 phút) - SL: 6 Viên\n"
        "2. Erythromycin 500mg - SL: 1 Viên\n"
        "3. Canxi D3 K2 - SL: 1 Hộp\n"
        "4. Augmentine 375mg - SL: 1 Viên"
    ),
    "medications": [
        {
            "drug_name": "Omeprazole",
            "strength": "20mg",
            "quantity": 6,
            "unit": "Viên",
            "instructions": "uống trước khi ăn 30 phút",
            "confidence": 0.96,
        },
        {
            "drug_name": "Erythromycin",
            "strength": "500mg",
            "quantity": 1,
            "unit": "Viên",
            "instructions": None,
            "confidence": 0.94,
        },
        {
            "drug_name": "Canxi D3 K2",
            "strength": None,
            "quantity": 1,
            "unit": "Hộp",
            "instructions": None,
            "confidence": 0.95,
        },
        {
            "drug_name": "Augmentine",
            "strength": "375mg",
            "quantity": 1,
            "unit": "Viên",
            "instructions": None,
            "confidence": 0.91,
        },
    ],
}


def _resolve_gemini_api_key() -> str:
    env_key = os.environ.get("GEMINI_API_KEY", "")
    if env_key:
        return env_key
    try:
        from app.core.config import settings
        return settings.GEMINI_API_KEY
    except Exception:
        return ""


_UNAVAILABLE_MODELS: Set[str] = set()
_DISCOVERED_FLASH_MODELS: Optional[List[str]] = None
_DEFAULT_ROLLING_ALIASES = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
)


class VlmQuotaExceededError(RuntimeError):
    """Raised when the local VLM API budget guard (per-minute or daily quota) is exhausted."""


class VlmBudgetGuard:
    """Thread-safe sliding-window rate limiter & UTC daily budget cap for VLM API calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._minute_calls: deque[float] = deque()
        self._day_key: str = ""
        self._day_count: int = 0

    def try_acquire(self, max_per_minute: int, max_per_day: int) -> Tuple[bool, Optional[str]]:
        now = time.monotonic()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if self._day_key != today:
                self._day_key = today
                self._day_count = 0
            cutoff = now - 60.0
            while self._minute_calls and self._minute_calls[0] < cutoff:
                self._minute_calls.popleft()
            if max_per_minute > 0 and len(self._minute_calls) >= max_per_minute:
                return False, f"vlm_rpm_limit:{max_per_minute}"
            if max_per_day > 0 and self._day_count >= max_per_day:
                return False, f"vlm_daily_quota:{max_per_day}"
            self._minute_calls.append(now)
            self._day_count += 1
            return True, None

    def reset(self) -> None:
        with self._lock:
            self._minute_calls.clear()
            self._day_key = ""
            self._day_count = 0


_VLM_BUDGET_GUARD = VlmBudgetGuard()
_TEXT_LLM_BUDGET_GUARD = VlmBudgetGuard()

TEXT_PARSER_SYSTEM_PROMPT = """Bạn là hệ thống trích xuất dữ liệu đơn thuốc y tế Việt Nam từ văn bản OCR thô (raw_text).
Hãy đọc văn bản OCR thô bên dưới (có thể đến từ đơn dạng bảng nhiều cột hoặc không đánh số thứ tự) và chuyển đổi chính xác sang JSON theo cấu trúc:
{
  "prescription_code": "Mã đơn thuốc nếu có hoặc null",
  "facility_name": "Tên bệnh viện/phòng khám hoặc null",
  "diagnosis": "Chẩn đoán bệnh hoặc null",
  "medications": [
    {
      "drug_name": "Tên thuốc đúng theo văn bản (giữ hậu tố biệt dược và tên trong ngoặc; tách phần định lượng có đơn vị như 500mg, 150mg+20mg sang strength)",
      "strength": "Hàm lượng kèm đơn vị hoặc null",
      "quantity": 10,
      "unit": "Đơn vị (Viên, Hộp, Gói, Ống, Lọ, Chai, Tuýp, Vỉ) hoặc null",
      "instructions": "Hướng dẫn uống đúng theo văn bản hoặc null",
      "confidence": 0.9
    }
  ]
}
Quy tắc bắt buộc:
- CHỈ trích xuất các thuốc thực sự có mặt trong văn bản OCR cung cấp; tuyệt đối KHÔNG tự bịa thêm thuốc hoặc liều dùng.
- Loại bỏ các dòng hành chính, kết quả cận lâm sàng/xét nghiệm, lời dặn cuối đơn và chữ ký bác sĩ khỏi danh sách thuốc.
- Chỉ trả về chuỗi JSON hợp lệ, không kèm markdown giải thích."""


def _resolve_fallback_models() -> List[str]:
    raw = os.environ.get("GEMINI_VISION_FALLBACK_MODELS", "")
    if not raw:
        try:
            from app.core.config import settings
            raw = getattr(settings, "GEMINI_VISION_FALLBACK_MODELS", "") or ""
        except Exception:
            raw = ""
    return [item.strip() for item in raw.split(",") if item.strip()]


def _model_version_sort_key(name: str) -> tuple:
    match = re.search(r"gemini-(\d+)(?:\.(\d+))?", name.lower())
    major = int(match.group(1)) if match else 0
    minor = int(match.group(2)) if (match and match.group(2)) else 0
    is_lite = 1 if "lite" in name.lower() else 0
    return (major, minor, is_lite, name)


def _discover_flash_models(genai: Any) -> List[str]:
    global _DISCOVERED_FLASH_MODELS
    if _DISCOVERED_FLASH_MODELS is not None:
        return list(_DISCOVERED_FLASH_MODELS)
    discovered: List[str] = []
    try:
        for m in genai.list_models():
            methods = getattr(m, "supported_generation_methods", None) or []
            if "generateContent" not in methods:
                continue
            raw_name = str(getattr(m, "name", "") or "")
            short = raw_name.removeprefix("models/").strip()
            low = short.lower()
            if "flash" not in low:
                continue
            if any(bad in low for bad in ("embedding", "aqa", "tts", "audio", "image-generation", "thinking")):
                continue
            if short not in discovered:
                discovered.append(short)
        discovered.sort(key=_model_version_sort_key, reverse=True)
    except Exception:
        discovered = []
    _DISCOVERED_FLASH_MODELS = discovered
    return list(discovered)


class VisionModelEngine:
    """Gemini Vision client for handwritten and mixed prescription images."""

    def __init__(
        self,
        provider: str = "gemini",
        model_name: Optional[str] = None,
        api_key: Optional[str] = None,
        use_mock: bool = False,
        
    ):
        from app.core.config import settings

        self.last_used_model: Optional[str] = None
        self.provider = provider.lower()
        self.model_name = model_name or settings.GEMINI_VISION_MODEL
        self.api_key = api_key or _resolve_gemini_api_key()
        self.use_mock = use_mock
        self.timeout_seconds = settings.OCR_TIMEOUT_SECONDS

    def analyze_image(self, image_source: Union[str, Path, Any]) -> Dict[str, Any]:
        """Send image to VLM and return parsed dictionary."""
        img = load_image(image_source)

        if self.use_mock:
            return dict(DEFAULT_MOCK_VLM_RESPONSE)

        provider = self.provider
        if provider != "gemini":
            raise ValueError(f"Unsupported OCR provider: {self.provider!r}. Only 'gemini' is supported.")
        if not self.api_key or self.api_key == "your_gemini_api_key_here":
            raise RuntimeError("GEMINI_API_KEY is required for handwritten and mixed OCR")
        from app.core.config import settings
        allowed, limit_reason = _VLM_BUDGET_GUARD.try_acquire(
            max_per_minute=int(getattr(settings, "OCR_VLM_MAX_CALLS_PER_MINUTE", 10)),
            max_per_day=int(getattr(settings, "OCR_VLM_DAILY_QUOTA", 200)),
        )
        if not allowed:
            raise VlmQuotaExceededError(f"VLM budget limit reached ({limit_reason})")
        return self._call_gemini(img)

    def _build_candidate_models(self) -> List[str]:
        raw_candidates: List[str] = [self.model_name, *_resolve_fallback_models(), *_DEFAULT_ROLLING_ALIASES]
        candidates: List[str] = []
        for name in raw_candidates:
            if name and name not in candidates and name not in _UNAVAILABLE_MODELS:
                candidates.append(name)
        return candidates

    def _call_gemini(self, img) -> Dict[str, Any]:
        import google.generativeai as genai

        genai.configure(api_key=self.api_key)
        candidates = self._build_candidate_models()[:2]
        tried: Set[str] = set()
        last_exc: Optional[Exception] = None
        total_deadline_s = max(5.0, min(float(self.timeout_seconds), 25.0))
        deadline = time.monotonic() + total_deadline_s

        def _attempt_list(model_names: List[str]) -> Optional[Dict[str, Any]]:
            nonlocal last_exc
            if not model_names:
                return None
            for candidate in model_names:
                remaining = deadline - time.monotonic()
                if remaining <= 1.0:
                    last_exc = TimeoutError(f"VLM total deadline ({total_deadline_s:.1f}s) exceeded")
                    return None
                if candidate in tried or candidate in _UNAVAILABLE_MODELS:
                    continue
                tried.add(candidate)
                for attempt in range(2):
                    remaining = deadline - time.monotonic()
                    if remaining <= 1.0:
                        last_exc = TimeoutError(f"VLM total deadline ({total_deadline_s:.1f}s) exceeded")
                        return None
                    per_attempt_timeout = min(15.0, remaining)
                    try:
                        model = genai.GenerativeModel(candidate, system_instruction=SYSTEM_PROMPT)
                        response = model.generate_content(
                            [img],
                            generation_config={
                                "response_mime_type": "application/json",
                                "temperature": 0.0,
                            },
                            request_options={"timeout": per_attempt_timeout, "retry": None},
                        )
                        raw_text = self._extract_response_text(response)
                        parsed = self._clean_and_parse_json(raw_text)
                        self.last_used_model = candidate
                        return self._sanitize_vlm_payload(parsed)
                    except Exception as exc:
                        last_exc = exc
                        msg = str(exc).lower()
                        if any(code in msg for code in ("404", "not found")):
                            _UNAVAILABLE_MODELS.add(candidate)
                            break
                        if any(code in msg for code in ("429", "quota", "resourceexhausted", "503", "unavailable", "deadline", "timed out")):
                            rem_after = deadline - time.monotonic()
                            if attempt < 1 and rem_after > 2.5:
                                backoff = min(1.2, rem_after - 1.5)
                                time.sleep(max(0.1, backoff))
                                continue
                            break
                        raise
            return None

        result = _attempt_list(candidates)
        if result is not None:
            return result

        # Auto-discover at most 1 live Flash model if configured candidates failed and deadline permits
        if (deadline - time.monotonic()) > 3.0:
            discovered = [m for m in _discover_flash_models(genai) if m not in tried and m not in _UNAVAILABLE_MODELS][:1]
            result = _attempt_list(discovered)
            if result is not None:
                return result

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Gemini Vision call failed")

    @staticmethod
    def _extract_response_text(response: Any) -> str:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            raise RuntimeError("VLM_EMPTY_OR_SAFETY_BLOCKED")
        try:
            text = response.text
        except ValueError as exc:
            raise RuntimeError("VLM_SAFETY_BLOCKED") from exc
        if not text or not text.strip():
            raise RuntimeError("VLM_EMPTY_RESPONSE")
        return text

    @staticmethod
    def _clean_and_parse_json(raw_output: str) -> Dict[str, Any]:
        cleaned = raw_output.strip()
        if cleaned.startswith("```"):
            lines = [line for line in cleaned.splitlines() if not line.strip().startswith("```")]
            cleaned = "\n".join(lines).strip()
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
        data = json.loads(cleaned)
        if not isinstance(data, dict):
            raise ValueError("VLM response is not a JSON object")
        return data

    @staticmethod
    def _sanitize_vlm_payload(data: Dict[str, Any]) -> Dict[str, Any]:
        if data.get("raw_text") is None:
            data["raw_text"] = ""
        cleaned_meds = []
        for med in data.get("medications") or []:
            if not isinstance(med, dict):
                continue
            name = str(med.get("drug_name") or "").strip()
            if not name:
                continue
            qty = med.get("quantity")
            if isinstance(qty, (int, float)) and not isinstance(qty, bool) and qty >= 1:
                qty = int(qty)
            else:
                qty = None
            conf = med.get("confidence")
            if isinstance(conf, (int, float)) and not isinstance(conf, bool):
                conf = max(0.0, min(1.0, float(conf)))
            else:
                conf = 1.0
            cleaned_meds.append({
                "drug_name": name,
                "strength": str(med["strength"]).strip() if med.get("strength") else None,
                "quantity": qty,
                "unit": str(med["unit"]).strip() if med.get("unit") else None,
                "instructions": str(med["instructions"]).strip() if med.get("instructions") else None,
                "confidence": conf,
            })
        data["medications"] = cleaned_meds
        return data


class TextLlmParserEngine:
    """Tier-2 lightweight Text-LLM parser: converts clean OCR raw_text -> structured prescription JSON.

    Used when local OCR text is clear (high line confidence) but regex fails due to unfamiliar
    hospital table layouts or structural anomalies — ~5-10x cheaper and faster than sending
    the full prescription image to VisionModelEngine.
    """

    def __init__(
        self,
        provider: str = "gemini",
        model_name: Optional[str] = None,
        api_key: Optional[str] = None,
        use_mock: bool = False,
    ):
        from app.core.config import settings

        self.last_used_model: Optional[str] = None
        self.provider = provider.lower()
        self.model_name = model_name or getattr(settings, "GEMINI_MODEL", "gemini-3.1-flash-lite")
        self.api_key = api_key or _resolve_gemini_api_key()
        self.use_mock = use_mock
        self.timeout_seconds = max(5.0, min(15.0, float(getattr(settings, "OCR_TIMEOUT_SECONDS", 30.0)) / 2.0))

    def parse_raw_text(self, raw_text: str) -> Dict[str, Any]:
        """Parse OCR raw_text into a sanitized PrescriptionData-compatible dictionary."""
        if not raw_text or not raw_text.strip():
            raise ValueError("raw_text is empty")

        if self.use_mock:
            out = dict(DEFAULT_MOCK_VLM_RESPONSE)
            out["raw_text"] = raw_text
            return out

        if self.provider != "gemini":
            raise ValueError(f"Unsupported Text-LLM provider: {self.provider!r}. Only 'gemini' is supported.")
        if not self.api_key or self.api_key == "your_gemini_api_key_here":
            raise RuntimeError("GEMINI_API_KEY is required for Text-LLM fallback parser")

        from app.core.config import settings

        rpm_cap = max(20, int(getattr(settings, "OCR_VLM_MAX_CALLS_PER_MINUTE", 10)) * 3)
        daily_cap = max(500, int(getattr(settings, "OCR_VLM_DAILY_QUOTA", 200)) * 3)
        allowed, limit_reason = _TEXT_LLM_BUDGET_GUARD.try_acquire(
            max_per_minute=rpm_cap,
            max_per_day=daily_cap,
        )
        if not allowed:
            raise VlmQuotaExceededError(f"Text-LLM budget limit reached ({limit_reason})")

        parsed = self._call_gemini_text(raw_text)
        parsed["raw_text"] = raw_text
        return VisionModelEngine._sanitize_vlm_payload(parsed)

    def _build_candidate_models(self) -> List[str]:
        candidates: List[str] = []
        for name in (self.model_name, *_DEFAULT_ROLLING_ALIASES):
            if name and name not in candidates and name not in _UNAVAILABLE_MODELS:
                candidates.append(name)
        return candidates

    def _call_gemini_text(self, raw_text: str) -> Dict[str, Any]:
        import google.generativeai as genai

        genai.configure(api_key=self.api_key)
        candidates = self._build_candidate_models()[:2]
        last_exc: Optional[Exception] = None
        prompt = f"Văn bản OCR thô của đơn thuốc:\n---\n{raw_text.strip()}\n---"
        total_deadline_s = max(3.0, min(float(self.timeout_seconds), 12.0))
        deadline = time.monotonic() + total_deadline_s

        for candidate in candidates:
            for attempt in range(2):
                remaining = deadline - time.monotonic()
                if remaining <= 1.0:
                    last_exc = TimeoutError(f"Text-LLM total deadline ({total_deadline_s:.1f}s) exceeded")
                    break
                try:
                    model = genai.GenerativeModel(candidate, system_instruction=TEXT_PARSER_SYSTEM_PROMPT)
                    response = model.generate_content(
                        prompt,
                        generation_config={
                            "response_mime_type": "application/json",
                            "temperature": 0.0,
                        },
                        request_options={"timeout": min(8.0, remaining), "retry": None},
                    )
                    text_out = VisionModelEngine._extract_response_text(response)
                    parsed = VisionModelEngine._clean_and_parse_json(text_out)
                    self.last_used_model = candidate
                    return parsed
                except Exception as exc:
                    last_exc = exc
                    msg = str(exc).lower()
                    if any(code in msg for code in ("404", "not found")):
                        _UNAVAILABLE_MODELS.add(candidate)
                        break
                    if any(code in msg for code in ("429", "quota", "resourceexhausted", "503", "unavailable", "deadline", "timed out")):
                        rem_after = deadline - time.monotonic()
                        if attempt < 1 and rem_after > 2.0:
                            time.sleep(min(0.8, rem_after - 1.2))
                            continue
                        break
                    raise

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Gemini Text-LLM parser call failed")