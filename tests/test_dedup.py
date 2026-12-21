"""Unit tests for cross-source and multi-feed earthquake deduplication."""
from __future__ import annotations

from dataclasses import replace
import math

from usgs_scraper.dedup import (
    VOLATILE_TELEMETRY_FIELDS,
    TaggedRecord,
    are_same_phivolcs_bulletin,
    cross_source_match_score,
    deduplicate_earthquakes,
    haversine_km,
    reconcile_with_existing,
)
from usgs_scraper.models import EarthquakeRecord, FeedMetadata, MultiScrapeResult, ScrapeResult


def _eq(
    event_id: str,
    *,
    net: str = "us",
    time_ms: int | None = 1796646151000,
    updated_ms: int | None = 1796647000000,
    lat: float | None = 7.0431,
    lon: float | None = 126.4695,
    depth_km: float | None = 146.96,
    mag: float | None = 4.6,
    place: str | None = "2 km ESE of Tarragona, Philippines",
    ids: str | None = None,
    sources: str | None = None,
) -> EarthquakeRecord:
    return EarthquakeRecord(
        id=event_id,
        title=f"M {mag} - {place}" if mag is not None and place else event_id,
        place=place,
        magnitude=mag,
        mag_type="mww" if net != "phivolcs" else None,
        time_ms=time_ms,
        time_iso="2026-12-07T12:22:31+00:00" if time_ms is not None else None,
        updated_ms=updated_ms,
        updated_iso="2026-12-07T12:30:00+00:00" if updated_ms is not None else None,
        longitude=lon,
        latitude=lat,
        depth_km=depth_km,
        url=f"https://example.com/{event_id}",
        detail_url=f"https://example.com/detail/{event_id}",
        status="reviewed" if net != "phivolcs" else None,
        tsunami=0 if net != "phivolcs" else None,
        significance=326 if net != "phivolcs" else None,
        felt=None,
        cdi=None,
        mmi=None,
        alert=None,
        net=net,
        code=event_id,
        ids=ids if ids is not None else f",{event_id},",
        sources=sources if sources is not None else f",{net},",
        types=",origin,",
        nst=40 if net != "phivolcs" else None,
        dmin=1.2 if net != "phivolcs" else None,
        rms=0.8 if net != "phivolcs" else None,
        gap=70.0 if net != "phivolcs" else None,
        event_type="earthquake",
    )


def test_haversine_km_computes_expected_distance() -> None:
    assert haversine_km(14.5995, 120.9842, 14.5995, 120.9842) == 0.0
    dist = haversine_km(7.0431, 126.4695, 6.96, 126.69)
    assert 25.0 < dist < 27.0


def test_deduplicate_earthquakes_merges_usgs_and_phivolcs_real_overlap() -> None:
    usgs = _eq(
        "us6000ug9i",
        net="us",
        time_ms=1796646151600,
        lat=7.0431,
        lon=126.4695,
        depth_km=146.96,
        mag=4.6,
        place="2 km ESE of Tarragona, Philippines",
    )
    phivolcs = _eq(
        "phivolcs_2026_1207_122228_B3F",
        net="phivolcs",
        time_ms=1796646120000,
        updated_ms=None,
        lat=6.96,
        lon=126.69,
        depth_km=142.0,
        mag=4.5,
        place="028 km S 69° E of Tarragona (Davao Oriental)",
    )

    deduped = deduplicate_earthquakes([phivolcs, usgs])

    assert len(deduped) == 1
    assert deduped[0].id == "us6000ug9i"
    assert deduped[0].ids == ",us6000ug9i,phivolcs_2026_1207_122228_B3F,"
    assert deduped[0].sources == ",us,phivolcs,"


def test_deduplicate_earthquakes_does_not_merge_same_source_aftershocks() -> None:
    # Real PHIVOLCS pair 1 minute and 1.1 km apart: distinct events within same source.
    first = _eq(
        "phivolcs_2026_1216_141150_B1F",
        net="phivolcs",
        time_ms=1797430260000,
        updated_ms=None,
        lat=11.07,
        lon=124.04,
        mag=2.0,
    )
    second = _eq(
        "phivolcs_2026_1216_141041_B2F",
        net="phivolcs",
        time_ms=1797430200000,
        updated_ms=None,
        lat=11.07,
        lon=124.03,
        mag=2.3,
    )

    deduped = deduplicate_earthquakes([first, second])
    assert [e.id for e in deduped] == [
        "phivolcs_2026_1216_141150_B1F",
        "phivolcs_2026_1216_141041_B2F",
    ]


