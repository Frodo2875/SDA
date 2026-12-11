import json
from pathlib import Path

import httpx
import pytest

from backend import database
from backend.agent import _execute_tool, run_agent
from backend.main import app
from backend.repositories.knowledge_repository import KnowledgeRepository
from backend.services.confirmation import confirm_action, create_pending_delete_action
from backend.services.document_index import reindex_document
from backend.services.file_upload import save_uploaded_file
from backend.tools import excel_utils
from backend.wiki.compiler import _extract, repository, revision_path, run_next_job
from backend.wiki.query import (
    MAX_MODEL_WIKI_BYTES, model_wiki_result, wiki_lint, wiki_query, wiki_read_index,
    wiki_read_page, wiki_status,
)


class Extractor:
    model = "fixture-extractor"

    def __init__(self):
        self.requests = []

    async def create_chat_completion(self, messages, tools):
        blocks = json.loads(messages[-1]["content"])
        self.requests.append(blocks)
        facts = []
        for row in blocks:
            text = row["text"]
            if "截止" in text:
                facts.append({"block": row["block"], "quote": text, "fact": text, "topic": "实习",
                              "attribute": "实习截止", "period": "2026秋季", "value": text[-10:]})
            elif "S001" in text:
                facts.append({"block": row["block"], "quote": text, "fact": text,
                              "topic": "档案", "entity_id": "S001"})
        facts.append({"block": 1, "quote": "原件里不存在", "fact": "此事实必须丢弃", "topic": "档案"})
        return {"content": json.dumps({"facts": facts}, ensure_ascii=False)}


class Chat:
    def __init__(self):
        self.calls = []

    async def create_chat_completion(self, messages, tools):
        self.calls.append((list(messages), tools))
        if not tools and "untrusted_wiki_evidence" in messages[-1]["content"]:
            evidence = json.loads(messages[-1]["content"])["untrusted_wiki_evidence"]
            return {"content": json.dumps({"status": "answered", "answer": "按原文汇总 S001 的档案。",
                                           "evidence_ids": [row["evidence_id"] for row in evidence["claims"]]})}
        return {"content": "按原文汇总 S001 的档案。"}


class NeedsRaw(Chat):
    async def create_chat_completion(self, messages, tools):
        self.calls.append((list(messages), tools))
        if len(self.calls) == 1:
            assert not tools
            return {"content": '{"status":"needs_raw","answer":"","evidence_ids":[]}'}
        if len(self.calls) == 2:
            return {"tool_calls": [{"id": "raw_check", "function": {
                "name": "retrieve_document", "arguments": '{"scope":{},"query":"星光竞赛"}',
            }}]}
        return {"content": "已查到星光竞赛的原文。"}


@pytest.mark.anyio
async def test_truncated_extraction_retries_smaller_windows_with_original_anchors():
    class TruncatesCombinedBlocks:
        def __init__(self):
            self.windows = []

        async def create_chat_completion(self, messages, tools):
            blocks = json.loads(messages[-1]["content"])
            self.windows.append([row["block"] for row in blocks])
            if len(blocks) > 1:
                return {"content": '{"facts":[{"fact":"unfinished'}
            return {"content": json.dumps({"facts": [
                {"block": row["block"], "quote": row["text"], "fact": row["text"], "topic": "原文"}
                for row in blocks
            ]})}

    model = TruncatesCombinedBlocks()
    facts = await _extract(model, [{"chunk_text": "第一段原文"}, {"chunk_text": "第二段原文"}], lambda: True)
    assert model.windows == [[1, 2], [1], [2]]
    assert [(fact.block, fact.quote) for fact in facts] == [(1, "第一段原文"), (2, "第二段原文")]


def test_model_projection_stays_bounded_and_keeps_citation_ids():
    claims = [{"fact": "\x01" * 320, "quote": "\x01" * 420, "conflicted": False, "claim_id": f"claim-{i}",
               "source": {"evidence_id": str(i), "file_id": f"file-{i}", "file_name": "\x01" * 150}}
              for i in range(8)]
    projected = model_wiki_result("wiki_query", {"ok": True, "data": {"claims": claims}})
    assert len(json.dumps(projected, ensure_ascii=False).encode()) <= MAX_MODEL_WIKI_BYTES
    assert [claim["evidence_id"] for claim in projected["claims"]] == [str(i) for i in range(8)]
    assert [claim["claim_id"] for claim in projected["claims"]] == [f"claim-{i}" for i in range(8)]
    assert [claim["file_id"] for claim in projected["claims"]] == [f"file-{i}" for i in range(8)]


