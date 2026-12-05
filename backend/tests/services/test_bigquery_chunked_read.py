"""BigQuery's chunked read must not block the event loop.

The query, page fetch, DataFrame build and column normalisation all run on one worker
thread feeding a bounded queue, so a concurrent coroutine keeps getting scheduled for the
whole read.
"""

import asyncio
import sys
import threading
import time
import types
from typing import Any

import pandas as pd
import pytest

from app.services.db._bigquery import BigQueryBackend

PAGE_DELAY_S = 0.05


class _FakePages:
    def __init__(self, pages: list[list[dict[str, Any]]], tracker: dict[str, Any], delay: float):
        self._pages = pages
        self._tracker = tracker
        self._delay = delay

    @property
    def pages(self):
        for page in self._pages:
            time.sleep(self._delay)  # a blocking network page fetch
            self._tracker["fetched"] += 1
            self._tracker["threads"].add(threading.get_ident())
            yield page


class _FakeClient:
    def __init__(self, pages, tracker, delay):
        self._result = _FakePages(pages, tracker, delay)

    def query(self, *_: Any, **__: Any):
        return self

    def result(self, **_: Any) -> _FakePages:
        return self._result


@pytest.fixture
def tracker() -> dict[str, Any]:
    return {"fetched": 0, "threads": set()}


@pytest.fixture(autouse=True)
def fake_bigquery(monkeypatch) -> None:
    mod = types.ModuleType("google.cloud.bigquery")
    mod.QueryJobConfig = lambda **kw: types.SimpleNamespace(**kw)  # type: ignore[attr-defined]
    mod.DatasetReference = lambda p, d: (p, d)  # type: ignore[attr-defined]
    cloud = sys.modules.get("google.cloud") or types.ModuleType("google.cloud")
    google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", mod)
    monkeypatch.setattr(cloud, "bigquery", mod, raising=False)


def _backend(monkeypatch, pages, tracker, delay=0.0) -> BigQueryBackend:
    backend = BigQueryBackend()
    monkeypatch.setattr(backend, "_get_client", lambda _p: _FakeClient(pages, tracker, delay))
    return backend


def _pages(n_pages: int, per_page: int) -> list[list[dict[str, Any]]]:
    return [[{"id": p * per_page + i} for i in range(per_page)] for p in range(n_pages)]


async def _collect(backend: BigQueryBackend, **kw: Any) -> list[tuple[pd.DataFrame, bool]]:
    return [x async for x in backend.chunked_read({}, "SELECT 1", **kw)]


async def test_event_loop_keeps_running_during_many_page_read(monkeypatch, tracker) -> None:
    pages = _pages(10, 3)
    backend = _backend(monkeypatch, pages, tracker, delay=PAGE_DELAY_S)
    ticks = 0
    done = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.005)
            ticks += 1

    task = asyncio.create_task(ticker())
    start = time.monotonic()
    frames = await _collect(backend, chunk_size=3)
    elapsed = time.monotonic() - start
    done.set()
    await task

    assert len(frames) == 10
    # The read blocks for ~PAGE_DELAY_S per page; a free loop ticks every few ms throughout.
    assert elapsed >= PAGE_DELAY_S * 10 * 0.9
    assert ticks >= 20, f"event loop starved: {ticks} ticks in {elapsed:.2f}s"
    assert threading.get_ident() not in tracker["threads"]
    assert len(tracker["threads"]) == 1


async def test_frames_and_truncation_parity(monkeypatch, tracker) -> None:
    backend = _backend(monkeypatch, _pages(3, 4), tracker)
    frames = await _collect(backend, chunk_size=4)
    assert [len(df) for df, _ in frames] == [4, 4, 4]
    assert [t for _, t in frames] == [False, False, False]
    assert pd.concat([df for df, _ in frames])["id"].tolist() == list(range(12))


async def test_max_rows_mid_page_truncates_and_stops(monkeypatch, tracker) -> None:
    backend = _backend(monkeypatch, _pages(5, 4), tracker)
    frames = await _collect(backend, chunk_size=4, max_rows=6)
    assert [len(df) for df, _ in frames] == [4, 2]
    assert [t for _, t in frames] == [False, True]
    assert frames[-1][0]["id"].tolist() == [4, 5]


async def test_max_rows_on_page_boundary_is_not_truncated(monkeypatch, tracker) -> None:
    backend = _backend(monkeypatch, _pages(2, 4), tracker)
    frames = await _collect(backend, chunk_size=4, max_rows=8)
    assert [(len(df), t) for df, t in frames] == [(4, False), (4, False)]


async def test_transform_runs_on_the_worker_thread(monkeypatch, tracker) -> None:
    backend = _backend(monkeypatch, _pages(2, 2), tracker)
    seen: set[int] = set()

    def transform(df: pd.DataFrame) -> pd.DataFrame:
        seen.add(threading.get_ident())
        return df.rename(columns={"id": "ID"})

    frames = await _collect(backend, chunk_size=2, max_rows=3, transform=transform)
    assert [list(df.columns) for df, _ in frames] == [["ID"], ["ID"]]
    assert [len(df) for df, _ in frames] == [2, 1]
    assert seen and threading.get_ident() not in seen


