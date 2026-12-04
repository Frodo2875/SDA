"""Probe long TXT paragraphs and explicit parser limits in a temporary database."""
import argparse
import json
from pathlib import Path
import resource
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def probe():
    from backend import database
    from backend.services.file_upload import save_uploaded_file
    from backend.services.document_index import retrieve_document
    from backend.services.evidence_locator import locate_evidence
    from backend.services.multiformat_parser import MAX_SOURCE_BYTES, MAX_TEXT_CHARACTERS
    from backend.tools import excel_utils

    results = []
    with tempfile.TemporaryDirectory(prefix="sda-long-document-") as directory:
        excel_utils.DATA_DIR = Path(directory)
        database.DB_PATH = Path(directory) / "app.db"
        database.initialize_database()
        for length in [100_000, 1_000_000, MAX_TEXT_CHARACTERS]:
            marker = " tailneedle"
            pattern = "教学考勤与选课材料。"
            text = (pattern * (length // len(pattern) + 1))[:length - len(marker)] + marker
            before = database.DB_PATH.stat().st_size
            started = time.perf_counter()
            uploaded = save_uploaded_file(f"long_{length}.txt", text.encode())
            ingest = time.perf_counter() - started
            if not uploaded["ok"]:
                raise RuntimeError(uploaded)
            file_id = uploaded["data"]["file_id"]
            started = time.perf_counter()
            result = retrieve_document({"file_id": file_id}, "tailneedle", 1)
            query_ms = (time.perf_counter() - started) * 1000
            evidence = result["evidence"][0]
            location = locate_evidence(evidence["evidence_id"])
            with database._connect() as connection:
                chunks = connection.execute("SELECT COUNT(*) FROM document_chunks WHERE file_id = ?", (file_id,)).fetchone()[0]
            assert location["ok"] and "tailneedle" in location["data"]["text"]
            results.append(dict(characters=length, source_bytes=len(text.encode()), chunks=chunks,
                                database_growth_bytes=database.DB_PATH.stat().st_size - before,
                                ingest_seconds=round(ingest, 3), query_ms=round(query_ms, 2),
                                peak_rss_mb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2),
                                evidence_locatable=True))
        for name, content in [("too_many_characters.txt", b"a" * (MAX_TEXT_CHARACTERS + 1)),
                              ("too_many_bytes.txt", b"a" * (MAX_SOURCE_BYTES + 1))]:
            result = save_uploaded_file(name, content)
            assert not result["ok"] and result["error_code"] == "INVALID_FILE_CONTENT"
            assert database.get_file_record(name) is None
            results.append(dict(file=name, rejected=True, registered=False, error_code=result["error_code"]))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("/tmp/sda-document-limits.json"))
    args = parser.parse_args()
    result = probe()
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
