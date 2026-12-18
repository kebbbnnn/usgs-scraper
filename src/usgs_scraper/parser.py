"""Pure parsing and serialization helpers for USGS and PHIVOLCS earthquake data."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import urljoin, urlsplit

from .feeds import PHIVOLCS_BASE_URL
from .models import (
    DomEventSummary,
    EarthquakeRecord,
    FeedMetadata,
    MultiScrapeResult,
    ScrapeResult,
)

_PHILIPPINE_TZ = timezone(timedelta(hours=8))
_PHIVOLCS_TIME_FORMATS: tuple[str, ...] = (
    "%d %B %Y - %I:%M %p",
    "%d %b %Y - %I:%M %p",
    "%d %B %Y - %I:%M:%S %p",
    "%d %b %Y - %I:%M:%S %p",
)
_SIGNIFICANT_MAGNITUDE_THRESHOLD = 4.5
_WHITESPACE_RE = re.compile(r"\s+")
_PHIVOLCS_MONTH_YEAR_RE = re.compile(
    r"^(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}$",
    re.IGNORECASE,
)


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


def _normalize_space(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.replace("\xa0", " ")).strip()


@dataclass(slots=True)
class _HtmlCell:
    text_parts: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return _normalize_space("".join(self.text_parts))


class _HtmlTableParser(HTMLParser):
    """Minimal stdlib HTML table extractor preserving cell text and anchor hrefs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[_HtmlCell]]] = []
        self._table_stack: list[list[list[_HtmlCell]]] = []
        self._row_stack: list[list[_HtmlCell]] = []
        self._cell_stack: list[_HtmlCell] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if lower == "table":
            table: list[list[_HtmlCell]] = []
            self.tables.append(table)
            self._table_stack.append(table)
        elif lower == "tr" and self._table_stack:
            row: list[_HtmlCell] = []
            self._table_stack[-1].append(row)
            self._row_stack.append(row)
        elif lower in ("td", "th") and self._row_stack:
            cell = _HtmlCell()
            self._row_stack[-1].append(cell)
            self._cell_stack.append(cell)
        elif lower == "a" and self._cell_stack:
            for key, value in attrs:
                if key.lower() == "href" and value:
                    self._cell_stack[-1].links.append(value)
        elif lower == "br" and self._cell_stack:
            self._cell_stack[-1].text_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("script", "style"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if lower in ("td", "th") and self._cell_stack:
            self._cell_stack.pop()
        elif lower == "tr" and self._row_stack:
            self._row_stack.pop()
        elif lower == "table" and self._table_stack:
            self._table_stack.pop()

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and self._cell_stack:
            self._cell_stack[-1].text_parts.append(data)


def parse_phivolcs_datetime(text: str) -> tuple[int | None, str | None]:
    """Parse a PHIVOLCS Philippine Time (UTC+08:00) string into (time_ms, time_iso)."""
    cleaned = _normalize_space(text)
    if not cleaned:
        return None, None
    for fmt in _PHIVOLCS_TIME_FORMATS:
        try:
            dt_pht = datetime.strptime(cleaned, fmt).replace(tzinfo=_PHILIPPINE_TZ)
        except ValueError:
            continue
        dt_utc = dt_pht.astimezone(timezone.utc)
        return int(round(dt_utc.timestamp() * 1000)), dt_utc.isoformat()
    return None, None


def _resolve_phivolcs_href(raw_href: str | None, base_url: str) -> str | None:
    if not raw_href:
        return None
    normalized = raw_href.strip().replace("\\", "/")
    if not normalized:
        return None
    # Monthly archive pages sometimes emit leading backslash before relative segments (e.g. \..\..\2026_...).
    if normalized.startswith(("/../", "/./")):
        normalized = normalized.lstrip("/")
    return urljoin(base_url, normalized)


def _is_phivolcs_header_row(cells: list[_HtmlCell]) -> bool:
    if len(cells) < 6:
        return False
    headers = [cell.text.lower() for cell in cells[:6]]
    return (
        "date" in headers[0]
        and "lat" in headers[1]
        and "lon" in headers[2]
        and "depth" in headers[3]
        and "mag" in headers[4]
        and "location" in headers[5]
    )


def _phivolcs_event_code(detail_url: str | None) -> str | None:
    if not detail_url:
        return None
    filename = urlsplit(detail_url).path.rsplit("/", 1)[-1]
    if not filename:
        return None
    if "." in filename:
        filename = filename.rsplit(".", 1)[0]
    return filename or None


def _compute_bbox(records: Iterable[EarthquakeRecord]) -> tuple[float, ...] | None:
    lons: list[float] = []
    lats: list[float] = []
    depths: list[float] = []
    for rec in records:
        if rec.longitude is not None:
            lons.append(rec.longitude)
        if rec.latitude is not None:
            lats.append(rec.latitude)
        if rec.depth_km is not None:
            depths.append(rec.depth_km)
    if not lons or not lats:
        return None
    min_depth = min(depths) if depths else 0.0
    max_depth = max(depths) if depths else 0.0
    return (min(lons), min(lats), min_depth, max(lons), max(lats), max_depth)


def parse_phivolcs_html(
    html: str,
    *,
    base_url: str = PHIVOLCS_BASE_URL,
    feed_title: str | None = None,
) -> tuple[FeedMetadata, tuple[EarthquakeRecord, ...], tuple[DomEventSummary, ...]]:
    """Parse a PHIVOLCS earthquake HTML page into metadata, records, and DOM summaries."""
    table_parser = _HtmlTableParser()
    table_parser.feed(html)
    table_parser.close()

    data_table: list[list[_HtmlCell]] | None = None
    month_heading: str | None = None
    for table in table_parser.tables:
        if len(table) == 1 and len(table[0]) == 1:
            candidate = table[0][0].text
            if _PHIVOLCS_MONTH_YEAR_RE.match(candidate):
                month_heading = candidate
        if table and _is_phivolcs_header_row(table[0]):
            data_table = table
            break

    if data_table is None:
        raise RuntimeError(
            f"Could not locate PHIVOLCS earthquake table at {base_url}."
        )

    records: list[EarthquakeRecord] = []
    dom_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for row in data_table[1:]:
        if len(row) < 6:
            continue
        date_text = row[0].text
        lat_text = row[1].text
        lon_text = row[2].text
        depth_text = row[3].text
        mag_text = row[4].text
        location_text = row[5].text

        if not date_text and not location_text:
            continue

        raw_href = row[0].links[0] if row[0].links else None
        detail_url = _resolve_phivolcs_href(raw_href, base_url)
        code = _phivolcs_event_code(detail_url)
        if code:
            event_id = f"phivolcs_{code}"
        else:
            digest = hashlib.sha1(
                f"{date_text}|{lat_text}|{lon_text}|{depth_text}|{mag_text}|{location_text}".encode(
                    "utf-8"
                )
            ).hexdigest()[:16]
            event_id = f"phivolcs_{digest}"

        if event_id in seen_ids:
            continue
        seen_ids.add(event_id)

        time_ms, time_iso = parse_phivolcs_datetime(date_text)
        latitude = _as_float(lat_text)
        longitude = _as_float(lon_text)
        depth_km = _as_float(depth_text)
        magnitude = _as_float(mag_text)
        place = _as_str(location_text)

        if magnitude is not None and place:
            mag_display = mag_text or f"{magnitude:.1f}"
            title = f"M {mag_display} - {place}"
        elif place:
            title = place
        else:
            title = event_id

        records.append(
            EarthquakeRecord(
                id=event_id,
                title=title,
                place=place,
                magnitude=magnitude,
                mag_type=None,
                time_ms=time_ms,
                time_iso=time_iso,
                updated_ms=None,
                updated_iso=None,
                longitude=longitude,
                latitude=latitude,
                depth_km=depth_km,
                url=detail_url,
                detail_url=detail_url,
                status=None,
                tsunami=None,
                significance=None,
                felt=None,
                cdi=None,
                mmi=None,
                alert=None,
                net="phivolcs",
                code=code,
                ids=f",{event_id},",
                sources=",phivolcs,",
                types=",origin,bulletin," if detail_url else ",origin,",
                nst=None,
                dmin=None,
                rms=None,
                gap=None,
                event_type="earthquake",
            )
        )

        aside = f"{depth_km:g} km" if depth_km is not None else (f"{depth_text} km" if depth_text else "")
        dom_items.append(
            {
                "callout": mag_text,
                "title": location_text,
                "time_text": date_text,
                "aside": aside,
                "is_significant": magnitude is not None and magnitude >= _SIGNIFICANT_MAGNITUDE_THRESHOLD,
            }
        )

    resolved_title = feed_title or "PHIVOLCS Latest Earthquake Information"
    if month_heading and month_heading.lower() not in resolved_title.lower():
        resolved_title = f"{resolved_title} ({month_heading})"

    metadata = FeedMetadata(
        title=resolved_title,
        url=base_url,
        api="phivolcs-html",
        status=200,
        count=len(records),
        generated_ms=None,
        generated_iso=None,
        bbox=_compute_bbox(records),
    )
    return metadata, tuple(records), parse_dom_items(dom_items)


def parse_phivolcs_detail_html(
    html: str,
    *,
    detail_url: str,
    fallback_heading: str | None = None,
) -> dict[str, Any]:
    """Parse a PHIVOLCS earthquake bulletin detail page into selected_detail format."""
    table_parser = _HtmlTableParser()
    table_parser.feed(html)
    table_parser.close()

    rows: list[str] = []
    trailing_notes: list[str] = []
    heading: str | None = None
    for table in table_parser.tables:
        for row in table:
            cells = [cell.text for cell in row if cell.text]
            if not cells:
                continue
            if heading is None and any("EARTHQUAKE INFORMATION" in c.upper() for c in cells):
                joined = " ".join(cells)
                match = re.search(r"EARTHQUAKE INFORMATION NO\.\s*:\s*\d+", joined, re.IGNORECASE)
                heading = match.group(0) if match else joined
                continue
            if len(cells) >= 2 and cells[0].endswith(":"):
                label = cells[0].rstrip(":").strip()
                value = " ".join(cells[1:]).strip()
                rows.append(f"{label}: {value}" if value else label)
            else:
                text = " ".join(cells)
                if text.startswith("IMPORTANT "):
                    trailing_notes.append(text)
                elif cells[0].endswith(":"):
                    rows.append(cells[0].rstrip(":").strip())
                else:
                    rows.append(text)

    rows.extend(trailing_notes)

    return {
        "heading": heading or fallback_heading,
        "event_page_path": urlsplit(detail_url).path or detail_url,
        "rows": rows,
    }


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


def serialize_json(
    result: ScrapeResult | MultiScrapeResult,
    *,
    indent: int = 2,
) -> str:
    """Serialize a ScrapeResult or MultiScrapeResult as formatted JSON."""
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
