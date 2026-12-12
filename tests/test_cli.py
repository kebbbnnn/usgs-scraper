"""Unit tests for CLI argument parsing, proxy configuration, and Turso options."""
from __future__ import annotations

import json
import pytest

from usgs_scraper import cli
from usgs_scraper.cli import _parse_proxy, _resolve_turso_config, build_parser
from usgs_scraper.models import EarthquakeRecord, FeedMetadata, ScrapeResult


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
    assert args.feed == "2.5_day"
    assert args.format == "json"
    assert args.headed is False
    assert args.no_humanize is False
    assert args.no_dom is False
    assert args.no_detail is False
    assert args.turso_url is None
    assert args.turso_auth_token is None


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

    overridden = _resolve_turso_config("https://cli-db.turso.io", "cli-token")
    assert overridden is not None
    assert overridden.url == "https://cli-db.turso.io"
    assert overridden.auth_token == "cli-token"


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
    saved_results: list[tuple[str, str | None, ScrapeResult]] = []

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

        def save_result(self, result: ScrapeResult) -> object:
            saved_results.append((self.config.url, self.config.auth_token, result))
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
        ["--turso-url", "libsql://demo.turso.io", "--turso-auth-token", "tok"]
    )
    assert exit_code == 0
    assert len(saved_results) == 1
    assert saved_results[0][0] == "libsql://demo.turso.io"
    assert saved_results[0][1] == "tok"
    assert saved_results[0][2] is sample_result

    captured = capsys.readouterr()
    assert json.loads(captured.out)["count"] == 1
    assert "Saved 1 earthquakes" in captured.err
