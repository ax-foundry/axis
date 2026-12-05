"""BigQuery backend for AXIS.

All ``google-cloud-bigquery`` imports are lazy (inside methods) so that
Postgres-only deployments are not affected by a missing optional dependency.

## Verification notes (pre-implementation spike)
- Table listing uses the dataset-qualified ``__TABLES__`` meta-table for row
  counts and table/view discovery. INFORMATION_SCHEMA.TABLE_STORAGE is region-
  scoped (not dataset-scoped), so ``project.dataset.INFORMATION_SCHEMA.
  TABLE_STORAGE`` is invalid and errors with "Dataset <dataset>.INFORMATION_SCHEMA
  was not found"; INFORMATION_SCHEMA.TABLES alone carries no row counts.
- INFORMATION_SCHEMA queries require ``location`` set on the QueryJobConfig;
  omitting it causes region-mismatch errors for non-US datasets.
- query_job.result(page_size=N).pages streams lazily — memory stays flat for
  large tables when rows are consumed page-by-page.
- pandas.DataFrame.from_records([dict(row) for row in page]) handles STRUCT
  and ARRAY columns without pyarrow by serialising them as Python dicts/lists.

## Auth
Service-account credentials are built via _gcp_auth.build_bq_client(params).
Leave sa_client_email / sa_private_key blank to use ADC.
"""

import asyncio
import logging
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

import pandas as pd

from app.services.db._base import AsyncConnection, BoundParams, CatalogBackend, DatabaseBackend
from app.services.db._errors import DatabaseBackendError
from app.services.db._query_guard import assert_read_only
from app.services.db._types import DatabaseType, TableId

logger = logging.getLogger(__name__)

_REQUIRED_PARAMS = ("project_id", "dataset")


def _require_bq() -> Any:
    """Lazy-import google.cloud.bigquery, raising DatabaseBackendError on failure."""
    try:
        from google.cloud import bigquery  # type: ignore[import-untyped]

        return bigquery
    except ImportError:
        raise DatabaseBackendError(
            "BigQuery support not installed. Install with: pip install 'axis[bigquery]'"
        )


def _bq_params_to_args(items: list[Any]) -> list[Any]:
    """Return list as-is — items are already ScalarQueryParameter objects."""
    return items


# ---------------------------------------------------------------------------
# BigQueryConnection — wraps a single query execution
# ---------------------------------------------------------------------------


T = TypeVar("T")


_QUEUE_DEPTH = 2
_STOP_POLL_S = 0.1


async def _iter_in_thread(make_iter: Callable[[], Iterator[T]]) -> AsyncGenerator[T, None]:
    """Drive a blocking iterator on one worker thread, feeding a bounded queue.

    The thread does all the blocking work (query, page fetch, DataFrame build) so
    the event loop only awaits finished items. At most ``_QUEUE_DEPTH`` items are
    buffered ahead of the consumer. An exception in the iterator re-raises in the
    consumer; if the consumer exits early (break, error or cancel) the thread is
    told to stop and ends after the item it is working on.
    """
    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    slots = threading.Semaphore(_QUEUE_DEPTH)
    stop = threading.Event()

    def _post(kind: str, value: Any = None) -> None:
        try:
            loop.call_soon_threadsafe(inbox.put_nowait, (kind, value))
        except RuntimeError:  # loop already closed
            stop.set()

    def _run() -> None:
        try:
            for item in make_iter():
                while not slots.acquire(timeout=_STOP_POLL_S):
                    if stop.is_set():
                        return
                if stop.is_set():
                    return
                _post("item", item)
            _post("done")
        except BaseException as exc:  # relayed to the consumer
            _post("error", exc)

    thread = threading.Thread(target=_run, name="bigquery-chunked-read", daemon=True)
    thread.start()
    try:
        while True:
            kind, value = await inbox.get()
            if kind == "item":
                slots.release()
                yield value
            elif kind == "error":
                raise value
            else:
                return
    finally:
        stop.set()


