"""USGS Earthquake Map scraper powered by oss-invisible/playwright."""
from .feeds import DEFAULT_FEED_ID, FEED_PRESETS, FeedPreset, resolve_feed_preset
from .models import DomEventSummary, EarthquakeRecord, FeedMetadata, ScrapeResult
from .scraper import ScrapeConfig, UsgsEarthquakeScraper
from .turso import TursoConfig, TursoError, TursoSaveSummary, TursoStore

__all__ = [
    "DEFAULT_FEED_ID",
    "DomEventSummary",
    "EarthquakeRecord",
    "FEED_PRESETS",
    "FeedMetadata",
    "FeedPreset",
    "ScrapeConfig",
    "ScrapeResult",
    "TursoConfig",
    "TursoError",
    "TursoSaveSummary",
    "TursoStore",
    "UsgsEarthquakeScraper",
    "resolve_feed_preset",
]
