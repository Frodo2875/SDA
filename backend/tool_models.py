"""Strict Pydantic argument models for registered Python tools."""

import re

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class EmptyArguments(ToolArguments):
    pass


class StudentSearchArguments(ToolArguments):
    name_or_id: str = Field(min_length=1)


class StudentIdArguments(ToolArguments):
    student_id: str = Field(min_length=1)


class EntityIdArguments(ToolArguments):
    entity_id: str = Field(min_length=1)


class CompareStudentsArguments(ToolArguments):
    student_ids: list[str] = Field(min_length=2)

    @field_validator("student_ids")
    @classmethod
    def validate_student_ids(cls, values: list[str]) -> list[str]:
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("student_ids 必须包含有效学号")
        return [value.strip() for value in values]


class FileIdArguments(ToolArguments):
    file_id: str = Field(pattern=r"^[0-9a-fA-F]{32}$")


class DuplicateRecordsArguments(FileIdArguments):
    keys: list[str] = Field(min_length=1)

    @field_validator("keys")
    @classmethod
    def validate_keys(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("keys 不能包含空字段")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("keys 不能包含重复字段")
        return cleaned


class RetrievalScope(ToolArguments):
    knowledge_base_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{32}$")
    file_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{32}$")
    file_ids: list[str] | None = None
    file_type: Literal[
        "excel", "word", "pdf", "presentation", "txt", "json", "xml", "csv", "markdown"
    ] | None = None
    page: int | None = Field(default=None, ge=1)
    slide: int | None = Field(default=None, ge=1)
    year: int | None = Field(default=None, ge=1900, le=2100)
    student_id: str | None = Field(default=None, min_length=1, max_length=64)
    document_metadata: dict[str, str | int | float | bool] | None = None

    @field_validator("file_ids")
    @classmethod
    def validate_file_ids(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values:
            raise ValueError("file_ids 不能为空列表")
        if any(not re.fullmatch(r"[0-9a-fA-F]{32}", value) for value in values):
            raise ValueError("file_ids 包含非法 file_id")
        if len(values) != len(set(values)):
            raise ValueError("file_ids 不能重复")
        return values

    @model_validator(mode="after")
    def validate_scope(self) -> "RetrievalScope":
        if self.file_id is not None and self.file_ids is not None:
            raise ValueError("file_id 与 file_ids 只能使用一个")
        if self.page is not None and self.slide is not None and self.page != self.slide:
            raise ValueError("page 与 slide 不能指定不同位置")
        if self.document_metadata is not None:
            if not self.document_metadata or len(self.document_metadata) > 20:
                raise ValueError("document_metadata 必须包含 1 到 20 个字段")
            if any(
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key)
                for key in self.document_metadata
            ):
                raise ValueError("document_metadata 包含非法字段名")
        return self


class RetrieveDocumentArguments(ToolArguments):
    scope: RetrievalScope
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=20)


class WebRetrievalArguments(ToolArguments):
    query: str | None = Field(default=None, min_length=1, max_length=500)
    url: str | None = Field(default=None, min_length=1, max_length=4096)
    top_k: int = Field(default=5, ge=1, le=10)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    region: str | None = Field(default=None, min_length=2, max_length=16)

    @model_validator(mode="after")
    def validate_mode(self) -> "WebRetrievalArguments":
        if (self.query is None) == (self.url is None):
            raise ValueError("query 与 url 必须且只能提供一个")
        if self.url is not None:
            from urllib.parse import urlsplit

            parts = urlsplit(self.url)
            if parts.scheme.casefold() not in {"http", "https"} or not parts.hostname:
                raise ValueError("url 必须是有效的 HTTP(S) URL")
            if parts.username is not None or parts.password is not None:
                raise ValueError("url 不允许包含用户名或密码")
        return self


class ScholarshipEvaluationArguments(ToolArguments):
    student_id: str = Field(min_length=1, max_length=64)
    award_name: str = Field(default="一等奖学金", min_length=1, max_length=100)


class ProjectApprovalArguments(ToolArguments):
    budget_file_id: str = Field(pattern=r"^[0-9a-fA-F]{32}$")
    policy_file_id: str = Field(pattern=r"^[0-9a-fA-F]{32}$")
    sheet: str = Field(min_length=1, max_length=128)
    project_field: str = Field(min_length=1, max_length=128)
    budget_field: str = Field(min_length=1, max_length=128)
    budget_threshold: float = Field(ge=0)
    budget_unit: Literal["yuan", "ten_thousand_yuan"] = "yuan"
    rule_query: str = Field(default="专项审批", min_length=1, max_length=200)


class TableSchemaArguments(FileIdArguments):
    sheet_name: str | None = Field(default=None, min_length=1)


FilterOperator = Literal[
    "=", "!=", ">", ">=", "<", "<=", "contains", "is_null", "not_null"
]


class TableFilter(ToolArguments):
    field: str = Field(min_length=1)
    op: FilterOperator
    value: Any = None

    @model_validator(mode="after")
    def validate_value(self) -> "TableFilter":
        if self.op not in {"is_null", "not_null"} and self.value is None:
            raise ValueError(f"操作符 {self.op} 必须提供 value")
        return self


class TableOrder(ToolArguments):
    field: str = Field(min_length=1)
    direction: Literal["asc", "desc"] = "asc"


class QueryTableArguments(FileIdArguments):
    sheet: str = Field(min_length=1)
    filters: list[TableFilter] = Field(default_factory=list)
    select: list[str] = Field(min_length=1)
    order_by: TableOrder | list[TableOrder] | None = None
    limit: int | None = Field(default=None, ge=1, le=1000)

    @field_validator("select")
    @classmethod
    def validate_select(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("select 不能包含空字段")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("select 不能包含重复字段")
        return cleaned


AggregateOperation = Literal["count", "sum", "avg", "min", "max"]


class AggregateTableArguments(FileIdArguments):
    sheet: str = Field(min_length=1)
    operation: AggregateOperation
    field: str | None = Field(default=None, min_length=1)
    group_by: list[str] = Field(default_factory=list)
    filters: list[TableFilter] = Field(default_factory=list)

    @field_validator("group_by", mode="before")
    @classmethod
    def normalize_group_by(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [value]
        return value

    @model_validator(mode="after")
    def validate_aggregation(self) -> "AggregateTableArguments":
        if self.operation != "count" and self.field is None:
            raise ValueError(f"{self.operation} 必须指定 field")
        cleaned_groups = [value.strip() for value in self.group_by]
        if any(not value for value in cleaned_groups):
            raise ValueError("group_by 不能包含空字段")
        if len(cleaned_groups) != len(set(cleaned_groups)):
            raise ValueError("group_by 不能包含重复字段")
        self.group_by = cleaned_groups
        return self
