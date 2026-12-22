"""Tool definitions and the prepare / run / commit stages of one tool call."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from agent.config import AgentConfig
from agent.evidence import EvidenceRegistry
from agent.retrieval.search import SearchResult
from agent.trace import Span, trace_span, warn
from agent.types import StoryHit
from common import prompt_text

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
from .types import (
    BrowseNewsArgs,
    CheckFollowsArgs,
    PreparedCall,
    ReadArticlesArgs,
    ReadHistoryArgs,
    ReplyToUserArgs,
    SearchNewsArgs,
    ToolOutcome,
)


@dataclass
class TurnState:
    user_url_keys: set[str]  # 当前问题和历史用户消息中出现过的地址，已经过 url_key
    read_count: int = 0
    seen_calls: set[str] = field(default_factory=set)
    allow_any_library_url: bool = False  # True only at the MCP entry
    user_key: str | None = None  # whose follows check_follows reads
    history_reader: Callable[[], list[dict]] | None = None  # the user's past messages; only the web channel has them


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
    key: str = field(default="", compare=False)  # PreparedCall.key, which commit_call drops when the call failed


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
    if result.is_weak_match:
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
_SPEC_BY_NAME = {spec.name: spec for spec in TOOLS}
SEARCH_TOOLS = ("search_news", "browse_news")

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
    spec = _SPEC_BY_NAME.get(name)
    if spec is None:
        available = ", ".join([*_SPEC_BY_NAME, REPLY_TO_USER])
        return reject(index, call_id, name, f"Unknown tool: {name}. Available tools: {available}.", "unknown_tool")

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
        # A url given twice is read once, so it is reserved once.
        unique_urls = list(dict.fromkeys(args.urls))
        urls = unique_urls[:remaining - len(ids)]
        dropped = (*args.ids[len(ids):], *unique_urls[len(urls):])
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
            data = _SPEC_BY_NAME[name].run(prepared, registry=registry, state=state)
        except Exception as exc:
            span.fail(exc)
            return ToolPayload(index=prepared.index, call_id=prepared.call_id, name=name, args=prepared.args,
                               ok=False, data=None, error=f"Tool failed: {type(exc).__name__}", span=span,
                               key=prepared.key)
        span.output = _SPEC_BY_NAME[name].trace_output(data)
        return ToolPayload(index=prepared.index, call_id=prepared.call_id, name=name, args=prepared.args,
                           ok=True, data=data, span=span, key=prepared.key)


def commit_call(payload: ToolPayload, *, registry: EvidenceRegistry, state: TurnState) -> ToolOutcome:
    if payload.name == "read_articles":
        _refund_reads(payload, state)
    if payload.ok:
        outcome = _SPEC_BY_NAME[payload.name].commit(payload.args, payload.data, registry=registry)
        outcome = replace(outcome, index=payload.index, call_id=payload.call_id)
    else:
        outcome = reject(payload.index, payload.call_id, payload.name, payload.error)
    if not outcome.ok:
        # A call that failed has no result to point to, so the same call may be made again. That includes a
        # call that ran and whose every part failed, as a follow check does when all its searches fail.
        state.seen_calls.discard(payload.key)
    return outcome


def _refund_reads(payload: ToolPayload, state: TurnState) -> None:
    """Give back the read quota that prepare_call reserved for targets that were not read."""
    if payload.ok:
        # Targets cut off by the quota (OVER_QUOTA) were never reserved.
        state.read_count -= sum(1 for item in payload.data.items if item.error not in (None, OVER_QUOTA))
    else:
        state.read_count -= len(payload.args.ids) + len(payload.args.urls)


def story_hits(payload: ToolPayload) -> list[StoryHit]:
    """The stories a successful search, browse or follow check returned."""
    if payload.name in SEARCH_TOOLS:
        return payload.data.hits
    if payload.name == "check_follows":
        return [hit for check in payload.data.checks if check.result for hit in check.result.hits]
    return []
