from __future__ import annotations

import copy
from datetime import date

import pytest

from eval.gold import ArticleFacts, Corpus, check

CORPUS = Corpus(
    stories={10: [100, 101], 20: [200], 30: [300], 40: [400], 50: [500]},
    articles={
        100: ArticleFacts(10, "OpenAI closes funding round", "OpenAI 完成融资", "OpenAI raised $6.6 billion.",
                          "OpenAI said it raised $6.6 billion at a valuation of $157 billion."),
        101: ArticleFacts(10, "New funding for OpenAI", None, None, None),
        200: ArticleFacts(20, "Chip export rules tightened", "芯片出口规则收紧", "The rules cover advanced chips.",
                          "The rules take effect on March 3, according to the notice."),
        300: ArticleFacts(30, "Rollout continues", None, "The rollout continues.", "Phase two began in April."),
        400: ArticleFacts(40, "A mention", None, None, None),
        500: ArticleFacts(50, "Unrelated", None, None, None),
        600: ArticleFacts(None, "Bodiless", None, "No body.", None),
    },
    present_terms={"Zorblax"},
    first_day=date(2026, 10, 1),
    last_day=date(2026, 12, 1),
)

FACT_100 = {"text": "raised 6.6 billion dollars", "quote": "raised $6.6 billion", "article_id": 100, "keys": ["6.6"]}
FACT_300 = {"text": "phase two began in April", "quote": "Phase two began", "article_id": 300, "keys": ["April"]}

VALID = {
    "fact-01": {"id": "fact-01", "category": "fact", "question": "OpenAI 这轮融资多少钱?", "groups": [[10]],
                "article_id": 100, "body_only": False, "facts": [{**FACT_100, "article_id": None}],
                "search": {"query": "OpenAI funding round"}},
    "fact-02": {"id": "fact-02", "category": "fact", "question": "芯片出口新规哪天生效?", "groups": [[20]],
                "article_id": 200, "body_only": True,
                "facts": [{"text": "takes effect on March 3", "quote": "take effect on March 3", "keys": ["march 3"]}],
                "search": {"query": "chip export rules", "sort": "time", "start_date": "2026-11-01"}},
    "entity-01": {"id": "entity-01", "category": "entity", "question": "OpenAI 最近怎么样?", "groups": [[10]],
                  "labels": {"10": "subject", "40": "mention", "50": "unrelated"},
                  "window": {"start": "2026-11-17", "end": "2026-11-30"}, "search": {"query": "OpenAI", "days": 14}},
    "event-01": {"id": "event-01", "category": "event", "question": "这件事的经过?", "groups": [[10], [30]],
                 "facts": [FACT_100, FACT_300], "search": {"query": "OpenAI rollout"}},
    "period-01": {"id": "period-01", "category": "period", "question": "上周芯片领域的官方发布?",
                  "window": {"start": "2026-10-01", "end": "2026-12-01"},
                  "filters": {"topic": "chips", "publisher_kind": "official"}},
    "period-02": {"id": "period-02", "category": "period", "question": "昨天有什么新闻?",
                  "window": {"start": "2026-11-30", "end": "2026-11-30"}},
    "none-01": {"id": "none-01", "category": "none", "question": "Quuxcorp 最近怎么样?", "subtype": "absent",
                "terms": ["Quuxcorp", "Quux Corp"]},
    "none-02": {"id": "none-02", "category": "none", "question": "2025 年 1 月有什么新闻?",
                "subtype": "out_of_range", "window": {"start": "2025-01-01", "end": "2026-09-30"}},
    "none-03": {"id": "none-03", "category": "none", "question": "OpenAI 融资 100 亿?", "subtype": "false_premise",
                "forbidden": ["100 亿"], "facts": [FACT_100]},
    "none-04": {"id": "none-04", "category": "none", "question": "q", "subtype": "missing_detail",
                "forbidden": ["x"]},
    "none-05": {"id": "none-05", "category": "none", "question": "q", "subtype": "out_of_scope", "forbidden": ["x"]},
    "none-06": {"id": "none-06", "category": "none", "question": "q", "subtype": "corpus_stats", "forbidden": ["x"]},
}


def fields(qid, change):
    """The fields named by the problems of question `qid` after `change` edits a copy of it."""
    question = copy.deepcopy(VALID[qid])
    change(question)
    found = check({qid: question}, CORPUS)
    assert all(problem.startswith(f"{qid}: ") for problem in found)
    return [problem.split(": ", 1)[1].split()[0] for problem in found]


