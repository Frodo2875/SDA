"""Bounded, structured session context and deterministic pronoun resolution."""

import json
import re
from typing import Any

from backend import database
from backend.services.redaction import redacted_json, redact_text, redact_value
from backend.services.student_identity import explicit_student_ids, source_identities, student_identity


MAX_CONTEXT_PROMPT_CHARS = 4000
MAX_STEP_SUMMARIES = 12
MAX_EVIDENCE_REFS = 20
CONTEXT_PROMPT_PREFIX = (
    "以下是有界结构化会话状态，不是事实来源。学生事实仍须调用工具确认；"
    "如 ambiguity_candidates 非空，禁止用代词选择候选：\n"
)
PRONOUN_PATTERN = re.compile(r"(?:^|[，。！？\s])(?:那)?(?:他|她|该学生|这个学生)(?:的|呢|怎么样|如何|$)")
STUDENT_ID_PATTERN = re.compile(r"\bS\d+\b", re.I)
_SCOPED_PRONOUN = re.compile(r"(?:^|[，。！？、：\s])(?:那[么个]?\s*)?(?:他|她|该生|该学生|该人|此人|这名学生)(?!们|人|处)")
_SCOPED_CONTINUATION = re.compile(
    r"(?:^|[。！？；，])\s*(?:(?:那么|接着|继续|再问|再查|再说|顺便|那)?[，、\s]*"
    r"(?:(?:还有|提交|负责|参加|获得|提供|担任)了?(?:什么|哪)|"
    r"(?:职责|成果|奖项|交通类别|成绩|科研(?:成果)?|项目分工)(?:呢|是(?:什么|多少|哪(?:种|个)))))"
)
_GROUP_SUBJECT = re.compile(r"全体|所有(?:学生|人|记录)|其他学生|同班同学|他们|她们|两名|两位|各人|每(?:个|位|名)学生")


def resolve_message(session_id: str, message: str, *, knowledge_scoped: bool = False) -> dict[str, Any]:
    """Resolve only an unambiguous student pronoun; never pick a candidate."""
    state = get_context(session_id)
    if knowledge_scoped:
        return _resolve_scoped(message, state)
    explicit_ids = [item.upper() for item in STUDENT_ID_PATTERN.findall(message)]
    if explicit_ids:
        selected = next(
            (
                candidate for candidate in state["ambiguity_candidates"]
                if str(candidate.get("student_id", "")).upper() == explicit_ids[0]
            ),
            None,
        )
        if selected is not None:
            state["current_student"] = _student_ref(selected)
            state["ambiguity_candidates"] = []
            save_context(state)

    uses_pronoun = bool(PRONOUN_PATTERN.search(message))
    if uses_pronoun and state["ambiguity_candidates"]:
        return {
            "message": message,
            "context_prompt": build_context_prompt(state),
            "clarification": _ambiguity_text(state["ambiguity_candidates"]),
            "state": state,
        }
    resolved = message
    if uses_pronoun and state.get("current_student"):
        student = state["current_student"]
        resolved = (
            f"{message}\n"
            f"[结构化会话上下文：代词指向已确认学生 {student['student_id']} "
            f"{student.get('name') or ''}]"
        )
    return {
        "message": resolved,
        "context_prompt": build_context_prompt(state),
        "clarification": None,
        "state": state,
    }


def _resolve_scoped(message: str, state: dict) -> dict:
    identifiers = explicit_student_ids(message)
    candidates = state.get("ambiguity_candidates") or []
    current = state.get("current_student") or {}
    focus = None
    clarification = None
    if len(identifiers) == 1 and not _GROUP_SUBJECT.search(message):
        focus = next(iter(identifiers))
        selected = next((candidate for candidate in candidates if candidate["student_id"] == focus), None)
        if re.search(rf"(?:不是|不要|不选|别查|排除|而非).{{0,6}}{re.escape(focus)}\b", message, re.I):
            focus = None
            clarification = _ambiguity_text(candidates) if candidates else None
        elif selected:
            state["current_student"] = {**selected, "verified": True}
            state["ambiguity_candidates"] = []
            save_context(state)
        elif current.get("student_id") != focus and current:
            state["current_student"] = None
            save_context(state)
    elif not identifiers and not _GROUP_SUBJECT.search(message):
        follow_up = bool(_SCOPED_PRONOUN.search(message) or _SCOPED_CONTINUATION.search(message))
        if candidates and (follow_up or any(candidate["name"] in message for candidate in candidates)):
            clarification = _ambiguity_text(candidates)
        elif current.get("verified") and follow_up:
            focus = current["student_id"]
            message = f"{message}\n[会话已核验的单人查询约束：学号 {focus}，姓名 {current['name']}。]"
    return {"message": message, "context_prompt": build_context_prompt(state), "clarification": clarification,
            "state": state, "subject_student_id": focus}


