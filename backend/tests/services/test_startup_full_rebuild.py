"""Tests for the full-rebuild backstop firing at scheduler start.

A table refreshing daily never reaches the periodic tick's backstop when the
service restarts more often than its interval, so the scheduler checks the
persisted `_last_full_rebuild_<table>` KV once before its first sleep.
"""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.config.db.duckdb import duckdb_config
from app.services import sync_engine
from app.services.duckdb_store import DuckDBStore
from app.services.sync_engine import SyncResult, _sync_split, _try_sync_lock, periodic_sync_loop

_HS = "human_signals_data"
_MON = "monitoring_data"
_KPI = "kpi_data"


def _cfg(refresh_minutes: int, rebuild_hours: int) -> SimpleNamespace:
    return SimpleNamespace(
        refresh_interval_minutes=refresh_minutes,
        full_rebuild_interval_hours=rebuild_hours,
        is_configured=True,
        has_query=True,
        enabled=True,
    )


@pytest.fixture
def store(tmp_path) -> Iterator[DuckDBStore]:
    s = DuckDBStore(str(tmp_path / "test.duckdb"))
    yield s
    s._conn.close()


def _ago(hours: float) -> str:
    return (datetime.now(tz=UTC) - timedelta(hours=hours)).isoformat()


def _patch_configs(
    monitoring: SimpleNamespace,
    human_signals: SimpleNamespace,
    eval_cfg: SimpleNamespace,
    kpi: SimpleNamespace,
) -> Any:
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch("app.config.db.monitoring.monitoring_db_config", monitoring))
    stack.enter_context(patch("app.config.db.human_signals.human_signals_db_config", human_signals))
    stack.enter_context(patch("app.config.db.eval_db.eval_db_config", eval_cfg))
    stack.enter_context(patch("app.config.db.kpi.kpi_db_config", kpi))
    return stack


class _Recorder:
    """Stands in for sync_dataset: records order, concurrency and force_full."""

    def __init__(self, store: DuckDBStore) -> None:
        self.store = store
        self.calls: list[tuple[str, bool]] = []
        self.active = 0
        self.max_active = 0

    async def __call__(
        self, config: Any, table: str, store: DuckDBStore, force_full: bool = False, **_: Any
    ) -> SyncResult:
        self.calls.append((table, force_full))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.active -= 1
        if force_full:
            store.set_kv(f"_last_full_rebuild_{table}", datetime.now(tz=UTC).isoformat())
        return SyncResult(table, 1, 0.0, "success")


async def _run_loop_briefly(store: DuckDBStore, recorder: _Recorder) -> None:
    with patch.object(sync_engine, "sync_dataset", recorder):
        task = asyncio.create_task(periodic_sync_loop(store))
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        await task


async def test_overdue_table_gets_one_full_rebuild_at_start(store: DuckDBStore) -> None:
    store.set_kv(f"_last_full_rebuild_{_HS}", _ago(30))
    recorder = _Recorder(store)
    with _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        await _run_loop_briefly(store, recorder)

    assert recorder.calls == [(_HS, True)]


async def test_recently_rebuilt_table_is_not_rebuilt_at_start(store: DuckDBStore) -> None:
    store.set_kv(f"_last_full_rebuild_{_HS}", _ago(2))
    recorder = _Recorder(store)
    with _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        await _run_loop_briefly(store, recorder)

    assert recorder.calls == []


async def test_table_without_kv_counts_as_due(store: DuckDBStore) -> None:
    # First start, or a snapshot that predates the key: no
    # `_last_full_rebuild_<table>` row, so one full rebuild runs.
    assert store.get_kv(f"_last_full_rebuild_{_HS}") is None
    recorder = _Recorder(store)
    with _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        await _run_loop_briefly(store, recorder)

    assert recorder.calls == [(_HS, True)]
    assert store.get_kv(f"_last_full_rebuild_{_HS}") is not None


async def test_table_without_rebuild_interval_is_untouched(store: DuckDBStore) -> None:
    recorder = _Recorder(store)
    with _patch_configs(_cfg(0, 0), _cfg(0, 0), _cfg(0, 0), _cfg(1440, 0)):
        await _run_loop_briefly(store, recorder)

    assert recorder.calls == []


