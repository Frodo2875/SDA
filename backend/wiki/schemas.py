from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.tool_models import RetrievalScope


class WikiExtractionFact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    block: int = Field(ge=1)
    quote: str = Field(min_length=4, max_length=420)
    fact: str = Field(min_length=4, max_length=320)
    entity_id: str = Field(default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_-]{1,39})?$")
    topic: str = Field(min_length=1, max_length=48)
    attribute: str = Field(default="", max_length=60)
    period: str = Field(default="", max_length=40)
    value: str = Field(default="", max_length=72)


class WikiExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    facts: list[WikiExtractionFact] = Field(max_length=48)


class WikiSourceRef(BaseModel):
    evidence_id: str
    file_id: str
    file_name: str
    file_type: str
    chunk_id: str
    page_no: int | None = None
    paragraph_no: int | None = None
    line_number: int | None = None
    filters: dict[str, str | int | float | bool] = Field(default_factory=dict)


class WikiClaim(BaseModel):
    claim_id: str
    entity_id: str
    topic: str
    attribute: str
    period: str
    value: str
    fact: str
    quote: str
    source: WikiSourceRef
    conflicted: bool = False


class WikiPage(BaseModel):
    page_key: str
    title: str
    kind: Literal["entity", "concept"]
    claim_ids: list[str]


class WikiSnapshot(BaseModel):
    model_key: str | None = None
    claims: list[WikiClaim]
    pages: list[WikiPage]
    skipped_sources: list[str] = Field(default_factory=list)


class WikiReadIndexArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: RetrievalScope = Field(default_factory=RetrievalScope)
    limit: int = Field(default=12, ge=1, le=20)


class WikiQueryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    scope: RetrievalScope = Field(default_factory=RetrievalScope)
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=8, ge=1, le=8)


class WikiReadPageArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: RetrievalScope = Field(default_factory=RetrievalScope)
    page_key: str = Field(pattern=r"^(entity|concept)-[a-f0-9]{16}$")
    limit: int = Field(default=8, ge=1, le=8)


class WikiLintArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    knowledge_base_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    limit: int = Field(default=50, ge=1, le=200)


class WikiAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: Literal["answered", "needs_raw"]
    answer: str = Field(max_length=8_000)
    evidence_ids: list[str] = Field(max_length=8)
