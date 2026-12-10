"""Persistent lookup records for Evidence 2.0 source navigation."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any


ConnectionFactory = Callable[[], sqlite3.Connection]


class EvidenceRepository:
    """Resolve an opaque evidence ID without trusting frontend locator fields."""

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory

    def save(self, evidence: dict[str, Any], *, created_at: str) -> None:
        with self._connection_factory() as connection:
            connection.execute(
                """
                INSERT INTO evidence_locations (
                    evidence_id, file_id, locator_json, created_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(evidence_id) DO UPDATE SET
                    file_id = excluded.file_id,
                    locator_json = excluded.locator_json,
                    created_at = excluded.created_at
                """,
                (
                    evidence["evidence_id"],
                    evidence["file_id"],
                    json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )

    def get(self, evidence_id: str) -> dict[str, Any] | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                "SELECT locator_json FROM evidence_locations WHERE evidence_id = ?",
                (evidence_id,),
            ).fetchone()
        return json.loads(row["locator_json"]) if row is not None else None

    @staticmethod
    def archive_unchanged_chunks(
        connection: sqlite3.Connection, file_id: str, raw_sha256: str,
        new_chunks: list[dict[str, Any]],
    ) -> None:
        """Keep issued references when only the split of a canonical block changed."""
        new_ids = {chunk["chunk_id"] for chunk in new_chunks}
        full_blocks: dict[str, dict[str, Any]] = {}
        boundary_blocks = set()
        for chunk in new_chunks:
            metadata = chunk["metadata"]
            block_id = metadata.get("block_id")
            if block_id and metadata.get("block_content_scope") != "chunk":
                full_blocks[block_id] = metadata
            if block_id and metadata.get("chunker") == "boundary":
                boundary_blocks.add(block_id)

        rows = connection.execute("""
            SELECT e.evidence_id, c.chunk_id, c.chunk_text, c.page_no, c.metadata_json
            FROM evidence_locations e JOIN document_chunks c
                ON c.chunk_id = json_extract(e.locator_json, '$.chunk_id') AND c.file_id = e.file_id
            WHERE e.file_id = ?
        """, (file_id,))
        for row in rows:
            if row["chunk_id"] in new_ids:
                continue
            old = json.loads(row["metadata_json"])
            block_id = old.get("block_id")
            current = full_blocks.get(block_id)
            if not current or (block_id not in boundary_blocks and old.get("chunker") != "boundary"):
                continue
            stable_fields = ("paragraph_no", "paragraph_start", "paragraph_end", "line_number", "line_end",
                             "heading_path", "slide_number", "region_id", "table_id", "cell_id", "bbox")
            if any(old.get(field) != current.get(field) for field in stable_fields):
                continue
            block = current.get("block") or {}
            content = block.get("content", "")
            start = old.get("block_content_start", 0)
            end = old.get("block_content_end", len(row["chunk_text"]))
            if block.get("page_no") != row["page_no"] or content[start:end] != row["chunk_text"]:
                continue
            old.pop("block", None)  # A preview needs the selected span, not the entire old block.
            chunk = {"chunk_id": row["chunk_id"], "chunk_text": row["chunk_text"],
                     "page_no": row["page_no"], "metadata": old}
            connection.execute("""
                INSERT OR REPLACE INTO document_citation_anchors
                    (evidence_id, file_id, raw_sha256, chunk_json) VALUES (?, ?, ?, ?)
            """, (row["evidence_id"], file_id, raw_sha256, json.dumps(chunk, ensure_ascii=False)))

    def get_citation_anchor(self, evidence_id: str, file_id: str) -> tuple[str, dict[str, Any]] | None:
        with self._connection_factory() as connection:
            row = connection.execute("""
                SELECT raw_sha256, chunk_json FROM document_citation_anchors
                WHERE evidence_id = ? AND file_id = ?
            """, (evidence_id, file_id)).fetchone()
        return (row["raw_sha256"], json.loads(row["chunk_json"])) if row is not None else None
