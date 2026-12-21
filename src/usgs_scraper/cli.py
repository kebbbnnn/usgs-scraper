"""Command-line interface for the USGS and PHIVOLCS earthquake scraper."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import unquote, urlsplit

from .feeds import (
    DEFAULT_FEED_ID,
    DEFAULT_SOURCE_ID,
    FEED_PRESETS,
    SOURCE_ALL,
    SOURCE_PHIVOLCS,
    SUPPORTED_SOURCES,
    resolve_feeds_for_sources,
    resolve_sources,
)
from .models import MultiScrapeResult
from .parser import serialize_csv, serialize_json
from .scraper import (
    MultiSourceScraper,
    PhivolcsEarthquakeScraper,
    ScrapeConfig,
    UsgsEarthquakeScraper,
)
from .turso import TursoConfig, TursoStore


class _AppendSourceAction(argparse.Action):
    """Collect repeatable --source flags while keeping a clean string default."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        collected: list[str] = list(getattr(namespace, "_explicit_sources", []))
        collected.append(str(values))
        setattr(namespace, "_explicit_sources", collected)
        setattr(namespace, self.dest, ",".join(collected))


class _TrackExplicitFeedAction(argparse.Action):
    """Store --feed while recording whether the user supplied it explicitly."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, "_feed_explicit", True)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="usgs-scraper",
        description=(
            "Scrape earthquake data from USGS "
            "(https://earthquake.usgs.gov/earthquakes/map/) and/or PHIVOLCS "
            "(https://earthquake.phivolcs.dost.gov.ph/) using oss-invisible/playwright."
        ),
    )
    parser.add_argument(
        "--source",
        action=_AppendSourceAction,
        default=DEFAULT_SOURCE_ID,
        help=(
            f"Earthquake data source(s) to scrape: {', '.join((*SUPPORTED_SOURCES, SOURCE_ALL))}, "
            f"comma-separated, or repeatable --source (default: {DEFAULT_SOURCE_ID})."
        ),
    )
    parser.add_argument(
        "--feed",
        action=_TrackExplicitFeedAction,
        default=DEFAULT_FEED_ID,
        help=(
            f"Feed preset to scrape. USGS presets: {', '.join(FEED_PRESETS)} "
            f"(default: {DEFAULT_FEED_ID}). PHIVOLCS feeds: latest (default) or YYYY-MM "
            "(e.g. 2026-11). For multiple sources, omit --feed or pass <source>:<feed> "
            "pairs (e.g. usgs:4.5_week,phivolcs:latest)."
        ),
    )
    parser.add_argument(
        "--format",
        choices=("json", "csv"),
        default="json",
        help="Output serialization format (default: json).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output file path. Writes to stdout when omitted.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional deterministic fingerprint seed for invisible-playwright.",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="Optional proxy server URL (e.g. socks5://user:pass@host:port).",
    )
    parser.add_argument(
        "--timezone",
        default="",
        help="IANA timezone override (default: auto-derived from egress IP).",
    )
    parser.add_argument(
        "--locale",
        default="auto",
        help="BCP-47 locale override (default: auto).",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run with a visible browser window instead of virtual-display headless mode.",
    )
    parser.add_argument(
        "--no-humanize",
        action="store_true",
        help="Disable humanized Bezier-curve mouse movements.",
    )
    parser.add_argument(
        "--no-dom",
        action="store_true",
        help="Skip virtual-scroll DOM event collection.",
    )
    parser.add_argument(
        "--no-detail",
        action="store_true",
        help="Skip clicking the top event to capture the details card.",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=60_000,
        help="Navigation and element wait timeout in milliseconds (default: 60000).",
    )
    parser.add_argument(
        "--turso-url",
        default=None,
        help=(
            "Optional Turso database URL (libsql://... or https://...). "
            "Defaults to TURSO_DATABASE_URL when set."
        ),
    )
    parser.add_argument(
        "--turso-auth-token",
        default=None,
        help=(
            "Optional Turso auth token. "
            "Defaults to TURSO_AUTH_TOKEN when set."
        ),
    )
    parser.add_argument(
        "--no-turso-dom",
        action="store_true",
        help="Skip persisting dom_events rows to Turso while keeping them in JSON/CSV output.",
    )
    parser.add_argument(
        "--turso-ignore-volatile-fields",
        action="store_true",
        help=(
            "Skip rewriting Turso earthquake rows when only volatile telemetry fields "
            "(updated_ms, updated_iso, significance, felt, cdi, mmi, nst, dmin, rms, gap) change."
        ),
    )
    parser.add_argument(
        "--turso-earthquakes-only",
        action="store_true",
        help="Only persist records with event_type == 'earthquake' to Turso.",
    )
    parser.add_argument(
        "--turso-min-magnitude",
        type=float,
        default=None,
        help="Only persist records at or above this magnitude to Turso.",
    )
    return parser


def _parse_proxy(raw_proxy: str | None) -> dict[str, str] | None:
    if not raw_proxy:
        return None
    parts = urlsplit(raw_proxy)
    if parts.username is None and parts.password is None:
        return {"server": raw_proxy}
    hostport = parts.hostname or ""
    if parts.port is not None:
        hostport = f"{hostport}:{parts.port}"
    proxy: dict[str, str] = {"server": f"{parts.scheme}://{hostport}"}
    if parts.username is not None:
        proxy["username"] = unquote(parts.username)
    if parts.password is not None:
        proxy["password"] = unquote(parts.password)
    return proxy


def _resolve_turso_config(
    raw_url: str | None,
    raw_token: str | None,
    *,
    persist_dom_events: bool = True,
    ignore_volatile_fields: bool = False,
    earthquakes_only: bool = False,
    min_magnitude: float | None = None,
) -> TursoConfig | None:
    url = (raw_url if raw_url is not None else os.environ.get("TURSO_DATABASE_URL") or "").strip()
    token = (raw_token if raw_token is not None else os.environ.get("TURSO_AUTH_TOKEN") or "").strip()
    if not url:
        if token:
            raise ValueError(
                "Turso auth token was provided without --turso-url or TURSO_DATABASE_URL."
            )
        return None
    return TursoConfig(
        url=url,
        auth_token=token or None,
        persist_dom_events=persist_dom_events,
        ignore_volatile_fields=ignore_volatile_fields,
        earthquakes_only=earthquakes_only,
        min_magnitude=min_magnitude,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    raw_feed = str(args.feed) if getattr(args, "_feed_explicit", False) else None
    try:
        sources = resolve_sources(args.source)
        feed_map = resolve_feeds_for_sources(sources, raw_feed)
        turso_config = _resolve_turso_config(
            args.turso_url,
            args.turso_auth_token,
            persist_dom_events=not args.no_turso_dom,
            ignore_volatile_fields=args.turso_ignore_volatile_fields,
            earthquakes_only=args.turso_earthquakes_only,
            min_magnitude=args.turso_min_magnitude,
        )
    except ValueError as exc:
        parser.error(str(exc))

    proxy = _parse_proxy(args.proxy)
    configs = [
        ScrapeConfig(
            source=source,
            feed_id=feed_map[source],
            headless=not args.headed,
            seed=args.seed,
            proxy=proxy,
            locale=args.locale,
            timezone=args.timezone,
            humanize=not args.no_humanize,
            include_dom=not args.no_dom,
            include_top_detail=not args.no_detail,
            timeout_ms=args.timeout_ms,
        )
        for source in sources
    ]

    if len(configs) == 1:
        single_config = configs[0]
        scraper_cls = (
            PhivolcsEarthquakeScraper
            if single_config.source == SOURCE_PHIVOLCS
            else UsgsEarthquakeScraper
        )
        result = scraper_cls(single_config).scrape()
    else:
        result = MultiSourceScraper(configs).scrape()

    if turso_config is not None:
        store = TursoStore(turso_config)
        if isinstance(result, MultiScrapeResult):
            summaries = store.save_results(result.results)
            total_eq = sum(s.earthquakes_written for s in summaries)
            total_dom = sum(s.dom_events_written for s in summaries)
            feeds_label = ", ".join(s.feed_id for s in summaries)
            usage = store.last_usage
            print(
                f"Saved {total_eq} earthquakes and {total_dom} DOM events to Turso "
                f"(feeds: {feeds_label}; rows_read: {usage.rows_read}, rows_written: {usage.rows_written})",
                file=sys.stderr,
            )
        else:
            summary = store.save_result(result)
            usage = store.last_usage
            print(
                f"Saved {summary.earthquakes_written} earthquakes and {summary.dom_events_written} DOM events to Turso "
                f"(feed: {summary.feed_id}; rows_read: {usage.rows_read}, rows_written: {usage.rows_written})",
                file=sys.stderr,
            )

    rendered = (
        serialize_csv(result.earthquakes)
        if args.format == "csv"
        else serialize_json(result)
    )

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(
            f"Scraped {len(result.earthquakes)} earthquakes "
            f"(DOM observed: {len(result.dom_events)}) -> {args.output}",
            file=sys.stderr,
        )
    else:
        print(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
