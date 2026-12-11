"""A bounded retrieve, check, and rewrite loop for explicit numeric-range questions."""

import re
from decimal import Decimal
from typing import Any

from backend.services.document_index import retrieve_document


_RANGE_QUESTION = re.compile(r"取值范围|数值范围|分数范围|上下限|最小.{0,5}最大|\brange\b", re.I)
_FIELD = re.compile(r"\b[A-Z]{1,8}[0-9]{1,4}\b", re.I)
_ALIASES = (
    (("期末总成绩", "期末总分", "最终成绩", "final grade", "final year grade"), "final grade"),
    (("第一阶段成绩", "first period grade"), "first period grade"),
    (("第二阶段成绩", "second period grade"), "second period grade"),
    (("学生年龄", "student age", "student's age"), "student age"),
    (("缺课次数", "缺勤次数", "school absences"), "school absences"),
)
_NUMBER = r"[+−-]?\d+(?:\.\d+)?"
_BOUNDS = re.compile(rf"(?<![\d.])({_NUMBER})\s*(?:to\b|至|到|[–—~～-])\s*({_NUMBER})(?![\d.])", re.I)
_QUALIFIER = re.compile(r"(?:\b(?:from|range|between|numeric)\b|范围|区间|从|介于)", re.I)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _normalized(value: str) -> str:
    return re.sub(r"['’]s\b", "", value.casefold())


def _subject(query: str) -> tuple[tuple[str, ...], str] | None:
    if not _RANGE_QUESTION.search(query):
        return None
    field = _FIELD.search(query)
    if field:
        return (field.group().casefold(),), field.group()
    normalized = _normalized(query)
    for aliases, rewrite in _ALIASES:
        if any(_normalized(alias) in normalized for alias in aliases):
            return tuple(_normalized(alias) for alias in aliases), rewrite
    return None


def _matches_subject(text: str, aliases: tuple[str, ...]) -> bool:
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", text)
        if alias.isascii() else alias in text for alias in aliases
    )


def _supported(result: dict[str, Any], aliases: tuple[str, ...]) -> list[tuple[dict, tuple[Decimal, Decimal]]]:
    matches = []
    for item in result.get("evidence") or []:
        if not item.get("evidence_id") or item.get("review_required") or item.get("conflict_sources"):
            continue
        text = _normalized(item.get("text_excerpt") or "")
        # Keep the subject and numeric interval within a single source sentence.
        for sentence in re.split(r"[。；\n;,，]|(?<=[.!?])\s+", text):
            if not _matches_subject(sentence, aliases) or not _QUALIFIER.search(sentence):
                continue
            for match in _BOUNDS.finditer(sentence):
                lower, upper = (Decimal(value.replace("−", "-")) for value in match.groups())
                if lower <= upper:
                    matches.append((item, (lower, upper)))
    return matches


def retrieve_verified_document(scope: dict[str, Any], query: str, top_k: int = 5, *,
                               student_in_text: bool = False) -> dict[str, Any]:
    """Check evidence, retry once in the same scope, and publish only supported ranges."""
    subject = _subject(query)
    options = {"student_in_text": True} if student_in_text else {}
    initial = retrieve_document(scope, query, top_k, **options)
    if subject is None or not initial.get("ok") or initial["data"].get("failed_page") is not None:
        return initial

    aliases, search_term = subject
    matches = _supported(initial, aliases)
    result = initial
    attempts = 1
    if not matches:
        # Explicit year filtering is derived from the original text by the retriever.
        # Keep every original year in the rewritten query as well as the exact scope.
        years = " ".join(dict.fromkeys(_YEAR.findall(query)))
        rewrite = f"{search_term} numeric range from minimum to maximum {years}".strip()
        if rewrite.casefold() != query.strip().casefold():
            attempts += 1
            retried = retrieve_document(scope, rewrite, max(top_k, 8), **options)
            if retried.get("ok"):
                result = retried
                matches = _supported(result, aliases)

    bounds = {pair for _, pair in matches}
    supported = len(bounds) == 1
    decision = "supported" if supported else "conflicting_ranges" if bounds else "insufficient_evidence"
    verified = list({item["evidence_id"]: item for item, _ in matches}.values())[:top_k] if supported else []
    evidence_ids = {item["evidence_id"] for item in verified}
    unified = [item for item in result.get("unified_evidence", []) if item["evidence_id"] in evidence_ids]
    chunk_ids = {item.get("chunk_id") for item in verified}
    scores = [item for item in result["data"].get("score_details", []) if item["chunk_id"] in chunk_ids]
    verification = {"decision": decision, "attempts": attempts}
    if supported:
        lower, upper = next(iter(bounds))
        verification["range"] = [format(lower.normalize(), "f"), format(upper.normalize(), "f")]
        message = f"材料注明的取值范围为 {verification['range'][0]} 至 {verification['range'][1]}。"
    else:
        message = "当前材料中的取值范围存在冲突。" if bounds else "当前材料中未找到足够依据确认取值范围。"
    data = {**result["data"], "status": "found" if supported else "insufficient_evidence",
            "query": query, "evidence": verified, "unified_evidence": unified, "verification": verification,
            "top_k_count": len(verified), "score_details": scores, "result_summary": message}
    return {**result, "data": data, "evidence": verified, "unified_evidence": unified,
            "message": message, "result_summary": message}
