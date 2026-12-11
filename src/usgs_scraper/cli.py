"""Command-line interface for the USGS Earthquake Map scraper."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence
from urllib.parse import unquote, urlsplit

from .feeds import DEFAULT_FEED_ID, FEED_PRESETS
from .parser import serialize_csv, serialize_json
from .scraper import ScrapeConfig, UsgsEarthquakeScraper


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="usgs-scraper",
        description=(
            "Scrape https://earthquake.usgs.gov/earthquakes/map/ using "
            "oss-invisible/playwright."
        ),
    )
    parser.add_argument(
        "--feed",
        default=DEFAULT_FEED_ID,
        choices=list(FEED_PRESETS.keys()),
        help=f"USGS feed preset to scrape (default: {DEFAULT_FEED_ID}).",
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


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    config = ScrapeConfig(
        feed_id=args.feed,
        headless=not args.headed,
        seed=args.seed,
        proxy=_parse_proxy(args.proxy),
        locale=args.locale,
        timezone=args.timezone,
        humanize=not args.no_humanize,
        include_dom=not args.no_dom,
        include_top_detail=not args.no_detail,
        timeout_ms=args.timeout_ms,
    )

    scraper = UsgsEarthquakeScraper(config)
    result = scraper.scrape()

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