async def test_due_rebuilds_run_one_table_at_a_time(store: DuckDBStore) -> None:
    store.set_kv(f"_last_full_rebuild_{_MON}", _ago(30))
    store.set_kv(f"_last_full_rebuild_{_HS}", _ago(30))
    recorder = _Recorder(store)
    with _patch_configs(_cfg(60, 24), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        await _run_loop_briefly(store, recorder)

    assert recorder.calls == [(_MON, True), (_HS, True)]
    assert recorder.max_active == 1


async def test_table_just_rebuilt_full_by_startup_sync_is_skipped(store: DuckDBStore) -> None:
    # Cold start / empty store: the startup sync does a FULL sync, which writes
    # a fresh `_last_full_rebuild_<table>`; the scheduler must not repeat it.
    recorder = _Recorder(store)
    await recorder(_cfg(1440, 24), _HS, store, force_full=False)  # not a rebuild: no KV written
    assert store.get_kv(f"_last_full_rebuild_{_HS}") is None
    await recorder(_cfg(1440, 24), _HS, store, force_full=True)  # startup FULL sync
    recorder.calls.clear()

    with _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        await _run_loop_briefly(store, recorder)

    assert recorder.calls == []


async def test_failed_rebuild_does_not_block_next_table(store: DuckDBStore) -> None:
    store.set_kv(f"_last_full_rebuild_{_MON}", _ago(30))
    store.set_kv(f"_last_full_rebuild_{_HS}", _ago(30))
    recorder = _Recorder(store)
    calls: list[str] = []

    async def flaky(config: Any, table: str, st: DuckDBStore, **kw: Any) -> SyncResult:
        calls.append(table)
        if table == _MON:
            raise RuntimeError("boom")
        return await recorder(config, table, st, **kw)

    with (
        _patch_configs(_cfg(60, 24), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)),
        patch.object(sync_engine, "sync_dataset", flaky),
    ):
        task = asyncio.create_task(periodic_sync_loop(store))
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        await task

    assert calls[:2] == [_MON, _HS]


async def test_lifespan_returns_before_due_rebuild_starts(store: DuckDBStore) -> None:
    """Startup (lifespan up to `yield`) must not wait on, or run, the rebuild.

    The startup sync is held open: the lifespan still yields, and the due
    rebuild only starts after that sync finishes.
    """
    from app.main import app, lifespan

    store.set_kv(f"_last_full_rebuild_{_HS}", _ago(30))
    recorder = _Recorder(store)
    startup_gate = asyncio.Event()

    async def fake_startup_sync(*_: Any, **__: Any) -> list[SyncResult]:
        await startup_gate.wait()
        return []

    with (
        _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)),
        patch.object(duckdb_config, "enabled", True),
        patch.object(duckdb_config, "sync_mode", "startup"),
        patch("app.services.duckdb_store.get_store", return_value=store),
        patch("app.services.snapshot.restore_snapshot_if_available", return_value=False),
        patch("app.services.sync_engine.sync_with_lock", fake_startup_sync),
        patch.object(sync_engine, "sync_dataset", recorder),
    ):
        async with lifespan(app):
            # Lifespan has yielded: the app would be serving /health now.
            for _ in range(10):
                await asyncio.sleep(0)
            assert recorder.calls == []

            startup_gate.set()
            for _ in range(20):
                await asyncio.sleep(0)
            assert recorder.calls == [(_HS, True)]


async def test_real_cold_start_sync_writes_kv_so_scheduler_skips_it(
    store: DuckDBStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real non-forced sync on an empty store takes the non-incremental branch
    # and records the rebuild time itself; the scheduler must then see it as fresh.
    async def fake_sync_internal_table(
        config: Any, table_name: str, store: DuckDBStore, **_: Any
    ) -> SyncResult:
        store._conn.execute(f"CREATE TABLE {table_name} AS SELECT 1 AS dataset_id")
        return SyncResult(table_name, 1, 0.0, "success")

    monkeypatch.setattr(sync_engine, "_sync_internal_table", fake_sync_internal_table)
    split_cfg = SimpleNamespace(
        dataset_query="SELECT 1",
        results_query="SELECT 1",
        incremental_column=None,
        dataset_primary_key=None,
        results_primary_key=None,
        incremental_lag_minutes=0,
    )
    assert store.get_kv(f"_last_full_rebuild_{_HS}") is None

    result = await _sync_split(split_cfg, _HS, store, force_full=False)

    assert result.status == "success", result.error
    assert store.get_kv(f"_last_full_rebuild_{_HS}") is not None

    recorder = _Recorder(store)
    with _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        await _run_loop_briefly(store, recorder)
    assert recorder.calls == []


async def test_start_rebuild_skipped_while_sync_lock_is_held(store: DuckDBStore) -> None:
    store.set_kv(f"_last_full_rebuild_{_HS}", _ago(30))
    recorder = _Recorder(store)
    with _patch_configs(_cfg(0, 0), _cfg(1440, 24), _cfg(0, 0), _cfg(0, 0)):
        with _try_sync_lock(store) as held:
            assert held
            await _run_loop_briefly(store, recorder)
        assert recorder.calls == []

        await _run_loop_briefly(store, recorder)
    assert recorder.calls == [(_HS, True)]
