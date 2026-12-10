import sqlite3
from io import BytesIO

import httpx
import pytest
from docx import Document

from backend import database
from backend.document_blocks import block_to_chunks, blocks_from_chunks, make_document_block
from backend.main import app
from backend.services.document_index import reindex_document, retrieve_document
from backend.services.file_upload import save_uploaded_file
from backend.tools import excel_utils


def test_narrative_spans_follow_boundaries_and_keep_coordinates():
    text = "甲" * 56 + "。\n\n## 次节\n" + "乙" * 90 + "。"
    block = make_document_block(
        file_id="a" * 32, sequence=0, block_type="paragraph", content=text,
        page_no=3, bbox=[0, 1, 2, 3],
    )
    chunks = block_to_chunks(
        block, chunk_size=80, overlap=12, chunker="boundary",
        metadata={"paragraph_no": 6, "section": "规则"},
    )
    assert chunks[0]["chunk_text"] == text[:59]
    assert chunks[1]["chunk_text"].startswith("## 次节")
    covered_until = 0
    for chunk in chunks:
        meta = chunk["metadata"]
        start, end = meta["block_content_start"], meta["block_content_end"]
        assert start <= covered_until < end
        assert chunk["chunk_text"] == text[start:end]
        assert end - start <= 80
        assert chunk["page_no"] == 3 and meta["bbox"] == [0, 1, 2, 3]
        assert meta["paragraph_no"] == 6 and meta["section"] == "规则"
        covered_until = end
    assert covered_until == len(text)
    assert blocks_from_chunks(list(reversed(chunks))) == [block]


@pytest.mark.parametrize("kind", ["cell", "table"])
def test_structured_blocks_keep_chunks_and_cell_locators(kind):
    block = make_document_block(file_id="a" * 32, sequence=0, block_type=kind, content="数" * 1200)
    coordinates = {"table_no": 1, "row_index": 3, "column_index": 2, "cell_id": "c42"}
    assert block_to_chunks(block, metadata=coordinates, chunker="boundary") == block_to_chunks(
        block, metadata=coordinates, chunker="legacy",
    )


@pytest.fixture
def indexed_word(tmp_path, monkeypatch):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    monkeypatch.setenv("SDA_CHUNKER", "legacy")
    word = Document()
    word.add_heading("考勤规定", level=1)
    word.add_paragraph("甲" * 580 + "。" + "乙" * 280 + "确认exactcitation。" + "丙" * 400)
    buffer = BytesIO()
    word.save(buffer)
    content = buffer.getvalue()
    result = save_uploaded_file("rules.docx", content)
    assert result["ok"], result
    return result["data"]["file_id"], content


async def _issued_evidence(file_id, client):
    for item in retrieve_document({"file_id": file_id}, "exactcitation")["evidence"]:
        preview = await client.get(f"/api/evidence/{item['evidence_id']}/locate")
        if "exactcitation" in preview.json()["data"]["text"]:
            return item, preview.json()["data"]
    pytest.fail("No exact evidence for the source paragraph")


@pytest.mark.anyio
async def test_rechunk_and_rollback_preserve_issued_evidence(indexed_word, monkeypatch, tmp_path):
    file_id, original = indexed_word
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        old, old_location = await _issued_evidence(file_id, client)
        assert old_location["paragraph_no"] == 2
        monkeypatch.setenv("SDA_CHUNKER", "boundary")
        assert reindex_document(file_id)["ok"]
        assert old["chunk_id"] not in {row["chunk_id"] for row in database.get_document_chunks(file_id)}
        address = f"/api/evidence/{old['evidence_id']}/locate"
        assert (await client.get(address)).json()["data"] == old_location
        new, new_location = await _issued_evidence(file_id, client)
        path = tmp_path / "uploads" / "rules.docx"
        assert path.read_bytes() == original
        path.write_bytes(original + b"changed")
        assert (await client.get(address)).status_code == 404
        path.write_bytes(original)
        monkeypatch.setenv("SDA_CHUNKER", "legacy")
        assert reindex_document(file_id)["ok"]
        assert (await client.get(f"/api/evidence/{new['evidence_id']}/locate")).json()["data"] == new_location


@pytest.mark.anyio
async def test_failed_cutover_rolls_back_capture_and_preserves_active_index(indexed_word, monkeypatch):
    file_id, _ = indexed_word
    old_chunks = database.get_document_chunks(file_id)
    insert = database.DOCUMENT_REPOSITORY._insert

    def fail_after_insert(connection, candidate_id, chunks):
        insert(connection, candidate_id, chunks[:1])
        raise sqlite3.OperationalError("simulated failed index activation")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        evidence, preview = await _issued_evidence(file_id, client)
        monkeypatch.setattr(database.DOCUMENT_REPOSITORY, "_insert", fail_after_insert)
        monkeypatch.setenv("SDA_CHUNKER", "boundary")
        assert reindex_document(file_id)["error_code"] == "INDEX_WRITE_ERROR"
        assert database.get_document_chunks(file_id) == old_chunks
        assert database.EVIDENCE_REPOSITORY.get_citation_anchor(evidence["evidence_id"], file_id) is None
        assert (await client.get(f"/api/evidence/{evidence['evidence_id']}/locate")).json()["data"] == preview


@pytest.mark.anyio
async def test_legacy_overlap_only_tail_keeps_its_issued_locator(tmp_path, monkeypatch):
    monkeypatch.setattr(excel_utils, "DATA_DIR", tmp_path)
    monkeypatch.setenv("SDA_CHUNKER", "legacy")
    text = "甲" * 820 + " tailcitation."
    upload = save_uploaded_file("legacy-tail.txt", text.encode())
    assert upload["ok"]
    file_id = upload["data"]["file_id"]
    first, redundant_tail = database.get_document_chunks(file_id)
    assert first["chunk_text"] == text
    evidence = next(
        item for item in retrieve_document({"file_id": file_id}, "tailcitation")["evidence"]
        if item["chunk_id"] == redundant_tail["chunk_id"]
    )
    path = f"/api/evidence/{evidence['evidence_id']}/locate"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get(path)).json()["data"]
        assert before["text"] == redundant_tail["chunk_text"]
        monkeypatch.setenv("SDA_CHUNKER", "boundary")
        assert reindex_document(file_id)["ok"]
        assert [row["chunk_id"] for row in database.get_document_chunks(file_id)] == [first["chunk_id"]]
        assert (await client.get(path)).json()["data"] == before
