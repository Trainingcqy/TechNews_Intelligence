from __future__ import annotations

import os
import sys
import types
from contextlib import contextmanager
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest


# Add the project root directory to sys.path so tests can import local packages.
project_root = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import common.script_env  # noqa: E402

# Tests never read the developer's .env, which holds real keys and the production database address.
common.script_env.load_env = lambda path=None: None

import psycopg2  # noqa: E402
import psycopg2.pool  # noqa: E402


def _no_database(*args, **kwargs):
    raise RuntimeError("unit tests must not connect to the database")


# The configured database is the production one; a test that tries to connect fails instead of reaching it.
psycopg2.connect = _no_database
psycopg2.pool.SimpleConnectionPool = _no_database
psycopg2.pool.ThreadedConnectionPool = _no_database


@pytest.fixture()
def models_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Replace config/models.toml with the given sections plus two providers."""
    from common import model_settings

    def write(sections: str) -> None:
        path = tmp_path / "models.toml"
        providers = '[providers.deepseek]\ndefault_model = "d"\n[providers.vertex]\ndefault_model = "v"\n'
        path.write_text(sections + providers, encoding="utf-8")
        monkeypatch.setattr(model_settings, "MODELS_FILE", path)
        model_settings._settings.cache_clear()

    yield write
    model_settings._settings.cache_clear()


@pytest.fixture()
def agent_dependency_stubs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Replace common.db with a stub that has no database behind it."""
    db_mod = types.ModuleType("common.db")
    db_mod.get_conn = MagicMock()
    db_mod.put_conn = MagicMock()
    db_mod.init_db_pool = MagicMock()
    db_mod.close_db_pool = MagicMock()
    db_mod.fetch_dicts = MagicMock()

    @contextmanager
    def _unconfigured_db_context():
        raise RuntimeError("common.db test stub is not configured for DB access")
        yield  # pragma: no cover

    db_mod.db_cursor = _unconfigured_db_context
    db_mod.db_transaction = _unconfigured_db_context
    monkeypatch.setitem(sys.modules, "common.db", db_mod)
    yield
