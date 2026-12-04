"""Check the evidence decision and the single, scoped retry."""

from backend.services import document_verification as verification


def _result(*excerpts):
    evidence = [dict(evidence_id=str(i), chunk_id=str(i), text_excerpt=excerpt)
                for i, excerpt in enumerate(excerpts)]
    return {"ok": True, "data": {"status": "found", "score_details": []},
            "evidence": evidence, "unified_evidence": evidence}


def test_range_retries_once_and_cannot_expand_scope(monkeypatch):
    calls = []

    def retrieve(scope, query, top_k):
        calls.append((scope, query, top_k))
        if len(calls) == 1:
            return _result('$[394].G3: "9"', 'age range from 15 to 22')
        return _result('G3 - final grade (numeric: from 0 to 20, output target)')

    monkeypatch.setattr(verification, "retrieve_document", retrieve)
    scope = {"knowledge_base_id": "a" * 32, "file_ids": ["b" * 32], "page": 1}
    result = verification.retrieve_verified_document(scope, "2026 期末总成绩的取值范围", 1)
    assert result["data"]["verification"] == {"decision": "supported", "attempts": 2, "range": ["0", "20"]}
    assert len(calls) == 2 and all(call[0] == scope for call in calls)
    assert "2026" in calls[-1][1]
    assert result["evidence"] == result["data"]["evidence"]
    assert len(result["unified_evidence"]) == 1


def test_conflicting_ranges_do_not_become_accepted_evidence(monkeypatch):
    original = _result('G3 final grade from 0 to 20', 'G3 final grade from 0 to 100')
    monkeypatch.setattr(verification, "retrieve_document", lambda *args: original)
    result = verification.retrieve_verified_document({}, "G3 的取值范围")
    assert result["data"]["status"] == "insufficient_evidence"
    assert result["data"]["verification"] == {"decision": "conflicting_ranges", "attempts": 1}
    assert not result["evidence"] and not result["unified_evidence"]


def test_irrelevant_bounds_and_unverified_single_values_are_excluded(monkeypatch):
    original = _result('G3 final grade. Age range from 15 to 22.', '$[394].G3: "9"')
    monkeypatch.setattr(verification, "retrieve_document", lambda *args: original)
    result = verification.retrieve_verified_document({}, "G3 的取值范围")
    assert result["data"]["verification"] == {"decision": "insufficient_evidence", "attempts": 2}
    assert not result["evidence"]
    assert verification.retrieve_verified_document({}, "final year grade") is original
