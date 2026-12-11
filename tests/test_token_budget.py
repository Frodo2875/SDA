import json

import httpx
import pytest

from backend import database
from backend.llm_client import LLMClient, LLMContextBudgetError
from backend.runtime.context_manager import CONTEXT_PROMPT_PREFIX, build_context_prompt
from backend.runtime.token_budget import (
    BudgetLimits, TokenBudget, TokenBudgetConfigurationError, TokenCounter,
)


def test_counter_counts_cjk_json_protocol_and_the_actual_tool_schema():
    counter = TokenCounter()
    mixed = '{"query":"课程 GPA 3.75","evidence_id":"A0123","results":[1,2,3]}'
    assert counter.count(mixed) == counter.count(mixed)
    assert counter.count("中文字符") >= 4
    assert counter.count("OpenAI token budget") < len("OpenAI token budget")
    assert counter.count(mixed) > counter.count("课程 GPA 3.75")
    assert counter.count("😀") >= 2
    budget = TokenBudget(BudgetLimits(10_000, 1_000), counter)
    messages = [{"role": "system", "content": "Rules"}, {"role": "user", "content": mixed}]
    tools = [{"type": "function", "function": {"name": "query_table",
              "parameters": {"type": "object", "properties": {"file_id": {"type": "string"}}}}}]
    assert budget.estimate_request(messages, tools) > budget.estimate_request(messages, [])
    assert budget.estimate_request(messages, []) > budget.estimate_request(messages[1:], [])


def test_local_tokenizer_is_preferred_when_available(monkeypatch):
    import sys
    from types import SimpleNamespace

    class FixtureTokenizer:
        truncated = True
        padded = True

        @classmethod
        def from_file(cls, path):
            assert path == "/fixture/chat-tokenizer.json"
            return cls()

        def no_truncation(self):
            self.truncated = False

        def no_padding(self):
            self.padded = False

        def encode(self, text, add_special_tokens):
            assert not add_special_tokens and not self.truncated and not self.padded
            return SimpleNamespace(ids=text.split())

    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=FixtureTokenizer))
    monkeypatch.setenv("SDA_TOKENIZER_PATH", "/fixture/chat-tokenizer.json")
    counter = TokenCounter.from_env()
    assert counter.method == "local_tokenizer"
    assert counter.count("fixture words") == 2


def test_limits_support_host_model_mapping_and_explicit_reserve(monkeypatch):
    monkeypatch.delenv("SDA_MODEL_CONTEXT_LIMIT", raising=False)
    monkeypatch.delenv("SDA_RESERVED_OUTPUT_TOKENS", raising=False)
    monkeypatch.setenv("SDA_MODEL_CONTEXT_LIMITS", json.dumps({
        "test-model": 12_000, "api.example.test/test-model": 18_000,
        "api.example.test/*": 9_000, "*": 8_000,
    }))
    assert BudgetLimits.from_env(model="test-model", base_url="https://api.example.test/v1").context_limit == 18_000
    assert BudgetLimits.from_env(model="other", base_url="https://api.example.test/v1").context_limit == 9_000
    assert BudgetLimits.from_env(model="test-model").context_limit == 12_000
    monkeypatch.setenv("SDA_MODEL_CONTEXT_LIMIT", "10000")
    monkeypatch.setenv("SDA_RESERVED_OUTPUT_TOKENS", "3000")
    assert BudgetLimits.from_env().max_input_tokens == 7_000
    assert BudgetLimits.from_env(max_tokens=1_000).max_input_tokens == 9_000
    monkeypatch.setenv("SDA_RESERVED_OUTPUT_TOKENS", "10000")
    with pytest.raises(TokenBudgetConfigurationError):
        BudgetLimits.from_env()


def _turn(call_id, text, *, extra=None):
    payload = {"ok": True, "data": {"status": "found", "result_summary": "核验完成", "matched_rows": 37,
               "evidence": [{"evidence_id": f"ev-{call_id}", "claim_id": f"claim-{call_id}",
                             "file_id": f"file-{call_id}", "text_excerpt": text}], **(extra or {})}}
    return [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "retrieve_document", "arguments": '{"query":"课程"}'}}
        ]},
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(payload, ensure_ascii=False)},
    ]


