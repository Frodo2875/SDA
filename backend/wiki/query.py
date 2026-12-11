"""Read published Wiki facts within the explicitly authorised knowledge base."""

from functools import lru_cache
import json
import os
from pathlib import Path
import re

from backend import database
from backend.evidence import serialize_unified_evidence, upgrade_local_evidence
from backend.services.embedding_service import LocalHashEmbeddingProvider
from backend.tool_models import RetrievalScope
from backend.tools.excel_utils import failure, success
from backend.wiki.compiler import repository, revision_path
from backend.wiki.schemas import WikiClaim, WikiSnapshot


# Explicit student IDs constrain entity matching. Course or activity IDs
# (CS101, ACT01) are ordinary terms in a campus synthesis question.
ENTITY_PATTERN = re.compile(r"(?<![a-zA-Z0-9_-])S\d{2,}(?![a-zA-Z0-9_-])", re.I)
YEAR_PATTERN = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
WIKI_READ_TOOLS = frozenset({"wiki_read_index", "wiki_query", "wiki_read_page"})
WIKI_TOOL_NAMES = WIKI_READ_TOOLS | {"wiki_lint"}
MAX_MODEL_WIKI_BYTES = 12_000


def entity_ids(query: str) -> set[str]:
    return {value.upper() for value in ENTITY_PATTERN.findall(query)}


def conflict_key(claim: WikiClaim) -> tuple[str, str, str]:
    return (claim.entity_id, "".join(claim.attribute.casefold().split()),
            "".join(claim.period.casefold().split()))


@lru_cache(maxsize=8)
def _snapshot(path: Path) -> WikiSnapshot:
    return WikiSnapshot.model_validate_json((path / "manifest.json").read_bytes())


def wiki_status(kb_id: str) -> dict:
    row = repository().state(kb_id)
    if not row["enabled"]:
        status = "disabled"
    elif row["requested"] == row["published"] and row["revision_id"]:
        status = "ready"
    else:
        status = "failed" if row.get("error_code") else "indexing"
    return {"status": status, "enabled": bool(row["enabled"]), "revision_id": row["revision_id"],
            "error_code": row.get("error_code")}


def _read(scope: dict | None):
    model = RetrievalScope.model_validate(scope or {})
    kb_id = model.knowledge_base_id
    if not kb_id:
        return None
    kb_id = kb_id.lower()
    state = wiki_status(kb_id)
    if state["status"] != "ready":
        return None
    path = revision_path(kb_id, state["revision_id"])
    try:
        snapshot = _snapshot(path)
    except (ValueError, OSError):
        return None
    return model, kb_id, path, snapshot


def _eligible(model: RetrievalScope, kb_id: str, claims: list[WikiClaim], query: str = "") -> list[WikiClaim]:
    live = repository().live_chunks(kb_id, [item.source.chunk_id for item in claims])
    requested = set(model.file_ids or ([model.file_id] if model.file_id else []))
    entities = entity_ids(query)
    years = set(YEAR_PATTERN.findall(query))
    if model.year is not None:
        years = {str(model.year)}
    selected = []
    for claim in claims:
        source = claim.source
        if live.get(source.chunk_id) != source.file_id:
            continue
        if requested and source.file_id not in requested:
            continue
        if model.file_type is not None and source.file_type != model.file_type:
            continue
        if (model.page or model.slide) is not None and source.page_no != (model.page or model.slide):
            continue
        if model.student_id is not None and claim.entity_id != model.student_id.upper():
            continue
        if entities and claim.entity_id and claim.entity_id not in entities:
            continue
        if years and not years.intersection(YEAR_PATTERN.findall(
                f"{source.filters.get('year', '')} {claim.period} {claim.quote}")):
            continue
        if any(source.filters.get(key) != value for key, value in (model.document_metadata or {}).items()):
            continue
        selected.append(claim)
    return selected


