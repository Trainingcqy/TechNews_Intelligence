import json
import re
import subprocess
from dataclasses import replace
from datetime import datetime, timezone

import pytest

import eval.judge as judge
from agent.evidence import EvidenceRegistry, render_for_synthesis
from agent.types import Article, StoryStats
from eval.cases import Ask, Case, Check
from eval.judge import (
    SCHEMAS,
    Reply,
    Statement,
    check_output,
    classify,
    current,
    judge_run,
    rubric_input,
    rubric_request,
    split_brief,
    split_statements,
)
from eval.records import read_jsonl

ARTICLE = Article(
    article_id=1, url="https://a.com/1", title="Nvidia revenue rises", summary="营收增长。",
    topics=("ai",), kind="news", publisher="Reuters", publisher_kind="media",
    published_at=datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc),
    searchable_at=datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc), body_level="full", story_id=5,
)


def _texts(text: str) -> list[tuple[str, tuple[int, ...]]]:
    statements = split_statements(text)
    assert [s.index for s in statements] == list(range(len(statements)))
    return [(s.text, s.cites) for s in statements]


def test_split_statements_paragraph_sentences():
    text = ("营收上涨 5%。[1][2] 利润下降！[3]他说：“会继续投入。”[2][1][2] 真的吗？！对吗？最后没有句号\n"
            "第二行 rose 3.5% to $4.2 billion. Then he said \"fine.\" [4] U.S. sales grew.[12] Done!Yes?Ok.\n"
            "\n"
            "版本 3.5 发布\n"
            "\n"
            "下一段。")
    assert _texts(text) == [
        ("营收上涨 5%。[1][2]", (1, 2)),
        ("利润下降！[3]", (3,)),
        ("他说：“会继续投入。”[2][1][2]", (2, 1)),
        ("真的吗？！", ()),
        ("对吗？", ()),
        ("最后没有句号\n第二行 rose 3.5% to $4.2 billion. Then he said \"fine.\" [4]", (4,)),
        ("U.S.", ()),
        ("sales grew.[12]", (12,)),
        ("Done!", ()),
        ("Yes?", ()),
        ("Ok.", ()),
        ("版本 3.5 发布", ()),
        ("下一段。", ()),
    ]


def test_period_inside_a_chinese_sentence_does_not_end_it():
    text = ("首席执行官 Nicholas H. Adler 表示合作进入新阶段 [1]。董事长 Harvey C. Jones 与 John A. Smith 出席。"
            "《The two weeks that rocked U.S. capitalism》一文提到此事 [2]。他说：“We make no promises.” [3] 随后离场。"
            "定于 Jan. 20 开始")
    assert _texts(text) == [
        ("首席执行官 Nicholas H. Adler 表示合作进入新阶段 [1]。", (1,)),
        ("董事长 Harvey C. Jones 与 John A. Smith 出席。", ()),
        ("《The two weeks that rocked U.S. capitalism》一文提到此事 [2]。", (2,)),
        ("他说：“We make no promises.” [3] 随后离场。", (3,)),
        ("定于 Jan. 20 开始", ()),
    ]
    # A piece without Chinese text still ends at its period.
    assert _texts("公司称：It rose 3.5%. Sales grew. Done.") == [
        ("公司称：It rose 3.5%. Sales grew.", ()), ("Done.", ())]
    assert _texts("It rose. 营收上涨。") == [("It rose.", ()), ("营收上涨。", ())]
    # Full-width punctuation alone marks Chinese text, and a piece left open at the end is kept.
    assert _texts("Nvidia（NASDAQ: NVDA）said Jan. 20 was final. Done.") == [
        ("Nvidia（NASDAQ: NVDA）said Jan. 20 was final.", ()), ("Done.", ())]
    assert _texts("董事长是 Harvey C.") == [("董事长是 Harvey C.", ())]


