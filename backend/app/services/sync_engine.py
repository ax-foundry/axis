import asyncio
import csv
import fcntl
import json
import logging
import shutil
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import anyio
import pandas as pd

from app.services.db._base import DatabaseBackend
from app.services.duckdb_store import DuckDBStore, SyncStatus, get_store

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    """Result of syncing one dataset."""

    table_name: str
    rows_synced: int
    duration_seconds: float
    status: str  # success | error | skipped
    error: str | None = None
    truncated: bool = False


# ------------------------------------------------------------------
# Column normalization helpers (per-dataset)
# ------------------------------------------------------------------


def _normalize_monitoring(
    df: pd.DataFrame, custom_columns: dict[str, str] | None = None
) -> pd.DataFrame:
    """Normalize monitoring columns. Reuses logic from monitoring router."""
    from app.routers.monitoring import normalize_column_names

    return normalize_column_names(df, custom_columns)


def _normalize_eval(df: pd.DataFrame, custom_columns: dict[str, str] | None = None) -> pd.DataFrame:
    """Normalize eval columns using EVAL_COLUMN_NORMALIZATION."""
    from app.routers.data import EVAL_COLUMN_NORMALIZATION

    rename_map = {}
    custom_columns = custom_columns or {}
    for col in df.columns:
        if col in custom_columns:
            rename_map[col] = custom_columns[col]
        else:
            normalized = col.lower().strip().replace(" ", "_").replace("-", "_")
            if normalized in EVAL_COLUMN_NORMALIZATION:
                rename_map[col] = EVAL_COLUMN_NORMALIZATION[normalized]
    if rename_map:
        df = df.rename(columns=rename_map)
    return df


def _normalize_human_signals(
    df: pd.DataFrame, custom_columns: dict[str, str] | None = None
) -> pd.DataFrame:
    """Basic column normalization for human signals data."""
    rename_map = {}
    custom_columns = custom_columns or {}
    for col in df.columns:
        if col in custom_columns:
            rename_map[col] = custom_columns[col]
        else:
            normalized = col.lower().strip().replace(" ", "_").replace("-", "_")
            if normalized != col:
                rename_map[col] = normalized
    if rename_map:
        df = df.rename(columns=rename_map)
    return df


def _normalize_kpi(df: pd.DataFrame, custom_columns: dict[str, str] | None = None) -> pd.DataFrame:
    """Normalize KPI columns: lowercase names, type coercion, safety de-dupe."""
    rename_map = {}
    custom_columns = custom_columns or {}
    for col in df.columns:
        if col in custom_columns:
            rename_map[col] = custom_columns[col]
        else:
            normalized = col.lower().strip().replace(" ", "_").replace("-", "_")
            if normalized != col:
                rename_map[col] = normalized
    if rename_map:
        df = df.rename(columns=rename_map)

    # Type coercion
    if "numeric_value" in df.columns:
        df["numeric_value"] = pd.to_numeric(df["numeric_value"], errors="coerce")
    if "created_at" in df.columns:
        df["created_at"] = pd.to_datetime(df["created_at"], utc=True, errors="coerce")

    # Safety de-dupe by id within a single batch
    if "id" in df.columns:
        df = df.drop_duplicates(subset=["id"], keep="first")

    return df


def _get_normalize_fn(table_name: str) -> Callable[..., pd.DataFrame] | None:
    """Return the appropriate normalization function per dataset."""
    fns: dict[str, Callable[..., pd.DataFrame]] = {
        "monitoring_data": _normalize_monitoring,
        "monitoring_dataset": _normalize_monitoring,
        "monitoring_results": _normalize_monitoring,
        "eval_data": _normalize_eval,
        "eval_dataset": _normalize_eval,
        "eval_results": _normalize_eval,
        "human_signals_data": _normalize_human_signals,
        "human_signals_dataset": _normalize_human_signals,
        "human_signals_results": _normalize_human_signals,
        "kpi_data": _normalize_kpi,
    }
    return fns.get(table_name)


# ------------------------------------------------------------------
# COPY-based export helpers
# ------------------------------------------------------------------

_TEMP_BASE = Path("data/tmp")


def _ensure_sync_dir(sync_uuid: str) -> Path:
    """Create and return a unique temp directory for this sync run."""
    d = _TEMP_BASE / sync_uuid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cleanup_sync_dir(sync_uuid: str) -> None:
    """Remove the temp directory for a sync run."""
    d = _TEMP_BASE / sync_uuid
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


async def _copy_read(
    backend: DatabaseBackend,
    params: dict[str, Any],
    query: str,
    statement_timeout_ms: int,
    dest_dir: Path,
    file_name: str,
) -> Path | None:
    """Run COPY export writing to dest_dir/file_name. Returns path or None if unsupported.

    Returns None (falls through to chunked read) if the backend doesn't support COPY
    or if the server drops the connection (e.g. Neon pooler rejects COPY in transaction mode).
    """
    dest_path = dest_dir / file_name
    try:
        await backend.copy_to_csv(
            params=params,
            query=query,
            dest_path=dest_path,
            statement_timeout_ms=statement_timeout_ms,
        )
        return dest_path
    except (NotImplementedError, AttributeError):
        return None
    except Exception as e:
        # Catch psycopg errors without importing psycopg at module level
        if "psycopg" in type(e).__module__ or isinstance(e, OSError):
            logger.warning(
                "COPY read failed (%s: %s), falling back to chunked read",
                type(e).__name__,
                e,
            )
            return None
        raise


@dataclass
class _PartitionBound:
    lower: Any
    upper: Any
    is_last: bool


def _compute_partition_ranges(
    min_val: int | float,
    max_val: int | float,
    n_workers: int,
) -> list[_PartitionBound]:
    """Split [min_val, max_val] into n_workers contiguous ranges."""
    if min_val == max_val or n_workers <= 1:
        return [_PartitionBound(lower=min_val, upper=max_val, is_last=True)]

    step = (max_val - min_val) / n_workers
    use_int = isinstance(min_val, int) and isinstance(max_val, int)

    bounds: list[_PartitionBound] = []
    for i in range(n_workers):
        lower = min_val + step * i
        upper = min_val + step * (i + 1)
        if use_int:
            lower = int(lower)
            upper = int(upper) if i < n_workers - 1 else max_val
        is_last = i == n_workers - 1
        if is_last:
            upper = max_val
        bounds.append(_PartitionBound(lower=lower, upper=upper, is_last=is_last))
    return bounds


def _wrap_query_with_range(query: str, partition_column: str, bound: _PartitionBound) -> str:
    """Wrap a query adding a WHERE clause for the partition range."""
    upper_op = "<=" if bound.is_last else "<"
    return (
        f"SELECT * FROM ({query}) AS _p "
        f'WHERE "{partition_column}" >= {_sql_literal(bound.lower)} '
        f'AND "{partition_column}" {upper_op} {_sql_literal(bound.upper)}'
    )


def _sql_literal(val: Any) -> str:
    """Format a Python value as a SQL literal."""
    if isinstance(val, str):
        escaped = val.replace("'", "''")
        return f"'{escaped}'"
    return str(val)