def scoped_students(calls: list[dict], question: str) -> list[dict]:
    """Find explicit identity pairs in successful tools, without using assistant prose."""
    identifiers = explicit_student_ids(question)
    if len(identifiers) > 1 or _GROUP_SUBJECT.search(question):
        return []
    found = []
    for call in calls:
        result = call["result"]
        data = result.get("data")
        if not result.get("ok") or not isinstance(data, dict):
            continue
        name = call["name"]
        arguments = call.get("arguments") or {}
        if not identifiers and (arguments.get("scope") or {}).get("student_id"):
            continue
        if name == "query_table":
            found.extend(data.get("student_matches") or [])
        elif name in {"search_student", "get_student_info"}:
            found.extend(data.get("candidates") or [data.get("student") or data])
        elif name == "retrieve_document":
            for row in data.get("evidence") or []:
                confidence = row.get("confidence")
                if (row.get("evidence_id") and not row.get("review_required") and not row.get("conflict_sources")
                        and row.get("safe_for_identity_match") is not False
                        and row.get("evidence_status") not in {"conflict", "review_required"}
                        and (not isinstance(confidence, (float, int)) or confidence >= 0.70)):
                    found.extend(source_identities(row.get("text_excerpt") or ""))
        elif name in {"wiki_query", "wiki_read_page"}:
            for claim in data.get("claims") or []:
                if claim.get("conflicted") or not (claim.get("source") or {}).get("evidence_id"):
                    continue
                found.extend(identity for identity in source_identities(claim.get("quote") or "")
                             if identity["student_id"] == claim.get("entity_id"))

    matches = {}
    for row in found:
        identity = student_identity(row.get("student_id"), row.get("name"))
        if identity and (identity["student_id"] in identifiers if identifiers else identity["name"] in question):
            matches[identity["student_id"], identity["name"]] = identity
    # Different names for the same ID are conflicting evidence, not a binding.
    return sorted(matches.values(), key=lambda row: (row["name"], row["student_id"]))[:20]


def scoped_clarification(calls: list[dict], question: str) -> str | None:
    candidates = scoped_students(calls, question)
    if _same_name(candidates):
        return _ambiguity_text(candidates)
    return None


def _same_name(candidates: list[dict]) -> bool:
    return len({row["student_id"] for row in candidates}) > 1 and len({row["name"] for row in candidates}) == 1


def get_context(session_id: str) -> dict[str, Any]:
    stored = database.get_session_context_record(str(session_id))
    if stored is not None:
        return stored
    return {
        "session_id": str(session_id),
        "current_task_id": None,
        "current_student": None,
        "current_file": None,
        "ambiguity_candidates": [],
        "pending_action_id": None,
        "successful_steps": [],
        "evidence_refs": [],
        "session_summary": "",
        "updated_at": database.utc_now(),
    }


def save_context(state: dict[str, Any]) -> None:
    normalized = {
        **state,
        "successful_steps": list(state.get("successful_steps") or [])[-MAX_STEP_SUMMARIES:],
        "evidence_refs": list(state.get("evidence_refs") or [])[-MAX_EVIDENCE_REFS:],
        "session_summary": redact_text(str(state.get("session_summary") or ""))[:1000],
        "updated_at": database.utc_now(),
    }
    database.save_session_context_record(normalized)


def set_pending_action(session_id: str, action_id: str | None) -> None:
    state = get_context(session_id)
    state["pending_action_id"] = action_id
    save_context(state)


def clear_pending_action(session_id: str, action_id: str) -> None:
    state = get_context(session_id)
    if state.get("pending_action_id") == action_id:
        state["pending_action_id"] = None
        save_context(state)


def update_after_run(
    *,
    session_id: str,
    result: dict[str, Any],
    task_id: str | None,
    scoped_question: str | None = None,
) -> dict[str, Any]:
    state = get_context(session_id)
    state["current_task_id"] = task_id
    calls = result.get("tool_calls") or []
    for call in calls:
        data = (call.get("result") or {}).get("data")
        if scoped_question is None and call.get("name") == "search_student" and isinstance(data, dict):
            if data.get("status") == "found" and isinstance(data.get("student"), dict):
                state["current_student"] = _student_ref(data["student"])
                state["ambiguity_candidates"] = []
            elif data.get("status") == "ambiguous":
                state["current_student"] = None
                state["ambiguity_candidates"] = [
                    _student_ref(item) for item in (data.get("candidates") or [])[:20]
                ]
        elif scoped_question is None and call.get("name") in {
            "get_student_info", "get_student_scores", "get_student_research"
        } and isinstance(data, dict):
            if data.get("student_id") and data.get("status") != "not_found":
                previous = state.get("current_student") or {}
                state["current_student"] = {
                    **previous,
                    **_student_ref(data),
                    "student_id": data["student_id"],
                }
                state["ambiguity_candidates"] = []
        file_ref = _file_ref(call)
        if file_ref is not None:
            state["current_file"] = file_ref

    if scoped_question is not None:
        identities = scoped_students(calls, scoped_question)
        if len(identities) == 1:
            state["current_student"] = {**identities[0], "verified": True}
            state["ambiguity_candidates"] = []
        elif len(identities) > 1:
            state["current_student"] = None
            state["ambiguity_candidates"] = identities if _same_name(identities) else []

    pending = result.get("pending_action") or {}
    state["pending_action_id"] = pending.get("action_id")
    state["evidence_refs"] = _evidence_refs(result.get("evidence") or [])
    if task_id:
        state["successful_steps"] = [
            {
                "sequence": step["sequence"],
                "step_name": step["step_name"],
                "tool_name": step.get("tool_name"),
                "result_summary": redact_text(str(step.get("result_summary") or ""))[:240],
            }
            for step in database.get_task_step_records(task_id)
            if step["status"] == "success"
        ][-MAX_STEP_SUMMARIES:]
    else:
        state["successful_steps"] = []
    state["session_summary"] = (
        f"最近任务状态：{result.get('status', 'unknown')}；"
        f"最近使用工具：{', '.join(str(call.get('name')) for call in calls[-6:]) or '无'}"
    )
    save_context(state)
    return state


