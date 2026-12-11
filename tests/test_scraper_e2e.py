"""End-to-end tests running invisible-playwright against live USGS Earthquake Map."""
from __future__ import annotations

import pytest

from usgs_scraper.scraper import ScrapeConfig, UsgsEarthquakeScraper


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