def _semantic_scores(query: str, path: Path, snapshot: WikiSnapshot) -> dict[str, float]:
    model_dir = os.getenv("SDA_BGE_M3_MODEL_DIR", "").strip()
    if not model_dir or not snapshot.model_key:
        return {}
    try:
        import numpy as np
        from backend.services.bge_m3 import DIMENSIONS, load_model

        encoder = load_model(model_dir)
        if encoder.model_key != snapshot.model_key:
            return {}
        vectors = np.frombuffer((path / "vectors.f32").read_bytes(), dtype="<f4").reshape(-1, DIMENSIONS)
        query_vector = encoder.encode([query])[0]
        return {claim.claim_id: float(score) for claim, score in
                zip(snapshot.claims, vectors @ query_vector, strict=True)}
    except Exception:
        return {}


def _payload(claims: list[WikiClaim], *, kb_id: str, revision: str, **more) -> dict:
    evidence, canonical = {}, {}
    rows = []
    for claim in claims:
        identifier = claim.source.evidence_id
        if identifier not in evidence:
            value = database.get_evidence_location(identifier)
            if value is None or value.get("chunk_id") != claim.source.chunk_id:
                continue
            evidence[identifier] = value
            canonical[identifier] = serialize_unified_evidence(upgrade_local_evidence(value))
        rows.append({
            "claim_id": claim.claim_id, "entity_id": claim.entity_id, "topic": claim.topic,
            "fact": claim.fact, "quote": claim.quote, "conflicted": claim.conflicted,
            "source": claim.source.model_dump(exclude={"filters"}, exclude_none=True),
        })
    state = wiki_status(kb_id)
    if state["status"] != "ready" or state["revision_id"] != revision:
        return _not_ready()
    return success({
        "status": "found" if rows or more.get("pages") else "insufficient_evidence",
        "claims": rows, "evidence": list(evidence.values()),
        "unified_evidence": list(canonical.values()), **more,
    }, "已读取有原文引用的 Wiki 声明")


def _not_ready() -> dict:
    return success({"status": "wiki_unavailable", "claims": [], "evidence": []}, "当前范围请使用原文检索")


def wiki_query(query: str, scope: dict | None = None, top_k: int = 8) -> dict:
    read = _read(scope)
    if not read:
        return _not_ready()
    model, kb_id, path, snapshot = read
    candidates = _eligible(model, kb_id, snapshot.claims, query)
    if not candidates:
        return _payload([], kb_id=kb_id, revision=path.name)
    semantic = _semantic_scores(query, path, snapshot)
    lexical = LocalHashEmbeddingProvider()
    query_vector = lexical.embed_sparse(query)
    entities = entity_ids(query)
    ranked = []
    for claim in candidates:
        vector = lexical.embed_sparse(f"{claim.entity_id} {claim.topic} {claim.fact} {claim.quote}")
        overlap = sum(value * vector.get(term, 0) for term, value in query_vector.items())
        score = semantic.get(claim.claim_id)
        if overlap < 0.13 and (score is None or score < 0.47):
            continue
        relevance = (0.78 * score + 0.22 * overlap) if score is not None else overlap
        if claim.entity_id and claim.entity_id in entities:
            relevance += 0.07
        ranked.append((relevance, claim))
    ranked.sort(key=lambda item: (-item[0], item[1].claim_id))
    matching = [claim for _, claim in ranked]
    groups: dict[tuple[str, str, str], list[WikiClaim]] = {}
    for claim in candidates:
        if claim.conflicted:
            groups.setdefault(conflict_key(claim), []).append(claim)
    selected: dict[str, WikiClaim] = {}
    for claim in matching:
        entries = groups.get(conflict_key(claim), [claim]) if claim.conflicted else [claim]
        if claim.conflicted and len({item.value for item in entries}) < 2:
            continue
        add = {candidate.claim_id: candidate for candidate in entries if candidate.claim_id not in selected}
        if len(selected) + len(add) <= top_k:
            selected.update(add)
    return _payload(list(selected.values()), kb_id=kb_id, revision=path.name,
                    skipped_source_count=len(snapshot.skipped_sources))


