"""Unit tests for CLI argument parsing, proxy configuration, and Turso options."""
from __future__ import annotations

import json
import pytest

from usgs_scraper import cli
from usgs_scraper.cli import _parse_proxy, _resolve_turso_config, build_parser
from usgs_scraper.models import (
    EarthquakeRecord,
    FeedMetadata,
    MultiScrapeResult,
    ScrapeResult,
)
from usgs_scraper.turso import TursoUsageStats


def test_parse_proxy_handles_none_and_plain_server() -> None:
    assert _parse_proxy(None) is None
    assert _parse_proxy("socks5://127.0.0.1:1080") == {"server": "socks5://127.0.0.1:1080"}


def test_parse_proxy_extracts_embedded_credentials() -> None:
    assert _parse_proxy("socks5://alice:s%40cret@gate.example.com:1080") == {
        "server": "socks5://gate.example.com:1080",
        "username": "alice",
        "password": "s@cret",
    }


def test_build_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.source == "usgs"
    assert args.feed == "2.5_day"
    assert args.format == "json"
    assert args.headed is False
    assert args.no_humanize is False
    assert args.no_dom is False
    assert args.no_detail is False
    assert args.turso_url is None
    assert args.turso_auth_token is None
    assert args.no_turso_dom is False
    assert args.turso_ignore_volatile_fields is False
    assert args.turso_earthquakes_only is False
    assert args.turso_min_magnitude is None


def test_cli_main_dispatches_phivolcs_source_and_validates_feeds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured_configs: list[cli.ScrapeConfig] = []

    class FakePhivolcsScraper:
        def __init__(self, config: cli.ScrapeConfig) -> None:
            captured_configs.append(config)

        def scrape(self) -> ScrapeResult:
            return ScrapeResult(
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
                    count=0,
                    generated_ms=None,
                    generated_iso=None,
                    bbox=None,
                ),
                earthquakes=(),
                dom_events=(),
                selected_detail=None,
            )

    monkeypatch.setattr(cli, "PhivolcsEarthquakeScraper", FakePhivolcsScraper)

    exit_code = cli.main(["--source", "phivolcs", "--no-detail"])
    assert exit_code == 0
    assert len(captured_configs) == 1
    assert captured_configs[0].source == "phivolcs"
    assert captured_configs[0].feed_id == "latest"
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "phivolcs"
    assert payload["feed_id"] == "phivolcs_latest"

    with pytest.raises(SystemExit):
        cli.main(["--source", "phivolcs", "--feed", "2.5_day"])

    with pytest.raises(SystemExit):
        cli.main(["--source", "usgs", "--feed", "latest"])


def test_cli_main_scrapes_multiple_sources_in_one_go_and_saves_to_turso(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured_batches: list[list[cli.ScrapeConfig]] = []
    saved_batches: list[tuple[cli.ScrapeResult, ...]] = []

    def _empty_result(source: str, feed_id: str) -> ScrapeResult:
        return ScrapeResult(
            source=source,
            source_url=f"https://example.com/{source}",
            scraped_at_iso="2026-12-18T09:45:00+00:00",
            seed=42,
            feed_id=feed_id,
            feed_url=f"https://example.com/{source}/{feed_id}",
            metadata=FeedMetadata(source, None, None, 200, 0, None, None, None),
            earthquakes=(),
            dom_events=(),
        )

    class FakeMultiScraper:
        def __init__(self, configs: list[cli.ScrapeConfig]) -> None:
            captured_batches.append(list(configs))

        def scrape(self) -> MultiScrapeResult:
            return MultiScrapeResult(
                sources=("usgs", "phivolcs"),
                scraped_at_iso="2026-12-18T09:45:05+00:00",
                seed=42,
                results=(
                    _empty_result("usgs", "4.5_week"),
                    _empty_result("phivolcs", "phivolcs_2026_11"),
                ),
            )

    class FakeStore:
        def __init__(self, config: cli.TursoConfig) -> None:
            self.config = config
            self.last_usage = TursoUsageStats(rows_read=14, rows_written=2)

        def save_results(self, results: tuple[ScrapeResult, ...]) -> tuple[object, ...]:
            saved_batches.append(tuple(results))
            return tuple(
                type(
                    "Summary",
                    (),
                    {
                        "feed_id": r.feed_id,
                        "earthquakes_written": len(r.earthquakes),
                        "dom_events_written": len(r.dom_events),
                    },
                )()
                for r in results
            )

    monkeypatch.setattr(cli, "MultiSourceScraper", FakeMultiScraper)
    monkeypatch.setattr(cli, "TursoStore", FakeStore)

    exit_code = cli.main(
        [
            "--source",
            "usgs",
            "--source",
            "phivolcs",
            "--feed",
            "usgs:4.5_week,phivolcs:2026-11",
            "--turso-url",
            "libsql://demo.turso.io",
            "--turso-auth-token",
            "tok",
        ]
    )
    assert exit_code == 0
    assert len(captured_batches) == 1
    assert [(c.source, c.feed_id) for c in captured_batches[0]] == [
        ("usgs", "4.5_week"),
        ("phivolcs", "2026-11"),
    ]
    assert len(saved_batches) == 1
    assert len(saved_batches[0]) == 2

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["sources"] == ["usgs", "phivolcs"]
    assert len(payload["feeds"]) == 2
    assert "feeds: 4.5_week, phivolcs_2026_11" in captured.err
    assert "0 DOM events" in captured.err
    assert "rows_read: 14, rows_written: 2" in captured.err

    with pytest.raises(SystemExit):
        cli.main(["--source", "all", "--feed", "2.5_day"])


def test_resolve_turso_config_reads_env_and_cli_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    assert _resolve_turso_config(None, None) is None

    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://env-db.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "env-token")
    from_env = _resolve_turso_config(None, None)
    assert from_env is not None
    assert from_env.url == "libsql://env-db.turso.io"
    assert from_env.auth_token == "env-token"

    overridden = _resolve_turso_config(
        "https://cli-db.turso.io",
        "cli-token",
        persist_dom_events=False,
        ignore_volatile_fields=True,
        earthquakes_only=True,
        min_magnitude=3.5,
    )
    assert overridden is not None
    assert overridden.url == "https://cli-db.turso.io"
    assert overridden.auth_token == "cli-token"
    assert overridden.persist_dom_events is False
    assert overridden.ignore_volatile_fields is True
    assert overridden.earthquakes_only is True
    assert overridden.min_magnitude == 3.5


def test_resolve_turso_config_rejects_token_without_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "orphan-token")
    with pytest.raises(ValueError, match="without --turso-url or TURSO_DATABASE_URL"):
        _resolve_turso_config(None, None)


