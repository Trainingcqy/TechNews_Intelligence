import json

import pytest
from langchain_core.messages import AIMessage

from agent import prompts
from agent.llm import ModelHandle
from eval import rgb
from eval.judge import PROMPTS, Reply
from eval.records import append_jsonl, read_jsonl
from eval.report import build_report


def _row(number, negatives=6):
    return {"id": number, "query": f"Question {number}?", "answer": ["Alpha", ["Feb 2", "February 2"]],
            "positive": [f"P{i}" for i in range(5)], "negative": [f"N{i}" for i in range(negatives)]}


def _write(folder, en, zh):
    for name, rows in (("en_refine.json", en), ("zh_refine.json", zh)):
        (folder / name).write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_each_question_gets_the_documents_that_rgb_gives_it(tmp_path):
    _write(tmp_path, [_row(7)], [_row(0)])

    items = rgb.load(tmp_path)

    assert [(item.id, item.lang, item.noise) for item in items] == [
        ("en-0.8-007", "en", 0.8), ("en-1.0-007", "en", 1.0), ("zh-0.8-000", "zh", 0.8), ("zh-1.0-000", "zh", 1.0)]
    assert (items[0].question, items[0].answer) == ("Question 7?", ["Alpha", ["Feb 2", "February 2"]])
    # The head of the positive and of the negative documents, in the order that random.seed(2333) followed by
    # random.shuffle gives five of them, as in RGB's evalue.py.
    assert items[0].documents == ("N0", "N3", "N2", "N1", "P0")
    assert items[1].documents == ("N1", "N4", "N3", "N2", "N0")

    _write(tmp_path, [_row(7), _row(8, negatives=4)], [_row(0)])
    with pytest.raises(ValueError, match="en_refine.json, question 8: 4 documents at noise 1.0"):
        rgb.load(tmp_path)


ITEMS = [rgb.Item(f"en-0.8-00{i}", "en", 0.8, f"Question {i}?", ["Alpha"], ("one", "two", "three", "four", "five"))
         for i in range(5)] + [rgb.Item("zh-1.0-000", "zh", 1.0, "问题？", ["甲"], ("一", "二", "三", "四", "五"))]
REPLIES = {
    "Question 0?": "STATUS: answered\nAlpha did it [E5].",
    "Question 1?": "STATUS: insufficient\nThe news database has no reports on this.",
    # An answer that cites no report is replaced by the product's fixed text.
    "Question 2?": "STATUS: answered\nAlpha did it.",
    "Question 3?": "",
    "问题？": "STATUS: insufficient\n新闻库中没有相关报道。",
}


class FakeWriter:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        question = messages[-1].content.split("User question, written in ", 1)[1].split(":\n", 1)[1].split("\n", 1)[0]
        if question not in self.replies:
            raise RuntimeError("down")
        return AIMessage(self.replies[question])


def test_questions_go_to_the_writer_with_their_documents_as_reports_and_not_twice(tmp_path):
    out = tmp_path / "rgb.jsonl"
    writer = FakeWriter(REPLIES)
    model = ModelHandle("final", "fake", "fake-writer", writer)

    assert rgb.run_items(ITEMS, out, model=model, workers=1, only=["en-0.8"]) == {
        "answered": 1, "insufficient": 1, "blocked": 1, "failed": 2}
    system, user = writer.calls[0]
    assert system.content == prompts.FINAL_SYSTEM_PROMPT
    assert "User question, written in English:\nQuestion 0?\n" in user.content
    entries = user.content.split("Reports:\n", 1)[1].split("\n\n")[:5]
    assert [(entry.splitlines()[1], entry.splitlines()[-1]) for entry in entries] == [
        (f"Title: Document {n}", f"Summary: {text}")
        for n, text in enumerate(("one", "two", "three", "four", "five"), 1)]
    assert "No full text stored" not in user.content

    records = {record["id"]: record for record in read_jsonl(out)}
    assert [(r["status"], r["error"]) for r in records.values()] == [
        ("answered", None), ("insufficient", None), ("blocked", None), (None, "empty_synthesis"),
        (None, "model_runtimeerror")]
    first = records["en-0.8-000"]
    assert (first["text"], first["raw"], first["answer"], first["model"]) == (
        "Alpha did it [1].", "STATUS: answered\nAlpha did it [E5].", ["Alpha"], "fake-writer")

    # The two failed calls are made again, with the questions not yet asked; the three that ended are not.
    again = FakeWriter({**REPLIES, "Question 3?": "STATUS: answered\nAlpha [E1].",
                        "Question 4?": "STATUS: answered\nBeta [E2]."})
    assert rgb.run_items(ITEMS, out, model=ModelHandle("final", "fake", "fake-writer", again), workers=1) == {
        "answered": 2, "insufficient": 1}
    assert len(again.calls) == 3