def test_deduplicate_earthquakes_keeps_only_latest_phivolcs_bulletin_revision() -> None:
    b1 = _eq(
        "phivolcs_2026_1218_090829_B1",
        net="phivolcs",
        time_ms=1797584880000,
        updated_ms=None,
        lat=13.97,
        lon=120.14,
        mag=4.6,
    )
    b2f = _eq(
        "phivolcs_2026_1218_090829_B2F",
        net="phivolcs",
        time_ms=1797584880000,
        updated_ms=None,
        lat=13.98,
        lon=120.15,
        mag=4.8,
    )

    assert are_same_phivolcs_bulletin(b1, b2f) is True
    deduped = deduplicate_earthquakes([b1, b2f])
    assert len(deduped) == 1
    assert deduped[0].id == "phivolcs_2026_1218_090829_B2F"
    assert deduped[0].magnitude == 4.8
    assert deduped[0].ids == ",phivolcs_2026_1218_090829_B2F,phivolcs_2026_1218_090829_B1,"


def test_deduplicate_earthquakes_keeps_separate_phivolcs_events_with_same_second_timestamp() -> None:
    # Real PHIVOLCS case: two distinct events at different islands with identical HHMMSS prefix.
    surigao = _eq(
        "phivolcs_2026_1213_204646_B2",
        net="phivolcs",
        time_ms=1797194760000,
        updated_ms=None,
        lat=8.94,
        lon=126.24,
        mag=1.8,
    )
    sarangani = _eq(
        "phivolcs_2026_1213_204646_B2F",
        net="phivolcs",
        time_ms=1797194760000,
        updated_ms=None,
        lat=5.69,
        lon=125.12,
        mag=1.6,
    )

    assert are_same_phivolcs_bulletin(surigao, sarangani) is False
    assert len(deduplicate_earthquakes([surigao, sarangani])) == 2


def test_cross_source_match_score_rejects_large_time_distance_or_mag_gaps() -> None:
    usgs = _eq("us1", net="us", time_ms=1_000_000, lat=10.0, lon=125.0, mag=5.0)
    far_time = _eq("phivolcs_t", net="phivolcs", time_ms=1_300_000, lat=10.0, lon=125.0, mag=5.0)
    far_dist = _eq("phivolcs_d", net="phivolcs", time_ms=1_000_000, lat=11.5, lon=125.0, mag=5.0)
    far_mag = _eq("phivolcs_m", net="phivolcs", time_ms=1_000_000, lat=10.0, lon=125.0, mag=2.5)
    close = _eq("phivolcs_c", net="phivolcs", time_ms=1_030_000, lat=10.1, lon=125.1, mag=4.8)

    assert cross_source_match_score(usgs, far_time) is None
    assert cross_source_match_score(usgs, far_dist) is None
    assert cross_source_match_score(usgs, far_mag) is None
    assert cross_source_match_score(usgs, close) is not None


def test_multi_scrape_result_deduplicates_combined_earthquakes() -> None:
    usgs = _eq("us6000ug6b", net="us", time_ms=1796595750645, lat=13.6002, lon=125.613, mag=4.6)
    phivolcs = _eq(
        "phivolcs_2026_1206_222233_B3",
        net="phivolcs",
        time_ms=1796595720000,
        updated_ms=None,
        lat=13.57,
        lon=125.56,
        mag=4.0,
    )
    distinct_ph = _eq(
        "phivolcs_2026_1206_100000_B1",
        net="phivolcs",
        time_ms=1796551200000,
        updated_ms=None,
        lat=6.0,
        lon=124.0,
        mag=2.1,
    )

    multi = MultiScrapeResult(
        sources=("usgs", "phivolcs"),
        scraped_at_iso="2026-12-18T10:00:00+00:00",
        seed=42,
        results=(
            ScrapeResult(
                source="usgs",
                source_url="https://earthquake.usgs.gov/earthquakes/map/",
                scraped_at_iso="2026-12-18T10:00:00+00:00",
                seed=42,
                feed_id="4.5_week",
                feed_url="https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_week.geojson",
                metadata=FeedMetadata("USGS", None, None, 200, 1, None, None, None),
                earthquakes=(usgs,),
                dom_events=(),
            ),
            ScrapeResult(
                source="phivolcs",
                source_url="https://earthquake.phivolcs.dost.gov.ph/",
                scraped_at_iso="2026-12-18T10:00:05+00:00",
                seed=42,
                feed_id="phivolcs_latest",
                feed_url="https://earthquake.phivolcs.dost.gov.ph/",
                metadata=FeedMetadata("PHIVOLCS", None, None, 200, 2, None, None, None),
                earthquakes=(phivolcs, distinct_ph),
                dom_events=(),
            ),
        ),
    )

    combined = multi.earthquakes
    assert [eq.id for eq in combined] == ["us6000ug6b", "phivolcs_2026_1206_100000_B1"]
    assert combined[0].ids == ",us6000ug6b,phivolcs_2026_1206_222233_B3,"
    assert multi.to_dict()["count"] == 2


