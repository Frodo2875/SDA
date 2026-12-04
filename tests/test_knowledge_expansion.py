"""Real upload, source location, isolation and derived-index consistency checks."""
from pathlib import Path
import sqlite3

import pytest

from backend import database
from backend.repositories.knowledge_repository import KnowledgeRepository
from backend.services.document_index import retrieve_document, reindex_document
from backend.services.embedding_service import LocalHashEmbeddingProvider
from backend.services.evidence_locator import locate_evidence
from backend.services.file_upload import save_uploaded_file
from backend.services.file_view import get_file_preview
from backend.services.hybrid_retrieval import hybrid_retrieve
from backend.tools import excel_utils
from backend.tools.table_tools import query_table, aggregate_table
from scripts.generate_student_materials import generate, import_materials


@pytest.fixture(autouse=True)
def material_dir(tmp_path, monkeypatch, isolated_database):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    # The application may already contain these example names. Start this
    # corpus test with an empty DB after switching the physical data root.
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "materials.db")
    database.initialize_database()


@pytest.mark.parametrize("name,content,mime,query,locator,position", [
    ("档案.xml", '<档案><学生 学号="S001"><姓名>林星</姓名></学生></档案>'.encode(),
     "application/xml", "林星", "xml", "/档案[1]/学生[1]/姓名[1]"),
    ("问卷.jsonl", b'{"student_id":"S001"}\n\n{"comment":"starlight"}\n',
     "application/x-ndjson", "starlight", "json", "$[1].comment"),
    ("问卷.ndjson", b'{"comment":"starlight"}\n',
     "application/x-ndjson", "starlight", "json", "$[0].comment"),
])
def test_new_document_formats_upload_retrieve_locate_and_preview(name, content, mime, query, locator, position):
    uploaded = save_uploaded_file(name, content, mime)
    assert uploaded["ok"], uploaded
    file_id = uploaded["data"]["file_id"]
    result = retrieve_document({"file_id": file_id}, query)
    evidence = result["evidence"][0]
    assert evidence["locator_type"] == locator
    located = locate_evidence(evidence["evidence_id"])
    assert located["ok"], located
    assert located["data"].get("xml_path", located["data"].get("json_path")) == position
    assert query in located["data"]["text"]
    assert get_file_preview(file_id)["ok"]
    if name.endswith("jsonl"):
        assert located["data"]["line_number"] == 3
    assert all(item["trust_level"] == "untrusted_document_data" for item in result["unified_evidence"])


def test_tsv_quoted_tabs_query_aggregate_and_source_location():
    result = save_uploaded_file("选课.tsv", '学号\t课程\t学分\nS001\t"程序\t设计"\t3\nS002\t数学\t4\n'.encode(), "text/tab-separated-values")
    assert result["ok"], result
    file_id = result["data"]["file_id"]
    query = query_table(file_id, "CSV", [{"field": "学号", "op": "=", "value": "S001"}], ["课程", "学分"])
    assert query["data"]["rows"] == [{"课程": "程序\t设计", "学分": 3}]
    assert locate_evidence(query["evidence_chain"][0]["evidence_id"])["ok"]
    assert aggregate_table(file_id, "CSV", "sum", field="学分")["data"]["results"][0]["value"] == 7


@pytest.mark.parametrize("name,content", [
    ("dtd.xml", b'<!DOCTYPE a [<!ENTITY x "secret">]><a>&x;</a>'),
    ("external.xml", b'<!DOCTYPE a SYSTEM "file:///etc/passwd"><a/>'),
    ("utf16.xml", '<!DOCTYPE a [<!ENTITY x "secret">]><a>&x;</a>'.encode("utf-16")),
    ("deep.xml", ("<a>" * 70 + "value" + "</a>" * 70).encode()),
    ("broken.xml", b"<a>"), ("empty.xml", b"<a/>"),
    ("bad.jsonl", b'{"ok":1}\nnot json'), ("nan.jsonl", b'{"bad":NaN}'),
    ("empty.jsonl", b"\n\n"), ("bad.tsv", b"one\ttwo\na\tb\tc\n"),
])
def test_malformed_or_unsafe_inputs_never_register(name, content):
    result = save_uploaded_file(name, content)
    assert not result["ok"]
    assert result["error_code"] == "INVALID_FILE_CONTENT"
    assert database.get_file_record(name) is None
    assert not (excel_utils.DATA_DIR / "uploads" / name).exists()


def test_xml_mime_mismatch_rejected():
    assert save_uploaded_file("a.xml", b"<a>hello</a>", "image/png")["error_code"] == "UNSUPPORTED_MIME_TYPE"


def test_knowledge_scope_never_leaks_other_libraries_or_empty_scope():
    repo = KnowledgeRepository(database._connect)
    first = repo.create("first", "", database.utc_now())
    second = repo.create("second", "", database.utc_now())
    empty = repo.create("empty", "", database.utc_now())
    ids = []
    for name, content, kb in [("first.txt", b"starlight private alpha", first),
                              ("second.txt", b"starlight private beta", second)]:
        file_id = save_uploaded_file(name, content)["data"]["file_id"]
        ids.append(file_id)
        repo.attach(kb, file_id, database.utc_now())
    result = retrieve_document({"knowledge_base_id": first}, "starlight")
    assert {row["file_id"] for row in result["evidence"]} == {ids[0]}
    assert repo.get(first)["chunk_count"] == 1
    assert not retrieve_document({"knowledge_base_id": empty}, "starlight")["evidence"]
    assert not retrieve_document({"knowledge_base_id": first, "file_ids": [ids[1]]}, "starlight")["evidence"]
    assert retrieve_document({"knowledge_base_id": "a" * 32}, "starlight")["error_code"] == "KNOWLEDGE_NOT_FOUND"


