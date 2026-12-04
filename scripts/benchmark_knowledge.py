"""Isolated upload/retrieval capacity probe; never opens the user's app.db.

Run with the project's Python: python scripts/benchmark_knowledge.py --help.
Each level runs in a fresh process so peak RSS and failures are independent.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import platform
import resource
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def probe(args):
    from backend import database
    from backend.services.file_upload import save_uploaded_file
    from backend.services.hybrid_retrieval import hybrid_retrieve
    from backend.tools import excel_utils
    from backend.services import document_index
    from backend.repositories.knowledge_repository import KnowledgeRepository

    if args.baseline_source:
        spec = importlib.util.spec_from_file_location("sda_baseline", args.baseline_source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        hybrid_retrieve = module.hybrid_retrieve
        document_index.hybrid_retrieve = hybrid_retrieve
    with tempfile.TemporaryDirectory(prefix="sda-capacity-") as directory:
        root = Path(directory)
        excel_utils.DATA_DIR = root
        database.DB_PATH = root / "app.db"
        database.initialize_database()
        repository = KnowledgeRepository(database._connect)
        knowledge_id = repository.create("capacity", "synthetic", database.utc_now())
        started = time.perf_counter()
        ids = []
        total_bytes = 0
        for number in range(args.files):
            lines = []
            for index in range(args.chunks):
                unique = f"needle{number:07d}x{index:04d}"
                # Diverse records rather than copies of one document.
                text = f"{unique} 学生活动签到、课程考勤与选课办理通知。学号 S{number:07d}，条目 {index}。"
                text += " ".join(hashlib.sha256(f"{number}:{index}:{j}".encode()).hexdigest()[:12] for j in range(12))
                lines.append(text)
            content = "\n".join(lines).encode()
            total_bytes += len(content)
            result = save_uploaded_file(f"考勤_{number:07d}.txt", content)
            if not result["ok"]:
                raise RuntimeError(result)
            ids.append(result["data"]["file_id"])
            if args.full_pipeline:
                repository.attach(knowledge_id, ids[-1], database.utc_now())
        ingest_seconds = time.perf_counter() - started
        durations, hits, fallbacks = [], 0, 0
        for sample in range(args.queries):
            number = sample * (args.files - 1) // max(1, args.queries - 1)
            query = f"needle{number:07d}x{args.chunks - 1:04d}"
            started = time.perf_counter()
            if args.full_pipeline:
                result = document_index.retrieve_document({"knowledge_base_id": knowledge_id}, query, 5)
                if not result["ok"]:
                    raise RuntimeError(result)
            else:
                result = hybrid_retrieve(file_ids=ids, query=query, limit=5)
            durations.append((time.perf_counter() - started) * 1000)
            if args.full_pipeline:
                hits += any(query in row["text_excerpt"] for row in result["evidence"])
                fallbacks += bool(result["data"].get("fallback_used"))
            else:
                hits += any(query in row["chunk_text"] for row in result["rows"])
                fallbacks += bool(result["fallback_used"])
        with database._connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM document_chunks").fetchone()[0]
            fts_count = connection.execute("SELECT COUNT(*) FROM document_chunks_fts").fetchone()[0]
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        p95 = sorted(durations)[math.ceil(0.95 * len(durations)) - 1]
        return dict(files=args.files, chunks=count, fts_chunks=fts_count,
                    source_bytes=total_bytes, database_bytes=database.DB_PATH.stat().st_size,
                    ingest_seconds=round(ingest_seconds, 3), query_ms=[round(x, 2) for x in durations],
                    p95_ms=round(p95, 2), peak_rss_mb=round(rss_mb, 2), hits_at_5=hits,
                    queries=len(durations), fallbacks=fallbacks, integrity=integrity,
                    passed=(hits == args.queries and fallbacks == 0 and integrity == "ok"
                            and count == fts_count == args.files * args.chunks
                            and p95 <= args.max_p95_ms and rss_mb <= args.max_rss_mb))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--levels", default="10,100,500,1000,2000")
    parser.add_argument("--chunks", type=int, default=20, help="lines/chunks per TXT file, each <900 characters")
    parser.add_argument("--queries", type=int, default=20, help="distributed exact-match probes; p95 includes first query")
    parser.add_argument("--max-p95-ms", type=float, default=3000)
    parser.add_argument("--max-rss-mb", type=float, default=512)
    parser.add_argument("--output", type=Path, default=Path("/tmp/sda-capacity.json"))
    parser.add_argument("--baseline-source", type=Path)
    parser.add_argument("--full-pipeline", action="store_true", help="include KB scope, eligibility and persisted evidence")
    parser.add_argument("--files", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.chunks < 1 or args.queries < 1 or (args.files is not None and args.files < 1):
        parser.error("files, chunks and queries must be positive")
    if args.files is not None:
        print(json.dumps(probe(args), ensure_ascii=False))
        return
    report = dict(python=sys.version, platform=platform.platform(),
                  mode="full_pipeline" if args.full_pipeline else "hybrid_retrieval",
                  chunks_per_file=args.chunks, max_p95_ms=args.max_p95_ms,
                  query_count=args.queries,
                  max_rss_mb=args.max_rss_mb, results=[])
    for files in map(int, args.levels.split(",")):
        command = [sys.executable, str(Path(__file__).resolve()), "--files", str(files),
                   "--chunks", str(args.chunks), "--max-p95-ms", str(args.max_p95_ms),
                   "--max-rss-mb", str(args.max_rss_mb), "--queries", str(args.queries)]
        if args.baseline_source:
            command += ["--baseline-source", str(args.baseline_source.resolve())]
        if args.full_pipeline:
            command += ["--full-pipeline"]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=600)
            if result.returncode:
                row = dict(files=files, passed=False, error=result.stderr[-2000:])
            else:
                row = json.loads(result.stdout.strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            row = dict(files=files, passed=False, error="level exceeded 600 seconds")
        report["results"].append(row)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(row, ensure_ascii=False), flush=True)
        if not row["passed"]:
            break


if __name__ == "__main__":
    main()
