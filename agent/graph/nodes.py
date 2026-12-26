"""Nodes of the turn graph: the gathering loop, routing, synthesis and finalization."""

from __future__ import annotations

from datetime import date, datetime

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END
from langgraph.types import Send

from agent import progress, prompts
from agent.citations import (
    ERROR_TEXT,
    NO_FOLLOWS_TEXT,
    NOT_FOUND_TEXT,
    clean_direct_reply,
    finalize_answer,
    no_new_reports_text,
    reply_language,
)
from agent.config import user_zone
from agent.context import build_context
from agent.evidence import EvidenceRegistry, counted
from agent.llm import call_text, call_with_tools, coerce_to_text
from agent.retrieval.corpus import load_corpus_overview
from agent.tools.follows import FollowCheck, searched_since
from agent.tools.registry import (
    REPLY_TO_USER,
    ToolPayload,
    check_reply,
    commit_call,
    prepare_call,
    reject,
    run_call,
    tool_schemas,
)
from agent.tools.types import PreparedCall, ToolOutcome
from agent.trace import start_span, trace_span, warn, within
from agent.types import Answer
from common import prompt_text
from common.urls import extract_urls, url_key

from .state import TurnRuntime

CALL_LIMIT_TEXT = "This step exceeded its call limit; this call was not run."
UNPARSED_ARGS = "unparsed_arguments"
UNPARSED_ARGS_TEXT = "Invalid arguments: the arguments are not valid JSON."
# The gather model writes this word alone to hand the turn over to synthesis.
DONE = "DONE"


def _runtime(config) -> TurnRuntime:
    return config["configurable"]["runtime"]


def prepare(state, config) -> dict:
    runtime = _runtime(config)
    question = state["question"]
    with trace_span("context") as span:
        context = build_context(state["history"], runtime.registry, runtime.config)
        runtime.tool_state.user_url_keys = context.user_url_keys | {url_key(url) for url in extract_urls(question)}
        omitted_turns = context.history_turns - context.turns_used
        system = prompts.render_gather_system(runtime.now, load_corpus_overview(), omitted_turns, context.turns_used,
                                              runtime.channel)
        history_eids = [evidence.eid for evidence in runtime.registry.items()]
        for eid in history_eids:
            runtime.provenance[eid] = {"registered": "history", "upgraded": []}
        span.output = {
            "now": runtime.now.isoformat(),
            "timezone": getattr(runtime.now.tzinfo, "key", None),
            "history_turns": context.history_turns,
            "turns_used": context.turns_used,
            "history_evidence": history_eids,
            "user_urls": len(runtime.tool_state.user_url_keys),
        }
    runtime.emit(progress.UNDERSTANDING)
    return {
        "context_messages": context.messages,
        "messages": [SystemMessage(system), *context.messages, HumanMessage(prompts.render_gather_user(question))],
        "step": 0,
    }


def gather(state, config) -> dict:
    runtime = _runtime(config)
    runtime.check_stop()
    if state["step"] >= runtime.config.max_steps:
        warn("step_budget_exhausted")
        return {"pending": [], "rejected": []}
    if state["step"]:
        runtime.emit(progress.analyzing(runtime.found_text))
    reply, step_state = _ask_gather_model(runtime, state)
    text = coerce_to_text(reply.content)
    if not reply.tool_calls:
        return _end_with_text(runtime, reply.tool_calls, text, direct_text=text)
    reply_check_by_index = {index: check_reply(index, call) for index, call in enumerate(reply.tool_calls)
                            if call["name"] == REPLY_TO_USER}
    # Handing over yields at worst a grounded answer or a fixed reply; a reply would send any text to the user.
    if _is_done_beside_reply(text, reply_check_by_index):
        return _end_with_text(runtime, reply.tool_calls, text, direct_text=DONE)
    reply_index = next((index for index, check in reply_check_by_index.items() if isinstance(check, str)), None)
    if reply_index is not None:
        return _end_with_reply(runtime, reply.tool_calls, reply_index, reply_check_by_index[reply_index])
    return {**step_state, **_queue_calls(runtime, reply.tool_calls, reply_check_by_index), "tools_called": True}