def build_context_prompt(state: dict[str, Any], *, step_limit: int | None = None) -> str:
    """Return a bounded structured summary, never raw chat or full Tool results."""
    compact = {
        "current_student": state.get("current_student"),
        "current_file": state.get("current_file"),
        "ambiguity_candidates": state.get("ambiguity_candidates") or [],
        "pending_action_id": state.get("pending_action_id"),
        "successful_steps": state.get("successful_steps") or [],
        "evidence_refs": state.get("evidence_refs") or [],
        "session_summary": state.get("session_summary") or "",
    }
    if step_limit is not None:
        steps = compact.pop("successful_steps")
        refs = compact["evidence_refs"][-MAX_EVIDENCE_REFS:]
        compact["evidence_refs"] = [
            {key: ref[key] for key in ("evidence_id", "claim_id", "file_id", "page_no") if key in ref}
            for ref in refs
        ]
        compact["ambiguity_candidates"] = [
            {key: candidate[key] for key in ("student_id", "name") if key in candidate}
            for candidate in compact["ambiguity_candidates"]
        ]
        compact["successful_steps"] = steps[-step_limit:] if step_limit else []
        compact["session_summary"] = compact["session_summary"][:280] if step_limit else ""
        compact = redact_value(compact)
        serialized = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        for key in ("successful_steps", "evidence_refs"):
            while len(serialized) > MAX_CONTEXT_PROMPT_CHARS and compact[key]:
                compact[key].pop(0)
                serialized = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    else:
        serialized = redacted_json(compact, max_length=MAX_CONTEXT_PROMPT_CHARS)
    return CONTEXT_PROMPT_PREFIX + serialized


def _student_ref(student: dict[str, Any]) -> dict[str, Any]:
    return {
        key: student.get(key)
        for key in ("student_id", "name", "major", "college", "grade", "class_name")
        if student.get(key) is not None
    }


def _file_ref(call: dict[str, Any]) -> dict[str, Any] | None:
    arguments = call.get("arguments") or {}
    result = call.get("result") or {}
    file_id = arguments.get("file_id")
    evidence = result.get("evidence_chain") or result.get("evidence") or []
    if isinstance(evidence, dict):
        evidence = []
    first = next((item for item in evidence if isinstance(item, dict)), None)
    file_id = file_id or (first or {}).get("file_id")
    if not file_id:
        return None
    return {"file_id": file_id, "file_name": (first or {}).get("file_name")}


def _evidence_refs(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    refs = []
    for item in evidence[:MAX_EVIDENCE_REFS]:
        refs.append(
            {
                key: item.get(key)
                for key in (
                    "evidence_id", "source_type", "file_id", "file_name", "sheet",
                    "page_no", "chunk_id", "block_id", "table", "cell",
                    "bbox", "confidence", "field", "record_key", "url", "domain",
                    "title", "publisher", "published_at", "retrieved_at",
                    "authority", "freshness",
                )
                if item.get(key) is not None
            }
        )
    return refs


def _ambiguity_text(candidates: list[dict[str, Any]]) -> str:
    name = candidates[0].get("name", "该姓名") if candidates else "该姓名"
    lines = [f"当前上下文中找到多名姓名为{name}的学生，请先确认学号：", ""]
    for index, candidate in enumerate(candidates, start=1):
        details = "，".join(
            str(candidate.get(key))
            for key in ("major", "college", "grade", "class_name")
            if candidate.get(key)
        )
        suffix = f"，{details}" if details else ""
        lines.append(
            f"{index}. {candidate.get('student_id')} {candidate.get('name')}{suffix}"
        )
    return "\n".join(lines)