def test_cli_main_saves_scraped_result_to_turso(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    saved_results: list[tuple[cli.TursoConfig, ScrapeResult]] = []

    sample_result = ScrapeResult(
        source_url="https://earthquake.usgs.gov/earthquakes/map/",
        scraped_at_iso="2026-12-11T12:00:00+00:00",
        seed=42,
        feed_id="2.5_day",
        feed_url="https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson",
        metadata=FeedMetadata(
            title="Test",
            url="https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson",
            api="2.8.2",
            status=200,
            count=1,
            generated_ms=1700000000000,
            generated_iso="2023-11-14T22:13:20+00:00",
            bbox=None,
        ),
        earthquakes=(
            EarthquakeRecord(
                id="us1",
                title="M 3.1 - Sample",
                place="Sample",
                magnitude=3.1,
                mag_type="ml",
                time_ms=1700000000000,
                time_iso="2023-11-14T22:13:20+00:00",
                updated_ms=1700000000000,
                updated_iso="2023-11-14T22:13:20+00:00",
                longitude=-120.0,
                latitude=37.0,
                depth_km=5.0,
                url=None,
                detail_url=None,
                status="automatic",
                tsunami=0,
                significance=100,
                felt=None,
                cdi=None,
                mmi=None,
                alert=None,
                net="us",
                code="1",
                ids=None,
                sources=None,
                types=None,
                nst=None,
                dmin=None,
                rms=None,
                gap=None,
                event_type="earthquake",
            ),
        ),
        dom_events=(),
        selected_detail=None,
    )

    class FakeScraper:
        def __init__(self, config: object) -> None:
            self.config = config

        def scrape(self) -> ScrapeResult:
            return sample_result

    class FakeStore:
        def __init__(self, config: cli.TursoConfig) -> None:
            self.config = config
            self.last_usage = TursoUsageStats(rows_read=9, rows_written=2)

        def save_result(self, result: ScrapeResult) -> object:
            saved_results.append((self.config, result))
            return type(
                "Summary",
                (),
                {
                    "feed_id": result.feed_id,
                    "earthquakes_written": len(result.earthquakes),
                    "dom_events_written": len(result.dom_events),
                },
            )()

    monkeypatch.setattr(cli, "UsgsEarthquakeScraper", FakeScraper)
    monkeypatch.setattr(cli, "TursoStore", FakeStore)

    exit_code = cli.main(
        [
            "--turso-url",
            "libsql://demo.turso.io",
            "--turso-auth-token",
            "tok",
            "--no-turso-dom",
            "--turso-ignore-volatile-fields",
            "--turso-earthquakes-only",
            "--turso-min-magnitude",
            "2.5",
        ]
    )
    assert exit_code == 0
    assert len(saved_results) == 1
    cfg, saved = saved_results[0]
    assert cfg.url == "libsql://demo.turso.io"
    assert cfg.auth_token == "tok"
    assert cfg.persist_dom_events is False
    assert cfg.ignore_volatile_fields is True
    assert cfg.earthquakes_only is True
    assert cfg.min_magnitude == 2.5
    assert saved is sample_result

    captured = capsys.readouterr()
    assert json.loads(captured.out)["count"] == 1
    assert "Saved 1 earthquakes and 0 DOM events to Turso" in captured.err
    assert "rows_read: 9, rows_written: 2" in captured.err
