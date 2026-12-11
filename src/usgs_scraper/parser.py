"""Pure parsing and serialization helpers for USGS earthquake data."""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from typing import Any, Iterable

from .models import DomEventSummary, EarthquakeRecord, FeedMetadata, ScrapeResult


def ms_to_iso(timestamp_ms: int | float | None) -> str | None:
    """Convert epoch milliseconds to an ISO-8601 UTC timestamp string."""
    if timestamp_ms is None:
        return None
    try:
        dt = datetime.fromtimestamp(float(timestamp_ms) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return dt.isoformat()


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text != "" else None


def parse_geojson_feature(feature: dict[str, Any]) -> EarthquakeRecord:
    """Parse a single USGS GeoJSON Feature object into an EarthquakeRecord."""
    props = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []

    longitude = _as_float(coords[0]) if len(coords) > 0 else None
    latitude = _as_float(coords[1]) if len(coords) > 1 else None
    depth_km = _as_float(coords[2]) if len(coords) > 2 else None

    time_ms = _as_int(props.get("time"))
    updated_ms = _as_int(props.get("updated"))
    event_id = str(feature.get("id") or "")
    title = str(props.get("title") or props.get("place") or event_id)

    return EarthquakeRecord(
        id=event_id,
        title=title,
        place=_as_str(props.get("place")),
        magnitude=_as_float(props.get("mag")),
        mag_type=_as_str(props.get("magType")),
        time_ms=time_ms,
        time_iso=ms_to_iso(time_ms),
        updated_ms=updated_ms,
        updated_iso=ms_to_iso(updated_ms),
        longitude=longitude,
        latitude=latitude,
        depth_km=depth_km,
        url=_as_str(props.get("url")),
        detail_url=_as_str(props.get("detail")),
        status=_as_str(props.get("status")),
        tsunami=_as_int(props.get("tsunami")),
        significance=_as_int(props.get("sig")),
        felt=_as_int(props.get("felt")),
        cdi=_as_float(props.get("cdi")),
        mmi=_as_float(props.get("mmi")),
        alert=_as_str(props.get("alert")),
        net=_as_str(props.get("net")),
        code=_as_str(props.get("code")),
        ids=_as_str(props.get("ids")),
        sources=_as_str(props.get("sources")),
        types=_as_str(props.get("types")),
        nst=_as_int(props.get("nst")),
        dmin=_as_float(props.get("dmin")),
        rms=_as_float(props.get("rms")),
        gap=_as_float(props.get("gap")),
        event_type=_as_str(props.get("type")),
    )


def parse_geojson_payload(
    payload: dict[str, Any],
) -> tuple[FeedMetadata, tuple[EarthquakeRecord, ...]]:
    """Parse a complete USGS GeoJSON FeatureCollection payload."""
    raw_meta = payload.get("metadata") or {}
    generated_ms = _as_int(raw_meta.get("generated"))
    raw_bbox = payload.get("bbox")
    bbox: tuple[float, ...] | None = None
    if isinstance(raw_bbox, list):
        parsed_bbox = [_as_float(item) for item in raw_bbox]
        if all(item is not None for item in parsed_bbox):
            bbox = tuple(item for item in parsed_bbox if item is not None)

    metadata = FeedMetadata(
        title=_as_str(raw_meta.get("title")),
        url=_as_str(raw_meta.get("url")),
        api=_as_str(raw_meta.get("api")),
        status=_as_int(raw_meta.get("status")),
        count=_as_int(raw_meta.get("count")),
        generated_ms=generated_ms,
        generated_iso=ms_to_iso(generated_ms),
        bbox=bbox,
    )

    features = payload.get("features") or []
    records = tuple(
        parse_geojson_feature(feature)
        for feature in features
        if isinstance(feature, dict)
    )
    return metadata, records


def parse_dom_items(raw_items: Iterable[dict[str, Any]]) -> tuple[DomEventSummary, ...]:
    """Normalize raw DOM event-item dictionaries into deduplicated DomEventSummary."""
    seen: set[tuple[str, str, str]] = set()
    parsed: list[DomEventSummary] = []
    for item in raw_items:
        callout = str(item.get("callout") or "").strip()
        title = str(item.get("title") or "").strip()
        time_text = str(item.get("time_text") or "").strip()
        aside = str(item.get("aside") or "").strip()
        if not title and not time_text:
            continue
        key = (callout, title, time_text)
        if key in seen:
            continue
        seen.add(key)
        parsed.append(
            DomEventSummary(
                callout=callout,
                title=title,
                time_text=time_text,
                aside=aside,
                is_significant=bool(item.get("is_significant")),
            )
        )
    return tuple(parsed)


def serialize_json(result: ScrapeResult, *, indent: int = 2) -> str:
    """Serialize a ScrapeResult as formatted JSON."""
    return json.dumps(result.to_dict(), indent=indent, ensure_ascii=False)


CSV_COLUMNS: tuple[str, ...] = (
    "id",
    "title",
    "place",
    "magnitude",
    "mag_type",
    "time_ms",
    "time_iso",
    "updated_ms",
    "updated_iso",
    "longitude",
    "latitude",
    "depth_km",
    "url",
    "detail_url",
    "status",
    "tsunami",
    "significance",
    "felt",
    "cdi",
    "mmi",
    "alert",
    "net",
    "code",
    "ids",
    "sources",
    "types",
    "nst",
    "dmin",
    "rms",
    "gap",
    "event_type",
)


def serialize_csv(records: Iterable[EarthquakeRecord]) -> str:
    """Serialize EarthquakeRecord items as RFC-4180 CSV."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    for record in records:
        writer.writerow(record.to_dict())
    return buffer.getvalue()
