"""Turso (turso.tech / libSQL) HTTP pipeline persistence for USGS earthquake data."""
from __future__ import annotations

import hashlib
import json
import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass, fields
from typing import Any, Iterator, Sequence
from urllib.parse import urlsplit, urlunsplit

import requests

from .dedup import (
    CROSS_SOURCE_TIME_WINDOW_MS,
    VOLATILE_TELEMETRY_FIELDS,
    TaggedRecord,
    deduplicate_tagged_records,
    parse_csv_tokens,
    reconcile_with_existing,
)
from .models import DomEventSummary, EarthquakeRecord, ScrapeResult

_SQLITE_SAFE_BIND_PARAMS = 900
# SQLite parses chained `OR` clauses as a left-associative tree, and Turso/libSQL caps AST depth at 100.
_SQLITE_SAFE_OR_CLAUSES = 40
_DEFAULT_BATCH_SIZE = 25
_DEFAULT_MAX_STATEMENTS_PER_REQUEST = 20
_DEFAULT_TIMEOUT_S = 30.0
_TIME_WINDOW_COALESCE_GAP_MS = 3_600_000
_DOM_EVENT_KEY_COLUMNS = 3

logger = logging.getLogger(__name__)

_SCHEME_MAP: dict[str, str] = {
    "libsql": "https",
    "https": "https",
    "http": "http",
    "wss": "https",
    "ws": "http",
}

_SCHEMA_OBJECTS: tuple[tuple[str, str, str], ...] = (
    (
        "table",
        "scrape_feeds",
        """
        CREATE TABLE IF NOT EXISTS scrape_feeds (
            feed_id TEXT PRIMARY KEY,
            source_url TEXT NOT NULL,
            feed_url TEXT NOT NULL,
            scraped_at_iso TEXT NOT NULL,
            seed INTEGER NOT NULL,
            count INTEGER NOT NULL,
            dom_observed_count INTEGER NOT NULL,
            metadata_title TEXT,
            metadata_url TEXT,
            metadata_api TEXT,
            metadata_status INTEGER,
            metadata_count INTEGER,
            metadata_generated_ms INTEGER,
            metadata_generated_iso TEXT,
            metadata_bbox_json TEXT,
            selected_detail_json TEXT,
            content_hash TEXT
        )
        """.strip(),
    ),
    (
        "table",
        "earthquakes",
        """
        CREATE TABLE IF NOT EXISTS earthquakes (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            place TEXT,
            magnitude REAL,
            mag_type TEXT,
            time_ms INTEGER,
            time_iso TEXT,
            updated_ms INTEGER,
            updated_iso TEXT,
            longitude REAL,
            latitude REAL,
            depth_km REAL,
            url TEXT,
            detail_url TEXT,
            status TEXT,
            tsunami INTEGER,
            significance INTEGER,
            felt INTEGER,
            cdi REAL,
            mmi REAL,
            alert TEXT,
            net TEXT,
            code TEXT,
            ids TEXT,
            sources TEXT,
            types TEXT,
            nst INTEGER,
            dmin REAL,
            rms REAL,
            gap REAL,
            event_type TEXT,
            feed_id TEXT NOT NULL,
            scraped_at_iso TEXT NOT NULL
        )
        """.strip(),
    ),
    (
        "index",
        "idx_earthquakes_time_ms",
        "CREATE INDEX IF NOT EXISTS idx_earthquakes_time_ms ON earthquakes (time_ms DESC)",
    ),
    (
        "index",
        "idx_earthquakes_magnitude",
        "CREATE INDEX IF NOT EXISTS idx_earthquakes_magnitude ON earthquakes (magnitude DESC)",
    ),
    (
        "table",
        "dom_events",
        """
        CREATE TABLE IF NOT EXISTS dom_events (
            feed_id TEXT NOT NULL,
            title TEXT NOT NULL,
            time_text TEXT NOT NULL,
            callout TEXT NOT NULL,
            aside TEXT NOT NULL,
            is_significant INTEGER NOT NULL,
            scraped_at_iso TEXT NOT NULL,
            PRIMARY KEY (feed_id, title, time_text)
        )
        """.strip(),
    ),
)

_LEGACY_INDEXES_TO_DROP: tuple[str, ...] = ("idx_earthquakes_feed_id",)
_CSV_TOKEN_FIELDS: frozenset[str] = frozenset({"ids", "sources", "types"})