def _wrap_query_incremental(
    query: str, column: str, watermark: str, backend: DatabaseBackend
) -> str:
    """Wrap a query to only return rows newer than the watermark."""
    escaped_wm = watermark.replace("'", "''")
    quoted_col = backend.quote_identifier(column)
    return f"SELECT * FROM ({query}) AS _inc WHERE _inc.{quoted_col} > '{escaped_wm}'"


def _serialize_watermark(value: Any) -> str:
    """Serialize a MAX(incremental_column) value for KV storage.

    datetimes use ``isoformat(sep=" ")`` — byte-identical to ``str(datetime)``,
    so watermarks stored by older versions parse the same way — and everything
    else falls back to ``str()``.
    """
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    return str(value)


def _apply_watermark_lag(watermark: str, lag_minutes: int) -> str:
    """Rewind a temporal watermark by ``lag_minutes`` for the incremental WHERE.

    The incremental wrap uses a strict ``>`` against the stored watermark, so a
    source row that lands late (BigQuery streaming inserts, re-scored results)
    with an event time at-or-before the high-water mark would be skipped
    forever. Re-pulling a lag window behind the watermark — combined with the
    keyed upsert that absorbs the re-pulled overlap — makes incrementals
    self-correcting for late and updated rows. A watermark that doesn't parse
    as a datetime is returned unchanged (numeric/sequence watermarks don't
    have a late-arrival problem of this shape).
    """
    if lag_minutes <= 0:
        return watermark
    try:
        parsed = datetime.fromisoformat(watermark)
    except ValueError:
        return watermark
    return (parsed - timedelta(minutes=lag_minutes)).isoformat(sep=" ")


def _full_rebuild_due(last_rebuild_iso: str | None, interval_hours: int, now: datetime) -> bool:
    """True when the periodic full-rebuild backstop is due for a table.

    ``interval_hours <= 0`` disables the backstop. A missing or unparseable
    last-rebuild timestamp counts as due — one extra full rebuild is the safe
    direction.
    """
    if interval_hours <= 0:
        return False
    if not last_rebuild_iso:
        return True
    try:
        last = datetime.fromisoformat(last_rebuild_iso)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return (now - last) >= timedelta(hours=interval_hours)


async def _get_partition_bounds(
    backend: DatabaseBackend,
    params: dict[str, Any],
    query: str,
    partition_column: str,
    statement_timeout_ms: int,
) -> tuple[Any, Any] | None:
    """Query MIN/MAX of partition_column. Returns (min, max) or None if empty."""
    bounds_query = (
        f'SELECT MIN("{partition_column}"), MAX("{partition_column}") FROM ({query}) AS _bounds'
    )
    async with backend.connect(params, statement_timeout_ms=statement_timeout_ms) as conn:
        row = await conn.fetch_one(bounds_query)
        if not row:
            return None
        values = list(row.values())
        min_val, max_val = values[0], values[1]
        if min_val is None or max_val is None:
            return None
        return (min_val, max_val)


async def _parallel_copy_read(
    backend: DatabaseBackend,
    params: dict[str, Any],
    query: str,
    partition_column: str,
    n_workers: int,
    statement_timeout_ms: int,
    dest_dir: Path,
    table_name: str,
) -> list[Path]:
    """Run N parallel COPY reads partitioned by partition_column. Returns list of CSV paths."""
    bounds = await _get_partition_bounds(
        backend, params, query, partition_column, statement_timeout_ms
    )
    if bounds is None:
        # Empty table — do a single unpartitioned COPY
        result = await _copy_read(
            backend,
            params,
            query,
            statement_timeout_ms,
            dest_dir,
            f"{table_name}.csv",
        )
        return [result] if result else []

    min_val, max_val = bounds
    ranges = _compute_partition_ranges(min_val, max_val, n_workers)
    logger.info(
        f"Parallel COPY: {len(ranges)} workers, partition_column={partition_column}, "
        f"range=[{min_val}, {max_val}]"
    )

    coros = []
    for i, bound in enumerate(ranges):
        ranged_query = _wrap_query_with_range(query, partition_column, bound)
        coros.append(
            _copy_read(
                backend,
                params,
                ranged_query,
                statement_timeout_ms,
                dest_dir,
                f"{table_name}_{i}.csv",
            )
        )

    results = await asyncio.gather(*coros)
    # If any worker returned None (NotImplementedError), COPY isn't supported
    if any(r is None for r in results):
        raise NotImplementedError("Backend does not support copy_to_csv")
    return [r for r in results if r is not None]


