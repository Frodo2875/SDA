"""Build the optional BGE-M3 index from active document chunks."""

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", default=os.getenv("SDA_BGE_M3_MODEL_DIR"))
    parser.add_argument("--file-id", action="append", help="Limit indexing to these file IDs")
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()
    if not args.model_dir:
        parser.error("provide --model-dir or SDA_BGE_M3_MODEL_DIR")
    if not 1 <= args.batch_size <= 128:
        parser.error("--batch-size must be between 1 and 128")
    if any(not re.fullmatch(r"[0-9a-f]{32}", file_id) for file_id in args.file_id or []):
        parser.error("invalid --file-id")

    from backend import database
    from backend.services.bge_m3 import build_index, load_model

    database.initialize_database()
    encoder = load_model(str(Path(args.model_dir).resolve()))
    count = build_index(encoder, file_ids=args.file_id, batch_size=args.batch_size)
    print(f"{encoder.model_key} · {count} vectors written")


if __name__ == "__main__":
    main()
