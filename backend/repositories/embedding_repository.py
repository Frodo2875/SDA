"""Persist and score the optional OpenAI-compatible dense index."""

import heapq
import json
import sqlite3
import struct
from collections.abc import Callable
from contextlib import closing
from typing import Any

from backend.repositories.document_repository import DocumentRepository
from backend.services.embedding_service import OpenAICompatibleEmbeddingProvider


class EmbeddingRepository:
    def __init__(self, connection_factory: Callable[[], sqlite3.Connection]) -> None:
        self._connection_factory = connection_factory

    def build_index(
        self, provider: OpenAICompatibleEmbeddingProvider, *,
        file_ids: list[str] | None = None, batch_size: int = 16,
    ) -> int:
        """Embed missing chunks in bounded batches and commit only active matches."""
        if not 1 <= batch_size <= 128:
            raise ValueError("batch size must be between 1 and 128")
        selected = "AND c.file_id IN (SELECT value FROM json_each(?))" if file_ids is not None else ""
        selection = (json.dumps(file_ids),) if file_ids is not None else ()
        codec = struct.Struct(f"<{provider.dimensions}f")
        last_id, written = "", 0
        while True:
            with closing(self._connection_factory()) as connection:
                rows = connection.execute(f"""
                    SELECT c.chunk_id, c.text_hash, c.chunk_text
                    FROM document_chunks c JOIN files f ON f.file_id = c.file_id
                    LEFT JOIN document_embedding_vectors v
                      ON v.chunk_id = c.chunk_id AND v.model_key = ?
                    WHERE c.chunk_id > ? AND f.lifecycle_status = 'ready'
                      AND f.queryable = 1 AND f.index_status = 'indexed'
                      AND (v.chunk_id IS NULL OR v.text_hash != c.text_hash OR v.dimensions != ?)
                      AND length(trim(c.chunk_text)) > 0 {selected}
                    ORDER BY c.chunk_id LIMIT ?
                """, (provider.model_key, last_id, provider.dimensions, *selection, batch_size)).fetchall()
            if not rows:
                return written
            vectors = provider.embed_documents([row["chunk_text"] for row in rows])
            payloads = [
                (provider.model_key, provider.dimensions, codec.pack(*vector), row["chunk_id"], row["text_hash"])
                for row, vector in zip(rows, vectors, strict=True)
            ]
            with closing(self._connection_factory()) as connection, connection:
                cursor = connection.executemany("""
                    INSERT OR REPLACE INTO document_embedding_vectors
                        (chunk_id, model_key, dimensions, text_hash, vector)
                    SELECT c.chunk_id, ?, ?, c.text_hash, ?
                    FROM document_chunks c JOIN files f ON f.file_id = c.file_id
                    WHERE c.chunk_id = ? AND c.text_hash = ?
                      AND f.lifecycle_status = 'ready' AND f.queryable = 1 AND f.index_status = 'indexed'
                """, payloads)
                written += cursor.rowcount
            last_id = rows[-1]["chunk_id"]

    def search(
        self, provider: OpenAICompatibleEmbeddingProvider, *,
        file_ids: list[str], query: str, limit: int, page_no: int | None,
        metadata_filters: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if not file_ids:
            return []
        metadata_clause, metadata_values = DocumentRepository._metadata_clause(metadata_filters, alias="c")
        page_clause = "AND c.page_no = ?" if page_no is not None else ""
        from_scope = f"""
            FROM document_chunks c JOIN files f ON f.file_id = c.file_id
            JOIN document_embedding_vectors v ON v.chunk_id = c.chunk_id
                AND v.text_hash = c.text_hash AND v.model_key = ? AND v.dimensions = ?
            WHERE c.file_id IN (SELECT value FROM json_each(?))
                AND f.lifecycle_status = 'ready' AND f.queryable = 1 AND f.index_status = 'indexed'
                {page_clause} {metadata_clause}
        """
        page_values = (page_no,) if page_no is not None else ()
        args = (provider.model_key, provider.dimensions, json.dumps(file_ids), *page_values, *metadata_values)
        with closing(self._connection_factory()) as connection:
            if connection.execute(f"SELECT 1 {from_scope} LIMIT 1", args).fetchone() is None:
                return []
        # The HTTP request holds no SQLite cursor or transaction open.
        query_vector = provider.embed_query(query)
        codec = struct.Struct(f"<{provider.dimensions}f")
        with closing(self._connection_factory()) as connection:
            cursor = connection.execute(f"SELECT c.chunk_id, c.text_hash, v.vector {from_scope}", args)

            def scores():
                for row in cursor:
                    vector = codec.unpack(row["vector"])
                    score = sum(left * right for left, right in zip(query_vector, vector, strict=True))
                    if score >= 0.50:
                        yield -score, row["chunk_id"], row["text_hash"]

            top = heapq.nsmallest(limit, scores())
            rows = connection.execute(
                f"SELECT c.* {from_scope} AND c.chunk_id IN (SELECT value FROM json_each(?))",
                (*args, json.dumps([item[1] for item in top])),
            )
            matches = {row["chunk_id"]: DocumentRepository._deserialize(row) for row in rows}
        return [
            {**matches[chunk_id], "semantic_score": round(min(1.0, -score), 8)}
            for score, chunk_id, text_hash in top
            if chunk_id in matches and matches[chunk_id]["text_hash"] == text_hash
        ]
