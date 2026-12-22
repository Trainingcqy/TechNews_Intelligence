from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import AIMessage

from agent import memory, prompts, trace_store
from agent.config import DEFAULT_ZONE, now_utc, user_zone
from agent.graph import nodes
from agent.llm import ModelHandle
from agent.retrieval import rerank as rerank_mod
from agent.retrieval import search as retrieval_mod
from agent.retrieval.search import SearchResult
from agent.tools import registry
from agent.types import Answer, Article, Source, StoryHit, StoryStats
from common import prompt_text
from eval import harness
from eval.cases import Ask, Case, Follow
from eval.records import append_jsonl, read_jsonl
from eval.snapshot import Snapshot

TAKEN_AT = datetime(2026, 11, 30, 11, 0, tzinfo=timezone.utc)
SNAPSHOT = Snapshot(name="eval_20261130", taken_at=TAKEN_AT, source_db="news", articles=100)
PUBLISHED = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)


class FakeChat:
    def __init__(self, replies, repeat=False):
        self.replies = list(replies)
        self.repeat = repeat
        self.calls: list[list] = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls.append(list(messages))
        reply = self.replies[0] if self.repeat else self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _models(gather, final=None):
    return ModelHandle("gather", "fake", "g", gather), ModelHandle("final", "fake", "f", final or FakeChat([]))


