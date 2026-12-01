from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from agent.config import DEFAULT_ZONE, AgentConfig, load_config, now_utc, using_clock, zone_named


def test_load_config_defaults(monkeypatch) -> None:
    monkeypatch.delenv("AGENT_MAX_STEPS", raising=False)
    monkeypatch.delenv("AGENT_HISTORY_TURNS", raising=False)
    assert load_config() == AgentConfig()


def test_load_config_env_overrides_only_the_two_fields(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_MAX_STEPS", "2")
    monkeypatch.setenv("AGENT_HISTORY_TURNS", "2")
    cfg = load_config()
    assert cfg.max_steps == 2
    assert cfg.history_turns == 2
    assert cfg.max_calls_per_step == AgentConfig().max_calls_per_step


def test_load_config_blank_env_keeps_default(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_MAX_STEPS", "  ")
    assert load_config().max_steps == AgentConfig().max_steps


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("America/New_York", ZoneInfo("America/New_York")),
        (None, DEFAULT_ZONE),
        ("", DEFAULT_ZONE),
        ("Mars/Base", DEFAULT_ZONE),
        # a directory of the zone database
        ("America", DEFAULT_ZONE),
        ("../etc/passwd", DEFAULT_ZONE),
    ],
)
def test_zone_named_falls_back_to_the_default(name, expected) -> None:
    assert zone_named(name) is expected


def test_now_utc_is_the_injected_clock_inside_the_block_and_the_system_time_outside() -> None:
    clock = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)
    with using_clock(clock):
        assert now_utc() == clock
        with using_clock(None):
            assert now_utc() == clock
    assert abs(now_utc() - datetime.now(timezone.utc)) < timedelta(seconds=5)
    # A naive value would be read as local time.
    with pytest.raises(ValueError), using_clock(datetime(2026, 11, 27, 17, 0)):
        pass
