from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from agent.citations import (
    BLOCKED_TEXT,
    ERROR_TEXT,
    CitationCheck,
    finalize_answer,
    resolve_citations,
    rewrite_history_citations,
    split_status,
)
from agent.evidence import EvidenceRegistry
from agent.types import Article, Source

ARTICLE = Article(
    article_id=1,
    url="https://a.com/1",
    title="Title 1",
    summary="",
    topics=("ai",),
    kind="news",
    publisher="TechCrunch",
    publisher_kind="media",
    published_at=datetime(2026, 11, 11, 16, tzinfo=timezone.utc),  # 2026-11-12 00:00 in Beijing
    searchable_at=datetime(2026, 11, 11, 16, tzinfo=timezone.utc),
    body_level="full",
    story_id=10,
)


def _registry() -> EvidenceRegistry:
    """E1 summary (story 10), E2 listed, E3 summary (story 30), E4 another report of story 30 read in full."""
    registry = EvidenceRegistry()
    registry.add_article(ARTICLE, "summary")
    registry.add_article(replace(ARTICLE, article_id=2, url="https://a.com/2", story_id=20), "listed")
    registry.add_article(
        replace(ARTICLE, article_id=3, url="https://b.com/3", title="Title 3", publisher="Google",
                published_at=datetime(2026, 11, 10, 16, tzinfo=timezone.utc), story_id=30),
        "summary",
    )
    registry.add_article(
        replace(ARTICLE, article_id=4, url="https://c.com/4", title="Title 4", publisher="The Verge",
                story_id=30),
        "listed",
    )
    registry.set_fulltext("E4", "body", 4, False)
    return registry


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("STATUS: answered\n正文", ("answered", "正文")),
        ("\n  status: Insufficient  \n正文", ("insufficient", "\n正文")),
        ("\n\nSTATUS: answered\n\n正文", ("answered", "\n\n\n正文")),
        ("## 结论\nSTATUS: answered\n\n正文", ("answered", "## 结论\n\n正文")),
        ("前文\nSTATUS: insufficient\n后文", ("insufficient", "前文\n后文")),
        ("正文\n\nStatus:answered\n\n后文", ("answered", "正文\n\n\n后文")),
        ("正文\nSTATUS: answered", ("answered", "正文\n")),
        ("STATUS: answered\n正文\nSTATUS: insufficient", ("answered", "正文\nSTATUS: insufficient")),
        ("正文", (None, "正文")),
        ("结论：STATUS: answered", (None, "结论：STATUS: answered")),
        ("结论 STATUS: answered 其余", (None, "结论 STATUS: answered 其余")),
        ("STATUS: unknown\n正文", (None, "正文")),
        ("STATUS: answered now\n正文", (None, "正文")),
        ("正文\nSTATUS: answered now", (None, "正文\nSTATUS: answered now")),
        ("STATUS: 已回答\n正文", ("answered", "正文")),
        ("\nSTATUS: 已答复\n正文", ("answered", "\n正文")),
        ("status: 已解答\n正文", ("answered", "正文")),
        ("STATUS: 已作答\n正文", ("answered", "正文")),
        ("状态：已回答\n正文", ("answered", "正文")),
        ("STATUS：answered\n正文", ("answered", "正文")),
        ("状态: 信息不足\n正文", ("insufficient", "正文")),
        ("STATUS：Insufficient evidence\n正文", ("insufficient", "正文")),
        ("正文\nSTATUS: 已回答", (None, "正文\nSTATUS: 已回答")),
        ("这个漏洞的进展如下。\n状态：已修复", (None, "这个漏洞的进展如下。\n状态：已修复")),
        ("状态：无法回答\n正文", ("insufficient", "正文")),
        ("状态：答案不完整\n正文", ("insufficient", "正文")),
        ("状态：部分回答\n正文", ("answered", "正文")),
        ("【状态：已回答】\n正文", ("answered", "正文")),
        ("【STATUS: insufficient】\n正文", ("insufficient", "正文")),
        ("状态：已修复 [E1]。\n正文", (None, "状态：已修复 [E1]。\n正文")),
    ],
)
def test_split_status(raw: str, expected: tuple[str | None, str]) -> None:
    assert split_status(raw) == expected


