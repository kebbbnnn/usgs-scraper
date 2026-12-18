"""Playwright scrapers for USGS and PHIVOLCS earthquake feeds using invisible-playwright."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from invisible_playwright import InvisiblePlaywright

from .feeds import (
    DEFAULT_SOURCE_ID,
    SOURCE_PHIVOLCS,
    SOURCE_USGS,
    FeedPreset,
    default_feed_for_source,
    normalize_source_id,
    resolve_feed_preset,
    resolve_phivolcs_feed,
)
from .models import DomEventSummary, MultiScrapeResult, ScrapeResult
from .parser import (
    parse_dom_items,
    parse_geojson_payload,
    parse_phivolcs_detail_html,
    parse_phivolcs_html,
)

_LIST_READY_SELECTOR = "usgs-event-item, usgs-feed-empty"
_PHIVOLCS_TABLE_READY_JS = """() => {
    const bodyText = document.body?.innerText || "";
    if (bodyText.includes("This transfer is blocked")) return "blocked";
    const headers = Array.from(document.querySelectorAll("table th"));
    const ready = headers.some(th => /date\\s*-\\s*time/i.test(th.innerText || ""));
    return ready ? "ready" : false;
}"""
_SCROLL_STEP_RATIO = 0.75
_MAX_SCROLL_STEPS = 200


@dataclass(frozen=True, slots=True)
class ScrapeConfig:
    """Configuration options for scraping USGS or PHIVOLCS earthquake feeds."""

    feed_id: str | None = None
    headless: bool = True
    seed: int | None = None
    proxy: dict[str, str] | None = None
    locale: str = "auto"
    timezone: str = ""
    humanize: bool | float = True
    include_dom: bool = True
    include_top_detail: bool = True
    timeout_ms: int = 60_000
    source: str = DEFAULT_SOURCE_ID

    @property
    def effective_feed_id(self) -> str:
        """Return explicit feed_id or the default feed for the configured source."""
        if self.feed_id is not None:
            return self.feed_id
        return default_feed_for_source(self.source)


_DOM_EXTRACT_JS = """() => {
    return Array.from(document.querySelectorAll("usgs-event-item")).map(el => ({
        callout: el.querySelector(".callout")?.innerText?.trim() || "",
        title: el.querySelector(".header")?.innerText?.trim() || "",
        time_text: el.querySelector(".time")?.innerText?.trim() || "",
        aside: el.querySelector(".aside")?.innerText?.trim() || "",
        is_significant: !!el.querySelector(".event-item.significant, .event-item.big"),
    }));
}"""

_DETAIL_EXTRACT_JS = """() => {
    const box = document.querySelector("usgs-details-info-box");
    if (!box) return null;
    const heading = box.querySelector("#event-details-heading")?.innerText?.trim() || null;
    const link = box.querySelector("a.details-card__event-link")?.getAttribute("href") || null;
    const rows = Array.from(box.querySelectorAll(".property-grid__row")).map(row =>
        row.innerText.trim()
    );
    return { heading, event_page_path: link, rows };
}"""


def _collect_dom_events(page: Any) -> tuple[DomEventSummary, ...]:
    """Scroll the virtual-scroll list to collect all rendered DOM event items."""
    collected: list[dict[str, Any]] = []
    viewport = page.locator("cdk-virtual-scroll-viewport").first
    if viewport.count() == 0:
        return parse_dom_items(page.evaluate(_DOM_EXTRACT_JS))

    metrics = page.evaluate("""() => {
        const vp = document.querySelector("cdk-virtual-scroll-viewport");
        return vp ? { scrollHeight: vp.scrollHeight, clientHeight: vp.clientHeight } : null;
    }""")
    if not metrics:
        return parse_dom_items(page.evaluate(_DOM_EXTRACT_JS))

    scroll_height = max(int(metrics["scrollHeight"]), 0)
    client_height = max(int(metrics["clientHeight"]), 1)
    step = max(int(client_height * _SCROLL_STEP_RATIO), 200)

    position = 0
    steps = 0
    while steps < _MAX_SCROLL_STEPS:
        page.evaluate(
            "(y) => { const vp = document.querySelector('cdk-virtual-scroll-viewport'); if (vp) vp.scrollTop = y; }",
            position,
        )
        page.wait_for_timeout(120)
        collected.extend(page.evaluate(_DOM_EXTRACT_JS))
        if position + client_height >= scroll_height:
            break
        position += step
        steps += 1

    # Reset viewport to top so subsequent interactions can click the first item cleanly.
    page.evaluate(
        "() => { const vp = document.querySelector('cdk-virtual-scroll-viewport'); if (vp) vp.scrollTop = 0; }"
    )
    page.wait_for_timeout(120)
    return parse_dom_items(collected)


def _extract_top_detail(page: Any, timeout_ms: int) -> dict[str, Any] | None:
    """Click the first earthquake in the list and read its details card."""
    items = page.locator("usgs-event-item")
    if items.count() == 0:
        return None
    items.first.click(timeout=timeout_ms)
    page.wait_for_selector("usgs-details-info-box article", timeout=timeout_ms)
    return page.evaluate(_DETAIL_EXTRACT_JS)


def _read_geojson_from_response(response: Any) -> dict[str, Any] | None:
    """Decode JSON from an intercepted response, returning None on transport error."""
    try:
        return response.json()
    except Exception:
        return None


def _build_launcher(config: ScrapeConfig) -> InvisiblePlaywright:
    return InvisiblePlaywright(
        seed=config.seed,
        headless=config.headless,
        proxy=config.proxy,
        locale=config.locale,
        timezone=config.timezone,
        humanize=config.humanize,
    )


def _open_configured_page(browser: Any, timeout_ms: int) -> Any:
    page = browser.new_page()
    page.set_default_timeout(timeout_ms)
    page.set_default_navigation_timeout(timeout_ms)
    return page


class UsgsEarthquakeScraper:
    """Scraper for https://earthquake.usgs.gov/earthquakes/map/ powered by invisible-playwright."""

    def __init__(self, config: ScrapeConfig | None = None) -> None:
        self._config = config or ScrapeConfig(source=SOURCE_USGS)

    def scrape(self) -> ScrapeResult:
        """Launch patched stealth Firefox, load USGS map, and extract earthquakes."""
        launcher = _build_launcher(self._config)
        with launcher as browser:
            session_seed = launcher.seed
            page = _open_configured_page(browser, self._config.timeout_ms)
            try:
                return self.scrape_page(page, session_seed)
            finally:
                page.close()

    def scrape_page(self, page: Any, session_seed: int) -> ScrapeResult:
        """Scrape USGS Earthquake Map using an already-opened Playwright page."""
        preset = resolve_feed_preset(self._config.effective_feed_id)
        target_url = preset.map_url
        captured_responses: list[Any] = []

        def on_response(response: Any) -> None:
            if preset.filename in response.url and response.ok:
                captured_responses.append(response)

        page.on("response", on_response)
        page.goto(
            target_url,
            wait_until="domcontentloaded",
            timeout=self._config.timeout_ms,
        )
        page.wait_for_selector(_LIST_READY_SELECTOR, timeout=self._config.timeout_ms)
        page.wait_for_timeout(400)

        payload = self._resolve_payload(page, preset, captured_responses)
        dom_events = _collect_dom_events(page) if self._config.include_dom else ()
        selected_detail = (
            _extract_top_detail(page, self._config.timeout_ms)
            if self._config.include_top_detail
            else None
        )

        metadata, records = parse_geojson_payload(payload)
        return ScrapeResult(
            source=SOURCE_USGS,
            source_url=target_url,
            scraped_at_iso=datetime.now(timezone.utc).isoformat(),
            seed=session_seed,
            feed_id=preset.id,
            feed_url=preset.url,
            metadata=metadata,
            earthquakes=records,
            dom_events=dom_events,
            selected_detail=selected_detail,
        )

    def _resolve_payload(
        self,
        page: Any,
        preset: FeedPreset,
        captured_responses: list[Any],
    ) -> dict[str, Any]:
        """Retrieve the active GeoJSON feed from intercepted network traffic or browser fetch."""
        for response in captured_responses:
            payload = _read_geojson_from_response(response)
            if payload is not None:
                return payload

        # Fallback: fetch within the authenticated browser context if Juggler's
        # getResponseBody fails on compressed (br) streams.
        fetched = page.evaluate(
            """async ({ url, timeoutMs }) => {
                const resp = await fetch(url, { signal: AbortSignal.timeout(timeoutMs) });
                if (!resp.ok) throw new Error(`HTTP ${resp.status} for ${url}`);
                return await resp.json();
            }""",
            {"url": preset.url, "timeoutMs": self._config.timeout_ms},
        )
        if not isinstance(fetched, dict):
            raise RuntimeError(
                f"Did not capture GeoJSON feed '{preset.url}' from {preset.map_url}"
            )
        return fetched


