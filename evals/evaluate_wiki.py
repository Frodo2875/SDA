"""Run SDA's real chat and cold-ingest ablation on an isolated, synthetic corpus."""

import argparse
import asyncio
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, time
from unittest.mock import patch
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import database
from backend.agent import WIKI_ANSWER_PROMPT, run_agent
from backend.llm_client import LLMAPIError, LLMClient
from backend.main import app
from backend.repositories.knowledge_repository import KnowledgeRepository
from backend.repositories.wiki_repository import MAX_ATTEMPTS
from backend.services import agentic_retrieval, bge_m3
from backend.services.file_upload import save_uploaded_file
from backend.services.hybrid_retrieval import RRF_K, VECTOR_MIN_SCORE, hybrid_retrieve
from backend.tools import excel_utils
from backend.wiki.compiler import repository, revision_path, run_next_job
from backend.wiki.query import wiki_status

MODES = {
    "baseline": ("legacy", "hash", False),
    "rag": ("boundary", "bge_m3", False),
    "full": ("boundary", "bge_m3", True),
}
NUMBER = re.compile(r"(?<![a-zA-Z0-9_.])[-+]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?![a-zA-Z0-9_.])")


class MeteredClient(LLMClient):
    """Count actual provider usage at the chat client shared with the Wiki worker."""

    def __init__(self, model: str | None):
        super().__init__(model=model)
        self.records = []

    async def create_chat_completion(self, messages, tools):
        usage = {}
        model = None
        is_wiki_answer = not tools and any(item["role"] == "system" and item.get("content") == WIKI_ANSWER_PROMPT
                                           for item in messages)
        try:
            result = await super().create_chat_completion(messages, tools)
            usage = result.get("_usage", {})
            model = result.get("_model")
            return result
        finally:
            total = usage.get("total_tokens")
            prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
            completion = usage.get("completion_tokens", usage.get("output_tokens"))
            if total is None and prompt is not None and completion is not None:
                total = prompt + completion
            self.records.append({"total_tokens": total, "model": model, "wiki_answer_request": is_wiki_answer})


@contextmanager
def isolated_store(mode, model_dir):
    chunker, embeddings, _ = MODES[mode]
    with TemporaryDirectory(prefix=f"sda-ablation-{mode}-") as folder, patch.dict(os.environ, {
        "SDA_CHUNKER": chunker, "SDA_EMBEDDING_PROVIDER": embeddings,
        "SDA_BGE_M3_MODEL_DIR": str(model_dir) if embeddings == "bge_m3" else "",
    }), patch.object(database, "DB_PATH", Path(folder) / "app.db"), patch.object(
        excel_utils, "DATA_DIR", Path(folder)
    ):
        database.initialize_database()
        yield


def elapsed(started):
    return round((perf_counter() - started) * 1_000, 2)


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "rate": round(numerator / denominator, 6) if denominator else None}


def usage_total(records):
    measured = [row["total_tokens"] for row in records if row["total_tokens"] is not None]
    return {"total_tokens": sum(measured) if len(measured) == len(records) else None,
            "reported_tokens": sum(measured), "calls": len(records), "calls_with_usage": len(measured)}


def normalized(text):
    return re.sub(r"[\s*`]", "", text).casefold()


def score_answer(turn, result):
    given = result["answer"]
    status = result["status"]
    if "value" in turn:
        expected = Decimal(turn["value"])
        numbers = [Decimal(value.replace(",", "")) for value in NUMBER.findall(given)]
        exact_output = status == "completed" and numbers == [expected]
        exact_tool = any(
            call["name"] == "aggregate_table"
            and call["result"].get("ok")
            and call["result"]["data"].get("operation") == turn["operation"]
            and [Decimal(str(row["value"])) for row in call["result"]["data"].get("results", [])
                 if row.get("value") is not None] == [expected]
            for call in result.get("tool_calls", [])
        )
        return {"answer_correct": exact_output and exact_tool, "exact_answer_value": exact_output,
                "exact_parameterized_tool_value": exact_tool}
    text = normalized(given)
    missing = [group for group in turn["facts"] if not any(normalized(item) in text for item in group)]
    forbidden = [word for word in turn.get("forbidden", []) if normalized(word) in text]
    return {"answer_correct": status in {"completed", "clarification_required"} and not missing and not forbidden,
            "missing_fact_alternatives": missing, "matched_forbidden": forbidden}