_FEED_COLUMNS: tuple[str, ...] = (
    "feed_id",
    "source_url",
    "feed_url",
    "scraped_at_iso",
    "seed",
    "count",
    "dom_observed_count",
    "metadata_title",
    "metadata_url",
    "metadata_api",
    "metadata_status",
    "metadata_count",
    "metadata_generated_ms",
    "metadata_generated_iso",
    "metadata_bbox_json",
    "selected_detail_json",
    "content_hash",
)

_EARTHQUAKE_COLUMNS: tuple[str, ...] = (
    "id",
    "title",
    "place",
    "magnitude",
    "mag_type",
    "time_ms",
    "time_iso",
    "updated_ms",
    "updated_iso",
    "longitude",
    "latitude",
    "depth_km",
    "url",
    "detail_url",
    "status",
    "tsunami",
    "significance",
    "felt",
    "cdi",
    "mmi",
    "alert",
    "net",
    "code",
    "ids",
    "sources",
    "types",
    "nst",
    "dmin",
    "rms",
    "gap",
    "event_type",
    "feed_id",
    "scraped_at_iso",
)

_EARTHQUAKE_RECORD_COLUMNS: tuple[str, ...] = _EARTHQUAKE_COLUMNS[:-2]

_DOM_EVENT_COLUMNS: tuple[str, ...] = (
    "feed_id",
    "title",
    "time_text",
    "callout",
    "aside",
    "is_significant",
    "scraped_at_iso",
)


class TursoError(RuntimeError):
    """Raised when communicating with or executing SQL on Turso fails."""


@dataclass(frozen=True, slots=True)
class TursoConfig:
    """Connection, batching, and write-optimization config for Turso persistence."""

    url: str
    auth_token: str | None = None
    timeout_s: float = _DEFAULT_TIMEOUT_S
    batch_size: int = _DEFAULT_BATCH_SIZE
    max_statements_per_request: int = _DEFAULT_MAX_STATEMENTS_PER_REQUEST
    persist_dom_events: bool = True
    ignore_volatile_fields: bool = False
    earthquakes_only: bool = False
    min_magnitude: float | None = None


@dataclass(frozen=True, slots=True)
class TursoUsageStats:
    """Cumulative Hrana v2 row read/write counts returned by Turso."""

    rows_read: int = 0
    rows_written: int = 0

    def __add__(self, other: TursoUsageStats) -> TursoUsageStats:
        return TursoUsageStats(
            rows_read=self.rows_read + other.rows_read,
            rows_written=self.rows_written + other.rows_written,
        )


@dataclass(frozen=True, slots=True)
class TursoSaveSummary:
    """Summary of records upserted to Turso for a single scrape run."""

    feed_id: str
    earthquakes_written: int
    dom_events_written: int


def normalize_turso_pipeline_url(raw_url: str) -> str:
    """Convert a Turso database URL into its Hrana v2 HTTP pipeline endpoint."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("Turso database URL must not be empty.")

    parts = urlsplit(cleaned)
    scheme = _SCHEME_MAP.get(parts.scheme.lower())
    if scheme is None or not parts.netloc:
        raise ValueError(
            f"Unsupported Turso database URL '{raw_url}'. "
            "Expected libsql://, https://, or http:// with a valid host."
        )

    path = parts.path.rstrip("/")
    if not path.endswith("/v2/pipeline"):
        path = f"{path}/v2/pipeline"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def encode_hrana_arg(value: Any) -> dict[str, Any]:
    """Encode a Python value into a Turso Hrana v2 JSON parameter object."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        if not math.isfinite(value):
            return {"type": "null"}
        return {"type": "float", "value": value}
    if isinstance(value, str):
        return {"type": "text", "value": value}
    raise TypeError(f"Unsupported SQL parameter type for Turso: {type(value).__name__}")


def _build_upsert_sql(
    table: str,
    columns: tuple[str, ...],
    conflict_columns: tuple[str, ...],
    row_count: int,
    *,
    where_changed_columns: tuple[str, ...] = (),
) -> str:
    if row_count <= 0:
        raise ValueError("row_count must be positive when building an upsert statement.")
    row_placeholders = "(" + ", ".join("?" for _ in columns) + ")"
    values_clause = ", ".join(row_placeholders for _ in range(row_count))
    update_assignments = ", ".join(
        f"{col} = excluded.{col}" for col in columns if col not in conflict_columns
    )
    col_list = ", ".join(columns)
    conflict_list = ", ".join(conflict_columns)
    where_clause = ""
    if where_changed_columns:
        diff_checks = " OR ".join(
            f"{table}.{col} IS NOT excluded.{col}" for col in where_changed_columns
        )
        where_clause = f" WHERE {diff_checks}"
    return (
        f"INSERT INTO {table} ({col_list}) VALUES {values_clause} "
        f"ON CONFLICT({conflict_list}) DO UPDATE SET {update_assignments}{where_clause}"
    )


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(k): _sanitize_json_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    return value


