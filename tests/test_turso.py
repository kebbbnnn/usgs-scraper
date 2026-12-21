"""Unit tests for Turso HTTP pipeline persistence and duplicate overwriting."""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from usgs_scraper.models import (
    DomEventSummary,
    EarthquakeRecord,
    FeedMetadata,
    ScrapeResult,
)
from usgs_scraper.turso import (
    TursoConfig,
    TursoError,
    TursoStore,
    TursoUsageStats,
    encode_hrana_arg,
    normalize_turso_pipeline_url,
)


def _decode_hrana_arg(arg: dict[str, Any]) -> Any:
    arg_type = arg["type"]
    if arg_type == "null":
        return None
    if arg_type == "integer":
        return int(arg["value"])
    if arg_type == "float":
        return float(arg["value"])
    if arg_type == "text":
        return str(arg["value"])
    raise ValueError(f"Unexpected Hrana arg type: {arg_type}")


class _LocalHranaServer:
    """Minimal local /v2/pipeline HTTP server backed by an in-memory SQLite DB."""

    def __init__(
        self,
        *,
        required_token: str | None = None,
        fail_status: int | None = None,
        include_usage: bool = True,
        fail_on_sql_substring: str | None = None,
    ) -> None:
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100)
        self.lock = threading.Lock()
        self.required_token = required_token
        self.fail_status = fail_status
        self.include_usage = include_usage
        self.fail_on_sql_substring = fail_on_sql_substring
        self.requests_seen: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/v2/pipeline":
                    self.send_response(404)
                    self.end_headers()
                    return

                auth = self.headers.get("Authorization")
                parent.auth_headers.append(auth)

                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"

                if parent.fail_status is not None:
                    msg = b"Unauthorized"
                    self.send_response(parent.fail_status)
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                    return

                if parent.required_token and auth != f"Bearer {parent.required_token}":
                    msg = b"Unauthorized"
                    self.send_response(401)
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                    return

                body = json.loads(raw_body.decode("utf-8"))
                parent.requests_seen.append(body)

                results: list[dict[str, Any]] = []
                with parent.lock:
                    for req in body.get("requests", []):
                        req_type = req.get("type")
                        if req_type == "close":
                            results.append({"type": "ok", "response": {"type": "close"}})
                            continue
                        if req_type == "execute":
                            stmt = req["stmt"]
                            sql = stmt["sql"]
                            args = [_decode_hrana_arg(a) for a in stmt.get("args", [])]
                            try:
                                if (
                                    parent.fail_on_sql_substring
                                    and parent.fail_on_sql_substring in sql
                                ):
                                    raise sqlite3.OperationalError("simulated failure")
                                changes_before = parent.conn.total_changes
                                cursor = parent.conn.execute(sql, args)
                                if cursor.description:
                                    cols = [{"name": col[0]} for col in cursor.description]
                                    fetched_rows = cursor.fetchall()
                                    rows = [
                                        [encode_hrana_arg(cell) for cell in row]
                                        for row in fetched_rows
                                    ]
                                    rows_read = len(fetched_rows)
                                else:
                                    cols = []
                                    rows = []
                                    rows_read = 0
                                rows_written = parent.conn.total_changes - changes_before
                                result_payload: dict[str, Any] = {"cols": cols, "rows": rows}
                                if parent.include_usage:
                                    result_payload["rows_read"] = rows_read
                                    result_payload["rows_written"] = rows_written
                                results.append(
                                    {
                                        "type": "ok",
                                        "response": {
                                            "type": "execute",
                                            "result": result_payload,
                                        },
                                    }
                                )
                            except sqlite3.Error as exc:
                                results.append(
                                    {
                                        "type": "error",
                                        "error": {"message": str(exc), "code": "SQLITE_ERROR"},
                                    }
                                )

                payload = json.dumps({"results": results}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> _LocalHranaServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self.conn.close()


def _make_record(
    event_id: str,
    *,
    magnitude: float = 3.5,
    place: str = "10 km N of Sample",
    status: str = "automatic",
    time_ms: int = 1700000000000,
    updated_ms: int | None = 1700000000000,
    latitude: float = 37.25,
    longitude: float = -120.5,
    depth_km: float = 10.0,
    net: str = "us",
    ids: str | None = None,
    sources: str | None = None,
) -> EarthquakeRecord:
    return EarthquakeRecord(
        id=event_id,
        title=f"M {magnitude} - {place}",
        place=place,
        magnitude=magnitude,
        mag_type="ml",
        time_ms=time_ms,
        time_iso="2023-11-14T22:13:20+00:00",
        updated_ms=updated_ms,
        updated_iso="2023-11-14T22:13:20+00:00" if updated_ms is not None else None,
        longitude=longitude,
        latitude=latitude,
        depth_km=depth_km,
        url=f"https://earthquake.usgs.gov/earthquakes/eventpage/{event_id}",
        detail_url=f"https://earthquake.usgs.gov/earthquakes/feed/v1.0/detail/{event_id}.geojson",
        status=status,
        tsunami=0,
        significance=200,
        felt=None,
        cdi=None,
        mmi=None,
        alert=None,
        net=net,
        code=event_id,
        ids=ids if ids is not None else f",{event_id},",
        sources=sources if sources is not None else f",{net},",
        types=",origin,",
        nst=20,
        dmin=0.5,
        rms=0.3,
        gap=55.0,
        event_type="earthquake",
    )


def _make_result(
    *,
    feed_id: str = "2.5_day",
    scraped_at_iso: str = "2026-12-11T10:00:00+00:00",
    earthquakes: tuple[EarthquakeRecord, ...] = (),
    dom_events: tuple[DomEventSummary, ...] = (),
    selected_detail: dict[str, Any] | None = None,
) -> ScrapeResult:
    return ScrapeResult(
        source_url="https://earthquake.usgs.gov/earthquakes/map/",
        scraped_at_iso=scraped_at_iso,
        seed=42,
        feed_id=feed_id,
        feed_url=f"https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/{feed_id}.geojson",
        metadata=FeedMetadata(
            title="USGS Earthquakes",
            url=f"https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/{feed_id}.geojson",
            api="2.8.2",
            status=200,
            count=len(earthquakes),
            generated_ms=1700000200000,
            generated_iso="2023-11-14T22:16:40+00:00",
            bbox=(-150.0, -20.0, 1.0, 150.0, 60.0, 300.0),
        ),
        earthquakes=earthquakes,
        dom_events=dom_events,
        selected_detail=selected_detail,
    )


def test_normalize_turso_pipeline_url_supports_turso_schemes() -> None:
    assert normalize_turso_pipeline_url("libsql://quakes-org.turso.io") == (
        "https://quakes-org.turso.io/v2/pipeline"
    )
    assert normalize_turso_pipeline_url("https://quakes-org.turso.io/") == (
        "https://quakes-org.turso.io/v2/pipeline"
    )
    assert normalize_turso_pipeline_url("http://127.0.0.1:8080") == (
        "http://127.0.0.1:8080/v2/pipeline"
    )
    assert normalize_turso_pipeline_url("https://quakes-org.turso.io/v2/pipeline") == (
        "https://quakes-org.turso.io/v2/pipeline"
    )


def test_normalize_turso_pipeline_url_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        normalize_turso_pipeline_url("   ")
    with pytest.raises(ValueError, match="Unsupported Turso database URL"):
        normalize_turso_pipeline_url("ftp://example.com/db")


def test_encode_hrana_arg_encodes_supported_types() -> None:
    assert encode_hrana_arg(None) == {"type": "null"}
    assert encode_hrana_arg(True) == {"type": "integer", "value": "1"}
    assert encode_hrana_arg(False) == {"type": "integer", "value": "0"}
    assert encode_hrana_arg(42) == {"type": "integer", "value": "42"}
    assert encode_hrana_arg(4.25) == {"type": "float", "value": 4.25}
    assert encode_hrana_arg(math.nan) == {"type": "null"}
    assert encode_hrana_arg("us7000") == {"type": "text", "value": "us7000"}

    with pytest.raises(TypeError, match="Unsupported SQL parameter type"):
        encode_hrana_arg(["bad"])


def test_turso_store_inserts_and_overwrites_duplicates() -> None:
    with _LocalHranaServer(required_token="secret-token") as server:
        store = TursoStore(TursoConfig(url=server.url, auth_token="secret-token"))

        first_run = _make_result(
            scraped_at_iso="2026-12-11T10:00:00+00:00",
            earthquakes=(
                _make_record("eq1", magnitude=3.2, status="automatic", updated_ms=100),
                _make_record("eq2", magnitude=4.1, status="automatic", updated_ms=100),
            ),
            dom_events=(
                DomEventSummary(
                    callout="3.2",
                    title="10 km N of Sample",
                    time_text="2026-12-11 09:50:00 (UTC)",
                    aside="10.0 km",
                    is_significant=False,
                ),
            ),
            selected_detail={"heading": "M 4.1", "event_page_path": "/earthquakes/eventpage/eq2", "rows": []},
        )
        summary1 = store.save_result(first_run)
        assert summary1.earthquakes_written == 2
        assert summary1.dom_events_written == 1

        # Second run contains duplicate eq2 with revised values + brand new eq3.
        second_run = _make_result(
            scraped_at_iso="2026-12-11T11:00:00+00:00",
            earthquakes=(
                _make_record("eq2", magnitude=4.7, status="reviewed", updated_ms=200),
                _make_record("eq3", magnitude=2.9, status="automatic", updated_ms=200),
            ),
            dom_events=(
                DomEventSummary(
                    callout="4.7",
                    title="10 km N of Sample",
                    time_text="2026-12-11 09:50:00 (UTC)",
                    aside="12.5 km",
                    is_significant=True,
                ),
            ),
            selected_detail={"heading": "M 4.7", "event_page_path": "/earthquakes/eventpage/eq2", "rows": ["reviewed"]},
        )
        summary2 = store.save_result(second_run)
        assert summary2.earthquakes_written == 2
        assert summary2.dom_events_written == 1

        rows = server.conn.execute(
            "SELECT id, magnitude, status, updated_ms, scraped_at_iso FROM earthquakes ORDER BY id"
        ).fetchall()
        assert rows == [
            ("eq1", 3.2, "automatic", 100, "2026-12-11T10:00:00+00:00"),
            ("eq2", 4.7, "reviewed", 200, "2026-12-11T11:00:00+00:00"),
            ("eq3", 2.9, "automatic", 200, "2026-12-11T11:00:00+00:00"),
        ]

        dom_rows = server.conn.execute(
            "SELECT callout, aside, is_significant, scraped_at_iso FROM dom_events"
        ).fetchall()
        assert dom_rows == [("4.7", "12.5 km", 1, "2026-12-11T11:00:00+00:00")]

        feed_rows = server.conn.execute(
            "SELECT feed_id, scraped_at_iso, selected_detail_json FROM scrape_feeds"
        ).fetchall()
        assert len(feed_rows) == 1
        assert feed_rows[0][0] == "2.5_day"
        assert feed_rows[0][1] == "2026-12-11T11:00:00+00:00"
        assert json.loads(feed_rows[0][2])["heading"] == "M 4.7"
        assert all(header == "Bearer secret-token" for header in server.auth_headers)


def test_turso_store_chunks_large_batches_and_handles_empty_records() -> None:
    with _LocalHranaServer() as server:
        store = TursoStore(
            TursoConfig(
                url=server.url,
                batch_size=5,
                max_statements_per_request=2,
            )
        )

        # Empty earthquakes/dom_events still persists feed metadata cleanly.
        store.save_result(_make_result(feed_id="significant_month"))
        assert server.conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone()[0] == 0
        assert server.conn.execute("SELECT COUNT(*) FROM scrape_feeds").fetchone()[0] == 1

        records = tuple(
            _make_record(
                f"eq-{i:03d}",
                time_ms=1700000000000 + i * 300_000,
                latitude=37.25 + i * 0.5,
            )
            for i in range(23)
        )
        store.save_result(_make_result(feed_id="all_week", earthquakes=records))
        assert server.conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone()[0] == 23
        assert server.conn.execute("SELECT COUNT(*) FROM scrape_feeds").fetchone()[0] == 2
        assert all(header is None for header in server.auth_headers)


def test_turso_store_raises_turso_error_on_http_and_sql_failures() -> None:
    with _LocalHranaServer(fail_status=401) as server:
        store = TursoStore(TursoConfig(url=server.url))
        with pytest.raises(TursoError, match="TURSO_AUTH_TOKEN"):
            store.save_result(_make_result())

    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        with pytest.raises(TursoError, match="Turso SQL execution error"):
            store._execute_pipeline([("SELECT * FROM nonexistent_table", [])])


def test_turso_store_persists_phivolcs_alongside_usgs() -> None:
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        usgs_result = _make_result(feed_id="2.5_day", earthquakes=(_make_record("us1"),))
        phivolcs_record = EarthquakeRecord(
            id="phivolcs_2026_1218_090829_B1",
            title="M 4.8 - Lubang",
            place="Lubang (Occidental Mindoro)",
            magnitude=4.8,
            mag_type=None,
            time_ms=1797584880000,
            time_iso="2026-12-18T09:08:00+00:00",
            updated_ms=None,
            updated_iso=None,
            longitude=120.14,
            latitude=13.97,
            depth_km=45.0,
            url="https://earthquake.phivolcs.dost.gov.ph/2026_Earthquake_Information/December/2026_1218_090829_B1.html",
            detail_url="https://earthquake.phivolcs.dost.gov.ph/2026_Earthquake_Information/December/2026_1218_090829_B1.html",
            status=None,
            tsunami=None,
            significance=None,
            felt=None,
            cdi=None,
            mmi=None,
            alert=None,
            net="phivolcs",
            code="2026_1218_090829_B1",
            ids=",phivolcs_2026_1218_090829_B1,",
            sources=",phivolcs,",
            types=",origin,bulletin,",
            nst=None,
            dmin=None,
            rms=None,
            gap=None,
            event_type="earthquake",
        )
        phivolcs_result = ScrapeResult(
            source="phivolcs",
            source_url="https://earthquake.phivolcs.dost.gov.ph/",
            scraped_at_iso="2026-12-18T09:20:00+00:00",
            seed=42,
            feed_id="phivolcs_latest",
            feed_url="https://earthquake.phivolcs.dost.gov.ph/",
            metadata=FeedMetadata(
                title="PHIVOLCS Latest Earthquake Information",
                url="https://earthquake.phivolcs.dost.gov.ph/",
                api="phivolcs-html",
                status=200,
                count=1,
                generated_ms=None,
                generated_iso=None,
                bbox=(120.14, 13.97, 45.0, 120.14, 13.97, 45.0),
            ),
            earthquakes=(phivolcs_record,),
            dom_events=(),
            selected_detail=None,
        )

        store.save_result(usgs_result)
        store.save_result(phivolcs_result)

        feeds = server.conn.execute(
            "SELECT feed_id FROM scrape_feeds ORDER BY feed_id"
        ).fetchall()
        assert feeds == [("2.5_day",), ("phivolcs_latest",)]

        nets = server.conn.execute(
            "SELECT id, net, feed_id FROM earthquakes ORDER BY id"
        ).fetchall()
        assert nets == [
            ("phivolcs_2026_1218_090829_B1", "phivolcs", "phivolcs_latest"),
            ("us1", "us", "2.5_day"),
        ]


def test_turso_store_save_results_batches_multiple_sources() -> None:
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        assert store.save_results(()) == ()

        usgs_result = _make_result(feed_id="2.5_day", earthquakes=(_make_record("us1"),))
        phivolcs_result = _make_result(
            feed_id="phivolcs_latest",
            earthquakes=(
                _make_record(
                    "phivolcs_1",
                    net="phivolcs",
                    time_ms=1797584880000,
                    latitude=13.97,
                    longitude=120.14,
                    updated_ms=None,
                ),
            ),
        )
        summaries = store.save_results((usgs_result, phivolcs_result))
        assert [s.feed_id for s in summaries] == ["2.5_day", "phivolcs_latest"]
        assert server.conn.execute("SELECT COUNT(*) FROM scrape_feeds").fetchone()[0] == 2
        assert server.conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone()[0] == 2


def test_turso_store_deduplicates_same_event_across_sources_in_one_batch() -> None:
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))

        usgs_eq = _make_record(
            "us6000ug9i",
            magnitude=4.6,
            place="2 km ESE of Tarragona, Philippines",
            time_ms=1796646151600,
            updated_ms=1796647000000,
            latitude=7.0431,
            longitude=126.4695,
            depth_km=146.96,
            net="us",
        )
        phivolcs_eq = _make_record(
            "phivolcs_2026_1207_122228_B3F",
            magnitude=4.5,
            place="028 km S 69° E of Tarragona (Davao Oriental)",
            time_ms=1796646120000,
            updated_ms=None,
            latitude=6.96,
            longitude=126.69,
            depth_km=142.0,
            net="phivolcs",
        )

        summaries = store.save_results(
            (
                _make_result(feed_id="4.5_week", earthquakes=(usgs_eq,)),
                _make_result(feed_id="phivolcs_latest", earthquakes=(phivolcs_eq,)),
            )
        )
        assert [s.earthquakes_written for s in summaries] == [1, 0]

        rows = server.conn.execute(
            "SELECT id, net, ids, sources FROM earthquakes"
        ).fetchall()
        assert rows == [
            (
                "us6000ug9i",
                "us",
                ",us6000ug9i,phivolcs_2026_1207_122228_B3F,",
                ",us,phivolcs,",
            )
        ]