def test_split_statements_blocks():
    text = "\n".join([
        "# 概况",
        "#5 号提案通过。第二句。",
        "引言没有句号",
        "- 第一项。同一项的第二句[1]。",
        "  续行[2]",
        "  - 子项",
        "不缩进的段落。",
        "* 星号项",
        "+ 加号项",
        "1. 编号项。还是一项。",
        "2) 括号编号",
        "",
        "3.5 版本已发布。价格不变。",
        "",
        "  缩进段落。第二句。",
        "前一段没有句号",
        "### 小节",
        "后一段",
        "| 公司 | 金额 |",
        "| :--- | ---: |",
        "| A | 1[1] |",
        "| -3% | 2 |",
        "表后",
        "| 无表头 | 3 |",
    ])
    headers = [s.header for s in split_statements(text)]
    assert headers[16:] == ["| 公司 | 金额 |", "| 公司 | 金额 |", None, None] and not any(headers[:16])
    assert _texts(text) == [
        ("#5 号提案通过。", ()),
        ("第二句。", ()),
        ("引言没有句号", ()),
        ("第一项。同一项的第二句[1]。\n续行[2]", (1, 2)),
        ("子项", ()),
        ("不缩进的段落。", ()),
        ("星号项", ()),
        ("加号项", ()),
        ("编号项。还是一项。", ()),
        ("括号编号", ()),
        ("3.5 版本已发布。", ()),
        ("价格不变。", ()),
        ("缩进段落。", ()),
        ("第二句。", ()),
        ("前一段没有句号", ()),
        ("后一段", ()),
        ("| A | 1[1] |", (1,)),
        ("| -3% | 2 |", ()),
        ("表后", ()),
        ("| 无表头 | 3 |", ()),
    ]


