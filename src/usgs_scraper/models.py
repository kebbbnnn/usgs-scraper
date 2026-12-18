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
    """Complete result returned by an earthquake scraper."""

    source_url: str
    scraped_at_iso: str
    seed: int
    feed_id: str
    feed_url: str
    metadata: FeedMetadata
    earthquakes: tuple[EarthquakeRecord, ...]
    dom_events: tuple[DomEventSummary, ...]
    selected_detail: dict[str, Any] | None = None
    source: str = "usgs"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "source": self.source,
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


@dataclass(frozen=True, slots=True)
class MultiScrapeResult:
    """Combined result returned when scraping multiple earthquake sources in one run."""

    sources: tuple[str, ...]
    scraped_at_iso: str
    seed: int
    results: tuple[ScrapeResult, ...]

    @property
    def earthquakes(self) -> tuple[EarthquakeRecord, ...]:
        """Return all earthquake records across sources ordered newest-first."""
        combined = [eq for res in self.results for eq in res.earthquakes]
        combined.sort(
            key=lambda eq: eq.time_ms if eq.time_ms is not None else -1,
            reverse=True,
        )
        return tuple(combined)

    @property
    def dom_events(self) -> tuple[DomEventSummary, ...]:
        """Return all DOM event summaries across sources."""
        return tuple(item for res in self.results for item in res.dom_events)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        earthquakes = self.earthquakes
        dom_events = self.dom_events
        return {
            "source": ",".join(self.sources),
            "sources": list(self.sources),
            "scraped_at_iso": self.scraped_at_iso,
            "seed": self.seed,
            "count": len(earthquakes),
            "dom_observed_count": len(dom_events),
            "feeds": [
                {
                    "source": res.source,
                    "source_url": res.source_url,
                    "scraped_at_iso": res.scraped_at_iso,
                    "feed_id": res.feed_id,
                    "feed_url": res.feed_url,
                    "count": len(res.earthquakes),
                    "dom_observed_count": len(res.dom_events),
                    "metadata": res.metadata.to_dict(),
                    "selected_detail": res.selected_detail,
                }
                for res in self.results
            ],
            "earthquakes": [eq.to_dict() for eq in earthquakes],
            "dom_events": [item.to_dict() for item in dom_events],
        }