async def locate_all(http, result, session_id):
    citations = {}
    for item in result.get("evidence", []):
        if evidence_id := item.get("evidence_id"):
            citations[evidence_id] = item
    checks = []
    for evidence_id, item in citations.items():
        response = await http.get(f"/api/evidence/{evidence_id}/locate", params={"session_id": session_id})
        payload = response.json()
        location = payload.get("data") or {}
        located = (response.is_success and payload.get("ok") is True and bool(item.get("file_id"))
                   and location.get("file_id") == item["file_id"] and any(
                       location.get(key) is not None for key in (
                           "line_number", "paragraph_no", "page_no", "cell", "row_number", "chunk_id", "bbox"
                       )
                   ))
        checks.append({"evidence_id": evidence_id, "file_name": item.get("file_name"),
                       "located": located, "location_type": location.get("location_type"),
                       "http_status": response.status_code})
    return checks


def trace_summary(session_id):
    traces = database.get_session_trace_records(session_id, limit=1000)
    budget, routes, early_stops = [], [], []
    for row in traces:
        if row["event_type"] == "llm_call":
            budget.append(json.loads(row.get("metrics_json") or "{}"))
        elif row["event_type"] == "wiki_route":
            routes.append(row["result_status"])
        elif row["event_type"] == "retrieval_early_stop":
            early_stops.append(row["result_status"])
    return {
        "wiki_prefetch": routes,
        "retrieval_early_stops": early_stops,
        "budget_compression_requests": sum(bool(metrics.get("compressed_tool_messages")
                                                or metrics.get("compacted_context")
                                                or metrics.get("compressed_history_messages")
                                                or metrics.get("compressed_wiki_evidence")) for metrics in budget),
        "compressed_tool_messages": sum(metrics.get("compressed_tool_messages", 0) for metrics in budget),
        "max_input_estimate": max((metrics.get("estimated_input_tokens", 0) for metrics in budget), default=None),
        "budget_trace_events": len(budget),
    }


def retrieval_probes(spec, file_names, model_dir):
    probes = []
    id_to_name = {file_id: name for name, file_id in file_names.items()}
    for row in spec:
        candidates = bge_m3.search(str(model_dir), file_ids=list(id_to_name), query=row["query"],
                                   limit=100, page_no=None, metadata_filters={}, min_score=0.0)
        fused = hybrid_retrieve(file_ids=list(id_to_name), query=row["query"], limit=5)
        probes.append({**row, "dense_top_5": [
            {"file": id_to_name[item["file_id"]], "score": item["semantic_score"]} for item in candidates[:5]
        ], "hybrid_top_5": [id_to_name[item["file_id"]] for item in fused["rows"]]})
    sweep = {}
    positives = [row for row in probes if row.get("source")]
    negatives = [row for row in probes if not row.get("source")]
    for threshold in (0.45, bge_m3.MIN_SCORE, 0.55, 0.60):
        sweep[str(threshold)] = {
            "positive_hit_at_5": ratio(sum(any(hit["file"] == row["source"] and hit["score"] >= threshold
                                              for hit in row["dense_top_5"]) for row in positives), len(positives)),
            "negative_with_candidate": ratio(sum(any(hit["score"] >= threshold
                                                     for hit in row["dense_top_5"]) for row in negatives), len(negatives)),
        }
    return {"probes": probes, "dense_threshold_sweep": sweep, "hybrid_default": {
        "positive_hit_at_5": ratio(sum(row["source"] in row["hybrid_top_5"] for row in positives), len(positives)),
        "negative_with_candidate": ratio(sum(bool(row["hybrid_top_5"]) for row in negatives), len(negatives)),
    }}


