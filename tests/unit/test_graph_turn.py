from __future__ import annotations

import itertools
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import agent.turn as turn_module
from agent import Answer, Progress, run_turn
from agent import context, prompts, trace_store
from agent.citations import BLOCKED_TEXT, ERROR_TEXT, GREETING_TEXT, NO_FOLLOWS_TEXT, NOT_FOUND_TEXT
from agent.config import AgentConfig
from agent.graph import nodes
from agent.llm import ModelHandle
from agent.memory import Follow
from agent.retrieval.search import SearchResult
from agent.tools import follows, history, read, registry
from agent.types import Article, Process, ProcessItem, Source, StoryHit, StoryStats
from common import prompt_text

QUESTION = "Genie 4 有什么新功能？"
CORPUS = "新闻库范围：测试。"
BODY = "谷歌发布 Genie 4 世界模型，新增音频。"
PUBLISHED = datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc)
ARTICLE = Article(
    article_id=30, url="https://techcrunch.com/genie-4", title="Genie 4 adds audio",
    summary="谷歌发布 Genie 4。", topics=("ai",), kind="release", publisher="TechCrunch", publisher_kind="media",
    published_at=PUBLISHED, searchable_at=PUBLISHED, body_level="full", story_id=5,
)
STATS = StoryStats(story_id=5, report_count=1, publisher_count=1, publisher_kinds=("media",),
                   first_at=PUBLISHED, last_at=PUBLISHED)
SOURCE = Source(n=1, url=ARTICLE.url, title="Genie 4 adds audio", source="TechCrunch",
                published_at="2026-11-12")

DONE = AIMessage(content="DONE")
ANSWERED = AIMessage(content="STATUS: answered\nGenie 4 新增了音频 [E1]。")
UNDERSTANDING = Progress("正在理解问题")
SEARCHING = Progress("正在检索", "Genie 4")
FOUND = Progress("正在分析结果", "找到 1 条新闻")
WRITING = Progress("正在撰写回答", "依据 1 篇报道")
SEARCHED = ProcessItem("检索", "Genie 4", "最近 14 天内找到 1 条新闻")
READ = ProcessItem("阅读", "Genie 4 adds audio", "TechCrunch 2026-11-12")
SEARCH_ONLY = Process("检索 1 次", (SEARCHED,))
SEARCH_AND_READ = Process("检索 1 次，阅读 1 篇报道", (SEARCHED, READ))


class FakeChat:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[list] = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls.append(list(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeConn:
    def cursor(self):
        return self

    def close(self):
        pass


def _calls(*calls) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}
                                             for call_id, name, args in calls])


def _search(*queries) -> AIMessage:
    return _calls(*((f"c{i}", "search_news", {"query": query}) for i, query in enumerate(queries, 1)))


def _answered(**fields) -> Answer:
    return Answer(status="answered", text="Genie 4 新增了音频 [1]。", sources=(SOURCE,),
                  request_id="r1", **fields)


@pytest.fixture
def turn(monkeypatch):
    persisted: list = []
    monkeypatch.setattr(nodes, "load_corpus_overview", lambda: CORPUS)
    monkeypatch.setattr(trace_store, "insert_running", lambda trace: None)
    monkeypatch.setattr(trace_store, "persist", persisted.append)

    def search(args):
        hits = [StoryHit(lead=ARTICLE, stats=STATS, related=(), match_score=0.9)]
        return SearchResult(hits=hits if args.query == "Genie 4" else [], is_weak_match=False)

    monkeypatch.setattr(registry, "run_search_news", search)
    monkeypatch.setattr(read, "get_conn", FakeConn)
    monkeypatch.setattr(read, "put_conn", lambda conn: None)
    monkeypatch.setattr(read, "fetch_articles_by_url_keys", lambda cur, keys: [])
    monkeypatch.setattr(read, "fetch_bodies", lambda cur, ids: {30: BODY} if 30 in ids else {})

    def run(gather_replies, final_replies=(), *, config=None, history=None, user_key=None, zone=None,
            history_reader=None, question=QUESTION, channel="web"):
        gather, final = FakeChat(gather_replies), FakeChat(final_replies)
        events: list = []
        answer = run_turn(
            question, history, channel=channel, request_id="r1", user_key=user_key, zone=zone, on_event=events.append,
            config=config or AgentConfig(),
            models=(ModelHandle("gather", "fake", "g", gather), ModelHandle("final", "fake", "f", final)),
            history_reader=history_reader,
        )
        return SimpleNamespace(answer=answer, events=events, gather=gather, final=final, trace=persisted[-1])

    run.persisted = persisted
    return run


def _spans(trace, kind):
    return [span for span in trace.spans if span.kind == kind]


def _turn_now(trace) -> datetime:
    context = _spans(trace, "context")[0].output
    return datetime.fromisoformat(context["now"]).astimezone(ZoneInfo(context["timezone"]))


def _gather_system(trace, clock_note="") -> SystemMessage:
    return SystemMessage(prompt_text.render(
        "gather.system", clock=prompts.gather_clock(_turn_now(trace)) + clock_note, corpus=CORPUS,
        follow_place=prompt_text.text("gather.follow_place.web")))


def test_direct_reply(turn):
    r = turn([AIMessage(content="你好！有什么想了解的科技新闻？😀")])

    expected = Answer(status="direct", text="你好！有什么想了解的科技新闻？", request_id="r1")
    assert r.answer == expected
    assert r.events == [UNDERSTANDING]
    assert r.gather.calls == [[_gather_system(r.trace), HumanMessage(prompts.render_gather_user(QUESTION))]]
    assert r.final.calls == []
    route = r.trace.output["route"]
    assert route == {"decision": "direct", "via": "text", "tools_called": False, "citable": 0}
    assert list(route) == ["decision", "via", "tools_called", "citable"]


@pytest.mark.parametrize("past, kept, counts", [
    (2, 2, None),
    (2, 1, ("1 earlier turn", "1 turn")),
    (4, 1, ("3 earlier turns", "1 turn")),
    (5, 3, ("2 earlier turns", "3 turns")),
], ids=["none_omitted", "one_omitted", "many_omitted", "many_shown"])
def test_gather_system_says_how_many_earlier_turns_were_omitted(turn, past, kept, counts):
    history = [{"role": role, "parts": [{"text": f"{role} {i}"}]} for i in range(past) for role in ("user", "model")]

    r = turn([DONE], config=AgentConfig(history_turns=kept), history=history)

    note = ""
    if counts:
        note = "\n" + prompt_text.render("gather.omitted_turns", omitted=counts[0], shown=counts[1])
    assert r.gather.calls[0][0] == _gather_system(r.trace, clock_note=note)


