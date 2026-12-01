from __future__ import annotations

from collections import Counter

from eval.behavior.scenarios import SCENARIOS
from eval.cases import Ask
from eval.checks import GLOBAL_CHECKS


def test_the_scenarios_load_with_unique_ids_and_check_names():
    assert not [case_id for case_id, count in Counter(case.id for case in SCENARIOS).items() if count > 1]
    global_names = {check.name for check in GLOBAL_CHECKS}
    for case in SCENARIOS:
        asks = [step for step in case.steps if isinstance(step, Ask)]
        assert asks, case.id
        assert set(case.skip_global) <= global_names, case.id
        for ask in asks:
            # A judgment is stored under the name of its check, so two checks of one turn must not share a name.
            names = [check.name for check in ask.checks]
            assert len(names) == len(set(names)), (case.id, ask.text)


def _turn(clock: str, days: list[str], calls: list[dict] | None = None) -> dict:
    return {"clock": clock, "sources": [{"n": i, "published_at": day} for i, day in enumerate(days, 1)],
            "calls": calls or []}


def test_the_last_weekend_is_the_weekend_of_the_week_before():
    from eval.behavior.scenarios import LAST_WEEKEND

    # 2026-12-01 is a Tuesday; 16:30 UTC on Saturday 11-28 is already Sunday 11-29 in the default zone.
    tuesday, sunday, monday = "2026-12-01T10:00:00+08:00", "2026-11-28T16:30:00+00:00", "2026-11-30T09:00:00+08:00"
    assert LAST_WEEKEND.run(_turn(tuesday, ["2026-11-28", "2026-11-29"]), []) is None
    assert LAST_WEEKEND.run(_turn(monday, ["2026-11-28", "2026-11-29"]), []) is None
    # 17:00 UTC on Sunday 11-29 is Monday 11-30 in the default zone, so the weekend just past is the last one.
    assert LAST_WEEKEND.run(_turn("2026-11-29T17:00:00+00:00", ["2026-11-28", "2026-11-29"]), []) is None
    assert "2026-11-30" in LAST_WEEKEND.run(_turn(tuesday, ["2026-11-29", "2026-11-30"]), [])
    assert "2026-11-27" in LAST_WEEKEND.run(_turn(tuesday, ["2026-11-27", "2026-11-28"]), [])
    # Asked on a Sunday, the weekend under way is this one, not the last.
    assert LAST_WEEKEND.run(_turn(sunday, ["2026-11-21", "2026-11-22"]), []) is None
    assert "2026-11-28" in LAST_WEEKEND.run(_turn(sunday, ["2026-11-22", "2026-11-28"]), [])


def test_the_official_filter_counts_only_executed_searches():
    from eval.behavior.scenarios import OFFICIAL_FILTER

    def call(name: str, disposition: str, **args) -> dict:
        return {"name": name, "disposition": disposition, "args": args}

    official = call("browse_news", "executed", publisher_kind="official")
    assert OFFICIAL_FILTER.run(_turn("2026-12-01T10:00:00+08:00", [], [call("search_news", "executed"), official]), []) is None
    for calls in ([call("search_news", "executed", publisher_kind="media")],
                  [call("search_news", "rejected", publisher_kind="official")],
                  [call("read_articles", "executed", publisher_kind="official")], []):
        assert OFFICIAL_FILTER.run(_turn("2026-12-01T10:00:00+08:00", [], calls), []) is not None
