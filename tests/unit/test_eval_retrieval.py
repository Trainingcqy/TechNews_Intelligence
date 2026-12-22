import math
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import agent.retrieval.search as rs
import agent.tools.search as tool_search
from agent.config import DEFAULT_ZONE, now_utc, using_zone
from agent.retrieval.hybrid import candidate_from_row
from agent.retrieval.rerank import resolve_rerank_mode
from eval.records import read_jsonl
from eval.retrieval import (
    _capturing,
    attribution,
    channel_breakdown,
    first_hit_ranks,
    fixed_query_metrics,
    in_agent_metrics,
    miss_categories,
    run_reference_searches,
    search_counts,
    unjudged_at_8,
)
from eval.snapshot import Snapshot

# 2026-12-01 04:00 in Asia/Shanghai, still 2026-11-30 in UTC.
SNAPSHOT = Snapshot(name="eval_20261201", taken_at=datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc),
                    source_db="news", articles=10)


def _row(article_id, story_id, text, semantic, exact):
    at = datetime(2026, 11, 20, tzinfo=timezone.utc)
    return (article_id, f"https://{article_id}.example", f"t{article_id}", "s", [], "news", "pub", "media",
            "en", at, at, "full", story_id, 1.0, text, semantic, exact, 0.5)


ROWS = [_row(1, 11, 0.4, 0.0, 0.0), _row(2, 12, 0.0, 0.7, 0.2)]


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.delenv("NEWS_RERANK_MODE", raising=False)
    state = SimpleNamespace(calls=[], vec=[0.1], rows=ROWS, scored=True, exc=None, stories=[12, 11])

    def embed(query):
        return state.vec

    def fetch(cur, **kwargs):
        return list(state.rows)

    def rerank(query, candidates, *, mode=None, top_k=None):
        ranked = list(reversed(candidates))
        if state.scored and len(candidates) > 1:
            return [{**c, "rerank_score": 0.9} for c in ranked]
        return ranked

    def search_stories(*, query, semantic=True, **kwargs):
        vec = rs.get_query_embedding(query) if semantic else None
        state.calls.append({"query": query, "semantic": semantic, "vec": vec,
                            "mode": os.environ.get("NEWS_RERANK_MODE"), "now": now_utc(),
                            "window": rs.time_window(kwargs["days"], kwargs["start_date"], kwargs["end_date"],
                                                     now=now_utc()), **kwargs})
        rows = rs.fetch_hybrid_rows(None, query=query)
        if state.exc:
            raise state.exc
        if resolve_rerank_mode() != "none" and rows:
            rs.rerank_candidates(query, [{**candidate_from_row(r), "payload": r} for r in rows], top_k=45)
        return SimpleNamespace(hits=[SimpleNamespace(stats=SimpleNamespace(story_id=s)) for s in state.stories])

    monkeypatch.setattr(rs, "get_query_embedding", embed)
    monkeypatch.setattr(rs, "fetch_hybrid_rows", fetch)
    monkeypatch.setattr(rs, "rerank_candidates", rerank)
    monkeypatch.setattr(tool_search, "search_stories", search_stories)
    state.originals = (embed, fetch, rerank, search_stories)
    return state


def _wrapped_names():
    return rs.get_query_embedding, rs.fetch_hybrid_rows, rs.rerank_candidates, tool_search.search_stories


SEARCH_QUESTIONS = {
    "f1": {"category": "fact", "search": {"query": "OpenAI"}},
    "f2": {"category": "fact", "search": {"query": "Nvidia", "sort": "importance", "days": 3}},
    "p1": {"category": "period"},
}


def test_product_run_records_stages_under_snapshot_clock(fake, tmp_path):
    out = tmp_path / "retrieval.jsonl"
    with using_zone(timezone.utc):
        assert run_reference_searches(SEARCH_QUESTIONS, snapshot=SNAPSHOT, out_path=out) == {"ok": 2, "failed": 0}
    first, second = read_jsonl(out)
    assert first["pool"] == [
        {"article_id": 1, "story_id": 11, "text_score": 0.4, "semantic_score": 0.0, "exact_score": 0.0},
        {"article_id": 2, "story_id": 12, "text_score": 0.0, "semantic_score": 0.7, "exact_score": 0.2},
    ]
    assert first["reranked"] == [2, 1]
    assert first["stories"] == [12, 11]
    assert first["error"] is None
    assert second["args"] == {"query": "Nvidia", "sort": "importance", "days": 3, "start_date": None, "end_date": None}
    calls = fake.calls
    assert [c["query"] for c in calls] == ["OpenAI", "Nvidia"]
    assert all(c["semantic"] and c["mode"] is None and c["limit"] == 20 for c in calls)
    assert calls[0]["now"] == SNAPSHOT.taken_at
    # days counts calendar days in Asia/Shanghai, where the snapshot is already on 12-01.
    assert calls[0]["window"][0] == datetime(2026, 11, 18, tzinfo=DEFAULT_ZONE)
    assert calls[1]["window"][0] == datetime(2026, 11, 29, tzinfo=DEFAULT_ZONE)
    assert _wrapped_names() == fake.originals