def test_reconcile_with_existing_cleans_up_legacy_duplicate_rows() -> None:
    usgs = _eq(
        "us6000ug9i",
        net="us",
        time_ms=1796646151600,
        lat=7.0431,
        lon=126.4695,
        mag=4.6,
        ids=",us6000ug9i,phivolcs_2026_1207_122228_B3F,",
        sources=",us,phivolcs,",
    )
    legacy_phiv = _eq(
        "phivolcs_2026_1207_122228_B3F",
        net="phivolcs",
        time_ms=1796646120000,
        updated_ms=None,
        lat=6.96,
        lon=126.69,
        mag=4.5,
    )

    plan = reconcile_with_existing(
        incoming=[TaggedRecord(record=usgs, owner_index=0)],
        existing=[usgs, legacy_phiv],
    )
    assert len(plan.records_to_upsert) == 1
    assert plan.superseded_ids == ("phivolcs_2026_1207_122228_B3F",)


def test_reconcile_with_existing_skips_unchanged_records() -> None:
    existing = _eq(
        "us6000ug9i",
        net="us",
        mag=4.6,
        ids=",us6000ug9i,phivolcs_2026_1207_122228_B3F,",
        sources=",us,phivolcs,",
    )
    incoming_same = _eq("us6000ug9i", net="us", mag=4.6)

    plan = reconcile_with_existing(
        incoming=[TaggedRecord(record=incoming_same, owner_index=0)],
        existing=[existing],
    )
    assert plan.records_to_upsert == ()
    assert plan.existing_updates == ()
    assert plan.superseded_ids == ()


def test_reconcile_with_existing_treats_non_finite_float_as_equal_to_none() -> None:
    existing = _eq("us-nan", net="us", mag=None)
    incoming_nan = replace(existing, magnitude=math.nan)

    plan = reconcile_with_existing(
        incoming=[TaggedRecord(record=incoming_nan, owner_index=0)],
        existing=[existing],
    )
    assert plan.records_to_upsert == ()


def test_reconcile_with_existing_upserts_modified_record() -> None:
    existing = _eq("us-rev", net="us", mag=4.1, updated_ms=100)
    incoming_updated = _eq("us-rev", net="us", mag=4.6, updated_ms=200)

    plan = reconcile_with_existing(
        incoming=[TaggedRecord(record=incoming_updated, owner_index=0)],
        existing=[existing],
    )
    assert [item.record.id for item in plan.records_to_upsert] == ["us-rev"]


def test_reconcile_with_existing_ignores_reordered_csv_tokens() -> None:
    existing = replace(
        _eq("us1", ids=",us1,nc750,", sources=",us,nc,"),
        types=",origin,phase-data,",
    )
    reordered = replace(
        _eq("us1", ids=",nc750,us1,", sources=",nc,us,"),
        types=",phase-data,origin,",
    )

    plan = reconcile_with_existing(
        incoming=[TaggedRecord(record=reordered, owner_index=0)],
        existing=[existing],
    )
    assert plan.records_to_upsert == ()
    assert plan.existing_updates == ()


def test_reconcile_with_existing_ignores_volatile_telemetry_fields_when_configured() -> None:
    existing = _eq("us-vol", mag=4.1, updated_ms=100)
    noisy = replace(
        existing,
        updated_ms=200,
        updated_iso="2026-12-07T12:45:00+00:00",
        significance=350,
        felt=12,
        cdi=3.4,
        mmi=3.1,
        nst=55,
        dmin=0.9,
        rms=0.6,
        gap=48.0,
    )

    skipped = reconcile_with_existing(
        incoming=[TaggedRecord(record=noisy, owner_index=0)],
        existing=[existing],
        ignore_fields=VOLATILE_TELEMETRY_FIELDS,
    )
    assert skipped.records_to_upsert == ()

    default = reconcile_with_existing(
        incoming=[TaggedRecord(record=noisy, owner_index=0)],
        existing=[existing],
    )
    assert [item.record.id for item in default.records_to_upsert] == ["us-vol"]

    core_changed = reconcile_with_existing(
        incoming=[TaggedRecord(record=replace(noisy, magnitude=4.5), owner_index=0)],
        existing=[existing],
        ignore_fields=VOLATILE_TELEMETRY_FIELDS,
    )
    assert [item.record.id for item in core_changed.records_to_upsert] == ["us-vol"]
