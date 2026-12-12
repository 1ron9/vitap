"""M3. Vision-Language Model (VLM) for Handwriting & Mixed Prescription Recognition."""

import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Union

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
        candidates = self._build_candidate_models()
        tried: Set[str] = set()
        last_exc: Optional[Exception] = None

        def _attempt_list(model_names: List[str]) -> Optional[Dict[str, Any]]:
            nonlocal last_exc
            if not model_names:
                return None
            per_attempt_timeout = min(self.timeout_seconds, max(30, 480 // max(1, len(model_names))))
            for candidate in model_names:
                if candidate in tried or candidate in _UNAVAILABLE_MODELS:
                    continue
                tried.add(candidate)
                for attempt in range(3):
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
                            if attempt < 2:
                                backoff = (1.5 * (2 ** attempt)) + random.uniform(0.1, 0.6)
                                time.sleep(backoff)
                                continue
                            break
                        raise
            return None

        result = _attempt_list(candidates)
        if result is not None:
            return result

        # Auto-discover live Flash models once if all configured candidates failed with 404/429/503
        discovered = [m for m in _discover_flash_models(genai) if m not in tried and m not in _UNAVAILABLE_MODELS]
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