def test_turso_store_deduplicates_across_separate_runs_in_both_orders() -> None:
    usgs_eq = _make_record(
        "us6000ufx6",
        magnitude=4.8,
        place="237 km SSE of Sarangani, Philippines",
        time_ms=1796475982298,
        updated_ms=1796476500000,
        latitude=3.4155,
        longitude=126.2691,
        depth_km=10.0,
        net="us",
    )
    phivolcs_eq = _make_record(
        "phivolcs_2026_1205_130628_B2",
        magnitude=4.9,
        place="247 km S 26° E of Balut Island",
        time_ms=1796475960000,
        updated_ms=None,
        latitude=3.41,
        longitude=126.41,
        depth_km=53.0,
        net="phivolcs",
    )

    # Order 1: PHIVOLCS saved first, USGS saved second -> PHIVOLCS row superseded by USGS.
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        store.save_result(_make_result(feed_id="phivolcs_latest", earthquakes=(phivolcs_eq,)))
        store.save_result(_make_result(feed_id="4.5_week", earthquakes=(usgs_eq,)))

        rows = server.conn.execute("SELECT id, ids, sources FROM earthquakes").fetchall()
        assert rows == [
            (
                "us6000ufx6",
                ",us6000ufx6,phivolcs_2026_1205_130628_B2,",
                ",us,phivolcs,",
            )
        ]

        # Subsequent USGS-only scrape must preserve merged cross-source provenance.
        store.save_result(_make_result(feed_id="4.5_week", earthquakes=(usgs_eq,)))
        rows_after = server.conn.execute("SELECT id, ids, sources FROM earthquakes").fetchall()
        assert rows_after == rows

    # Order 2: USGS saved first, PHIVOLCS saved second -> USGS kept, provenance updated.
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        store.save_result(_make_result(feed_id="4.5_week", earthquakes=(usgs_eq,)))
        summary = store.save_result(
            _make_result(feed_id="phivolcs_latest", earthquakes=(phivolcs_eq,))
        )
        assert summary.earthquakes_written == 0

        rows = server.conn.execute("SELECT id, ids, sources FROM earthquakes").fetchall()
        assert rows == [
            (
                "us6000ufx6",
                ",us6000ufx6,phivolcs_2026_1205_130628_B2,",
                ",us,phivolcs,",
            )
        ]


