"""Check optional dense index integration independently of the model download."""

import numpy as np

from backend import database
from backend.services import bge_m3
from backend.services.document_index import retrieve_document
from backend.services.file_upload import save_uploaded_file
from backend.tools import excel_utils


def test_dense_index_adds_cross_language_hit_and_respects_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    first = save_uploaded_file("grade.txt", b"G3 - final grade from 0 to 20")
    second = save_uploaded_file("other.txt", b"school transport bus schedule")
    grade_id, other_id = [row["data"]["file_id"] for row in (first, second)]

    class TestEncoder:
        model_key = bge_m3.MODEL_KEY

        def encode(self, texts):
            vectors = np.zeros((len(texts), 1024), dtype="<f4")
            for row, text in zip(vectors, texts):
                row[0 if "grade" in text or "成绩" in text else 1] = 1
            return vectors

    encoder = TestEncoder()
    assert bge_m3.build_index(encoder, file_ids=[grade_id]) == 1
    assert bge_m3.build_index(encoder, file_ids=[grade_id]) == 0
    assert bge_m3.build_index(encoder) == 1
    monkeypatch.setattr(bge_m3, "load_model", lambda _: encoder)
    with database._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM document_hash_vectors").fetchone()[0] == 2

    scope = {"file_ids": [grade_id, other_id]}
    monkeypatch.delenv("SDA_BGE_M3_MODEL_DIR", raising=False)
    assert not retrieve_document(scope, "最终成绩是多少")["evidence"]
    monkeypatch.setenv("SDA_BGE_M3_MODEL_DIR", str(tmp_path))
    result = retrieve_document(scope, "最终成绩是多少")
    assert result["evidence"][0]["file_id"] == grade_id
    assert result["data"]["score_details"][0]["semantic_score"] == 1
    assert not retrieve_document({"file_id": other_id}, "最终成绩是多少")["evidence"]

    def unavailable(_):
        raise FileNotFoundError("model unavailable")

    monkeypatch.setattr(bge_m3, "load_model", unavailable)
    fallback = retrieve_document(scope, "final grade")
    assert fallback["evidence"][0]["file_id"] == grade_id
    assert "BGE_M3_UNAVAILABLE" in fallback["warnings"]
    database.delete_document_chunks(grade_id)
    with database._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM document_dense_vectors").fetchone()[0] == 1