def _ask_gather_model(runtime: TurnRuntime, state) -> tuple[AIMessage, dict]:
    """The gather model's reply in a new step, and the state the step leaves: its messages, ending with the reply, its
    index, and whether text has been returned to the model in this turn. Returned text ends its own step, and the
    model is asked again in the next one."""
    messages = state["messages"]
    step_index = state["step"]
    text_returned = bool(state.get("text_returned"))
    reply = _open_step_and_ask(runtime, messages, step_index)
    if _is_text_to_return(state, reply, runtime.config.max_steps):
        runtime.step_span.warn("text_returned")
        _finish_step(runtime, {"calls": [], "returned": coerce_to_text(reply.content)})
        messages = [*messages, reply, HumanMessage(prompt_text.text("gather.text_returned"))]
        step_index += 1
        text_returned = True
        runtime.check_stop()
        reply = _open_step_and_ask(runtime, messages, step_index)
    return reply, {"messages": [*messages, reply], "step": step_index, "text_returned": text_returned}


def _is_text_to_return(state, reply: AIMessage, max_steps: int) -> bool:
    """Whether the reply goes back to the gather model with a note: after a tool call, text reaches the user only
    through reply_to_user. Only text other than DONE with no call beside it goes back, once per turn and never from
    the last step."""
    tools_called = bool(state.get("tools_called"))
    is_text_only = not reply.tool_calls and coerce_to_text(reply.content).strip() != DONE
    text_returned = bool(state.get("text_returned"))
    is_last_step = state["step"] + 1 >= max_steps
    return tools_called and is_text_only and not text_returned and not is_last_step


def _open_step_and_ask(runtime: TurnRuntime, messages: list[BaseMessage], step_index: int) -> AIMessage:
    # The step stays open until collect has registered this step's evidence.
    runtime.step_span = start_span("step", attributes={"step": step_index + 1})
    with within(runtime.step_span):
        reply = call_with_tools(runtime.models[0], messages, tool_schemas())
    if not reply.invalid_tool_calls:
        return reply
    # A call whose arguments are not JSON is left out of tool_calls, yet the client sends it back, and the provider
    # refuses a request in which a call has no tool message. As a call that holds its argument text, it is rejected.
    unparsed = [{"type": "tool_call", "id": call["id"], "name": call["name"], "args": {UNPARSED_ARGS: call["args"]}}
                for call in reply.invalid_tool_calls]
    return reply.model_copy(update={"tool_calls": [*reply.tool_calls, *unparsed], "invalid_tool_calls": []})


def _is_done_beside_reply(text: str, reply_check_by_index: dict[int, str | ToolOutcome]) -> bool:
    """Whether DONE was written beside a reply_to_user call or as its text, which is handled as DONE."""
    reply_texts = [check for check in reply_check_by_index.values() if isinstance(check, str)]
    return bool(reply_check_by_index) and any(written.strip() == DONE for written in [text, *reply_texts])


def _end_with_text(runtime: TurnRuntime, calls: list[dict], text: str, *, direct_text: str) -> dict:
    """End gathering with direct_text for route, a reply to the user or DONE; the calls beside it are dropped."""
    _finish_step(runtime, {"calls": [_call_record(index, call, "dropped") for index, call in enumerate(calls)],
                           "reply": text})
    return {"direct_text": direct_text, "pending": [], "rejected": []}


def _end_with_reply(runtime: TurnRuntime, calls: list[dict], reply_index: int, reply_text: str) -> dict:
    """End gathering with the text of a reply_to_user call as the answer; the other calls are skipped."""
    _finish_step(runtime, {"calls": [_call_record(index, call, "reply" if index == reply_index else "skipped")
                                     for index, call in enumerate(calls)], "reply": reply_text})
    return {"reply_text": reply_text, "pending": [], "rejected": []}


