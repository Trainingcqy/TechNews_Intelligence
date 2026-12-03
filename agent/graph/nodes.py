"""Nodes of the turn graph: the gathering loop, routing, synthesis and finalization."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END
from langgraph.types import Send

from agent import progress, prompts
from agent.citations import (
    NO_FOLLOWS_TEXT,
    NOT_FOUND_TEXT,
    clean_direct_reply,
    contains_cjk,
    finalize_answer,
    no_new_reports_text,
)
from agent.config import user_zone
from agent.context import build_context
from agent.evidence import EvidenceRegistry, counted
from agent.llm import call_text, call_with_tools, coerce_to_text
from agent.retrieval.corpus import corpus_info
from agent.tools.follows import FollowCheck
from agent.tools.registry import (
    REPLY_TO_USER,
    PreparedCall,
    ToolOutcome,
    ToolPayload,
    check_reply,
    commit_call,
    prepare_call,
    reject,
    run_call,
    tool_schemas,
)
from agent.trace import start_span, trace_span, warn, within
from agent.types import Answer
from common import prompt_text
from common.urls import extract_urls, url_key

from .state import TurnRuntime

CALL_LIMIT_TEXT = "This step exceeded its call limit; this call was not run."


def _runtime(config) -> TurnRuntime:
    return config["configurable"]["runtime"]


def prepare(state, config) -> dict:
    runtime = _runtime(config)
    question = state["question"]
    with trace_span("context") as span:
        context = build_context(state["history"], runtime.registry, runtime.config)
        runtime.tool_state.user_urls = context.user_urls | {url_key(url) for url in extract_urls(question)}
        omitted = context.history_turns - context.turns_used
        system = prompts.render_gather_system(runtime.now, corpus_info(), omitted, context.turns_used,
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
            "user_urls": len(runtime.tool_state.user_urls),
        }
    runtime.emit(progress.UNDERSTANDING)
    return {
        "context_messages": context.messages,
        "messages": [SystemMessage(system), *context.messages, HumanMessage(question)],
        "step": 0,
    }


def gather(state, config) -> dict:
    runtime = _runtime(config)
    runtime.check_stop()
    limits = runtime.config
    if state["step"] >= limits.max_steps:
        warn("step_budget_exhausted")
        return {"pending": [], "rejected": []}
    if state["step"]:
        runtime.emit(progress.analyzing(runtime.found))
    messages, number, returned = state["messages"], state["step"], bool(state.get("text_returned"))
    # The step stays open until collect has registered this step's evidence.
    step = runtime.step_span = start_span("step", attributes={"step": number + 1})
    with within(step):
        reply = call_with_tools(runtime.models[0], messages, tool_schemas())
    text = coerce_to_text(reply.content)
    if (state.get("tools_called") and not reply.tool_calls and text.strip() != "DONE"
            and not returned and number + 1 < limits.max_steps):
        step.output = {"calls": [], "returned": text}
        step.warn("text_returned")
        step.finish()
        messages = [*messages, reply, HumanMessage(prompt_text.text("gather.text_returned"))]
        number, returned = number + 1, True
        runtime.check_stop()
        step = runtime.step_span = start_span("step", attributes={"step": number + 1})
        with within(step):
            reply = call_with_tools(runtime.models[0], messages, tool_schemas())
        text = coerce_to_text(reply.content)
    checked = {index: check_reply(index, call) for index, call in enumerate(reply.tool_calls)
               if call["name"] == REPLY_TO_USER}
    done = text.strip() == "DONE" or any(isinstance(result, str) and result.strip() == "DONE"
                                         for result in checked.values())
    # Handing over yields at worst a grounded answer or a fixed reply; a reply would send any text to the user.
    if not reply.tool_calls or (done and checked):
        step.output = {"calls": [_call_record(index, call, None, "dropped")
                                 for index, call in enumerate(reply.tool_calls)], "reply": text}
        step.finish()
        runtime.step_span = None
        return {"direct_text": "DONE" if checked else text, "pending": [], "rejected": []}

    chosen = next((index for index, result in checked.items() if isinstance(result, str)), None)
    if chosen is not None:
        step.output = {"calls": [_call_record(index, call, None, "reply" if index == chosen else "skipped")
                                 for index, call in enumerate(reply.tool_calls)],
                       "reply": checked[chosen]}
        step.finish()
        runtime.step_span = None
        return {"reply_text": checked[chosen], "pending": [], "rejected": []}

    pending: list[PreparedCall] = []
    rejected: list[ToolOutcome] = []
    for index, call in enumerate(reply.tool_calls):
        if index >= limits.max_calls_per_step:
            rejected.append(reject(index, call["id"], call["name"], CALL_LIMIT_TEXT, "call_limit"))
            continue
        prepared = checked.get(index) or prepare_call(index, call, state=runtime.tool_state, config=limits)
        if isinstance(prepared, PreparedCall):
            pending.append(prepared)
        else:
            rejected.append(prepared)
    if pending:
        runtime.emit(progress.step(pending, runtime.registry, runtime.now.date()))
    rejected_by_index = {outcome.index: outcome for outcome in rejected}
    step.output = {"calls": [_call_record(index, call, rejected_by_index.get(index))
                             for index, call in enumerate(reply.tool_calls)]}
    if rejected:
        step.warn("calls_rejected")
    return {"messages": [*messages, reply], "step": number, "text_returned": returned, "pending": pending,
            "rejected": rejected, "tools_called": True}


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
    step = state["step"]
    current = [payload for (payload_step, _), payload in state.get("payloads", {}).items() if payload_step == step]
    messages = list(state["messages"])
    with within(runtime.step_span):
        for item in sorted([*current, *state["rejected"]], key=lambda item: item.index):
            span = None
            if isinstance(item, ToolPayload):
                runtime.tool_names.append(item.name)
                _record_followed(runtime, item)
                before = _levels(runtime.registry)
                outcome = commit_call(item, registry=runtime.registry, state=runtime.tool_state,
                                      config=runtime.config)
                _note_registration(runtime, before, step + 1, item.index)
                runtime.process.extend((item.name, entry)
                                       for entry in progress.record(item, runtime.now.date(), runtime.read_ids))
                span = item.span
                if span is not None:
                    span.output["text"] = outcome.gather_text
                item = outcome
            messages.append(ToolMessage(item.gather_text, tool_call_id=item.call_id))
    runtime.found = progress.found(current)
    left = runtime.config.max_steps - (step + 1)
    if left > 0:
        # The budget follows the step's last result, which the tool span records as the model saw it.
        text = f"{messages[-1].content}\n\n{_budget_note(runtime, step + 1, left)}"
        messages[-1] = ToolMessage(text, tool_call_id=messages[-1].tool_call_id)
        if span is not None:
            span.output["text"] = text
    if runtime.step_span is not None:
        runtime.step_span.finish()
        runtime.step_span = None
    return {"messages": messages, "step": step + 1, "pending": [], "rejected": []}


def after_collect(state, config) -> str:
    calls = next(message for message in reversed(state["messages"]) if isinstance(message, AIMessage)).tool_calls
    # Asked again, the gather model would write its own reply in place of route's fixed one.
    if all(call["name"] == "check_follows" for call in calls) and _follows_reply(state, _runtime(config).registry)[0]:
        return "route"
    return "gather"


def route(state, config) -> dict:
    runtime = _runtime(config)
    question = state["question"]
    tools_called = bool(state.get("tools_called"))
    citable = len(runtime.registry.citable_ids())
    done = not tools_called and state.get("direct_text", "").strip() == "DONE"
    if done and citable:
        runtime.route = {"decision": "synthesize", "tools_called": False, "citable": citable}
        return {}
    if "reply_text" in state or not tools_called:
        runtime.route = {"decision": "direct", "via": "reply_to_user" if "reply_text" in state else "text",
                         "tools_called": tools_called, "citable": citable}
        text = "" if done else state.get("reply_text", state.get("direct_text", ""))
        return {"answer": Answer(status="direct", text=clean_direct_reply(text, question))}
    reply, checks = _follows_reply(state, runtime.registry)
    decision = "synthesize" if citable and not reply else "not_found"
    runtime.route = {"decision": decision, "tools_called": tools_called, "citable": citable}
    if reply:
        runtime.route["reply"] = reply
    if decision == "synthesize":
        return {}
    language = "zh" if contains_cjk(question) else "en"
    if reply == "no_follows":
        text = NO_FOLLOWS_TEXT[language]
    elif reply == "no_new_reports":
        text = no_new_reports_text(language, [
            (check.follow.query,
             check.follow.last_checked_at.astimezone(user_zone()).date() if check.follow.last_checked_at else None,
             check.days) for check in checks])
    else:
        text = NOT_FOUND_TEXT[language]
    return {"answer": Answer(status="not_found", text=text)}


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
    user, runtime.left_out = prompts.render_final_user(
        state["question"], registry, runtime.config.synthesis_evidence_chars, runtime.now)
    if runtime.left_out:
        warn("evidence_truncated")
    # A read whose body is left out keeps its entry; every other left-out item is not in the brief.
    reports = len(registry.citable_ids()) - sum(registry.get(eid).level != "fulltext" for eid in runtime.left_out)
    runtime.emit(progress.writing(reports))
    messages = [SystemMessage(prompts.FINAL_SYSTEM_PROMPT), *state["context_messages"], HumanMessage(user)]
    return {"raw_answer": call_text(runtime.models[1], messages)}


def finalize(state, config) -> dict:
    runtime = _runtime(config)
    answer, check = finalize_answer(state["raw_answer"], runtime.registry, state["question"])
    runtime.citations = check
    if check.removed_any:
        warn("citations_removed")
    return {"answer": answer}


def _budget_note(runtime: TurnRuntime, step: int, left: int) -> str:
    limits = runtime.config
    reads_left = max(limits.max_read_articles - runtime.tool_state.read_count, 0)
    note = prompt_text.render("gather.budget", step=str(step), max_steps=str(limits.max_steps),
                              steps_left=counted(left, "step", "steps"), max_calls=str(limits.max_calls_per_step),
                              reads_left=counted(reads_left, "read", "reads"))
    return f"{note} {prompt_text.text('gather.last_step')}" if left == 1 else note


def _call_record(index: int, call: dict, rejected: ToolOutcome | None, disposition: str = "executed") -> dict:
    record = {"index": index, "call_id": call["id"], "name": call["name"], "args": call["args"]}
    if rejected is None:
        return {**record, "disposition": disposition}
    return {**record, "disposition": "rejected", "reason": rejected.reason, "text": rejected.gather_text}


def _levels(registry: EvidenceRegistry) -> dict[str, str]:
    return {evidence.eid: evidence.level for evidence in registry.items()}


def _note_registration(runtime: TurnRuntime, before: dict[str, str], step: int, index: int) -> None:
    where = {"step": step, "call": index}
    for eid, level in _levels(runtime.registry).items():
        if eid not in before:
            runtime.provenance[eid] = {"registered": where, "upgraded": []}
        elif level != before[eid]:
            runtime.provenance[eid]["upgraded"].append({**where, "level": level})


def _record_followed(runtime: TurnRuntime, payload: ToolPayload) -> None:
    # Only check_follows checks a follow, so a search for the same words does not count.
    if not (payload.ok and payload.name == "check_follows"):
        return
    for check in payload.data.checks:
        if check.error is None and check.follow.query not in runtime.followed_queries:
            runtime.followed_queries.append(check.follow.query)
