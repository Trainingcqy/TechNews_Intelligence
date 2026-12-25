from __future__ import annotations

import os
from datetime import datetime, timezone
from unittest.mock import MagicMock

import psycopg2.errors
import pytest

import common.db
from eval import snapshot


@pytest.fixture(autouse=True)
def opened_pools(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """The arguments connect opens the pool with; the real pool would connect to the database .env names."""
    opened: list[dict] = []
    monkeypatch.setattr(common.db, "init_db_pool", lambda **kwargs: opened.append(kwargs))
    return opened


def _fake_conn(execute=None, rows=()):
    cur = MagicMock()
    if execute is not None:
        cur.execute.side_effect = execute
    cur.fetchall.return_value = list(rows)
    conn = MagicMock()
    conn.cursor.return_value = cur
    return conn


def test_connect_exits_when_marker_table_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_NAME", "DB")
    conn = _fake_conn(execute=psycopg2.errors.UndefinedTable("relation does not exist"))
    monkeypatch.setattr(common.db, "get_conn", lambda: conn)

    with pytest.raises(SystemExit):
        snapshot.connect("DB")


def test_connect_points_db_name_at_given_database_before_connecting(monkeypatch: pytest.MonkeyPatch,
                                                                    opened_pools: list[dict]) -> None:
    monkeypatch.setenv("DB_NAME", "DB")
    seen = []
    conn = _fake_conn(rows=[("eval_x", datetime(2026, 12, 2, tzinfo=timezone.utc), "DB", 1)])

    def get_conn():
        seen.append(os.environ["DB_NAME"])
        return conn

    monkeypatch.setattr(common.db, "get_conn", get_conn)

    snapshot.connect("eval_x", idle_connections=8)

    assert seen == ["eval_x"]
    assert opened_pools == [{"minconn": 8}]


def test_connect_exits_when_pool_is_already_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_NAME", "DB")
    monkeypatch.setattr(common.db, "_pool", MagicMock())
    get_conn = MagicMock()
    monkeypatch.setattr(common.db, "get_conn", get_conn)

    with pytest.raises(SystemExit):
        snapshot.connect("eval_x")

    get_conn.assert_not_called()