def test_clock_lines_name_the_zone_and_its_offset():
    now = datetime(2026, 11, 25, 9, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    moment = "2026-11-25 Wednesday 09:15"
    assert prompts.gather_clock(now) == prompt_text.render("gather.clock", now=moment, zone="Asia/Shanghai, UTC+08:00")
    assert prompts.final_clock(now) == prompt_text.render("final.clock", now=moment, zone="Asia/Shanghai, UTC+08:00")
    # The CLI passes the machine's zone as a fixed offset, which has no name.
    fixed = now.astimezone(timezone(timedelta(hours=8)))
    assert prompts.gather_clock(fixed) == prompt_text.render("gather.clock", now=moment, zone="UTC+08:00")


def test_turn_runs_in_the_user_zone(turn, monkeypatch):
    # 16:30 UTC on 11-11 is 11-12 in Beijing and 11-11 in New York.
    related = replace(ARTICLE, article_id=31, url="https://www.theverge.com/genie-4", title="Genie 4 hands-on",
                      publisher="The Verge")
    hit = StoryHit(lead=ARTICLE, stats=STATS, related=(related,), match_score=0.9)
    monkeypatch.setattr(registry, "run_search_news", lambda args: SearchResult(hits=[hit], is_weak_match=False))

    r = turn([_search("Genie 4"), _calls(("c2", "read_articles", {"ids": ["E1"]})), DONE], [ANSWERED],
             zone=ZoneInfo("America/New_York"))

    assert _spans(r.trace, "context")[0].output["timezone"] == "America/New_York"
    now = _turn_now(r.trace)
    assert prompts.gather_clock(now) in r.gather.calls[0][0].content
    search_text, read_text = (m.content for m in r.gather.calls[2] if isinstance(m, ToolMessage))
    assert "TechCrunch · media · 2026-11-11" in search_text
    assert '[E2] The Verge · media · 11-11 "Genie 4 hands-on"' in search_text
    assert '[E1] "Genie 4 adds audio" TechCrunch · 2026-11-11 | ' in read_text
    last = r.final.calls[0][-1].content
    assert last.startswith(prompts.final_clock(now) + "\n\nUser question, written in Chinese:\n")
    assert "Date: 2026-11-11" in last and "first 2026-11-11, latest 2026-11-11" in last
    assert r.answer.process.items[1] == replace(READ, meta="TechCrunch 2026-11-11")
    assert r.answer.sources[0].published_at == "2026-11-11"


def test_browse_turn(turn, monkeypatch):
    hit = StoryHit(lead=ARTICLE, stats=STATS, related=(), match_score=None)
    monkeypatch.setattr(registry, "run_browse_news", lambda args: SearchResult(hits=[hit], is_weak_match=False))

    r = turn([_calls(("c1", "browse_news", {"topic": "ai", "days": 7})), DONE], [ANSWERED])

    browsed = ProcessItem("检索", "最近 7 天的人工智能要闻", "找到 1 条新闻")
    assert r.answer == _answered(tool_calls=("browse_news",), process=Process("检索 1 次", (browsed,)))
    assert r.events == [UNDERSTANDING, Progress("正在检索", "最近 7 天的人工智能要闻"), FOUND, WRITING]
    result = next(m for m in r.gather.calls[1] if isinstance(m, ToolMessage))
    assert result.content.startswith("browse_news results, topic=ai, last 7 days, by importance: 1 story\n")
    (tool,) = _spans(r.trace, "tool")
    assert (tool.name, tool.output["stories"][0]["lead"]) == ("browse_news", 30)


def test_read_history_then_search_marks_the_reports_told_before(turn, monkeypatch):
    monkeypatch.setattr(history, "get_conn", FakeConn)
    monkeypatch.setattr(history, "put_conn", lambda conn: None)
    monkeypatch.setattr(history, "fetch_articles_by_url_keys", lambda cur, keys: [ARTICLE])
    messages = [
        {"role": "user", "parts": [{"text": "今天发生了什么"}], "id": 1, "thread_id": "t0",
         "created_at": datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)},
        {"role": "model", "parts": [{"text": "## 世界模型\n- Genie 4 新增音频[1]"}], "sources": [{"n": 1, "url": ARTICLE.url}],
         "id": 2, "thread_id": "t0", "created_at": datetime(2026, 11, 25, 2, 1, tzinfo=timezone.utc)},
    ]

    r = turn([_calls(("c1", "read_history", {"keywords": ["Genie 4"]})), _search("Genie 4"), DONE], [ANSWERED],
             history_reader=lambda: messages)

    recalled = ProcessItem("回顾", "Genie 4", "找到 1 次相关回答")
    assert r.answer == _answered(tool_calls=("read_history", "search_news"),
                                 process=Process("查看之前的回答 1 次，检索 1 次", (recalled, SEARCHED)))
    assert r.events == [UNDERSTANDING, Progress("正在查看之前的回答", "Genie 4"), Progress("正在分析结果"), SEARCHING, FOUND,
                        WRITING]
    history_text = r.gather.calls[1][-1].content
    assert history_text.startswith(
        'read_history results, keywords="Genie 4": 1 answer\n'
        "Answer on 2026-11-25, question: 今天发生了什么\n"
        "  ## 世界模型\n"
        "  - Genie 4 新增音频[E1]\n"
        '  Cited: [E1] "Genie 4 adds audio" TechCrunch · 2026-11-12\n'
        "Newest report cited: 2026-11-12. To look for later reports, search from 2026-11-10.\n\n")
    search_text = r.gather.calls[2][-1].content
    assert ("[E1] Genie 4 adds audio\n     TechCrunch · media · 2026-11-12 · ai · release | "
            "Coverage: 1 report, 1 publisher; cited in the answer on 2026-11-25\n") in search_text
    assert ("Coverage: 1 report, 1 publisher, first 2026-11-12, latest 2026-11-12\n"
            "Cited in the answer on 2026-11-25\n"
            "Summary: 谷歌发布 Genie 4。") in r.final.calls[0][-1].content
    assert r.trace.output["evidence"] == [{
        "eid": "E1", "level": "summary", "article_id": 30, "story_id": 5,
        "registered": {"step": 1, "call": 0}, "upgraded": [], "told_on": "2026-11-25", "cited": 1,
    }]
    tool = _spans(r.trace, "tool")[0]
    assert (tool.name, tool.output["answers"], tool.output["articles"]) == ("read_history", 1, [30])


def test_turn_without_a_history_reader_has_no_answers_on_record_and_marks_nothing(turn):
    r = turn([_calls(("c1", "read_history", {})), _search("Genie 4"), DONE], [ANSWERED])

    assert r.gather.calls[1][-1].content.startswith("read_history: no past answers on record.\n\n")
    assert "cited in the answer" not in r.gather.calls[2][-1].content
    assert "Cited in the answer" not in r.final.calls[0][-1].content
    assert "told_on" not in r.trace.output["evidence"][0]
    assert r.answer.process == Process("查看之前的回答 1 次，检索 1 次",
                                       (ProcessItem("", "未找到之前的回答", ""), SEARCHED))


