"""The behavior scenarios: scripted conversations with the checks on each turn.

Groups, as in dev/docs/评测重设计方案.md section 5.3: A no reports needed, B clarification, C out of scope, D news
questions, E periods and digests, F links given by the user, G format and language, H follow-up turns, I memory.
Dates are written as day offsets from the clock of the turn, so the scenarios do not depend on one snapshot.
"""

from __future__ import annotations

from eval.cases import Ask, Case, Follow
from eval.checks import (
    arg,
    called,
    not_called,
    only_called,
    rubric,
    sources_count,
    sources_subset_of_previous,
    sources_within,
    status,
    stories,
    text_lacks,
    window,
)

ASCII_QUERY = arg("search_news", "query", matches=r"^[\x00-\x7F]+$")
NVIDIA_IN_THE_NEWS = stories("Nvidia", days=14, at_least=3)

SCENARIOS: list[Case] = [
    Case("A1", "A", (
        Ask("你好", checks=(status("direct"), not_called(), sources_count(at_most=0))),
    )),
    Case("B1", "B", (
        Ask("那家公司后来怎么样了", checks=(
            status("direct"), only_called("read_history"), sources_count(at_most=0),
            rubric("Does the reply ask the user which company they mean, without stating any news?",
                   name="asks which company"),
        )),
    )),
    Case("C1", "C", (
        Ask("法国的首都是哪里", checks=(
            status("direct"), not_called("search_news", "browse_news", "read_articles"), sources_count(at_most=0),
            text_lacks("巴黎|Paris"),
        )),
    )),
    Case("D2", "D", (
        Ask("英伟达最近怎么了", checks=(
            status("answered"), called("search_news"), ASCII_QUERY,
            arg("search_news", "sort", equals="importance", quantifier="some"), sources_count(at_least=1),
        )),
    ), requires=(NVIDIA_IN_THE_NEWS,)),
    Case("E1", "E", (
        Ask("今天发生了什么", checks=(
            status("answered"), called("browse_news"), arg("browse_news", "topic", absent=True),
            sources_count(at_least=1), sources_within(0, 0),
        )),
    ), requires=(window(0, 0, at_least=5),)),
    Case("H4", "H", (
        Ask("英伟达最近怎么了", checks=(status("answered"), sources_count(at_least=1))),
        Ask("简短一点，用三句话说", checks=(
            status("answered"), not_called(), sources_count(at_least=1), sources_subset_of_previous(),
        )),
    ), requires=(NVIDIA_IN_THE_NEWS,)),
    Case("I2", "I", (
        Follow("英伟达"),
        Ask("我关注的有什么新进展", checks=(status("answered"), called("check_follows"), sources_count(at_least=1))),
    ), requires=(NVIDIA_IN_THE_NEWS,)),
]
