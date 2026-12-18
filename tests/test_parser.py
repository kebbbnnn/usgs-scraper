"""Unit tests for USGS GeoJSON/DOM parsing and serialization."""
from __future__ import annotations

import csv
import io
import json

import pytest

from usgs_scraper.feeds import (
    resolve_feed,
    resolve_feed_preset,
    resolve_feeds_for_sources,
    resolve_phivolcs_feed,
    resolve_sources,
)
from usgs_scraper.models import (
    EarthquakeRecord,
    FeedMetadata,
    MultiScrapeResult,
    ScrapeResult,
)
from usgs_scraper.parser import (
    ms_to_iso,
    parse_dom_items,
    parse_geojson_feature,
    parse_geojson_payload,
    parse_phivolcs_datetime,
    parse_phivolcs_detail_html,
    parse_phivolcs_html,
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


def test_resolve_phivolcs_feed_and_source_dispatch() -> None:
    latest = resolve_phivolcs_feed("latest")
    assert latest.id == "phivolcs_latest"
    assert latest.url == "https://earthquake.phivolcs.dost.gov.ph/"

    monthly = resolve_feed("phivolcs", "2026-11")
    assert monthly.id == "phivolcs_2026_11"
    assert (
        monthly.url
        == "https://earthquake.phivolcs.dost.gov.ph/EQLatest-Monthly/2026/2026_November.html"
    )

    with pytest.raises(ValueError, match="Unknown PHIVOLCS feed"):
        resolve_phivolcs_feed("2.5_day")

    with pytest.raises(ValueError, match="Unknown data source"):
        resolve_feed("invalid-source")


def test_parse_phivolcs_datetime_converts_pht_to_utc() -> None:
    time_ms, time_iso = parse_phivolcs_datetime("01 December 2026 - 01:42 AM")
    assert time_iso == "2026-11-30T17:42:00+00:00"
    assert time_ms == 1796060520000

    assert parse_phivolcs_datetime("not a date") == (None, None)


def test_parse_phivolcs_html_extracts_records_dom_and_metadata() -> None:
    sample_html = """
    <html><body>
      <table><tr><td>PHIVOLCS LATEST EARTHQUAKE INFORMATION</td></tr></table>
      <table><tr><td>December 2026</td></tr></table>
      <table>
        <tr>
          <th>Date - Time<br/>(Philippine Time)</th>
          <th>Latitude (&ordm;N)</th>
          <th>Longitude (&ordm;E)</th>
          <th>Depth (km)</th>
          <th>Mag</th>
          <th>Location</th>
        </tr>
        <tr>
          <td><a href="2026_Earthquake_Information\\December\\2026_1218_090829_B1.html">18 December 2026 - 05:08 PM</a></td>
          <td>13.97</td>
          <td>120.14</td>
          <td>045</td>
          <td>4.8</td>
          <td>012 km N 09&deg; E of Lubang (Occidental Mindoro)</td>
        </tr>
        <tr>
          <td><a href="2026_Earthquake_Information\\December\\2026_1218_073206_B1F.html">18 December 2026 - 03:32 PM</a></td>
          <td>05.51</td>
          <td>125.39</td>
          <td>030</td>
          <td>1.7</td>
          <td>010 km N 68&deg; W of Sarangani Island (Davao Occidental)</td>
        </tr>
      </table>
      <table><tr><td>2026</td></tr></table>
      <table><tr><td><a href="https://earthquake.phivolcs.dost.gov.ph/EQLatest-Monthly/2026/2026_November.html">Nov</a></td></tr></table>
    </body></html>
    """

    metadata, records, dom_events = parse_phivolcs_html(
        sample_html,
        base_url="https://earthquake.phivolcs.dost.gov.ph/",
        feed_title="PHIVOLCS Latest Earthquake Information",
    )

    assert metadata.title == "PHIVOLCS Latest Earthquake Information (December 2026)"
    assert metadata.count == 2
    assert metadata.bbox == (120.14, 5.51, 30.0, 125.39, 13.97, 45.0)
    assert len(records) == 2

    first = records[0]
    assert first.id == "phivolcs_2026_1218_090829_B1"
    assert first.title == "M 4.8 - 012 km N 09° E of Lubang (Occidental Mindoro)"
    assert first.magnitude == 4.8
    assert first.latitude == 13.97
    assert first.longitude == 120.14
    assert first.depth_km == 45.0
    assert first.time_iso == "2026-12-18T09:08:00+00:00"
    assert (
        first.detail_url
        == "https://earthquake.phivolcs.dost.gov.ph/2026_Earthquake_Information/December/2026_1218_090829_B1.html"
    )
    assert first.net == "phivolcs"
    assert first.sources == ",phivolcs,"

    assert len(dom_events) == 2
    assert dom_events[0].callout == "4.8"
    assert dom_events[0].aside == "45 km"
    assert dom_events[0].is_significant is True
    assert dom_events[1].is_significant is False


def test_parse_phivolcs_html_resolves_monthly_archive_relative_links_and_blocks() -> None:
    monthly_html = """
    <html><body>
      <table>
        <tr>
          <th>Date - Time (Philippine Time)</th>
          <th>Latitude</th>
          <th>Longitude</th>
          <th>Depth</th>
          <th>Mag</th>
          <th>Location</th>
        </tr>
        <tr>
          <td><a href="\\..\\..\\2026_Earthquake_Information\\November\\2026_1130_155842_B1F.html">30 November 2026 - 11:58 PM</a></td>
          <td>05.67</td>
          <td>125.37</td>
          <td>024</td>
          <td>2.2</td>
          <td>025 km N 26&deg; W of Sarangani Island</td>
        </tr>
      </table>
    </body></html>
    """
    _, records, _ = parse_phivolcs_html(
        monthly_html,
        base_url="https://earthquake.phivolcs.dost.gov.ph/EQLatest-Monthly/2026/2026_November.html",
    )
    assert (
        records[0].detail_url
        == "https://earthquake.phivolcs.dost.gov.ph/2026_Earthquake_Information/November/2026_1130_155842_B1F.html"
    )

    with pytest.raises(RuntimeError, match="Could not locate PHIVOLCS earthquake table"):
        parse_phivolcs_html("<table><tr><td>This transfer is blocked.</td></tr></table>")


def test_parse_phivolcs_detail_html_handles_nested_tables() -> None:
    detail_html = """
    <html><body>
      <table>
        <tr><td>DEPARTMENT OF SCIENCE AND TECHNOLOGY EARTHQUAKE INFORMATION NO. : 1</td></tr>
        <tr><td>Date/Time :</td><td>18 Dec 2026 - 05:08:29 PM</td></tr>
        <tr><td>Location :</td><td>13.97&deg;N, 120.14&deg;E - Lubang</td></tr>
        <tr><td>
          <table>
            <tr><td>Expecting Damage :</td><td>NO</td></tr>
            <tr><td>Expecting Aftershocks :</td><td>NO</td></tr>
          </table>
        </td></tr>
      </table>
    </body></html>
    """
    detail = parse_phivolcs_detail_html(
        detail_html,
        detail_url="https://earthquake.phivolcs.dost.gov.ph/2026_Earthquake_Information/December/2026_1218_090829_B1.html",
    )
    assert detail["heading"] == "EARTHQUAKE INFORMATION NO. : 1"
    assert (
        detail["event_page_path"]
        == "/2026_Earthquake_Information/December/2026_1218_090829_B1.html"
    )
    assert "Date/Time: 18 Dec 2026 - 05:08:29 PM" in detail["rows"]
    assert "Expecting Damage: NO" in detail["rows"]
    assert "Expecting Aftershocks: NO" in detail["rows"]


def test_resolve_sources_and_feed_overrides() -> None:
    assert resolve_sources("all") == ("usgs", "phivolcs")
    assert resolve_sources("phivolcs, usgs, phivolcs") == ("phivolcs", "usgs")
    assert resolve_sources(["usgs", "phivolcs"]) == ("usgs", "phivolcs")

    with pytest.raises(ValueError, match="Unknown data source"):
        resolve_sources("usgs,bogus")

    assert resolve_feeds_for_sources(["usgs", "phivolcs"]) == {
        "usgs": "2.5_day",
        "phivolcs": "latest",
    }
    assert resolve_feeds_for_sources(
        ["usgs", "phivolcs"],
        "usgs:4.5_week,phivolcs:2026-11",
    ) == {"usgs": "4.5_week", "phivolcs": "2026-11"}

    with pytest.raises(ValueError, match="Ambiguous feed"):
        resolve_feeds_for_sources(["usgs", "phivolcs"], "2.5_day")


def test_multi_scrape_result_sorts_earthquakes_and_serializes() -> None:
    _, usgs_records = parse_geojson_payload(
        {
            "metadata": {"title": "USGS", "count": 1},
            "features": [
                {
                    "id": "us1",
                    "properties": {"mag": 4.2, "place": "Pacific", "time": 1000},
                    "geometry": {"coordinates": [120.0, 14.0, 10.0]},
                }
            ],
        }
    )
    _, phivolcs_records, phivolcs_dom = parse_phivolcs_html(
        """
        <table>
          <tr><th>Date - Time</th><th>Lat</th><th>Lon</th><th>Depth</th><th>Mag</th><th>Location</th></tr>
          <tr>
            <td><a href="2026_Earthquake_Information\\December\\2026_1218_090829_B1.html">18 December 2026 - 05:08 PM</a></td>
            <td>13.97</td><td>120.14</td><td>45</td><td>1.9</td><td>Lubang</td>
          </tr>
        </table>
        """
    )
    usgs_res = ScrapeResult(
        source="usgs",
        source_url="https://earthquake.usgs.gov/earthquakes/map/",
        scraped_at_iso="2026-12-18T09:30:00+00:00",
        seed=42,
        feed_id="2.5_day",
        feed_url="https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson",
        metadata=FeedMetadata("USGS", None, None, 200, 1, None, None, None),
        earthquakes=usgs_records,
        dom_events=(),
    )
    phivolcs_res = ScrapeResult(
        source="phivolcs",
        source_url="https://earthquake.phivolcs.dost.gov.ph/",
        scraped_at_iso="2026-12-18T09:30:05+00:00",
        seed=42,
        feed_id="phivolcs_latest",
        feed_url="https://earthquake.phivolcs.dost.gov.ph/",
        metadata=FeedMetadata("PHIVOLCS", None, None, 200, 1, None, None, None),
        earthquakes=phivolcs_records,
        dom_events=phivolcs_dom,
    )
    multi = MultiScrapeResult(
        sources=("usgs", "phivolcs"),
        scraped_at_iso="2026-12-18T09:30:05+00:00",
        seed=42,
        results=(usgs_res, phivolcs_res),
    )

    payload = json.loads(serialize_json(multi))
    assert payload["sources"] == ["usgs", "phivolcs"]
    assert payload["count"] == 2
    assert len(payload["feeds"]) == 2
    assert [eq["id"] for eq in payload["earthquakes"]] == [
        "phivolcs_2026_1218_090829_B1",
        "us1",
    ]

    csv_rows = list(csv.DictReader(io.StringIO(serialize_csv(multi.earthquakes))))
    assert len(csv_rows) == 2
