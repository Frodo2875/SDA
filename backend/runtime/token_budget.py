"""Model-input accounting and non-destructive, protocol-safe context projection."""

from collections.abc import Callable
from dataclasses import dataclass
import json
import math
import os
import re
from typing import Any
from urllib.parse import urlsplit


DEFAULT_CONTEXT_LIMIT = 32_768
DEFAULT_RESERVED_OUTPUT = 8_192
SAFETY_FACTOR = 1.10
PREPARE_THRESHOLD = 0.90
_LEXEME = re.compile(r"[A-Za-z]+|[0-9]+|[ \t\r\n]+|[^A-Za-z0-9 \t\r\n]")
_REFERENCE_KEY = re.compile(r"(?:^|_)(evidence|claim|file)_ids?$")
_SUMMARY_KEYS = (
    "ok", "status", "error_code", "message", "result_summary", "conclusion", "decision",
    "operation", "field", "sheet", "count", "total", "row_count", "matched_rows", "result_row_count",
    "value", "score", "threshold", "mean", "min", "max", "avg", "sum", "range", "eligibility",
    "eligible", "student_id", "student_name", "record_key", "file_name", "group_by", "confidence",
)
_EXCERPT_KEYS = frozenset({
    "text", "content", "text_excerpt", "excerpt", "snippet", "quote", "body", "fact",
    "extracted_text", "page_text", "raw_text", "summary", "value_summary", "description",
})


class TokenBudgetConfigurationError(ValueError):
    """The deployment's configured input/output limits are inconsistent."""


def _positive_int(value: Any, name: str) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,8}", value.strip()):
        return int(value)
    raise TokenBudgetConfigurationError(f"{name} 必须为正整数")


