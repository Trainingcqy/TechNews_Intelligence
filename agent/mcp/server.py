"""The NewsDB MCP server: three news tools and the corpus overview, defined on the MCP SDK's low-level Server."""

from __future__ import annotations

import json
from functools import partial
from typing import Any

import anyio
import mcp_types as types
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError

from ..config import load_config, local_day
from ..evidence import EvidenceRegistry
from ..retrieval.corpus import load_corpus_overview
from ..tools.registry import TOOLS, TurnState, commit_call, prepare_call, reject, run_call
from ..tools.types import ToolOutcome
from ..trace import request_trace
from ..types import Evidence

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


def _evidence_row(evidence: Evidence) -> dict[str, str]:
    article = evidence.article
    return {"eid": evidence.eid, "url": article.url, "title": article.title, "source": article.publisher,
            "published_at": local_day(article.published_at)}


def _run(name: str, arguments: dict[str, Any], registry: EvidenceRegistry) -> tuple[ToolOutcome, str | None]:
    """The outcome of a call with its error code: the reason of a rejection, or the code of a tool that raised."""
    if name not in _TOOLS:
        text = f"Unknown tool: {name}. Available tools: {', '.join(_TOOLS)}."
        return reject(0, "", name, text, "unknown_tool"), "unknown_tool"
    state = TurnState(user_url_keys=set(), allow_any_library_url=True)
    config = load_config()
    prepared = prepare_call(0, {"name": name, "args": arguments, "id": ""}, state=state, config=config)
    if isinstance(prepared, ToolOutcome):
        return prepared, prepared.reason
    payload = run_call(prepared, registry=registry, state=state)
    outcome = commit_call(payload, registry=registry, state=state)
    payload.span.output["text"] = outcome.gather_text
    return outcome, payload.span.error_code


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
        evidence = registry.items()
        trace.output = {
            "caller": {"transport": transport, "token_id": token_id},
            "evidence": [{"eid": item.eid, "level": item.level, "article_id": item.article.article_id,
                          "story_id": item.article.story_id} for item in evidence],
        }
        trace.finish(status="ok" if outcome.ok else "error", error_code=error_code,
                     error_message=None if outcome.ok else outcome.gather_text)
    return {
        "status": "ok" if outcome.ok else "error",
        "text": outcome.gather_text,
        "evidence": [_evidence_row(item) for item in evidence],
    }


def build_newsdb_server() -> Server:
    tools = [types.Tool(name=spec.name, description=spec.description, input_schema=spec.args_model.model_json_schema())
             for spec in _TOOLS.values()]
    limiter = anyio.CapacityLimiter(_MAX_CONCURRENT_CALLS)

    async def on_list_tools(ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
                            ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        # The request is Starlette's on Streamable HTTP and None on stdio.
        if ctx.request is None:
            transport, token_id = "stdio", None
        else:
            transport, token_id = "http", getattr(ctx.request.state, TOKEN_ID_STATE_KEY, None)
        result = await anyio.to_thread.run_sync(
            partial(call_tool, params.name, params.arguments or {}, transport=transport, token_id=token_id),
            limiter=limiter)
        return types.CallToolResult(content=[types.TextContent(text=result["text"])], structured_content=result,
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
