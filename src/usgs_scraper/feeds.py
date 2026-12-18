"""Supported earthquake data sources, feed presets, and URL mappings."""
from __future__ import annotations

import calendar
import re
from collections.abc import Sequence
from dataclasses import dataclass

SOURCE_USGS = "usgs"
SOURCE_PHIVOLCS = "phivolcs"
SOURCE_ALL = "all"
DEFAULT_SOURCE_ID = SOURCE_USGS
SUPPORTED_SOURCES: tuple[str, ...] = (SOURCE_USGS, SOURCE_PHIVOLCS)

USGS_MAP_URL = "https://earthquake.usgs.gov/earthquakes/map/"
USGS_FEED_BASE = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/"
DEFAULT_FEED_ID = "2.5_day"

PHIVOLCS_BASE_URL = "https://earthquake.phivolcs.dost.gov.ph/"
PHIVOLCS_MONTHLY_BASE = "https://earthquake.phivolcs.dost.gov.ph/EQLatest-Monthly/"
DEFAULT_PHIVOLCS_FEED_ID = "latest"
_PHIVOLCS_MIN_ARCHIVE_YEAR = 2018
_PHIVOLCS_MONTH_FEED_RE = re.compile(r"^(?:phivolcs_)?(\d{4})[-_](\d{2})$")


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


@dataclass(frozen=True, slots=True)
class PhivolcsFeed:
    """Definition of a PHIVOLCS earthquake feed target."""

    id: str
    label: str
    url: str

    @property
    def map_url(self) -> str:
        """PHIVOLCS page URL for this feed."""
        return self.url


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


def normalize_source_id(source: str) -> str:
    """Validate and normalize a data source identifier."""
    normalized = source.strip().lower()
    if normalized not in SUPPORTED_SOURCES:
        valid = ", ".join(SUPPORTED_SOURCES)
        raise ValueError(f"Unknown data source '{source}'. Valid sources: {valid}")
    return normalized


def default_feed_for_source(source: str) -> str:
    """Return the default feed identifier for a given data source."""
    normalized = normalize_source_id(source)
    if normalized == SOURCE_PHIVOLCS:
        return DEFAULT_PHIVOLCS_FEED_ID
    return DEFAULT_FEED_ID


def resolve_feed_preset(feed_id: str) -> FeedPreset:
    """Return the FeedPreset for ``feed_id`` or raise ValueError."""
    normalized = feed_id.strip().lower()
    preset = FEED_PRESETS.get(normalized)
    if preset is None:
        valid = ", ".join(FEED_PRESETS)
        raise ValueError(f"Unknown USGS feed '{feed_id}'. Valid feeds: {valid}")
    return preset


def resolve_phivolcs_feed(feed_id: str = DEFAULT_PHIVOLCS_FEED_ID) -> PhivolcsFeed:
    """Resolve a PHIVOLCS feed identifier ('latest' or 'YYYY-MM') into a PhivolcsFeed."""
    normalized = feed_id.strip().lower()
    if normalized in ("", "latest", "phivolcs_latest"):
        return PhivolcsFeed(
            id="phivolcs_latest",
            label="PHIVOLCS Latest Earthquake Information",
            url=PHIVOLCS_BASE_URL,
        )

    match = _PHIVOLCS_MONTH_FEED_RE.match(normalized)
    if match:
        year = int(match.group(1))
        month = int(match.group(2))
        if year >= _PHIVOLCS_MIN_ARCHIVE_YEAR and 1 <= month <= 12:
            month_name = calendar.month_name[month]
            return PhivolcsFeed(
                id=f"phivolcs_{year}_{month:02d}",
                label=f"PHIVOLCS Earthquake Information - {month_name} {year}",
                url=f"{PHIVOLCS_MONTHLY_BASE}{year}/{year}_{month_name}.html",
            )

    raise ValueError(
        f"Unknown PHIVOLCS feed '{feed_id}'. "
        "Valid feeds: latest, or YYYY-MM (2018-01 onward, e.g. 2026-11)."
    )


def resolve_sources(raw_sources: str | Sequence[str]) -> tuple[str, ...]:
    """Expand 'all', comma-separated names, or sequences into deduplicated source IDs."""
    items = [raw_sources] if isinstance(raw_sources, str) else list(raw_sources)
    resolved: list[str] = []
    seen: set[str] = set()

    for item in items:
        for token in item.split(","):
            cleaned = token.strip().lower()
            if not cleaned:
                continue
            candidates = SUPPORTED_SOURCES if cleaned == SOURCE_ALL else (normalize_source_id(cleaned),)
            for source in candidates:
                if source not in seen:
                    seen.add(source)
                    resolved.append(source)

    if not resolved:
        valid = ", ".join((*SUPPORTED_SOURCES, SOURCE_ALL))
        raise ValueError(f"No data source specified. Valid sources: {valid}")
    return tuple(resolved)


def resolve_feeds_for_sources(
    sources: Sequence[str],
    raw_feed: str | None = None,
) -> dict[str, str]:
    """Resolve and validate feed IDs for one or more sources.

    When multiple sources are selected, ``raw_feed`` may be omitted (using each
    source's default feed) or specified as comma-separated ``source:feed`` pairs
    such as ``usgs:4.5_week,phivolcs:2026-11``.
    """
    normalized_sources = tuple(normalize_source_id(s) for s in sources)
    if not normalized_sources:
        raise ValueError("At least one data source is required.")

    feed_map = {s: default_feed_for_source(s) for s in normalized_sources}
    if raw_feed is None:
        for source, feed_id in feed_map.items():
            resolve_feed(source, feed_id)
        return feed_map

    cleaned = raw_feed.strip()
    if len(normalized_sources) == 1 and ":" not in cleaned:
        only_source = normalized_sources[0]
        resolve_feed(only_source, cleaned)
        return {only_source: cleaned}

    if ":" not in cleaned:
        raise ValueError(
            f"Ambiguous feed '{raw_feed}' for multiple sources "
            f"({', '.join(normalized_sources)}). "
            "Use <source>:<feed> pairs (e.g. usgs:4.5_week,phivolcs:latest) "
            "or omit --feed to use each source's default."
        )

    for entry in cleaned.split(","):
        part = entry.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(
                f"Invalid feed override '{part}'. Expected <source>:<feed> format."
            )
        raw_source, raw_feed_id = part.split(":", 1)
        source = normalize_source_id(raw_source)
        if source not in feed_map:
            raise ValueError(
                f"Feed override '{part}' specifies source '{source}', "
                f"which is not in selected sources ({', '.join(normalized_sources)})."
            )
        feed_id = raw_feed_id.strip()
        resolve_feed(source, feed_id)
        feed_map[source] = feed_id

    for source, feed_id in feed_map.items():
        resolve_feed(source, feed_id)
    return feed_map


def resolve_feed(source: str, feed_id: str | None = None) -> FeedPreset | PhivolcsFeed:
    """Resolve a feed specification for the given data source."""
    normalized_source = normalize_source_id(source)
    effective_feed = (
        feed_id if feed_id is not None else default_feed_for_source(normalized_source)
    )
    if normalized_source == SOURCE_PHIVOLCS:
        return resolve_phivolcs_feed(effective_feed)
    return resolve_feed_preset(effective_feed)
