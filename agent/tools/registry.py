"""Tool definitions and the prepare / run / commit stages of one tool call."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Callable, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agent.config import AgentConfig
from agent.evidence import EvidenceRegistry
from agent.retrieval.search import SearchResult
from agent.trace import Span, trace_span, warn
from agent.types import StoryHit
from common import prompt_text
from common.taxonomy import KINDS, TOPICS

from .follows import FollowsResult, commit_check_follows, follows_trace_output, run_check_follows
from .history import HistoryResult, commit_read_history, history_trace_output, run_read_history
from .read import OVER_QUOTA, ReadResult, commit_read_articles, read_trace_output, run_read_articles
from .search import (
    commit_browse_news,
    commit_search_news,
    run_browse_news,
    run_search_news,
    search_trace_output,
)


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
    query: str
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


@dataclass
class TurnState:
    user_urls: set[str]  # 当前问题和历史用户消息中出现过的地址，已经过 url_key
    read_count: int = 0
    seen_calls: set[str] = field(default_factory=set)
    allow_any_library_url: bool = False  # True only at the MCP entry
    user_key: str | None = None  # whose follows check_follows reads
    history_reader: Callable[[], list[dict]] | None = None  # the user's past messages; only the web channel has them


@dataclass(frozen=True)
class PreparedCall:
    index: int  # 在本步调用列表中的序号
    call_id: str
    name: str
    args: BaseModel
    dropped: tuple[str, ...] = ()  # 读取额度不足时截掉的编号与链接
    key: str = field(default="", compare=False)  # in TurnState.seen_calls until the call fails to run


@dataclass(frozen=True)
class ToolPayload:
    index: int
    call_id: str
    name: str
    args: BaseModel
    ok: bool
    data: Any  # SearchResult, ReadResult, HistoryResult or FollowsResult
    error: str | None = None
    span: Span | None = None  # collect 登记后把返回文本补进这个 span
    key: str = field(default="", compare=False)  # PreparedCall.key, which collect drops when the call failed


@dataclass(frozen=True)
class ToolOutcome:
    index: int
    call_id: str
    name: str
    ok: bool
    gather_text: str  # 返回给取证模型的文本
    error: str | None = None
    reason: str | None = None  # 拒绝的原因：call_limit、unknown_tool、duplicate、invalid_args、read_quota


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    run: Callable[..., SearchResult | ReadResult | HistoryResult | FollowsResult]  # reads only; takes a PreparedCall
    commit: Callable[..., ToolOutcome]  # 登记证据并生成文本
    trace_output: Callable[[Any], dict[str, Any]]  # tool span 的输出


def _run_search(prepared: PreparedCall, *, registry: EvidenceRegistry, state: TurnState) -> SearchResult:
    result = run_search_news(prepared.args)
    if result.weak_match:
        warn("low_relevance")
    return result


def _run_browse(prepared: PreparedCall, *, registry: EvidenceRegistry, state: TurnState) -> SearchResult:
    return run_browse_news(prepared.args)


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="search_news",
        description=prompt_text.text("tools.search_news.description"),
        args_model=SearchNewsArgs,
        run=_run_search,
        commit=commit_search_news,
        trace_output=search_trace_output,
    ),
    ToolSpec(
        name="browse_news",
        description=prompt_text.text("tools.browse_news.description"),
        args_model=BrowseNewsArgs,
        run=_run_browse,
        commit=commit_browse_news,
        trace_output=search_trace_output,
    ),
    ToolSpec(
        name="read_articles",
        description=prompt_text.text("tools.read_articles.description"),
        args_model=ReadArticlesArgs,
        run=run_read_articles,
        commit=commit_read_articles,
        trace_output=read_trace_output,
    ),
    ToolSpec(
        name="read_history",
        description=prompt_text.text("tools.read_history.description"),
        args_model=ReadHistoryArgs,
        run=run_read_history,
        commit=commit_read_history,
        trace_output=history_trace_output,
    ),
    ToolSpec(
        name="check_follows",
        description=prompt_text.text("tools.check_follows.description"),
        args_model=CheckFollowsArgs,
        run=run_check_follows,
        commit=commit_check_follows,
        trace_output=follows_trace_output,
    ),
)
_SPECS = {spec.name: spec for spec in TOOLS}

# Offered to the gather model beside TOOLS, but it runs nothing: the gather node ends the turn with its text.
REPLY_TO_USER = "reply_to_user"


def tool_schemas() -> list[dict[str, Any]]:
    tools = [(spec.name, spec.description, spec.args_model) for spec in TOOLS]
    tools.append((REPLY_TO_USER, prompt_text.text("tools.reply_to_user.description"), ReplyToUserArgs))
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": args_model.model_json_schema(),
            },
        }
        for name, description, args_model in tools
    ]


def reject(index: int, call_id: str, name: str, text: str, reason: str | None = None) -> ToolOutcome:
    return ToolOutcome(index=index, call_id=call_id, name=name, ok=False, gather_text=text, error=text, reason=reason)


def _validation_text(exc: ValidationError) -> str:
    reasons = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error["loc"])
        reasons.append(f"{loc}: {error['msg']}" if loc else error["msg"])
    return "Invalid arguments: " + "; ".join(reasons)


def check_reply(index: int, call: dict) -> str | ToolOutcome:
    """The text of a reply_to_user call, or its rejection when its arguments are invalid."""
    try:
        return ReplyToUserArgs.model_validate(call["args"]).text
    except ValidationError as exc:
        return reject(index, call["id"], call["name"], _validation_text(exc), "invalid_args")


def prepare_call(index: int, call: dict, *, state: TurnState, config: AgentConfig) -> PreparedCall | ToolOutcome:
    name, raw_args, call_id = call["name"], call["args"], call["id"]
    spec = _SPECS.get(name)
    if spec is None:
        return reject(index, call_id, name,
                      f"Unknown tool: {name}. Available tools: {', '.join([*_SPECS, REPLY_TO_USER])}.", "unknown_tool")

    try:
        args = spec.args_model.model_validate(raw_args)
    except ValidationError as exc:
        return reject(index, call_id, name, _validation_text(exc), "invalid_args")

    # Compared after validation, so that spelling out a default value does not make a call new.
    key = name + json.dumps(args.model_dump(mode="json"), sort_keys=True)
    if key in state.seen_calls:
        return reject(index, call_id, name, "Identical to an earlier call; see its result above.", "duplicate")

    dropped: tuple[str, ...] = ()
    if isinstance(args, ReadArticlesArgs):
        remaining = max(config.max_read_articles - state.read_count, 0)
        if remaining == 0:
            return reject(index, call_id, name, "The read limit of this request has been reached.", "read_quota")
        ids = args.ids[:remaining]
        urls = args.urls[:remaining - len(ids)]
        dropped = (*args.ids[len(ids):], *args.urls[len(urls):])
        args = args.model_copy(update={"ids": ids, "urls": urls})
        state.read_count += len(ids) + len(urls)

    # Registered only for a call that runs: a call turned away by the read quota can be made again.
    state.seen_calls.add(key)
    return PreparedCall(index=index, call_id=call_id, name=name, args=args, dropped=dropped, key=key)


def run_call(prepared: PreparedCall, *, registry: EvidenceRegistry, state: TurnState) -> ToolPayload:
    name = prepared.name
    attributes = {"call_id": prepared.call_id, "index": prepared.index}
    with trace_span("tool", name, input=prepared.args.model_dump(mode="json"), attributes=attributes) as span:
        try:
            data = _SPECS[name].run(prepared, registry=registry, state=state)
        except Exception as exc:
            span.fail(exc)
            return ToolPayload(index=prepared.index, call_id=prepared.call_id, name=name, args=prepared.args,
                               ok=False, data=None, error=f"Tool failed: {type(exc).__name__}", span=span,
                               key=prepared.key)
        span.output = _SPECS[name].trace_output(data)
        return ToolPayload(index=prepared.index, call_id=prepared.call_id, name=name, args=prepared.args,
                           ok=True, data=data, span=span, key=prepared.key)


def commit_call(payload: ToolPayload, *, registry: EvidenceRegistry, state: TurnState,
                config: AgentConfig) -> ToolOutcome:
    if payload.name == "read_articles":
        _refund_reads(payload, state)
    if not payload.ok:
        # A call that failed has no result to point to, so the same call may be made again.
        state.seen_calls.discard(payload.key)
        return reject(payload.index, payload.call_id, payload.name, payload.error)
    outcome = _SPECS[payload.name].commit(payload.args, payload.data, registry=registry)
    return replace(outcome, index=payload.index, call_id=payload.call_id)


def _refund_reads(payload: ToolPayload, state: TurnState) -> None:
    """Give back the read quota that prepare_call reserved for targets that were not read."""
    if payload.ok:
        # Targets cut off by the quota (OVER_QUOTA) were never reserved.
        state.read_count -= sum(1 for item in payload.data.items if item.error not in (None, OVER_QUOTA))
    else:
        state.read_count -= len(payload.args.ids) + len(payload.args.urls)


def story_hits(payload: ToolPayload) -> list[StoryHit]:
    """The stories a successful search, browse or follow check returned."""
    if payload.name in ("search_news", "browse_news"):
        return payload.data.hits
    if payload.name == "check_follows":
        return [hit for check in payload.data.checks if check.result for hit in check.result.hits]
    return []