class PhivolcsEarthquakeScraper:
    """Scraper for https://earthquake.phivolcs.dost.gov.ph/ powered by invisible-playwright."""

    def __init__(self, config: ScrapeConfig | None = None) -> None:
        self._config = config or ScrapeConfig(source=SOURCE_PHIVOLCS)

    def scrape(self) -> ScrapeResult:
        """Launch patched stealth Firefox, load PHIVOLCS earthquake table, and parse events."""
        launcher = _build_launcher(self._config)
        with launcher as browser:
            session_seed = launcher.seed
            page = _open_configured_page(browser, self._config.timeout_ms)
            try:
                return self.scrape_page(page, session_seed)
            finally:
                page.close()

    def scrape_page(self, page: Any, session_seed: int) -> ScrapeResult:
        """Scrape PHIVOLCS earthquake table using an already-opened Playwright page."""
        feed = resolve_phivolcs_feed(self._config.effective_feed_id)
        target_url = feed.url

        page.goto(
            target_url,
            wait_until="domcontentloaded",
            timeout=self._config.timeout_ms,
        )
        handle = page.wait_for_function(
            _PHIVOLCS_TABLE_READY_JS,
            timeout=self._config.timeout_ms,
        )
        if handle.json_value() == "blocked":
            raise RuntimeError(f"PHIVOLCS blocked request to {target_url}")

        html = page.content()
        metadata, records, dom_events = parse_phivolcs_html(
            html,
            base_url=target_url,
            feed_title=feed.label,
        )

        selected_detail: dict[str, Any] | None = None
        if self._config.include_top_detail and records and records[0].detail_url:
            detail_url = records[0].detail_url
            page.goto(
                detail_url,
                wait_until="domcontentloaded",
                timeout=self._config.timeout_ms,
            )
            selected_detail = parse_phivolcs_detail_html(
                page.content(),
                detail_url=detail_url,
                fallback_heading=records[0].title,
            )

        return ScrapeResult(
            source=SOURCE_PHIVOLCS,
            source_url=target_url,
            scraped_at_iso=datetime.now(timezone.utc).isoformat(),
            seed=session_seed,
            feed_id=feed.id,
            feed_url=feed.url,
            metadata=metadata,
            earthquakes=records,
            dom_events=dom_events if self._config.include_dom else (),
            selected_detail=selected_detail,
        )


