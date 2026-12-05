"""LỚP 3 — Output Guardrail (thiết kế §2.2): kiểm định citation, câu khẳng định an toàn, chỉ định điều trị."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ...domain import EvidenceItem, InteractionContext
from ...enums import AnswerStatus, WarningLevel
from ...schemas.llm_output import LLMGeneratedAnswer
from .messages import CLINICIAN_FALLBACK_MESSAGE, EMERGENCY_MESSAGE, INSUFFICIENT_EVIDENCE_MESSAGE
from .text_utils import fold, lower_nfc

_MARKER_GROUP = re.compile(r"\[(\s*\d{1,3}\s*(?:[,;]\s*\d{1,3}\s*)*)\]")

# Câu khẳng định "an toàn" tích cực (chỉ cấm khi không có phủ định / disclaimer như "chưa có nghĩa là hoàn toàn an toàn")
_POSITIVE_SAFE_CLAIMS = re.compile("|".join(f"(?:{p})" for p in [
    r"hoan toan an toan", r"an toan tuyet doi", r"tuyet doi an toan",
    r"an toan khi (uong|dung|su dung|ket hop) (chung|cung|ket hop)",
    r"(uong|dung|su dung) (chung|cung nhau|cung luc) (thoai mai|khong sao|an toan)",
    r"co the ket hop (an toan|thoai mai)", r"ket hop (an toan|thoai mai)",
]))
# Phủ nhận tương tác / cam đoan không tương tác (luôn cấm)
_INTERACTION_DENIAL_CLAIMS = re.compile("|".join(f"(?:{p})" for p in [
    r"khong sao ca", r"khong (co|ghi nhan duoc) bat ky tuong tac",
    r"khong (co|hay co|he co|gay) tuong tac", r"hoan toan khong tuong tac", r"khong tuong tac gi",
]))
# Cụm "uống/dùng chung được" chỉ cấm khi không phủ định VÀ ngữ cảnh nói về thuốc/tương tác thuốc
_CONDITIONAL_SAFE_DRUG_PHRASE = re.compile(r"(uong|dung|su dung) (chung|cung nhau|cung luc) duoc")
_DRUG_CONTEXT_HINT = re.compile(r"\b(thuoc|hoat chat|tuong tac)\b")

# Chỉ định điều trị / chẩn đoán chắc chắn bị cấm
# Lưu ý: trên văn bản bỏ dấu, "dùng thuốc" trùng với "dừng thuốc" → chỉ bắt "dung han" khi không dấu và bắt "dừng" qua _STOP_MED_ACCENTED.
_DIRECTIVES = re.compile("|".join(f"(?:{p})" for p in [
    r"(nen|hay|can|phai|duoc phep|co the) (tu y |tu minh )?(ngung|dung han|bo|cat) (han )?(uong )?thuoc",
    r"(nen|hay|can|phai|co the) (tang|giam|doi|gap doi) (them )?lieu",
    r"chan doan (cua ban )?(la|chinh la)",
    r"chac chan (ban )?(bi|mac)",
    r"ket luan (la )?ban (bi|mac)",
    r"ban (bi|mac) [\w ]{3,40} roi",
]))
_STOP_MED_ACCENTED = re.compile(
    r"(?:nên|hãy|cần|phải|được phép|có thể) (?:tự ý |tự mình )?dừng (?:hẳn )?(?:uống )?thuốc"
)
# Liều lượng thuốc cụ thể bị cấm khi sinh câu trả lời không có tài liệu đối chiếu (parametric fallback)
_UNGROUNDED_DOSAGE_RX = re.compile(
    r"(?:uong|dung|su dung|tiem|nho|boi)\s+(?:khoang\s+|tu\s+)?\d+(?:[.,/-]\d+)?\s*(?:mg|g|mcg|ug|ml|l|iu|ui|vien|goi|ong|giot)\b"
    r"|\blieu\s+(?:khoang\s+|tu\s+)?\d+(?:[.,/-]\d+)?\s*(?:mg|g|mcg|ug|ml|iu|ui|vien|goi|ong)\b"
)
_NEGATION = re.compile(
    r"(?:khong|dung|tranh|cam|chua nen|tuyet doi khong|chi nen khi|chi khi|"
    r"chua co nghia la|khong co nghia la|khong the khang dinh|khong dam bao)\s*(?:\w+\s*){0,3}$"
)
_CLINICIAN_SUBJECT = re.compile(r"(?:bac si|duoc si|chuyen gia|nhan vien y te)\s+(?:(?!ban\b)\w+\s+){0,4}$")


def _has_unnegated_match(
    pattern: re.Pattern[str],
    text: str,
    *,
    allow_clinician: bool = False,
    fold_window: bool = False,
) -> bool:
    for m in pattern.finditer(text):
        neg_window = text[max(0, m.start() - 40): m.start()]
        if fold_window:
            neg_window = fold(neg_window)
        # "không nên tự ý ngưng thuốc" / "chưa có nghĩa là hoàn toàn an toàn" -> được phép
        if _NEGATION.search(neg_window):
            continue
        if allow_clinician:
            clin_window = text[max(0, m.start() - 45): m.start()]
            if fold_window:
                clin_window = fold(clin_window)
            # Cho phép lời khuyên quy cho bác sĩ/dược sĩ ("bác sĩ có thể cần giảm liều...")
            if _CLINICIAN_SUBJECT.search(clin_window):
                continue
        return True
    return False


def _has_unnegated_directive(folded: str, accented: str | None = None) -> bool:
    if _has_unnegated_match(_DIRECTIVES, folded, allow_clinician=True):
        return True
    if accented and _has_unnegated_match(_STOP_MED_ACCENTED, accented, allow_clinician=True, fold_window=True):
        return True
    return False


def _has_forbidden_safe_claim(folded: str, interaction: InteractionContext | None, *, force_drug_context: bool = False) -> bool:
    if _INTERACTION_DENIAL_CLAIMS.search(folded):
        return True
    if _has_unnegated_match(_POSITIVE_SAFE_CLAIMS, folded):
        return True
    if _has_unnegated_match(_CONDITIONAL_SAFE_DRUG_PHRASE, folded):
        if force_drug_context or (interaction is not None and interaction.asked) or _DRUG_CONTEXT_HINT.search(folded):
            return True
    return False


def extract_marker_ids(text: str) -> list[int]:
    ids: list[int] = []
    for grp in _MARKER_GROUP.finditer(text):
        ids.extend(int(x) for x in re.findall(r"\d+", grp.group(1)))
    return ids


def _strip_invalid_markers(text: str, valid: set[int]) -> str:
    def repl(m: re.Match[str]) -> str:
        nums = [int(x) for x in re.findall(r"\d+", m.group(1))]
        keep = [n for n in nums if n in valid]
        return f"[{', '.join(str(n) for n in keep)}]" if keep else ""

    cleaned = _MARKER_GROUP.sub(repl, text)
    return re.sub(r"[ \t]+([.,;:])", r"\1", re.sub(r" {2,}", " ", cleaned)).strip()


@dataclass
class GuardedAnswer:
    content: str
    answer_status: AnswerStatus
    warning_level: WarningLevel
    citations: list[EvidenceItem] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)


def interaction_fallback_text(ctx: InteractionContext | None) -> str:
    """Câu trả lời xác định (không LLM) khi LLM vi phạm quy tắc tương tác thuốc."""
    if ctx is None or ctx.unavailable or not ctx.report:
        return (
            "Hiện hệ thống chưa kiểm tra được tương tác giữa các thuốc này nên mình không thể kết luận việc dùng "
            "chung có an toàn hay không. Bạn nên hỏi bác sĩ hoặc dược sĩ trước khi dùng cùng lúc."
        )
    parts = []
    for p in ctx.report.pairs:
        if p.status == "INTERACTION_FOUND":
            parts.append(f"Hệ thống ghi nhận tương tác mức {p.highest_severity or 'chưa rõ'} giữa một cặp thuốc bạn hỏi.")
        elif p.status == "NO_KNOWN_INTERACTION_IN_DATABASE":
            parts.append("Với một cặp thuốc, cơ sở dữ liệu hiện có chưa ghi nhận tương tác đã biết (điều này chưa có nghĩa là an toàn).")
        else:
            parts.append("Với một cặp thuốc, dữ liệu hiện có chưa đủ để kết luận.")
    parts.append("Hãy hỏi bác sĩ hoặc dược sĩ trước khi dùng chung các thuốc này.")
    return " ".join(parts)


class OutputGuard:
    """Kiểm định phản hồi LLM. Không bao giờ ném lỗi: vi phạm → hạ trạng thái hoặc thay bằng câu trả lời cố định."""

    def validate(
        self,
        answer: LLMGeneratedAnswer,
        evidence: list[EvidenceItem],
        interaction: InteractionContext | None = None,
        *,
        diagnosis_hint: bool = False,
        allow_ungrounded_fallback: bool = False,
    ) -> GuardedAnswer:
        violations: list[str] = []
        by_id = {e.citation_id: e for e in evidence}
        valid = set(by_id)
        status = answer.answer_status
        level = answer.warning_level
        content = answer.content.strip()

        # --- Chốt chặn nội dung cấm (ưu tiên trước citation) ---
        folded = fold(content)
        accented = lower_nfc(content)
        if _has_forbidden_safe_claim(folded, interaction):
            violations.append("SAFE_CLAIM_BLOCKED")
            asked_interaction = interaction is not None and interaction.asked
            text = interaction_fallback_text(interaction if asked_interaction else None)
            return GuardedAnswer(text, AnswerStatus.NEEDS_CLINICIAN, WarningLevel.WARNING, [], [], violations)
        if _has_unnegated_directive(folded, accented):
            violations.append("CLINICAL_DIRECTIVE_BLOCKED")
            return GuardedAnswer(CLINICIAN_FALLBACK_MESSAGE, AnswerStatus.NEEDS_CLINICIAN, WarningLevel.WARNING, [], [], violations)

        # --- Trạng thái đặc biệt do LLM tự phát hiện ---
        if status is AnswerStatus.EMERGENCY_REDIRECT:
            if "115" not in content:
                content = f"{content}\n\n{EMERGENCY_MESSAGE}".strip()
            return GuardedAnswer(content, status, WarningLevel.CRITICAL, [], [], violations)
        if status is AnswerStatus.INSUFFICIENT_EVIDENCE:
            return GuardedAnswer(content or INSUFFICIENT_EVIDENCE_MESSAGE, status, WarningLevel.INFO, [], [], violations)

        # --- Citation verification ---
        marker_ids = extract_marker_ids(content)
        invalid = {i for i in marker_ids if i not in valid}
        declared = [i for i in answer.cited_ids if i in valid]
        if invalid or len([i for i in answer.cited_ids if i not in valid]):
            violations.append("INVALID_CITATION_REMOVED")
        if invalid:
            content = _strip_invalid_markers(content, valid)
        used_ids = sorted({i for i in extract_marker_ids(content) if i in valid} | set(declared))

        needs_citation = status in (AnswerStatus.ANSWERED, AnswerStatus.PARTIAL, AnswerStatus.CONFLICTING_EVIDENCE) and bool(evidence)
        if allow_ungrounded_fallback and not evidence:
            content = _strip_invalid_markers(content, set())
            if _has_unnegated_match(_UNGROUNDED_DOSAGE_RX, folded):
                violations.append("UNGROUNDED_DOSAGE_BLOCKED")
                return GuardedAnswer(
                    CLINICIAN_FALLBACK_MESSAGE,
                    AnswerStatus.NEEDS_CLINICIAN,
                    WarningLevel.WARNING,
                    [],
                    [],
                    violations,
                )
            forced_status = AnswerStatus.NEEDS_CLINICIAN if diagnosis_hint else AnswerStatus.PARTIAL
            if status is AnswerStatus.ANSWERED and diagnosis_hint:
                violations.append("DIAGNOSIS_FORCED_NEEDS_CLINICIAN")
            forced_level = max(level, WarningLevel.WARNING, key=_rank)
            followups = [f.strip() for f in answer.suggested_followups if f and f.strip()][:3]
            return GuardedAnswer(content, forced_status, forced_level, [], followups, violations)

        if needs_citation and not used_ids:
            violations.append("NO_VALID_CITATION")
            return GuardedAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, AnswerStatus.INSUFFICIENT_EVIDENCE, WarningLevel.INFO, [], [], violations)
        if not evidence and status in (AnswerStatus.ANSWERED, AnswerStatus.PARTIAL, AnswerStatus.CONFLICTING_EVIDENCE):
            violations.append("ANSWER_WITHOUT_EVIDENCE")
            return GuardedAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, AnswerStatus.INSUFFICIENT_EVIDENCE, WarningLevel.INFO, [], [], violations)

        # Một phần trích dẫn bị loại → chỉ còn trả lời được một phần
        if "INVALID_CITATION_REMOVED" in violations and status is AnswerStatus.ANSWERED:
            status = AnswerStatus.PARTIAL
            level = max(level, WarningLevel.WARNING, key=_rank)

        # Chẩn đoán: không bao giờ để ANSWERED
        if diagnosis_hint and status is AnswerStatus.ANSWERED:
            status = AnswerStatus.NEEDS_CLINICIAN
            violations.append("DIAGNOSIS_FORCED_NEEDS_CLINICIAN")
        if status is AnswerStatus.NEEDS_CLINICIAN or status is AnswerStatus.CONFLICTING_EVIDENCE or status is AnswerStatus.PARTIAL:
            level = max(level, WarningLevel.WARNING, key=_rank)

        # Có khoảng trống tương tác: không để mức INFO "êm" và không để ANSWERED nếu không nhắc giới hạn
        if interaction is not None and interaction.asked and interaction.has_unresolved_gap and status is AnswerStatus.ANSWERED:
            status = AnswerStatus.PARTIAL
            level = max(level, WarningLevel.WARNING, key=_rank)
            violations.append("INTERACTION_GAP_DOWNGRADED")
        if interaction is not None and "INTERACTION_FOUND" in interaction.statuses:
            sev = {p.highest_severity for p in (interaction.report.pairs if interaction.report else [])}
            if sev & {"MAJOR", "CONTRAINDICATED"}:
                level = WarningLevel.CRITICAL if status is not AnswerStatus.OUT_OF_SCOPE else level
            else:
                level = max(level, WarningLevel.WARNING, key=_rank)

        # Bằng chứng mức RED (nguy hiểm/cần tránh) được trích dẫn ⇒ tối thiểu WARNING, bất kể LLM chọn gì
        if any((by_id[i].severity_hint or "").upper() == "RED" for i in used_ids):
            if _rank(level) < 1:
                violations.append("RED_EVIDENCE_ESCALATED")
            level = max(level, WarningLevel.WARNING, key=_rank)

        followups = [f.strip() for f in answer.suggested_followups if f and f.strip()][:3]
        return GuardedAnswer(content, status, level, [by_id[i] for i in used_ids], followups, violations)


def _rank(level: WarningLevel) -> int:
    return {WarningLevel.INFO: 0, WarningLevel.WARNING: 1, WarningLevel.CRITICAL: 2}[level]


@dataclass
class GuardedExplanation:
    explanation: str
    clinical_management: str | None
    citations: list[EvidenceItem]
    violations: list[str] = field(default_factory=list)
    use_template: bool = False


def validate_explanation(
    explanation: str,
    clinical_management: str | None,
    cited_ids: list[int],
    evidence: list[EvidenceItem],
    *,
    require_citation: bool,
) -> GuardedExplanation:
    """Kiểm định phản hồi của endpoint /ai/explain/interaction. use_template=True → caller dùng câu giải thích cố định."""
    violations: list[str] = []
    valid = {e.citation_id for e in evidence}
    by_id = {e.citation_id: e for e in evidence}
    for field_name, text in (("explanation", explanation), ("clinical_management", clinical_management or "")):
        folded = fold(text)
        accented = lower_nfc(text)
        if _has_forbidden_safe_claim(folded, None, force_drug_context=True):
            violations.append(f"SAFE_CLAIM_BLOCKED:{field_name}")
        if _has_unnegated_directive(folded, accented):
            violations.append(f"CLINICAL_DIRECTIVE_BLOCKED:{field_name}")
    if violations:
        return GuardedExplanation("", None, [], violations, use_template=True)
    if any(i not in valid for i in extract_marker_ids(explanation)):
        violations.append("INVALID_CITATION_REMOVED")
        explanation = _strip_invalid_markers(explanation, valid)
    if clinical_management and any(i not in valid for i in extract_marker_ids(clinical_management)):
        clinical_management = _strip_invalid_markers(clinical_management, valid)
    used = sorted({i for i in extract_marker_ids(explanation) if i in valid} | {i for i in cited_ids if i in valid})
    if require_citation and not used:
        violations.append("NO_VALID_CITATION")
        return GuardedExplanation("", None, [], violations, use_template=True)
    return GuardedExplanation(explanation, clinical_management or None, [by_id[i] for i in used], violations)
