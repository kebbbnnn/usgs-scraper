"""End-to-end tests running invisible-playwright against live USGS and PHIVOLCS feeds."""
from __future__ import annotations

import pytest

from usgs_scraper.scraper import (
    MultiSourceScraper,
    PhivolcsEarthquakeScraper,
    ScrapeConfig,
    UsgsEarthquakeScraper,
)


@pytest.mark.e2e
def test_scrape_default_feed_live() -> None:
    scraper = UsgsEarthquakeScraper(
        ScrapeConfig(
            feed_id="2.5_day",
            headless=True,
            seed=42,
            timeout_ms=90_000,
        )
    )
    result = scraper.scrape()

    assert result.seed == 42
    assert result.feed_id == "2.5_day"
    assert result.metadata.status == 200
    assert len(result.earthquakes) > 0
    assert len(result.dom_events) == len(result.earthquakes)
    assert result.selected_detail is not None
    assert result.selected_detail["event_page_path"].startswith("/earthquakes/eventpage/")


@pytest.mark.e2e
def test_scrape_alternate_feed_live() -> None:
    scraper = UsgsEarthquakeScraper(
        ScrapeConfig(
            feed_id="4.5_week",
            headless=True,
            seed=42,
            include_dom=False,
            include_top_detail=False,
            timeout_ms=90_000,
        )
    )
    result = scraper.scrape()

    assert result.feed_id == "4.5_week"
    assert result.feed_url.endswith("4.5_week.geojson")
    assert result.source_url == "https://earthquake.usgs.gov/earthquakes/map/?range=week&magnitude=4.5"
    assert result.metadata.status == 200
    assert len(result.earthquakes) > 0
    assert all((eq.magnitude or 0.0) >= 4.0 for eq in result.earthquakes)


@pytest.mark.e2e
def test_scrape_phivolcs_latest_live() -> None:
    scraper = PhivolcsEarthquakeScraper(
        ScrapeConfig(
            source="phivolcs",
            feed_id="latest",
            headless=True,
            seed=42,
            timeout_ms=90_000,
        )
    )
    result = scraper.scrape()

    assert result.source == "phivolcs"
    assert result.seed == 42
    assert result.feed_id == "phivolcs_latest"
    assert result.metadata.status == 200
    assert len(result.earthquakes) > 0
    assert len(result.dom_events) == len(result.earthquakes)
    assert result.earthquakes[0].net == "phivolcs"
    assert result.earthquakes[0].id.startswith("phivolcs_")
    assert result.selected_detail is not None
    assert len(result.selected_detail["rows"]) > 0


@pytest.mark.e2e
def test_scrape_multiple_sources_in_one_go_live() -> None:
    scraper = MultiSourceScraper(
        [
            ScrapeConfig(
                source="usgs",
                feed_id="2.5_day",
                headless=True,
                seed=42,
                include_dom=False,
                include_top_detail=False,
                timeout_ms=90_000,
            ),
            ScrapeConfig(
                source="phivolcs",
                feed_id="latest",
                headless=True,
                seed=42,
                include_dom=False,
                include_top_detail=False,
                timeout_ms=90_000,
            ),
        ]
    )
    result = scraper.scrape()

    assert result.sources == ("usgs", "phivolcs")
    assert len(result.results) == 2
    assert result.results[0].source == "usgs"
    assert result.results[1].source == "phivolcs"
    usgs_count = len(result.results[0].earthquakes)
    phivolcs_count = len(result.results[1].earthquakes)
    assert max(usgs_count, phivolcs_count) <= len(result.earthquakes) <= (
        usgs_count + phivolcs_count
    )
    nets = {eq.net for eq in result.earthquakes}
    assert "phivolcs" in nets
    assert any(net != "phivolcs" for net in nets)