@pytest.mark.parametrize("saved", ["llm_rerank", None])
def test_no_rerank_sets_mode_only_during_run(fake, tmp_path, monkeypatch, saved):
    if saved:
        monkeypatch.setenv("NEWS_RERANK_MODE", saved)
    out = tmp_path / "retrieval.jsonl"
    run_reference_searches(SEARCH_QUESTIONS, snapshot=SNAPSHOT, out_path=out, config="no_rerank", only="f1")
    assert fake.calls[0]["mode"] == "none"
    assert os.environ.get("NEWS_RERANK_MODE") == saved
    (record,) = read_jsonl(out)
    assert (record["config"], record["reranked"], record["error"]) == ("no_rerank", None, None)


def test_no_semantic_fails_the_query_embedding_only_during_run(fake, tmp_path):
    out = tmp_path / "retrieval.jsonl"
    run_reference_searches(SEARCH_QUESTIONS, snapshot=SNAPSHOT, out_path=out, config="no_semantic", only="f1")
    assert (fake.calls[0]["semantic"], fake.calls[0]["vec"]) == (True, None)
    (record,) = read_jsonl(out)
    assert record["error"] is None
    assert record["reranked"] == [2, 1]
    assert _wrapped_names() == fake.originals


def test_raw_question_searches_with_the_question_and_keeps_the_other_arguments(fake, tmp_path):
    questions = {"f2": {**SEARCH_QUESTIONS["f2"], "question": "英伟达最近怎么了"}}
    out = tmp_path / "retrieval.jsonl"
    run_reference_searches(questions, snapshot=SNAPSHOT, out_path=out, config="raw_question")
    (call,) = fake.calls
    assert (call["query"], call["sort"], call["days"], call["limit"]) == ("英伟达最近怎么了", "importance", 3, 20)
    (record,) = read_jsonl(out)
    assert (record["config"], record["args"]["query"], record["error"]) == ("raw_question", "英伟达最近怎么了", None)


@pytest.mark.parametrize("config, change, error", [
    ("product", {"vec": None}, "embedding_failed"),
    ("no_rerank", {"vec": None}, "embedding_failed"),
    ("product", {"scored": False}, "rerank_failed"),
    ("no_semantic", {"scored": False}, "rerank_failed"),
    ("product", {"scored": False, "rows": ROWS[:1]}, None),
])
def test_degraded_retrieval_is_recorded_as_failure(fake, tmp_path, config, change, error):
    for name, value in change.items():
        setattr(fake, name, value)
    out = tmp_path / "retrieval.jsonl"
    counts = run_reference_searches(SEARCH_QUESTIONS, snapshot=SNAPSHOT, out_path=out, config=config, only="f1")
    (record,) = read_jsonl(out)
    assert record["error"] == error
    assert counts == {"ok": int(error is None), "failed": int(error is not None)}


def test_exception_is_recorded_with_the_pool_fetched_so_far(fake, tmp_path):
    fake.exc = RuntimeError("connection reset")
    out = tmp_path / "retrieval.jsonl"
    counts = run_reference_searches(SEARCH_QUESTIONS, snapshot=SNAPSHOT, out_path=out, only="f1")
    (record,) = read_jsonl(out)
    assert "connection reset" in record["error"]
    assert record["stories"] == []
    assert [p["article_id"] for p in record["pool"]] == [1, 2]
    assert counts == {"ok": 0, "failed": 1}
    assert _wrapped_names() == fake.originals


def test_resume_skips_only_successful_records_of_the_same_config(fake, tmp_path):
    out = tmp_path / "retrieval.jsonl"
    out.write_text(
        '{"qid": "f1", "config": "product", "error": null}\n'
        '{"qid": "f2", "config": "product", "error": "embedding_failed"}\n'
        '{"qid": "f3", "config": "no_rerank", "error": null}\n',
        encoding="utf-8",
    )
    questions = {qid: {"category": "fact", "search": {"query": qid}} for qid in ("f1", "f2", "f3", "g1")}
    assert run_reference_searches(questions, snapshot=SNAPSHOT, out_path=out, only="f") == {"ok": 2, "failed": 0}
    assert [c["query"] for c in fake.calls] == ["f2", "f3"]