def test_sparse_vectors_match_dense_cosine_and_do_not_reembed_on_retrieval(monkeypatch):
    provider = LocalHashEmbeddingProvider()
    for text in ["学生考勤 S001", "hello world", "", "重复重复", "XML records 123"]:
        dense = provider.embed_query(text)
        sparse = provider.embed_sparse(text)
        assert dense == [sparse.get(index, 0.0) for index in range(2048)]
    file_id = save_uploaded_file("cached.txt", b"starlight galaxy")["data"]["file_id"]
    original = LocalHashEmbeddingProvider.embed_sparse
    def only_query(self, text):
        assert text == "starlight", "indexed document vectors must be reused"
        return original(self, text)
    monkeypatch.setattr(LocalHashEmbeddingProvider, "embed_sparse", only_query)
    assert hybrid_retrieve(file_ids=[file_id], query="starlight", limit=5)["rows"]


def test_old_index_missing_vectors_still_retrieves_and_reindex_clears_stale_vectors():
    file_id = save_uploaded_file("reindex.txt", b"old starlight")["data"]["file_id"]
    with database._connect() as connection:
        connection.execute("DELETE FROM document_hash_vectors")
    assert retrieve_document({"file_id": file_id}, "starlight")["evidence"]
    before = database.get_document_chunks(file_id)
    assert database.DOCUMENT_REPOSITORY.backfill_hash_vectors(1) == 1
    assert database.DOCUMENT_REPOSITORY.backfill_hash_vectors(1) == 0
    assert database.get_document_chunks(file_id) == before
    (excel_utils.DATA_DIR / "uploads" / "reindex.txt").write_bytes(b"new moonlight")
    assert reindex_document(file_id)["ok"]
    with database._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM document_hash_vectors").fetchone()[0] == 1
    assert retrieve_document({"file_id": file_id}, "moonlight")["evidence"]
    database.delete_document_chunks(file_id)
    with database._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM document_hash_vectors").fetchone()[0] == 0


def test_failed_replace_rolls_back_chunks_fts_and_vectors():
    file_id = save_uploaded_file("rollback.txt", b"original starlight")["data"]["file_id"]
    chunks = database.get_document_chunks(file_id)
    with pytest.raises(sqlite3.IntegrityError):
        database.replace_document_chunks(file_id, [chunks[0], chunks[0]])
    assert database.get_document_chunks(file_id) == chunks
    assert retrieve_document({"file_id": file_id}, "starlight")["evidence"]
    with database._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM document_hash_vectors").fetchone()[0] == 1


def test_large_paragraph_index_size_stays_linear_and_later_chunk_location_is_exact():
    from backend.document_blocks import block_to_chunks, blocks_from_chunks, make_document_block
    import json

    text = "材料正文" * 5000 + " tailneedle"
    block = make_document_block(file_id="a" * 32, sequence=0, block_type="paragraph", content=text)
    chunks = block_to_chunks(block, source_type="txt")
    assert len(json.dumps(chunks, ensure_ascii=False)) < len(text) * 6
    assert blocks_from_chunks(list(reversed(chunks)))[0].content == text
    uploaded = save_uploaded_file("long.txt", text.encode())
    file_id = uploaded["data"]["file_id"]
    evidence = retrieve_document({"file_id": file_id}, "tailneedle")["evidence"][0]
    location = locate_evidence(evidence["evidence_id"])
    assert location["ok"] and "tailneedle" in location["data"]["text"]
    assert location["data"]["chunk_id"] == evidence["chunk_id"]


def test_xml_mixed_text_preserves_reading_order(tmp_path):
    from backend.services.multiformat_parser import parse_xml
    path = tmp_path / "mixed.xml"
    path.write_text("<a>Hello <b>world</b>!<b>Again</b>.</a>")
    document = parse_xml(path, file_id="a" * 32, file_name=path.name)
    assert [block.content.split(": ", 1)[1] for block in document.blocks] == ["Hello", "world", "!", "Again", "."]


def test_generated_corpus_import_is_idempotent_and_answers_non_scholarship_questions(tmp_path):
    paths = generate(tmp_path / "examples")
    record = import_materials(paths, "校园事务")
    assert record["file_count"] == 11 and record["chunk_count"] > 0
    assert import_materials(paths, "校园事务") == record
    scope = {"knowledge_base_id": record["knowledge_base_id"]}
    for question, expected in [("实习申请", "2026-10-30"), ("考勤", "缺勤"), ("教育经历", "2024")]:
        answer = retrieve_document(scope, question)
        assert any(expected in row["text_excerpt"] for row in answer["evidence"]), answer
    attendance = database.get_file_record("演示_考勤记录.csv")["file_id"]
    result = aggregate_table(attendance, "CSV", "count", filters=[
        {"field": "学号", "op": "=", "value": "S001"}, {"field": "状态", "op": "=", "value": "缺勤"}])
    assert result["data"]["results"][0]["value"] == 1
