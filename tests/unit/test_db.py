from __future__ import annotations

import threading

import psycopg2

from common import db


class _Conn:
    def __init__(self, is_open: bool) -> None:
        self.is_open = is_open

    def poll(self) -> None:
        if not self.is_open:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")


class _Pool:
    def __init__(self, idle: list[_Conn]) -> None:
        self.minconn = len(idle)
        self.idle = idle
        self.closed: list[_Conn] = []

    def getconn(self) -> _Conn:
        return self.idle.pop(0) if self.idle else _Conn(is_open=True)

    def putconn(self, conn: _Conn, close: bool = False) -> None:
        assert close
        self.closed.append(conn)


def test_get_conn_passes_over_every_idle_connection_the_server_closed(monkeypatch):
    stale = [_Conn(is_open=False) for _ in range(3)]
    pool = _Pool(list(stale))
    monkeypatch.setattr(db, "_pool", pool)
    monkeypatch.setattr(db, "_slots", threading.BoundedSemaphore(4))

    assert db.get_conn().is_open
    assert pool.closed == stale

    kept = _Conn(is_open=True)
    pool.idle = [_Conn(is_open=False), kept, _Conn(is_open=False)]

    assert db.get_conn() is kept