def test_capturing_restores_the_wrapped_names_after_an_exception(fake):
    with pytest.raises(RuntimeError):
        with _capturing():
            assert rs.fetch_hybrid_rows is not fake.originals[1]
            raise RuntimeError("boom")
    assert _wrapped_names() == fake.originals


# --- metrics ---

E2_LABELS = {"80": "subject"} | {str(s): "mention" for s in range(81, 90)}
QUESTIONS = {
    "f1": {"category": "fact", "groups": [[10, 11]]},
    "f2": {"category": "fact", "groups": [[20]]},
    "f3": {"category": "fact", "groups": [[70]]},
    "e1": {"category": "entity", "groups": [[30], [31]],
           "labels": {"30": "subject", "31": "subject", "32": "mention", "33": "unrelated", "34": "mention"}},
    "e2": {"category": "entity", "groups": [[80]], "labels": E2_LABELS},
    "e3": {"category": "entity", "groups": [[90]], "labels": {"90": "unrelated"}},
    "v1": {"category": "event", "groups": [[40], [41], [42]]},
    "p1": {"category": "period"},
}


def P(article_id, story_id, text=0.0, semantic=0.0, exact=0.0):
    return {"article_id": article_id, "story_id": story_id, "text_score": text, "semantic_score": semantic,
            "exact_score": exact}


def rec(qid, stories, pool=(), reranked=None, config="product", error=None):
    return {"qid": qid, "config": config, "args": {}, "stories": list(stories), "pool": list(pool),
            "reranked": reranked, "latency_ms": 1, "error": error}


RECORDS = [
    rec("f1", [50, 60, 11], [P(101, 50, 1), P(102, 11, semantic=0.5), P(103, 10, 1, 0.5, 1)], [103, 101]),
    rec("f2", [1, 2, 3, 4, 5, 6, 7, 8, 20], [P(201, 21, 1), P(202, 20, 1, exact=1)], [201]),
    rec("f3", list(range(100, 120)) + [70], [P(302, None, 1), P(301, 70)]),
    rec("e1", [32, 30, 99, 33, 98, 97, 96, 95, 94, 31], [P(401, 30, 1, 1), P(402, 32, 1), P(403, 31, exact=1)],
        [401, 402]),
    rec("e2", [81]),
    rec("e3", [], [P(901, 90, exact=1)]),
    rec("v1", [40] + list(range(200, 213)) + [41], [P(501, 40, semantic=0.3), P(502, 41, 2, 0.3, 1)], [501]),
    rec("p1", [1], [P(1, 1, 1)]),
    rec("zz", [1], [P(1, 1, 1)]),
]


def test_fixed_query_metrics():
    m = fixed_query_metrics(RECORDS, QUESTIONS)
    assert m["pool_recall"] == {"f1": [(1, 1)], "f2": [(1, 1)], "f3": [(1, 1)], "e1": [(2, 2)], "e2": [(0, 1)],
                                "e3": [(1, 1)], "v1": [(2, 3)]}
    assert m["rerank_recall"] == {"f1": [(1, 1)], "f2": [(0, 1)], "f3": [(1, 1)], "e1": [(1, 2)], "e2": [(0, 1)],
                                  "e3": [(1, 1)], "v1": [(1, 3)]}
    assert m["recall@20"] == {"f1": [(1, 1)], "f2": [(1, 1)], "f3": [(0, 1)], "e1": [(2, 2)], "e2": [(0, 1)],
                              "e3": [(0, 1)], "v1": [(2, 3)]}
    assert m["recall@8"] == {"f1": [(1, 1)], "f2": [(0, 1)], "f3": [(0, 1)], "e1": [(1, 2)], "e2": [(0, 1)],
                             "e3": [(0, 1)], "v1": [(1, 3)]}
    assert m["mrr"] == {"f1": [(pytest.approx(1 / 3), 1)], "f2": [(pytest.approx(1 / 9), 1)], "f3": [(0, 1)]}
    assert m["precision@8"] == {"e1": [(1, 8)], "e2": [(0, 1)]}
    # e1: mention at rank 1, subject at rank 2; ideal 2, 2, 1, 1 over ranks 1-4.
    e1 = (1 + 2 / math.log2(3)) / (2 + 2 / math.log2(3) + 1 / 2 + 1 / math.log2(5))
    # e2: one mention at rank 1; ideal keeps 8 of its 10 labelled stories: the subject and 7 mentions.
    e2 = 1 / (2 + 1 / math.log2(3) + 1 / 2 + 1 / math.log2(5) + 1 / math.log2(6) + 1 / math.log2(7) + 1 / 3
              + 1 / math.log2(9))
    assert m["ndcg@8"] == {"e1": [(pytest.approx(e1), 1)], "e2": [(pytest.approx(e2), 1)]}
    assert e1 == pytest.approx(0.5395, abs=1e-4) and e2 == pytest.approx(0.2019, abs=1e-4)