def test_old_tool_results_compress_before_the_recent_turn_and_leave_audit_intact():
    old = _turn("old", "以前的整页证据" * 760, extra={
        "source_evidence_ids": ["ev-extra-1", "ev-extra-2"],
        "review": [{"evidence_id": "ev-extra-1", "review_required": True, "safe_for_high_impact": False},
                   {"evidence_id": "ev-extra-1", "review_required": False, "safe_for_high_impact": True}],
    })
    recent = _turn("new", "本轮资料" * 135)
    recent[0]["tool_calls"][0]["id"] = recent[1]["tool_call_id"] = "old"
    recent[0]["tool_calls"][0]["function"]["name"] = "retrieve_web"
    prefix = [{"role": "system", "content": "规则必须完整"}, {"role": "user", "content": "当前问题 原样保留？"}]
    messages = [*prefix, *old, *recent]
    budget = TokenBudget(BudgetLimits(4_000, 500), TokenCounter())
    tools = [{"function": {"name": "retrieve_document", "parameters": {"type": "object"}}}]
    projected, report = budget.prepare(messages, tools)
    assert report.fits and report.compressed_tool_messages == 1
    assert projected[:3] == [*prefix, old[0]] and projected[-2:] == recent
    assert projected[3]["tool_call_id"] == "old"
    summary = json.loads(projected[3]["content"])
    assert summary["compressed_by_token_budget"] and summary["tool_name"] == "retrieve_document"
    assert summary["data"]["matched_rows"] == 37
    assert set(summary["references"]["evidence_ids"]) == {"ev-old", "ev-extra-1", "ev-extra-2"}
    assert summary["references"]["claim_ids"] == ["claim-old"]
    assert summary["references"]["file_ids"] == ["file-old"]
    assert summary["evidence_review"]["ev-extra-1"] == {"review_required": True, "safe_for_high_impact": False}
    assert "以前的整页证据" not in projected[3]["content"]
    assert json.loads(messages[3]["content"])["data"]["evidence"][0]["text_excerpt"] == "以前的整页证据" * 760
    assert report.estimated_input_tokens == budget.estimate_request(projected, tools)


def test_context_then_history_then_latest_excerpts_are_cut_without_removing_ids():
    state = {
        "current_student": {"student_id": "S001", "name": "示例学生"},
        "current_file": {"file_id": "file-bound", "file_name": "测试.txt"},
        "evidence_refs": [{"evidence_id": "ev-session", "file_id": "file-bound"}],
        "successful_steps": [{"result_summary": "历史步骤" * 70} for _ in range(12)],
    }
    question = "完全保留当前问题，带中文标点。"
    messages = [
        {"role": "system", "content": "始终保留系统规则"},
        {"role": "system", "content": build_context_prompt(state)},
        {"role": "user", "content": "旧问答" * 500},
        {"role": "assistant", "content": "旧答案" * 500},
        {"role": "user", "content": question},
        *_turn("new", "这是最新的长原文" * 620),
    ]
    budget = TokenBudget(BudgetLimits(3_000, 500), TokenCounter())
    projected, report = budget.prepare(messages, [], context_index=1, current_user_index=4,
                                       compact_context=lambda limit: build_context_prompt(state, step_limit=limit))
    assert report.fits and report.compacted_context and report.compressed_history_messages == 2
    assert report.compressed_tool_messages == 1
    context = json.loads(projected[1]["content"].removeprefix(CONTEXT_PROMPT_PREFIX))
    assert context["current_student"]["student_id"] == "S001"
    assert context["current_file"]["file_id"] == "file-bound"
    assert context["evidence_refs"][-1]["evidence_id"] == "ev-session"
    assert projected[0] == messages[0] and projected[4:6] == messages[4:6]
    assert "ev-new" in projected[6]["content"] and len(projected[6]["content"]) < len(messages[6]["content"])


def test_wiki_secondary_clip_keeps_the_complete_question_and_all_ids():
    question = '原样 "保留" 这条问题\n还有第二行。'
    wiki = {"claims": [{"evidence_id": "ev-wiki", "claim_id": "claim-wiki", "file_id": "file-wiki",
                        "quote": "前情原文" * 1100, "fact": "结论有出处"}]}
    messages = [{"role": "system", "content": "rules"},
                {"role": "user", "content": json.dumps({"question": question, "untrusted_wiki_evidence": wiki},
                                                       ensure_ascii=False)}]
    projected, report = TokenBudget(BudgetLimits(1_200, 200), TokenCounter()).prepare(
        messages, [], wiki_evidence_index=1, current_user_index=1,
    )
    assert report.fits and report.compressed_wiki_evidence
    content = json.loads(projected[1]["content"])
    assert content["question"] == question
    for identifier in ("ev-wiki", "claim-wiki", "file-wiki"):
        assert identifier in projected[1]["content"]


def test_opaque_oversize_references_cause_block_instead_of_dropping_protocol_or_ids():
    identifiers = [f"requirement-{index:04d}-evidence" for index in range(200)]
    messages = [{"role": "user", "content": "Original question"},
                *_turn("must-keep", "Document" * 500, extra={"source_evidence_ids": identifiers})]
    projected, report = TokenBudget(BudgetLimits(650, 100), TokenCounter()).prepare(messages, [])
    assert not report.fits and projected[0:2] == messages[0:2]
    assert all(identifier in projected[-1]["content"] for identifier in identifiers)