def create_scraper(
    config: ScrapeConfig | None = None,
) -> UsgsEarthquakeScraper | PhivolcsEarthquakeScraper:
    """Instantiate the scraper implementation matching ``config.source``."""
    cfg = config or ScrapeConfig()
    source = normalize_source_id(cfg.source)
    if source == SOURCE_PHIVOLCS:
        return PhivolcsEarthquakeScraper(cfg)
    return UsgsEarthquakeScraper(cfg)


class MultiSourceScraper:
    """Scrape multiple earthquake data sources inside a single browser session."""

    def __init__(self, configs: Sequence[ScrapeConfig]) -> None:
        if not configs:
            raise ValueError("MultiSourceScraper requires at least one ScrapeConfig.")
        self._configs = tuple(configs)

    def scrape(self) -> MultiScrapeResult:
        """Launch one stealth browser session and scrape each configured source sequentially."""
        browser_config = self._configs[0]
        launcher = _build_launcher(browser_config)
        results: list[ScrapeResult] = []
        sources: list[str] = []

        with launcher as browser:
            session_seed = launcher.seed
            for cfg in self._configs:
                source = normalize_source_id(cfg.source)
                sources.append(source)
                scraper = create_scraper(cfg)
                page = _open_configured_page(browser, cfg.timeout_ms)
                try:
                    results.append(scraper.scrape_page(page, session_seed))
                finally:
                    page.close()

        return MultiScrapeResult(
            sources=tuple(sources),
            scraped_at_iso=datetime.now(timezone.utc).isoformat(),
            seed=session_seed,
            results=tuple(results),
        )
