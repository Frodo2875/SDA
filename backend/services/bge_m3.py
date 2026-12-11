"""Local dense BGE-M3 inference and its separately versioned SQLite index."""

import heapq
import json
import os
from functools import lru_cache
from pathlib import Path
from threading import Lock

from backend import database


MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
MODEL_KEY = f"bge-m3:{MODEL_REVISION}:cls-f32-1024"
INT8_MODEL_FILE = "sentence_transformers_int8.onnx"
INT8_MODEL_KEY = "bge-m3:xenova-4de13258303883538bd53b696b452bf8099f0858:int8-f32-1024"
DIMENSIONS = 1024
MAX_TOKENS = 1024
MIN_SCORE = 0.50
_MODEL_LOAD_LOCK = Lock()


def _artifacts(model_dir: Path) -> tuple[Path, str]:
    directory = model_dir / "onnx" if (model_dir / "onnx").is_dir() else model_dir
    if (directory / INT8_MODEL_FILE).is_file():
        return directory / INT8_MODEL_FILE, INT8_MODEL_KEY
    return directory / "model.onnx", MODEL_KEY


class BGEM3:
    """Encode with the official ONNX graph and tokenizer, using CLS pooling."""

    def __init__(self, model_dir: Path) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        graph, self.model_key = _artifacts(model_dir)
        self.tokenizer = Tokenizer.from_file(str(graph.parent / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(8, len(os.sched_getaffinity(0))) if hasattr(os, "sched_getaffinity") else 4
        self.session = ort.InferenceSession(str(graph), options, providers=["CPUExecutionProvider"])
        self.input_names = {item.name for item in self.session.get_inputs()}
        outputs = [item.name for item in self.session.get_outputs()]
        self.output_name = "sentence_embedding" if "sentence_embedding" in outputs else outputs[0]

    def encode(self, texts: list[str]):
        import numpy as np

        encoded = self.tokenizer.encode_batch(texts)
        feed = {
            "input_ids": np.asarray([item.ids for item in encoded], dtype=np.int64),
            "attention_mask": np.asarray([item.attention_mask for item in encoded], dtype=np.int64),
        }
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros_like(feed["input_ids"])
        output = self.session.run([self.output_name], feed)[0]
        vectors = np.array(output[:, 0, :] if output.ndim == 3 else output, dtype="<f4", copy=True)
        if vectors.shape != (len(texts), DIMENSIONS) or not np.isfinite(vectors).all():
            raise ValueError("BGE-M3 returned invalid vectors")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if not np.all(norms > 0):
            raise ValueError("BGE-M3 returned zero vectors")
        return vectors / norms


@lru_cache(maxsize=1)
def _load_model(model_dir: str) -> BGEM3:
    return BGEM3(Path(model_dir))


def load_model(model_dir: str) -> BGEM3:
    with _MODEL_LOAD_LOCK:
        return _load_model(model_dir)


def build_index(encoder: BGEM3, *, file_ids: list[str] | None = None, batch_size: int = 16) -> int:
    """Add missing vectors. Chunks replaced during inference cannot receive stale vectors."""
    if not 1 <= batch_size <= 128:
        raise ValueError("batch_size must be between 1 and 128")
    last_id, written = "", 0
    scope = "AND c.file_id IN (SELECT value FROM json_each(?))" if file_ids is not None else ""
    while True:
        with database._connect() as connection:
            params = (encoder.model_key, last_id)
            if file_ids is not None:
                params += (json.dumps(file_ids),)
            rows = connection.execute(f"""
                SELECT c.chunk_id, c.text_hash, c.chunk_text
                FROM document_chunks c JOIN files f ON f.file_id = c.file_id
                LEFT JOIN document_dense_vectors v ON v.chunk_id = c.chunk_id AND v.model = ?
                WHERE c.chunk_id > ? AND f.queryable = 1 AND f.index_status = 'indexed'
                  AND (v.chunk_id IS NULL OR v.text_hash != c.text_hash) {scope}
                  AND length(trim(c.chunk_text)) > 0
                ORDER BY c.chunk_id LIMIT ?
            """, (*params, batch_size)).fetchall()
        if not rows:
            return written
        vectors = encoder.encode([row["chunk_text"] for row in rows])
        with database._connect() as connection:
            cursor = connection.executemany("""
                INSERT OR REPLACE INTO document_dense_vectors (chunk_id, model, text_hash, vector)
                SELECT chunk_id, ?, text_hash, ? FROM document_chunks WHERE chunk_id = ? AND text_hash = ?
            """, [(encoder.model_key, vector.tobytes(), row["chunk_id"], row["text_hash"])
                  for row, vector in zip(rows, vectors, strict=True)])
            written += cursor.rowcount
        last_id = rows[-1]["chunk_id"]


def search(model_dir: str, *, file_ids: list[str], query: str, limit: int,
           page_no: int | None, metadata_filters: dict, min_score: float = MIN_SCORE) -> list[dict]:
    """Score cached dense vectors in bounded batches within the authorized scope."""
    if not file_ids:
        return []
    from backend.repositories.document_repository import DocumentRepository

    clause, filter_params = DocumentRepository._metadata_clause(metadata_filters, alias="c")
    page = "AND c.page_no = ?" if page_no is not None else ""
    _, model_key = _artifacts(Path(model_dir))
    params = (model_key, json.dumps(file_ids)) + ((page_no,) if page_no is not None else ()) + filter_params
    with database._connect() as connection:
        cursor = connection.execute(f"""
            SELECT c.chunk_id, c.text_hash, v.vector
            FROM document_chunks c JOIN document_dense_vectors v
              ON v.chunk_id = c.chunk_id AND v.text_hash = c.text_hash AND v.model = ?
            WHERE c.file_id IN (SELECT value FROM json_each(?)) {page} {clause}
        """, params)
        batch = cursor.fetchmany(256)
        if not batch:
            return []
        import numpy as np

        query_vector = load_model(model_dir).encode([query])[0]

        def scored_rows(rows):
            while rows:
                matrix = np.frombuffer(b"".join(row["vector"] for row in rows), dtype="<f4").reshape(-1, DIMENSIONS)
                for row, score in zip(rows, np.einsum("ij,j->i", matrix, query_vector)):
                    if score >= min_score:
                        yield (-float(score), row["chunk_id"], row["text_hash"])
                rows = cursor.fetchmany(256)

        closest = heapq.nsmallest(limit, scored_rows(batch))
        rows = connection.execute(f"""
            SELECT c.* FROM document_chunks c
            WHERE c.chunk_id IN (SELECT value FROM json_each(?))
              AND c.file_id IN (SELECT value FROM json_each(?)) {page} {clause}
        """, (json.dumps([item[1] for item in closest]), *params[1:]))
        by_id = {row["chunk_id"]: DocumentRepository._deserialize(row) for row in rows}
    return [{**by_id[chunk_id], "semantic_score": round(-score, 8)}
            for score, chunk_id, signature in closest
            if chunk_id in by_id and by_id[chunk_id]["text_hash"] == signature]