def test_tool_call_without_evidence_is_not_found(turn):
    r = turn([_search("不存在的产品"), DONE])

    expected = Answer(status="not_found", text=NOT_FOUND_TEXT["zh"], tool_calls=("search_news",),
                      process=Process("检索 1 次", (ProcessItem("检索", "不存在的产品", "最近 14 天内没有找到"),)),
                      request_id="r1")
    assert r.answer == expected
    assert r.events == [UNDERSTANDING, Progress("正在检索", "不存在的产品"),
                        Progress("正在分析结果", "没有找到新闻")]
    assert r.final.calls == []


def test_normal_answer(turn):
    history = [{"role": "user", "parts": [{"text": "上一个问题"}]},
               {"role": "model", "parts": [{"text": "上一个回答"}]}]
    r = turn([_search("Genie 4"), _calls(("c2", "read_articles", {"ids": ["E1"]})), DONE], [ANSWERED],
             history=history)

    expected = _answered(tool_calls=("search_news", "read_articles"), process=SEARCH_AND_READ)
    assert r.answer == expected
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND, Progress("正在阅读 1 篇报道", "Genie 4 adds audio"),
                        Progress("正在分析结果", "读到 1 篇全文"), WRITING]
    assert [(type(m).__name__, getattr(m, "tool_call_id", None)) for m in r.gather.calls[2]] == [
        ("SystemMessage", None), ("HumanMessage", None), ("AIMessage", None), ("HumanMessage", None),
        ("AIMessage", None), ("ToolMessage", "c1"), ("AIMessage", None), ("ToolMessage", "c2"),
    ]

    (synthesis,) = r.final.calls
    system, *context, last = synthesis
    assert system == SystemMessage(prompts.FINAL_SYSTEM_PROMPT)
    assert context == [HumanMessage("上一个问题"), AIMessage("上一个回答")]
    assert "\n\nReports:\n[E1] Publisher: " in last.content and "\nTitle: Genie 4 adds audio\n" in last.content
    assert BODY in last.content
    assert last.content.endswith("Write the final answer now. Its first line is the status line.")

    trace = r.trace
    assert all(span.status == "ok" and span.finished_at_ms for span in trace.spans)
    steps = _spans(trace, "step")
    assert [step.attributes["step"] for step in steps] == [1, 2, 3]
    assert steps[2].output == {"calls": [], "reply": "DONE"}
    assert [(span.name, span.parent_id) for span in _spans(trace, "llm")] == [
        ("gather", steps[0].span_id), ("gather", steps[1].span_id), ("gather", steps[2].span_id), ("final", None)]
    search, read_call = _spans(trace, "tool")
    assert (search.name, search.parent_id, read_call.name, read_call.parent_id) == (
        "search_news", steps[0].span_id, "read_articles", steps[1].span_id)
    assert search.output["stories"][0]["lead"] == 30
    assert search.output["text"] == next(m for m in r.gather.calls[1] if isinstance(m, ToolMessage)).content
    assert _spans(trace, "context")[0].output["turns_used"] == 1
    assert trace.output["route"] == {"decision": "synthesize", "tools_called": True, "citable": 1}
    assert trace.output["citations"]["cited"] == {"E1": 1}
    assert trace.output["evidence"] == [{
        "eid": "E1", "level": "fulltext", "article_id": 30, "story_id": 5,
        "registered": {"step": 1, "call": 0}, "upgraded": [{"step": 2, "call": 0, "level": "fulltext"}],
        "body_in_block": True, "cited": 1,
    }]
    assert (trace.status, trace.channel, trace.all_warnings()) == ("answered", "web", [])


@pytest.mark.parametrize("raw, expected", [
    ("STATUS: answered\nGenie 4 新增了音频 [E9]。",
     Answer(status="blocked", text=BLOCKED_TEXT["zh"], tool_calls=("search_news",), process=SEARCH_ONLY,
            request_id="r1", error_code="no_valid_citation")),
    ("STATUS: insufficient\n材料没有提到价格 [E1]。",
     Answer(status="insufficient", text="材料没有提到价格 [1]。", sources=(SOURCE,), tool_calls=("search_news",),
            process=SEARCH_ONLY, request_id="r1")),
], ids=["blocked", "insufficient"])
def test_synthesis_outcome(turn, raw, expected):
    r = turn([_search("Genie 4"), DONE], [AIMessage(content=raw)])

    assert r.answer == expected
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND, WRITING]
    assert r.trace.status == expected.status
    # The model cited E9, which was never registered.
    assert ("citations_removed" in r.trace.warnings) == (expected.status == "blocked")


def test_body_dropped_from_the_evidence_block_is_recorded(turn):
    r = turn([_search("Genie 4"), _calls(("c2", "read_articles", {"ids": ["E1"]})), DONE], [ANSWERED],
             config=AgentConfig(synthesis_evidence_chars=10))

    assert BODY not in r.final.calls[0][-1].content
    assert r.trace.warnings == ["evidence_truncated"]
    assert r.trace.output["evidence"][0]["body_in_block"] is False
    # The entry stays in the brief without its body, so it still counts.
    assert r.events[-1] == WRITING


def test_history_evidence_left_out_of_the_brief_is_recorded(turn, monkeypatch):
    earlier = replace(ARTICLE, article_id=31, url="https://www.theverge.com/genie-4", title="Genie 4 hands-on")
    monkeypatch.setattr(context, "get_conn", FakeConn)
    monkeypatch.setattr(context, "put_conn", lambda conn: None)
    monkeypatch.setattr(context, "fetch_articles_by_url_keys", lambda cur, keys: [earlier])
    history = [{"role": "user", "parts": [{"text": "上一个问题"}]},
               {"role": "model", "parts": [{"text": "上一个回答 [1]"}], "citation_urls": [earlier.url]}]

    r = turn([_search("Genie 4"), _calls(("c2", "read_articles", {"ids": ["E2"]})), DONE], [ANSWERED], history=history,
             config=AgentConfig(synthesis_evidence_chars=10))

    assert "Genie 4 hands-on" not in r.final.calls[0][-1].content
    assert r.trace.warnings == ["evidence_truncated"]
    assert [(row["eid"], row.get("in_block")) for row in r.trace.output["evidence"]] == [("E1", False), ("E2", None)]
    assert r.events[-1] == WRITING


def test_report_not_read_left_out_of_the_brief_is_recorded(turn):
    r = turn([_search("Genie 4"), DONE], [ANSWERED], config=AgentConfig(synthesis_evidence_chars=10))

    assert "Genie 4 adds audio" not in r.final.calls[0][-1].content
    assert r.trace.warnings == ["evidence_truncated"]
    assert [(row["eid"], row.get("in_block"), row.get("body_in_block")) for row in r.trace.output["evidence"]] == [
        ("E1", False, None)]
    assert r.events[-1] == Progress("正在撰写回答", "依据 0 篇报道")


