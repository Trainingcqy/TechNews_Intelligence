"""数据库连接池管理。"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager, suppress
from typing import Any, Iterator

import psycopg2
import psycopg2.pool
from psycopg2 import extensions


CONN_WAIT_SEC = 5

_pool: psycopg2.pool.ThreadedConnectionPool | None = None
_slots: threading.BoundedSemaphore | None = None


def init_db_pool(maxconn: int = 30, minconn: int = 1):
    """Create the connection pool from the environment.

    A step runs up to five tool calls at once, and check_follows up to eight searches, each holding a
    connection; when the pool is full, get_conn waits up to CONN_WAIT_SEC seconds and then raises. The pool opens
    minconn connections at once and keeps that many idle; a connection returned above that closes, so maxconn only
    caps concurrency. A process far from the database raises minconn, because each new connection costs it several
    round trips.
    """
    global _pool, _slots
    if _pool is not None:
        return
    _slots = threading.BoundedSemaphore(maxconn)
    _pool = psycopg2.pool.ThreadedConnectionPool(
        minconn=minconn,
        maxconn=maxconn,
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "5555")),
        dbname=os.getenv("DB_NAME", "DB"),
        user=os.getenv("DB_USER", ""),
        password=os.getenv("DB_PASS", ""),
    )


def is_pool_open() -> bool:
    return _pool is not None


def get_conn():
    """Take a connection from the pool, waiting up to CONN_WAIT_SEC seconds when it is full."""
    if _pool is None:
        init_db_pool()
    if not _slots.acquire(timeout=CONN_WAIT_SEC):
        raise psycopg2.pool.PoolError("connection pool exhausted")
    try:
        # The server closes idle connections when it restarts, and every idle one of the pool can be in that state.
        for _ in range(_pool.minconn):
            conn = _pool.getconn()
            try:
                conn.poll()
                return conn
            except psycopg2.Error:
                _pool.putconn(conn, close=True)
        return _pool.getconn()
    except BaseException:
        _slots.release()
        raise


def _reset_connection_state(conn) -> bool:
    """Return True when connection can be safely returned to pool."""
    if conn is None or conn.closed:
        return False

    try:
        tx_status = conn.get_transaction_status()
    except Exception:
        return False

    if tx_status != extensions.TRANSACTION_STATUS_IDLE:
        try:
            conn.rollback()
        except Exception:
            return False

    return True


def put_conn(conn):
    """归还连接到连接池，回池前强制清理脏事务状态。"""
    if _pool is None or conn is None:
        return

    should_close = not _reset_connection_state(conn)
    try:
        _pool.putconn(conn, close=should_close)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
    finally:
        _slots.release()


@contextmanager
def db_cursor(
    *, commit: bool = False,
) -> Iterator[tuple[psycopg2.extensions.connection, psycopg2.extensions.cursor]]:
    """Yield (conn, cur), and handle rollback/put_conn on all exit paths."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        yield conn, cur
        if commit:
            conn.commit()
    except Exception:
        if not conn.closed:
            with suppress(Exception):
                conn.rollback()
        raise
    finally:
        with suppress(Exception):
            cur.close()
        put_conn(conn)


def fetch_dicts(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    with db_cursor() as (_, cur):
        cur.execute(sql, params)
        columns = [item[0] for item in cur.description or []]
        rows = cur.fetchall()
    return [dict(zip(columns, row)) for row in rows]


@contextmanager
def db_transaction() -> Iterator[tuple[psycopg2.extensions.connection, psycopg2.extensions.cursor]]:
    """Shortcut context manager for write transactions (auto-commit on success)."""
    with db_cursor(commit=True) as resources:
        yield resources


def close_db_pool():
    """关闭连接池。"""
    global _pool
    if _pool is not None:
        _pool.closeall()
        _pool = None