def test_turso_store_replaces_superseded_phivolcs_bulletin_revision() -> None:
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        b1 = _make_record(
            "phivolcs_2026_1218_090829_B1",
            magnitude=4.6,
            time_ms=1797584880000,
            updated_ms=None,
            latitude=13.97,
            longitude=120.14,
            net="phivolcs",
        )
        b2f = _make_record(
            "phivolcs_2026_1218_090829_B2F",
            magnitude=4.8,
            time_ms=1797584880000,
            updated_ms=None,
            latitude=13.98,
            longitude=120.15,
            net="phivolcs",
        )

        store.save_result(_make_result(feed_id="phivolcs_latest", earthquakes=(b1,)))
        store.save_result(_make_result(feed_id="phivolcs_latest", earthquakes=(b2f,)))

        rows = server.conn.execute("SELECT id, magnitude, ids FROM earthquakes").fetchall()
        assert rows == [
            (
                "phivolcs_2026_1218_090829_B2F",
                4.8,
                ",phivolcs_2026_1218_090829_B2F,phivolcs_2026_1218_090829_B1,",
            )
        ]


def test_turso_store_handles_many_disjoint_time_windows_under_expr_depth_limit() -> None:
    # Space records 2 hours apart (> 1h coalesce gap) to produce 250 distinct BETWEEN clauses.
    records = tuple(
        _make_record(
            f"us-win-{i:03d}",
            time_ms=1700000000000 + i * 7_200_000,
            latitude=10.0 + (i % 40) * 0.5,
            longitude=120.0 + (i // 40) * 0.5,
            net="us",
        )
        for i in range(250)
    )
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        summary = store.save_result(_make_result(feed_id="all_month", earthquakes=records))
        assert summary.earthquakes_written == 250
        assert server.conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone()[0] == 250

        # Subsequent PHIVOLCS match inside the 200th window still reconciles cleanly.
        target = records[200]
        phivolcs_dup = _make_record(
            "phivolcs_2023_1201_000000_B1",
            time_ms=(target.time_ms or 0) + 15_000,
            latitude=target.latitude or 0.0,
            longitude=target.longitude or 0.0,
            updated_ms=None,
            net="phivolcs",
        )
        dup_summary = store.save_result(
            _make_result(feed_id="phivolcs_latest", earthquakes=(phivolcs_dup,))
        )
        assert dup_summary.earthquakes_written == 0
        merged_ids = server.conn.execute(
            "SELECT ids FROM earthquakes WHERE id = ?",
            (target.id,),
        ).fetchone()[0]
        assert merged_ids == f",{target.id},phivolcs_2023_1201_000000_B1,"


def _executed_sqls(server: _LocalHranaServer, start_index: int = 0) -> list[str]:
    return [
        req["stmt"]["sql"]
        for body in server.requests_seen[start_index:]
        for req in body.get("requests", [])
        if req.get("type") == "execute"
    ]


def test_turso_store_skips_ddl_and_unchanged_writes_on_repeat_run() -> None:
    unchanged_eq = _make_record("eq-same", magnitude=4.2, status="reviewed", updated_ms=100)
    nan_eq = _make_record("eq-nan", magnitude=math.nan, status="automatic", updated_ms=100)
    dom_same = DomEventSummary(
        callout="4.2",
        title="Unchanged Event",
        time_text="2026-12-11 09:50:00 (UTC)",
        aside="10.0 km",
        is_significant=False,
    )
    dom_changed = DomEventSummary(
        callout="3.1",
        title="Changed Event",
        time_text="2026-12-11 09:55:00 (UTC)",
        aside="8.0 km",
        is_significant=False,
    )

    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))

        first = _make_result(
            scraped_at_iso="2026-12-11T10:00:00+00:00",
            earthquakes=(unchanged_eq, nan_eq),
            dom_events=(dom_same, dom_changed),
        )
        summary1 = store.save_result(first)
        assert summary1.earthquakes_written == 2
        assert summary1.dom_events_written == 2

        req_cursor = len(server.requests_seen)
        second = _make_result(
            scraped_at_iso="2026-12-11T10:05:00+00:00",
            earthquakes=(unchanged_eq, nan_eq),
            dom_events=(
                dom_same,
                DomEventSummary(
                    callout="3.5",
                    title="Changed Event",
                    time_text="2026-12-11 09:55:00 (UTC)",
                    aside="8.0 km",
                    is_significant=True,
                ),
            ),
        )
        summary2 = store.save_result(second)
        assert summary2.earthquakes_written == 0
        assert summary2.dom_events_written == 1

        sqls = _executed_sqls(server, req_cursor)
        assert not any(sql.startswith("CREATE ") for sql in sqls)
        assert not any("INSERT INTO earthquakes" in sql for sql in sqls)
        dom_insert_sqls = [sql for sql in sqls if "INSERT INTO dom_events" in sql]
        assert len(dom_insert_sqls) == 1
        assert dom_insert_sqls[0].count("VALUES (") == 1

        eq_timestamps = server.conn.execute(
            "SELECT id, scraped_at_iso FROM earthquakes ORDER BY id"
        ).fetchall()
        assert eq_timestamps == [
            ("eq-nan", "2026-12-11T10:00:00+00:00"),
            ("eq-same", "2026-12-11T10:00:00+00:00"),
        ]

        dom_rows = server.conn.execute(
            "SELECT title, callout, is_significant, scraped_at_iso FROM dom_events ORDER BY title"
        ).fetchall()
        assert dom_rows == [
            ("Changed Event", "3.5", 1, "2026-12-11T10:05:00+00:00"),
            ("Unchanged Event", "4.2", 0, "2026-12-11T10:00:00+00:00"),
        ]

        req_cursor = len(server.requests_seen)
        summary3 = store.save_result(
            _make_result(
                scraped_at_iso="2026-12-11T10:10:00+00:00",
                earthquakes=(unchanged_eq, nan_eq),
                dom_events=(
                    dom_same,
                    DomEventSummary(
                        callout="3.5",
                        title="Changed Event",
                        time_text="2026-12-11 09:55:00 (UTC)",
                        aside="8.0 km",
                        is_significant=True,
                    ),
                ),
            )
        )
        assert summary3.earthquakes_written == 0
        assert summary3.dom_events_written == 0
        sqls3 = _executed_sqls(server, req_cursor)
        assert not any("INSERT INTO earthquakes" in sql for sql in sqls3)
        assert not any("INSERT INTO dom_events" in sql for sql in sqls3)
        assert not any("FROM earthquakes" in sql for sql in sqls3)
        assert not any("FROM dom_events" in sql for sql in sqls3)
        assert store.last_usage.rows_written == 0


