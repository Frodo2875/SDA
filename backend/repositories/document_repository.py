"""SQLite repository for local document chunks and FTS5 retrieval."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from backend.repositories.evidence_repository import EvidenceRepository
from backend.repositories.ocr_repository import OCRRepository
from backend.repositories.wiki_repository import mark_file_dirty
from backend.services.embedding_service import LocalHashEmbeddingProvider

HASH_VECTOR_MODEL = "local-hash-v1-2048"


ConnectionFactory = Callable[[], sqlite3.Connection]


class DocumentRepository:
    """Atomically keep chunk rows and the derived FTS index synchronized."""

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory

    def replace_for_file(self, file_id: str, chunks: list[dict[str, Any]]) -> None:
        with self._connection_factory() as connection:
            self._delete(connection, file_id)
            self._insert(connection, file_id, chunks)
            mark_file_dirty(connection, file_id)

    def activate_for_file(
        self,
        *,
        file_id: str,
        chunks: list[dict[str, Any]],
        updated_at: str,
        ocr_pages: list[dict[str, Any]] | None = None,
        source_sha256: str | None = None,
    ) -> str:
        """Atomically replace active chunks/FTS and mark the file queryable.

        Candidate chunks are built and validated by the service before this
        transaction starts. Any insert or state conflict rolls the transaction
        back, so the previous active rows remain intact.
        """
        with self._connection_factory() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM files WHERE file_id = ?", (file_id,)
            ).fetchone()
            if row is None:
                raise ValueError("待激活索引的文件不存在")
            current_status = str(row["status"]).upper()
            if current_status not in {"INDEXING", "REINDEXING"}:
                raise RuntimeError(
                    f"文件不处于可激活索引状态：{current_status}"
                )

            if source_sha256 is not None:
                EvidenceRepository.archive_unchanged_chunks(connection, file_id, source_sha256, chunks)
            self._delete(connection, file_id)
            self._insert(connection, file_id, chunks)
            if ocr_pages is not None:
                OCRRepository.replace_in_transaction(connection, file_id, ocr_pages)
            updated = connection.execute(
                """
                UPDATE files
                SET status = 'QUERYABLE', lifecycle_status = 'ready',
                    parse_status = 'parsed', queryable = 1,
                    index_status = 'indexed', updated_at = ?
                WHERE file_id = ? AND status = ?
                """,
                (updated_at, file_id, current_status),
            )
            if updated.rowcount != 1:
                raise RuntimeError("索引激活时文件状态发生冲突")
            mark_file_dirty(connection, file_id)
        return current_status

    def get_for_file(self, file_id: str) -> list[dict[str, Any]]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                "SELECT * FROM document_chunks WHERE file_id = ? ORDER BY chunk_index",
                (file_id,),
            ).fetchall()
        return [self._deserialize(row) for row in rows]

    def delete_for_file(self, file_id: str) -> None:
        with self._connection_factory() as connection:
            self._delete(connection, file_id)
            connection.execute("DELETE FROM document_citation_anchors WHERE file_id = ?", (file_id,))
            mark_file_dirty(connection, file_id)

    def has_boundary_chunks(self, file_id: str) -> bool:
        with self._connection_factory() as connection:
            return connection.execute("""
                SELECT 1 FROM document_chunks
                WHERE file_id = ? AND json_extract(metadata_json, '$.chunker') = 'boundary' LIMIT 1
            """, (file_id,)).fetchone() is not None

    def backfill_hash_vectors(self, batch_size: int = 128) -> int:
        """Refresh only missing/stale derived vectors, leaving source chunks intact."""
        if not 1 <= batch_size <= 1000:
            raise ValueError("batch_size must be between 1 and 1000")
        last_id, updated = "", 0
        provider = LocalHashEmbeddingProvider()
        while True:
            with self._connection_factory() as connection:
                rows = connection.execute("""
                    SELECT c.chunk_id, c.chunk_text, c.text_hash
                    FROM document_chunks c LEFT JOIN document_hash_vectors v ON v.chunk_id = c.chunk_id
                    WHERE c.chunk_id > ? AND
                      (v.chunk_id IS NULL OR v.text_hash != c.text_hash OR v.model != ?)
                    ORDER BY c.chunk_id LIMIT ?
                """, (last_id, HASH_VECTOR_MODEL, batch_size)).fetchall()
                if not rows:
                    break
                connection.executemany("INSERT OR REPLACE INTO document_hash_vectors VALUES (?, ?, ?, ?)", [
                    (row["chunk_id"], row["text_hash"], HASH_VECTOR_MODEL,
                     json.dumps(list(provider.embed_sparse(row["chunk_text"]).items()), separators=(",", ":")))
                    for row in rows
                ])
                last_id = rows[-1]["chunk_id"]
                updated += len(rows)
        return updated

    def iter_filtered(self, *, file_ids: list[str], page_no: int | None = None,
                      metadata_filters: dict[str, Any] | None = None):
        """Stream bounded batches with derived vectors; old indexes remain readable."""
        if not file_ids:
            return
        clause, parameters = self._metadata_clause(metadata_filters or {}, alias="c")
        sql = f"""
            SELECT c.*, v.vector_json AS hash_vector_json
            FROM document_chunks c LEFT JOIN document_hash_vectors v
              ON v.chunk_id = c.chunk_id AND v.text_hash = c.text_hash AND v.model = ?
            WHERE c.file_id IN (SELECT value FROM json_each(?))
              {"AND c.page_no = ?" if page_no is not None else ""} {clause}
        """
        values = (HASH_VECTOR_MODEL, json.dumps(file_ids))
        if page_no is not None:
            values += (page_no,)
        with self._connection_factory() as connection:
            cursor = connection.execute(sql, (*values, *parameters))
            while rows := cursor.fetchmany(128):
                for row in rows:
                    yield self._deserialize(row)

    @staticmethod
    def _insert(
        connection: sqlite3.Connection,
        file_id: str,
        chunks: list[dict[str, Any]],
    ) -> None:
        for chunk in chunks:
            metadata_json = json.dumps(
                chunk.get("metadata") or {}, ensure_ascii=False, sort_keys=True
            )
            connection.execute(
                """
                INSERT INTO document_chunks (
                    chunk_id, file_id, page_no, chunk_index, chunk_text,
                    text_hash, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk["chunk_id"],
                    file_id,
                    chunk.get("page_no"),
                    chunk["chunk_index"],
                    chunk["chunk_text"],
                    chunk["text_hash"],
                    metadata_json,
                ),
            )
            connection.execute(
                "INSERT INTO document_chunks_fts (chunk_id, chunk_text) VALUES (?, ?)",
                (chunk["chunk_id"], chunk["chunk_text"]),
            )
            vector = LocalHashEmbeddingProvider().embed_sparse(chunk["chunk_text"])
            connection.execute(
                "INSERT INTO document_hash_vectors VALUES (?, ?, ?, ?)",
                (chunk["chunk_id"], chunk["text_hash"], HASH_VECTOR_MODEL,
                 json.dumps(list(vector.items()), separators=(",", ":"))),
            )

    def search(
        self,
        *,
        file_ids: list[str],
        query: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        if not file_ids:
            return []
        quoted_query = f'"{query.replace(chr(34), chr(34) * 2)}"'
        sql = f"""
            SELECT c.*, bm25(document_chunks_fts) AS rank
            FROM document_chunks_fts
            JOIN document_chunks AS c
              ON c.chunk_id = document_chunks_fts.chunk_id
            WHERE document_chunks_fts MATCH ?
              AND c.file_id IN (SELECT value FROM json_each(?))
            ORDER BY rank, c.chunk_index
            LIMIT ?
        """
        try:
            with self._connection_factory() as connection:
                rows = connection.execute(
                    sql, (quoted_query, json.dumps(file_ids), limit)
                ).fetchall()
        except sqlite3.OperationalError:
            return self._search_like(file_ids=file_ids, query=query, limit=limit)
        results = []
        for row in rows:
            item = self._deserialize(row)
            item["rank"] = float(row["rank"])
            results.append(item)
        return results

    def search_filtered(
        self,
        *,
        file_ids: list[str],
        query: str,
        limit: int,
        page_no: int | None = None,
        metadata_filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Run the existing FTS5 retrieval with an optional page predicate."""
        if page_no is None and not metadata_filters:
            return self.search(file_ids=file_ids, query=query, limit=limit)
        if not file_ids:
            return []
        quoted_query = f'"{query.replace(chr(34), chr(34) * 2)}"'
        metadata_clause, metadata_parameters = self._metadata_clause(
            metadata_filters or {}, alias="c"
        )
        sql = f"""
            SELECT c.*, bm25(document_chunks_fts) AS rank
            FROM document_chunks_fts
            JOIN document_chunks AS c
              ON c.chunk_id = document_chunks_fts.chunk_id
            WHERE document_chunks_fts MATCH ?
              AND c.file_id IN (SELECT value FROM json_each(?))
              AND c.page_no = ?
              {metadata_clause}
            ORDER BY rank, c.chunk_index
            LIMIT ?
        """
        try:
            with self._connection_factory() as connection:
                parameters: tuple[Any, ...] = (quoted_query, json.dumps(file_ids))
                if page_no is not None:
                    parameters = (*parameters, page_no)
                parameters = (*parameters, *metadata_parameters, limit)
                query_sql = sql if page_no is not None else sql.replace("AND c.page_no = ?", "")
                rows = connection.execute(query_sql, parameters).fetchall()
        except sqlite3.OperationalError:
            return self._search_like(
                file_ids=file_ids,
                query=query,
                limit=limit,
                page_no=page_no,
                metadata_filters=metadata_filters,
            )
        results = []
        for row in rows:
            item = self._deserialize(row)
            item["rank"] = float(row["rank"])
            results.append(item)
        return results

    def _search_like(
        self,
        *,
        file_ids: list[str],
        query: str,
        limit: int,
        page_no: int | None = None,
        metadata_filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        page_clause = " AND page_no = ?" if page_no is not None else ""
        metadata_clause, metadata_parameters = self._metadata_clause(
            metadata_filters or {}, alias=None
        )
        sql = f"""
            SELECT *, 0.0 AS rank FROM document_chunks
            WHERE file_id IN (SELECT value FROM json_each(?))
              AND chunk_text LIKE ? ESCAPE '\\'
              {page_clause}
              {metadata_clause}
            ORDER BY chunk_index LIMIT ?
        """
        parameters: tuple[Any, ...] = (json.dumps(file_ids), f"%{escaped}%")
        if page_no is not None:
            parameters = (*parameters, page_no)
        parameters = (*parameters, *metadata_parameters)
        parameters = (*parameters, limit)
        with self._connection_factory() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        results = []
        for row in rows:
            item = self._deserialize(row)
            item["rank"] = float(row["rank"])
            results.append(item)
        return results

    @staticmethod
    def _metadata_clause(
        filters: dict[str, Any], *, alias: str | None
    ) -> tuple[str, tuple[Any, ...]]:
        prefix = f"{alias}." if alias else ""
        clauses = []
        parameters: list[Any] = []
        for key, value in filters.items():
            clauses.append(
                f"AND COALESCE(json_extract({prefix}metadata_json, ?), "
                f"json_extract({prefix}metadata_json, ?)) = ?"
            )
            parameters.extend((f"$.{key}", f"$.document_metadata.{key}", value))
        return "\n".join(clauses), tuple(parameters)

    @staticmethod
    def _delete(connection: sqlite3.Connection, file_id: str) -> None:
        connection.execute(
            "DELETE FROM document_hash_vectors WHERE chunk_id IN "
            "(SELECT chunk_id FROM document_chunks WHERE file_id = ?)", (file_id,),
        )
        connection.execute(
            "DELETE FROM document_chunks_fts WHERE chunk_id IN "
            "(SELECT chunk_id FROM document_chunks WHERE file_id = ?)", (file_id,),
        )
        connection.execute("DELETE FROM document_chunks WHERE file_id = ?", (file_id,))

    @staticmethod
    def _deserialize(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["metadata"] = json.loads(item.pop("metadata_json"))
        return item