def _json(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _rows(trace) -> harness.TraceRows:
    """The request trace as fetch_trace reads it back from the three tables."""
    run = {"status": trace.status, "error_code": trace.error_code, "latency_ms": trace.latency_ms,
           "token_usage": _json(trace.token_usage), "warnings": trace.all_warnings(), "output": _json(trace.output)}
    spans = [{"span_id": span.span_id, "parent_span_id": span.parent_id, "kind": span.kind, "name": span.name,
              "status": span.status, "started_at_ms": span.started_at_ms, "finished_at_ms": span.finished_at_ms,
              "input": _json(span.input), "output": _json(span.output), "attributes": _json(span.attributes),
              "warnings": list(span.warnings), "error_code": span.error_code}
             for span in sorted(trace.spans, key=lambda span: (span.started_at_ms, span.span_id))]
    return harness.TraceRows(run=run, spans=spans, model_io=_json(trace.model_io))


@pytest.fixture()
def traces(monkeypatch):
    persisted = {}
    monkeypatch.setattr(nodes, "load_corpus_overview", lambda: "")
    monkeypatch.setattr(trace_store, "insert_running", lambda trace: None)
    monkeypatch.setattr(trace_store, "persist", lambda trace: persisted.__setitem__(trace.request_id, trace))
    return lambda request_id: _rows(persisted[request_id])


@pytest.fixture()
def turns(monkeypatch):
    """The arguments of each run_turn call, recorded as the turn starts."""
    seen = {}
    real = harness.run_turn

    def spy(question, history, **kwargs):
        seen[question] = {"history": history, "messages": kwargs["history_reader"](), **kwargs}
        return real(question, history, **kwargs)

    monkeypatch.setattr(harness, "run_turn", spy)
    return seen


def _run(tmp_path, cases, fetch, models, **kwargs):
    counts = harness.run_cases(cases, snapshot=SNAPSHOT, run_dir=tmp_path, reps=kwargs.pop("reps", 1), workers=1,
                               models=models, fetch=fetch, story_ids=kwargs.pop("story_ids", lambda ids: {}))
    return counts, list(read_jsonl(tmp_path / harness.TURNS_FILE))


def _row(article_id, story_id, text_score, semantic_score, exact_score):
    return (article_id, f"https://example.com/{article_id}", f"Title {article_id}", f"Summary {article_id}",
            ["ai"], "news", "TechCrunch", "media", "en", PUBLISHED, PUBLISHED, "full", story_id,
            1.0, text_score, semantic_score, exact_score, 0.8)


class _Cursor:
    def close(self):
        pass


class _Conn:
    def cursor(self):
        return _Cursor()


def test_turn_record_carries_story_ids_retrieval_stages_and_the_brief(monkeypatch, tmp_path, traces):
    rows = [_row(1, 101, 0.3, 0.0, 0.0), _row(2, 102, 0.0, 0.4, 0.0), _row(3, 103, 0.1, 0.0, 0.9)]
    monkeypatch.setenv("NEWS_RERANK_MODE", "llm")
    monkeypatch.setattr(retrieval_mod, "get_conn", _Conn)
    monkeypatch.setattr(retrieval_mod, "put_conn", lambda conn: None)
    monkeypatch.setattr(retrieval_mod, "get_query_embedding", lambda query: None)
    monkeypatch.setattr(retrieval_mod, "fetch_hybrid_rows", lambda cur, **kwargs: rows)
    members = {row[12]: [retrieval_mod.candidate_from_row(row)["article"]] for row in rows}
    monkeypatch.setattr(retrieval_mod, "fetch_story_members", lambda cur, ids: {i: members[i] for i in ids})
    monkeypatch.setattr(rerank_mod, "_call_jina_rerank", lambda *, candidates, **kwargs: [
        {**candidates[2], "rerank_score": 0.9}, {**candidates[0], "rerank_score": 0.5}])
    briefs = []
    render = prompts.render_for_synthesis

    def capture(*args):
        brief, left_out = render(*args)
        briefs.append(brief)
        return brief, left_out

    monkeypatch.setattr(prompts, "render_for_synthesis", capture)
    gather = FakeChat([AIMessage(content="", tool_calls=[{"name": "search_news", "args": {"query": "OpenAI"},
                                                          "id": "c1"}]),
                       AIMessage(content="DONE")])
    final = FakeChat([AIMessage(content="STATUS: answered\nOpenAI shipped it [E1].")])

    _, (record,) = _run(tmp_path, [Case("fact-1", "fact", (Ask("What did OpenAI ship?"),))], traces,
                        _models(gather, final), story_ids=lambda ids: {i: i + 1000 for i in ids})

    assert (record["status"], record["degraded"]) == ("answered", False)
    assert [(s["n"], s["article_id"], s["story_id"]) for s in record["sources"]] == [(1, 3, 103)]
    (search,) = record["searches"]
    assert search["stories"] == [103, 101]
    assert [tuple(item.values()) for item in search["pool"]] == [
        (1, 1001, 0.3, 0.0, 0.0), (2, 1002, 0.0, 0.4, 0.0), (3, 1003, 0.1, 0.0, 0.9)]
    assert search["reranked"] == [3, 1]
    assert record["brief"] == briefs[0]


def _span(span_id, kind, name=None, parent=None, status="ok", input=None, output=None, **attributes):
    return {"span_id": span_id, "parent_span_id": parent, "kind": kind, "name": name, "status": status,
            "input": input or {}, "output": output or {}, "attributes": attributes, "warnings": []}


def _call(index, name, disposition="executed", **extra):
    return {"index": index, "call_id": f"c{index}", "name": name, "args": {"query": name}, "disposition": disposition,
            **extra}


def test_turn_record_puts_the_spans_in_step_order_and_attaches_retrieval_to_its_own_call():
    brief = "[E1] Report\n\nReports:\nquoted text that repeats the template\n"
    message = prompt_text.render("final.user", clock="Current time: now", language="English", question="Q?",
                                 brief=brief)
    spans = [
        _span("s3", "step", output={"calls": [_call(0, "browse_news")]}, step=3),
        _span("browse", "tool", "browse_news", "s3", input={"days": 1},
              output={"stories": [{"story_id": 9}], "text": "seen by the model"}, index=0),
        _span("s1", "step", output={"calls": [], "returned": "Let me think."}, step=1),
        _span("s2", "step", output={"calls": [
            _call(2, "search_news", "rejected", reason="duplicate", text="Duplicate call."),
            _call(0, "read_articles"), _call(1, "search_news")]}, step=2),
        _span("search", "tool", "search_news", "s2", status="error", input={"query": "x"}, index=1),
        _span("read", "tool", "read_articles", "s2", input={"ids": [5]}, output={"items": [5], "text": "body"},
              index=0),
        _span("pool", "retrieval", parent="search", output={"candidates": [
            {"article_id": 5, "score": 1.0, "text_score": 0.5, "semantic_score": 0.0, "exact_score": 0.0},
            {"article_id": 6, "score": 0.9, "text_score": 0.0, "semantic_score": 0.7, "exact_score": 0.0}]}),
        _span("rr", "rerank", parent="search", status="error"),
        _span("s4", "step", output={"calls": [], "reply": "DONE"}, step=4),
        _span("g1", "llm", "gather", response_model="m1"),
        _span("g2", "llm", "gather"),
        _span("g3", "llm", "gather", response_model="m3"),
        _span("g4", "llm", "gather", response_model="m1"),
        _span("f1", "llm", "final", response_model="m2"),
    ]
    output = {"route": {"decision": "synthesize"}, "citations": {"cited": {"E1": 2}},
              "evidence": [{"eid": "E1", "article_id": 11, "story_id": 110, "cited": 2},
                           {"eid": "E2", "article_id": 12, "story_id": 120}]}
    trace = harness.TraceRows(
        run={"status": "answered", "error_code": None, "latency_ms": 1234, "token_usage": {"total_tokens": 9},
             "warnings": ["calls_rejected", "rerank_fallback"], "output": output},
        spans=spans,
        model_io={"f1": {"input_messages": [{"type": "system", "content": "rules"},
                                            {"type": "human", "content": message}], "output": {}}})
    answer = Answer(status="answered", text="Text [1][2].", request_id="r1", followed_queries=("OpenAI",),
                    sources=(Source(1, "https://a.com/1", "A", "TechCrunch", "2026-11-29"),
                             Source(2, "https://b.com/2", "B", "Verge", "2026-11-28")))
    follows = [{"query": "OpenAI", "search_query": "OpenAI"}]
    clock = TAKEN_AT.astimezone(DEFAULT_ZONE)

    record = harness.build_turn_record(case=Case("c1", "g", ()), rep=2, turn=1, ask=Ask("Q?", conv="side"),
                                       clock=clock, follows=follows, answer=answer, trace=trace, stories={5: 50})

    assert record == {
        "case": "c1", "rep": 2, "turn": 1, "conv": "side", "question": "Q?", "clock": "2026-11-30T19:00:00+08:00",
        "follows": follows, "request_id": "r1", "status": "answered", "error_code": None, "text": "Text [1][2].",
        "sources": [
            {"n": 1, "url": "https://a.com/1", "title": "A", "publisher": "TechCrunch", "published_at": "2026-11-29",
             "article_id": None, "story_id": None},
            {"n": 2, "url": "https://b.com/2", "title": "B", "publisher": "Verge", "published_at": "2026-11-28",
             "article_id": 11, "story_id": 110}],
        "followed_queries": ["OpenAI"],
        "calls": [
            {"step": 2, "index": 0, "name": "read_articles", "args": {"query": "read_articles"},
             "disposition": "executed", "reason": None},
            {"step": 2, "index": 1, "name": "search_news", "args": {"query": "search_news"},
             "disposition": "executed", "reason": None},
            {"step": 2, "index": 2, "name": "search_news", "args": {"query": "search_news"},
             "disposition": "rejected", "reason": "duplicate"},
            {"step": 3, "index": 0, "name": "browse_news", "args": {"query": "browse_news"},
             "disposition": "executed", "reason": None}],
        "gather_reply": "DONE",
        "tools": [
            {"step": 2, "index": 0, "name": "read_articles", "input": {"ids": [5]}, "output": {"items": [5]},
             "ok": True},
            {"step": 2, "index": 1, "name": "search_news", "input": {"query": "x"}, "output": {}, "ok": False},
            {"step": 3, "index": 0, "name": "browse_news", "input": {"days": 1},
             "output": {"stories": [{"story_id": 9}]}, "ok": True}],
        "searches": [
            {"step": 2, "index": 1, "name": "search_news", "args": {"query": "x"}, "stories": [],
             "pool": [{"article_id": 5, "story_id": 50, "text_score": 0.5, "semantic_score": 0.0, "exact_score": 0.0},
                      {"article_id": 6, "story_id": None, "text_score": 0.0, "semantic_score": 0.7,
                       "exact_score": 0.0}],
             "reranked": None},
            {"step": 3, "index": 0, "name": "browse_news", "args": {"days": 1}, "stories": [9], "pool": None,
             "reranked": None}],
        "route": output["route"], "citations": output["citations"], "evidence": output["evidence"],
        "brief": brief,
        "warnings": ["calls_rejected", "rerank_fallback"], "latency_ms": 1234, "token_usage": {"total_tokens": 9},
        "models": {"gather": ["m1", "m3"], "final": ["m2"]},
        "degraded": True,
    }
    calm = harness.TraceRows(run={**trace.run, "warnings": ["calls_rejected"]}, spans=spans, model_io=trace.model_io)
    assert not harness.build_turn_record(case=Case("c1", "g", ()), rep=2, turn=1, ask=Ask("Q?"), clock=clock,
                                         follows=[], answer=answer, trace=calm, stories={})["degraded"]


def test_history_follows_the_conversation_and_leaves_out_error_turns(tmp_path, traces, turns):
    gather = FakeChat([AIMessage(content="First answer."), RuntimeError("model down"),
                       AIMessage(content="Third answer."), AIMessage(content="Fourth answer.")])
    case = Case("conv", "memory", (Ask("q1"), Ask("q2", conv="side"), Ask("q3", conv="side", clock=timedelta(days=-1)),
                                   Ask("q4")))

    _, records = _run(tmp_path, [case], traces, _models(gather))

    assert [(record["status"], record["error_code"]) for record in records] == [
        ("direct", None), ("error", "model_runtimeerror"), ("direct", None), ("direct", None)]
    first, third = records[0]["text"], records[2]["text"]
    assert turns["q3"]["history"] == []
    assert [(m["role"], m["parts"][0]["text"]) for m in turns["q4"]["history"]] == [("user", "q1"), ("model", first)]
    main, side = turns["q1"]["thread_id"], turns["q3"]["thread_id"]
    assert main != side
    yesterday = TAKEN_AT - timedelta(days=1)
    assert [(m["id"], m["thread_id"], m["parts"][0]["text"], m["created_at"]) for m in turns["q4"]["messages"]] == [
        (1, main, "q1", TAKEN_AT), (2, main, first, TAKEN_AT), (3, side, "q3", yesterday), (4, side, third, yesterday)]
    assert (turns["q1"]["now"], turns["q3"]["now"]) == (TAKEN_AT, yesterday)


def test_a_resumed_run_skips_finished_repetitions_and_drops_the_records_it_reruns(tmp_path, traces):
    def old(case, turn, status="direct", degraded=False):
        append_jsonl(tmp_path / harness.TURNS_FILE, {"case": case, "rep": 0, "turn": turn, "status": status,
                                                     "degraded": degraded, "request_id": "old"})

    old("done", 0)
    old("done", 1)
    old("error", 0)
    old("error", 1, status="error")
    old("degraded", 0, status="answered", degraded=True)
    old("missing", 0)
    old("shrunk", 0)
    old("shrunk", 1)
    cases = [Case("done", "g", (Ask("a"), Ask("b"))), Case("error", "g", (Ask("a"), Ask("b"))),
             Case("degraded", "g", (Ask("a"),)), Case("missing", "g", (Ask("a"), Ask("b"))),
             Case("shrunk", "g", (Ask("a"),))]

    counts, records = _run(tmp_path, cases, traces, _models(FakeChat([AIMessage(content="Hi.")], repeat=True)))

    assert counts == {"direct": 6}
    assert sorted((r["case"], r["turn"]) for r in records if r["request_id"] == "old") == [("done", 0), ("done", 1)]
    assert sorted((r["case"], r["turn"]) for r in records if r["request_id"] != "old") == [
        ("degraded", 0), ("error", 0), ("error", 1), ("missing", 0), ("missing", 1), ("shrunk", 0)]


@pytest.mark.parametrize("changed", [
    {"suite": "behavior"}, {"snapshot": Snapshot("eval_other", TAKEN_AT, "news", 100)}, {"reps": 1},
    {"defect": "no_grounding"},
])
def test_a_continued_run_refuses_other_conditions(tmp_path, changed):
    conditions = {"suite": "benchmark", "snapshot": SNAPSHOT, "reps": 3, "workers": 4, "defect": None}
    harness.write_run_meta(tmp_path, **conditions)
    written = (tmp_path / harness.RUN_FILE).read_text(encoding="utf-8")

    harness.write_run_meta(tmp_path, **{**conditions, "workers": 1})
    with pytest.raises(SystemExit, match=next(iter(changed))):
        harness.write_run_meta(tmp_path, **{**conditions, **changed})

    assert (tmp_path / harness.RUN_FILE).read_text(encoding="utf-8") == written


def test_a_follow_applies_from_the_next_ask_and_record_turn_runs_on_the_turn_clock(monkeypatch, tmp_path, traces,
                                                                                    turns):
    events = []

    def add_follow(user_key, query):
        events.append(("add_follow", user_key, now_utc(), list(turns)))
        return memory.Follow(1, query, None, "openai launches")

    monkeypatch.setattr(memory, "add_follow", add_follow)
    monkeypatch.setattr(memory, "record_turn",
                        lambda user_key, answer: events.append(("record_turn", user_key, now_utc(), user_zone())))
    article = Article(article_id=7, url="https://example.com/7", title="OpenAI launches", summary="",
                      topics=(), kind=None, publisher="TechCrunch", publisher_kind="media", lang="en",
                      published_at=PUBLISHED, first_seen_at=PUBLISHED, body_level="full", story_id=70)
    stats = StoryStats(story_id=70, report_count=1, publisher_count=1, publisher_kinds=("media",),
                       first_at=PUBLISHED, last_at=PUBLISHED)
    monkeypatch.setattr(registry, "run_search_news", lambda args: SearchResult(
        hits=[StoryHit(lead=article, stats=stats, related=(), match_score=0.9)], is_weak_match=False))
    gather = FakeChat([AIMessage(content="Hello."),
                       AIMessage(content="", tool_calls=[{"name": "search_news", "args": {"query": "OpenAI"},
                                                          "id": "c1"}]),
                       AIMessage(content="DONE")])
    final = FakeChat([AIMessage(content="STATUS: answered\nOpenAI launched it [E1].")])
    clock = TAKEN_AT - timedelta(hours=2)
    case = Case("follow", "memory", (Ask("q0"), Follow("OpenAI"), Ask("q1", clock=timedelta(hours=-2))))

    _, records = _run(tmp_path, [case], traces, _models(gather, final))

    user_key = turns["q0"]["user_key"]
    assert [record["status"] for record in records] == ["direct", "answered"]
    assert [record["follows"] for record in records] == [[], [{"query": "OpenAI", "search_query": "openai launches"}]]
    assert events == [("add_follow", user_key, TAKEN_AT, ["q0"]), ("record_turn", user_key, clock, DEFAULT_ZONE)]