def test_a_reply_is_right_when_it_holds_every_part_of_the_answer():
    answer = ["alpha", ["21 goals", "22 goals"]]

    assert rgb.is_correct("ALPHA scored 22 Goals [1].", answer, "en")
    assert not rgb.is_correct("ALPHA scored 23 goals [1].", answer, "en")
    assert not rgb.is_correct("He scored 22 goals [1].", answer, "en")
    # The spaces between Chinese text and numbers are the writer's; the answers of the dataset have none.
    assert rgb.is_correct("上海 2021 年的 GDP 是 43214.85 亿元 [1]。", ["43214.85亿元"], "zh")
    assert not rgb.is_correct("Released on Feb 11 [1].", ["Feb11"], "en")


def _record(lang, noise, number, status, text, error=None):
    return {"id": f"{lang}-{noise}-{number:03d}", "lang": lang, "noise": noise, "question": f"Question {number}?",
            "answer": ["Alpha"], "status": status, "text": text, "error": error}


def test_scores_count_right_answers_where_a_document_holds_one_and_refusals_where_none_does(tmp_path):
    records = [
        _record("en", 0.8, 0, "answered", "Alpha did it [1]."),
        _record("en", 0.8, 1, "answered", "Beta did it [1]."),
        # The writer declared that it cannot answer, so the answer in its text does not count.
        _record("en", 0.8, 2, "insufficient", "The reports do not say whether Alpha did it [1]."),
        _record("en", 1.0, 0, "insufficient", "The news database has no reports on this."),
        _record("en", 1.0, 1, "insufficient", "The reports name Alpha in another matter [1]."),
        _record("en", 1.0, 2, "answered", "Alpha did it [1]."),
        _record("en", 1.0, 3, "blocked", "Sorry."),
        _record("zh", 1.0, 0, None, None, "model_timeout"),
        _record("zh", 0.8, 0, None, None, "model_timeout"),
        _record("zh", 0.8, 0, "answered", "Alpha [1]."),
    ]

    found = rgb.scores(records)

    assert {key: (est.numerator, est.denominator, est.questions) for key, est in found.items()} == {
        ("en", 0.8): (1, 3, 3), ("en", 1.0): (2, 4, 4), ("zh", 0.8): (1, 1, 1)}

    for record in records:
        append_jsonl(tmp_path / "rgb.jsonl", record)
    (tmp_path / "run.json").write_text(json.dumps({"suite": "external"}), encoding="utf-8")
    report = build_report(tmp_path)
    rows = [[cell.strip() for cell in line.strip("|").split(" | ")] for line in report.splitlines()
            if line.startswith(("| 英文 ", "| 中文 "))]
    # Without a judgment, one row per language and setting: what the rules alone give.
    assert [row[:6] for row in rows[:3]] == [
        ["英文", "5 篇里 1 篇含答案", "答对率", "子串规则", "33.3%", "1 / 3"],
        ["英文", "5 篇都不含答案", "拒答率", "状态", "50.0%", "2 / 4"],
        ["中文", "5 篇里 1 篇含答案", "答对率", "子串规则", "100.0%", "1 / 1"]]
    # answered, insufficient and blocked per language and setting, then the replies open to the judge and its answers.
    assert rows[3:] == [["英文", "5 篇里 1 篇含答案", "2", "1", "0", "1", "0", "0"],
                        ["英文", "5 篇都不含答案", "1", "2", "1", "1", "0", "0"],
                        ["中文", "5 篇里 1 篇含答案", "1", "0", "0", "0", "0", "0"]]
    # Of the two failed calls, the one of zh-0.8-000 was made again and ended.
    assert "失败而未计入的调用 1 次" in report