def _queue_calls(runtime: TurnRuntime, calls: list[dict], reply_check_by_index: dict[int, str | ToolOutcome]) -> dict:
    """Prepare the step's calls for run_tool, rejecting those over the call limit or invalid; the step stays open until
    collect."""
    results = [_prepare_step_call(runtime, index, call, reply_check_by_index) for index, call in enumerate(calls)]
    pending = [result for result in results if isinstance(result, PreparedCall)]
    rejected = [result for result in results if not isinstance(result, PreparedCall)]
    if pending:
        runtime.emit(progress.step(pending, runtime.registry, runtime.now.date()))
    rejected_by_index = {outcome.index: outcome for outcome in rejected}
    runtime.step_span.output = {"calls": [_call_record(index, call, "executed", rejected_by_index.get(index))
                                          for index, call in enumerate(calls)]}
    if rejected:
        runtime.step_span.warn("calls_rejected")
    return {"pending": pending, "rejected": rejected}


def _prepare_step_call(runtime: TurnRuntime, index: int, call: dict,
                       reply_check_by_index: dict[int, str | ToolOutcome]) -> PreparedCall | ToolOutcome:
    if index >= runtime.config.max_calls_per_step:
        return reject(index, call["id"], call["name"], CALL_LIMIT_TEXT, "call_limit")
    if UNPARSED_ARGS in call["args"]:
        return reject(index, call["id"], call["name"], UNPARSED_ARGS_TEXT, "invalid_args")
    # A reply_to_user call left here is invalid, and check_reply has rejected it.
    return reply_check_by_index.get(index) or prepare_call(index, call, state=runtime.tool_state, config=runtime.config)


def _finish_step(runtime: TurnRuntime, output: dict) -> None:
    runtime.step_span.output = output
    runtime.step_span.finish()
    runtime.step_span = None


def after_gather(state) -> list[Send] | str:
    if state["pending"]:
        return [Send("run_tool", {"step": state["step"], "call": call}) for call in state["pending"]]
    return "collect" if state["rejected"] else "route"


def run_tool(arg: dict, config) -> dict:
    runtime = _runtime(config)
    call = arg["call"]
    with within(runtime.step_span):
        payload = run_call(call, registry=runtime.registry, state=runtime.tool_state)
    return {"payloads": {(arg["step"], call.index): payload}}


def collect(state, config) -> dict:
    runtime = _runtime(config)
    step_index = state["step"]
    step_payloads = [payload for (payload_step, _), payload in state.get("payloads", {}).items()
                     if payload_step == step_index]
    results = sorted([*step_payloads, *state["rejected"]], key=lambda result: result.index)
    with within(runtime.step_span):
        outcomes = [_commit_payload(runtime, result, step_index) if isinstance(result, ToolPayload) else result
                    for result in results]
    messages = [*state["messages"],
                *(ToolMessage(outcome.gather_text, tool_call_id=outcome.call_id) for outcome in outcomes)]
    runtime.found_text = progress.found(step_payloads)
    steps_left = runtime.config.max_steps - (step_index + 1)
    if steps_left > 0:
        # The budget follows the step's last result, which the tool span records as the model saw it.
        text = f"{messages[-1].content}\n\n{_budget_note(runtime, step_index + 1, steps_left)}"
        messages[-1] = ToolMessage(text, tool_call_id=messages[-1].tool_call_id)
        last_result = results[-1]
        if isinstance(last_result, ToolPayload) and last_result.span is not None:
            last_result.span.output["text"] = text
    if runtime.step_span is not None:
        runtime.step_span.finish()
        runtime.step_span = None
    return {"messages": messages, "step": step_index + 1, "pending": [], "rejected": []}