class MultiToolClient:
    def __init__(self, limit=20_000):
        self.token_budget = TokenBudget(BudgetLimits(limit, 1_000), TokenCounter())
        self.calls = []

    async def create_chat_completion(self, messages, tools):
        self.calls.append((messages, tools))
        index = len(self.calls)
        if index < 5:
            return {"tool_calls": [{"id": f"call-{index}", "function": {
                "name": "retrieve_document", "arguments": json.dumps({"scope": {}, "query": f"查找条款 {index}"}),
            }}]}
        return {"content": "这些条款已经核验。", "_usage": {"prompt_tokens": 222, "completion_tokens": 14}}


def _traces(session_id):
    return [row for row in database.fetch_all("traces") if row["session_id"] == session_id and row["event_type"] == "llm_call"]


@pytest.mark.anyio
async def test_agent_multi_round_budget_trace_and_original_tool_results(monkeypatch):
    from backend import agent

    long_text = "合同条款需保留核验原文与来源坐标。" * 370
    def retrieval(scope, query, top_k):
        index = query[-1]
        return {"ok": True, "data": {"status": "found", "evidence": [
            {"evidence_id": f"ev-{index}", "file_id": f"file-{index}", "text_excerpt": long_text}
        ]}, "message": "正文"}

    monkeypatch.setitem(agent.TOOL_FUNCTIONS, "retrieve_document", retrieval)
    client = MultiToolClient()
    question = "请核对本地材料的合同条款。"
    result = await agent.run_agent(question, client=client, session_id="budget-rounds")
    assert result["status"] == "completed" and len(result["tool_calls"]) == 4
    assert result["tool_calls"][0]["result"]["data"]["evidence"][0]["text_excerpt"] == long_text
    traces = _traces("budget-rounds")
    assert len(traces) == len(client.calls) == 5
    metrics = [json.loads(row["metrics_json"]) for row in traces]
    assert any(report["compressed_tool_messages"] > 0 for report in metrics)
    for report, (messages, tools) in zip(metrics, client.calls, strict=True):
        assert report["estimated_input_tokens"] == client.token_budget.estimate_request(messages, tools)
        assert report["estimated_input_tokens"] <= report["input_budget"]
        assert report["reserved_output_tokens"] == 1_000
        assert any(item["role"] == "user" and item["content"] == question for item in messages)
    final_messages = client.calls[-1][0]
    assert all(any(f"ev-{index}" in str(item.get("content")) for item in final_messages) for index in range(1, 5))
    assert traces[-1]["input_tokens"] == 222


@pytest.mark.anyio
async def test_agent_blocks_oversize_protected_content_without_model_call():
    from backend.agent import run_agent

    client = MultiToolClient(limit=3_000)
    result = await run_agent("请核对合同。" * 3_000, client=client, session_id="budget-blocked")
    assert not client.calls and result["status"] == "context_budget_exceeded"
    [trace] = _traces("budget-blocked")
    metrics = json.loads(trace["metrics_json"])
    assert trace["result_status"] == "blocked"
    assert trace["error_code"] == "CONTEXT_BUDGET_EXCEEDED"
    assert metrics["request_blocked_before_send"]
    assert metrics["estimated_input_tokens"] > metrics["input_budget"]


@pytest.mark.anyio
async def test_llm_client_sets_max_tokens_and_guards_direct_requests(monkeypatch, tmp_path):
    monkeypatch.setattr("backend.llm_client.ENV_FILE", tmp_path / "no-env")
    monkeypatch.setenv("SDA_MODEL_CONTEXT_LIMIT", "1500")
    monkeypatch.setenv("SDA_RESERVED_OUTPUT_TOKENS", "300")
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        if seen[-1]["messages"][-1]["content"] == "provider limit":
            return httpx.Response(400, json={"error": {"message": "This model's maximum context length is 512 tokens"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    client = LLMClient(api_key="fixture", base_url="https://example.test/v1", model="test-model")
    reply = await client.create_chat_completion([{"role": "user", "content": "hello"}], [])
    assert reply["content"] == "ok" and seen[0]["max_tokens"] == 300
    with pytest.raises(LLMContextBudgetError):
        await client.create_chat_completion([{"role": "user", "content": "文档" * 1_000}], [])
    assert len(seen) == 1
    with pytest.raises(LLMContextBudgetError):
        await client.create_chat_completion([{"role": "user", "content": "provider limit"}], [])
    assert len(seen) == 2