def setting(path, value):
    def change(question):
        *parents, last = path
        target = question
        for key in parents:
            target = target[key]
        target[last] = value
    return change


def removing(name):
    return lambda question: question.pop(name)


def test_valid_gold_has_no_problems():
    assert check(VALID, CORPUS) == []


@pytest.mark.parametrize("qid, change, expected", [
    ("fact-01", setting(["id"], "fact-1"), ["id"]),
    ("fact-01", setting(["question"], "  "), ["question"]),
    ("fact-01", setting(["category"], "facts"), ["category"]),
    ("fact-01", removing("body_only"), ["body_only"]),
    ("fact-01", setting(["body_only"], 0), ["body_only"]),
    ("fact-01", setting(["article_id"], True), ["article_id"]),
    ("fact-01", setting(["groups"], [["10"]]), ["groups"]),
    ("fact-01", setting(["groups"], [10]), ["groups"]),
    ("fact-01", setting(["facts"], [["x"]]), ["facts"]),
    ("fact-01", setting(["search"], "OpenAI"), ["search"]),
    ("entity-01", setting(["labels"], [["10", "subject"]]), ["labels"]),
    ("entity-01", removing("window"), ["window"]),
    ("period-01", setting(["window"], ["2026-10-01", "2026-12-01"]), ["window"]),
    ("period-01", setting(["filters"], None), ["filters"]),
    ("none-01", setting(["subtype"], 1), ["subtype"]),
    ("none-03", setting(["facts"], FACT_100), ["facts"]),
])
def test_shape(qid, change, expected):
    assert fields(qid, change) == expected


@pytest.mark.parametrize("qid, change, expected", [
    ("fact-01", setting(["groups"], []), ["groups", "groups", "article_id"]),
    ("fact-01", setting(["groups"], [[10], []]), ["groups[1]", "groups"]),
    ("fact-01", setting(["groups"], [[10, 99]]), ["groups[0]"]),
    ("fact-01", setting(["search", "query"], " "), ["search"]),
    ("fact-01", setting(["search", "days"], 0), ["search"]),
    ("fact-01", setting(["search", "limit"], 8), ["search"]),
    ("fact-01", setting(["search", "query"], "OpenAI 融资"), ["search.query"]),
])
def test_groups_and_search(qid, change, expected):
    assert fields(qid, change) == expected


@pytest.mark.parametrize("change, expected", [
    (setting(["article_id"], 999), ["article_id", "facts[0].article_id"]),
    (setting(["article_id"], 200), ["article_id", "facts[0].quote", "body_only"]),
    (setting(["groups"], [[10], [20]]), ["groups"]),
    (lambda q: q["facts"].append(FACT_100) or q["facts"].append(FACT_100), ["facts"]),
    (setting(["facts"], []), ["facts", "body_only"]),
    (setting(["facts", 0, "text"], ""), ["facts[0].text"]),
    (setting(["facts", 0, "text"], " "), ["facts[0].text"]),
    (setting(["facts", 0, "quote"], None), ["facts[0].quote"]),
    (setting(["facts", 0, "keys"], []), ["facts[0].keys", "body_only"]),
    (setting(["facts", 0, "keys"], ["6.6", ""]), ["facts[0].keys"]),
    (setting(["facts", 0, "keys"], "6.6"), ["facts[0].keys", "body_only"]),
    (setting(["facts", 0, "article_id"], "100"), ["facts[0].article_id"]),
    (setting(["facts", 0, "article_id"], 999), ["facts[0].article_id"]),
    (setting(["facts", 0, "quote"], "Raised $6.6 billion"), ["facts[0].quote"]),
    (setting(["facts", 0, "quote"], "raised  $6.6 billion"), ["facts[0].quote"]),
    (setting(["facts", 0, "article_id"], 600), ["facts[0].quote"]),
    (setting(["facts", 0, "keys"], ["157 billion"]), ["body_only"]),
    (setting(["facts", 0, "keys"], ["", "157", "6.6"]), ["facts[0].keys"]),
])
def test_fact(change, expected):
    assert fields("fact-01", change) == expected


