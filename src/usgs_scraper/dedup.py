"""Cross-source and multi-feed earthquake deduplication helpers."""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import EarthquakeRecord

CROSS_SOURCE_TIME_WINDOW_MS = 120_000
CROSS_SOURCE_MAX_DISTANCE_KM = 75.0
CROSS_SOURCE_MAX_MAG_DIFF = 1.5
BULLETIN_REVISION_MAX_DISTANCE_KM = 50.0
VOLATILE_TELEMETRY_FIELDS: frozenset[str] = frozenset(
    {
        "updated_ms",
        "updated_iso",
        "significance",
        "felt",
        "cdi",
        "mmi",
        "nst",
        "dmin",
        "rms",
        "gap",
    }
)
_CSV_SET_FIELDS: frozenset[str] = frozenset({"ids", "sources", "types"})

_EARTH_RADIUS_KM = 6371.0
_KM_PER_DEG_LAT = 111.0
_PHIVOLCS_BULLETIN_RE = re.compile(
    r"^(phivolcs_\d{4}_\d{4}_\d{4,6})_B(\d+)(F?)$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class TaggedRecord:
    """Earthquake record paired with the index of the ScrapeResult that produced it."""

    record: EarthquakeRecord
    owner_index: int


@dataclass(frozen=True, slots=True)
class ReconcilePlan:
    """Result of reconciling deduplicated incoming records against existing DB records."""

    records_to_upsert: tuple[TaggedRecord, ...]
    existing_updates: tuple[tuple[str, str | None, str | None], ...]
    superseded_ids: tuple[str, ...]


def source_family(record: EarthquakeRecord) -> str:
    """Return the coarse source family ('phivolcs' or 'usgs') for an earthquake record."""
    if (record.net or "").strip().lower() == "phivolcs" or record.id.startswith("phivolcs_"):
        return "phivolcs"
    return "usgs"


def parse_csv_tokens(raw: str | None) -> list[str]:
    """Parse USGS-style comma-delimited token strings like ',us1,phivolcs_2,'."""
    if not raw:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tokens.append(cleaned)
    return tokens


def format_csv_tokens(tokens: Sequence[str]) -> str | None:
    """Format tokens into a USGS-style comma-wrapped string, or None when empty."""
    deduped: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        cleaned = token.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    if not deduped:
        return None
    return "," + ",".join(deduped) + ","


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2.0 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _parse_phivolcs_bulletin(event_id: str) -> tuple[str, int, int] | None:
    match = _PHIVOLCS_BULLETIN_RE.match(event_id)
    if not match:
        return None
    prefix, rev_str, final_flag = match.groups()
    return prefix.lower(), int(rev_str), 1 if final_flag else 0


def _completeness_score(record: EarthquakeRecord) -> int:
    fields = (
        record.place,
        record.magnitude,
        record.mag_type,
        record.time_ms,
        record.updated_ms,
        record.longitude,
        record.latitude,
        record.depth_km,
        record.url,
        record.detail_url,
        record.status,
        record.tsunami,
        record.significance,
        record.felt,
        record.cdi,
        record.mmi,
        record.alert,
        record.nst,
        record.dmin,
        record.rms,
        record.gap,
    )
    return sum(1 for value in fields if value is not None)


def record_priority(record: EarthquakeRecord) -> tuple[int, int, int, int, int]:
    """Return a comparison tuple where larger means a richer/more authoritative record."""
    is_non_phivolcs = 1 if source_family(record) != "phivolcs" else 0
    bulletin = _parse_phivolcs_bulletin(record.id)
    bulletin_rev = bulletin[1] if bulletin is not None else 0
    bulletin_final = bulletin[2] if bulletin is not None else 0
    return (
        is_non_phivolcs,
        record.updated_ms or 0,
        bulletin_rev,
        bulletin_final,
        _completeness_score(record),
    )


def _merge_provenance_ids(primary: EarthquakeRecord, secondary: EarthquakeRecord) -> str | None:
    tokens = [
        *parse_csv_tokens(primary.ids),
        primary.id,
        *parse_csv_tokens(secondary.ids),
        secondary.id,
    ]
    return format_csv_tokens(tokens)


def _merge_provenance_sources(
    primary: EarthquakeRecord,
    secondary: EarthquakeRecord,
) -> str | None:
    primary_sources = parse_csv_tokens(primary.sources)
    if not primary_sources and primary.net:
        primary_sources = [primary.net]
    secondary_sources = parse_csv_tokens(secondary.sources)
    if not secondary_sources and secondary.net:
        secondary_sources = [secondary.net]
    return format_csv_tokens([*primary_sources, *secondary_sources])


def merge_earthquake_records(
    primary: EarthquakeRecord,
    secondary: EarthquakeRecord,
) -> EarthquakeRecord:
    """Combine provenance and fill missing core fields from ``secondary`` into ``primary``."""
    return replace(
        primary,
        place=primary.place if primary.place is not None else secondary.place,
        magnitude=primary.magnitude if primary.magnitude is not None else secondary.magnitude,
        time_ms=primary.time_ms if primary.time_ms is not None else secondary.time_ms,
        time_iso=primary.time_iso if primary.time_iso is not None else secondary.time_iso,
        longitude=primary.longitude if primary.longitude is not None else secondary.longitude,
        latitude=primary.latitude if primary.latitude is not None else secondary.latitude,
        depth_km=primary.depth_km if primary.depth_km is not None else secondary.depth_km,
        ids=_merge_provenance_ids(primary, secondary),
        sources=_merge_provenance_sources(primary, secondary),
    )


def _normalize_sql_value(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _csv_tokens_equal(left: str | None, right: str | None) -> bool:
    return frozenset(parse_csv_tokens(left)) == frozenset(parse_csv_tokens(right))


def _records_equal(
    left: EarthquakeRecord,
    right: EarthquakeRecord,
    *,
    ignore_fields: frozenset[str] = frozenset(),
) -> bool:
    if left == right:
        return True
    for field in fields(left):
        name = field.name
        if name in ignore_fields:
            continue
        left_val = getattr(left, name)
        right_val = getattr(right, name)
        if name in _CSV_SET_FIELDS:
            if not _csv_tokens_equal(left_val, right_val):
                return False
            continue
        if _normalize_sql_value(left_val) != _normalize_sql_value(right_val):
            return False
    return True


def _known_ids(record: EarthquakeRecord) -> set[str]:
    known = set(parse_csv_tokens(record.ids))
    if record.id:
        known.add(record.id)
    return known


def are_same_id_or_alias(a: EarthquakeRecord, b: EarthquakeRecord) -> bool:
    """Return True if two records share an ID or appear in each other's alias ``ids``."""
    if a.id == b.id:
        return True
    return a.id in _known_ids(b) or b.id in _known_ids(a)


def _within_distance(
    a: EarthquakeRecord,
    b: EarthquakeRecord,
    max_distance_km: float,
) -> float | None:
    if a.latitude is None or a.longitude is None or b.latitude is None or b.longitude is None:
        return None
    if abs(a.latitude - b.latitude) > (max_distance_km / _KM_PER_DEG_LAT) + 0.1:
        return None
    dist = haversine_km(a.latitude, a.longitude, b.latitude, b.longitude)
    return dist if dist <= max_distance_km else None


def are_same_phivolcs_bulletin(a: EarthquakeRecord, b: EarthquakeRecord) -> bool:
    """Return True if two PHIVOLCS records are different bulletin revisions of one event."""
    parsed_a = _parse_phivolcs_bulletin(a.id)
    parsed_b = _parse_phivolcs_bulletin(b.id)
    if parsed_a is None or parsed_b is None:
        return False
    if parsed_a[0] != parsed_b[0]:
        return False
    if (
        a.latitude is not None
        and a.longitude is not None
        and b.latitude is not None
        and b.longitude is not None
    ):
        return _within_distance(a, b, BULLETIN_REVISION_MAX_DISTANCE_KM) is not None
    return True


def cross_source_match_score(a: EarthquakeRecord, b: EarthquakeRecord) -> float | None:
    """Return normalized match score when ``a`` and ``b`` depict the same cross-source event."""
    if source_family(a) == source_family(b):
        return None
    if a.time_ms is None or b.time_ms is None:
        return None
    dt_ms = abs(a.time_ms - b.time_ms)
    if dt_ms > CROSS_SOURCE_TIME_WINDOW_MS:
        return None

    dist_km = _within_distance(a, b, CROSS_SOURCE_MAX_DISTANCE_KM)
    if dist_km is None:
        return None

    dmag = 0.0
    if a.magnitude is not None and b.magnitude is not None:
        dmag = abs(a.magnitude - b.magnitude)
        if dmag > CROSS_SOURCE_MAX_MAG_DIFF:
            return None

    return (
        (dt_ms / CROSS_SOURCE_TIME_WINDOW_MS)
        + (dist_km / CROSS_SOURCE_MAX_DISTANCE_KM)
        + (dmag / CROSS_SOURCE_MAX_MAG_DIFF)
    )


def _select_winner(
    existing: TaggedRecord,
    challenger: TaggedRecord,
) -> TaggedRecord:
    if record_priority(challenger.record) >= record_priority(existing.record):
        return TaggedRecord(
            record=merge_earthquake_records(challenger.record, existing.record),
            owner_index=challenger.owner_index,
        )
    return TaggedRecord(
        record=merge_earthquake_records(existing.record, challenger.record),
        owner_index=existing.owner_index,
    )


def _deduplicate_by_exact_and_bulletin(
    items: Sequence[TaggedRecord],
) -> list[TaggedRecord]:
    survivors: list[TaggedRecord] = []
    id_to_idx: dict[str, int] = {}
    bulletin_to_indices: dict[str, list[int]] = {}

    for item in items:
        matched_idx: int | None = None
        for known in _known_ids(item.record):
            if known in id_to_idx:
                matched_idx = id_to_idx[known]
                break

        if matched_idx is None:
            parsed = _parse_phivolcs_bulletin(item.record.id)
            if parsed is not None:
                for candidate_idx in bulletin_to_indices.get(parsed[0], ()):
                    if are_same_phivolcs_bulletin(survivors[candidate_idx].record, item.record):
                        matched_idx = candidate_idx
                        break

        if matched_idx is not None:
            winner = _select_winner(survivors[matched_idx], item)
            survivors[matched_idx] = winner
            for known in _known_ids(winner.record):
                id_to_idx[known] = matched_idx
            continue

        new_idx = len(survivors)
        survivors.append(item)
        for known in _known_ids(item.record):
            id_to_idx[known] = new_idx
        parsed = _parse_phivolcs_bulletin(item.record.id)
        if parsed is not None:
            bulletin_to_indices.setdefault(parsed[0], []).append(new_idx)

    return survivors


def _find_cross_source_pairs(
    records: Sequence[EarthquakeRecord],
) -> list[tuple[float, int, int]]:
    timed_indices = [idx for idx, rec in enumerate(records) if rec.time_ms is not None]
    timed_indices.sort(key=lambda idx: records[idx].time_ms or 0)

    candidates: list[tuple[float, int, int]] = []
    for pos, idx_a in enumerate(timed_indices):
        rec_a = records[idx_a]
        time_a = rec_a.time_ms or 0
        for next_pos in range(pos + 1, len(timed_indices)):
            idx_b = timed_indices[next_pos]
            rec_b = records[idx_b]
            if (rec_b.time_ms or 0) - time_a > CROSS_SOURCE_TIME_WINDOW_MS:
                break
            score = cross_source_match_score(rec_a, rec_b)
            if score is not None:
                candidates.append((score, idx_a, idx_b))
    candidates.sort(key=lambda item: item[0])
    return candidates


def deduplicate_tagged_records(items: Sequence[TaggedRecord]) -> tuple[TaggedRecord, ...]:
    """Deduplicate earthquake records across feeds and sources, keeping the best per event."""
    if not items:
        return ()

    survivors = _deduplicate_by_exact_and_bulletin(items)
    if len(survivors) < 2:
        return tuple(survivors)

    candidates = _find_cross_source_pairs([item.record for item in survivors])
    if not candidates:
        return tuple(survivors)

    # Disjoint-set union constrained by source_family ensures 1-to-1 matching per source.
    parent = list(range(len(survivors)))
    families: list[set[str]] = [{source_family(item.record)} for item in survivors]

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for _, idx_a, idx_b in candidates:
        root_a = find(idx_a)
        root_b = find(idx_b)
        if root_a == root_b:
            continue
        if families[root_a] & families[root_b]:
            continue

        if record_priority(survivors[root_b].record) >= record_priority(survivors[root_a].record):
            winner = TaggedRecord(
                record=merge_earthquake_records(survivors[root_b].record, survivors[root_a].record),
                owner_index=survivors[root_b].owner_index,
            )
            parent[root_a] = root_b
            survivors[root_b] = winner
            families[root_b] |= families[root_a]
        else:
            winner = TaggedRecord(
                record=merge_earthquake_records(survivors[root_a].record, survivors[root_b].record),
                owner_index=survivors[root_a].owner_index,
            )
            parent[root_b] = root_a
            survivors[root_a] = winner
            families[root_a] |= families[root_b]

    return tuple(survivors[idx] for idx in range(len(survivors)) if find(idx) == idx)


def deduplicate_earthquakes(records: Sequence[EarthquakeRecord]) -> tuple[EarthquakeRecord, ...]:
    """Return deduplicated earthquake records ordered newest-first."""
    tagged = [TaggedRecord(record=rec, owner_index=idx) for idx, rec in enumerate(records)]
    deduped = [item.record for item in deduplicate_tagged_records(tagged)]
    deduped.sort(
        key=lambda eq: eq.time_ms if eq.time_ms is not None else -1,
        reverse=True,
    )
    return tuple(deduped)


def _match_incoming_to_existing_exact_or_bulletin(
    incoming: Sequence[TaggedRecord],
    existing: Sequence[EarthquakeRecord],
) -> dict[int, int]:
    """Map incoming index -> existing index for deterministic ID/alias/bulletin matches."""
    existing_by_id: dict[str, int] = {}
    existing_bulletins: dict[str, list[int]] = {}
    for ex_idx, ex_rec in enumerate(existing):
        for known in _known_ids(ex_rec):
            existing_by_id.setdefault(known, ex_idx)
            parsed = _parse_phivolcs_bulletin(known)
            if parsed is not None:
                existing_bulletins.setdefault(parsed[0], []).append(ex_idx)

    matches: dict[int, int] = {}
    used_existing: set[int] = set()

    for inc_idx, item in enumerate(incoming):
        matched_ex: int | None = None
        for known in _known_ids(item.record):
            cand = existing_by_id.get(known)
            if cand is not None and cand not in used_existing:
                matched_ex = cand
                break

        if matched_ex is None:
            parsed = _parse_phivolcs_bulletin(item.record.id)
            if parsed is not None:
                for cand in existing_bulletins.get(parsed[0], ()):
                    if cand not in used_existing and are_same_phivolcs_bulletin(
                        existing[cand], item.record
                    ):
                        matched_ex = cand
                        break

        if matched_ex is not None:
            matches[inc_idx] = matched_ex
            used_existing.add(matched_ex)

    return matches


def _match_incoming_to_existing_cross_source(
    incoming: Sequence[TaggedRecord],
    existing: Sequence[EarthquakeRecord],
    already_matched_inc: set[int],
    already_matched_ex: set[int],
) -> dict[int, int]:
    """Greedy 1-to-1 cross-source matching for incoming vs existing DB records."""
    timed_existing = [
        (ex_rec.time_ms or 0, ex_idx)
        for ex_idx, ex_rec in enumerate(existing)
        if ex_idx not in already_matched_ex and ex_rec.time_ms is not None
    ]
    timed_existing.sort(key=lambda pair: pair[0])
    if not timed_existing:
        return {}
    ex_times = [pair[0] for pair in timed_existing]

    candidates: list[tuple[float, int, int]] = []
    for inc_idx, item in enumerate(incoming):
        if inc_idx in already_matched_inc or item.record.time_ms is None:
            continue
        inc_time = item.record.time_ms
        min_time = inc_time - CROSS_SOURCE_TIME_WINDOW_MS
        max_time = inc_time + CROSS_SOURCE_TIME_WINDOW_MS
        start_pos = bisect_left(ex_times, min_time)
        for pos in range(start_pos, len(timed_existing)):
            ex_time, ex_idx = timed_existing[pos]
            if ex_time > max_time:
                break
            score = cross_source_match_score(item.record, existing[ex_idx])
            if score is not None:
                candidates.append((score, inc_idx, ex_idx))

    candidates.sort(key=lambda entry: entry[0])
    matches: dict[int, int] = {}
    used_inc: set[int] = set(already_matched_inc)
    used_ex: set[int] = set(already_matched_ex)

    for _, inc_idx, ex_idx in candidates:
        if inc_idx in used_inc or ex_idx in used_ex:
            continue
        matches[inc_idx] = ex_idx
        used_inc.add(inc_idx)
        used_ex.add(ex_idx)

    return matches


def reconcile_with_existing(
    incoming: Sequence[TaggedRecord],
    existing: Sequence[EarthquakeRecord],
    *,
    ignore_fields: frozenset[str] = frozenset(),
) -> ReconcilePlan:
    """Reconcile deduplicated incoming records against existing database records."""
    if not incoming:
        return ReconcilePlan(records_to_upsert=(), existing_updates=(), superseded_ids=())
    if not existing:
        return ReconcilePlan(
            records_to_upsert=tuple(incoming),
            existing_updates=(),
            superseded_ids=(),
        )

    exact_matches = _match_incoming_to_existing_exact_or_bulletin(incoming, existing)
    cross_matches = _match_incoming_to_existing_cross_source(
        incoming,
        existing,
        already_matched_inc=set(exact_matches.keys()),
        already_matched_ex=set(exact_matches.values()),
    )
    all_matches = {**exact_matches, **cross_matches}

    records_to_upsert: list[TaggedRecord] = []
    existing_updates: list[tuple[str, str | None, str | None]] = []
    superseded_ids: list[str] = []
    superseded_set: set[str] = set()
    existing_id_to_rec = {rec.id: rec for rec in existing}

    def _collect_superseded_aliases(winner: EarthquakeRecord) -> EarthquakeRecord:
        current = winner
        for known in _known_ids(winner):
            if known == winner.id or known in superseded_set:
                continue
            alias_rec = existing_id_to_rec.get(known)
            if alias_rec is not None:
                current = merge_earthquake_records(current, alias_rec)
                superseded_set.add(alias_rec.id)
                superseded_ids.append(alias_rec.id)
        return current

    for inc_idx, item in enumerate(incoming):
        ex_idx = all_matches.get(inc_idx)
        if ex_idx is None:
            merged = _collect_superseded_aliases(item.record)
            records_to_upsert.append(TaggedRecord(record=merged, owner_index=item.owner_index))
            continue

        ex_rec = existing[ex_idx]
        inc_rec = item.record

        if inc_rec.id == ex_rec.id:
            superseded_before = len(superseded_ids)
            merged = _collect_superseded_aliases(merge_earthquake_records(inc_rec, ex_rec))
            has_superseded = len(superseded_ids) > superseded_before
            if has_superseded or not _records_equal(
                merged,
                ex_rec,
                ignore_fields=ignore_fields,
            ):
                records_to_upsert.append(TaggedRecord(record=merged, owner_index=item.owner_index))
            continue

        if record_priority(inc_rec) > record_priority(ex_rec):
            merged = merge_earthquake_records(inc_rec, ex_rec)
            if ex_rec.id not in superseded_set:
                superseded_set.add(ex_rec.id)
                superseded_ids.append(ex_rec.id)
            merged = _collect_superseded_aliases(merged)
            records_to_upsert.append(TaggedRecord(record=merged, owner_index=item.owner_index))
            continue

        # Existing DB record is at least as authoritative as the duplicate incoming record.
        merged_existing = _collect_superseded_aliases(merge_earthquake_records(ex_rec, inc_rec))
        if not (
            _csv_tokens_equal(merged_existing.ids, ex_rec.ids)
            and _csv_tokens_equal(merged_existing.sources, ex_rec.sources)
        ):
            existing_updates.append((ex_rec.id, merged_existing.ids, merged_existing.sources))

    return ReconcilePlan(
        records_to_upsert=tuple(records_to_upsert),
        existing_updates=tuple(existing_updates),
        superseded_ids=tuple(superseded_ids),
    )