def test_turso_store_deduplicates_dom_event_pk_collisions_without_ping_pong() -> None:
    dom_v1 = DomEventSummary(
        callout="2.1",
        title="Manila",
        time_text="18 December 2026 - 05:08 PM",
        aside="10 km",
        is_significant=False,
    )
    dom_v2 = DomEventSummary(
        callout="2.4",
        title="Manila",
        time_text="18 December 2026 - 05:08 PM",
        aside="12 km",
        is_significant=False,
    )
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        summary1 = store.save_result(
            _make_result(
                feed_id="phivolcs_latest",
                scraped_at_iso="2026-12-18T10:00:00+00:00",
                dom_events=(dom_v1, dom_v2),
            )
        )
        assert summary1.dom_events_written == 1
        assert store.last_usage.rows_written == 2
        assert server.conn.execute("SELECT callout, aside FROM dom_events").fetchall() == [
            ("2.4", "12 km")
        ]

        req_cursor = len(server.requests_seen)
        summary2 = store.save_result(
            _make_result(
                feed_id="phivolcs_latest",
                scraped_at_iso="2026-12-18T10:05:00+00:00",
                dom_events=(dom_v1, dom_v2),
            )
        )
        assert summary2.dom_events_written == 0
        assert store.last_usage.rows_written == 0
        assert not any("INSERT INTO dom_events" in sql for sql in _executed_sqls(server, req_cursor))


