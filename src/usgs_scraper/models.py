"""Value objects and serialization structures for USGS earthquake scraping."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class EarthquakeRecord:
    """Normalized earthquake event parsed from the USGS map feed."""

    id: str
    title: str
    place: str | None
    magnitude: float | None
    mag_type: str | None
    time_ms: int | None
    time_iso: str | None
    updated_ms: int | None
    updated_iso: str | None
    longitude: float | None
    latitude: float | None
    depth_km: float | None
    url: str | None
    detail_url: str | None
    status: str | None
    tsunami: int | None
    significance: int | None
    felt: int | None
    cdi: float | None
    mmi: float | None
    alert: str | None
    net: str | None
    code: str | None
    ids: str | None
    sources: str | None
    types: str | None
    nst: int | None
    dmin: float | None
    rms: float | None
    gap: float | None
    event_type: str | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FeedMetadata:
    """Metadata attached to a USGS GeoJSON feed response."""

    title: str | None
    url: str | None
    api: str | None
    status: int | None
    count: int | None
    generated_ms: int | None
    generated_iso: str | None
    bbox: tuple[float, ...] | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        data = asdict(self)
        if self.bbox is not None:
            data["bbox"] = list(self.bbox)
        return data


@dataclass(frozen=True, slots=True)
class DomEventSummary:
    """Rendered event item scraped directly from the Angular DOM list."""

    callout: str
    title: str
    time_text: str
    aside: str
    is_significant: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ScrapeResult:
    """Complete result returned by UsgsEarthquakeScraper."""

    source_url: str
    scraped_at_iso: str
    seed: int
    feed_id: str
    feed_url: str
    metadata: FeedMetadata
    earthquakes: tuple[EarthquakeRecord, ...]
    dom_events: tuple[DomEventSummary, ...]
    selected_detail: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "source_url": self.source_url,
            "scraped_at_iso": self.scraped_at_iso,
            "seed": self.seed,
            "feed_id": self.feed_id,
            "feed_url": self.feed_url,
            "count": len(self.earthquakes),
            "dom_observed_count": len(self.dom_events),
            "metadata": self.metadata.to_dict(),
            "earthquakes": [eq.to_dict() for eq in self.earthquakes],
            "dom_events": [item.to_dict() for item in self.dom_events],
            "selected_detail": self.selected_detail,
        }