def test_resolve_renumbers_in_first_appearance_order() -> None:
    text, sources, check = resolve_citations("甲 [E3]，乙 [E1]，丙 [E3][E4]。", _registry())
    assert text == "甲 [1]，乙 [2]，丙 [1][3]。"
    assert check == CitationCheck(cited=(("E3", 1), ("E1", 2), ("E4", 3)))
    assert sources == (
        Source(n=1, url="https://b.com/3", title="Title 3", source="Google", published_at="2026-11-11"),
        Source(n=2, url="https://a.com/1", title="Title 1", source="TechCrunch",
               published_at="2026-11-12"),
        Source(n=3, url="https://c.com/4", title="Title 4", source="The Verge",
               published_at="2026-11-12"),
    )


def test_resolve_expands_lists_and_merges_duplicates() -> None:
    text, sources, _ = resolve_citations("甲 [E1, E3]，乙 [E3、E1]，丙 [E1，E1]。", _registry())
    assert text == "甲 [1][2]，乙 [2][1]，丙 [1]。"
    assert len(sources) == 2


def test_resolve_reads_full_width_brackets() -> None:
    text, _, check = resolve_citations("甲［E1］，乙［E3、E1］。", _registry())
    assert text == "甲[1]，乙[2][1]。"
    assert check.cited == (("E1", 1), ("E3", 2))


def test_resolve_drops_raw_urls_up_to_non_ascii() -> None:
    text, _, _ = resolve_citations("见（https://a.com/1）的说法 [E1]，原文 https://a.com/x，有更多。", _registry())
    assert text == "见的说法 [1]，原文，有更多。"


def test_resolve_drops_only_the_invalid_id() -> None:
    text, sources, check = resolve_citations("甲 [E2][E1] 乙 [E9]。丙 [E1, E99] 丁（[E9]）", _registry())
    assert text == "甲 [1] 乙。丙 [1] 丁"
    assert [source.url for source in sources] == ["https://a.com/1"]
    assert check.removed_eids == ("E2", "E9", "E99")


def test_resolve_removes_numeric_citations_and_raw_urls() -> None:
    text, sources, check = resolve_citations("甲 [2] 乙 https://x.com/a 丙 [E1]，见 https://y.com/b 。", _registry())
    assert text == "甲 乙 丙 [1]，见。"
    assert len(sources) == 1
    assert (check.removed_numeric, check.removed_urls, check.removed_eids) == (1, 2, ())


def test_resolve_keeps_brackets_and_spacing_the_model_wrote() -> None:
    text, _, check = resolve_citations("调用 run()  即可 [E1]\n  - 缩进", _registry())
    assert text == "调用 run()  即可 [1]\n  - 缩进"
    assert check.removed_any is False


def test_resolve_converts_bare_ids_in_chinese_context() -> None:
    text, sources, check = resolve_citations("甲E3乙，丙（E1）丁。E4。", _registry())
    assert text == "甲[1]乙，丙（[2]）丁。[3]。"
    assert check == CitationCheck(cited=(("E3", 1), ("E1", 2), ("E4", 3)))
    assert [source.url for source in sources] == ["https://b.com/3", "https://a.com/1", "https://c.com/4"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("E1", "[1]"),
        ("见 E1.", "见 [1]."),
        ("见 E1，", "见 [1]，"),
        ("(E1)", "([1])"),
        ("E1:摘要", "[1]:摘要"),
        ("E1\nE1", "[1]\n[1]"),
        ("E1 E1", "[1]"),
    ],
)
def test_resolve_converts_bare_id_at_boundary(raw: str, expected: str) -> None:
    text, sources, check = resolve_citations(raw, _registry())
    assert text == expected
    assert (check.cited, [source.url for source in sources]) == ((("E1", 1),), ["https://a.com/1"])


@pytest.mark.parametrize(
    "raw",
    ["SE1", "1E1", "_E1", "E1_", "E1x", "xE1", "E1-2680", "[见 E1]", "[E1 说明", "E1234", "E1]", "[E", "E", "E 1"],
)
def test_resolve_keeps_bare_text_that_is_not_an_id(raw: str) -> None:
    text, sources, check = resolve_citations(raw, _registry())
    assert text == raw
    assert (check.cited, sources, check.removed_any) == ((), (), False)