def test_entity_without_gold_groups_is_scored_by_its_labels_only():
    questions = {"e": {"category": "entity", "groups": [], "labels": {"95": "subject", "96": "mention"}}}
    m = fixed_query_metrics([rec("e", [96, 95, 1], [P(1, 95, 1)])], questions)
    assert m["precision@8"] == {"e": [(1, 3)]}
    assert m["ndcg@8"] == {"e": [(pytest.approx((1 + 2 / math.log2(3)) / (2 + 1 / math.log2(3))), 1)]}
    assert all(m[name] == {} for name in ("pool_recall", "rerank_recall", "recall@8", "recall@20", "mrr"))


def test_channel_breakdown_takes_the_first_pool_report_of_each_group():
    assert channel_breakdown(RECORDS, QUESTIONS) == {
        "semantic": 2, "lexical+exact": 1, "none": 1, "lexical+semantic": 1, "exact": 2,
        "lexical+semantic+exact": 1,
    }


def test_unjudged_at_8_counts_unlabelled_entity_stories_in_top_8():
    assert unjudged_at_8(RECORDS, QUESTIONS) == 5


def S(step, index, stories, pool=None, reranked=None, name="search_news"):
    return {"step": step, "index": index, "name": name, "args": {}, "stories": stories, "pool": pool,
            "reranked": reranked}


def T(case, searches, rep=0, status="answered", degraded=False):
    return {"case": case, "rep": rep, "status": status, "degraded": degraded, "searches": searches}


TURNS = [
    T("f1", [S(2, 0, [11]), S(1, 1, [10]), S(1, 0, [60, 70, 10]), S(0, 0, [11], name="browse_news")]),
    T("f1", [S(1, 0, [11], name="browse_news")], rep=1),
    T("f2", [S(1, 0, [21], [P(201, 21), P(202, 20)], [201])], status="not_found"),
    T("e1", [S(1, 0, [30], [P(401, 30), P(403, 31)], [401, 403])]),
    T("e1", [S(1, 0, [], [P(403, 31)], None), S(2, 0, [], None, None)], rep=1),
    T("v1", [S(1, 0, [], [P(501, 40)], []), S(2, 0, [99, 98, 41], [P(502, 40), P(503, 42)], [502]),
             S(3, 0, [], None, None)]),
    T("f2", [S(1, 0, [20])], rep=2, status="error"),
    T("f2", [S(1, 0, [20])], rep=3, status="stopped"),
    T("f2", [S(1, 0, [20])], rep=4, degraded=True),
    T("p1", [S(1, 0, [1])]),
    T("f2", [S(1, 0, [5, 20])], rep=1),
]


def test_in_agent_metrics():
    assert in_agent_metrics(TURNS, QUESTIONS) == {"e2e_recall": {
        "f1": [(1, 1), (0, 1)], "f2": [(0, 1), (1, 1)], "e1": [(1, 2), (0, 2)], "v1": [(1, 3)],
    }}


def test_first_hit_ranks_use_the_first_search_by_step_and_index():
    assert first_hit_ranks(TURNS, QUESTIONS) == [3, 1, 3, 2]


def test_search_counts():
    assert search_counts(TURNS, QUESTIONS) == [3, 0, 1, 1, 2, 3, 1]


def test_miss_categories_take_the_farthest_stage_over_searches():
    assert miss_categories(TURNS, QUESTIONS) == {"no_search": 1, "not_in_pool": 1, "cut_by_rerank": 2,
                                                 "beyond_limit": 3}


def test_attribution():
    records = [r for r in RECORDS if r["qid"] != "v1"] + [
        rec("v1", [40, 41, 42], error="rerank_failed"),
        rec("f2", [20], config="no_rerank"),
    ]
    turns = TURNS + [T("f1", [S(1, 0, [10])], rep=2)]
    assert attribution(records, turns, QUESTIONS) == {"both": 3, "reference_only": 2, "agent_only": 1, "neither": 3}
