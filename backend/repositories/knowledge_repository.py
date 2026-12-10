"""Management metadata only; documents and their indexes remain canonical."""

import sqlite3
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from backend.repositories.wiki_repository import WIKI_FILE_TYPES, mark_library_dirty


class KnowledgeRepository:
    def __init__(self, connection_factory: Callable[[], sqlite3.Connection]) -> None:
        self.connection_factory = connection_factory

    def create(self, name: str, description: str, timestamp: str) -> str:
        identifier = uuid4().hex
        with self.connection_factory() as connection:
            connection.execute("INSERT INTO knowledge_bases VALUES (?, ?, ?, ?, ?)",
                               (identifier, name, description, timestamp, timestamp))
        return identifier

    def list(self) -> list[dict[str, Any]]:
        with self.connection_factory() as connection:
            records = [dict(row) for row in connection.execute("SELECT * FROM knowledge_bases ORDER BY created_at DESC, knowledge_base_id")]
            files = [dict(row) for row in connection.execute("""
                SELECT k.knowledge_base_id, k.attached_at, f.file_id, f.updated_at,
                       f.lifecycle_status, f.index_status, f.queryable
                FROM knowledge_base_files k JOIN files f ON f.file_id = k.file_id
            """)]
            counts = {row["knowledge_base_id"]: row["chunk_count"] for row in connection.execute("""
                SELECT k.knowledge_base_id, COUNT(c.chunk_id) AS chunk_count
                FROM knowledge_base_files k JOIN files f ON f.file_id = k.file_id
                JOIN document_chunks c ON c.file_id = f.file_id
                WHERE f.lifecycle_status = 'ready' AND f.queryable = 1 AND f.index_status = 'indexed'
                GROUP BY k.knowledge_base_id
            """)}
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in files:
            grouped.setdefault(row["knowledge_base_id"], []).append(row)
        for record in records:
            members = grouped.get(record["knowledge_base_id"], [])
            active = [row for row in members if row["lifecycle_status"].lower() != "deleted"]
            record["file_count"] = len(active)
            record["chunk_count"] = counts.get(record["knowledge_base_id"], 0)
            record["updated_at"] = max([record["updated_at"], *[max(row["updated_at"] or "", row["attached_at"]) for row in members]])
            failed = any(row["lifecycle_status"].lower() in {"failed", "cleanup_failed"} or row["index_status"] == "failed" for row in active)
            ready = all(row["lifecycle_status"].lower() in {"ready", "queryable"}
                        and (bool(row["queryable"]) or row["index_status"] == "indexed") for row in active)
            record["status"] = "Empty" if not active else "Failed" if failed else "Ready" if ready else "Indexing"
        return records

    def get(self, identifier: str) -> dict[str, Any] | None:
        return next((row for row in self.list() if row["knowledge_base_id"] == identifier), None)

    def exists(self, identifier: str) -> bool:
        with self.connection_factory() as connection:
            return connection.execute("SELECT 1 FROM knowledge_bases WHERE knowledge_base_id = ?", (identifier,)).fetchone() is not None

    def file_ids(self, identifier: str) -> set[str]:
        with self.connection_factory() as connection:
            return {row[0] for row in connection.execute("SELECT file_id FROM knowledge_base_files WHERE knowledge_base_id = ?", (identifier,))}

    def scope_generation(self, identifier: str) -> tuple[tuple, ...]:
        with self.connection_factory() as connection:
            rows = connection.execute("""
                SELECT f.file_id, f.lifecycle_status, f.index_status, f.updated_at
                FROM knowledge_base_files k JOIN files f ON f.file_id = k.file_id
                WHERE k.knowledge_base_id = ? ORDER BY f.file_id
            """, (identifier,))
            return tuple(tuple(row) for row in rows)

    def attach(self, identifier: str, file_id: str, timestamp: str) -> None:
        with self.connection_factory() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record = connection.execute("SELECT lifecycle_status, file_type FROM files WHERE file_id = ?", (file_id,)).fetchone()
            if record is None or record[0].lower() in {"deleted", "cleanup_failed"}:
                raise ValueError("文件不存在或已删除")
            changed = connection.execute("INSERT OR IGNORE INTO knowledge_base_files VALUES (?, ?, ?)", (identifier, file_id, timestamp)).rowcount
            if changed:
                connection.execute("UPDATE knowledge_bases SET updated_at = ? WHERE knowledge_base_id = ?", (timestamp, identifier))
                if record["file_type"] in WIKI_FILE_TYPES:
                    mark_library_dirty(connection, identifier)

    def detach(self, identifier: str, file_id: str, timestamp: str) -> bool:
        with self.connection_factory() as connection:
            changed = connection.execute(
                "DELETE FROM knowledge_base_files WHERE knowledge_base_id = ? AND file_id = ?",
                (identifier, file_id),
            ).rowcount
            if changed:
                connection.execute("UPDATE knowledge_bases SET updated_at = ? WHERE knowledge_base_id = ?",
                                   (timestamp, identifier))
                mark_library_dirty(connection, identifier)
            return bool(changed)
