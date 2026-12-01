from __future__ import annotations

import pytest

from agent.retrieval.recall_profile import PROFILE_BASE, PROFILE_WIDE, resolve_recall_profile


def _profile(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("EVAL_RECALL_PROFILE", raising=False)
    else:
        monkeypatch.setenv("EVAL_RECALL_PROFILE", value)
    return resolve_recall_profile()


@pytest.mark.parametrize(("value", "expected"), [
    (None, PROFILE_BASE),
    (PROFILE_WIDE, PROFILE_WIDE),
    ("unknown_profile", PROFILE_BASE),
])
def test_recall_profile_is_named_by_env_and_falls_back_to_base(monkeypatch, value, expected) -> None:
    assert _profile(monkeypatch, value).profile == expected


def test_wide_profile_recalls_more_than_base(monkeypatch) -> None:
    base, wide = _profile(monkeypatch, PROFILE_BASE), _profile(monkeypatch, PROFILE_WIDE)
    assert wide.sim_floor < base.sim_floor
    assert wide.query_cand_multiplier > base.query_cand_multiplier
    assert wide.query_cand_max > base.query_cand_max


def test_recall_profile_prefers_new_env_over_legacy(monkeypatch) -> None:
    monkeypatch.setenv("EVAL_RECALL_PROFILE", PROFILE_BASE)
    monkeypatch.setenv("SEMANTIC_POOL_SIM_FLOOR", "0.33")
    monkeypatch.setenv("EVAL_RECALL_SIM_FLOOR", "0.17")
    monkeypatch.setenv("EVAL_RECALL_QUERY_CAND_MULTIPLIER", "9")
    monkeypatch.setenv("EVAL_RECALL_QUERY_CAND_MAX", "111")
    profile = resolve_recall_profile()
    assert profile.sim_floor == 0.17
    assert profile.query_cand_multiplier == 9
    assert profile.query_cand_max == 111
