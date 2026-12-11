"""Unit tests for USGS GeoJSON/DOM parsing and serialization."""
from __future__ import annotations

import csv
import io
import json

import pytest

from usgs_scraper.feeds import resolve_feed_preset
from usgs_scraper.models import ScrapeResult
from usgs_scraper.parser import (
    ms_to_iso,
    parse_dom_items,
    parse_geojson_feature,
    parse_geojson_payload,
    serialize_csv,
    serialize_json,
)


def test_ms_to_iso_converts_epoch_ms_to_utc() -> None:
    assert ms_to_iso(0) == "1970-01-01T00:00:00+00:00"


def test_ms_to_iso_returns_none_for_invalid_values() -> None:
    assert ms_to_iso(None) is None
    assert ms_to_iso("not-a-number") is None


def test_parse_geojson_feature_extracts_all_fields() -> None:
    feature = {
        "type": "Feature",
        "id": "us7000abcd",
        "properties": {
            "mag": 4.8,
            "place": "12 km N of Sample City",
            "time": 1700000000000,
            "updated": 1700000100000,
            "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000abcd",
            "detail": "https://earthquake.usgs.gov/earthquakes/feed/v1.0/detail/us7000abcd.geojson",
            "felt": 14,
            "cdi": 3.8,
            "mmi": 4.1,
            "alert": "green",
            "status": "reviewed",
            "tsunami": 0,
            "sig": 354,
            "net": "us",
            "code": "7000abcd",
            "ids": ",us7000abcd,",
            "sources": ",us,",
            "types": ",origin,phase-data,",
            "nst": 52,
            "dmin": 0.45,
            "rms": 0.61,
            "gap": 74.0,
            "magType": "mww",
            "type": "earthquake",
            "title": "M 4.8 - 12 km N of Sample City",
        },
        "geometry": {
            "type": "Point",
            "coordinates": [-120.5, 37.25, 10.4],
        },
    }

    record = parse_geojson_feature(feature)

    assert record.id == "us7000abcd"
    assert record.magnitude == 4.8
    assert record.longitude == -120.5
    assert record.latitude == 37.25
    assert record.depth_km == 10.4
    assert record.status == "reviewed"
    assert record.time_iso == "2023-11-14T22:13:20+00:00"


def test_parse_geojson_feature_handles_missing_optional_fields() -> None:
    feature = {
        "type": "Feature",
        "id": "ci12345",
        "properties": {"mag": None, "place": "", "time": None},
        "geometry": {"type": "Point", "coordinates": []},
    }

    record = parse_geojson_feature(feature)

    assert record.id == "ci12345"
    assert record.title == "ci12345"
    assert record.place is None
    assert record.magnitude is None
    assert record.longitude is None
    assert record.depth_km is None


def test_parse_geojson_payload_parses_metadata_and_features() -> None:
    payload = {
        "type": "FeatureCollection",
        "metadata": {
            "generated": 1700000200000,
            "url": "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson",
            "title": "USGS Magnitude 2.5+ Earthquakes, Past Day",
            "status": 200,
            "api": "2.8.2",
            "count": 1,
        },
        "bbox": [-150.0, -20.0, 1.0, 150.0, 60.0, 300.0],
        "features": [
            {
                "type": "Feature",
                "id": "ev1",
                "properties": {"mag": 3.1, "place": "Test", "time": 1700000000000},
                "geometry": {"type": "Point", "coordinates": [1.0, 2.0, 5.0]},
            }
        ],
    }

    metadata, records = parse_geojson_payload(payload)

    assert metadata.title == "USGS Magnitude 2.5+ Earthquakes, Past Day"
    assert metadata.count == 1
    assert metadata.bbox == (-150.0, -20.0, 1.0, 150.0, 60.0, 300.0)
    assert len(records) == 1
    assert records[0].id == "ev1"


def test_parse_dom_items_deduplicates_virtual_scroll_captures() -> None:
    items = [
        {
            "callout": "4.2",
            "title": "10 km E of Somewhere",
            "time_text": "2026-12-09 10:00:00 (UTC)",
            "aside": "10.0 km",
            "is_significant": False,
        },
        {
            "callout": "4.2",
            "title": "10 km E of Somewhere",
            "time_text": "2026-12-09 10:00:00 (UTC)",
            "aside": "10.0 km",
            "is_significant": False,
        },
        {
            "callout": "",
            "title": "",
            "time_text": "",
            "aside": "",
            "is_significant": False,
        },
    ]

    parsed = parse_dom_items(items)

    assert len(parsed) == 1
    assert parsed[0].callout == "4.2"


def test_serialize_json_and_csv_roundtrip() -> None:
    payload = {
        "metadata": {"title": "Test Feed", "count": 1, "generated": 1700000000000},
        "features": [
            {
                "id": "ev1",
                "properties": {"mag": 2.9, "place": "Near Coast", "time": 1700000000000},
                "geometry": {"coordinates": [-122.1, 37.8, 8.2]},
            }
        ],
    }
    metadata, records = parse_geojson_payload(payload)
    result = ScrapeResult(
        source_url="https://earthquake.usgs.gov/earthquakes/map/",
        scraped_at_iso="2026-12-09T09:50:00+00:00",
        seed=42,
        feed_id="2.5_day",
        feed_url="https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson",
        metadata=metadata,
        earthquakes=records,
        dom_events=(),
        selected_detail=None,
    )

    json_data = json.loads(serialize_json(result))
    assert json_data["count"] == 1
    assert json_data["earthquakes"][0]["id"] == "ev1"

    rows = list(csv.DictReader(io.StringIO(serialize_csv(records))))
    assert len(rows) == 1
    assert rows[0]["magnitude"] == "2.9"


def test_resolve_feed_preset_valid_and_invalid() -> None:
    preset = resolve_feed_preset("2.5_day")
    assert preset.url.endswith("2.5_day.geojson")
    assert preset.map_url == "https://earthquake.usgs.gov/earthquakes/map/"

    week_preset = resolve_feed_preset("4.5_week")
    assert week_preset.map_url == "https://earthquake.usgs.gov/earthquakes/map/?range=week&magnitude=4.5"

    with pytest.raises(ValueError, match="Unknown USGS feed"):
        resolve_feed_preset("nonexistent_feed")