def test_split_brief_round_trip():
    registry = EvidenceRegistry()
    stats = StoryStats(story_id=5, report_count=4, publisher_count=3, publisher_kinds=("media",),
                       first_at=ARTICLE.published_at, last_at=ARTICLE.published_at)
    registry.add_article(ARTICLE, "summary", stats)
    registry.add_article(replace(ARTICLE, article_id=2, url="https://a.com/2"), "listed")
    registry.add_article(replace(ARTICLE, article_id=3, url="https://a.com/3", body_level="excerpt"), "summary")
    registry.add_article(replace(ARTICLE, article_id=4, url="https://a.com/4", title="Full"), "listed")
    registry.set_fulltext("E4", "First paragraph.\n\nSecond paragraph cites [E1] Title: x.\n", 60, False)
    for n in range(5, 12):
        registry.add_article(replace(ARTICLE, article_id=n, url=f"https://a.com/{n}"), "summary")
    registry.follows_without_news = ["OpenAI"]
    brief, _ = render_for_synthesis(registry, 100_000)

    entries = split_brief(brief)

    assert list(entries) == ["E1", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10", "E11"]
    assert brief == "Follows without new reports: OpenAI\n\n" + "\n\n".join(entries.values())
    assert entries["E4"].endswith("cites [E1] Title: x.\n")


def _first(*verdicts: tuple[bool, bool]) -> dict:
    return {"statements": [{"index": i, "factual": f, "supported": s, "missing": [], "evidence": ""}
                           for i, (f, s) in enumerate(verdicts)]}


def test_classify():
    statements = [Statement(i, "s", ()) for i in range(5)]
    support = _first((False, False), (True, True), (True, False), (True, False), (False, True))
    recheck = {"statements": [{"index": 3, "found": False, "reports": [], "evidence": ""},
                              {"index": 2, "found": True, "reports": ["E2"], "evidence": "e"}]}
    assert classify(statements, support, recheck) == [
        "not_factual", "supported", "miscited", "unsupported", "not_factual"]
    assert classify(statements[:2], support, None) == ["not_factual", "supported"]


def test_check_output_indices():
    def output(facts, forbidden=()):
        return {name: [{"index": i, "stated": True, "quote": ""} for i in indices]
                for name, indices in (("facts", facts), ("forbidden", forbidden))}

    def check(judged, facts, forbidden=()):
        return check_output(judged, SCHEMAS["facts"], {"facts": facts, "forbidden": list(forbidden)})

    assert check(output([2, 0, 1]), [0, 1, 2]) is None
    assert check(output([0, 1]), [0, 1, 2])
    assert check(output([0, 1, 2, 3]), [0, 1, 2])
    assert check(output([0, 1, 1, 2]), [0, 1, 2])
    assert check(output([0, 1, 2]), [0, 1, 3])
    assert check(output([0], [1]), [0], [0])


def test_check_output_shape():
    item = {"index": 1, "factual": True, "supported": False, "missing": ["x"], "evidence": ""}
    assert check_output({"statements": [item]}, SCHEMAS["support"], {"statements": [1]}) is None
    assert check_output({"answer": False, "quote": ""}, SCHEMAS["rubric"], None) is None
    for bad in [
        [],
        {},
        {"statements": {}},
        {"statements": [3]},
        {"statements": [{k: v for k, v in item.items() if k != "index"}]},
        {"statements": [{**item, "index": "1"}]},
        {"statements": [{**item, "index": True}]},
        {"statements": [{**item, "factual": "yes"}]},
        {"statements": [{**item, "missing": [1]}]},
        {"statements": [{**item, "evidence": None}]},
    ]:
        assert check_output(bad, SCHEMAS["support"], {"statements": [1]}), bad


BRIEF = "[E1] Title: A\nSummary: a\n\n[E2] Title: B\nSummary: b"


def _turn(case: str, rep: int = 0, turn: int = 0, **fields) -> dict:
    record = {"case": case, "rep": rep, "turn": turn, "request_id": f"{case}/{rep}/{turn}", "status": "answered",
              "degraded": False, "clock": "2026-12-01T23:54:51+08:00",
              "text": "甲上涨 5%。[1]\n\n| 项目 | 变化 |\n| --- | --- |\n| 乙 | 下降[1] |\n\n以上是概况。",
              "sources": [{"n": 1}], "brief": BRIEF, "citations": {"cited": {"E1": 1}}}
    return {**record, **fields}


def _write(path, records):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


def _judged(turn: dict) -> list[dict]:
    """The statements of a turn as a first round records them."""
    statements = split_statements(turn["text"])
    cited = judge.cited_reports(turn, statements)
    return [{"index": s.index, "text": s.text, "header": s.header, "cites": cited[s.index]} for s in statements]


class FakeJudge:
    def __init__(self, support=None, indices=None):
        self.calls = []
        self.support = support or _first((True, True), (True, False), (False, False))
        self.indices = indices

    def __call__(self, instructions, material, schema, *, model, effort):
        kind = next(name for name, s in judge.SCHEMAS.items() if s is schema)
        self.calls.append((kind, material))
        if kind == "support":
            output = self.support
        elif kind == "recheck":
            output = {"statements": [{"index": int(i), "found": True, "reports": ["E2"], "evidence": "b"}
                                     for i in re.findall(r"^Statement (\d+):", material, re.M)]}
        elif kind == "facts":
            output = {"facts": [{"index": i, "stated": True, "quote": ""} for i in self.indices or [0]],
                      "forbidden": []}
        else:
            output = {"answer": True, "quote": ""}
        return Reply(output, model, 10, 0.01, None)


def test_first_round_decides_recheck(tmp_path):
    _write(tmp_path / "turns.jsonl", [_turn("fact-01"), _turn("fact-02")])
    # Statement 1 cites a report that lacks two parts; statement 2 states news facts and cites nothing.
    support = _first((True, True), (True, False), (True, False))
    support["statements"][1]["missing"] = ["乙下降", "下降的原因"]
    support["statements"][2]["missing"] = ["The statement cites no report."]
    fake = FakeJudge(support=support)

    counts = judge_run(tmp_path, questions={"fact-01": {}}, workers=1, call=fake)

    assert counts == {"ok": 2, "failed": 0}
    (_, first), (_, second) = fake.calls
    row = "Statement 1: | 乙 | 下降[1] |\nTable header: | 项目 | 变化 |\n"
    assert "Statement 0: 甲上涨 5%。[1]\nCited reports: E1\n" in first and row + "Cited reports: E1\n" in first
    assert "Statement 2: 以上是概况。\nCited reports: none\n" in first
    assert "[E1] Title: A" in first and "[E2]" not in first
    # The second round is asked about what the first did not find, against every report.
    assert row + "Not found:\n- 乙下降\n- 下降的原因\n\n" in second
    assert "Statement 2: 以上是概况。\nNot found:\n- every news fact of the statement\n\nReports:" in second
    assert "Statement 0" not in second and "Cited reports" not in second and "[E2] Title: B" in second
    records = list(read_jsonl(tmp_path / "judgments.jsonl"))
    assert [(r["kind"], r["key"], r["input"].get("statements")) for r in records][1] == (
        "support", "recheck", [{"index": 1, "missing": ["乙下降", "下降的原因"]}, {"index": 2, "missing": []}])
    fake = FakeJudge()
    judge_run(tmp_path, questions={"fact-01": {}}, workers=1, call=fake)
    assert fake.calls == []

    _write(tmp_path / "judgments.jsonl", [])
    fake = FakeJudge(support=_first((True, True), (True, True), (False, False)))
    judge_run(tmp_path, questions={"fact-01": {}}, workers=1, call=fake)
    assert [kind for kind, _ in fake.calls] == ["support"]


def test_resume_skips_finished_judgments(tmp_path):
    question = {"facts": [{"text": "甲上涨 5%"}], "forbidden": []}
    _write(tmp_path / "turns.jsonl", [
        _turn("fact-01"),
        _turn("fact-01", rep=1),
        _turn("fact-01", rep=2, status="error"),
        _turn("fact-01", rep=3, degraded=True),
        _turn("fact-01", rep=4, status="stopped"),
    ])
    support = {"case": "fact-01", "rep": 0, "turn": 0, "request_id": "fact-01/0/0", "key": "support", "error": None,
               "input": {"statements": _judged(_turn("fact-01"))},
               "output": _first((True, True), (True, False), (False, False))}
    facts = {"facts": ["甲上涨 5%"], "forbidden": []}
    _write(tmp_path / "judgments.jsonl", [
        support,
        {**support, "rep": 1, "request_id": "fact-01/1/0", "key": "facts", "input": facts, "output": {}},
        {**support, "key": "facts", "input": facts, "error": "timeout", "output": None},
        {**support, "rep": 1, "request_id": "replaced"},
    ])
    fake = FakeJudge()

    judge_run(tmp_path, questions={"fact-01": question}, workers=1, call=fake)

    assert sorted(kind for kind, _ in fake.calls) == ["facts", "recheck", "recheck", "support"]
    second = {**support, "key": "recheck", "input": {"statements": [{"index": 1, "missing": []}]}}
    _write(tmp_path / "judgments.jsonl", [support, second])
    fake = FakeJudge()
    judge_run(tmp_path, questions={"fact-01": question}, workers=1, call=fake)
    assert sorted(kind for kind, _ in fake.calls) == ["facts", "facts", "recheck", "support"]


def test_current_drops_judgments_of_something_else_than_would_be_sent_now():
    a, b = _turn("fact-01"), _turn("fact-02")
    statements = _judged(a)
    first = _first((True, True), (True, False), (False, False))  # statement 1 goes to the second round
    first["statements"][1]["missing"] = ["乙下降"]
    asked = {"statements": [{"index": 1, "missing": ["乙下降"]}]}

    def record(turn, key, judged, output=first, error=None):
        return {"case": turn["case"], "request_id": turn["request_id"], "key": key, "input": judged,
                "output": output, "error": error}

    fitting = [record(a, "support", {"statements": statements}), record(a, "recheck", asked),
               record(a, "facts", {})]
    assert current(fitting, [a, b]) == fitting
    # The first round judged other statements than the splitter gives now: it goes, and its second round with it.
    other = [{**statements[0], "text": "甲上涨 5%。"}, *statements[1:]]
    stale = [record(b, "support", {"statements": other}), record(b, "recheck", asked), record(b, "facts", {})]
    assert current(stale, [a, b]) == stale[2:]
    # A second round asked about something else than the first round leaves open goes alone: other statements,
    # other parts, or the statements without their parts as an earlier version asked.
    for left in ([{"index": 0, "missing": []}, *asked["statements"]], [{"index": 1, "missing": ["乙"]}], [1]):
        assert current([fitting[0], record(a, "recheck", {"statements": left})], [a, b]) == fitting[:1]
    # A statement that cites no report is open as a whole, whatever the first round wrote about it.
    uncited = _first((True, True), (True, True), (True, False))
    uncited["statements"][2]["missing"] = ["The statement cites no report."]
    whole = [record(a, "support", {"statements": statements}, output=uncited),
             record(a, "recheck", {"statements": [{"index": 2, "missing": []}]})]
    assert current(whole, [a, b]) == whole
    # A failed judgment pairs nothing with anything and stays.
    failed = [record(a, "support", {"statements": statements}, output=None, error="timeout"),
              record(b, "support", {"statements": other}, output=None, error="timeout")]
    assert current(failed, [a, b]) == failed
    # A facts judgment made on other key facts or forbidden content than the question has now goes.
    question = {"facts": [{"text": "甲上涨 5%"}], "forbidden": ["乙上涨"]}
    kept = record(a, "facts", {"facts": ["甲上涨 5%"], "forbidden": ["乙上涨"]})
    edited = [record(b, "facts", {"facts": ["11 月 23 日，甲上涨 5%"], "forbidden": ["乙上涨"]}),
              record(_turn("fact-03"), "facts", {"facts": ["甲上涨 5%"], "forbidden": []})]
    turns = [a, b, _turn("fact-03")]
    assert current([kept, *edited], turns, dict.fromkeys(("fact-01", "fact-02", "fact-03"), question)) == [kept]
    assert current([kept, *edited], turns, {"fact-01": question}) == [kept, *edited]
    assert current([kept, *edited], turns) == [kept, *edited]


def test_current_drops_rubric_judgments_of_another_question_than_the_check_asks_now():
    first, second = _turn("c"), _turn("c", turn=1)
    cases = {"c": Case("c", "g", (Ask("问", checks=(Check("named", rubric="现在的问题"),)),))}

    def rubric(turn, name, question):
        return {"kind": "rubric", "case": "c", "turn": turn["turn"], "request_id": turn["request_id"],
                "key": f"rubric:{name}", "input": {"question": question}, "output": {"answer": True, "quote": ""},
                "error": None}

    kept = rubric(first, "named", "现在的问题")
    # Left by a check that was removed, and by an ask that the scenario no longer has.
    gone = [rubric(first, "removed", "现在的问题"), rubric(second, "named", "现在的问题")]
    reworded = rubric(first, "named", "改写前的问题")
    assert current([kept, *gone], [first, second], cases=cases) == [kept]
    assert current([reworded], [first], cases=cases) == []
    assert current([reworded, *gone], [first, second], cases={}) == [reworded, *gone]
    assert current([reworded, *gone], [first, second]) == [reworded, *gone]


def test_a_rubric_is_judged_again_after_its_question_changed(tmp_path):
    def cases(question):
        return {"c": Case("c", "g", (Ask("问", checks=(Check("named", rubric=question),)),))}

    _write(tmp_path / "turns.jsonl", [_turn("c")])
    judge_run(tmp_path, cases=cases("改写前的问题"), call=FakeJudge())
    fake = FakeJudge()

    judge_run(tmp_path, cases=cases("现在的问题"), call=fake)

    ((kind, material),) = fake.calls
    assert kind == "rubric" and material.endswith("Question: 现在的问题")
    fake = FakeJudge()
    judge_run(tmp_path, cases=cases("现在的问题"), call=fake)
    assert fake.calls == []


def test_facts_are_judged_again_after_the_gold_changed(tmp_path):
    _write(tmp_path / "turns.jsonl", [_turn("event-01", sources=[])])
    judge_run(tmp_path, questions={"event-01": {"facts": [{"text": "11 月 23 日，甲上涨 5%"}]}}, call=FakeJudge())
    edited = {"event-01": {"facts": [{"text": "甲上涨 5%"}]}}
    fake = FakeJudge()

    judge_run(tmp_path, questions=edited, call=fake)

    ((kind, material),) = fake.calls
    assert kind == "facts" and "Key fact 0: 甲上涨 5%\n" in material
    fake = FakeJudge()
    judge_run(tmp_path, questions=edited, call=fake)
    assert fake.calls == []


def test_a_support_judgment_on_other_statements_is_made_again(tmp_path):
    turn = _turn("fact-01")
    _write(tmp_path / "turns.jsonl", [turn])
    _write(tmp_path / "judgments.jsonl", [
        {"case": "fact-01", "rep": 0, "turn": 0, "request_id": turn["request_id"], "key": "support", "error": None,
         "input": {"statements": [{"index": 0, "text": "按另一种规则切出的陈述", "header": None, "cites": ["E1"]}]},
         "output": _first((True, True))}])
    fake = FakeJudge()

    judge_run(tmp_path, questions={"fact-01": {}}, workers=1, call=fake)

    assert [kind for kind, _ in fake.calls] == ["support", "recheck"]


def test_invalid_output_fails_only_its_item(tmp_path):
    _write(tmp_path / "turns.jsonl", [_turn("fact-01"), _turn("fact-02", sources=[])])
    questions = {"fact-01": {"facts": [{"text": "a"}, {"text": "b"}]},
                 "fact-02": {"facts": [{"text": "a"}, {"text": "b"}, {"text": "c"}]}}
    no_factual = {"statements": [{"index": i, "supported": True, "missing": [], "evidence": ""} for i in range(3)]}
    fake = FakeJudge(support=no_factual, indices=[0, 1])

    counts = judge_run(tmp_path, questions=questions, workers=1, call=fake)

    assert counts == {"ok": 1, "failed": 2}
    assert [kind for kind, _ in fake.calls] == ["support", "facts", "facts"]
    records = list(read_jsonl(tmp_path / "judgments.jsonl"))
    assert [(r["case"], r["key"], r["output"] is None, bool(r["error"])) for r in records] == [
        ("fact-01", "support", True, True), ("fact-01", "facts", False, False), ("fact-02", "facts", True, True)]


def test_only_selects_cases_by_any_prefix(tmp_path):
    cases = ("fact-01", "fact-12", "none-01", "event-01")
    _write(tmp_path / "turns.jsonl", [_turn(case, sources=[]) for case in cases])

    judge_run(tmp_path, questions={case: {"facts": [{"text": "a"}]} for case in cases}, only=["fact-1", "none"],
              call=FakeJudge())

    assert sorted(r["case"] for r in read_jsonl(tmp_path / "judgments.jsonl")) == ["fact-12", "none-01"]


def test_rubric_follows_the_ask_of_the_turn(tmp_path):
    case = Case(id="B1", group="B", steps=(
        Ask("第一问", checks=(Check("a", rubric="问题一"),)),
        Ask("第二问", checks=(Check("b", rubric="问题二 {today}"), Check("c", run=lambda turn, earlier: None))),
    ))
    _write(tmp_path / "turns.jsonl", [_turn("B1", turn=1, sources=[]), _turn("B2")])
    fake = FakeJudge()

    judge_run(tmp_path, cases={"B1": case}, call=fake)

    ((kind, material),) = fake.calls
    # The judge reads the day the turn ran on; the record keeps the question as the check words it.
    assert kind == "rubric" and material.endswith("Question: 问题二 Tuesday 2026-12-01")
    record = next(read_jsonl(tmp_path / "judgments.jsonl"))
    assert (record["key"], record["input"]) == ("rubric:b", {"question": "问题二 {today}"})
    fake = FakeJudge()
    judge_run(tmp_path, cases={"B1": case}, call=fake)
    assert fake.calls == []


def test_rubric_request_fills_in_the_day_of_the_turn_and_the_week_after_it():
    question = "Asked on {today}; next week is {next_week}."
    request = rubric_request("答", question, "2026-12-01T23:54:51+08:00")
    assert request.material == ("Reply:\n\n答\n\nQuestion: Asked on Tuesday 2026-12-01; next week is Monday 2026-12-07 to "
                                "Sunday 2026-12-13.")
    assert request.input == rubric_input(question)
    # Asked on a Sunday, next week starts the day after. 17:00 UTC on that Sunday is Monday in the default zone.
    assert "is Monday 2026-12-07 to Sunday 2026-12-13." in rubric_request("答", question, "2026-12-06T12:00:00+08:00").material
    assert "is Monday 2026-12-14 to Sunday 2026-12-20." in rubric_request("答", question, "2026-12-06T17:00:00+00:00").material


SUCCESS = {"is_error": False, "structured_output": {"answer": True, "quote": "q"}, "total_cost_usd": 0.006936,
           "modelUsage": {"claude-sonnet-5-5": {"costUSD": 0.006936}}, "duration_ms": 1810, "subtype": "success"}


def _fake_run(returncode=0, stdout="", stderr="", raises=None):
    seen = {}

    def run(command, **kwargs):
        seen.update(command=command, **kwargs)
        if raises:
            raise raises
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    return run, seen


def test_call_judge_success(monkeypatch):
    run, seen = _fake_run(stdout=json.dumps(SUCCESS))
    monkeypatch.setattr(judge.shutil, "which", lambda name: "C:/bin/claude.CMD")
    monkeypatch.setattr(judge.subprocess, "run", run)

    reply = judge.call_judge("说明", "材料", {"type": "object"}, model="claude-opus-5-5", effort="high")

    assert (reply.output, reply.model, reply.cost_usd, reply.error) == (
        {"answer": True, "quote": "q"}, "claude-sonnet-5-5", 0.006936, None)
    assert seen["input"] == "说明\n\n材料" and seen["encoding"] == "utf-8"
    command = seen["command"]
    assert command[command.index("--json-schema") + 1] == '{"type": "object"}'
    assert command[command.index("--model") + 1] == "claude-opus-5-5"


@pytest.mark.parametrize("result", [
    {"returncode": 1, "stdout": json.dumps(SUCCESS)},
    {"stdout": "not json"},
    {"stdout": json.dumps({**SUCCESS, "is_error": True})},
    {"stdout": json.dumps({k: v for k, v in SUCCESS.items() if k != "structured_output"})},
    {"raises": subprocess.TimeoutExpired("claude", 300)},
])
def test_call_judge_failures(monkeypatch, result):
    run, _ = _fake_run(**result)
    monkeypatch.setattr(judge.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(judge.subprocess, "run", run)

    reply = judge.call_judge("i", "m", {}, model="m", effort="high")

    assert reply.error and reply.output is None


def test_call_judge_without_executable(monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: None)
    assert judge.call_judge("i", "m", {}, model="m", effort="high").error