def wiki_read_index(scope: dict | None = None, limit: int = 12) -> dict:
    read = _read(scope)
    if not read:
        return _not_ready()
    model, kb_id, path, snapshot = read
    live = {claim.claim_id for claim in _eligible(model, kb_id, snapshot.claims)}
    pages = [{"page_key": page.page_key, "title": page.title, "kind": page.kind}
             for page in snapshot.pages if live.intersection(page.claim_ids)][:limit]
    return _payload([], kb_id=kb_id, revision=path.name, pages=pages)


def wiki_read_page(page_key: str, scope: dict | None = None, limit: int = 8) -> dict:
    read = _read(scope)
    if not read:
        return _not_ready()
    model, kb_id, path, snapshot = read
    page = next((row for row in snapshot.pages if row.page_key == page_key), None)
    if page is None:
        return failure("WIKI_PAGE_NOT_FOUND", "当前知识库没有这个 Wiki 页面")
    members = set(page.claim_ids)
    candidates = _eligible(model, kb_id, [row for row in snapshot.claims if row.claim_id in members])
    return _payload(candidates[:limit], kb_id=kb_id, revision=path.name, title=page.title)


def wiki_lint(knowledge_base_id: str, limit: int = 50) -> dict:
    state = repository().state(knowledge_base_id)
    if not state.get("revision_id"):
        return _not_ready()
    path = revision_path(knowledge_base_id, state["revision_id"])
    try:
        snapshot = _snapshot(path)
    except (ValueError, OSError):
        return failure("WIKI_MANIFEST_UNAVAILABLE", "已发布 Wiki 清单无法读取")
    live = repository().live_chunks(knowledge_base_id, [item.source.chunk_id for item in snapshot.claims])
    findings, active = [], set()
    for claim in snapshot.claims:
        if (live.get(claim.source.chunk_id) != claim.source.file_id
                or database.get_evidence_location(claim.source.evidence_id) is None):
            findings.append({"code": "STALE_EVIDENCE", "evidence_id": claim.source.evidence_id})
        else:
            active.add(claim.claim_id)
        if claim.conflicted:
            findings.append({"code": "CONFLICT", "evidence_id": claim.source.evidence_id})
    for page in snapshot.pages:
        if not active.intersection(page.claim_ids):
            findings.append({"code": "ORPHAN_PAGE", "page_key": page.page_key})
    return success({"findings": findings[:limit], "finding_count": len(findings),
                    "skipped_sources": snapshot.skipped_sources}, "Wiki 健康检查已完成")


def model_wiki_result(name: str, result: dict) -> dict:
    """Give the model compact, untrusted source excerpts; keep full evidence for clients."""
    if not result.get("ok"):
        return result
    data = result.get("data") or {}
    if name == "wiki_read_index":
        return {"status": data.get("status"), "pages": data.get("pages", [])}
    claims = [{"fact": row["fact"], "quote": row["quote"][:150], "conflicted": row["conflicted"],
               **({"claim_id": row["claim_id"]} if row.get("claim_id") else {}),
               **({"file_id": row["source"]["file_id"]} if row["source"].get("file_id") else {}),
               "evidence_id": row["source"]["evidence_id"], "file_name": row["source"]["file_name"][:150]}
              for row in data.get("claims", [])]
    projected = {"status": data.get("status"), "title": data.get("title"),
                 "claims": claims, "truncated": False}
    if len(json.dumps(projected, ensure_ascii=False).encode()) > MAX_MODEL_WIKI_BYTES:
        # Preserve all selected claim IDs and conflict sides. A longer excerpt
        # can always be retrieved through the original corpus.
        projected["claims"] = [{**row, "fact": row["fact"][:180], "quote": row["quote"][:80],
                                "file_name": row["file_name"][:60]} for row in claims]
        projected["truncated"] = True
        if len(json.dumps(projected, ensure_ascii=False).encode()) > MAX_MODEL_WIKI_BYTES:
            projected["claims"] = [{**row, "fact": row["fact"][:96], "quote": row["quote"][:48],
                                    "file_name": row["file_name"][:48]} for row in claims]
    return projected