@dataclass(frozen=True)
class BudgetLimits:
    context_limit: int
    reserved_output_tokens: int

    def __post_init__(self) -> None:
        if not 0 < self.reserved_output_tokens < self.context_limit:
            raise TokenBudgetConfigurationError("输出预留 Token 必须小于模型总上下文上限")

    @property
    def max_input_tokens(self) -> int:
        return self.context_limit - self.reserved_output_tokens

    @classmethod
    def from_env(cls, *, model: str = "", base_url: str = "", max_tokens: int | None = None):
        override = os.getenv("SDA_MODEL_CONTEXT_LIMIT", "").strip()
        if override:
            limit = _positive_int(override, "SDA_MODEL_CONTEXT_LIMIT")
        else:
            table_text = os.getenv("SDA_MODEL_CONTEXT_LIMITS", "").strip()
            table = {}
            if table_text:
                try:
                    table = json.loads(table_text)
                    if not isinstance(table, dict):
                        raise ValueError
                    table = {key.casefold(): _positive_int(value, "SDA_MODEL_CONTEXT_LIMITS")
                             for key, value in table.items()}
                except ValueError as exc:
                    raise TokenBudgetConfigurationError(
                        "SDA_MODEL_CONTEXT_LIMITS 必须为模型或服务映射到正整数的 JSON 对象"
                    ) from exc
            try:
                provider = (urlsplit(base_url).hostname or "").casefold()
            except ValueError:
                provider = ""
            name = model.casefold()
            limit = next((table[key] for key in (f"{provider}/{name}", name, f"{provider}/*", "*")
                          if key in table), DEFAULT_CONTEXT_LIMIT)
        configured = os.getenv("SDA_RESERVED_OUTPUT_TOKENS", "").strip()
        if max_tokens is not None:
            reserve = _positive_int(max_tokens, "max_tokens")
        elif configured:
            reserve = _positive_int(configured, "SDA_RESERVED_OUTPUT_TOKENS")
        else:
            reserve = min(DEFAULT_RESERVED_OUTPUT, max(1, limit // 4))
        return cls(limit, reserve)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


class TokenCounter:
    """Use a configured local chat tokenizer or a conservative offline estimate."""

    def __init__(self, tokenizer: Any = None) -> None:
        self.tokenizer = tokenizer

    @classmethod
    def from_env(cls):
        path = os.getenv("SDA_TOKENIZER_PATH", "").strip()
        if path:
            try:
                from tokenizers import Tokenizer

                tokenizer = Tokenizer.from_file(path)
                tokenizer.no_truncation()
                tokenizer.no_padding()
                return cls(tokenizer)
            except Exception:  # The optional tokenizer can fail to import or deserialize.
                pass
        return cls()

    @property
    def method(self) -> str:
        return "local_tokenizer" if self.tokenizer is not None else "conservative_heuristic"

    def count(self, text: str) -> int:
        if self.tokenizer is not None:
            return len(self.tokenizer.encode(text, add_special_tokens=False).ids)
        tokens, non_ascii = 0, 0
        for match in _LEXEME.finditer(text):
            token = match.group()
            if token[0].isascii():
                if token[0].isalpha():
                    tokens += (len(token) + 2) // 3
                elif token[0].isdigit():
                    tokens += (len(token) + 1) // 2
                elif token[0].isspace():
                    tokens += (len(token) + 2) // 3
                else:
                    tokens += 1
            else:
                code = ord(token[0])
                if 0x3000 <= code <= 0x9FFF:
                    non_ascii += 1
                    tokens += 1
                else:
                    tokens += 2 if code < 0x10000 else 3
        return tokens + (non_ascii + 2) // 3


@dataclass
class BudgetReport:
    estimated_input_tokens: int
    initial_estimated_input_tokens: int
    input_budget: int
    reserved_output_tokens: int
    token_counter: str
    compressed_tool_messages: int = 0
    compacted_context: bool = False
    compressed_history_messages: int = 0
    compressed_wiki_evidence: bool = False

    @property
    def fits(self) -> bool:
        return self.estimated_input_tokens <= self.input_budget


class TokenBudget:
    def __init__(self, limits: BudgetLimits, counter: TokenCounter | None = None) -> None:
        self.limits = limits
        self.counter = counter if counter is not None else TokenCounter.from_env()

    def _measure_message(self, message: dict) -> int:
        return self.counter.count(_json(message)) + 5

    def _request_overhead(self, tools: list[dict]) -> int:
        return 24 + (self.counter.count(_json(tools)) + 12 if tools else 0)

    @staticmethod
    def _estimate(units: int) -> int:
        return math.ceil(units * SAFETY_FACTOR) + 32

    def estimate_request(self, messages: list[dict], tools: list[dict]) -> int:
        return self._estimate(self._request_overhead(tools) + sum(map(self._measure_message, messages)))

    def prepare(
        self, messages: list[dict], tools: list[dict], *,
        current_user_index: int | None = None,
        context_index: int | None = None,
        compact_context: Callable[[int], str] | None = None,
        wiki_evidence_index: int | None = None,
    ) -> tuple[list[dict], BudgetReport]:
        """Project messages for one request. Stored messages and the tool schema stay intact."""
        projected = list(messages)
        costs = [self._measure_message(message) for message in messages]
        units = self._request_overhead(tools) + sum(costs)
        initial = self._estimate(units)
        report = BudgetReport(initial, initial, self.limits.max_input_tokens,
                              self.limits.reserved_output_tokens, self.counter.method)
        target = int(report.input_budget * PREPARE_THRESHOLD)

        def replace_content(index: int, content: Any) -> bool:
            nonlocal units
            revised = {**projected[index], "content": content}
            cost = self._measure_message(revised)
            if cost >= costs[index]:
                return False
            projected[index] = revised
            units += cost - costs[index]
            costs[index] = cost
            report.estimated_input_tokens = self._estimate(units)
            return True

        if initial <= target:
            return projected, report

        names_in_turn = {}
        tool_names = {}
        last_tool_turn = -1
        for index, message in enumerate(messages):
            if message.get("role") == "assistant" and message.get("tool_calls"):
                last_tool_turn = index
                names_in_turn = {call.get("id"): call.get("function", {}).get("name")
                                 for call in message["tool_calls"]}
            elif message.get("role") == "tool":
                tool_names[index] = names_in_turn.get(message.get("tool_call_id")) or message.get("name") or "tool"
        compressed_tools: set[int] = set()

        def compact_tool(index: int) -> None:
            if replace_content(index, _json(_summarize_tool(tool_names[index], projected[index].get("content")))):
                compressed_tools.add(index)

        for index in tool_names:
            if report.estimated_input_tokens <= target or index > last_tool_turn:
                break
            compact_tool(index)

        if context_index is not None and compact_context is not None:
            for step_limit in (6, 2, 0):
                if report.estimated_input_tokens <= target:
                    break
                changed = replace_content(context_index, compact_context(step_limit))
                report.compacted_context = report.compacted_context or changed

        if current_user_index is None:
            current_user_index = max((i for i, row in enumerate(messages) if row.get("role") == "user"), default=-1)
        for index, message in enumerate(projected):
            if report.estimated_input_tokens <= target:
                break
            role, content = message.get("role"), message.get("content")
            if role != "assistant" and not (role == "user" and index < current_user_index):
                continue
            if isinstance(content, str) and len(content) > 240:
                report.compressed_history_messages += replace_content(index, content[:220] + "…[历史消息已压缩]")

        recent_tools = [index for index in tool_names if index > last_tool_turn]
        for limit in (180, 72, 0):
            for index in recent_tools:
                if report.estimated_input_tokens <= target:
                    break
                if limit == 0:
                    compact_tool(index)
                else:
                    content = _parse_content(projected[index].get("content"))
                    if isinstance(content, dict):
                        clipped = _clip_excerpts(content, limit)
                        if clipped != content:
                            clipped["compressed_by_token_budget"] = True
                            if replace_content(index, _json(clipped)):
                                compressed_tools.add(index)
            if report.estimated_input_tokens > target and wiki_evidence_index is not None:
                wrapper = _parse_content(projected[wiki_evidence_index].get("content"))
                if isinstance(wrapper, dict) and isinstance(wrapper.get("untrusted_wiki_evidence"), dict):
                    evidence = wrapper["untrusted_wiki_evidence"]
                    wrapper["untrusted_wiki_evidence"] = (
                        _clip_excerpts(evidence, limit) if limit else _summarize_tool("wiki_query", evidence)
                    )
                    changed = replace_content(wiki_evidence_index, _json(wrapper))
                    report.compressed_wiki_evidence = report.compressed_wiki_evidence or changed

        report.compressed_tool_messages = len(compressed_tools)
        return projected, report


def _parse_content(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _reference_metadata(value: Any) -> tuple[dict, dict]:
    collected = {}
    evidence_review = {}
    stack = [value]
    while stack:
        part = stack.pop()
        if isinstance(part, dict):
            evidence_id = part.get("evidence_id")
            if isinstance(evidence_id, str) and evidence_id:
                warnings = {key: part[key] for key, flag in (
                    ("review_required", True), ("conflicted", True),
                    ("safe_for_high_impact", False), ("safe_for_identity_match", False),
                ) if part.get(key) is flag}
                if warnings:
                    evidence_review.setdefault(evidence_id, {}).update(warnings)
            for key, entry in part.items():
                match = _REFERENCE_KEY.search(key) if isinstance(key, str) else None
                if match:
                    values = entry if isinstance(entry, list) else [entry]
                    for identifier in values:
                        if isinstance(identifier, str) and identifier:
                            collected.setdefault(match[1] + "_ids", {})[identifier] = None
                if isinstance(entry, (list, dict)):
                    stack.append(entry)
        elif isinstance(part, list):
            stack.extend(reversed(part))
    return {kind: list(identifiers) for kind, identifiers in collected.items()}, evidence_review


def _brief_values(value: dict) -> dict:
    compact = {}
    for key in _SUMMARY_KEYS:
        entry = value.get(key)
        if isinstance(entry, str):
            compact[key] = entry[:240]
        elif isinstance(entry, (float, int, bool)):
            compact[key] = entry
        elif key == "range" and isinstance(entry, list) and len(entry) == 2:
            if all(isinstance(item, (int, float)) or (isinstance(item, str) and len(item) <= 80) for item in entry):
                compact[key] = entry
    return compact


def _summarize_tool(name: str, content: Any) -> dict:
    value = _parse_content(content)
    references, evidence_review = _reference_metadata(value)
    summary = {"tool_name": name, "compressed_by_token_budget": True, "references": references}
    if evidence_review:
        summary["evidence_review"] = evidence_review
    if not isinstance(value, dict):
        summary["result_summary"] = str(value or "")[:240]
        return summary
    summary.update(_brief_values(value))
    data = value.get("data") if isinstance(value.get("data"), dict) else value
    details = _brief_values(data)
    for key in ("verification", "aggregation", "evaluation"):
        if isinstance(data.get(key), dict):
            details[key] = _brief_values(data[key])
    if isinstance(data.get("results"), list):
        rows = data["results"]
        details["results"] = [{key: item if not isinstance(item, str) else item[:100]
                               for key, item in list(row.items())[:12]
                               if isinstance(item, (str, bool, float, int))}
                              for row in rows[:8] if isinstance(row, dict)]
        details["results_truncated"] = len(rows) > 8 or bool(data.get("results_truncated"))
    if isinstance(data.get("claims"), list):
        details["claims"] = [{key: item[key][:140] if key == "fact" and isinstance(item[key], str) else item[key]
                              for key in ("fact", "evidence_id", "claim_id", "file_id", "conflicted") if key in item}
                             for item in data["claims"][:8] if isinstance(item, dict)]
    if details:
        summary["data"] = details
    if "_security_context" in value:
        summary["_security_context"] = value["_security_context"]
    return summary


def _clip_excerpts(value: Any, limit: int) -> Any:
    if isinstance(value, dict):
        return {key: (entry[:limit] if key in _EXCERPT_KEYS and isinstance(entry, str)
                      else _clip_excerpts(entry, limit)) for key, entry in value.items()}
    if isinstance(value, list):
        return [_clip_excerpts(entry, limit) for entry in value]
    return value