def summarize(cases, compile_usage, query_usage):
    turns = [turn for case in cases for turn in case["turns"]]
    citations = [citation for turn in turns for citation in turn["evidence"]]
    table = [turn for case in cases if case["category"] == "table" for turn in case["turns"]]
    required = [turn for turn in turns if turn["expected_sources"]]
    latency = sorted(turn["latency_ms"] for turn in turns)
    compilation = compile_usage["total_tokens"]
    query = query_usage["total_tokens"]
    return {
        "answer_accuracy": ratio(sum(row["correct"] for row in cases), len(cases)),
        "accuracy_by_category": {
            category: ratio(sum(case["correct"] for case in cases if case["category"] == category),
                            sum(case["category"] == category for case in cases))
            for category in sorted({case["category"] for case in cases})
        },
        "evidence_locatable": ratio(sum(row["located"] for row in citations), len(citations)),
        "expected_source_coverage": ratio(sum(row["source_coverage"] for row in required), len(required)),
        "table_zero_error": ratio(sum(row["answer_correct"] for row in table), len(table)),
        "latency_ms": {"mean": round(statistics.mean(latency), 2)
                       if latency else None, "p95": latency[math.ceil(0.95 * len(latency)) - 1] if latency else None,
                       "turns": len(latency)},
        "budget_compression_requests": sum(row["budget_compression_requests"] for row in turns),
        "compressed_tool_messages": sum(row["compressed_tool_messages"] for row in turns),
        "query_tokens": query_usage,
        "compile_tokens": compile_usage,
        "total_tokens": compilation + query if compilation is not None and query is not None else None,
        "table_wiki_prefetches": sum(bool(row["wiki_prefetch"]) for row in table),
        "table_wiki_model_requests": sum(row["wiki_answer_requests"] for row in table),
        "wiki_to_raw_after_model": sum(bool(row["wiki_answer_requests"] and row["normal_model_requests"]) for row in turns),
        "tool_round_exhausted": sum(row.get("status") == "max_tool_rounds_exceeded" for row in turns),
        "retrieval_early_stops": sum(len(row.get("retrieval_early_stops", ())) for row in turns),
    }