class BigQueryConnection(AsyncConnection):
    """Thin async wrapper around a synchronous BigQuery query result.

    Each instance holds a reference to the ``bigquery.Client`` and the
    params dict. Queries are executed in a thread via asyncio.to_thread.
    """

    def __init__(self, client: Any, params: dict[str, Any]) -> None:
        self._client = client
        self._params = params

    def _run_query(
        self,
        query: str,
        bq_params: list[Any] | None,
        max_results: int | None = None,
    ) -> list[dict[str, Any]]:
        """Synchronous helper executed inside asyncio.to_thread."""
        bigquery = _require_bq()
        job_config = bigquery.QueryJobConfig(
            use_query_cache=True,
            query_parameters=bq_params or [],
        )
        project_id = self._params.get("project_id")
        dataset = self._params.get("dataset")
        if project_id and dataset:
            job_config.default_dataset = bigquery.DatasetReference(project_id, dataset)
        location = self._params.get("location") or None
        job = self._client.query(query, job_config=job_config, location=location)
        result = job.result()
        rows = []
        for i, row in enumerate(result):
            if max_results is not None and i >= max_results:
                break
            rows.append(dict(row))
        return rows

    async def fetch_all(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        bq_params: list[Any] | None = None
        if isinstance(params, list):
            bq_params = params
        return await asyncio.to_thread(self._run_query, query, bq_params)

    async def fetch_one(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        rows = await self.fetch_all(query, params)
        return rows[0] if rows else None

    async def execute(
        self,
        query: str,
        params: tuple[Any, ...] | list[Any] | dict[str, Any] | None = None,
    ) -> None:
        await self.fetch_all(query, params)

    async def commit(self) -> None:
        pass  # BigQuery is auto-commit; no transaction support


# ---------------------------------------------------------------------------
# BigQueryBackend
# ---------------------------------------------------------------------------


class BigQueryBackend(DatabaseBackend):
    """BigQuery implementation of DatabaseBackend.

    All google-cloud-bigquery imports are lazy so the Postgres path is not
    affected when the optional extra is not installed.
    """

    @property
    def db_type(self) -> DatabaseType:
        return DatabaseType.BIGQUERY

    def build_connection_params(self, source: Any) -> dict[str, Any]:
        """Build BigQuery params from a config, Pydantic request, or dict."""
        from app.config.env import settings

        if isinstance(source, dict):
            raw = source
        else:
            raw = getattr(source, "connection_params", {}) or {}
            # Also check top-level fields (DatabaseConnectionRequest)
            if not raw:
                _pk = getattr(source, "sa_private_key", None)
                raw = {
                    "project_id": getattr(source, "project_id", None),
                    "dataset": getattr(source, "dataset", None),
                    "location": getattr(source, "location", None),
                    "sa_client_email": getattr(source, "sa_client_email", None),
                    "sa_private_key": (
                        _pk.get_secret_value()
                        if _pk is not None and hasattr(_pk, "get_secret_value")
                        else _pk
                    ),
                }

        # Fall back to GCP env vars when YAML/request leaves them blank
        project_id = raw.get("project_id") or settings.gcp_project_id
        dataset = raw.get("dataset")
        sa_email = raw.get("sa_client_email") or settings.gcp_sa_client_email
        sa_key = raw.get("sa_private_key") or settings.gcp_sa_private_key

        if not project_id:
            raise DatabaseBackendError("BigQuery requires connection_params.project_id")
        if not dataset:
            raise DatabaseBackendError("BigQuery requires connection_params.dataset")

        return {
            "project_id": project_id,
            "dataset": dataset,
            "location": raw.get("location") or "US",
            "sa_client_email": sa_email or "",
            "sa_private_key": sa_key or "",
        }

    def build_url_from_params(self, params: dict[str, Any]) -> str:
        """Return a sentinel URL for logging / handle metadata only."""
        project = params.get("project_id", "unknown")
        dataset = params.get("dataset", "unknown")
        return f"bigquery://{project}/{dataset}"

    def _get_client(self, params: dict[str, Any]) -> Any:
        from app.services.db._gcp_auth import build_bq_client

        return build_bq_client(params)

    @asynccontextmanager
    async def connect(
        self,
        params: dict[str, Any],
        connect_timeout: int = 10,
        statement_timeout_ms: int = 60_000,
    ) -> AsyncIterator[BigQueryConnection]:
        _require_bq()
        client = self._get_client(params)
        yield BigQueryConnection(client, params)

    @asynccontextmanager
    async def pooled_connection(
        self,
        params: dict[str, Any],
        statement_timeout_ms: int = 60_000,
        connect_timeout: int = 10,
        min_size: int = 0,
        max_size: int = 10,
    ) -> AsyncIterator[BigQueryConnection]:
        # BigQuery uses a cached client — no real pool needed.
        async with self.connect(params, connect_timeout, statement_timeout_ms) as conn:
            yield conn

    async def chunked_read(
        self,
        params: dict[str, Any],
        query: str,
        chunk_size: int = 5_000,
        max_rows: int = 0,
        connect_timeout: int = 10,
        statement_timeout_ms: int = 60_000,
        transform: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
    ) -> AsyncIterator[tuple[pd.DataFrame, bool]]:
        _require_bq()
        from google.cloud import bigquery  # type: ignore[import-untyped]

        location = params.get("location") or None
        timeout_s = statement_timeout_ms / 1000 if statement_timeout_ms else None

        def _produce_frames() -> Iterator[tuple[pd.DataFrame, bool]]:
            client = self._get_client(params)
            job_config = bigquery.QueryJobConfig(use_query_cache=True)
            project_id = params.get("project_id")
            dataset = params.get("dataset")
            if project_id and dataset:
                job_config.default_dataset = bigquery.DatasetReference(project_id, dataset)
            result = client.query(query, job_config=job_config, location=location).result(
                timeout=timeout_s, page_size=chunk_size
            )

            total_rows = 0
            for page in result.pages:
                page_rows = list(page)
                if not page_rows:
                    continue

                # Truncate BEFORE DataFrame conversion to honour max_rows
                truncated = max_rows > 0 and total_rows + len(page_rows) > max_rows
                if truncated:
                    page_rows = page_rows[: max_rows - total_rows]

                df = pd.DataFrame([dict(r) for r in page_rows])
                total_rows += len(df)
                if transform is not None:
                    df = transform(df)
                yield df, truncated
                if truncated:
                    return

        # aclosing stops the producer the moment the consumer leaves, not when the
        # abandoned generator is later garbage collected.
        async with aclosing(_iter_in_thread(_produce_frames)) as frames:
            async for item in frames:
                yield item

    async def close_all_pools(self) -> None:
        pass  # BigQuery client lifecycle is managed by _gcp_auth cache

    async def test_connection(
        self,
        params: dict[str, Any],
        connect_timeout: int = 10,
        statement_timeout_ms: int = 30_000,
    ) -> str | None:
        _require_bq()
        import google.cloud.bigquery  # type: ignore[import-untyped]

        client = self._get_client(params)

        def _check() -> str:
            # Simple SELECT 1 to verify connectivity
            location = params.get("location") or None
            from google.cloud import bigquery  # type: ignore[import-untyped]

            job = client.query(
                "SELECT 1 AS v",
                job_config=bigquery.QueryJobConfig(use_query_cache=False),
                location=location,
            )
            job.result(timeout=connect_timeout)
            version = google.cloud.bigquery.__version__
            return f"BigQuery client {version}, project={client.project}"

        return await asyncio.to_thread(_check)

    async def copy_to_csv(
        self,
        params: dict[str, Any],
        query: str,
        dest_path: str | Path,
        connect_timeout: int = 10,
        statement_timeout_ms: int = 600_000,
    ) -> int:
        raise NotImplementedError  # sync_engine falls back to chunked_read

    async def execute_read_query(
        self,
        params: dict[str, Any],
        query: str,
        *,
        max_rows: int = 100,
        statement_timeout_ms: int = 30_000,
    ) -> list[dict[str, Any]]:
        """Execute a safe read-only SELECT against BigQuery.

        Guards applied:
        1. assert_read_only rejects non-SELECT/WITH queries
        2. QueryJobConfig.maximum_bytes_billed caps scan cost
        3. max_rows enforced by row-iterator truncation (no LIMIT injection)
        """
        assert_read_only(query)
        _require_bq()
        from google.cloud import bigquery  # type: ignore[import-untyped]

        from app.config.env import settings

        client = self._get_client(params)
        location = params.get("location") or None
        timeout_s = statement_timeout_ms / 1000 if statement_timeout_ms else None
        max_bytes = settings.bigquery_max_bytes_billed

        def _run() -> list[dict[str, Any]]:
            job_config = bigquery.QueryJobConfig(
                use_query_cache=True,
                maximum_bytes_billed=max_bytes,
            )
            result = client.query(query, job_config=job_config, location=location).result(
                timeout=timeout_s
            )
            rows = []
            for i, row in enumerate(result):
                if i >= max_rows:
                    break
                rows.append(dict(row.items()))
            return rows

        return await asyncio.to_thread(_run)

    # -- SQL dialect helpers --

    def quote_identifier(self, name: str) -> str:
        return f"`{name}`"

    def quote_table(self, schema: str, table: str) -> str:
        """Schema = dataset for BigQuery. Uses backtick quoting."""
        return f"`{schema}.{table}`"

    def quote_table_id(self, table: TableId) -> str:
        """Build `` `project.dataset.table` ``.

        Falls back to the params' project_id if ``table.project`` is None.
        """
        project = table.project or ""
        if project:
            return f"`{project}.{table.schema}.{table.table}`"
        return f"`{table.schema}.{table.table}`"

    def cast_to_text(self, expr: str) -> str:
        return f"CAST({expr} AS STRING)"

    def limit_clause(self, n: int) -> str:
        # BigQuery supports LIMIT but we use row-iterator truncation in
        # execute_read_query. Return empty so it doesn't double-limit.
        return ""

    # -- Named parameter binding for BigQuery --

    def bind_param(
        self,
        builder: BoundParams,
        value: Any,
        name: str | None = None,
        sql_type: str | None = None,
    ) -> str:
        """Append a ``ScalarQueryParameter`` and return ``@name``.

        When ``sql_type`` is omitted the type is inferred from the Python value
        so integer params (LIMIT/OFFSET) bind as INT64 rather than STRING — a
        STRING param in LIMIT is rejected by BigQuery. Only STRING values are
        coerced via ``str()``; numeric/bool values are passed natively.
        """
        _require_bq()
        from google.cloud.bigquery import ScalarQueryParameter  # type: ignore[import-untyped]

        idx = len(builder._items) + 1
        param_name = name or f"p{idx}"
        bq_type = sql_type or _infer_bq_scalar_type(value)
        param_value = value if (value is None or bq_type != "STRING") else str(value)
        builder._items.append(ScalarQueryParameter(param_name, bq_type, param_value))
        return f"@{param_name}"

    def to_params(self, builder: BoundParams) -> list[Any]:
        """Return the list of ``ScalarQueryParameter`` objects."""
        return builder._items


# ---------------------------------------------------------------------------
# BigQueryCatalog
# ---------------------------------------------------------------------------


class BigQueryCatalog(CatalogBackend):
    """BigQuery implementation of CatalogBackend.

    Uses INFORMATION_SCHEMA views scoped to the configured dataset.
    All queries set location on the job to avoid region-mismatch errors.
    """

    async def list_tables(self, conn: AsyncConnection) -> list[dict[str, Any]]:
        bq_conn = _as_bq_conn(conn)
        project = bq_conn._params.get("project_id", "")
        dataset = bq_conn._params.get("dataset", "")

        # __TABLES__ is dataset-qualified, region-agnostic, and returns both tables
        # (type 1) and views (type 2) with accurate row counts in a single query.
        # We deliberately avoid INFORMATION_SCHEMA here: TABLE_STORAGE is region-
        # scoped (not dataset-scoped), so the dataset-qualified form errors with
        # "Dataset <dataset>.INFORMATION_SCHEMA was not found", and TABLES alone
        # carries no row counts. Views report row_count 0, which is expected.
        query = f"""
            SELECT table_id AS table_name, row_count AS row_estimate
            FROM `{project}.{dataset}.__TABLES__`
            WHERE type IN (1, 2)
            ORDER BY table_id
        """
        rows = await conn.fetch_all(query)
        return [
            {
                "schema_name": dataset,
                "table_name": r["table_name"],
                "row_estimate": int(r.get("row_estimate") or 0),
            }
            for r in rows
        ]

    async def table_exists(self, conn: AsyncConnection, schema: str, table: str) -> bool:
        bq_conn = _as_bq_conn(conn)
        project = bq_conn._params.get("project_id", "")
        dataset = schema  # schema_name maps to dataset in BQ
        query = f"""
            SELECT COUNT(*) AS cnt
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.TABLES`
            WHERE table_name = @tname
        """
        row = await conn.fetch_one(query, _scalar_param("tname", table))
        return int((row or {}).get("cnt", 0)) > 0

    async def get_columns(
        self, conn: AsyncConnection, schema: str, table: str
    ) -> list[dict[str, Any]]:
        bq_conn = _as_bq_conn(conn)
        project = bq_conn._params.get("project_id", "")
        dataset = schema
        query = f"""
            SELECT column_name, data_type, is_nullable
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.COLUMNS`
            WHERE table_name = @tname
            ORDER BY ordinal_position
        """
        return await conn.fetch_all(query, _scalar_param("tname", table))

    async def validate_columns(
        self, conn: AsyncConnection, schema: str, table: str, columns: list[str]
    ) -> set[str]:
        if not columns:
            return set()
        column_rows = await self.get_columns(conn, schema, table)
        existing = {row["column_name"] for row in column_rows}
        return set(columns) - existing


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _as_bq_conn(conn: AsyncConnection) -> BigQueryConnection:
    if not isinstance(conn, BigQueryConnection):
        raise TypeError(f"Expected BigQueryConnection, got {type(conn).__name__}")
    return conn


def _scalar_param(name: str, value: str) -> list[Any]:
    """Return a single-element ScalarQueryParameter list."""
    _require_bq()
    from google.cloud.bigquery import ScalarQueryParameter  # type: ignore[import-untyped]

    return [ScalarQueryParameter(name, "STRING", value)]


def _infer_bq_scalar_type(value: Any) -> str:
    """Map a Python scalar to a BigQuery ScalarQueryParameter type.

    bool is checked before int because ``isinstance(True, int)`` is True.
    Everything that isn't a known numeric/bool falls back to STRING. This keeps
    integer params (notably LIMIT/OFFSET) typed as INT64 — BigQuery rejects a
    STRING parameter in LIMIT ("LIMIT expects an integer literal or parameter").
    """
    if isinstance(value, bool):
        return "BOOL"
    if isinstance(value, int):
        return "INT64"
    if isinstance(value, float):
        return "FLOAT64"
    return "STRING"