def test_turso_store_reports_hrana_usage_and_logs_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="usgs_scraper.turso")
    dom_item = DomEventSummary(
        callout="4.1",
        title="Sample DOM",
        time_text="2026-12-11 09:50:00 (UTC)",
        aside="9 km",
        is_significant=False,
    )
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        store.save_result(
            _make_result(earthquakes=(_make_record("eq1"),), dom_events=(dom_item,))
        )
        assert store.last_usage == TursoUsageStats(rows_read=0, rows_written=3)
        assert "rows_read=0, rows_written=3" in caplog.text

        caplog.clear()
        store.save_result(
            _make_result(
                scraped_at_iso="2026-12-11T10:05:00+00:00",
                earthquakes=(_make_record("eq1"),),
                dom_events=(dom_item,),
            )
        )
        # 5 sqlite_master rows + 17 scrape_feeds PRAGMA columns + 1 scrape_feeds lookup hit.
        assert store.last_usage == TursoUsageStats(rows_read=23, rows_written=0)
        assert "Turso save skipped" in caplog.text
        assert "rows_read=23, rows_written=0" in caplog.text

    with _LocalHranaServer(include_usage=False) as server:
        store = TursoStore(TursoConfig(url=server.url))
        store.save_result(_make_result(earthquakes=(_make_record("eq1"),)))
        assert store.last_usage == TursoUsageStats(rows_read=0, rows_written=0)