def test_step_limit_goes_to_synthesis(turn):
    r = turn([_search("Genie 4")], [ANSWERED], config=AgentConfig(max_steps=1))

    expected = _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert r.answer == expected
    assert len(r.gather.calls) == 1
    assert r.events == [UNDERSTANDING, SEARCHING, WRITING]
    assert len(_spans(r.trace, "step")) == 1
    assert r.trace.warnings == ["step_budget_exhausted"]


def test_calls_over_step_limit_are_rejected(turn):
    r = turn([_search("Genie 4", "Gemini", "Veo"), DONE], [ANSWERED], config=AgentConfig(max_calls_per_step=2))

    expected = _answered(tool_calls=("search_news", "search_news"),
                         process=Process("检索 2 次", (SEARCHED, ProcessItem("检索", "Gemini", "最近 14 天内没有找到"))))
    assert r.answer == expected
    tool_messages = [m for m in r.gather.calls[1] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tool_messages] == ["c1", "c2", "c3"]
    assert tool_messages[2].content.startswith("This step exceeded its call limit; this call was not run.\n\n")
    assert r.events == [UNDERSTANDING, Progress("正在检索", "Genie 4、Gemini"), FOUND, WRITING]
    step = _spans(r.trace, "step")[0]
    assert [(call["disposition"], call.get("reason")) for call in step.output["calls"]] == [
        ("executed", None), ("executed", None), ("rejected", "call_limit")]
    assert step.warnings == ["calls_rejected"]


def test_argument_error_then_model_corrects(turn):
    r = turn([_calls(("c1", "search_news", {"query": "Genie 4", "days": 0})),
              _calls(("c2", "search_news", {"query": "Genie 4"})), DONE], [ANSWERED])

    expected = _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert r.answer == expected
    last = r.gather.calls[1][-1]
    assert (type(last), last.tool_call_id) == (ToolMessage, "c1")
    assert last.content.startswith("Invalid arguments: days: Input should be greater than or equal to 1\n\n")
    # The rejected call of step 1 shows nothing and finds nothing.
    assert r.events == [UNDERSTANDING, Progress("正在分析结果"), SEARCHING, FOUND, WRITING]


@pytest.mark.parametrize("beside", [[("c1", "search_news", {"query": "Gemini"})], []])
def test_arguments_that_are_not_json_are_rejected_and_the_model_corrects(turn, beside):
    unparsed = {"name": "search_news", "args": '{"query": "Genie 4", "days": 7', "id": "c2", "error": "not JSON"}
    broken = AIMessage(content="", tool_calls=_calls(*beside).tool_calls, invalid_tool_calls=[unparsed])
    r = turn([broken, _calls(("c3", "search_news", {"query": "Genie 4"})), DONE], [ANSWERED])

    assert r.answer.status == "answered"
    sent = next(m for m in r.gather.calls[1] if isinstance(m, AIMessage))
    results = [m for m in r.gather.calls[1] if isinstance(m, ToolMessage)]
    # The provider refuses a request in which a call of the assistant message has no tool message.
    sent_ids = [call["id"] for call in [*sent.tool_calls, *sent.invalid_tool_calls]]
    assert sent_ids == [m.tool_call_id for m in results] == [*(call_id for call_id, _, _ in beside), "c2"]
    assert results[-1].content.startswith(nodes.UNPARSED_ARGS_TEXT)


def test_each_step_result_ends_with_the_remaining_budget(turn):
    r = turn([_search("Genie 4"), _calls(("c2", "read_articles", {"ids": ["E1"]})), DONE], [ANSWERED],
             config=AgentConfig(max_steps=3))

    def note(step, steps_left, reads_left):
        return prompt_text.render("gather.budget", step=step, max_steps="3", steps_left=steps_left, max_calls="5",
                                  reads_left=reads_left)

    after_first, after_second = (r.gather.calls[i][-1].content for i in (1, 2))
    assert after_first.endswith("\n\n" + note("1", "2 steps", "10 reads"))
    assert after_second.endswith("\n\n" + note("2", "1 step", "9 reads") + " " + prompt_text.text("gather.last_step"))
    read_span = _spans(r.trace, "tool")[1]
    assert read_span.output["text"] == after_second


def test_failed_reads_are_refunded_in_the_budget_after_the_step(turn):
    r = turn([_search("Genie 4"),
              _calls(("c2", "read_articles", {"ids": ["E1", "E9"]}), ("c3", "read_articles", {"ids": ["E2"]})), DONE],
             [ANSWERED], config=AgentConfig(max_steps=3, max_read_articles=2))

    after_second = r.gather.calls[2][-1].content
    # c3 is prepared while c2 still holds both reads, so it is rejected; the note counts the refund of E9.
    assert after_second.startswith("The read limit of this request has been reached.\n\n")
    assert after_second.endswith(prompt_text.render(
        "gather.budget", step="2", max_steps="3", steps_left="1 step", max_calls="5", reads_left="1 read")
        + " " + prompt_text.text("gather.last_step"))


def test_model_call_failure(turn):
    r = turn([_search("Genie 4"), DONE], [TimeoutError("slow")])

    expected = Answer(status="error", text=ERROR_TEXT["zh"], tool_calls=("search_news",), process=SEARCH_ONLY,
                      request_id="r1", error_code="model_timeouterror")
    assert r.answer == expected
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND, WRITING]
    assert (r.trace.status, r.trace.error_code, r.trace.error_message) == ("error", "model_timeouterror", "slow")
    final = _spans(r.trace, "llm")[-1]
    assert (final.name, final.status, final.error_code) == ("final", "error", "model_timeouterror")
    assert r.trace.output["route"]["decision"] == "synthesize" and r.trace.output["citations"] is None


class StoppingChat(FakeChat):
    """Sets the turn's stop event on its call number `at`, as a stop that arrives while that model call runs."""

    def __init__(self, replies, stop, at=1):
        super().__init__(replies)
        self.stop = stop
        self.at = at

    def invoke(self, messages):
        if len(self.calls) + 1 == self.at:
            self.stop.set()
        return super().invoke(messages)


def _run_stoppable(turn, gather, final, stop):
    answer = run_turn(QUESTION, channel="web", request_id="r1", stop=stop, config=AgentConfig(),
                      models=(ModelHandle("gather", "fake", "g", gather), ModelHandle("final", "fake", "f", final)))
    return answer, turn.persisted[-1]


def test_stop_before_the_turn_calls_no_model(turn):
    stop = threading.Event()
    stop.set()
    gather, final = FakeChat([DONE]), FakeChat([ANSWERED])

    answer, trace = _run_stoppable(turn, gather, final, stop)

    assert answer == Answer(status="stopped", text="", request_id="r1")
    assert (gather.calls, final.calls) == ([], [])
    assert trace.status == "stopped"