def test_resolve_bare_id_allows_up_to_three_digits() -> None:
    registry = EvidenceRegistry()
    for n in range(1, 1235):
        registry.add_article(replace(ARTICLE, article_id=n, url=f"https://a.com/{n}"), "summary")
    text, _, check = resolve_citations("E1234 E123 E12", registry)
    assert text == "E1234 [1] [2]"
    assert check.cited == (("E123", 1), ("E12", 2))


def test_resolve_bare_and_bracketed_ids_share_numbering_by_first_appearance() -> None:
    text, sources, check = resolve_citations("甲 E3，乙 [E1]，丙 E1、[E3]，丁 E4 [E1, E3]。", _registry())
    assert text == "甲 [1]，乙 [2]，丙 [2]、[1]，丁 [3] [2][1]。"
    assert check.cited == (("E3", 1), ("E1", 2), ("E4", 3))
    assert [source.n for source in sources] == [1, 2, 3]


def test_resolve_bracketed_after_bare_id_keeps_number() -> None:
    text, _, check = resolve_citations("[E1] 甲 E3 乙 [E3] 丙 E1。", _registry())
    assert text == "[1] 甲 [2] 乙 [2] 丙 [1]。"
    assert check.cited == (("E1", 1), ("E3", 2))


def test_resolve_expands_bare_id_lists() -> None:
    text, sources, check = resolve_citations("注：E4、E1、E3 仅有摘要，E4、E4 为全文。", _registry())
    assert text == "注：[1]、[2]、[3] 仅有摘要，[1]、[1] 为全文。"
    assert [source.n for source in sources] == [1, 2, 3]
    assert check.cited == (("E4", 1), ("E1", 2), ("E3", 3))


def test_resolve_keeps_bare_ids_that_cannot_be_cited() -> None:
    text, sources, check = resolve_citations("说明：E2 与 E9 是普通编号，E1 可引用 [E99]。", _registry())
    assert text == "说明：E2 与 E9 是普通编号，[1] 可引用。"
    assert [source.url for source in sources] == ["https://a.com/1"]
    assert check.removed_eids == ("E99",)


def test_resolve_does_not_convert_bare_ids_inside_urls() -> None:
    text, sources, check = resolve_citations("见 https://x.com/E1，另见 https://x.com/a?id=E3，以及 E4。", _registry())
    assert text == "见，另见，以及 [1]。"
    assert [source.url for source in sources] == ["https://c.com/4"]
    assert (check.removed_urls, check.cited) == (2, (("E4", 1),))


def test_resolve_bare_ids_next_to_numeric_citations() -> None:
    text, _, check = resolve_citations("甲 [1] E1 乙 E1[2]。", _registry())
    assert text == "甲 [1] 乙 [1]。"
    assert (check.removed_numeric, check.cited) == (2, (("E1", 1),))


def test_finalize_empty_output_is_error() -> None:
    answer, check = finalize_answer("  \n", _registry(), "问题")
    assert (answer.status, answer.text, answer.error_code) == ("error", ERROR_TEXT["zh"], "empty_synthesis")
    assert check == CitationCheck()


@pytest.mark.parametrize("raw", ["STATUS: insufficient", "STATUS: insufficient\n[E9] [3]"])
def test_finalize_insufficient_without_text_is_error(raw: str) -> None:
    answer, check = finalize_answer(raw, _registry(), "问题")
    assert (answer.status, answer.text, answer.error_code) == ("error", ERROR_TEXT["zh"], "empty_synthesis")
    assert check.status_line == "insufficient"


def test_finalize_insufficient_does_not_need_citations() -> None:
    answer, check = finalize_answer("STATUS: insufficient\n只知道一部分 [E9]。", _registry(), "问题")
    assert (answer.status, answer.text, answer.sources, answer.error_code) == (
        "insufficient", "只知道一部分。", (), None
    )
    assert (check.status_line, check.removed_eids) == ("insufficient", ("E9",))


@pytest.mark.parametrize("raw, status_line", [("STATUS: answered\n结论 [E3] 😀", "answered"), ("结论 [E3] 😀", None),
                                              ("STATUS: answered\n结论 [citation:E3][citation:E9] 😀", "answered")])