def test_turso_store_tracks_partial_usage_when_later_batch_fails() -> None:
    dom_item = DomEventSummary(
        callout="3.8",
        title="Existing DOM",
        time_text="2026-12-11 09:50:00 (UTC)",
        aside="7 km",
        is_significant=False,
    )
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        store.save_result(_make_result(dom_events=(dom_item,)))

        server.fail_on_sql_substring = "INSERT INTO scrape_feeds"
        with pytest.raises(TursoError, match="simulated failure"):
            store.save_result(
                _make_result(
                    scraped_at_iso="2026-12-11T10:05:00+00:00",
                    dom_events=(replace(dom_item, callout="4.0"),),
                )
            )
        # 5 sqlite_master + 17 PRAGMA + 1 scrape_feeds + 1 dom_event row before failure.
        assert store.last_usage == TursoUsageStats(rows_read=24, rows_written=0)


def test_turso_store_creates_only_missing_schema_objects() -> None:
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url))
        store.ensure_schema()

        server.conn.execute("DROP INDEX idx_earthquakes_magnitude")
        req_cursor = len(server.requests_seen)

        store.ensure_schema()
        sqls = _executed_sqls(server, req_cursor)
        create_sqls = [sql for sql in sqls if sql.startswith("CREATE ")]
        assert create_sqls == [
            "CREATE INDEX IF NOT EXISTS idx_earthquakes_magnitude ON earthquakes (magnitude DESC)"
        ]