async def run_mode(name, fixture, client, model_dir, repeats):
    chunker, embeddings, enabled = MODES[name]
    with isolated_store(name, model_dir):
        kb = KnowledgeRepository(database._connect)
        knowledge_base_id = kb.create("Synthetic ablation", "", database.utc_now())
        file_names = {}
        started = perf_counter()
        for name_in_corpus, content in fixture["corpus"].items():
            result = save_uploaded_file(name_in_corpus, content.encode())
            if not result["ok"]:
                raise RuntimeError(f"Could not index {name_in_corpus}: {result.get('error_code')}")
            file_id = result["data"]["file_id"]
            kb.attach(knowledge_base_id, file_id, database.utc_now())
            file_names[name_in_corpus] = file_id
        chunk_rows = [row for file_id in file_names.values() for row in database.get_document_chunks(file_id)]
        chunks = len(chunk_rows)
        boundary_chunks = sum(row["metadata"].get("chunker") == "boundary" for row in chunk_rows)
        dense_key, vectors = None, 0
        if embeddings == "bge_m3":
            encoder = bge_m3.load_model(str(model_dir))
            dense_key = encoder.model_key
            vectors = bge_m3.build_index(encoder, file_ids=list(file_names.values()))
            if not chunks or vectors != chunks:
                raise RuntimeError(f"Dense index incomplete: {vectors}/{chunks} vectors")
        indexing_ms = elapsed(started)

        repository().configure(knowledge_base_id, enabled=enabled)
        mark = len(client.records)
        started = perf_counter()
        claims, skipped = 0, []
        state = wiki_status(knowledge_base_id)
        compile_errors = []
        if enabled:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                if not await run_next_job(client):
                    raise RuntimeError("The isolated Wiki compile job was not available")
                state = wiki_status(knowledge_base_id)
                if state["status"] == "ready":
                    break
                code = state.get("error_code")
                compile_errors.append(code)
                print(f"{name} compile attempt {attempt}: {code}", flush=True)
                if attempt < MAX_ATTEMPTS:
                    retry_at = repository().state(knowledge_base_id)["retry_at"]
                    await asyncio.sleep(max(0, retry_at - time()) + 0.05)
            if state["status"] != "ready":
                raise RuntimeError(f"Wiki did not publish: {state['error_code']}")
            manifest_file = revision_path(knowledge_base_id, state["revision_id"]) / "manifest.json"
            snapshot = json.loads(manifest_file.read_bytes())
            claims, skipped = len(snapshot["claims"]), snapshot["skipped_sources"]
            if not claims or skipped or snapshot["model_key"] != dense_key:
                raise RuntimeError("Wiki compilation missed source documents or dense claims")
            print(f"{name} published {claims} claims from the cold corpus", flush=True)
        compile_ms = elapsed(started)
        compile_usage = usage_total(client.records[mark:])
        probes = retrieval_probes(fixture["retrieval_probes"], file_names, model_dir) if name == "rag" else None

        case_results = []
        query_mark = len(client.records)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sda-eval") as http:
            for repeat in range(repeats):
                for case in fixture["cases"]:
                    session_id = f"eval-{repeat}-{case['id']}"
                    turns = []
                    for index, turn in enumerate(case["turns"], 1):
                        start_call = len(client.records)
                        started = perf_counter()
                        try:
                            result = await run_agent(turn["question"], client=client, session_id=session_id,
                                                     knowledge_base_id=knowledge_base_id)
                        except LLMAPIError:
                            result = {"status": "model_api_error", "answer": "", "tool_calls": []}
                        latency = elapsed(started)
                        trace = trace_summary(session_id)
                        interval = {key: trace[key] - sum(previous[key] for previous in turns)
                                    for key in ("budget_compression_requests", "compressed_tool_messages",
                                                "budget_trace_events")}
                        previous_wiki = sum(len(previous["wiki_prefetch"]) for previous in turns)
                        previous_stops = sum(len(previous["retrieval_early_stops"]) for previous in turns)
                        evidence = await locate_all(http, result, session_id)
                        sources = turn.get("sources", [])
                        located_sources = {row["file_name"] for row in evidence if row["located"]}
                        calls = client.records[start_call:]
                        wiki_requests = sum(call["wiki_answer_request"] for call in calls)
                        tool_calls = result.get("tool_calls", [])
                        raw_retrieval = [call["result"].get("data", {}) for call in tool_calls
                                         if call["name"] == "retrieve_document" and call["result"].get("ok")]
                        if embeddings == "bge_m3" and any(
                            row.get("fallback_reason") == "BGE_M3_UNAVAILABLE" for row in raw_retrieval
                        ):
                            raise RuntimeError("Dense retrieval fell back unexpectedly")
                        turns.append({
                            "turn": index, "question": turn["question"], "answer": result["answer"],
                            "status": result["status"], "latency_ms": latency,
                            "expected": {k: v for k, v in turn.items() if k not in {"question", "sources"}},
                            **score_answer(turn, result), **interval, "evidence": evidence,
                            "expected_sources": sources, "source_coverage": set(sources) <= located_sources,
                            "wiki_prefetch": trace["wiki_prefetch"][previous_wiki:],
                            "retrieval_early_stops": trace["retrieval_early_stops"][previous_stops:],
                            "wiki_answer_requests": wiki_requests, "normal_model_requests": len(calls) - wiki_requests,
                            "tools": [call["name"] for call in tool_calls],
                            "usage": usage_total(calls), "models": sorted({call["model"] for call in calls if call["model"]}),
                            "max_session_input_estimate": trace["max_input_estimate"],
                            "raw_retrievals": [{key: row.get(key) for key in ("keyword_candidate_count",
                                                "vector_candidate_count", "semantic_candidate_count", "fallback_reason")}
                                               for row in raw_retrieval],
                        })
                    correct = all(turn["answer_correct"] for turn in turns)
                    case_results.append({"id": case["id"], "category": case["category"], "repeat": repeat + 1,
                                         "correct": correct, "turns": turns})
                    print(f"{name} {repeat + 1} {case['id']} {'PASS' if correct else 'FAIL'}", flush=True)
        query_usage = usage_total(client.records[query_mark:])
        return {"chunker": chunker, "embedding_provider": embeddings, "dense_model": dense_key,
                "wiki_enabled": enabled, "wiki_status": state["status"], "wiki_claims": claims,
                "files": len(file_names), "chunks": chunks, "boundary_chunks": boundary_chunks, "dense_vectors": vectors,
                "indexing_ms": indexing_ms, "wiki_compile_ms": compile_ms if enabled else 0,
                "wiki_compile_errors_before_publish": compile_errors,
                "metrics": summarize(case_results, compile_usage, query_usage),
                "retrieval_diagnostics": probes, "cases": case_results}


