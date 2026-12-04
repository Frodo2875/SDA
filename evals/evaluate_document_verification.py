"""Score the live UCI verification workflow with DSPy and fixed source oracles."""

import argparse
import json
from collections import Counter
from pathlib import Path
from time import perf_counter

import dspy
import httpx


def examples(fixture):
    cases = (
        ("small", "第一阶段成绩的取值范围是什么？", 34, ["0", "20"]),
        ("small", "第二阶段成绩的分数范围是多少？", 35, ["0", "20"]),
        ("small", "G3 的上下限是多少？", 36, ["0", "20"]),
        ("small", "学生年龄的最小和最大是多少？", 4, ["15", "22"]),
        ("small", "缺勤次数的数值范围是什么？", 31, ["0", "93"]),
        ("mixed", "期末总成绩的取值范围", 36, ["0", "20"]),
        ("mixed", "What is the range of G2?", 35, ["0", "20"]),
        ("mixed", "What is the range of student age?", 4, ["15", "22"]),
        ("scalar_only", "期末总成绩的取值范围", None, None),
        ("scalar_only", "G1 的分数范围是多少？", None, None),
        ("mixed", "Z99 的取值范围", None, None),
        ("small", "What is the range of Q99?", None, None),
    )
    return [
        dspy.Example(library=fixture[scope], scope=scope, query=query, expected_line=line,
                     expected_range=bounds, dictionary=fixture["dictionary"]).with_inputs("library", "query")
        for scope, query, line, bounds in cases
    ]


class LiveKnowledgeSearch(dspy.Module):
    def __init__(self, client, *, verified):
        super().__init__()
        self.client = client
        self.verified = verified

    def forward(self, library, query):
        started = perf_counter()
        response = self.client.post(f"/api/knowledge-bases/{library}/search", json={
            "query": query, "top_k": 1, "verify_evidence": self.verified,
        })
        response.raise_for_status()
        payload = response.json()
        if not payload["ok"]:
            raise RuntimeError(payload.get("error_code"))
        result = payload["data"]
        elapsed = (perf_counter() - started) * 1000
        evidence = result["evidence"]
        locator = {}
        if evidence:
            response = self.client.get(f"/api/evidence/{evidence[0]['evidence_id']}/locate")
            response.raise_for_status()
            body = response.json()
            if body["ok"]:
                locator = body["data"]
        verification = result.get("verification", {})
        return dspy.Prediction(
            status=result["status"], decision=verification.get("decision"),
            range_values=verification.get("range"), evidence_count=len(evidence),
            file_id=locator.get("file_id"), line=locator.get("line_number"),
            source_text=locator.get("text", ""), attempts=verification.get("attempts", 1),
            ms=round(elapsed, 2), verified=self.verified,
        )


def classify(gold, prediction):
    if gold.expected_range is None:
        if prediction.status in {"not_found", "insufficient_evidence"} and prediction.evidence_count == 0:
            return "correct_abstention"
        return "unsupported_evidence_returned"
    if prediction.evidence_count == 0:
        return "missing_evidence"
    if prediction.file_id != gold.dictionary or prediction.line != gold.expected_line:
        return "wrong_source"
    lower, upper = gold.expected_range
    if f"from {lower} to {upper}" not in prediction.source_text.casefold():
        return "source_does_not_state_range"
    if prediction.verified and prediction.range_values != gold.expected_range:
        return "wrong_extracted_range"
    return "correct_grounded_evidence"


def metric(gold, prediction, trace=None):
    return classify(gold, prediction) in {"correct_grounded_evidence", "correct_abstention"}


def evaluate(base_url, fixture):
    cases = examples(fixture)
    report = {"framework": "DSPy Evaluate", "version": dspy.__version__, "cases": len(cases), "runs": {}}
    with httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client:
        evaluator = dspy.Evaluate(devset=cases, metric=metric, num_threads=1, display_progress=False)
        for mode in ("raw", "verified"):
            outcome = evaluator(LiveKnowledgeSearch(client, verified=mode == "verified"))
            rows = []
            for gold, prediction, passed in outcome.results:
                rows.append({"query": gold.query, "scope": gold.scope, "expected_range": gold.expected_range,
                             "expected_line": gold.expected_line, "classification": classify(gold, prediction),
                             "passed": bool(passed), "prediction": dict(prediction.items())})
            report["runs"][mode] = {"score": outcome.score, "passed": sum(row["passed"] for row in rows),
                                    "categories": dict(Counter(row["classification"] for row in rows)),
                                    "cases": rows}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--fixture", type=Path, required=True,
                        help="JSON with small, mixed and scalar_only library IDs and dictionary file ID")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate(args.base_url, json.loads(args.fixture.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print({mode: run["categories"] for mode, run in report["runs"].items()})
