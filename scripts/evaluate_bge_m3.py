"""Compare existing retrieval and BGE-M3 with the real UCI attribute dictionary."""

import argparse
import json
import os
import statistics
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CASES = (
    (36, "期末总成绩的取值范围"), (31, "这个数据集用哪个字段记录学生缺课次数？"),
    (14, "从家里到学校的通勤需要多长时间？"), (15, "学生每周花多少时间学习？"),
    (19, "学生是否额外参加付费补习？"), (23, "学生家里有没有网络接入？"),
    (22, "学生毕业后是否想继续接受高等教育？"), (16, "以前没有通过的课程门数"),
    (20, "学生是否参加课外活动？"), (7, "学生父母是否住在一起"),
    (13, "学生由谁监护？"), (6, "学生家里有几个人？"),
    (36, "final year grade"), (31, "number of school absences"),
    (14, "home to school travel time"), (15, "weekly study time"),
    (19, "extra paid classes"), (23, "Internet access at home"),
    (22, "wants to take higher education"), (16, "number of past class failures"),
    (20, "extra-curricular activities"), (7, "parent's cohabitation status"),
    (13, "student's guardian"), (6, "family size"),
)
OUT_OF_SCOPE = ("今天北京的天气如何？", "怎样重置家里的路由器？",
                "how to install a Python package", "monthly rainfall forecast")


def evaluate(model_dir: Path, archive: Path) -> dict:
    from backend import database
    from backend.services import bge_m3
    from backend.services.document_index import retrieve_document
    from backend.services.evidence_locator import locate_evidence
    from backend.services.file_upload import save_uploaded_file
    from backend.tools import excel_utils

    with ZipFile(archive) as outer, ZipFile(BytesIO(outer.read("student.zip"))) as inner:
        corpus = inner.read("student.txt")
    corpus.decode("utf-8")

    with tempfile.TemporaryDirectory(prefix="sda-bge-eval-") as folder, patch.dict(os.environ):
        database.DB_PATH = Path(folder) / "app.db"
        excel_utils.DATA_DIR = Path(folder)
        database.initialize_database()
        row = save_uploaded_file("student.txt", corpus, "text/plain")
        assert row["ok"], row
        file_id = row["data"]["file_id"]
        started = perf_counter()
        encoder = bge_m3.load_model(str(model_dir))
        count = bge_m3.build_index(encoder, file_ids=[file_id])
        report = {"model": encoder.model_key, "chunks": count,
                  "load_and_index_seconds": round(perf_counter() - started, 3), "runs": {}}
        assert count > 0
        for mode in ("hash", "bge_m3_hybrid"):
            if mode == "hash":
                os.environ["SDA_EMBEDDING_PROVIDER"] = "hash"
            else:
                os.environ["SDA_EMBEDDING_PROVIDER"] = "bge_m3"
                os.environ["SDA_BGE_M3_MODEL_DIR"] = str(model_dir)
            cases = []
            for index, (expected_line, query) in enumerate(CASES):
                started = perf_counter()
                result = retrieve_document({"file_id": file_id}, query, 5)
                duration = (perf_counter() - started) * 1000
                evidence = result["evidence"]
                ranked_lines = [item.get("line_number") for item in evidence]
                rank = ranked_lines.index(expected_line) + 1 if expected_line in ranked_lines else None
                if rank is not None:
                    located = locate_evidence(evidence[rank - 1]["evidence_id"])
                    assert located["ok"] and located["data"]["line_number"] == expected_line
                cases.append({"query": query, "language": "zh" if index < len(CASES) // 2 else "en",
                              "expected_line": expected_line, "rank": rank, "ranked_lines": ranked_lines,
                              "semantic_candidate_count": result["data"]["semantic_candidate_count"],
                              "duration_ms": round(duration, 2)})
            report["runs"][mode] = {"cases": cases, "median_ms": round(statistics.median(x["duration_ms"] for x in cases), 2),
                                     "hit_at_1": sum(x["rank"] == 1 for x in cases),
                                     "hit_at_5": sum(x["rank"] is not None for x in cases)}
            unrelated = []
            for query in OUT_OF_SCOPE:
                result = retrieve_document({"file_id": file_id}, query, 5)
                scores = result["data"]["score_details"]
                unrelated.append({"query": query, "returned_evidence": bool(result["evidence"]),
                                  "max_semantic_score": max((score.get("semantic_score", 0) for score in scores), default=0)})
            report["runs"][mode]["out_of_scope"] = unrelated
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--archive", type=Path, default=ROOT / "data/public_datasets/student_performance/source.zip")
    parser.add_argument("--output", type=Path, default=Path("/tmp/sda-bge-m3-evaluation.json"))
    args = parser.parse_args()
    report = evaluate(args.model_dir.resolve(), args.archive)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print({mode: {key: value for key, value in result.items() if key not in {"cases", "out_of_scope"}}
           for mode, result in report["runs"].items()})