def percentage(metric):
    if metric["rate"] is None:
        return "—"
    return f'{metric["numerator"]}/{metric["denominator"]} ({metric["rate"]:.1%})'


def render_markdown(report):
    environment = report["environment"]
    lines = [
        "# SDA 真实模型消融评测", "",
        f'模型 **{environment["chat_model"]}**，服务 **{environment["provider_host"]}**，'
        f'每模式同一题集运行 **{environment["repeats"]}** 轮。',
        "", f'题集 SHA256 `{environment["case_sha256"]}`。', "",
        "| 指标 | " + " | ".join(report["modes"]) + " |",
        "| --- | " + " | ".join("---" for _ in report["modes"]) + " |",
    ]
    metrics = [mode["metrics"] for mode in report["modes"].values()]

    def row(title, values):
        lines.append("| " + " | ".join([title, *[str(value) if value is not None else "不可用" for value in values]]) + " |")

    row("回答准确率（按整题）", (percentage(m["answer_accuracy"]) for m in metrics))
    for category, title in (("synthesis", "跨文档综合"), ("table", "表格精确统计"), ("disambiguation", "多轮消歧")):
        row(title, (percentage(m["accuracy_by_category"].get(category, ratio(0, 0))) for m in metrics))
    for key, title in (
        ("evidence_locatable", "evidence_id 可定位率"),
        ("expected_source_coverage", "应有来源覆盖率"),
        ("table_zero_error", "表格数值零误差率"),
    ):
        row(title, (percentage(m[key]) for m in metrics))
    row("平均延迟（ms/轮）", (m["latency_ms"]["mean"] for m in metrics))
    row("P95 延迟（ms/轮）", (m["latency_ms"]["p95"] for m in metrics))
    row("触发 Token 预算压缩的请求数", (m["budget_compression_requests"] for m in metrics))
    row("受压缩的工具消息数", (m["compressed_tool_messages"] for m in metrics))
    if any("retrieval_early_stops" in m for m in metrics):
        row("触发检索早停的轮次", (m.get("retrieval_early_stops", 0) for m in metrics))
        row("用尽工具轮次的请求", (m.get("tool_round_exhausted", 0) for m in metrics))
    row("Wiki 冷编译 Token", (m["compile_tokens"]["total_tokens"] for m in metrics))
    row("查询 Token", (m["query_tokens"]["total_tokens"] for m in metrics))
    row("编译与查询合计 Token", (m["total_tokens"] for m in metrics))
    row("表格题 Wiki 预查询次数", (m["table_wiki_prefetches"] for m in metrics))
    row("表格题走 Wiki 模型请求次数", (m["table_wiki_model_requests"] for m in metrics))
    row("Wiki 模型后转原文的轮数", (m["wiki_to_raw_after_model"] for m in metrics))
    row("文档 chunk 数", (m["chunks"] for m in report["modes"].values()))
    row("Wiki 已发布声明数", (m["wiki_claims"] for m in report["modes"].values()))
    if any(m.get("wiki_compile_errors_before_publish") for m in report["modes"].values()):
        row("Wiki 发布前编译重试次数", (len(m.get("wiki_compile_errors_before_publish", [])) for m in report["modes"].values()))
    row("入库索引耗时（ms）", (m["indexing_ms"] for m in report["modes"].values()))
    row("Wiki 冷编译耗时（ms）", (m["wiki_compile_ms"] for m in report["modes"].values()))
    lines.extend(["", "## 错题与路由", ""])
    for mode_name, mode in report["modes"].items():
        failed = [f'{row["id"]}（第 {row["repeat"]} 轮）' for row in mode["cases"] if not row["correct"]]
        table_prefetch = [row["id"] for row in mode["cases"] if row["category"] == "table"
                          and any(turn["wiki_prefetch"] for turn in row["turns"])]
        lines.append(f'- **{mode_name}** 错题 ' + ("、".join(failed) or "无")
                     + "。表格 Wiki 预查询 " + ("、".join(table_prefetch) or "无") + "。")
    diagnostics = report["modes"].get("rag", {}).get("retrieval_diagnostics")
    if diagnostics:
        lines.extend(["", "## BGE-M3 阈值探针", "", "| 密集余弦门槛 | 相关文件 Hit@5 | 无关查询仍有稠密候选 |",
                      "| --- | --- | --- |"])
        for threshold, measures in diagnostics["dense_threshold_sweep"].items():
            lines.append(f'| {threshold} | {percentage(measures["positive_hit_at_5"])} | '
                         f'{percentage(measures["negative_with_candidate"])} |')
        if fused := diagnostics.get("hybrid_default"):
            lines.extend(["", f'默认三路 RRF 的相关文件 Hit@5 为 {percentage(fused["positive_hit_at_5"])}，'
                              f'无关查询有候选的比率为 {percentage(fused["negative_with_candidate"])}。'])
    if tuning := report.get("tuning_validation"):
        lines.extend(["", "## 调优后真实复跑", "", "| 量规 | 原路由 | 新默认路由 |", "| --- | --- | --- |"])
        for key, title in (("table_wiki_prefetches", "表格题 Wiki 预查询"),
                           ("table_wiki_model_requests", "表格题额外 Wiki 模型请求"),
                           ("table_zero_error", "表格零误差率"), ("synthesis_correct", "跨文档综合")):
            values = [tuning[side][key] for side in ("before", "after")]
            row(title, (percentage(value) if isinstance(value, dict) else value for value in values))
    if comparison := report.get("before_after"):
        lines.extend(["", "## 同题集修复前后对照", "",
                      "| 模式 | 多轮消歧 | 预算压缩请求数 | 平均延迟（ms） | P95（ms） | 耗尽工具轮次 |",
                      "| --- | --- | --- | --- | --- | --- |"])
        for mode, pair in comparison["modes"].items():
            pairs = [f"{pair['before'][key]} → {pair['after'][key]}" for key in (
                "disambiguation", "budget_compression_requests", "mean_ms", "p95_ms", "tool_round_exhausted"
            )]
            row(mode, pairs)
        if comparison["before_wiki_routing"] != environment["wiki_routing"]:
            lines.extend(["", "历史快照使用表格路由微调前配置，本次沿用当前的表格路由。"])
    if findings := report.get("findings"):
        lines.extend(["", "## 结论与默认值", "", *[f"- {item}" for item in findings]])
    lines.extend(["", "整题正确需要每一轮通过固定事实和禁止项规则。表格需最终数字与 Python 参数化聚合结果均精确一致。"
                  "定位率的分母是实际返回的不同 evidence_id（每轮去重），漏引证据由应有来源覆盖率衡量。",
                  "延迟按聊天轮次计算，包含真实模型调用和工具执行，证据 HTTP 核验单独执行。P95 采用 nearest-rank。"
                  "Token 使用模型 API 的实际 usage，本地 BGE-M3 推理无计费 Token。"
                  "题集为固定合成样本，结果受远端模型输出和服务排队影响。", ""])
    return "\n".join(lines)


