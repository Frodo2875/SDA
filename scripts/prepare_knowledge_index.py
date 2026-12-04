"""Prepare derived vectors for existing chunks without reparsing/OCR or changing sources."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=128)
    args = parser.parse_args()
    from backend import database

    database.initialize_database()
    count = database.DOCUMENT_REPOSITORY.backfill_hash_vectors(args.batch_size)
    print(json.dumps({"updated_vectors": count, "source_chunks_changed": False}))
