"""A sync that reaches max_sync_rows keeps what it read and must say so in the logs.

The read stops at the cap, the dropped rows never reach DuckDB, and the sync still
finishes as a success, so the warning is the only signal an operator watching the
logs gets.
"""

import logging
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import app.services.db as db_backends
from app.services import sync_engine
from app.services.duckdb_store import DuckDBStore
from app.services.sync_engine import _sync_internal_table


@pytest.fixture
def store(tmp_path) -> DuckDBStore:
    s = DuckDBStore(str(tmp_path / "test.duckdb"))
    yield s
    s._conn.close()


def _fake_read(*, truncated: bool):
    async def fake_chunked_read(**_: Any):
        yield pd.DataFrame({"id": [1, 2, 3]}), truncated

    return fake_chunked_read


def _config() -> SimpleNamespace:
    return SimpleNamespace(query="SELECT 1", db_type="bigquery")


@pytest.fixture(autouse=True)
def no_copy_backend(monkeypatch) -> None:
    # A backend with no COPY support sends the sync down the chunked read, as BigQuery does.
    backend = SimpleNamespace(build_connection_params=lambda _config: {})
    monkeypatch.setattr(db_backends, "get_backend", lambda _db_type: backend)


async def test_truncated_sync_logs_a_warning(store, monkeypatch, caplog) -> None:
    monkeypatch.setattr(sync_engine, "_chunked_read", _fake_read(truncated=True))

    with caplog.at_level(logging.WARNING, logger=sync_engine.__name__):
        result = await _sync_internal_table(_config(), "kpi_data", store)

    assert result.status == "success", result.error
    assert result.truncated
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "kpi_data" in warnings[0]
    assert "max_sync_rows" in warnings[0]
    assert "3 rows" in warnings[0]


async def test_complete_sync_logs_no_warning(store, monkeypatch, caplog) -> None:
    monkeypatch.setattr(sync_engine, "_chunked_read", _fake_read(truncated=False))

    with caplog.at_level(logging.WARNING, logger=sync_engine.__name__):
        result = await _sync_internal_table(_config(), "kpi_data", store)

    assert result.status == "success", result.error
    assert not result.truncated
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