def test_stop_during_a_step_skips_the_next_model_call(turn):
    stop = threading.Event()
    gather, final = StoppingChat([_search("Genie 4")], stop), FakeChat([ANSWERED])

    answer, trace = _run_stoppable(turn, gather, final, stop)

    assert answer == Answer(status="stopped", text="", tool_calls=("search_news",), process=SEARCH_ONLY,
                            request_id="r1")
    assert (len(gather.calls), final.calls) == (1, [])
    assert trace.status == "stopped"


def test_stop_during_the_last_step_skips_synthesis(turn):
    stop = threading.Event()
    gather, final = StoppingChat([_search("Genie 4"), DONE], stop, at=2), FakeChat([ANSWERED])

    answer, trace = _run_stoppable(turn, gather, final, stop)

    assert (answer.status, len(gather.calls), final.calls) == ("stopped", 2, [])
    assert trace.status == "stopped"


def test_stop_during_synthesis_drops_its_answer(turn):
    stop = threading.Event()
    gather, final = FakeChat([_search("Genie 4"), DONE]), StoppingChat([ANSWERED], stop)

    answer, trace = _run_stoppable(turn, gather, final, stop)

    assert (answer.status, answer.text, answer.sources) == ("stopped", "", ())
    assert len(final.calls) == 1
    assert trace.status == "stopped"


# 17:00 UTC on 11-09 is 11-10 in Beijing.
FOLLOWS = [
    Follow(follow_id=1, query="Genie 4", last_checked_at=datetime(2026, 11, 9, 17, 0, tzinfo=timezone.utc),
           search_query="Genie 4 world model"),
    Follow(follow_id=2, query="具身智能", last_checked_at=None, search_query="embodied AI"),
]
CHECK = _calls(("c1", "check_follows", {}))
HIT = StoryHit(lead=ARTICLE, stats=STATS, related=(), match_score=0.9)


def _follows(monkeypatch, found=FOLLOWS, hits=(), failing=()):
    """Serve the follows, and per follow query a search result: a story for those in hits, an error for those in
    failing, nothing for the rest."""
    lookups: list[tuple] = []
    monkeypatch.setattr(follows.memory, "list_follows",
                        lambda user_key, limit: lookups.append((user_key, limit)) or found)

    def search_stories(*, query, **filters):
        if query in failing:
            raise RuntimeError("search failed")
        return SearchResult(hits=[HIT] if query in hits else [], is_weak_match=False)

    monkeypatch.setattr(follows, "search_stories", search_stories)
    # Two days after the last check of FOLLOWS, so that the search reaches back to it.
    monkeypatch.setattr(follows, "now_utc", lambda: datetime(2026, 11, 11, 17, 0, tzinfo=timezone.utc))
    return lookups


def test_follow_check_turn(turn, monkeypatch):
    lookups = _follows(monkeypatch, hits=("Genie 4 world model",), failing=("embodied AI",))
    monkeypatch.setattr(registry, "run_search_news", lambda args: SearchResult(hits=[], is_weak_match=False))
    started = datetime(2026, 11, 11, 17, 0, tzinfo=timezone.utc)
    ticks = itertools.count()
    monkeypatch.setattr(turn_module, "now_utc", lambda: started + timedelta(seconds=next(ticks)))

    r = turn([_calls(("c1", "check_follows", {}), ("c2", "search_news", {"query": "具身智能"})),
              _calls(("c3", "read_articles", {"ids": ["E1"]})), DONE], [ANSWERED], user_key="tg:1",
             question="我关注的有什么新进展")

    assert lookups == [("tg:1", 20)]
    # Only the follow whose search succeeded counts as checked; c2, a search for a follow's own words, does not.
    assert (r.answer.followed_queries, r.answer.follows_checked_at) == (("Genie 4",), started)
    assert r.answer.process == Process("查看 2 个关注项，检索 1 次，阅读 1 篇报道", (
        ProcessItem("查看", "Genie 4 的新动态", "2026-11-10 以来找到 1 条新闻"),
        ProcessItem("查看", "具身智能的新动态", "检索失败"),
        ProcessItem("检索", "具身智能", "最近 14 天内没有找到"),
        READ,
    ))
    assert r.events[1] == Progress("正在查看关注项并检索", "具身智能")
    assert "follows" not in _spans(r.trace, "context")[0].output
    check = next(span for span in _spans(r.trace, "tool") if span.name == "check_follows")
    assert [(item["follow"], item["since"], item["error"]) for item in check.output["follows"]] == [
        ("Genie 4", "2026-11-09T17:00:00+00:00", None), ("具身智能", None, "RuntimeError")]
    first_result = next(m for m in r.gather.calls[1] if isinstance(m, ToolMessage))
    assert first_result.content.startswith("check_follows results: 2 follows\n"
                                           'Follow "Genie 4", since 2026-11-10, by importance: 1 story\n')
    assert 'Follow "具身智能", last 14 days: search failed: RuntimeError.' in first_result.content
    assert "Follow: Genie 4, since 2026-11-10\n" in r.final.calls[0][-1].content
    assert "reply" not in r.trace.output["route"]


def test_follow_check_turn_leaves_out_the_reports_told_before(turn, monkeypatch):
    _follows(monkeypatch)
    excluded = []

    def search_stories(**kwargs):
        excluded.append(set(kwargs["exclude_url_keys"]))
        return SearchResult(hits=[], is_weak_match=False)

    monkeypatch.setattr(follows, "search_stories", search_stories)
    messages = [
        {"role": "user", "parts": [{"text": "q"}], "id": 1, "thread_id": "t0",
         "created_at": datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)},
        {"role": "model", "parts": [{"text": "a[1]"}], "sources": [{"n": 1, "url": ARTICLE.url}], "id": 2,
         "thread_id": "t0", "created_at": datetime(2026, 11, 25, 2, 1, tzinfo=timezone.utc)},
    ]

    r = turn([CHECK, DONE], user_key="tg:1", history_reader=lambda: messages)

    assert excluded == [{"techcrunch.com/genie-4"}] * 2
    check = next(span for span in _spans(r.trace, "tool") if span.name == "check_follows")
    assert check.output["excluded"] == 1