def _compute_csv_rename_map(
    csv_path: Path,
    table_name: str,
    custom_columns: dict[str, str] | None = None,
) -> dict[str, str]:
    """Read CSV header and compute the column rename map for normalization."""
    with csv_path.open(newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
    if not header:
        return {}

    normalize_fn_name = {
        "monitoring_data": "_monitoring",
        "monitoring_dataset": "_monitoring",
        "monitoring_results": "_monitoring",
        "eval_data": "_eval",
        "eval_dataset": "_eval",
        "eval_results": "_eval",
        "human_signals_data": "_human_signals",
        "human_signals_dataset": "_human_signals",
        "human_signals_results": "_human_signals",
        "kpi_data": "_kpi",
    }.get(table_name)

    if normalize_fn_name is None:
        return {}

    custom_columns = custom_columns or {}
    rename_map: dict[str, str] = {}

    if normalize_fn_name == "_monitoring":
        from app.routers.monitoring import MONITORING_COLUMN_NORMALIZATION

        for col in header:
            if col in custom_columns:
                rename_map[col] = custom_columns[col]
            else:
                normalized = col.lower().strip().replace(" ", "_").replace("-", "_")
                if normalized in MONITORING_COLUMN_NORMALIZATION:
                    rename_map[col] = MONITORING_COLUMN_NORMALIZATION[normalized]

    elif normalize_fn_name == "_eval":
        from app.routers.data import EVAL_COLUMN_NORMALIZATION

        for col in header:
            if col in custom_columns:
                rename_map[col] = custom_columns[col]
            else:
                normalized = col.lower().strip().replace(" ", "_").replace("-", "_")
                if normalized in EVAL_COLUMN_NORMALIZATION:
                    rename_map[col] = EVAL_COLUMN_NORMALIZATION[normalized]

    elif normalize_fn_name == "_human_signals" or normalize_fn_name == "_kpi":
        for col in header:
            if col in custom_columns:
                rename_map[col] = custom_columns[col]
            else:
                normalized = col.lower().strip().replace(" ", "_").replace("-", "_")
                if normalized != col:
                    rename_map[col] = normalized

    return rename_map


# ------------------------------------------------------------------
# Chunked reads (async — the backend keeps blocking work off the event loop)
# ------------------------------------------------------------------


async def _chunked_read(
    params: dict[str, Any],
    query: str,
    chunk_size: int,
    normalize_fn: Callable[..., pd.DataFrame] | None,
    custom_columns: dict[str, str] | None,
    max_rows: int,
    db_type: str = "postgres",
    statement_timeout_ms: int = 600_000,
) -> AsyncIterator[tuple[pd.DataFrame, bool]]:
    """Chunked cursor reads from the database via the appropriate backend.

    Yields (DataFrame, truncated) tuples. If max_rows is hit, yields a final
    partial chunk with truncated=True and stops.

    statement_timeout_ms defaults to 10 minutes for background sync jobs.
    """
    from app.services.db import get_backend

    backend = get_backend(db_type)

    transform: Callable[[pd.DataFrame], pd.DataFrame] | None = None
    if normalize_fn is not None:
        columns = custom_columns or {}

        def transform(df: pd.DataFrame) -> pd.DataFrame:
            return normalize_fn(df, columns)

    # Backends implement chunked_read as async generators; aclosing ends the read
    # (and any producer thread) as soon as this consumer leaves.
    reads = cast(
        "AsyncGenerator[tuple[pd.DataFrame, bool], None]",
        backend.chunked_read(
            params,
            query=query,
            chunk_size=chunk_size,
            max_rows=max_rows,
            statement_timeout_ms=statement_timeout_ms,
            transform=transform,
        ),
    )
    async with aclosing(reads) as frames:
        async for df, truncated in frames:
            yield df, truncated
            if truncated:
                return


# ------------------------------------------------------------------
# Human signals derived table builder
# ------------------------------------------------------------------


MAX_DERIVED_TABLE_ROWS = 500_000


async def _build_human_signals_derived_tables(store: DuckDBStore, sync_id: str) -> None:
    """Build human_signals_cases + human_signals_metric_schema from human_signals_data.

    Runs aggregation logic against DuckDB data and stores results
    as queryable tables + metadata.
    """
    from app.services.human_signals_service import (
        aggregate_cases,
        build_metric_schema,
        detect_signals_format,
        detect_source_fields,
    )

    row_count = (
        await anyio.to_thread.run_sync(
            lambda: store.query_value("SELECT COUNT(*) FROM human_signals_data")
        )
        or 0
    )

    truncated = False
    if row_count > MAX_DERIVED_TABLE_ROWS:
        logger.warning(
            "human_signals_data has %s rows, capping derived table build at %s",
            f"{row_count:,}",
            f"{MAX_DERIVED_TABLE_ROWS:,}",
        )
        truncated = True
        df = await anyio.to_thread.run_sync(
            lambda: store.query_df(
                f"SELECT * FROM human_signals_data LIMIT {MAX_DERIVED_TABLE_ROWS}"
            )
        )
    else:
        df = await anyio.to_thread.run_sync(
            lambda: store.query_df("SELECT * FROM human_signals_data")
        )

    if df.empty:
        logger.info("human_signals_data is empty, skipping derived table build")
        return

    has_signals = detect_signals_format(df)
    if not has_signals:
        logger.warning("human_signals_data does not have signals format, skipping derived tables")
        return

    if not detect_source_fields(df):
        cols_lower = {c.lower().strip(): c for c in df.columns}
        if "source" in cols_lower:
            df = df.rename(columns={cols_lower["source"]: "source_name"})
            logger.info("source_name missing — renamed 'source' column")
        else:
            df["source_name"] = "default"
            logger.info("source_name missing — added default value")

    metric_schema = build_metric_schema(df)
    cases = aggregate_cases(df)

    # Clean NaN values for storage
    from app.routers.human_signals import clean_nan_values

    cases = clean_nan_values(cases)

    if cases:
        cases_df = pd.DataFrame(cases)

        def _write_cases() -> None:
            store._write_derived_table("human_signals_cases", cases_df)

        await anyio.to_thread.run_sync(_write_cases)
        logger.info(f"Built human_signals_cases table with {len(cases)} rows")

        # Compute metadata for cases table
        await anyio.to_thread.run_sync(
            lambda: store._compute_and_persist_metadata("human_signals_cases")
        )

    if metric_schema:

        def _persist_schema() -> None:
            store.set_kv("human_signals_metric_schema", json.dumps(metric_schema))

        await anyio.to_thread.run_sync(_persist_schema)

    # Tag both tables with sync_id + truncation flag
    def _tag_sync() -> None:
        store.set_kv("human_signals_data_sync_id", sync_id)
        store.set_kv("human_signals_cases_sync_id", sync_id)
        if truncated:
            store.set_kv("human_signals_cases_truncated", "true")

    await anyio.to_thread.run_sync(_tag_sync)


# ------------------------------------------------------------------
# Split sync helpers (dataset + results → DuckDB view)
# ------------------------------------------------------------------

# Maps each API-visible table → (dataset_internal_table, results_internal_table)
_SPLIT_TABLE_MAP: dict[str, tuple[str, str]] = {
    "eval_data": ("eval_dataset", "eval_results"),
    "monitoring_data": ("monitoring_dataset", "monitoring_results"),
    "human_signals_data": ("human_signals_dataset", "human_signals_results"),
}


@dataclass
class _SubQueryConfig:
    """Wraps an existing config, overriding the query field."""

    _base: Any
    query: str

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


async def _sync_internal_table(
    config: Any,
    table_name: str,
    store: DuckDBStore,
    append_mode: bool = False,
    key_columns: list[str] | None = None,
    order_column: str | None = None,
) -> SyncResult:
    """Sync a single table: read from source, write to DuckDB.

    When append_mode=False (default): staging + atomic swap (full rebuild).
    When append_mode=True: write into the existing table — a keyed upsert when
    ``key_columns`` is set (re-pulled lag-window rows replace their stale live
    copies, deduped to the latest by ``order_column``), a plain aligned append
    otherwise.

    No sync status management — caller handles that.
    """
    from app.config.db.duckdb import duckdb_config
    from app.services.db import get_backend

    start = time.time()
    sync_uuid = str(uuid.uuid4())
    csv_paths: list[Path] = []
    use_copy = False

    try:
        normalize_fn = _get_normalize_fn(table_name)
        truncated = False
        db_type = getattr(config, "db_type", "postgres")
        backend = get_backend(db_type)
        params = _build_params(config)
        partition_column = getattr(config, "partition_column", None)
        sync_workers = duckdb_config.sync_workers
        # YAML `columns:` parses into BaseDBImportConfig.column_rename_map —
        # there is no `columns` attribute on the config objects.
        custom_columns = getattr(config, "column_rename_map", None) or {}
        sync_timeout_ms = getattr(config, "query_timeout", 600) * 1000

        # --- Phase 1: Read from source (no DuckDB lock) ---
        chunks: list[pd.DataFrame] = []
        total_rows = 0
        dest_dir = await anyio.to_thread.run_sync(_ensure_sync_dir, sync_uuid)

        # Tier 1: Parallel COPY reads
        if partition_column and sync_workers > 1:
            try:
                csv_paths = await _parallel_copy_read(
                    backend=backend,
                    params=params,
                    query=config.query,
                    partition_column=partition_column,
                    n_workers=sync_workers,
                    statement_timeout_ms=sync_timeout_ms,
                    dest_dir=dest_dir,
                    table_name=table_name,
                )
                use_copy = bool(csv_paths)
            except NotImplementedError:
                logger.info(
                    f"Backend {db_type} does not support COPY, "
                    f"falling back to chunked read for {table_name}"
                )

        # Tier 2: Single COPY read
        if not use_copy and not csv_paths:
            result = await _copy_read(
                backend=backend,
                params=params,
                query=config.query,
                statement_timeout_ms=sync_timeout_ms,
                dest_dir=dest_dir,
                file_name=f"{table_name}.csv",
            )
            if result is not None:
                csv_paths = [result]
                use_copy = True

        # Tier 3: Sequential chunked read (fallback)
        if not use_copy:
            async for df, was_truncated in _chunked_read(
                params=params,
                query=config.query,
                chunk_size=duckdb_config.sync_chunk_size,
                normalize_fn=normalize_fn,
                custom_columns=custom_columns,
                max_rows=duckdb_config.max_sync_rows,
                db_type=db_type,
                statement_timeout_ms=sync_timeout_ms,
            ):
                chunks.append(df)
                total_rows += len(df)
                if was_truncated:
                    truncated = True
                    # The rows past the cap are dropped and the sync still reports
                    # success, so this warning is the only trace of the loss in the logs.
                    logger.warning(
                        f"[{table_name}] sync stopped at max_sync_rows="
                        f"{duckdb_config.max_sync_rows}: kept the first {total_rows} rows "
                        "the query returned and dropped the rest. Narrow the query's "
                        "WHERE clause or raise duckdb.max_sync_rows."
                    )
                    break

        if not use_copy and not chunks:
            return SyncResult(table_name, 0, time.time() - start, "success")

        # Concat chunks outside the lock (CPU-bound, no DuckDB access needed)
        full_df: pd.DataFrame | None = None
        if not use_copy and chunks:
            full_df = await anyio.to_thread.run_sync(lambda: pd.concat(chunks, ignore_index=True))

        # --- Phase 2: Write to DuckDB (lock held only for writes) ---
        async with store._write_lock:
            if append_mode:
                # Incremental: INSERT INTO existing live table
                if use_copy:
                    # Load CSV into staging, INSERT INTO live, drop staging
                    staging = f"{table_name}_staging"
                    await anyio.to_thread.run_sync(lambda: store._init_staging(table_name))
                    if len(csv_paths) == 1:
                        await anyio.to_thread.run_sync(
                            lambda: store._write_csv_to_staging(table_name, str(csv_paths[0]))
                        )
                    else:
                        for i, csv_path in enumerate(csv_paths):

                            def _do_csv_write(p: Path = csv_path, first: bool = (i == 0)) -> None:
                                store._write_csv_chunk_to_staging(table_name, str(p), first)

                            await anyio.to_thread.run_sync(_do_csv_write)

                    rename_map = _compute_csv_rename_map(csv_paths[0], table_name, custom_columns)
                    if rename_map:
                        await anyio.to_thread.run_sync(
                            lambda: store._rename_staging_columns(table_name, rename_map)
                        )

                    def _insert_from_staging() -> None:
                        # Match staging columns to the live schema BY NAME with
                        # explicit casts (not positional SELECT *), so a per-CSV
                        # type-inference drift in the incremental slice can't
                        # silently null out string/timestamp columns. With key
                        # columns configured this is a keyed upsert, so the
                        # lag-window overlap replaces instead of duplicating.
                        store._upsert_aligned(table_name, staging, key_columns or [], order_column)
                        with store._cursor() as cur:
                            cur.execute(f"DROP TABLE IF EXISTS {staging}")

                    await anyio.to_thread.run_sync(_insert_from_staging)
                else:
                    assert full_df is not None
                    await anyio.to_thread.run_sync(
                        lambda: store._append_chunk(table_name, full_df, key_columns, order_column)
                    )
            else:
                # Full rebuild: staging + atomic swap
                if use_copy:
                    await anyio.to_thread.run_sync(lambda: store._init_staging(table_name))

                    if len(csv_paths) == 1:
                        await anyio.to_thread.run_sync(
                            lambda: store._write_csv_to_staging(table_name, str(csv_paths[0]))
                        )
                    else:
                        for i, csv_path in enumerate(csv_paths):

                            def _do_csv_write(p: Path = csv_path, first: bool = (i == 0)) -> None:
                                store._write_csv_chunk_to_staging(table_name, str(p), first)

                            await anyio.to_thread.run_sync(_do_csv_write)

                    rename_map = _compute_csv_rename_map(csv_paths[0], table_name, custom_columns)
                    if rename_map:
                        await anyio.to_thread.run_sync(
                            lambda: store._rename_staging_columns(table_name, rename_map)
                        )

                    await anyio.to_thread.run_sync(lambda: store._swap_staging(table_name))
                else:
                    assert full_df is not None
                    await anyio.to_thread.run_sync(lambda: store._init_staging(table_name))
                    await anyio.to_thread.run_sync(
                        lambda: store._write_chunk(table_name, full_df, is_first=True)
                    )
                    await anyio.to_thread.run_sync(lambda: store._swap_staging(table_name))

        def _count_rows() -> int:
            if not store._has_internal_table(table_name):
                return 0
            return store.query_value(f"SELECT COUNT(*) FROM {table_name}") or 0

        rows = await anyio.to_thread.run_sync(_count_rows)

        return SyncResult(table_name, rows, time.time() - start, "success", truncated=truncated)

    except Exception as e:
        logger.exception(f"Internal table sync failed for {table_name}")
        await anyio.to_thread.run_sync(lambda: store._cleanup_staging(table_name))
        return SyncResult(table_name, 0, time.time() - start, "error", str(e))
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(_cleanup_sync_dir, sync_uuid)


async def _build_join_view(
    store: DuckDBStore,
    view_name: str,
    dataset_table: str,
    results_table: str,
) -> None:
    """Create a DuckDB view joining a dataset and results table on dataset_id."""
    dataset_cols = store.get_table_columns(dataset_table)
    results_cols = store.get_table_columns(results_table)
    overlap = (dataset_cols & results_cols) - {"dataset_id"}

    r_cols = [f'r."{c}"' for c in sorted(results_cols)]
    d_cols = []
    for c in sorted(dataset_cols):
        if c == "dataset_id":
            continue
        if c in overlap:
            d_cols.append(f'd."{c}" AS "dataset_{c}"')
        else:
            d_cols.append(f'd."{c}"')

    select_sql = (
        f"SELECT {', '.join(r_cols + d_cols)} "
        f"FROM {results_table} r "
        f"JOIN {dataset_table} d ON r.dataset_id = d.dataset_id"
    )

    def _create() -> None:
        store._drop_table_or_view(view_name)
        store._create_view(view_name, select_sql)

    await anyio.to_thread.run_sync(_create)


async def _sync_split(
    config: Any,
    table_name: str,
    store: DuckDBStore,
    force_full: bool = False,
) -> SyncResult:
    """Orchestrate the two-table split sync: dataset + results → DuckDB view.

    Supports incremental mode when:
    - force_full is False
    - incremental_column is configured
    - Both sub-tables already exist in DuckDB
    - Watermarks are stored from a previous sync
    Otherwise falls back to full rebuild.
    """
    dataset_table, results_table = _SPLIT_TABLE_MAP[table_name]

    start = time.time()
    # Concurrency guard on the in-flight set, not the status state: the status
    # is seeded to "syncing" at startup before the sync task runs, and gating
    # on it would make the startup sync skip itself.
    if table_name in store._sync_inflight:
        return SyncResult(table_name, 0, 0, "skipped", "Sync already running")
    store._sync_inflight.add(table_name)

    store._sync_status[table_name] = SyncStatus(state="syncing")

    try:
        incremental_column = getattr(config, "incremental_column", None)

        # Determine if incremental sync is possible — log the reason
        has_tables = store._has_internal_table(dataset_table) and store._has_internal_table(
            results_table
        )
        has_watermarks = (
            store.get_watermark(dataset_table) is not None
            and store.get_watermark(results_table) is not None
        )

        if force_full:
            fallback_reason = "force_full=True requested"
        elif not incremental_column:
            fallback_reason = "no incremental_column configured"
        elif not has_tables:
            fallback_reason = "DuckDB tables don't exist yet (first sync)"
        elif not has_watermarks:
            fallback_reason = "no watermarks stored (first sync or after reset)"
        else:
            fallback_reason = None

        use_incremental = fallback_reason is None
        sync_type = "incremental" if use_incremental else "full"

        if use_incremental:
            logger.info(f"[{table_name}] Starting INCREMENTAL sync (column={incremental_column})")
        else:
            logger.info(f"[{table_name}] Starting FULL sync — reason: {fallback_reason}")

        # Capture row counts before sync so we can compute the delta for incremental
        rows_before = 0
        if use_incremental and store._has_internal_table(table_name):
            rows_before = store.query_value(f"SELECT COUNT(*) FROM {table_name}") or 0

        dataset_query = config.dataset_query
        results_query = config.results_query

        dataset_keys = list(getattr(config, "dataset_primary_key", None) or [])
        results_keys = list(getattr(config, "results_primary_key", None) or [])
        lag_minutes = int(getattr(config, "incremental_lag_minutes", 0) or 0)

        if use_incremental:
            assert isinstance(incremental_column, str)
            from app.services.db import get_backend as _get_backend

            _inc_backend = _get_backend(getattr(config, "db_type", "postgres"))
            dataset_wm = store.get_watermark(dataset_table)
            results_wm = store.get_watermark(results_table)
            logger.info(
                f"[{table_name}] Watermarks: "
                f"{dataset_table}={dataset_wm}, {results_table}={results_wm}"
            )
            # Re-pull a lag window behind each watermark so late-arriving and
            # updated rows aren't skipped by the strict `>`. Only when that
            # sub-table upserts by key — lag without a key would re-append the
            # overlap as duplicates.
            assert dataset_wm is not None and results_wm is not None
            dataset_wm_q = (
                _apply_watermark_lag(dataset_wm, lag_minutes) if dataset_keys else dataset_wm
            )
            results_wm_q = (
                _apply_watermark_lag(results_wm, lag_minutes) if results_keys else results_wm
            )
            if lag_minutes > 0 and (not dataset_keys or not results_keys):
                keyless = [
                    t
                    for t, keys in ((dataset_table, dataset_keys), (results_table, results_keys))
                    if not keys
                ]
                logger.warning(
                    f"[{table_name}] incremental_lag_minutes={lag_minutes} configured but "
                    f"{keyless} have no primary key — lag skipped there; late-arriving "
                    f"rows in those tables are only picked up by full rebuilds."
                )
            dataset_query = _wrap_query_incremental(
                dataset_query,
                incremental_column,
                dataset_wm_q,
                _inc_backend,
            )
            results_query = _wrap_query_incremental(
                results_query,
                incremental_column,
                results_wm_q,
                _inc_backend,
            )

        dataset_cfg = _SubQueryConfig(config, dataset_query)
        results_cfg = _SubQueryConfig(config, results_query)

        try:
            r1, r2 = await asyncio.gather(
                _sync_internal_table(
                    dataset_cfg,
                    dataset_table,
                    store,
                    append_mode=use_incremental,
                    key_columns=dataset_keys if use_incremental else None,
                    order_column=incremental_column if use_incremental else None,
                ),
                _sync_internal_table(
                    results_cfg,
                    results_table,
                    store,
                    append_mode=use_incremental,
                    key_columns=results_keys if use_incremental else None,
                    order_column=incremental_column if use_incremental else None,
                ),
            )
        except Exception:
            if use_incremental:
                # Incremental failed — clear watermarks so next sync does full rebuild
                logger.warning(f"Incremental sync failed for {table_name}, clearing watermarks")
                store.clear_watermark(dataset_table)
                store.clear_watermark(results_table)
            raise

        if r1.status == "error":
            if use_incremental:
                logger.warning(f"[{table_name}] {dataset_table} failed, clearing watermarks")
                store.clear_watermark(dataset_table)
                store.clear_watermark(results_table)
            raise RuntimeError(f"{dataset_table} failed: {r1.error}")
        if r2.status == "error":
            if use_incremental:
                logger.warning(f"[{table_name}] {results_table} failed, clearing watermarks")
                store.clear_watermark(dataset_table)
                store.clear_watermark(results_table)
            raise RuntimeError(f"{results_table} failed: {r2.error}")

        # Log sub-table row counts
        logger.info(
            f"[{table_name}] Sub-table rows: "
            f"{dataset_table}={r1.rows_synced}, {results_table}={r2.rows_synced}"
        )
        if use_incremental and r1.rows_synced == 0 and r2.rows_synced == 0:
            logger.info(f"[{table_name}] Incremental returned 0 new rows — no changes in source")

        # Rebuild the join view on every sync (DDL-only DROP/CREATE VIEW — O(1)
        # regardless of row count; the view's rows are computed lazily at query
        # time). Doing it unconditionally — not just on full sync — closes a
        # latent gap: if the first full sync had one empty sub-table the view is
        # skipped, and because every refresh thereafter is incremental it would
        # never be created. Only build if both sub-tables exist — a 0-row
        # dataset_query returns success without creating the table, and the JOIN
        # would fail.
        if store._has_internal_table(dataset_table) and store._has_internal_table(results_table):
            await _build_join_view(store, table_name, dataset_table, results_table)
        else:
            missing = [
                t for t in (dataset_table, results_table) if not store._has_internal_table(t)
            ]
            logger.warning(
                f"[{table_name}] Skipping join view — sub-tables not yet populated: {missing}"
            )

        # Always recompute metadata
        if store._has_internal_table(table_name):
            await anyio.to_thread.run_sync(lambda: store._compute_and_persist_metadata(table_name))

        # Update watermarks after successful sync
        if incremental_column:
            for sub_table in (dataset_table, results_table):
                if store._has_internal_table(sub_table):
                    max_val = store.query_value(
                        f'SELECT MAX("{incremental_column}") FROM {sub_table}'
                    )
                    if max_val is not None:
                        old_wm = store.get_watermark(sub_table)
                        new_wm = _serialize_watermark(max_val)
                        store.set_watermark(sub_table, new_wm)
                        logger.info(
                            f"[{table_name}] Watermark saved: {sub_table}={old_wm} → {new_wm}"
                        )

        # Human signals post-processing: always rebuild derived tables
        if table_name == "human_signals_data" and store._has_internal_table("human_signals_data"):
            sync_id = str(uuid.uuid4())
            await _build_human_signals_derived_tables(store, sync_id)

        duration = time.time() - start
        # No join view (a sub-table synced zero rows) means nothing to serve yet.
        rows = (
            store.query_value(f"SELECT COUNT(*) FROM {table_name}") or 0
            if store._has_internal_table(table_name)
            else 0
        )
        incremental_rows = max(rows - rows_before, 0) if use_incremental else 0
        now = datetime.now(tz=UTC)
        store._sync_status[table_name] = SyncStatus(
            state="ready",
            rows=rows,
            last_sync=now,
            truncated=r1.truncated or r2.truncated,
            sync_type=sync_type,
            last_incremental=now if use_incremental else None,
            incremental_rows=incremental_rows,
        )
        # Persist last-sync time so a restarted process (or a restored snapshot)
        # can seed an honest `last_sync` instead of None.
        store.set_kv(f"_last_sync_{table_name}", now.isoformat())
        if not use_incremental:
            # Feeds the periodic full-rebuild backstop's due-check.
            store.set_kv(f"_last_full_rebuild_{table_name}", now.isoformat())
        if use_incremental:
            logger.info(
                f"[{table_name}] INCREMENTAL sync complete: "
                f"+{incremental_rows} new rows, {rows} total, {duration:.1f}s"
            )
        else:
            logger.info(f"[{table_name}] FULL sync complete: {rows} total rows, {duration:.1f}s")
        return SyncResult(
            table_name,
            rows,
            duration,
            "success",
            truncated=r1.truncated or r2.truncated,
        )
    except Exception as e:
        logger.exception(f"Split sync failed for {table_name}")
        store._sync_status[table_name] = SyncStatus(state="error", error=str(e))
        return SyncResult(table_name, 0, time.time() - start, "error", str(e))
    finally:
        store._sync_inflight.discard(table_name)


# ------------------------------------------------------------------
# Single-table (non-split) sync
# ------------------------------------------------------------------


async def _sync_single_table(
    config: Any,
    table_name: str,
    store: DuckDBStore,
) -> SyncResult:
    """Sync a single non-split table: full rebuild via staging + atomic swap.

    Used for datasets like kpi_data that have a single query (no dataset/results split).
    """
    start = time.time()
    # Concurrency guard on the in-flight set, not the status state — see _sync_split.
    if table_name in store._sync_inflight:
        return SyncResult(table_name, 0, 0, "skipped", "Sync already running")
    store._sync_inflight.add(table_name)

    store._sync_status[table_name] = SyncStatus(state="syncing")

    try:
        result = await _sync_internal_table(config, table_name, store, append_mode=False)

        if result.status == "error":
            raise RuntimeError(f"{table_name} sync failed: {result.error}")

        # Compute and persist metadata, then count rows (all blocking DuckDB work)
        def _persist_metadata_and_count() -> int:
            if store._has_internal_table(table_name):
                store._compute_and_persist_metadata(table_name)
            return store.query_value(f"SELECT COUNT(*) FROM {table_name}") or 0

        rows = await anyio.to_thread.run_sync(_persist_metadata_and_count)
        duration = time.time() - start
        now = datetime.now(tz=UTC)
        store._sync_status[table_name] = SyncStatus(
            state="ready",
            rows=rows,
            last_sync=now,
            truncated=result.truncated,
            sync_type="full",
        )
        store.set_kv(f"_last_sync_{table_name}", now.isoformat())
        # Single-table syncs are always full rebuilds.
        store.set_kv(f"_last_full_rebuild_{table_name}", now.isoformat())
        logger.info(f"[{table_name}] FULL sync complete: {rows} total rows, {duration:.1f}s")
        return SyncResult(table_name, rows, duration, "success", truncated=result.truncated)
    except Exception as e:
        logger.exception(f"Single-table sync failed for {table_name}")
        store._sync_status[table_name] = SyncStatus(state="error", error=str(e))
        return SyncResult(table_name, 0, time.time() - start, "error", str(e))
    finally:
        store._sync_inflight.discard(table_name)


# ------------------------------------------------------------------
# Startup status seeding
# ------------------------------------------------------------------


def _dataset_configs() -> list[tuple[Any, str]]:
    """Return (config, table_name) pairs for all syncable datasets.

    Imported lazily — config modules load YAML at import time.
    """
    from app.config.db.eval_db import eval_db_config
    from app.config.db.human_signals import human_signals_db_config
    from app.config.db.kpi import kpi_db_config
    from app.config.db.monitoring import monitoring_db_config

    return [
        (monitoring_db_config, "monitoring_data"),
        (human_signals_db_config, "human_signals_data"),
        (eval_db_config, "eval_data"),
        (kpi_db_config, "kpi_data"),
    ]


def seed_sync_status(store: DuckDBStore) -> None:
    """Seed in-memory sync status for all active datasets before serving begins.

    Runs synchronously in the FastAPI lifespan, before uvicorn accepts
    requests. Closes the cold-start gap where an auto-load dataset sat in the
    default "not_synced" state until the backgrounded startup sync task got
    around to flipping it to "syncing" — during that window status consumers
    (and the /data gate) treated the dataset as inactive and served empty
    payloads instead of a dataset_warming signal.

    - Table already present with persisted metadata (persistent local disk, or
      a restored snapshot) → "ready", with last_sync recovered from the
      _last_sync_{table} KV.
    - Active auto-load dataset with no table yet → "syncing" (the startup sync
      will take over and report real progress).
    - Anything else (disabled, unconfigured, manual-mode) → left unseeded, so
      it keeps the default "not_synced".
    """
    from app.config.db.duckdb import duckdb_config

    for config, table in _dataset_configs():
        is_enabled = getattr(config, "enabled", True)
        is_configured = getattr(config, "is_configured", False)
        has_query = getattr(config, "has_query", False)
        if not (is_enabled and is_configured and has_query):
            continue

        if store.has_table(table):
            row_count = store.get_metadata(table).get("row_count")
            if row_count is not None:
                last_sync: datetime | None = None
                raw_last_sync = store.get_kv(f"_last_sync_{table}")
                if raw_last_sync:
                    try:
                        last_sync = datetime.fromisoformat(raw_last_sync)
                    except ValueError:
                        last_sync = None
                store._sync_status[table] = SyncStatus(
                    state="ready",
                    rows=int(row_count),
                    last_sync=last_sync,
                    sync_type="full",
                )
                logger.info(f"[{table}] Seeded status ready ({row_count} rows) from existing data")
                continue

        if duckdb_config.sync_mode == "startup" and getattr(config, "should_auto_load", False):
            store._sync_status[table] = SyncStatus(state="syncing")
            logger.info(f"[{table}] Seeded status syncing (awaiting startup sync)")


# ------------------------------------------------------------------
# Core sync logic
# ------------------------------------------------------------------


def _build_params(config: Any) -> dict[str, Any]:
    """Build backend connection params from a config object."""
    from app.services.db import get_backend

    db_type = getattr(config, "db_type", "postgres")
    return get_backend(db_type).build_connection_params(config)


async def sync_dataset(
    config: Any,
    table_name: str,
    store: DuckDBStore,
    force_full: bool = False,
    max_retries: int = 3,
    retry_delay: float = 5.0,
) -> SyncResult:
    """Sync one dataset to DuckDB with retry on connection errors.

    Split datasets (monitoring, eval, human_signals) use the two-table split path.
    Non-split datasets (kpi) use a direct single-table sync.

    Retries up to max_retries times with exponential backoff when the error
    looks like a transient connection failure (timeout, refused, reset).
    """
    _CONNECTION_ERROR_PATTERNS = (
        "timeout",
        "connection refused",
        "connection reset",
        "could not connect",
    )

    last_result: SyncResult | None = None
    for attempt in range(1, max_retries + 1):
        if table_name in _SPLIT_TABLE_MAP:
            result = await _sync_split(config, table_name, store, force_full=force_full)
        else:
            result = await _sync_single_table(config, table_name, store)

        if result.status != "error":
            return result

        last_result = result
        error_lower = (result.error or "").lower()
        is_connection_error = any(p in error_lower for p in _CONNECTION_ERROR_PATTERNS)

        if not is_connection_error or attempt == max_retries:
            break

        delay = retry_delay * (2 ** (attempt - 1))
        logger.warning(
            f"[{table_name}] Sync attempt {attempt}/{max_retries} failed "
            f"(connection error), retrying in {delay:.0f}s: {result.error}"
        )
        await asyncio.sleep(delay)

    return last_result  # type: ignore[return-value]


# ------------------------------------------------------------------
# Sync orchestration
# ------------------------------------------------------------------


async def sync_all(
    store: DuckDBStore | None = None,
    force_full: bool = False,
) -> list[SyncResult]:
    """Sync all configured datasets. Skips datasets not eligible for this trigger."""
    return await sync_all_for_reason(reason="manual", store=store, force_full=force_full)


async def sync_all_for_reason(
    reason: str,
    store: DuckDBStore | None = None,
    force_full: bool = False,
) -> list[SyncResult]:
    """Sync datasets based on trigger reason — concurrently.

    Eligible datasets sync in parallel via asyncio.gather. Each dataset
    reads from Postgres concurrently; DuckDB writes serialize through
    the store's write lock (held briefly per dataset).

    reason:
    - "startup": requires per-dataset auto_load/auto_connect + enabled
    - "manual": requires configured query + enabled
    """
    from app.config.db.eval_db import eval_db_config
    from app.config.db.human_signals import human_signals_db_config
    from app.config.db.kpi import kpi_db_config
    from app.config.db.monitoring import monitoring_db_config

    if store is None:
        store = get_store()

    datasets: list[tuple[Any, str]] = [
        (monitoring_db_config, "monitoring_data"),
        (human_signals_db_config, "human_signals_data"),
        (eval_db_config, "eval_data"),
        (kpi_db_config, "kpi_data"),
    ]

    coros = []
    coro_labels = []
    for config, table in datasets:
        is_configured = getattr(config, "is_configured", False)
        has_query = getattr(config, "has_query", False)
        is_enabled = getattr(config, "enabled", True)
        should_auto_load = getattr(config, "should_auto_load", False)

        if not is_enabled:
            logger.info(f"Skipping {table}: disabled in config")
            continue
        if not has_query or not is_configured:
            logger.info(f"Skipping {table}: not configured or no query")
            continue
        if reason == "startup" and not should_auto_load:
            logger.info(f"Skipping {table}: auto_load/auto_connect disabled")
            continue

        coros.append(sync_dataset(config, table, store, force_full=force_full))
        coro_labels.append(table)

    if not coros:
        return []

    logger.info(f"Starting concurrent sync for {len(coros)} dataset(s): {coro_labels}")
    raw_results = await asyncio.gather(*coros, return_exceptions=True)

    results: list[SyncResult] = []
    for label, raw in zip(coro_labels, raw_results, strict=False):
        if isinstance(raw, BaseException):
            logger.exception(f"Sync task for {label} raised an exception", exc_info=raw)
            results.append(SyncResult(label, 0, 0, "error", str(raw)))
        else:
            results.append(raw)

    return results


async def sync_single(
    dataset: str,
    store: DuckDBStore | None = None,
    force_full: bool = False,
) -> SyncResult:
    """Sync a single dataset by name."""
    from app.config.db.eval_db import eval_db_config
    from app.config.db.human_signals import human_signals_db_config
    from app.config.db.kpi import kpi_db_config
    from app.config.db.monitoring import monitoring_db_config

    if store is None:
        store = get_store()

    config_map: dict[str, tuple[Any, str]] = {
        "monitoring": (monitoring_db_config, "monitoring_data"),
        "human_signals": (human_signals_db_config, "human_signals_data"),
        "eval": (eval_db_config, "eval_data"),
        "kpi": (kpi_db_config, "kpi_data"),
    }

    if dataset not in config_map:
        return SyncResult(dataset, 0, 0, "error", f"Unknown dataset: {dataset}")

    config, table = config_map[dataset]
    if not getattr(config, "enabled", True):
        return SyncResult(table, 0, 0, "error", f"Dataset {dataset} is disabled")
    if not config.has_query or not getattr(config, "is_configured", False):
        return SyncResult(table, 0, 0, "error", f"Dataset {dataset} not configured")

    return await sync_dataset(config, table, store, force_full=force_full)


# ------------------------------------------------------------------
# Leader-only file lock for multi-worker
# ------------------------------------------------------------------


@contextmanager
def _try_sync_lock(store: DuckDBStore) -> Iterator[bool]:
    """Take the store's sync file lock without blocking; yields whether it was acquired.

    Uses fcntl.flock (LOCK_EX | LOCK_NB) on ``{db_path}.lock``. The lock is
    released when the fd closes, including on process crash.
    """
    lock_path = f"{store.db_path}.lock"
    Path(lock_path).touch(exist_ok=True)

    fd = Path(lock_path).open("w")  # noqa: SIM115
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.close()
        yield False
        return

    try:
        yield True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


async def sync_with_lock(
    store: DuckDBStore | None = None,
    reason: str = "manual",
    force_full: bool = False,
) -> list[SyncResult]:
    """Acquire OS file lock, run sync, release.

    Uses fcntl.flock (LOCK_EX | LOCK_NB) — non-blocking exclusive lock.
    Lock released when fd closed (including on process crash).
    """
    if store is None:
        store = get_store()

    with _try_sync_lock(store) as acquired:
        if not acquired:
            logger.info("Another worker holds sync lock, skipping")
            return []
        return await sync_all_for_reason(reason=reason, store=store, force_full=force_full)


# ------------------------------------------------------------------
# Periodic incremental sync scheduler
# ------------------------------------------------------------------


async def _run_due_full_rebuilds_at_start(
    scheduled: list[tuple[Any, str, str, int]],
    store: DuckDBStore,
) -> list[str]:
    """Run the full-rebuild backstop for tables already overdue at scheduler start.

    The periodic tick only reaches the backstop after a full refresh interval of
    process uptime, which a table refreshing daily never sees when the service
    restarts more often than that. The last-rebuild time is a KV in the DuckDB
    file, so it travels with the snapshot and survives a restore.

    Tables are rebuilt strictly one at a time: a full staging-and-swap rebuild
    holds a second copy of the table, so overlapping them multiplies peak memory.
    A table the startup sync just rebuilt FULL has a fresh KV and is not due. A
    table with no KV (first start, or a snapshot that predates the key) counts as
    due, matching `_full_rebuild_due`. Returns the tables that were rebuilt.
    """
    rebuilt: list[str] = []
    for config, table, dataset_name, _interval in scheduled:
        rebuild_hours = int(getattr(config, "full_rebuild_interval_hours", 0) or 0)
        if not _full_rebuild_due(
            store.get_kv(f"_last_full_rebuild_{table}"),
            rebuild_hours,
            datetime.now(tz=UTC),
        ):
            continue
        logger.info(
            f"[{table}] Full rebuild overdue at scheduler start "
            f"(interval {rebuild_hours}h) — running one full sync"
        )
        try:
            result = await sync_dataset(config, table, store, force_full=True)
        except Exception:
            logger.exception(f"Startup full rebuild failed for {dataset_name}")
            continue
        if result.status == "error":
            logger.error(f"Startup full rebuild error for {dataset_name}: {result.error}")
        elif result.status == "success":
            rebuilt.append(table)
    return rebuilt


async def periodic_sync_loop(store: DuckDBStore) -> None:
    """Periodically sync datasets that have refresh_interval_minutes > 0.

    Runs forever until cancelled. Each iteration sleeps until the next
    dataset is due, then syncs all due datasets concurrently.
    """
    from app.config.db.eval_db import eval_db_config
    from app.config.db.human_signals import human_signals_db_config
    from app.config.db.kpi import kpi_db_config
    from app.config.db.monitoring import monitoring_db_config

    datasets: list[tuple[Any, str, str]] = [
        (monitoring_db_config, "monitoring_data", "monitoring"),
        (human_signals_db_config, "human_signals_data", "human_signals"),
        (eval_db_config, "eval_data", "eval"),
        (kpi_db_config, "kpi_data", "kpi"),
    ]

    # Filter to datasets with periodic refresh enabled and configured
    scheduled: list[tuple[Any, str, str, int]] = []
    for config, table, dataset_name in datasets:
        interval = getattr(config, "refresh_interval_minutes", 0)
        is_configured = getattr(config, "is_configured", False)
        has_query = getattr(config, "has_query", False)
        is_enabled = getattr(config, "enabled", True)
        if interval > 0 and is_configured and has_query and is_enabled:
            scheduled.append((config, table, dataset_name, interval))

    if not scheduled:
        logger.info("No datasets configured for periodic refresh, scheduler exiting")
        return

    names = [f"{name} (every {iv}m)" for _, _, name, iv in scheduled]
    logger.info(f"Periodic sync scheduler started for: {', '.join(names)}")

    # Seed with current time so the first periodic tick waits the full interval
    # (startup sync already ran moments ago — no need to duplicate immediately)
    last_run: dict[str, float] = {table: time.time() for _, table, _, _ in scheduled}

    try:
        # Same lock as the manual sync route: a start rebuild overlapping a
        # manual full sync would hold two staging copies at once.
        with _try_sync_lock(store) as acquired:
            if acquired:
                rebuilt = await _run_due_full_rebuilds_at_start(scheduled, store)
            else:
                logger.info("Sync lock held elsewhere — skipping start full rebuilds")
                rebuilt = []
        if rebuilt:
            for table in rebuilt:
                last_run[table] = time.time()
            from app.services.snapshot import snapshot_and_upload

            await snapshot_and_upload(store)
        while True:
            now = time.time()
            min_wait = float("inf")
            due: list[tuple[Any, str, str]] = []

            for config, table, dataset_name, interval_minutes in scheduled:
                interval_secs = interval_minutes * 60
                elapsed = now - last_run[table]
                if elapsed >= interval_secs:
                    due.append((config, table, dataset_name))
                else:
                    remaining = interval_secs - elapsed
                    min_wait = min(min_wait, remaining)

            if due:
                due_names = [name for _, _, name in due]
                logger.info(f"Periodic sync triggering for: {due_names}")
                coros = []
                for config, table, _name in due:
                    # Full-rebuild backstop rides the regular tick: when the
                    # configured interval has elapsed since the last full sync,
                    # this tick forces one. Catches everything incrementals
                    # can't (schema drift, hard-deleted rows, retention-window
                    # trims, accumulated drift).
                    rebuild_hours = int(getattr(config, "full_rebuild_interval_hours", 0) or 0)
                    force_full = _full_rebuild_due(
                        store.get_kv(f"_last_full_rebuild_{table}"),
                        rebuild_hours,
                        datetime.now(tz=UTC),
                    )
                    if force_full:
                        logger.info(
                            f"[{table}] Periodic full rebuild due "
                            f"(interval {rebuild_hours}h) — forcing full sync"
                        )
                    coros.append(sync_dataset(config, table, store, force_full=force_full))
                results = await asyncio.gather(*coros, return_exceptions=True)
                for (_, table, dataset_name), result in zip(due, results, strict=False):
                    last_run[table] = time.time()
                    if isinstance(result, BaseException):
                        logger.error(f"Periodic sync failed for {dataset_name}: {result}")
                    elif result.status == "error":
                        logger.error(f"Periodic sync error for {dataset_name}: {result.error}")
                    else:
                        logger.info(
                            f"Periodic sync complete for {dataset_name}: "
                            f"{result.rows_synced} rows, {result.duration_seconds:.1f}s"
                        )
                if any(not isinstance(r, BaseException) and r.status == "success" for r in results):
                    # Best-effort snapshot of the freshly-synced store for the
                    # next cold start. No-op unless snapshots are enabled.
                    from app.services.snapshot import snapshot_and_upload

                    await snapshot_and_upload(store)
                # Recalculate min_wait after running
                now = time.time()
                min_wait = float("inf")
                for _, table, _, interval_minutes in scheduled:
                    interval_secs = interval_minutes * 60
                    remaining = interval_secs - (now - last_run[table])
                    min_wait = min(min_wait, max(remaining, 0))

            if min_wait == float("inf"):
                min_wait = 60  # Safety fallback

            logger.info(f"Periodic sync scheduler sleeping {min_wait:.0f}s until next check")
            await asyncio.sleep(min_wait)
    except asyncio.CancelledError:
        logger.info("Periodic sync scheduler shutting down")
        return
