"""Playwright scraper for https://earthquake.usgs.gov/earthquakes/map/ using invisible-playwright."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from invisible_playwright import InvisiblePlaywright

from .feeds import DEFAULT_FEED_ID, FeedPreset, resolve_feed_preset
from .models import DomEventSummary, ScrapeResult
from .parser import parse_dom_items, parse_geojson_payload

_LIST_READY_SELECTOR = "usgs-event-item, usgs-feed-empty"
_SCROLL_STEP_RATIO = 0.75
_MAX_SCROLL_STEPS = 200


@dataclass(frozen=True, slots=True)
class ScrapeConfig:
    """Configuration options for scraping the USGS Earthquake Map."""

    feed_id: str = DEFAULT_FEED_ID
    headless: bool = True
    seed: int | None = None
    proxy: dict[str, str] | None = None
    locale: str = "auto"
    timezone: str = ""
    humanize: bool | float = True
    include_dom: bool = True
    include_top_detail: bool = True
    timeout_ms: int = 60_000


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


class UsgsEarthquakeScraper:
    """Scraper for https://earthquake.usgs.gov/earthquakes/map/ powered by invisible-playwright."""

    def __init__(self, config: ScrapeConfig | None = None) -> None:
        self._config = config or ScrapeConfig()

    def scrape(self) -> ScrapeResult:
        """Launch patched stealth Firefox, load USGS map, and extract earthquakes."""
        preset = resolve_feed_preset(self._config.feed_id)
        target_url = preset.map_url
        captured_responses: list[Any] = []

        launcher = InvisiblePlaywright(
            seed=self._config.seed,
            headless=self._config.headless,
            proxy=self._config.proxy,
            locale=self._config.locale,
            timezone=self._config.timezone,
            humanize=self._config.humanize,
        )
        with launcher as browser:
            session_seed = launcher.seed
            page = browser.new_page()
            page.set_default_timeout(self._config.timeout_ms)
            page.set_default_navigation_timeout(self._config.timeout_ms)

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