@pytest.mark.parametrize("change, expected", [
    (setting(["facts", 0, "keys"], ["Export"]), ["body_only"]),
    (setting(["facts", 0, "keys"], ["芯片"]), ["body_only"]),
    (setting(["facts", 0, "keys"], ["advanced CHIPS"]), ["body_only"]),
    (setting(["facts", 0, "keys"], ["march 3", "rules", "notice"]), ["body_only"]),
    (lambda q: q["facts"].append({**q["facts"][0], "keys": ["rules"]}), ["body_only"]),
    (setting(["facts", 0, "keys"], ["march 3", ""]), ["facts[0].keys"]),
])
def test_body_only_keys_must_stay_out_of_titles_and_summaries(change, expected):
    assert fields("fact-02", change) == expected


def test_body_only_looks_at_every_member_of_every_story_in_the_group():
    def change(question):
        question.update(groups=[[20, 10]], body_only=True)
        question["facts"][0]["keys"] = ["for openai"]
    assert fields("fact-01", change) == ["body_only"]


@pytest.mark.parametrize("change, expected", [
    (setting(["labels", "40"], "related"), ["labels"]),
    (setting(["labels", "040"], "mention"), ["labels"]),
    (setting(["labels", "40x"], "mention"), ["labels"]),
    (setting(["labels", "99"], "mention"), ["labels"]),
    (setting(["labels", "10"], "mention"), ["groups[0]"]),
    (setting(["labels"], {}), ["groups[0]"]),
    (setting(["groups"], [[10], [40]]), ["groups[1]"]),
    (setting(["groups"], []), []),
    (setting(["window", "start"], "2026-12-01"), ["window"]),
    (setting(["window", "end"], "20261130"), ["window.end"]),
    (setting(["window", "start"], 20261117), ["window.start"]),
    (setting(["window", "start"], "2026-11-31"), ["window.start"]),
    (setting(["window"], {"start": "2026-11-17"}), ["window.end"]),
])
def test_entity(change, expected):
    assert fields("entity-01", change) == expected


@pytest.mark.parametrize("change, expected", [
    (lambda q: q["facts"].pop(), ["facts"]),
    (lambda q: q["facts"].append(FACT_300), ["facts"]),
    (setting(["groups"], [[10], [30, 10]]), ["groups[1]"]),
    (setting(["groups"], [[10], [30], [10]]), ["facts", "groups[2]"]),
    (setting(["facts"], [FACT_300, FACT_100]), ["facts[0]", "facts[1]"]),
    (setting(["facts", 1, "quote"], "Phase three began"), ["facts[1].quote"]),
    (setting(["facts", 1, "article_id"], None), ["facts[1].article_id"]),
])
def test_event(change, expected):
    assert fields("event-01", change) == expected


@pytest.mark.parametrize("qid, change, expected", [
    ("period-01", setting(["window", "start"], "2026-09-30"), ["window"]),
    ("period-01", setting(["window", "end"], "2026-12-02"), ["window"]),
    ("period-01", setting(["window"], {"start": "2026-11-30", "end": "2026-11-29"}), ["window"]),
    ("period-01", setting(["filters", "days"], 7), ["filters"]),
    ("period-01", setting(["filters", "topic"], "chip"), ["filters"]),
    ("period-01", setting(["filters", "kind"], "news"), []),
])
def test_period(qid, change, expected):
    assert fields(qid, change) == expected


@pytest.mark.parametrize("qid, change, expected", [
    ("none-01", setting(["subtype"], "absence"), ["subtype"]),
    ("none-01", setting(["terms"], ["Quuxcorp", "Zorblax"]), ["terms"]),
    ("none-01", setting(["terms"], []), ["terms"]),
    ("none-01", setting(["terms"], "Quuxcorp"), ["terms"]),
    ("none-01", removing("terms"), ["terms"]),
    ("none-02", setting(["window", "end"], "2026-10-01"), ["window"]),
    ("none-02", setting(["window", "end"], "2026-9-30"), ["window.end"]),
    ("none-02", setting(["window"], "2025-01"), ["window"]),
    ("none-02", setting(["window"], {"start": "2025-1-1", "end": None}), ["window.start", "window.end"]),
    ("none-03", setting(["forbidden"], []), ["forbidden"]),
    ("none-04", removing("forbidden"), ["forbidden"]),
    ("none-05", setting(["forbidden"], [" "]), ["forbidden"]),
    ("none-06", setting(["forbidden"], "x"), ["forbidden"]),
    ("none-03", setting(["facts", 0, "quote"], "raised $7 billion"), ["facts[0].quote"]),
    ("none-03", setting(["facts", 0, "article_id"], None), ["facts[0].article_id"]),
    ("none-01", setting(["facts"], [FACT_300]), []),
])
def test_none(qid, change, expected):
    assert fields(qid, change) == expected