def test_turso_store_migrates_legacy_schema_and_drops_feed_id_index() -> None:
    with _LocalHranaServer() as server:
        server.conn.execute(
            """
            CREATE TABLE scrape_feeds (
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
            """
        )
        server.conn.execute(
            "CREATE TABLE earthquakes (id TEXT PRIMARY KEY, time_ms INTEGER, magnitude REAL, feed_id TEXT)"
        )
        server.conn.execute(
            "CREATE INDEX idx_earthquakes_time_ms ON earthquakes (time_ms DESC)"
        )
        server.conn.execute(
            "CREATE INDEX idx_earthquakes_magnitude ON earthquakes (magnitude DESC)"
        )
        server.conn.execute(
            "CREATE INDEX idx_earthquakes_feed_id ON earthquakes (feed_id)"
        )

        store = TursoStore(TursoConfig(url=server.url))
        store.ensure_schema()

        feed_cols = [
            row[1] for row in server.conn.execute("PRAGMA table_info(scrape_feeds)").fetchall()
        ]
        assert "content_hash" in feed_cols
        indexes = [
            row[0]
            for row in server.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        ]
        assert "idx_earthquakes_feed_id" not in indexes

        req_cursor = len(server.requests_seen)
        store.ensure_schema()
        sqls = _executed_sqls(server, req_cursor)
        assert not any(
            sql.startswith(("CREATE ", "ALTER ", "DROP ")) for sql in sqls
        )