def _commit_payload(runtime: TurnRuntime, payload: ToolPayload, step_index: int) -> ToolOutcome:
    """Register the evidence of an executed call, and note the call for the trace, the follows and the process."""
    runtime.tool_names.append(payload.name)
    _record_followed(runtime, payload)
    levels_before = _levels(runtime.registry)
    outcome = commit_call(payload, registry=runtime.registry, state=runtime.tool_state)
    _note_registration(runtime, levels_before, step_index + 1, payload.index)
    runtime.process_items.extend((payload.name, item)
                                 for item in progress.process_items(payload, runtime.now.date(), runtime.read_ids))
    if payload.span is not None:
        payload.span.output["text"] = outcome.gather_text
    return outcome


def after_collect(state, config) -> str:
    calls = next(message for message in reversed(state["messages"]) if isinstance(message, AIMessage)).tool_calls
    # Asked again, the gather model would write its own reply in place of route's fixed one.
    if all(call["name"] == "check_follows" for call in calls) and _follows_reply(state, _runtime(config).registry)[0]:
        return "route"
    return "gather"


def route(state, config) -> dict:
    runtime = _runtime(config)
    tools_called = bool(state.get("tools_called"))
    citable_count = len(runtime.registry.citable_ids())
    is_done_before_tools = not tools_called and state.get("direct_text", "").strip() == DONE
    # DONE before any tool call reworks an earlier answer from the evidence the thread context registered.
    if is_done_before_tools and citable_count:
        runtime.route = {"decision": "synthesize", "tools_called": False, "citable": citable_count}
        return {}
    if "reply_text" in state or not tools_called:
        return _route_direct(runtime, state, tools_called, citable_count, is_done_before_tools)
    return _route_after_tools(runtime, state, citable_count)


def _route_direct(runtime: TurnRuntime, state, tools_called: bool, citable_count: int,
                  is_done_before_tools: bool) -> dict:
    """The answer is the text of reply_to_user or the model's text; DONE with nothing to rework gets the greeting,
    which clean_direct_reply puts in place of an empty text."""
    via = "reply_to_user" if "reply_text" in state else "text"
    runtime.route = {"decision": "direct", "via": via, "tools_called": tools_called, "citable": citable_count}
    text = "" if is_done_before_tools else state.get("reply_text", state.get("direct_text", ""))
    return {"answer": Answer(status="direct", text=clean_direct_reply(text, state["question"]))}


def _route_after_tools(runtime: TurnRuntime, state, citable_count: int) -> dict:
    """Synthesis when there is citable evidence and no fixed reply to a follow check applies; otherwise not_found."""
    follows_reply, follow_checks = _follows_reply(state, runtime.registry)
    decision = "synthesize" if citable_count and not follows_reply else "not_found"
    runtime.route = {"decision": decision, "tools_called": True, "citable": citable_count}
    if follows_reply:
        runtime.route["reply"] = follows_reply
    if decision == "synthesize":
        return {}
    if not follows_reply and _retrieval_failed(state):
        # Nothing was looked up, so the reply does not say what the news database holds.
        runtime.route["decision"] = "failed"
        return {"answer": Answer(status="error", text=ERROR_TEXT[reply_language(state["question"])],
                                 error_code="retrieval_failed")}
    text = _render_not_found(follows_reply, follow_checks, reply_language(state["question"]),
                             prompts.follow_entrance(runtime.channel))
    return {"answer": Answer(status="not_found", text=text)}


def _retrieval_failed(state) -> bool:
    """Whether every call of the turn was rejected or failed."""
    payloads = [payload for payload in state.get("payloads", {}).values() if payload.name != "read_history"]
    return not state.get("payloads") or (bool(payloads) and all(_is_failed(payload) for payload in payloads))


def _is_failed(payload: ToolPayload) -> bool:
    """Whether a call ended without a result: it raised, or every search of a follow check failed."""
    checks = payload.data.checks if payload.ok and payload.name == "check_follows" else []
    return not payload.ok or (bool(checks) and all(check.error is not None for check in checks))


def _render_not_found(follows_reply: str | None, follow_checks: list[FollowCheck], language: str,
                      entrance: str) -> str:
    if follows_reply == "no_follows":
        return NO_FOLLOWS_TEXT[language][entrance]
    if follows_reply == "no_new_reports":
        return no_new_reports_text(language, [
            (check.follow.query, _local_date(searched_since(check)), check.days) for check in follow_checks])
    return NOT_FOUND_TEXT[language]