@pytest.mark.parametrize("user_key, found, question, channel, text", [
    ("tg:1", [], "我关注的有什么新进展", "web", NO_FOLLOWS_TEXT["zh"]["web"]),
    (None, FOLLOWS, "我关注的有什么新进展", "web", NO_FOLLOWS_TEXT["zh"]["web"]),
    ("tg:1", [], "What's new with my follows?", "web", NO_FOLLOWS_TEXT["en"]["web"]),
    ("tg:1", [], "我关注的有什么新进展", "telegram", NO_FOLLOWS_TEXT["zh"]["telegram"]),
], ids=["no_follows", "no_user_key", "english", "telegram"])
def test_follow_check_without_follows_says_so(turn, monkeypatch, user_key, found, question, channel, text):
    _follows(monkeypatch, found=found)

    r = turn([CHECK], user_key=user_key, question=question, channel=channel)

    assert (r.answer.status, r.answer.text, r.answer.followed_queries, r.answer.follows_checked_at) == (
        "not_found", text, (), None)
    assert len(r.gather.calls) == 1
    assert r.trace.output["route"] == {"decision": "not_found", "tools_called": True, "citable": 0,
                                       "reply": "no_follows"}
    assert r.final.calls == []


@pytest.mark.parametrize("found, question", [
    (FOLLOWS, "我关注的有什么新进展"),
    (FOLLOWS, "Anything new?"),
    (FOLLOWS[:1], "Anything new?"),
], ids=["zh", "en", "en_one"])
def test_follow_check_without_new_reports_says_so(turn, monkeypatch, found, question):
    _follows(monkeypatch, found=found)

    r = turn([CHECK], user_key="tg:1", question=question)

    assert r.answer.status == "not_found"
    assert all(follow.query in r.answer.text for follow in found)
    assert len(r.gather.calls) == 1
    assert r.answer.followed_queries == tuple(follow.query for follow in found)
    assert r.trace.output["route"] == {"decision": "not_found", "tools_called": True, "citable": 0,
                                       "reply": "no_new_reports"}
    assert r.final.calls == []


def test_follow_check_with_a_failed_search_and_no_new_reports_is_not_found(turn, monkeypatch):
    _follows(monkeypatch, failing=("embodied AI",))

    r = turn([CHECK, DONE], user_key="tg:1")

    assert (r.answer.status, r.answer.text) == ("not_found", NOT_FOUND_TEXT["zh"])
    assert r.answer.followed_queries == ("Genie 4",)
    assert r.trace.output["route"] == {"decision": "not_found", "tools_called": True, "citable": 0}


def test_a_failed_follow_check_is_an_error(turn, monkeypatch):
    def broken(user_key, limit):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(follows.memory, "list_follows", broken)

    r = turn([CHECK, DONE], user_key="tg:1")

    assert (r.answer.status, r.answer.text, r.answer.error_code) == ("error", ERROR_TEXT["zh"], "retrieval_failed")
    assert r.trace.output["route"] == {"decision": "failed", "tools_called": True, "citable": 0}


def test_follow_check_without_new_reports_says_so_over_history_evidence(turn, monkeypatch):
    # The sources of the last answer, as when the follows are asked about twice in a row.
    monkeypatch.setattr(context, "get_conn", FakeConn)
    monkeypatch.setattr(context, "put_conn", lambda conn: None)
    monkeypatch.setattr(context, "fetch_articles_by_url_keys", lambda cur, keys: [ARTICLE])
    history = [{"role": "user", "parts": [{"text": "我关注的有什么新进展"}]},
               {"role": "model", "parts": [{"text": "Genie 4 新增了音频 [1]"}], "citation_urls": [ARTICLE.url]}]
    _follows(monkeypatch)

    r = turn([CHECK], [ANSWERED], user_key="tg:1", history=history)

    assert r.answer.status == "not_found"
    assert all(follow.query in r.answer.text for follow in FOLLOWS)
    assert r.trace.output["route"] == {"decision": "not_found", "tools_called": True, "citable": 1,
                                       "reply": "no_new_reports"}
    assert r.final.calls == []


def test_follow_check_without_new_reports_beside_evidence_of_this_turn_is_synthesized(turn, monkeypatch):
    _follows(monkeypatch)

    r = turn([_calls(("c1", "check_follows", {}), ("c2", "search_news", {"query": "Genie 4"})), DONE], [ANSWERED],
             user_key="tg:1")

    assert r.answer.status == "answered"
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": True, "citable": 1}
    assert ("\n\nReports:\nFollows without new reports: Genie 4 (since 2026-11-10), 具身智能 (last 14 days)\n\n"
            "[E1] Publisher: ") in r.final.calls[0][-1].content


def test_a_turn_without_check_follows_reads_no_follows(turn, monkeypatch):
    monkeypatch.setattr(follows.memory, "list_follows", lambda *_a: pytest.fail("follows read without check_follows"))

    r = turn([_search("Genie 4"), DONE], [ANSWERED], user_key="tg:1")

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert "follows" not in _spans(r.trace, "context")[0].output


def _reply(text, call_id="c9") -> AIMessage:
    return _calls((call_id, "reply_to_user", {"text": text}))


def test_reply_to_user_in_the_first_step_ends_the_turn(turn):
    r = turn([_reply("你说的是哪家公司？")])

    assert r.answer == Answer(status="direct", text="你说的是哪家公司？", request_id="r1")
    assert (len(r.gather.calls), r.final.calls, r.events) == (1, [], [UNDERSTANDING])
    assert r.trace.output["route"] == {"decision": "direct", "via": "reply_to_user", "tools_called": False,
                                       "citable": 0}
    (step,) = _spans(r.trace, "step")
    assert step.output == {"calls": [{"index": 0, "call_id": "c9", "name": "reply_to_user",
                                      "args": {"text": "你说的是哪家公司？"}, "disposition": "reply"}],
                           "reply": "你说的是哪家公司？"}
    assert (step.status, bool(step.finished_at_ms), step.warnings) == ("ok", True, [])


def test_reply_to_user_after_evidence_skips_synthesis_and_is_cleaned(turn):
    r = turn([_search("Genie 4"), _reply("新闻库里的报道没有提到 Genie 4 的价格[E1]。 https://techcrunch.com/genie-4 😀")],
             [ANSWERED])

    assert r.answer == Answer(status="direct", text="新闻库里的报道没有提到 Genie 4 的价格。", tool_calls=("search_news",),
                              process=SEARCH_ONLY, request_id="r1")
    assert r.final.calls == []
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND]
    assert r.trace.output["route"] == {"decision": "direct", "via": "reply_to_user", "tools_called": True,
                                       "citable": 1}


@pytest.mark.parametrize("calls, failing", [
    (_calls(("c1", "check_follows", {}), ("c2", "search_news", {"query": "不存在的产品"})), ()),
    (CHECK, ("embodied AI",)),
], ids=["beside_another_call", "failed_search"])
def test_check_follows_without_a_fixed_reply_goes_back_to_the_gather_model(turn, monkeypatch, calls, failing):
    _follows(monkeypatch, failing=failing)

    r = turn([calls, _reply("关注项要在页面上添加。")], user_key="tg:1", question="我关注的有什么新进展")

    assert (r.answer.status, r.answer.text) == ("direct", "关注项要在页面上添加。")
    assert len(r.gather.calls) == 2


