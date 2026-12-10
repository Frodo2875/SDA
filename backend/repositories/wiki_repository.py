"""SQLite publication state, compile leases, and single-document cache."""

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from uuid import uuid4


WIKI_FILE_TYPES = ("pdf", "word", "image", "presentation", "txt", "markdown")
MAX_ATTEMPTS = 3
LEASE_SECONDS = 900


def mark_file_dirty(connection: sqlite3.Connection, file_id: str) -> None:
    connection.execute("""
        UPDATE wiki_ingest_jobs
        SET requested = requested + 1, attempts = 0, retry_at = 0, error_code = NULL
        WHERE enabled = 1 AND knowledge_base_id IN (
            SELECT k.knowledge_base_id FROM knowledge_base_files k
            JOIN files f ON f.file_id = k.file_id
            WHERE k.file_id = ? AND f.file_type IN ('pdf','word','image','presentation','txt','markdown')
        )
    """, (file_id,))


def mark_library_dirty(connection: sqlite3.Connection, kb_id: str) -> None:
    connection.execute("""
        UPDATE wiki_ingest_jobs
        SET requested = requested + 1, attempts = 0, retry_at = 0, error_code = NULL
        WHERE enabled = 1 AND knowledge_base_id = ?
    """, (kb_id,))


class WikiRepository:
    def __init__(self, connection_factory: Callable[[], sqlite3.Connection]) -> None:
        self.connect = connection_factory

    def configure(self, kb_id: str, *, enabled: bool) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("""
                INSERT INTO wiki_ingest_jobs (knowledge_base_id, enabled) VALUES (?, ?)
                ON CONFLICT(knowledge_base_id) DO UPDATE SET enabled = excluded.enabled,
                    requested = wiki_ingest_jobs.requested + 1, attempts = 0,
                    retry_at = 0, error_code = NULL
            """, (kb_id, enabled))

    def state(self, kb_id: str) -> dict:
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT * FROM wiki_ingest_jobs WHERE knowledge_base_id = ?", (kb_id,)).fetchone()
        return dict(row) if row else {"enabled": 0, "requested": 0, "published": 0, "revision_id": None}

    def claim(self) -> dict | None:
        now = time.time()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""
                SELECT knowledge_base_id, requested, attempts
                FROM wiki_ingest_jobs WHERE enabled = 1 AND requested > published
                    AND lease_until <= ? AND retry_at <= ? AND attempts < ?
                ORDER BY retry_at, knowledge_base_id LIMIT 1
            """, (now, now, MAX_ATTEMPTS)).fetchone()
            if row is None:
                return None
            lease_id = uuid4().hex
            conn.execute("""
                UPDATE wiki_ingest_jobs SET lease_id = ?, lease_until = ?, attempts = attempts + 1
                WHERE knowledge_base_id = ?
            """, (lease_id, now + LEASE_SECONDS, row["knowledge_base_id"]))
            return {**dict(row), "lease_id": lease_id}

    def renew(self, job: dict) -> bool:
        with closing(self.connect()) as conn, conn:
            result = conn.execute("""
                UPDATE wiki_ingest_jobs SET lease_until = ?
                WHERE knowledge_base_id = ? AND lease_id = ? AND requested = ? AND enabled = 1
            """, (time.time() + LEASE_SECONDS, job["knowledge_base_id"], job["lease_id"], job["requested"]))
            return result.rowcount == 1

    def finish(self, job: dict, *, revision: str | None = None, error: str | None = None) -> bool:
        with closing(self.connect()) as conn, conn:
            if revision is not None:
                changed = conn.execute("""
                    UPDATE wiki_ingest_jobs
                    SET revision_id = ?, published = requested, attempts = 0, error_code = NULL
                    WHERE knowledge_base_id = ? AND lease_id = ? AND requested = ? AND enabled = 1
                """, (revision, job["knowledge_base_id"], job["lease_id"], job["requested"])).rowcount
            else:
                changed = conn.execute("""
                    UPDATE wiki_ingest_jobs SET error_code = ?, retry_at = ?
                    WHERE knowledge_base_id = ? AND lease_id = ? AND requested = ?
                """, (error, time.time() + 5 * 2 ** job["attempts"],
                      job["knowledge_base_id"], job["lease_id"], job["requested"])).rowcount
            conn.execute("""
                UPDATE wiki_ingest_jobs SET lease_id = NULL, lease_until = 0
                WHERE knowledge_base_id = ? AND lease_id = ?
            """, (job["knowledge_base_id"], job["lease_id"]))
            return bool(changed)

    def sources(self, kb_id: str) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute("""
                SELECT f.* FROM knowledge_base_files k JOIN files f ON f.file_id = k.file_id
                WHERE k.knowledge_base_id = ? AND f.queryable = 1
                    AND f.lifecycle_status = 'ready' AND f.index_status = 'indexed'
                    AND f.file_type IN ('pdf','word','image','presentation','txt','markdown')
                ORDER BY f.file_id
            """, (kb_id,))
            return [dict(row) for row in rows]

    def live_chunks(self, kb_id: str, chunk_ids: list[str]) -> dict[str, str]:
        """Verify that every Wiki citation still maps to an active member chunk."""
        with closing(self.connect()) as conn:
            rows = conn.execute("""
                SELECT c.chunk_id, c.file_id FROM document_chunks c
                JOIN files f ON f.file_id = c.file_id
                JOIN knowledge_base_files k ON k.file_id = c.file_id
                WHERE k.knowledge_base_id = ? AND f.queryable = 1 AND f.lifecycle_status = 'ready'
                    AND f.index_status = 'indexed' AND c.chunk_id IN (SELECT value FROM json_each(?))
            """, (kb_id, json.dumps(chunk_ids)))
            return dict(rows)

    def extract(self, key: tuple[str, str, str]) -> str | None:
        with closing(self.connect()) as conn:
            row = conn.execute("""
                SELECT extraction_json FROM wiki_extraction_cache
                WHERE raw_sha256 = ? AND parsed_sha256 = ? AND compiler_key = ?
            """, key).fetchone()
        return row[0] if row else None

    def save_extract(self, key: tuple[str, str, str], value: str) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO wiki_extraction_cache VALUES (?, ?, ?, ?)", (*key, value))