def test_finalize_answered_with_valid_citation(raw: str, status_line: str | None) -> None:
    answer, check = finalize_answer(raw, _registry(), "问题")
    assert (answer.status, answer.text) == ("answered", "结论 [1]")
    assert [source.url for source in answer.sources] == ["https://b.com/3"]
    assert (check.status_line, check.cited) == (status_line, (("E3", 1),))


def test_finalize_removes_status_line_after_heading_and_converts_bare_ids() -> None:
    answer, check = finalize_answer("## 结论\nSTATUS: answered\n\n甲 [E3]，注：E1、E3 仅有摘要。", _registry(), "问题")
    assert (answer.status, answer.text) == ("answered", "## 结论\n\n甲 [1]，注：[2]、[1] 仅有摘要。")
    assert check.status_line == "answered"


@pytest.mark.parametrize("given_in", ["question", "title", "summary", "fulltext", "follow with news", "follow without news"])
def test_finalize_keeps_a_name_that_looks_like_an_id(given_in: str) -> None:
    """E3 is also an evidence id here, so the trade show would become a link to an unrelated report."""
    registry = _registry()
    article = registry.get("E1").article
    if given_in == "title":
        registry.get("E1").article = replace(article, title="E3 展会取消")
    elif given_in == "summary":
        registry.get("E1").article = replace(article, summary="主办方宣布 E3 停办。")
    elif given_in == "fulltext":
        registry.set_fulltext("E1", "The E3 trade show is over.", 26, False)
    elif given_in == "follow with news":
        registry.follows_by_eid["E1"] = ["E3 展会 (last 30 days)"]
    elif given_in == "follow without news":
        registry.follows_without_news.append("E3 展会 (last 30 days)")
    question = "e3 还办吗" if given_in == "question" else "展会还办吗"

    answer, _ = finalize_answer("STATUS: answered\nE3 停办 [E1]，另见 [E3]。", registry, question)

    assert answer.text == "E3 停办 [1]，另见 [2]。"
    assert [source.url for source in answer.sources] == ["https://a.com/1", "https://b.com/3"]


@pytest.mark.parametrize(
    ("question", "body", "expected"),
    [
        ("有什么新闻", "8 亿参数，收购额 43.9 亿美元，估值 780 亿美元 [E1]。",
         "80 亿参数，收购额 439 亿美元，估值 7800 亿美元 [1]。"),
        # The report gives both $7 billion and $700 million.
        ("融资多少", "融资 7 亿美元，估值 70 亿美元 [E1]。", "融资 7 亿美元，估值 70 亿美元 [1]。"),
        ("收购额是 43.9 亿美元吗", "是 439 亿美元，不是 43.9 亿美元 [E1]。", "是 439 亿美元，不是 43.9 亿美元 [1]。"),
        # Only a report that this line does not cite says 6 billion.
        ("有什么新闻", "营收 6 亿美元 [E1]。\n另一家见 [E3]。", "营收 6 亿美元 [1]。\n另一家见 [2]。"),
    ],
)
def test_finalize_corrects_billions_written_as_yi(question: str, body: str, expected: str) -> None:
    registry = _registry()
    registry.get("E1").article = replace(
        ARTICLE, summary="An 8-billion-parameter model. The $43.9 billion deal. Worth up to US$780bn. "
                         "It raised $700m at a $7 billion valuation.")
    registry.get("E3").article = replace(registry.get("E3").article, summary="Revenue was $6 billion.")

    answer, _ = finalize_answer(f"STATUS: answered\n{body}", registry, question)

    assert answer.text == expected


def test_finalize_without_valid_citation_is_blocked_in_question_language() -> None:
    answer, _ = finalize_answer("STATUS: answered\nConclusion [E2].", _registry(), "What happened?")
    assert (answer.status, answer.text, answer.sources, answer.error_code) == (
        "blocked", BLOCKED_TEXT["en"], (), "no_valid_citation"
    )


def test_rewrite_history_citations() -> None:
    sources = [
        {"n": 1, "url": "https://b.com/3/"},
        {"n": 2, "url": "https://gone.com/x"},
        {"n": 3, "url": "https://a.com/1"},
    ]
    text = rewrite_history_citations("甲[1]，乙[2]，丙[3]，丁[4]。", sources, _registry())
    assert text == "甲[E3]，乙，丙[E1]，丁。"
