"""Tool arguments, a prepared call and a tool outcome, shared by the registry and the tool modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from common import prompt_text
from common.taxonomy import KINDS, TOPICS


def _field(tool: str, name: str) -> str:
    return prompt_text.text(f"tools.{tool}.fields.{name}")


# An argument the schema does not define is rejected, so the model learns of it instead of it being dropped.
_STRICT = ConfigDict(extra="forbid")


def _describe(schema: dict[str, Any], model: type[_StoryArgs]) -> None:
    # The fields are shared but their descriptions are per tool, so they are filled in from the tool's table.
    for name, spec in schema["properties"].items():
        spec["description"] = _field(model.tool, name)
    # query is declared after the shared fields; the schema lists it first, as what a search is about.
    schema["properties"] = dict(sorted(schema["properties"].items(), key=lambda item: item[0] != "query"))


class _StoryArgs(BaseModel):
    model_config = ConfigDict(**_STRICT, json_schema_extra=_describe)
    tool: ClassVar[str]
    days: int = Field(default=14, ge=1, le=365)
    start_date: date | None = None
    end_date: date | None = None
    topic: Literal[tuple(TOPICS)] | None = None
    kind: Literal[tuple(KINDS)] | None = None
    publisher_kind: Literal["official", "media"] | None = None

    @model_validator(mode="after")
    def _check_window(self) -> _StoryArgs:
        if self.end_date is not None and self.start_date is None:
            raise ValueError("end_date requires start_date")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must not be later than end_date")
        return self


class SearchNewsArgs(_StoryArgs):
    tool = "search_news"
    query: str = Field(max_length=200)
    sort: Literal["relevance", "importance"] = "relevance"
    limit: int = Field(default=8, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def _query_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value


class BrowseNewsArgs(_StoryArgs):
    tool = "browse_news"
    sort: Literal["importance", "time"] = "importance"
    limit: int = Field(default=20, ge=1, le=20)


class ReadArticlesArgs(BaseModel):
    model_config = _STRICT
    ids: list[str] = Field(default_factory=list, max_length=5, description=_field("read_articles", "ids"))
    urls: list[str] = Field(default_factory=list, max_length=5, description=_field("read_articles", "urls"))
    max_chars: int = Field(default=40000, ge=800, le=40000, description=_field("read_articles", "max_chars"))

    @model_validator(mode="after")
    def _check_targets(self) -> ReadArticlesArgs:
        if not self.ids and not self.urls:
            raise ValueError("ids and urls must not both be empty")
        return self


class ReadHistoryArgs(BaseModel):
    model_config = _STRICT
    keywords: list[str] = Field(default_factory=list, max_length=5, description=_field("read_history", "keywords"))
    limit: int = Field(default=5, ge=1, le=10, description=_field("read_history", "limit"))

    @field_validator("keywords")
    @classmethod
    def _keywords_not_blank(cls, value: list[str]) -> list[str]:
        keywords = [keyword.strip() for keyword in value]
        if not all(keywords):
            raise ValueError("keywords must not be blank")
        return keywords


class CheckFollowsArgs(BaseModel):
    model_config = _STRICT


class ReplyToUserArgs(BaseModel):
    model_config = _STRICT
    text: str = Field(description=_field("reply_to_user", "text"))

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


@dataclass(frozen=True)
class PreparedCall:
    index: int  # 在本步调用列表中的序号
    call_id: str
    name: str
    args: BaseModel
    dropped: tuple[str, ...] = ()  # 读取额度不足时截掉的编号与链接
    key: str = field(default="", compare=False)  # in TurnState.seen_calls until the call fails to run


@dataclass(frozen=True)
class ToolOutcome:
    index: int
    call_id: str
    name: str
    ok: bool
    gather_text: str  # 返回给取证模型的文本
    error: str | None = None
    reason: str | None = None  # 拒绝的原因：call_limit、unknown_tool、duplicate、invalid_args、read_quota
