import hashlib
import json

import pytest

from backend import database
from backend.agent import run_agent
from backend.repositories.knowledge_repository import KnowledgeRepository
from backend.runtime.context_manager import get_context, scoped_students
from backend.services.file_upload import save_uploaded_file
from backend.tools import excel_utils


class Model:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    async def create_chat_completion(self, messages, tools):
        self.requests.append((messages, tools))
        return next(self.replies)


def call(name, **arguments):
    return {"tool_calls": [{"id": name, "function": {"name": name, "arguments": json.dumps(arguments)}}]}


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    repository = KnowledgeRepository(database._connect)
    kb = repository.create("scoped test", "", database.utc_now())
    files = {}
    for filename, content in {
        "志愿登记.md": "# 服务\nS001 林晓在松径服务负责讲解，提交导览手册。\nS002 林晓在白鹭服务负责签到，提交签退名册。",
        "差旅台账.csv": "姓名,工号,交通类别\n林晓,S001,高铁\n林晓,S002,公共汽车",
        "字段字典.txt": "G3 - final grade (numeric: from 0 to 20)",
    }.items():
        uploaded = save_uploaded_file(filename, content.encode())
        assert uploaded["ok"]
        files[filename] = uploaded["data"]["file_id"]
        repository.attach(kb, files[filename], database.utc_now())
    return kb, files


def scoped_state(session_id, kb):
    generation = KnowledgeRepository(database._connect).scope_generation(kb)
    key = json.dumps([session_id, kb, generation])
    return get_context("knowledge-" + hashlib.sha256(key.encode()).hexdigest())


@pytest.mark.anyio
async def test_kb_document_names_pause_then_bind_and_inherit_only_the_confirmed_student(library):
    kb, files = library
    scope = {"file_id": files["志愿登记.md"]}
    kwargs = {"knowledge_base_id": kb, "session_id": "kb-names"}
    first_model = Model(call("retrieve_document", query="林晓志愿服务", scope=scope))
    first = await run_agent("仅根据本知识库，林晓的志愿服务职责是什么？", client=first_model, **kwargs)
    assert first["status"] == "clarification_required"
    assert all(value in first["answer"] for value in ("S001", "S002", "确认学号"))
    assert "讲解" not in first["answer"] and "签到" not in first["answer"]
    assert len(first_model.requests) == 1
    assert scoped_state("kb-names", kb)["current_student"] is None

    paused = Model()
    assert (await run_agent("她负责什么？", client=paused, **kwargs))["status"] == "clarification_required"
    assert (await run_agent("我不选 S001。", client=paused, **kwargs))["status"] == "clarification_required"
    assert paused.requests == []

    selected_model = Model(call("retrieve_document", query="志愿服务职责", scope=scope), {"content": "负责签到。"})
    selected = await run_agent("我选 S002，请给出该人的志愿服务职责。", client=selected_model, **kwargs)
    assert selected["tool_calls"][0]["arguments"]["scope"]["student_id"] == "S002"
    assert scoped_state("kb-names", kb)["current_student"] == {"student_id": "S002", "name": "林晓", "verified": True}
    for question in ("他提交了什么志愿服务成果？", "成果是什么？"):
        model = Model(call("retrieve_document", query="志愿服务成果", scope=scope), {"content": "签退名册。"})
        answer = await run_agent(question, client=model, **kwargs)
        assert answer["tool_calls"][0]["arguments"]["scope"]["student_id"] == "S002"
        excerpts = [item["text_excerpt"] for item in answer["evidence"]]
        assert excerpts and all("签退名册" in text and "导览手册" not in text for text in excerpts)
        assert "S002" in model.requests[0][0][-1]["content"]