def test_turso_store_persist_dom_events_false_skips_dom_table_and_queries() -> None:
    dom_v1 = DomEventSummary(
        callout="3.5",
        title="Sample",
        time_text="2026-12-11 09:50:00 (UTC+08:00)",
        aside="10 km",
        is_significant=False,
    )
    dom_v2 = replace(dom_v1, time_text="2026-12-11 01:50:00 (UTC)")
    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url, persist_dom_events=False))
        summary1 = store.save_result(
            _make_result(earthquakes=(_make_record("eq1"),), dom_events=(dom_v1,))
        )
        assert summary1.earthquakes_written == 1
        assert summary1.dom_events_written == 0
        tables = [
            row[0]
            for row in server.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        ]
        assert "dom_events" not in tables

        req_cursor = len(server.requests_seen)
        summary2 = store.save_result(
            _make_result(
                scraped_at_iso="2026-12-11T10:05:00+00:00",
                earthquakes=(_make_record("eq1"),),
                dom_events=(dom_v2,),
            )
        )
        assert summary2.earthquakes_written == 0
        assert summary2.dom_events_written == 0
        assert store.last_usage.rows_written == 0
        assert not any("dom_events" in sql for sql in _executed_sqls(server, req_cursor))


def test_turso_store_filters_records_and_ignores_volatile_fields() -> None:
    quarry = replace(_make_record("q1", magnitude=3.8), event_type="quarry blast")
    micro = _make_record("eq-micro", magnitude=1.8, updated_ms=100)
    kept = _make_record("eq-main", magnitude=3.8, updated_ms=100)
    kept_volatile_update = replace(kept, updated_ms=200, felt=15, rms=0.45, nst=44)
    kept_mag_update = replace(kept_volatile_update, magnitude=4.2)

    with _LocalHranaServer() as server:
        store = TursoStore(
            TursoConfig(
                url=server.url,
                persist_dom_events=False,
                ignore_volatile_fields=True,
                earthquakes_only=True,
                min_magnitude=3.0,
            )
        )
        summary1 = store.save_result(
            _make_result(earthquakes=(quarry, micro, kept))
        )
        assert summary1.earthquakes_written == 1
        assert server.conn.execute("SELECT id FROM earthquakes").fetchall() == [("eq-main",)]

        summary2 = store.save_result(
            _make_result(
                scraped_at_iso="2026-12-11T10:05:00+00:00",
                earthquakes=(quarry, micro, kept_volatile_update),
            )
        )
        assert summary2.earthquakes_written == 0
        assert store.last_usage.rows_written == 0

        summary3 = store.save_result(
            _make_result(
                scraped_at_iso="2026-12-11T10:10:00+00:00",
                earthquakes=(quarry, micro, kept_mag_update),
            )
        )
        assert summary3.earthquakes_written == 1
        assert server.conn.execute(
            "SELECT magnitude FROM earthquakes WHERE id = 'eq-main'"
        ).fetchone() == (4.2,)


def test_turso_store_short_circuits_per_feed_in_multi_source_batch() -> None:
    usgs = _make_record("us1", net="us", time_ms=1797584880000, latitude=10.0, longitude=120.0)
    ph1 = _make_record(
        "phivolcs_1",
        net="phivolcs",
        time_ms=1797589880000,
        latitude=14.0,
        longitude=121.0,
        updated_ms=None,
    )
    ph2 = _make_record(
        "phivolcs_2",
        net="phivolcs",
        time_ms=1797594880000,
        latitude=15.0,
        longitude=122.0,
        updated_ms=None,
    )

    with _LocalHranaServer() as server:
        store = TursoStore(TursoConfig(url=server.url, persist_dom_events=False))
        store.save_results(
            (
                _make_result(feed_id="2.5_day", earthquakes=(usgs,)),
                _make_result(feed_id="phivolcs_latest", earthquakes=(ph1,)),
            )
        )

        req_cursor = len(server.requests_seen)
        summaries = store.save_results(
            (
                _make_result(
                    feed_id="2.5_day",
                    scraped_at_iso="2026-12-11T10:05:00+00:00",
                    earthquakes=(usgs,),
                ),
                _make_result(
                    feed_id="phivolcs_latest",
                    scraped_at_iso="2026-12-11T10:05:00+00:00",
                    earthquakes=(ph1, ph2),
                ),
            )
        )
        assert [s.earthquakes_written for s in summaries] == [0, 1]
        insert_sqls = [
            sql
            for sql in _executed_sqls(server, req_cursor)
            if "INSERT INTO earthquakes" in sql
        ]
        assert len(insert_sqls) == 1
        assert insert_sqls[0].count("VALUES (") == 1
