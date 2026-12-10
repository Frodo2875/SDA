import json

import httpx
import pytest

from backend import database
from backend.services.document_index import retrieve_document
from backend.services.embedding_service import OpenAICompatibleEmbeddingProvider
from backend.services.file_upload import save_uploaded_file
from backend.services.hybrid_retrieval import RRF_K, hybrid_retrieve
from backend.tools import excel_utils


@pytest.fixture
def encoder():
    return OpenAICompatibleEmbeddingProvider(
        base_url="http://embeddings.example.test", model="test", dimensions=3, api_key="test-key",
    )


@pytest.fixture
def embedding_http(monkeypatch):
    inputs = []

    def handle(request):
        assert request.url.path == "/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        assert body["model"] == "test"
        inputs.append(body["input"])
        words = {"奖学金要求", "eligibility criteria", "excluded material"}
        items = [
            {"index": index, "embedding": [3, 0, 0] if text in words else [0, 4, 0]}
            for index, text in enumerate(body["input"])
        ]
        return httpx.Response(200, json={"data": items[::-1]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(httpx, "post", client.post)
        yield inputs


def test_embedding_response_order_and_normalization(encoder, embedding_http):
    assert encoder.embed_documents(["other", "eligibility criteria"]) == [[0, 1, 0], [1, 0, 0]]
    assert embedding_http == [["other", "eligibility criteria"]]


@pytest.mark.parametrize("items", [
    [{"index": 0, "embedding": [0, 0, 0]}],
    [{"index": 0, "embedding": [1, 2]}],
    [{"index": 0, "embedding": [1, False, 2]}],
    [{"index": 2, "embedding": [1, 2, 3]}],
    [{"index": 0, "embedding": [1, 2, 3]}, {"index": 0, "embedding": [1, 2, 3]}],
])
def test_bad_embedding_batch_is_rejected(encoder, monkeypatch, items):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(
        200, request=httpx.Request("POST", encoder.endpoint), json={"data": items},
    ))
    with pytest.raises(ValueError):
        encoder.embed_documents(["input"] * len(items))


def test_dense_backfill_and_fusion_respect_scopes(encoder, embedding_http, monkeypatch, tmp_path):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    file_id = save_uploaded_file("policy.txt", b"eligibility criteria\nunrelated")["data"]["file_id"]
    excluded_id = save_uploaded_file("other.txt", b"excluded material")["data"]["file_id"]
    chunks = database.get_document_chunks(file_id)
    for i, chunk in enumerate(chunks, start=1):
        chunk["page_no"] = i
        chunk["metadata"]["year"] = 2026 if i == 1 else 2025
    database.replace_document_chunks(file_id, chunks)
    repository = database.EMBEDDING_REPOSITORY
    assert repository.build_index(encoder, file_ids=[file_id, excluded_id], batch_size=2) == 3
    assert repository.build_index(encoder, file_ids=[file_id, excluded_id]) == 0
    assert len(embedding_http) == 2

    result = hybrid_retrieve(
        file_ids=[file_id], page_no=1, metadata_filters={"year": 2026},
        query="奖学金要求", limit=2, embedding_provider=encoder,
    )
    assert len(result["rows"]) == 1
    assert result["rows"][0]["chunk_text"] == "eligibility criteria"
    assert result["rows"][0]["retrieval_sources"] == ["semantic"]
    assert result["rows"][0]["fusion_score"] == pytest.approx(1 / (RRF_K + 1))
    assert embedding_http[-1] == ["奖学金要求"]

    for page, year in [(2, 2026), (1, 2025)]:
        assert not hybrid_retrieve(
            file_ids=[file_id], page_no=page, metadata_filters={"year": year},
            query="奖学金要求", limit=2, embedding_provider=encoder,
        )["rows"]
    assert len(embedding_http) == 3

    changed_model = OpenAICompatibleEmbeddingProvider(
        base_url=encoder.endpoint, model="test", dimensions=3, model_revision="revision-2",
    )
    assert not hybrid_retrieve(
        file_ids=[file_id], query="奖学金要求", limit=2, embedding_provider=changed_model,
    )["rows"]
    assert len(embedding_http) == 3


def test_env_selection_and_timeout_fall_back_to_local(encoder, embedding_http, monkeypatch, tmp_path):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    file_id = save_uploaded_file("policy.txt", b"eligibility criteria")["data"]["file_id"]
    assert database.EMBEDDING_REPOSITORY.build_index(encoder, file_ids=[file_id]) == 1
    for key, value in {
        "PROVIDER": "openai", "BASE_URL": encoder.endpoint, "MODEL": "test",
        "DIMENSIONS": "3", "API_KEY": "test-key",
    }.items():
        monkeypatch.setenv(f"SDA_EMBEDDING_{key}", value)
    assert retrieve_document({"file_id": file_id}, "奖学金要求")["data"]["semantic_candidate_count"] == 1

    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("simulated timeout")

    monkeypatch.setattr(httpx, "post", timeout)
    result = hybrid_retrieve(file_ids=[file_id], query="eligibility", limit=2)
    assert result["warning"] == "DENSE_EMBEDDING_UNAVAILABLE"
    assert result["retrieval_mode"] == "hybrid"
    assert result["rows"][0]["retrieval_sources"] == ["keyword", "vector"]
    monkeypatch.setenv("SDA_EMBEDDING_PROVIDER", "hash")
    assert not hybrid_retrieve(file_ids=[file_id], query="eligibility", limit=2)["fallback_used"]


def test_backfill_discards_chunks_replaced_during_embedding(encoder, monkeypatch, tmp_path):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    file_id = save_uploaded_file("policy.txt", b"eligibility criteria")["data"]["file_id"]

    def change_index(texts):
        database.delete_document_chunks(file_id)
        return [[1, 0, 0]]

    monkeypatch.setattr(encoder, "embed_documents", change_index)
    assert database.EMBEDDING_REPOSITORY.build_index(encoder, file_ids=[file_id]) == 0
    with database._connect() as connection:
        assert connection.execute("SELECT count(*) FROM document_embedding_vectors").fetchone()[0] == 0