def _local_date(moment: datetime | None) -> date | None:
    return moment.astimezone(user_zone()).date() if moment else None


def _follows_reply(state, registry: EvidenceRegistry) -> tuple[str | None, list[FollowCheck]]:
    """The fixed reply to this turn's follow check, no_follows or no_new_reports, with its checks, else None."""
    if any(not registry.get(eid).history for eid in registry.citable_ids()):
        return None, []
    checks = next((payload.data.checks for payload in state.get("payloads", {}).values()
                   if payload.name == "check_follows" and payload.ok), None)
    if checks == []:
        return "no_follows", checks
    if checks and all(check.error is None for check in checks):
        # A story found by a follow would be citable evidence of this turn, so each follow found none.
        return "no_new_reports", checks
    return None, []


def after_route(state) -> str:
    return END if "answer" in state else "synthesize"


def synthesize(state, config) -> dict:
    runtime = _runtime(config)
    runtime.check_stop()
    registry = runtime.registry
    user_message, runtime.left_out = prompts.render_final_user(
        state["question"], registry, runtime.config.synthesis_evidence_chars, runtime.now)
    if runtime.left_out:
        warn("evidence_truncated")
    # A read whose body is left out keeps its entry; every other left-out item is not in the brief.
    report_count = len(registry.citable_ids()) - sum(registry.get(eid).level != "fulltext" for eid in runtime.left_out)
    runtime.emit(progress.writing(report_count))
    messages = [SystemMessage(prompts.FINAL_SYSTEM_PROMPT), *state["context_messages"], HumanMessage(user_message)]
    return {"raw_answer": call_text(runtime.models[1], messages)}


def finalize(state, config) -> dict:
    runtime = _runtime(config)
    answer, check = finalize_answer(state["raw_answer"], runtime.registry, state["question"])
    runtime.citation_check = check
    if check.removed_any:
        warn("citations_removed")
    return {"answer": answer}


def _budget_note(runtime: TurnRuntime, step_number: int, steps_left: int) -> str:
    agent_config = runtime.config
    reads_left = max(agent_config.max_read_articles - runtime.tool_state.read_count, 0)
    note = prompt_text.render("gather.budget", step=str(step_number), max_steps=str(agent_config.max_steps),
                              steps_left=counted(steps_left, "step", "steps"),
                              max_calls=str(agent_config.max_calls_per_step),
                              reads_left=counted(reads_left, "read", "reads"))
    return f"{note} {prompt_text.text('gather.last_step')}" if steps_left == 1 else note


def _call_record(index: int, call: dict, disposition: str, rejected: ToolOutcome | None = None) -> dict:
    record = {"index": index, "call_id": call["id"], "name": call["name"], "args": call["args"]}
    if rejected is None:
        return {**record, "disposition": disposition}
    return {**record, "disposition": "rejected", "reason": rejected.reason, "text": rejected.gather_text}


def _levels(registry: EvidenceRegistry) -> dict[str, str]:
    return {evidence.eid: evidence.level for evidence in registry.items()}


def _note_registration(runtime: TurnRuntime, levels_before: dict[str, str], step_number: int, index: int) -> None:
    where = {"step": step_number, "call": index}
    for eid, level in _levels(runtime.registry).items():
        if eid not in levels_before:
            runtime.provenance[eid] = {"registered": where, "upgraded": []}
        elif level != levels_before[eid]:
            runtime.provenance[eid]["upgraded"].append({**where, "level": level})


def _record_followed(runtime: TurnRuntime, payload: ToolPayload) -> None:
    # Only check_follows checks a follow, so a search for the same words does not count.
    if not (payload.ok and payload.name == "check_follows"):
        return
    for check in payload.data.checks:
        if check.error is None and check.follow.query not in runtime.followed_queries:
            runtime.followed_queries.append(check.follow.query)
