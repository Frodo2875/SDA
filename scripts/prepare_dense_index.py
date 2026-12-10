"""Build the optional OpenAI-compatible index for registered document chunks."""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file-id", action="append", help="Limit indexing to these file IDs")
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 128:
        parser.error("--batch-size must be between 1 and 128")
    if any(not re.fullmatch(r"[0-9a-f]{32}", file_id) for file_id in args.file_id or []):
        parser.error("invalid --file-id")

    from backend import database
    from backend.services.embedding_service import OpenAICompatibleEmbeddingProvider

    try:
        provider = OpenAICompatibleEmbeddingProvider.from_env()
    except ValueError:
        parser.error("check SDA_EMBEDDING_BASE_URL, SDA_EMBEDDING_MODEL, SDA_EMBEDDING_DIMENSIONS and timeout")
    database.initialize_database()
    count = database.EMBEDDING_REPOSITORY.build_index(
        provider, file_ids=args.file_id, batch_size=args.batch_size,
    )
    print(f"{provider.model_key} · {count} vectors written")


if __name__ == "__main__":
    main()