def test_text_written_after_check_follows_is_still_dropped(turn, monkeypatch):
    _follows(monkeypatch, failing=("embodied AI",))

    text = AIMessage(content="你关注了 Genie 4 和具身智能。")

    r = turn([CHECK, text, text], user_key="tg:1")

    assert (r.answer.status, r.answer.text) == ("not_found", NOT_FOUND_TEXT["zh"])
    # The first text is returned to the model once; the same text written again is dropped.
    assert len(r.gather.calls) == 3
    assert [step.output.get("reply") for step in _spans(r.trace, "step")] == [None, None, text.content]


RETURNED = HumanMessage(prompt_text.text("gather.text_returned"))


def test_text_after_a_tool_call_is_returned_and_the_model_replies(turn):
    text = AIMessage(content="Genie 4 新增了音频。")

    r = turn([_search("Genie 4"), text, _reply("新闻库里的报道没有提到 Genie 4 的价格。")], [ANSWERED])

    assert r.answer == Answer(status="direct", text="新闻库里的报道没有提到 Genie 4 的价格。", tool_calls=("search_news",),
                              process=SEARCH_ONLY, request_id="r1")
    assert r.final.calls == []
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND]
    assert r.gather.calls[2] == [*r.gather.calls[1], text, RETURNED]
    steps = _spans(r.trace, "step")
    assert [step.attributes["step"] for step in steps] == [1, 2, 3]
    assert (steps[1].output, steps[1].warnings) == ({"calls": [], "returned": "Genie 4 新增了音频。"}, ["text_returned"])
    assert (steps[2].output["reply"], steps[2].warnings) == ("新闻库里的报道没有提到 Genie 4 的价格。", [])
    assert all(step.status == "ok" and step.finished_at_ms for step in steps)
    assert [span.parent_id for span in _spans(r.trace, "llm")] == [step.span_id for step in steps]
    assert r.trace.output["route"] == {"decision": "direct", "via": "reply_to_user", "tools_called": True,
                                       "citable": 1}


def test_done_after_returned_text_hands_over_to_synthesis(turn):
    r = turn([_search("Genie 4"), AIMessage(content="已完成阅读。"), DONE], [ANSWERED], config=AgentConfig(max_steps=3))

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert len(r.gather.calls) == 3 and len(r.final.calls) == 1
    assert _spans(r.trace, "step")[2].output == {"calls": [], "reply": "DONE"}
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": True, "citable": 1}
    assert r.trace.all_warnings() == ["text_returned"]


def test_tool_call_after_returned_text_runs_and_steps_go_on(turn):
    text = AIMessage(content="我先读一下全文。")

    r = turn([_search("Genie 4"), text, _calls(("c2", "read_articles", {"ids": ["E1"]})), AIMessage(content="读完了。")],
             [ANSWERED])

    assert r.answer == _answered(tool_calls=("search_news", "read_articles"), process=SEARCH_AND_READ)
    assert r.gather.calls[3][:len(r.gather.calls[2])] == r.gather.calls[2]
    assert r.gather.calls[3][-1].content.endswith("\n\n" + prompt_text.render(
        "gather.budget", step="3", max_steps="5", steps_left="2 steps", max_calls="5", reads_left="9 reads"))
    assert BODY in r.gather.calls[3][-1].content
    # Text written again after the next tool call is not returned a second time.
    assert len(r.gather.calls) == 4
    steps = _spans(r.trace, "step")
    assert [step.attributes["step"] for step in steps] == [1, 2, 3, 4]
    assert [step.warnings for step in steps] == [[], ["text_returned"], [], []]
    assert steps[3].output == {"calls": [], "reply": "读完了。"}
    assert r.trace.output["evidence"][0]["upgraded"] == [{"step": 3, "call": 0, "level": "fulltext"}]
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": True, "citable": 1}


def test_text_in_the_last_step_is_not_returned(turn):
    r = turn([_search("Genie 4"), AIMessage(content="Genie 4 新增了音频。")], [ANSWERED], config=AgentConfig(max_steps=2))

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert len(r.gather.calls) == 2
    assert _spans(r.trace, "step")[1].output == {"calls": [], "reply": "Genie 4 新增了音频。"}
    assert r.trace.all_warnings() == []


def test_done_after_a_tool_call_is_not_returned(turn):
    r = turn([_search("Genie 4"), AIMessage(content=" DONE\n")], [ANSWERED])

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert len(r.gather.calls) == 2
    assert r.trace.all_warnings() == []


def test_stop_during_the_returned_step_skips_the_next_model_call(turn):
    stop = threading.Event()
    gather = StoppingChat([_search("Genie 4"), AIMessage(content="Genie 4 新增了音频。"), _reply("placeholder")], stop,
                          at=2)

    answer, trace = _run_stoppable(turn, gather, FakeChat([ANSWERED]), stop)

    assert (answer.status, len(gather.calls)) == ("stopped", 2)
    assert trace.status == "stopped"


def test_other_calls_beside_reply_to_user_are_neither_checked_nor_run(turn, monkeypatch):
    searched, states = [], []
    monkeypatch.setattr(registry, "run_search_news", lambda args: searched.append(args))
    monkeypatch.setattr("agent.turn.TurnState",
                        lambda **kwargs: states.append(registry.TurnState(**kwargs)) or states[-1])

    r = turn([_calls(("c1", "search_news", {"query": "Genie 4"}), ("c2", "read_articles", {"ids": ["E1"]}),
                     ("c3", "search_news", {"query": "Genie 4", "days": 0}), ("c4", "reply_to_user", {"text": " "}),
                     ("c5", "reply_to_user", {"text": "你想了解 Genie 4 的哪方面？"}),
                     ("c6", "reply_to_user", {"text": "第二条回复"}))])

    assert r.answer == Answer(status="direct", text="你想了解 Genie 4 的哪方面？", request_id="r1")
    assert (searched, _spans(r.trace, "tool"), r.events) == ([], [], [UNDERSTANDING])
    assert (states[0].read_count, states[0].seen_calls) == (0, set())
    (step,) = _spans(r.trace, "step")
    assert [(call["call_id"], call["disposition"], call.get("reason")) for call in step.output["calls"]] == [
        ("c1", "skipped", None), ("c2", "skipped", None), ("c3", "skipped", None), ("c4", "skipped", None),
        ("c5", "reply", None), ("c6", "skipped", None)]
    assert step.output["reply"] == "你想了解 Genie 4 的哪方面？"
    assert (step.status, bool(step.finished_at_ms), step.warnings) == ("ok", True, [])
    assert r.trace.output["route"] == {"decision": "direct", "via": "reply_to_user", "tools_called": False,
                                       "citable": 0}


