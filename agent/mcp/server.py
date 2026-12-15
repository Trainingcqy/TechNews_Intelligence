"""The NewsDB MCP server: three news tools and the corpus overview, defined on the MCP SDK's low-level Server."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from functools import partial
from typing import Any

import anyio
import mcp_types as types
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError

from common import prompt_text

from ..config import load_config
from ..evidence import EvidenceRegistry
from ..retrieval.corpus import format_collection_start, load_collection_start, load_corpus_overview
from ..tools.registry import TOOLS, ToolSpec, TurnState, commit_call, prepare_call, reject, run_call
from ..tools.types import ToolOutcome
from ..trace import request_trace

# check_follows and read_history read the follows and the past answers of a signed-in user, which an MCP client does
# not have.
_TOOLS = {spec.name: spec for spec in TOOLS if spec.name not in ("check_follows", "read_history")}
_CORPUS = types.Resource(
    uri="news://corpus",
    name="News database overview",
    description="Corpus overview: article count, date range, publisher roles, main publishers, topic and kind vocabularies (read-only snapshot).",
    mime_type="text/plain",
)
TOKEN_ID_STATE_KEY = "mcp_token_id"
# Tool calls block on the database and HTTP. The connection pool raises instead of waiting when it is exhausted, so MCP
# calls queue beyond this many to leave connections for chat turns.
_MAX_CONCURRENT_CALLS = 8
LINKS_HEADING = "Links:"
IDS_NOT_ACCEPTED = "ids_not_accepted"
READ_FAILED = "read_failed"


def _tool(spec: ToolSpec, collection_start: date | None) -> types.Tool:
    """The tool as an MCP client sees it: the client reads reports by link, since evidence ids end with each call."""
    schema = spec.args_model.model_json_schema()
    properties = schema["properties"]
    if spec.name == "read_articles":
        description = prompt_text.text("mcp.read_articles.description")
        del properties["ids"]
        properties["urls"]["description"] = prompt_text.text("mcp.read_articles.urls")
        schema["required"] = ["urls"]
    else:
        parts = [spec.description, prompt_text.text("mcp.links"), prompt_text.text("mcp.scope")]
        if collection_start is not None:
            parts.append(format_collection_start(collection_start))
        description = " ".join(parts)
        properties["topic"]["description"] = prompt_text.text(f"mcp.{spec.name}.topic")
    return types.Tool(name=spec.name, description=description, input_schema=schema)


def _with_links(text: str, registry: EvidenceRegistry) -> str:
    links = [f"[{evidence.eid}] {evidence.article.url}" for evidence in registry.items()]
    return "\n\n".join([text, "\n".join([LINKS_HEADING, *links])]) if links else text


def _run(name: str, arguments: dict[str, Any], registry: EvidenceRegistry) -> tuple[ToolOutcome, str | None]:
    """The outcome of a call with its error code: the reason of a rejection, or the code of a tool that failed."""
    if name not in _TOOLS:
        text = f"Unknown tool: {name}. Available tools: {', '.join(_TOOLS)}."
        return reject(0, "", name, text, "unknown_tool"), "unknown_tool"
    if name == "read_articles" and arguments.get("ids"):
        text = prompt_text.text("mcp.read_articles.ids_rejected")
        return reject(0, "", name, text, IDS_NOT_ACCEPTED), IDS_NOT_ACCEPTED
    state = TurnState(user_url_keys=set(), allow_any_library_url=True)
    config = load_config()
    prepared = prepare_call(0, {"name": name, "args": arguments, "id": ""}, state=state, config=config)
    if isinstance(prepared, ToolOutcome):
        return prepared, prepared.reason
    payload = run_call(prepared, registry=registry, state=state)
    outcome = commit_call(payload, registry=registry, state=state)
    text = _with_links(outcome.gather_text, registry)
    payload.span.output["text"] = text
    # A tool that ran but read none of its targets has no code of its own.
    error_code = payload.span.error_code or (None if outcome.ok else READ_FAILED)
    return replace(outcome, gather_text=text), error_code


def call_tool(name: str, arguments: dict[str, Any], *, transport: str = "stdio",
              token_id: int | None = None) -> dict[str, Any]:
    """Run one MCP tool call inside its own request trace; every transport calls tools through here."""
    question = f"{name} {json.dumps(arguments, ensure_ascii=False, separators=(',', ':'))}"
    with request_trace(question=question, channel="mcp") as trace:
        # Each call has its own registry: evidence ids are only valid inside one call's return value.
        registry = EvidenceRegistry()
        try:
            outcome, error_code = _run(name, arguments, registry)
        except Exception as exc:
            # As in run_turn, the record ends as an error instead of staying running.
            trace.fail(exc)
            outcome = reject(0, "", name, f"Tool failed: {type(exc).__name__}")
            error_code = f"runtime_{type(exc).__name__.lower()}"
        trace.output = {
            "caller": {"transport": transport, "token_id": token_id},
            "evidence": [{"eid": item.eid, "level": item.level, "article_id": item.article.article_id,
                          "story_id": item.article.story_id} for item in registry.items()],
        }
        trace.finish(status="ok" if outcome.ok else "error", error_code=error_code,
                     error_message=None if outcome.ok else outcome.gather_text)
    return {"status": "ok" if outcome.ok else "error", "text": outcome.gather_text}


def build_newsdb_server() -> Server:
    limiter = anyio.CapacityLimiter(_MAX_CONCURRENT_CALLS)

    async def on_list_tools(ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
                            ) -> types.ListToolsResult:
        collection_start = await anyio.to_thread.run_sync(load_collection_start, limiter=limiter)
        return types.ListToolsResult(tools=[_tool(spec, collection_start) for spec in _TOOLS.values()])

    async def on_call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        # The request is Starlette's on Streamable HTTP and None on stdio.
        if ctx.request is None:
            transport, token_id = "stdio", None
        else:
            transport, token_id = "http", getattr(ctx.request.state, TOKEN_ID_STATE_KEY, None)
        result = await anyio.to_thread.run_sync(
            partial(call_tool, params.name, params.arguments or {}, transport=transport, token_id=token_id),
            limiter=limiter)
        return types.CallToolResult(content=[types.TextContent(text=result["text"])],
                                    is_error=result["status"] == "error")

    async def on_list_resources(ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
                                ) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=[_CORPUS])

    async def on_read_resource(ctx: ServerRequestContext, params: types.ReadResourceRequestParams
                               ) -> types.ReadResourceResult:
        if params.uri != _CORPUS.uri:
            raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown resource: {params.uri}",
                           data={"uri": params.uri})
        text = await anyio.to_thread.run_sync(load_corpus_overview, limiter=limiter)
        return types.ReadResourceResult(
            contents=[types.TextResourceContents(uri=_CORPUS.uri, mime_type=_CORPUS.mime_type, text=text)])

    return Server("newsdb", version="0.1.0", on_list_tools=on_list_tools, on_call_tool=on_call_tool,
                  on_list_resources=on_list_resources, on_read_resource=on_read_resource)
