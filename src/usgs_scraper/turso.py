"""Turso (turso.tech / libSQL) HTTP pipeline persistence for USGS earthquake data."""
from __future__ import annotations

import json
import math
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Sequence
from urllib.parse import urlsplit, urlunsplit

import requests

from .models import DomEventSummary, EarthquakeRecord, ScrapeResult

_SQLITE_SAFE_BIND_PARAMS = 900
_DEFAULT_BATCH_SIZE = 25
_DEFAULT_MAX_STATEMENTS_PER_REQUEST = 20
_DEFAULT_TIMEOUT_S = 30.0

_SCHEME_MAP: dict[str, str] = {
    "libsql": "https",
    "https": "https",
    "http": "http",
    "wss": "https",
    "ws": "http",
}

_SCHEMA_STATEMENTS: tuple[str, ...] = (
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
        selected_detail_json TEXT
    )
    """.strip(),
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
    "CREATE INDEX IF NOT EXISTS idx_earthquakes_time_ms ON earthquakes (time_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_earthquakes_magnitude ON earthquakes (magnitude DESC)",
    "CREATE INDEX IF NOT EXISTS idx_earthquakes_feed_id ON earthquakes (feed_id)",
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
)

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
    """Connection and batching configuration for Turso HTTP persistence."""

    url: str
    auth_token: str | None = None
    timeout_s: float = _DEFAULT_TIMEOUT_S
    batch_size: int = _DEFAULT_BATCH_SIZE
    max_statements_per_request: int = _DEFAULT_MAX_STATEMENTS_PER_REQUEST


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
    return (
        f"INSERT INTO {table} ({col_list}) VALUES {values_clause} "
        f"ON CONFLICT({conflict_list}) DO UPDATE SET {update_assignments}"
    )


def _feed_row(result: ScrapeResult) -> tuple[Any, ...]:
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
        len(result.earthquakes),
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


def _chunked(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _build_upsert_statements(
    *,
    table: str,
    columns: tuple[str, ...],
    conflict_columns: tuple[str, ...],
    rows: Sequence[tuple[Any, ...]],
    batch_size: int,
) -> list[tuple[str, list[Any]]]:
    if not rows:
        return []
    safe_batch = max(1, min(batch_size, _SQLITE_SAFE_BIND_PARAMS // len(columns)))
    statements: list[tuple[str, list[Any]]] = []
    for chunk in _chunked(rows, safe_batch):
        sql = _build_upsert_sql(table, columns, conflict_columns, len(chunk))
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

        self._config = config
        self._pipeline_url = normalize_turso_pipeline_url(config.url)
        self._auth_token = (config.auth_token or "").strip() or None
        self._external_session = session

    @property
    def pipeline_url(self) -> str:
        """Resolved Turso Hrana v2 HTTP pipeline endpoint URL."""
        return self._pipeline_url

    def ensure_schema(self) -> None:
        """Create required tables and indexes if they do not already exist."""
        statements = [(sql, []) for sql in _SCHEMA_STATEMENTS]
        self._execute_pipeline(statements)

    def save_result(self, result: ScrapeResult) -> TursoSaveSummary:
        """Ensure schema and upsert feed metadata, earthquakes, and DOM events."""
        return self.save_results([result])[0]

    def save_results(self, results: Sequence[ScrapeResult]) -> tuple[TursoSaveSummary, ...]:
        """Ensure schema and upsert multiple ScrapeResult payloads into Turso."""
        if not results:
            return ()

        self.ensure_schema()

        statements: list[tuple[str, list[Any]]] = []
        summaries: list[TursoSaveSummary] = []
        for result in results:
            res_statements, summary = self._build_result_statements(result)
            statements.extend(res_statements)
            summaries.append(summary)

        for chunk in _chunked(statements, self._config.max_statements_per_request):
            transactional_batch = [("BEGIN IMMEDIATE", []), *chunk, ("COMMIT", [])]
            self._execute_pipeline(transactional_batch)

        return tuple(summaries)

    def _build_result_statements(
        self,
        result: ScrapeResult,
    ) -> tuple[list[tuple[str, list[Any]]], TursoSaveSummary]:
        statements: list[tuple[str, list[Any]]] = []
        statements.extend(
            _build_upsert_statements(
                table="scrape_feeds",
                columns=_FEED_COLUMNS,
                conflict_columns=("feed_id",),
                rows=[_feed_row(result)],
                batch_size=1,
            )
        )

        earthquake_rows = [
            _earthquake_row(
                record,
                feed_id=result.feed_id,
                scraped_at_iso=result.scraped_at_iso,
            )
            for record in result.earthquakes
        ]
        statements.extend(
            _build_upsert_statements(
                table="earthquakes",
                columns=_EARTHQUAKE_COLUMNS,
                conflict_columns=("id",),
                rows=earthquake_rows,
                batch_size=self._config.batch_size,
            )
        )

        dom_rows = [
            _dom_event_row(
                item,
                feed_id=result.feed_id,
                scraped_at_iso=result.scraped_at_iso,
            )
            for item in result.dom_events
        ]
        statements.extend(
            _build_upsert_statements(
                table="dom_events",
                columns=_DOM_EVENT_COLUMNS,
                conflict_columns=("feed_id", "title", "time_text"),
                rows=dom_rows,
                batch_size=self._config.batch_size,
            )
        )

        summary = TursoSaveSummary(
            feed_id=result.feed_id,
            earthquakes_written=len(earthquake_rows),
            dom_events_written=len(dom_rows),
        )
        return statements, summary

    @contextmanager
    def _borrow_session(self) -> Iterator[requests.Session]:
        if self._external_session is not None:
            yield self._external_session
            return
        with requests.Session() as session:
            yield session

    def _execute_pipeline(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> None:
        if not statements:
            return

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