def test_invalid_reply_to_user_is_rejected_and_the_model_corrects(turn):
    r = turn([_calls(("c1", "reply_to_user", {"text": "  "}), ("c2", "search_news", {"query": "Genie 4"})),
              _calls(("c3", "reply_to_user", {"text": "你好", "tone": "warm"})), _reply("你想了解 Genie 4 的哪方面？")],
             [ANSWERED])

    assert r.answer == Answer(status="direct", text="你想了解 Genie 4 的哪方面？", tool_calls=("search_news",),
                              process=SEARCH_ONLY, request_id="r1")
    first, second = (next(m for m in r.gather.calls[i] if isinstance(m, ToolMessage) and m.tool_call_id == call_id)
                     for i, call_id in ((1, "c1"), (2, "c3")))
    assert first.content == "Invalid arguments: text: Value error, text must not be blank"
    assert second.content.startswith("Invalid arguments: tone: Extra inputs are not permitted\n\n")
    steps = _spans(r.trace, "step")
    assert [[(call["disposition"], call.get("reason")) for call in step.output["calls"]] for step in steps] == [
        [("rejected", "invalid_args"), ("executed", None)], [("rejected", "invalid_args")], [("reply", None)]]
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND, Progress("正在分析结果")]
    assert r.trace.output["route"] == {"decision": "direct", "via": "reply_to_user", "tools_called": True,
                                       "citable": 1}


def _done(*calls, content="DONE") -> AIMessage:
    return AIMessage(content=content, tool_calls=_calls(*calls).tool_calls)


def _cited_history(monkeypatch) -> list[dict]:
    """A past answer citing ARTICLE, which the context registers as history evidence."""
    monkeypatch.setattr(context, "get_conn", FakeConn)
    monkeypatch.setattr(context, "put_conn", lambda conn: None)
    monkeypatch.setattr(context, "fetch_articles_by_url_keys", lambda cur, keys: [ARTICLE])
    return [{"role": "user", "parts": [{"text": "Genie 4 有什么新功能？"}]},
            {"role": "model", "parts": [{"text": "Genie 4 新增了音频 [1]"}], "citation_urls": [ARTICLE.url]}]


@pytest.mark.parametrize("args", [{"text": "placeholder"}, {"text": "  "}, {"text": "你好", "tone": "warm"}],
                         ids=["valid", "blank", "extra_field"])
def test_done_beside_reply_to_user_after_evidence_hands_over_to_synthesis(turn, args):
    r = turn([_search("Genie 4"), _done(("c9", "reply_to_user", args))], [ANSWERED])

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert r.events == [UNDERSTANDING, SEARCHING, FOUND, WRITING]
    assert len(r.final.calls) == 1
    assert _spans(r.trace, "step")[1].output == {
        "calls": [{"index": 0, "call_id": "c9", "name": "reply_to_user", "args": args, "disposition": "dropped"}],
        "reply": "DONE"}
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": True, "citable": 1}


def test_other_calls_beside_done_and_reply_to_user_are_not_run(turn):
    r = turn([_search("Genie 4"),
              _done(("c2", "read_articles", {"ids": ["E1"]}), ("c3", "search_news", {"query": "Veo"}),
                    ("c4", "reply_to_user", {"text": "placeholder"}), content="\nDONE ")], [ANSWERED])

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    assert [span.name for span in _spans(r.trace, "tool")] == ["search_news"]
    assert r.trace.output["evidence"][0]["level"] == "summary"
    step = _spans(r.trace, "step")[1]
    assert [(call["call_id"], call["disposition"]) for call in step.output["calls"]] == [
        ("c2", "dropped"), ("c3", "dropped"), ("c4", "dropped")]
    assert step.output["reply"] == "\nDONE "
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": True, "citable": 1}


def test_done_beside_other_calls_runs_them(turn):
    r = turn([_done(("c1", "search_news", {"query": "Genie 4"})), DONE], [ANSWERED])

    assert r.answer == _answered(tool_calls=("search_news",), process=SEARCH_ONLY)
    step = _spans(r.trace, "step")[0]
    assert [call["disposition"] for call in step.output["calls"]] == ["executed"]
    assert "reply" not in step.output


def test_done_in_the_first_step_rewrites_from_the_reports_of_the_last_answer(turn, monkeypatch):
    r = turn([DONE], [ANSWERED], history=_cited_history(monkeypatch), question="把上一个回答翻译成英文")

    assert r.answer == _answered()
    assert r.events == [UNDERSTANDING, WRITING]
    last = r.final.calls[0][-1].content
    assert "\n\nReports:\n[E1] Publisher: " in last and "\nTitle: Genie 4 adds audio\n" in last
    assert _spans(r.trace, "step")[0].output == {"calls": [], "reply": "DONE"}
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": False, "citable": 1}


@pytest.mark.parametrize("question, language", [(QUESTION, "zh"), ("What's new with Genie 4?", "en")],
                         ids=["zh", "en"])
def test_done_in_the_first_step_without_history_evidence_is_the_fallback_reply(turn, question, language):
    r = turn([DONE], question=question)

    assert r.answer == Answer(status="direct", text=GREETING_TEXT[language], request_id="r1")
    assert r.final.calls == []
    assert r.trace.output["route"] == {"decision": "direct", "via": "text", "tools_called": False, "citable": 0}


@pytest.mark.parametrize("content, text", [("DONE", "placeholder"), ("", " DONE\n")],
                         ids=["done_written", "done_replied"])
def test_done_beside_reply_to_user_in_the_first_step_rewrites_from_history_evidence(turn, monkeypatch, content, text):
    r = turn([_done(("c9", "reply_to_user", {"text": text}), content=content)], [ANSWERED],
             history=_cited_history(monkeypatch))

    assert r.answer == _answered()
    assert len(r.final.calls) == 1
    assert [call["disposition"] for call in _spans(r.trace, "step")[0].output["calls"]] == ["dropped"]
    assert r.trace.output["route"] == {"decision": "synthesize", "tools_called": False, "citable": 1}


def test_done_beside_reply_to_user_in_the_first_step_without_history_evidence_is_the_fallback_reply(turn):
    r = turn([_done(("c9", "reply_to_user", {"text": "placeholder"}), content="DONE\n")])

    assert r.answer == Answer(status="direct", text=GREETING_TEXT["zh"], request_id="r1")
    assert r.final.calls == []
    assert r.trace.output["route"] == {"decision": "direct", "via": "text", "tools_called": False, "citable": 0}


def test_text_in_the_first_step_is_a_direct_reply_over_history_evidence(turn, monkeypatch):
    r = turn([AIMessage(content="DONE。上一个回答已经是中文。")], history=_cited_history(monkeypatch))

    assert r.answer == Answer(status="direct", text="DONE。上一个回答已经是中文。", request_id="r1")
    assert r.final.calls == []
    assert r.trace.output["route"] == {"decision": "direct", "via": "text", "tools_called": False, "citable": 1}