async def test_early_consumer_exit_stops_the_producer(monkeypatch, tracker) -> None:
    backend = _backend(monkeypatch, _pages(200, 1), tracker, delay=0.01)
    gen = backend.chunked_read({}, "SELECT 1", chunk_size=1)
    first = await gen.__anext__()
    assert len(first[0]) == 1
    await gen.aclose()
    await asyncio.sleep(0.3)
    fetched = tracker["fetched"]
    await asyncio.sleep(0.3)
    assert tracker["fetched"] == fetched, "producer kept fetching after the consumer left"
    assert fetched < 20  # bounded queue: never read far ahead of the consumer


async def test_cancel_stops_the_producer(monkeypatch, tracker) -> None:
    backend = _backend(monkeypatch, _pages(200, 1), tracker, delay=0.01)

    async def consume() -> None:
        async for _ in backend.chunked_read({}, "SELECT 1", chunk_size=1):
            await asyncio.sleep(0.05)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    fetched = tracker["fetched"]
    await asyncio.sleep(0.3)
    assert tracker["fetched"] == fetched


async def test_producer_exception_reaches_the_consumer(monkeypatch, tracker) -> None:
    def boom_pages():
        yield [{"id": 1}]
        raise RuntimeError("page fetch failed")

    backend = BigQueryBackend()
    client = _FakeClient([], tracker, 0)
    client._result = types.SimpleNamespace(pages=boom_pages())
    monkeypatch.setattr(backend, "_get_client", lambda _p: client)

    got = []
    with pytest.raises(RuntimeError, match="page fetch failed"):
        async for item in backend.chunked_read({}, "SELECT 1", chunk_size=1):
            got.append(item)
    assert len(got) == 1


async def test_consumer_exit_closes_the_producer_stream_immediately(monkeypatch, tracker) -> None:
    from app.services.db import _bigquery

    events: list[str] = []
    real = _bigquery._iter_in_thread

    async def spy(make_iter):
        try:
            async for item in real(make_iter):
                yield item
        finally:
            events.append("producer-stream-closed")

    monkeypatch.setattr(_bigquery, "_iter_in_thread", spy)
    backend = _backend(monkeypatch, _pages(50, 1), tracker, delay=0.001)

    gen = backend.chunked_read({}, "SELECT 1", chunk_size=1)
    await gen.__anext__()
    await gen.aclose()
    events.append("after-aclose")

    assert events == ["producer-stream-closed", "after-aclose"]


async def test_sync_engine_passes_normalize_to_the_backend_as_transform(monkeypatch) -> None:
    import app.services.db as db_backends
    from app.services.sync_engine import _chunked_read

    seen: dict[str, Any] = {}

    class FakeBackend:
        async def chunked_read(self, params, *, transform=None, **_: Any):
            seen["transform"] = transform
            assert transform is not None
            yield transform(pd.DataFrame({"Raw": [1, 2]})), False
            yield transform(pd.DataFrame({"Raw": [3]})), True

    monkeypatch.setattr(db_backends, "get_backend", lambda _t: FakeBackend())

    def normalize(df: pd.DataFrame, custom: dict[str, str]) -> pd.DataFrame:
        return df.rename(columns=custom)

    frames = [
        x
        async for x in _chunked_read(
            params={},
            query="SELECT 1",
            chunk_size=2,
            normalize_fn=normalize,
            custom_columns={"Raw": "norm"},
            max_rows=0,
        )
    ]
    assert [list(df.columns) for df, _ in frames] == [["norm"], ["norm"]]
    assert [t for _, t in frames] == [False, True]


async def test_sync_engine_chunked_read_yields_nothing_when_the_backend_has_no_frames(
    monkeypatch,
) -> None:
    import app.services.db as db_backends
    from app.services.sync_engine import _chunked_read

    class EmptyBackend:
        async def chunked_read(self, params, **_: Any):
            return
            yield  # an async generator that yields no frames

    monkeypatch.setattr(db_backends, "get_backend", lambda _t: EmptyBackend())

    frames = [
        x
        async for x in _chunked_read(
            params={},
            query="SELECT 1",
            chunk_size=2,
            normalize_fn=None,
            custom_columns=None,
            max_rows=0,
        )
    ]
    assert frames == []


async def test_sync_engine_chunked_read_stops_at_a_truncated_chunk(monkeypatch) -> None:
    import app.services.db as db_backends
    from app.services.sync_engine import _chunked_read

    events: list[str] = []

    class TruncatingBackend:
        async def chunked_read(self, params, **_: Any):
            try:
                events.append("pulled-1")
                yield pd.DataFrame({"a": [1]}), False
                events.append("pulled-2")
                yield pd.DataFrame({"a": [2]}), True
                events.append("pulled-3")
                yield pd.DataFrame({"a": [3]}), False
            finally:
                events.append("backend-closed")

    monkeypatch.setattr(db_backends, "get_backend", lambda _t: TruncatingBackend())

    frames = [
        x
        async for x in _chunked_read(
            params={},
            query="SELECT 1",
            chunk_size=1,
            normalize_fn=None,
            custom_columns=None,
            max_rows=2,
        )
    ]
    assert [t for _, t in frames] == [False, True]
    assert events == ["pulled-1", "pulled-2", "backend-closed"]
