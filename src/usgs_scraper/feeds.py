"""Supported USGS Earthquake Map feed presets and URL parameter mappings."""
from __future__ import annotations

from dataclasses import dataclass

USGS_MAP_URL = "https://earthquake.usgs.gov/earthquakes/map/"
USGS_FEED_BASE = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/"
DEFAULT_FEED_ID = "2.5_day"


@dataclass(frozen=True, slots=True)
class FeedPreset:
    """Definition of a USGS Earthquake Map realtime feed preset."""

    id: str
    label: str
    filename: str
    range_param: str
    magnitude_param: str

    @property
    def url(self) -> str:
        """Full HTTPS URL for this GeoJSON summary feed."""
        return f"{USGS_FEED_BASE}{self.filename}"

    @property
    def map_url(self) -> str:
        """USGS Earthquake Map URL pre-configured for this feed preset."""
        if self.id == DEFAULT_FEED_ID:
            return USGS_MAP_URL
        return f"{USGS_MAP_URL}?range={self.range_param}&magnitude={self.magnitude_param}"


_FEED_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("2.5_day", "Past Day, M2.5+", "day", "2.5"),
    ("all_day", "Past Day, All Magnitudes", "day", "all"),
    ("4.5_week", "Past 7 Days, M4.5+", "week", "4.5"),
    ("2.5_week", "Past 7 Days, M2.5+", "week", "2.5"),
    ("all_week", "Past 7 Days, All Magnitudes", "week", "all"),
    ("significant_month", "Past 30 Days, Significant", "month", "significant"),
    ("4.5_month", "Past 30 Days, M4.5+", "month", "4.5"),
    ("2.5_month", "Past 30 Days, M2.5+", "month", "2.5"),
    ("all_month", "Past 30 Days, All Magnitudes", "month", "all"),
)

FEED_PRESETS: dict[str, FeedPreset] = {
    feed_id: FeedPreset(
        id=feed_id,
        label=label,
        filename=f"{feed_id}.geojson",
        range_param=range_param,
        magnitude_param=magnitude_param,
    )
    for feed_id, label, range_param, magnitude_param in _FEED_SPECS
}


def resolve_feed_preset(feed_id: str) -> FeedPreset:
    """Return the FeedPreset for ``feed_id`` or raise ValueError."""
    normalized = feed_id.strip().lower()
    preset = FEED_PRESETS.get(normalized)
    if preset is None:
        valid = ", ".join(FEED_PRESETS)
        raise ValueError(f"Unknown USGS feed '{feed_id}'. Valid feeds: {valid}")
    return preset