async def evaluate(args):
    case_bytes = args.cases.read_bytes()
    fixture = json.loads(case_bytes)
    selected = set(args.case_id or [])
    if selected:
        available = {case["id"] for case in fixture["cases"]}
        if selected - available:
            raise ValueError(f"Unknown evaluation case: {', '.join(sorted(selected - available))}")
        fixture["cases"] = [case for case in fixture["cases"] if case["id"] in selected]
    client = MeteredClient(args.model)
    stamp = datetime.now(timezone.utc)
    commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True))
    report = {"format_version": 1, "environment": {
        "started_at": stamp.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "git_head": commit, "working_tree_changes": dirty, "python": platform.python_version(),
        "chat_model": client.model, "provider_host": urlsplit(client.base_url).hostname,
        "context_limit": client.token_budget.limits.context_limit, "input_budget": client.token_budget.limits.max_input_tokens,
        "reserved_output_tokens": client.token_budget.limits.reserved_output_tokens,
        "token_counter": client.token_budget.counter.method, "rrf_k": RRF_K, "hash_min_score": VECTOR_MIN_SCORE,
        "bge_min_score": bge_m3.MIN_SCORE, "repeats": args.repeats, "case_sha256": hashlib.sha256(case_bytes).hexdigest(),
        "selected_cases": [case["id"] for case in fixture["cases"]],
        "wiki_routing": args.wiki_routing,
    }, "modes": {}}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    previous = json.loads(args.compare_with.read_bytes()) if args.compare_with else None
    if previous:
        keys = ("case_sha256", "chat_model", "provider_host", "rrf_k", "bge_min_score", "input_budget",
                "reserved_output_tokens", "selected_cases", "repeats")
        if any(previous["environment"].get(key) != report["environment"][key] for key in keys):
            raise ValueError("Comparison requires the same cases, provider, model, retrieval and budget settings")
        report["before_after"] = {"before_wiki_routing": previous["environment"].get("wiki_routing"), "modes": {}}
    route = (patch.object(agentic_retrieval, "_is_table_aggregation", return_value=False)
             if args.wiki_routing == "pre_tuning" else nullcontext())
    with route:
        for name in args.mode or MODES:
            report["modes"][name] = await run_mode(name, fixture, client, args.model_dir.resolve(), args.repeats)
            if previous and name in previous["modes"]:
                report["before_after"]["modes"][name] = {
                    "before": comparable_metrics(previous["modes"][name]),
                    "after": comparable_metrics(report["modes"][name]),
                }
            (args.output_dir / "wiki_ablation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                                              encoding="utf-8")
            (args.output_dir / "wiki_ablation.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def comparable_metrics(mode):
    metrics = mode["metrics"]
    rate = metrics["accuracy_by_category"].get("disambiguation", ratio(0, 0))
    return {"disambiguation": f'{rate["numerator"]}/{rate["denominator"]}',
            "budget_compression_requests": metrics["budget_compression_requests"],
            "mean_ms": metrics["latency_ms"]["mean"], "p95_ms": metrics["latency_ms"]["p95"],
            "tool_round_exhausted": metrics.get("tool_round_exhausted", mode.get("turn_status_counts", {}).get(
                "max_tool_rounds_exceeded", 0))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=ROOT / "evals/wiki_cases.json")
    parser.add_argument("--model-dir", type=Path, required=True, help="Local BGE-M3 ONNX model directory")
    parser.add_argument("--model", help="Override the configured chat model while retaining the same service")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--compare-with", type=Path, help="Compare matching metrics against a prior JSON report")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--mode", choices=MODES, action="append", help="Run selected modes, default all three")
    parser.add_argument("--case-id", action="append", help="Select individual cases in fixture order")
    parser.add_argument("--wiki-routing", choices=("default", "pre_tuning"), default="default",
                        help="Use the current routing or reproduce the policy before the table-aggregation gate")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    asyncio.run(evaluate(args))