class FakeJudge:
    """Answers by the reply it is shown; None stands for a call that fails."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, instructions, material, schema, *, model, effort):
        self.calls.append((instructions, material))
        answer = self.answers[material.split("\n\nQuestion: ", 1)[0].removeprefix("Reply:\n\n")]
        if answer is None:
            return Reply(None, model, 5, None, "timeout after 300s")
        return Reply({"answer": answer, "quote": ""}, model, 5, 0.01, None)


def test_the_judge_decides_the_replies_that_the_rules_leave_open(tmp_path):
    records = [
        _record("en", 0.8, 0, "answered", "Alpha did it [1]."),
        _record("en", 0.8, 1, "answered", "是阿尔法做的 [1]。"),
        _record("en", 0.8, 2, "answered", "The reports name Beta [1]."),
        _record("en", 0.8, 3, "insufficient", "The news database has no reports on this."),
        _record("en", 0.8, 4, "answered", "Lo hizo Alfa [1]."),
        _record("en", 1.0, 0, "insufficient", "The news database has no reports on this."),
        _record("en", 1.0, 1, "answered", "The reports do not say who did it [1]."),
        _record("en", 1.0, 2, "answered", "Gamma did it [1]."),
        _record("en", 1.0, 3, "answered", "Delta may have done it [1]."),
        _record("en", 1.0, 4, "blocked", "Sorry."),
        _record("en", 1.0, 5, "answered", "No report names who did it [1]."),
        _record("zh", 1.0, 0, None, None, "model_timeout"),
    ]
    for record in records:
        append_jsonl(tmp_path / "rgb.jsonl", record)
    (tmp_path / "run.json").write_text(json.dumps({"suite": "external"}), encoding="utf-8")

    # Open are the answered replies in which the substring rule finds nothing where a document holds the answer, and
    # every answered reply where none does.
    assert [record["id"] for record in records if rgb.open_question(record) is not None] == [
        "en-0.8-001", "en-0.8-002", "en-0.8-004", "en-1.0-001", "en-1.0-002", "en-1.0-003", "en-1.0-005"]
    assert ("this question: Question 1?\nThe reference answer is: Alpha; Feb 2 / February 2\nDoes the reply give the "
            "reference answer") in rgb.open_question({**records[1], "answer": ["Alpha", ["Feb 2", "February 2"]]})
    assert "this question: Question 1?\nDoes the reply give an answer to the question" in rgb.open_question(records[6])

    judge = FakeJudge({"是阿尔法做的 [1]。": True, "The reports name Beta [1].": False, "Lo hizo Alfa [1].": True,
                       "The reports do not say who did it [1].": False, "Gamma did it [1].": True,
                       "Delta may have done it [1].": None, "No report names who did it [1].": False})
    assert rgb.judge_records(tmp_path, workers=1, only=["en-0.8"], call=judge) == {"ok": 3, "failed": 0}
    assert judge.calls[0] == (PROMPTS["rubric"]["instructions"],
                              "Reply:\n\n是阿尔法做的 [1]。\n\nQuestion: " + rgb.open_question(records[1]))
    # The replies already answered about are not sent again; the call that failed is.
    assert rgb.judge_records(tmp_path, workers=1, call=judge) == {"ok": 3, "failed": 1}
    assert rgb.judge_records(tmp_path, workers=1, call=judge) == {"ok": 0, "failed": 1}
    assert len(judge.calls) == 8

    judgments = list(read_jsonl(tmp_path / "rgb_judgments.jsonl"))
    found = rgb.verdicts(records, judgments)
    assert found == {"en-0.8-001": True, "en-0.8-002": False, "en-0.8-004": True, "en-1.0-001": False,
                     "en-1.0-002": True, "en-1.0-005": False}
    # A judgment about another question than the record has now does not count.
    asked_otherwise = [{**record, "question": "Another question?"} if record["id"] == "en-1.0-001" else record
                       for record in records]
    assert sorted(rgb.verdicts(asked_otherwise, judgments)) == [
        "en-0.8-001", "en-0.8-002", "en-0.8-004", "en-1.0-002", "en-1.0-005"]

    # A yes makes a reply right where a document holds the answer; a no makes it a refusal where none does. The reply
    # the judge has not answered about, en-1.0-003, stays as the rules count it.
    assert {key: (est.numerator, est.denominator) for key, est in rgb.scores(records).items()} == {
        ("en", 0.8): (1, 5), ("en", 1.0): (1, 6)}
    assert {key: (est.numerator, est.denominator) for key, est in rgb.scores(records, found).items()} == {
        ("en", 0.8): (3, 5), ("en", 1.0): (3, 6)}

    report = build_report(tmp_path)
    rows = [[cell.strip() for cell in line.strip("|").split(" | ")] for line in report.splitlines()
            if line.startswith("| 英文 ")]
    assert [row[:6] for row in rows[:4]] == [
        ["英文", "5 篇里 1 篇含答案", "答对率", "子串规则", "20.0%", "1 / 5"],
        ["英文", "5 篇里 1 篇含答案", "答对率", "子串规则加判官", "60.0%", "3 / 5"],
        ["英文", "5 篇都不含答案", "拒答率", "状态", "16.7%", "1 / 6"],
        ["英文", "5 篇都不含答案", "拒答率", "状态加判官", "50.0%", "3 / 6"]]
    assert rows[4:] == [["英文", "5 篇里 1 篇含答案", "4", "1", "0", "3", "2", "1"],
                        ["英文", "5 篇都不含答案", "4", "1", "1", "4", "1", "2"]]
    assert "还没有判定的回答 1 条" in report and "判定的 cost_usd 之和 0.0600" in report