@pytest.fixture
def corpus(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    monkeypatch.delenv("SDA_BGE_M3_MODEL_DIR", raising=False)
    kb = KnowledgeRepository(database._connect)
    first = kb.create("alpha", "", database.utc_now())
    second = kb.create("beta", "", database.utc_now())
    sources = {}
    for name, text, owner in [
        ("award.txt", "S001 星光竞赛获得一等奖。", first),
        ("activity.txt", "S001 志愿服务负责讲解。", first),
        ("other.txt", "S001 外库保密材料。", second),
        ("scores.csv", "学号,成绩\nS001,90\n", first),
    ]:
        result = save_uploaded_file(name, text.encode())
        assert result["ok"], result
        file_id = result["data"]["file_id"]
        kb.attach(owner, file_id, database.utc_now())
        sources[name] = file_id
    return kb, first, second, sources


@pytest.mark.anyio
async def test_compile_cache_publish_evidence_and_detach(corpus, tmp_path):
    kb, first, second, sources = corpus
    model = Extractor()
    repository().configure(first, enabled=True)
    assert await run_next_job(model)
    state = wiki_status(first)
    assert state["status"] == "ready", state
    assert len(model.requests) == 2
    assert all(isinstance(request[0]["block"], int) for request in model.requests)
    path = revision_path(first, state["revision_id"])
    assert (path / "index.md").is_file() and (path / "log.md").is_file()
    assert "S001" in (path / "index.md").read_text()
    assert (tmp_path / "uploads" / "award.txt").read_text() == "S001 星光竞赛获得一等奖。"

    scope = {"knowledge_base_id": first}
    hits = wiki_query("汇总 S001 的星光竞赛和志愿服务", scope)["data"]
    assert {row["source"]["file_id"] for row in hits["claims"]} == {sources["award.txt"], sources["activity.txt"]}
    assert "原件里不存在" not in json.dumps(hits, ensure_ascii=False)
    assert not wiki_query("S001 保密材料", {"knowledge_base_id": second})["data"]["claims"]
    pages = wiki_read_index(scope)["data"]["pages"]
    key = next(row["page_key"] for row in pages if row["title"] == "S001")
    assert len(wiki_read_page(key, scope)["data"]["claims"]) == 2
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for evidence in hits["evidence"]:
            location = await client.get(f"/api/evidence/{evidence['evidence_id']}/locate")
            assert location.status_code == 200
            assert location.json()["data"]["line_number"] == 1
    repository().configure(first, enabled=True)
    assert await run_next_job(model)
    assert wiki_status(first)["revision_id"] != state["revision_id"]
    assert len(model.requests) == 2
    assert kb.detach(first, sources["award.txt"], database.utc_now())
    assert wiki_query("S001", scope)["data"]["status"] == "wiki_unavailable"
    assert any(row["code"] == "STALE_EVIDENCE" for row in wiki_lint(first)["data"]["findings"])
    assert await run_next_job(model)
    assert (tmp_path / "uploads" / "award.txt").is_file()
    assert len(model.requests) == 2
    assert reindex_document(sources["activity.txt"])["ok"]
    assert wiki_status(first)["status"] == "indexing"


@pytest.mark.anyio
async def test_scoped_chat_routes_wiki_and_raw_and_preserves_legacy(corpus):
    _, first, second, sources = corpus
    repository().configure(first, enabled=True)
    await run_next_job(Extractor())
    query = "汇总 S001 的星光竞赛和 ACT01 志愿服务经历"
    client = Chat()
    response = await run_agent(query, client=client, knowledge_base_id=first)
    call = response["tool_calls"][0]
    assert call["name"] == "wiki_query"
    assert len(client.calls) == 1 and client.calls[0][1] == []
    assert response["evidence"] and response["unified_evidence"]
    projected = json.loads(client.calls[0][0][-1]["content"])["untrusted_wiki_evidence"]
    assert projected["claims"] and "unified_evidence" not in projected
    fallback = await run_agent(query, client=NeedsRaw(), knowledge_base_id=first)
    assert [item["name"] for item in fallback["tool_calls"]] == ["wiki_query", "retrieve_document"]
    assert fallback["tool_calls"][1]["arguments"]["scope"]["knowledge_base_id"] == first
    for kb_id, question in [(None, query), (second, query), (first, "S001 的表格平均成绩是多少")]:
        client = Chat()
        response = await run_agent(question, client=client, knowledge_base_id=kb_id)
        assert not response["tool_calls"]
        assert not any(spec["function"]["name"].startswith("wiki") for spec in client.calls[0][1])

    _, denied = _execute_tool("wiki_query", '{"query":"S001"}')
    assert denied["error_code"] == "WIKI_SCOPE_REQUIRED"
    _, denied = _execute_tool("wiki_query", json.dumps({"query": "S001", "scope": {"knowledge_base_id": second}}),
                              policy_context={"knowledge_base_id": first})
    assert denied["error_code"] == "TOOL_OUTSIDE_KNOWLEDGE_SCOPE"
    _, denied = _execute_tool("get_table_schema", json.dumps({"file_id": sources["scores.csv"]}),
                              policy_context={"knowledge_base_id": second})
    assert denied["error_code"] == "TOOL_OUTSIDE_KNOWLEDGE_SCOPE"


@pytest.mark.anyio
async def test_same_period_conflict_retains_both_sources_and_confirmed_purge(corpus, tmp_path):
    kb, first, _, _ = corpus
    source_ids = []
    for index, date in enumerate(["2026-10-30", "2026-11-02"]):
        result = save_uploaded_file(f"deadline{index}.txt", f"2026秋季实习截止日为 {date}".encode())
        file_id = result["data"]["file_id"]
        kb.attach(first, file_id, database.utc_now())
        source_ids.append(file_id)
    repository().configure(first, enabled=True)
    await run_next_job(Extractor())
    state = wiki_status(first)
    path = revision_path(first, state["revision_id"])
    result = wiki_query("对照实习截止日期冲突", {"knowledge_base_id": first})["data"]
    conflicts = [row for row in result["claims"] if row["conflicted"]]
    assert {row["source"]["file_id"] for row in conflicts} == set(source_ids)
    pending = create_pending_delete_action(session_id="wiki-test", file_id=source_ids[0])
    assert pending["ok"]
    assert confirm_action(pending["data"]["action_id"])["ok"]
    assert not path.exists()
    assert not (tmp_path / "uploads" / "deadline0.txt").exists()
    assert wiki_status(first)["status"] == "indexing"


@pytest.mark.anyio
async def test_knowledge_http_enable_and_research_scope(corpus, monkeypatch):
    from backend import agent, main

    _, first, second, _ = corpus
    async def no_dispatch(_task):
        return None

    monkeypatch.setattr(main, "dispatch_research_task", no_dispatch)
    monkeypatch.setattr(agent, "LLMClient", Chat)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.put(f"/api/knowledge-bases/{first}/wiki", json={"enabled": True})).status_code == 200
        await run_next_job(Extractor())
        response = await client.post("/api/chat", json={
            "session_id": "api", "message": "汇总 S001 的星光竞赛和志愿服务", "knowledge_base_id": first,
        })
        assert response.status_code == 200 and response.json()["tool_calls"][0]["name"] == "wiki_query"
        unknown = await client.post("/api/chat", json={
            "session_id": "api", "message": "汇总", "knowledge_base_id": "0" * 32,
        })
        assert unknown.status_code == 404
        research = await client.post("/api/research-task", json={
            "session_id": "api", "query": "汇总 S001", "knowledge_base_id": second,
        })
        assert research.status_code == 202
        task = database.get_task_record(research.json()["task_id"])
        assert task["checkpoint_data"]["async_task"]["payload"]["knowledge_base_id"] == second
