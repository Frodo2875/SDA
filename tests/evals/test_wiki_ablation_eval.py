from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from backend.services.agentic_retrieval import use_wiki_for_question


SCRIPT = Path(__file__).resolve().parents[2] / "evals" / "evaluate_wiki.py"
SPEC = spec_from_file_location("evaluate_wiki", SCRIPT)
evaluation = module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


def test_ablation_numeric_grading_requires_real_exact_aggregation():
    expected = {"value": "150.75", "operation": "max"}
    call = {"name": "aggregate_table", "result": {
        "ok": True, "data": {"operation": "max", "results": [{"value": 150.75}]},
    }}
    result = {"status": "completed", "answer": "最大值为150.750元。", "tool_calls": [call]}
    assert evaluation.score_answer(expected, result)["answer_correct"]
    assert not evaluation.score_answer(expected, {**result, "answer": "150.7499"})["answer_correct"]
    assert not evaluation.score_answer(expected, {**result, "tool_calls": []})["answer_correct"]


def test_ablation_summary_preserves_denominators_and_unknown_usage():
    turns = [
        {"answer_correct": True, "evidence": [{"located": True}], "latency_ms": 30,
         "expected_sources": ["a.md", "b.md"], "source_coverage": False,
         "wiki_prefetch": ["wiki"], "wiki_answer_requests": 1, "normal_model_requests": 1,
         "budget_compression_requests": 1, "compressed_tool_messages": 2},
        {"answer_correct": False, "evidence": [], "latency_ms": 90,
         "expected_sources": ["table.csv"], "source_coverage": False,
         "wiki_prefetch": [], "wiki_answer_requests": 0, "normal_model_requests": 1,
         "budget_compression_requests": 0, "compressed_tool_messages": 0},
    ]
    cases = [{"category": "synthesis", "correct": True, "turns": [turns[0]]},
             {"category": "table", "correct": False, "turns": [turns[1]]}]
    stats = evaluation.summarize(cases, evaluation.usage_total([]),
                                 evaluation.usage_total([{"total_tokens": 50}, {"total_tokens": None}]))
    assert stats["answer_accuracy"] == evaluation.ratio(1, 2)
    assert stats["evidence_locatable"] == evaluation.ratio(1, 1)
    assert stats["expected_source_coverage"] == evaluation.ratio(0, 2)
    assert stats["latency_ms"] == {"mean": 60, "p95": 90, "turns": 2}
    assert stats["budget_compression_requests"] == 1 and stats["wiki_to_raw_after_model"] == 1
    assert stats["compile_tokens"]["total_tokens"] == 0
    assert stats["query_tokens"]["reported_tokens"] == 50 and stats["total_tokens"] is None


@pytest.mark.parametrize(("question", "expected"), [
    ("汇总差旅台账里状态为已审核的记录，给出累计报销金额。", False),
    ("汇总差旅台账中工程部报销金额的最大值。", False),
    ("跨文档综合差旅台账和项目归档的责任说明。", True),
    ("汇总 S001 的竞赛结果和志愿服务职责。", True),
])
def test_tuned_wiki_route_keeps_table_aggregation_on_python_path(question, expected):
    assert use_wiki_for_question(question, "fixture-library") is expected