def _filter_earthquakes_for_turso(
    records: Sequence[EarthquakeRecord],
    *,
    earthquakes_only: bool,
    min_magnitude: float | None,
) -> tuple[EarthquakeRecord, ...]:
    if not earthquakes_only and min_magnitude is None:
        return tuple(records)
    kept: list[EarthquakeRecord] = []
    for rec in records:
        if earthquakes_only and (rec.event_type or "").strip().lower() != "earthquake":
            continue
        if min_magnitude is not None:
            if rec.magnitude is None or not math.isfinite(rec.magnitude) or rec.magnitude < min_magnitude:
                continue
        kept.append(rec)
    return tuple(kept)


def _canonical_record_payload(
    record: EarthquakeRecord,
    *,
    ignore_fields: frozenset[str],
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for field in fields(record):
        if field.name in ignore_fields:
            continue
        value = getattr(record, field.name)
        if field.name in _CSV_TOKEN_FIELDS:
            payload[field.name] = sorted(parse_csv_tokens(value))
        else:
            payload[field.name] = _sanitize_json_value(value)
    return payload


def _compute_feed_content_hash(
    result: ScrapeResult,
    filtered_earthquakes: Sequence[EarthquakeRecord],
    *,
    persist_dom_events: bool,
    ignore_fields: frozenset[str],
) -> str:
    """Compute a deterministic SHA-256 digest of a feed's persisted payload."""
    dom_payload: list[tuple[str, str, str, str, int]] = []
    if persist_dom_events:
        deduped_dom: dict[tuple[str, str], DomEventSummary] = {}
        for item in result.dom_events:
            deduped_dom[(item.title, item.time_text)] = item
        dom_payload = [
            (title, time_text, item.callout, item.aside, 1 if item.is_significant else 0)
            for (title, time_text), item in sorted(deduped_dom.items())
        ]

    meta = result.metadata
    envelope = {
        "feed_id": result.feed_id,
        "source_url": result.source_url,
        "feed_url": result.feed_url,
        "metadata": _sanitize_json_value(
            [
                meta.title,
                meta.url,
                meta.api,
                meta.status,
                meta.count,
                meta.generated_ms,
                meta.generated_iso,
                list(meta.bbox) if meta.bbox is not None else None,
            ]
        ),
        "selected_detail": _sanitize_json_value(result.selected_detail),
        "persist_dom_events": persist_dom_events,
        "ignore_fields": sorted(ignore_fields),
        "earthquakes": [
            _canonical_record_payload(eq, ignore_fields=ignore_fields)
            for eq in sorted(filtered_earthquakes, key=lambda rec: rec.id)
        ],
        "dom_events": dom_payload,
    }
    serialized = json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _feed_row(
    result: ScrapeResult,
    *,
    content_hash: str,
    filtered_count: int | None = None,
) -> tuple[Any, ...]:
    meta = result.metadata
    bbox_json = json.dumps(list(meta.bbox)) if meta.bbox is not None else None
    detail_json = (
        json.dumps(result.selected_detail, ensure_ascii=False)
        if result.selected_detail is not None
        else None
    )
    return (
        result.feed_id,
        result.source_url,
        result.feed_url,
        result.scraped_at_iso,
        result.seed,
        len(result.earthquakes) if filtered_count is None else filtered_count,
        len(result.dom_events),
        meta.title,
        meta.url,
        meta.api,
        meta.status,
        meta.count,
        meta.generated_ms,
        meta.generated_iso,
        bbox_json,
        detail_json,
        content_hash,
    )


def _earthquake_row(
    record: EarthquakeRecord,
    *,
    feed_id: str,
    scraped_at_iso: str,
) -> tuple[Any, ...]:
    return (
        record.id,
        record.title,
        record.place,
        record.magnitude,
        record.mag_type,
        record.time_ms,
        record.time_iso,
        record.updated_ms,
        record.updated_iso,
        record.longitude,
        record.latitude,
        record.depth_km,
        record.url,
        record.detail_url,
        record.status,
        record.tsunami,
        record.significance,
        record.felt,
        record.cdi,
        record.mmi,
        record.alert,
        record.net,
        record.code,
        record.ids,
        record.sources,
        record.types,
        record.nst,
        record.dmin,
        record.rms,
        record.gap,
        record.event_type,
        feed_id,
        scraped_at_iso,
    )


def _dom_event_row(
    item: DomEventSummary,
    *,
    feed_id: str,
    scraped_at_iso: str,
) -> tuple[Any, ...]:
    return (
        feed_id,
        item.title,
        item.time_text,
        item.callout,
        item.aside,
        item.is_significant,
        scraped_at_iso,
    )


def _decode_hrana_cell(cell: dict[str, Any]) -> Any:
    cell_type = cell.get("type")
    if cell_type == "null":
        return None
    if cell_type == "integer":
        return int(cell["value"])
    if cell_type == "float":
        return float(cell["value"])
    if cell_type == "text":
        return str(cell["value"])
    return cell.get("value")


def _as_non_negative_int(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _extract_hrana_usage(results: Sequence[dict[str, Any]]) -> TursoUsageStats:
    rows_read = 0
    rows_written = 0
    for item in results:
        response = item.get("response") or {}
        result_obj = response.get("result") or {}
        rows_read += _as_non_negative_int(result_obj.get("rows_read"))
        rows_written += _as_non_negative_int(result_obj.get("rows_written"))
    return TursoUsageStats(rows_read=rows_read, rows_written=rows_written)


def _deduplicate_dom_events(
    results: Sequence[ScrapeResult],
) -> dict[tuple[str, str, str], tuple[int, DomEventSummary]]:
    """Collapse incoming DOM events onto the dom_events primary key (last-wins)."""
    deduped: dict[tuple[str, str, str], tuple[int, DomEventSummary]] = {}
    for owner_idx, res in enumerate(results):
        for item in res.dom_events:
            deduped[(res.feed_id, item.title, item.time_text)] = (owner_idx, item)
    return deduped


def _extract_hrana_rows(result_item: dict[str, Any]) -> list[tuple[Any, ...]]:
    response = result_item.get("response") or {}
    result_obj = response.get("result") or {}
    raw_rows = result_obj.get("rows")
    if not isinstance(raw_rows, list):
        return []
    decoded: list[tuple[Any, ...]] = []
    for raw_row in raw_rows:
        if isinstance(raw_row, list):
            decoded.append(tuple(_decode_hrana_cell(cell) for cell in raw_row))
    return decoded


def _build_time_windows(
    records: Sequence[EarthquakeRecord],
    margin_ms: int,
) -> list[tuple[int, int]]:
    times = sorted(rec.time_ms for rec in records if rec.time_ms is not None)
    if not times:
        return []
    windows: list[tuple[int, int]] = []
    cur_start = times[0] - margin_ms
    cur_end = times[0] + margin_ms
    for t in times[1:]:
        start = t - margin_ms
        end = t + margin_ms
        if start <= cur_end + _TIME_WINDOW_COALESCE_GAP_MS:
            cur_end = max(cur_end, end)
        else:
            windows.append((cur_start, cur_end))
            cur_start, cur_end = start, end
    windows.append((cur_start, cur_end))
    return windows


def _chunked(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _chunk_transactional_statements(
    statements: Sequence[tuple[str, list[Any], bool]],
    max_per_request: int,
) -> Iterator[list[tuple[str, list[Any]]]]:
    """Chunk statements while keeping preceding DELETEs in the same chunk as following writes."""
    idx = 0
    total = len(statements)
    while idx < total:
        end = min(total, idx + max_per_request)
        if end < total and end - idx >= 2 and statements[end - 1][2]:
            end -= 1
        yield [(sql, args) for sql, args, _ in statements[idx:end]]
        idx = end


def _build_upsert_statements(
    *,
    table: str,
    columns: tuple[str, ...],
    conflict_columns: tuple[str, ...],
    rows: Sequence[tuple[Any, ...]],
    batch_size: int,
    where_changed_columns: tuple[str, ...] = (),
) -> list[tuple[str, list[Any]]]:
    if not rows:
        return []
    safe_batch = max(1, min(batch_size, _SQLITE_SAFE_BIND_PARAMS // len(columns)))
    statements: list[tuple[str, list[Any]]] = []
    for chunk in _chunked(rows, safe_batch):
        sql = _build_upsert_sql(
            table,
            columns,
            conflict_columns,
            len(chunk),
            where_changed_columns=where_changed_columns,
        )
        args = [value for row in chunk for value in row]
        statements.append((sql, args))
    return statements


class TursoStore:
    """Persists ScrapeResult data to a Turso database via the Hrana v2 HTTP API."""

    def __init__(
        self,
        config: TursoConfig,
        *,
        session: requests.Session | None = None,
    ) -> None:
        if config.batch_size < 1:
            raise ValueError("TursoConfig.batch_size must be at least 1.")
        if config.max_statements_per_request < 1:
            raise ValueError("TursoConfig.max_statements_per_request must be at least 1.")
        if config.timeout_s <= 0:
            raise ValueError("TursoConfig.timeout_s must be positive.")
        if config.min_magnitude is not None and not math.isfinite(config.min_magnitude):
            raise ValueError("TursoConfig.min_magnitude must be finite.")

        self._config = config
        self._pipeline_url = normalize_turso_pipeline_url(config.url)
        self._auth_token = (config.auth_token or "").strip() or None
        self._external_session = session
        self._last_usage = TursoUsageStats()

    @property
    def pipeline_url(self) -> str:
        """Resolved Turso Hrana v2 HTTP pipeline endpoint URL."""
        return self._pipeline_url

    @property
    def last_usage(self) -> TursoUsageStats:
        """Cumulative Hrana v2 rows_read/rows_written from the most recent save."""
        return self._last_usage

    def _active_schema_objects(self) -> tuple[tuple[str, str, str], ...]:
        if self._config.persist_dom_events:
            return _SCHEMA_OBJECTS
        return tuple(obj for obj in _SCHEMA_OBJECTS if obj[1] != "dom_events")

    def ensure_schema(self) -> None:
        """Create required tables/indexes, migrate content_hash, and drop legacy indexes."""
        self._ensure_schema_with_usage()

    def _ensure_schema_with_usage(self) -> TursoUsageStats:
        schema_objects = self._active_schema_objects()
        lookup_names = [name for _, name, _ in schema_objects] + list(_LEGACY_INDEXES_TO_DROP)
        placeholders = ", ".join("?" for _ in lookup_names)
        results, usage = self._execute_pipeline_with_usage(
            [
                (
                    f"SELECT type, name FROM sqlite_master "
                    f"WHERE type IN ('table', 'index') AND name IN ({placeholders})",
                    lookup_names,
                ),
                ("PRAGMA table_info(scrape_feeds)", []),
            ]
        )
        existing = {
            (str(row[0]), str(row[1]))
            for row in _extract_hrana_rows(results[0])
            if len(row) == 2
        }
        scrape_feed_cols = {
            str(row[1]) for row in _extract_hrana_rows(results[1]) if len(row) >= 2
        }

        migrations: list[tuple[str, list[Any]]] = [
            (sql, [])
            for obj_type, name, sql in schema_objects
            if (obj_type, name) not in existing
        ]
        if ("table", "scrape_feeds") in existing and "content_hash" not in scrape_feed_cols:
            migrations.append(("ALTER TABLE scrape_feeds ADD COLUMN content_hash TEXT", []))
        for legacy_index in _LEGACY_INDEXES_TO_DROP:
            if ("index", legacy_index) in existing:
                migrations.append((f"DROP INDEX IF EXISTS {legacy_index}", []))

        if migrations:
            _, ddl_usage = self._execute_pipeline_with_usage(migrations)
            usage += ddl_usage
        return usage

    def _fetch_existing_feed_hashes(
        self,
        feed_ids: Sequence[str],
    ) -> tuple[dict[str, tuple[int | None, str | None]], TursoUsageStats]:
        unique_ids = list(dict.fromkeys(feed_ids))
        if not unique_ids:
            return {}, TursoUsageStats()

        queries: list[tuple[str, list[Any]]] = []
        for id_chunk in _chunked(unique_ids, _SQLITE_SAFE_BIND_PARAMS):
            placeholders = ", ".join("?" for _ in id_chunk)
            queries.append(
                (
                    "SELECT feed_id, metadata_generated_ms, content_hash "
                    f"FROM scrape_feeds WHERE feed_id IN ({placeholders})",
                    list(id_chunk),
                )
            )

        existing: dict[str, tuple[int | None, str | None]] = {}
        usage = TursoUsageStats()
        for query_chunk in _chunked(queries, self._config.max_statements_per_request):
            results, chunk_usage = self._execute_pipeline_with_usage(query_chunk)
            usage += chunk_usage
            for item in results:
                for row in _extract_hrana_rows(item):
                    if len(row) != 3:
                        continue
                    gen_ms = int(row[1]) if isinstance(row[1], int) and not isinstance(row[1], bool) else None
                    content_hash = str(row[2]) if row[2] is not None else None
                    existing[str(row[0])] = (gen_ms, content_hash)
        return existing, usage

    def save_result(self, result: ScrapeResult) -> TursoSaveSummary:
        """Ensure schema and upsert feed metadata, earthquakes, and DOM events."""
        return self.save_results([result])[0]

    def save_results(self, results: Sequence[ScrapeResult]) -> tuple[TursoSaveSummary, ...]:
        """Ensure schema and upsert deduplicated ScrapeResult payloads into Turso."""
        if not results:
            self._last_usage = TursoUsageStats()
            return ()

        ignore_fields = (
            VOLATILE_TELEMETRY_FIELDS if self._config.ignore_volatile_fields else frozenset()
        )
        filtered_by_idx = [
            _filter_earthquakes_for_turso(
                res.earthquakes,
                earthquakes_only=self._config.earthquakes_only,
                min_magnitude=self._config.min_magnitude,
            )
            for res in results
        ]
        feed_hashes = [
            _compute_feed_content_hash(
                res,
                filtered_by_idx[idx],
                persist_dom_events=self._config.persist_dom_events,
                ignore_fields=ignore_fields,
            )
            for idx, res in enumerate(results)
        ]

        usage = TursoUsageStats()
        try:
            usage += self._ensure_schema_with_usage()

            existing_feeds, feed_read_usage = self._fetch_existing_feed_hashes(
                [res.feed_id for res in results]
            )
            usage += feed_read_usage

            changed_indices: list[int] = []
            for idx, res in enumerate(results):
                stored = existing_feeds.get(res.feed_id)
                if stored is not None and stored == (res.metadata.generated_ms, feed_hashes[idx]):
                    continue
                changed_indices.append(idx)

            if not changed_indices:
                logger.info(
                    "Turso save skipped (feeds=%s unchanged, rows_read=%d, rows_written=%d)",
                    ",".join(res.feed_id for res in results),
                    usage.rows_read,
                    usage.rows_written,
                )
                return tuple(
                    TursoSaveSummary(
                        feed_id=res.feed_id,
                        earthquakes_written=0,
                        dom_events_written=0,
                    )
                    for res in results
                )

            tagged = [
                TaggedRecord(record=eq, owner_index=idx)
                for idx in changed_indices
                for eq in filtered_by_idx[idx]
            ]
            deduped_incoming = deduplicate_tagged_records(tagged)
            if deduped_incoming:
                existing_db, eq_read_usage = self._fetch_candidate_earthquakes(
                    [item.record for item in deduped_incoming]
                )
                usage += eq_read_usage
            else:
                existing_db = ()
            plan = reconcile_with_existing(
                deduped_incoming,
                existing_db,
                ignore_fields=ignore_fields,
            )

            eq_rows_by_owner: dict[int, list[tuple[Any, ...]]] = {}
            eq_written_counts = [0] * len(results)
            for item in plan.records_to_upsert:
                res = results[item.owner_index]
                eq_rows_by_owner.setdefault(item.owner_index, []).append(
                    _earthquake_row(
                        item.record,
                        feed_id=res.feed_id,
                        scraped_at_iso=res.scraped_at_iso,
                    )
                )
                eq_written_counts[item.owner_index] += 1

            dom_rows_by_owner: dict[int, list[tuple[Any, ...]]] = {}
            dom_written_counts = [0] * len(results)
            if self._config.persist_dom_events:
                changed_results = [results[idx] for idx in changed_indices]
                local_deduped_dom = _deduplicate_dom_events(changed_results)
                if local_deduped_dom:
                    existing_dom, dom_read_usage = self._fetch_existing_dom_events(
                        list(local_deduped_dom.keys())
                    )
                    usage += dom_read_usage
                else:
                    existing_dom = {}

                for key, (local_owner_idx, item) in local_deduped_dom.items():
                    owner_idx = changed_indices[local_owner_idx]
                    normalized_sig = 1 if item.is_significant else 0
                    if existing_dom.get(key) == (item.callout, item.aside, normalized_sig):
                        continue
                    res = results[owner_idx]
                    dom_rows_by_owner.setdefault(owner_idx, []).append(
                        _dom_event_row(
                            item,
                            feed_id=res.feed_id,
                            scraped_at_iso=res.scraped_at_iso,
                        )
                    )
                    dom_written_counts[owner_idx] += 1

            # Each entry is (sql, args, keep_with_next) so DELETEs stay atomic with upserts.
            statements: list[tuple[str, list[Any], bool]] = []
            for idx in changed_indices:
                res = results[idx]
                for sql, args in _build_upsert_statements(
                    table="scrape_feeds",
                    columns=_FEED_COLUMNS,
                    conflict_columns=("feed_id",),
                    rows=[
                        _feed_row(
                            res,
                            content_hash=feed_hashes[idx],
                            filtered_count=len(filtered_by_idx[idx]),
                        )
                    ],
                    batch_size=1,
                ):
                    statements.append((sql, args, False))

            for id_chunk in _chunked(plan.superseded_ids, _SQLITE_SAFE_BIND_PARAMS):
                placeholders = ", ".join("?" for _ in id_chunk)
                statements.append(
                    (f"DELETE FROM earthquakes WHERE id IN ({placeholders})", list(id_chunk), True)
                )

            for owner_idx in sorted(eq_rows_by_owner):
                for sql, args in _build_upsert_statements(
                    table="earthquakes",
                    columns=_EARTHQUAKE_COLUMNS,
                    conflict_columns=("id",),
                    rows=eq_rows_by_owner[owner_idx],
                    batch_size=self._config.batch_size,
                ):
                    statements.append((sql, args, False))

            for existing_id, new_ids, new_sources in plan.existing_updates:
                statements.append(
                    (
                        "UPDATE earthquakes SET ids = ?, sources = ? WHERE id = ?",
                        [new_ids, new_sources, existing_id],
                        False,
                    )
                )

            for owner_idx in sorted(dom_rows_by_owner):
                for sql, args in _build_upsert_statements(
                    table="dom_events",
                    columns=_DOM_EVENT_COLUMNS,
                    conflict_columns=("feed_id", "title", "time_text"),
                    rows=dom_rows_by_owner[owner_idx],
                    batch_size=self._config.batch_size,
                    where_changed_columns=("callout", "aside", "is_significant"),
                ):
                    statements.append((sql, args, False))

            for chunk in _chunk_transactional_statements(
                statements, self._config.max_statements_per_request
            ):
                transactional_batch = [("BEGIN IMMEDIATE", []), *chunk, ("COMMIT", [])]
                _, write_usage = self._execute_pipeline_with_usage(transactional_batch)
                usage += write_usage
        finally:
            self._last_usage = usage

        logger.info(
            "Turso save complete (feeds=%s, earthquakes_written=%d, "
            "dom_events_written=%d, rows_read=%d, rows_written=%d)",
            ",".join(res.feed_id for res in results),
            sum(eq_written_counts),
            sum(dom_written_counts),
            usage.rows_read,
            usage.rows_written,
        )

        return tuple(
            TursoSaveSummary(
                feed_id=res.feed_id,
                earthquakes_written=eq_written_counts[idx],
                dom_events_written=dom_written_counts[idx],
            )
            for idx, res in enumerate(results)
        )

    def _fetch_existing_dom_events(
        self,
        keys: Sequence[tuple[str, str, str]],
    ) -> tuple[dict[tuple[str, str, str], tuple[str, str, int]], TursoUsageStats]:
        """Query existing DOM event mutable fields matching the incoming primary keys."""
        if not keys:
            return {}, TursoUsageStats()

        max_keys_per_stmt = max(1, _SQLITE_SAFE_BIND_PARAMS // _DOM_EVENT_KEY_COLUMNS)
        select_queries: list[tuple[str, list[Any]]] = []
        for key_chunk in _chunked(keys, max_keys_per_stmt):
            values_clause = ", ".join("(?, ?, ?)" for _ in key_chunk)
            args = [value for key in key_chunk for value in key]
            select_queries.append(
                (
                    "SELECT feed_id, title, time_text, callout, aside, is_significant "
                    f"FROM dom_events WHERE (feed_id, title, time_text) IN (VALUES {values_clause})",
                    args,
                )
            )

        existing: dict[tuple[str, str, str], tuple[str, str, int]] = {}
        usage = TursoUsageStats()
        for query_chunk in _chunked(select_queries, self._config.max_statements_per_request):
            results, chunk_usage = self._execute_pipeline_with_usage(query_chunk)
            usage += chunk_usage
            for item in results:
                for row in _extract_hrana_rows(item):
                    if len(row) != 6:
                        continue
                    key = (str(row[0]), str(row[1]), str(row[2]))
                    existing[key] = (str(row[3]), str(row[4]), 1 if row[5] else 0)
        return existing, usage

    def _fetch_candidate_earthquakes(
        self,
        records: Sequence[EarthquakeRecord],
    ) -> tuple[tuple[EarthquakeRecord, ...], TursoUsageStats]:
        """Query existing earthquakes overlapping incoming IDs or time windows."""
        if not records:
            return (), TursoUsageStats()

        col_list = ", ".join(_EARTHQUAKE_RECORD_COLUMNS)
        select_queries: list[tuple[str, list[Any]]] = []

        windows = _build_time_windows(records, CROSS_SOURCE_TIME_WINDOW_MS)
        max_windows_per_stmt = min(
            _SQLITE_SAFE_OR_CLAUSES,
            max(1, _SQLITE_SAFE_BIND_PARAMS // 2),
        )
        for window_chunk in _chunked(windows, max_windows_per_stmt):
            clauses = " OR ".join("(time_ms BETWEEN ? AND ?)" for _ in window_chunk)
            args = [bound for start, end in window_chunk for bound in (start, end)]
            select_queries.append((f"SELECT {col_list} FROM earthquakes WHERE {clauses}", args))

        all_ids = list(dict.fromkeys(rec.id for rec in records if rec.id))
        for id_chunk in _chunked(all_ids, _SQLITE_SAFE_BIND_PARAMS):
            placeholders = ", ".join("?" for _ in id_chunk)
            select_queries.append(
                (f"SELECT {col_list} FROM earthquakes WHERE id IN ({placeholders})", list(id_chunk))
            )

        if not select_queries:
            return (), TursoUsageStats()

        seen_ids: set[str] = set()
        candidates: list[EarthquakeRecord] = []
        usage = TursoUsageStats()
        for query_chunk in _chunked(select_queries, self._config.max_statements_per_request):
            results, chunk_usage = self._execute_pipeline_with_usage(query_chunk)
            usage += chunk_usage
            for item in results:
                for row in _extract_hrana_rows(item):
                    if len(row) != len(_EARTHQUAKE_RECORD_COLUMNS):
                        continue
                    record = EarthquakeRecord(*row)
                    if record.id not in seen_ids:
                        seen_ids.add(record.id)
                        candidates.append(record)
        return tuple(candidates), usage

    @contextmanager
    def _borrow_session(self) -> Iterator[requests.Session]:
        if self._external_session is not None:
            yield self._external_session
            return
        with requests.Session() as session:
            yield session

    def _execute_pipeline(
        self,
        statements: Sequence[tuple[str, Sequence[Any]]],
    ) -> list[dict[str, Any]]:
        results, _ = self._execute_pipeline_with_usage(statements)
        return results

    def _execute_pipeline_with_usage(
        self,
        statements: Sequence[tuple[str, Sequence[Any]]],
    ) -> tuple[list[dict[str, Any]], TursoUsageStats]:
        if not statements:
            return [], TursoUsageStats()

        requests_payload: list[dict[str, Any]] = [
            {
                "type": "execute",
                "stmt": {
                    "sql": sql,
                    "args": [encode_hrana_arg(arg) for arg in args],
                },
            }
            for sql, args in statements
        ]
        requests_payload.append({"type": "close"})

        headers = {"Content-Type": "application/json"}
        if self._auth_token is not None:
            headers["Authorization"] = f"Bearer {self._auth_token}"

        try:
            with self._borrow_session() as session:
                response = session.post(
                    self._pipeline_url,
                    json={"requests": requests_payload},
                    headers=headers,
                    timeout=self._config.timeout_s,
                )
        except requests.RequestException as exc:
            raise TursoError(f"Turso HTTP request failed: {exc}") from exc

        if response.status_code >= 400:
            hint = ""
            if response.status_code in (401, 403) and self._auth_token is None:
                hint = " (check that TURSO_AUTH_TOKEN / --turso-auth-token is set)"
            body_preview = response.text.strip()[:300]
            raise TursoError(
                f"Turso HTTP {response.status_code}{hint}: {body_preview}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise TursoError("Turso returned a non-JSON response.") from exc

        results = payload.get("results")
        if not isinstance(results, list):
            raise TursoError("Turso response is missing 'results'.")

        for idx, item in enumerate(results):
            if not isinstance(item, dict):
                raise TursoError(f"Unexpected Turso pipeline result entry at index {idx}.")
            if item.get("type") == "error":
                err = item.get("error") or {}
                message = err.get("message") or "Unknown SQL error"
                code = err.get("code")
                detail = f"[{code}] {message}" if code else message
                raise TursoError(f"Turso SQL execution error at step {idx}: {detail}")

        stmt_results = results[: len(statements)]
        usage = _extract_hrana_usage(stmt_results)
        logger.debug(
            "Turso pipeline executed (statements=%d, rows_read=%d, rows_written=%d)",
            len(stmt_results),
            usage.rows_read,
            usage.rows_written,
        )
        return stmt_results, usage