@pytest.mark.anyio
async def test_kb_table_followup_gets_exact_backend_filter_from_bound_identity(library):
    kb, files = library
    table_args = {"file_id": files["差旅台账.csv"], "sheet": "CSV", "select": ["交通类别"]}
    kwargs = {"knowledge_base_id": kb, "session_id": "kb-table"}
    first = Model(call("query_table", **table_args, filters=[{"field": "姓名", "op": "=", "value": "林晓"}]))
    assert (await run_agent("仅根据本知识库，查表格里林晓的交通类别。", client=first, **kwargs))["status"] == "clarification_required"
    for question in ("选 S001，请查他的交通类别。", "该生的交通类别呢？"):
        model = Model(call("query_table", **table_args), {"content": "高铁。"})
        result = await run_agent(question, client=model, **kwargs)
        tool = result["tool_calls"][0]
        assert tool["arguments"]["filters"] == [{"field": "工号", "op": "=", "value": "S001"}]
        assert tool["result"]["data"]["rows"] == [{"交通类别": "高铁"}]
    assert scoped_state("kb-table", kb)["current_student"]["student_id"] == "S001"

    unrelated = Model(call("query_table", **table_args), {"content": "没有指定个人。"})
    result = await run_agent("该生的交通类别呢？", client=unrelated, session_id="other-chat", knowledge_base_id=kb)
    assert result["tool_calls"][0]["arguments"]["filters"] == []


@pytest.mark.anyio
async def test_verified_retrieval_coverage_disables_tools_on_the_next_request(library):
    kb, files = library
    query = "G3 的取值范围"
    model = Model(call("retrieve_document", query=query, scope={"file_id": files["字段字典.txt"]}),
                  {"content": "取值为 0 至 20。"})
    result = await run_agent(query, client=model, knowledge_base_id=kb, session_id="covered")
    assert result["status"] == "completed" and result["evidence"]
    assert len(result["tool_calls"]) == 1 and len(model.requests) == 2
    assert model.requests[0][1] and model.requests[1][1] == []
    assert "检索已收敛" in model.requests[1][0][-1]["content"]
    trace = next(row for row in database.get_session_trace_records("covered") if row["event_type"] == "retrieval_early_stop")
    assert trace["result_status"] == "evidence_covered"


@pytest.mark.anyio
async def test_two_rewritten_queries_with_the_same_locator_trigger_no_progress(library):
    kb, files = library
    scope = {"file_id": files["字段字典.txt"]}
    replies = [call("retrieve_document", query=query, scope=scope)
               for query in ("G3 final grade", "G3 final grade numeric", "G3 numeric grade")]
    model = Model(*replies, replies[-1])
    result = await run_agent("查找 G3 的定义", client=model, knowledge_base_id=kb, session_id="stalled")
    assert len(result["tool_calls"]) == 3 and len(model.requests) == 4
    assert model.requests[-1][1] == [] and result["status"] == "insufficient_evidence"
    evidence = [call["result"]["data"]["evidence"][0] for call in result["tool_calls"]]
    assert len({item["evidence_id"] for item in evidence}) == 3
    assert len({item["chunk_id"] for item in evidence}) == 1
    trace = next(row for row in database.get_session_trace_records("stalled") if row["event_type"] == "retrieval_early_stop")
    assert trace["result_status"] == "no_new_evidence"


def test_wiki_identity_uses_the_original_quote_and_the_claim_subject():
    row = {"entity_id": "20261234", "quote": "学号：20261234，姓名：张三。", "source": {"evidence_id": "origin"}}
    result = {"ok": True, "data": {"claims": [row]}}
    calls = [{"name": "wiki_read_page", "result": result}]
    assert scoped_students(calls, "查询学号 20261234 的研究记录") == [{"student_id": "20261234", "name": "张三"}]
    row["conflicted"] = True
    assert not scoped_students(calls, "查询学号 20261234 的研究记录")


@pytest.mark.anyio
async def test_raw_evidence_does_not_short_circuit_required_table_calculation(library):
    kb, files = library
    question = "核对 G3 的取值范围，再计数符合条件的记录。"
    model = Model(call("retrieve_document", query="G3 的取值范围", scope={"file_id": files["字段字典.txt"]}),
                  call("aggregate_table", file_id=files["差旅台账.csv"], sheet="CSV", operation="count"),
                  {"content": "取值范围是 0 至 20，表格匹配 2 条。"})
    result = await run_agent(question, client=model, knowledge_base_id=kb, session_id="raw-plus-table")
    assert result["status"] == "completed"
    assert [item["name"] for item in result["tool_calls"]] == ["retrieve_document", "aggregate_table"]
    assert result["tool_calls"][1]["result"]["data"]["results"][0]["value"] == 2
    assert "aggregate_table" in {item["function"]["name"] for item in model.requests[1][1]}
