# USGS & PHIVOLCS Earthquake Scraper

Scraper for [`https://earthquake.usgs.gov/earthquakes/map/`](https://earthquake.usgs.gov/earthquakes/map/) and [`https://earthquake.phivolcs.dost.gov.ph/`](https://earthquake.phivolcs.dost.gov.ph/) built on [`oss-invisible/playwright`](https://github.com/oss-invisible/playwright) (`invisible-playwright`).

## How it works

### USGS (`--source usgs`, default)
The USGS Earthquake Map is an Angular single-page application backed by live GeoJSON feeds and a virtual-scrolled event list (`cdk-virtual-scroll-viewport`).

`UsgsEarthquakeScraper`:
1. Launches `invisible-playwright` (patched stealth Firefox with humanized pointer movement and deterministic session fingerprinting via `seed`).
2. Intercepts the live `.geojson` network responses on `https://earthquake.usgs.gov/earthquakes/map/`.
3. Scrolls the Angular virtual-scroll list (`usgs-event-item`) to capture rendered DOM items, and clicks the top event to capture its `usgs-details-info-box` summary.
4. Exports structured JSON or CSV.

### PHIVOLCS (`--source phivolcs`)
The PHIVOLCS Latest Earthquake Information portal publishes current-month and monthly-archive HTML tables (`Date - Time (Philippine Time)`, coordinates, depth, magnitude, location) linked to individual earthquake information bulletins.

`PhivolcsEarthquakeScraper`:
1. Launches `invisible-playwright` to load `https://earthquake.phivolcs.dost.gov.ph/` (or a monthly archive page for `--feed YYYY-MM`).
2. Parses the earthquake table, converts Philippine Time (`UTC+08:00`) timestamps to UTC, and normalizes events into the same `EarthquakeRecord` / `ScrapeResult` schema (`net="phivolcs"`, `id="phivolcs_<bulletin>"`).
3. Optionally opens the top event's bulletin page to populate `selected_detail` (disable with `--no-detail`).

## Platform note (macOS vs Linux / Windows)

[`oss-invisible/playwright`](https://github.com/oss-invisible/playwright) only publishes prebuilt Firefox binaries for **Linux x86_64** and **Windows x86_64**.
- On **Linux x86_64** or **Windows x86_64**, you can run it natively with `uv`.
- On **macOS (Apple Silicon / Intel)**, run it inside the provided `linux/amd64` [Dockerfile](Dockerfile) via Docker / OrbStack.

## Using in GitHub Actions (external repo)

You can run `usgs-scraper` from another repository's workflow in two ways on `ubuntu-latest` (`linux/x86_64`):

### Option 1: Clone and invoke as a composite action (`action.yml`)

```yaml
jobs:
  scrape-usgs:
    runs-on: ubuntu-latest
    steps:
      - name: Clone usgs-scraper
        uses: actions/checkout@v4
        with:
          repository: <owner>/usgs-scraper
          path: usgs-scraper

      - name: Scrape USGS earthquakes
        id: scrape
        uses: ./usgs-scraper
        with:
          feed: 2.5_day
          format: json
          output: data/earthquakes.json
          seed: 42

      - name: Show summary
        run: echo "Saved ${{ steps.scrape.outputs.count }} events to ${{ steps.scrape.outputs.output-file }}"
```

Or reference it directly without a separate checkout step: `uses: <owner>/usgs-scraper@main`.

### Option 2: Clone and run via `scripts/run.sh`

`scripts/run.sh` is self-bootstrapping on Ubuntu/Debian x86_64 runners (`xvfb`, GTK/X11 dependencies, `uv`, `invisible-playwright` Firefox engine, and GeoIP DB) and preserves your current working directory so `--output` writes to your caller repository:

```yaml
      - name: Clone and run usgs-scraper
        env:
          GITHUB_TOKEN: ${{ github.token }}
        run: |
          git clone https://github.com/<owner>/usgs-scraper.git
          ./usgs-scraper/scripts/run.sh --feed 2.5_day --seed 42 --output data/earthquakes.json
```

If you prefer Docker in CI or on macOS, `./usgs-scraper/scripts/run-docker.sh --output data/earthquakes.json` also works from any caller working directory.

## Running with Docker (macOS / cross-platform)

Build the image (pre-fetches and verifies the `invisible-playwright` Firefox engine):

```bash
docker build --platform linux/amd64 -t usgs-scraper:dev .
```

Run the scraper and write JSON to `output/earthquakes.json`:

```bash
mkdir -p output
docker run --rm --platform linux/amd64 -v "$PWD/output:/app/output" usgs-scraper:dev \
  --feed 2.5_day --seed 42 --output /app/output/earthquakes.json
```

Or use the wrapper script:

```bash
./scripts/run-docker.sh --feed 4.5_week --format csv --output /app/output/quakes.csv
./scripts/run-docker.sh --source phivolcs --seed 42 --output /app/output/phivolcs_earthquakes.json
./scripts/run-docker.sh --source all --seed 42 --output /app/output/all_earthquakes.json
```

## Running natively (Linux x86_64 / Windows x86_64)

```bash
uv sync
uv run invisible-playwright fetch
uv run usgs-scraper --feed 2.5_day --seed 42 --output output/earthquakes.json
```

## CLI options

- `--source`: `usgs` (default), `phivolcs`, `all`, comma-separated (`usgs,phivolcs`), or repeated (`--source usgs --source phivolcs`)
- `--feed`:
  - USGS: `2.5_day` (default), `all_day`, `4.5_week`, `2.5_week`, `all_week`, `significant_month`, `4.5_month`, `2.5_month`, `all_month`
  - PHIVOLCS: `latest` (default) or `YYYY-MM` (2018-01 onward, e.g. `2026-11`)
  - Multi-source: omit `--feed` to use each source's default, or pass `<source>:<feed>` pairs (e.g. `--feed usgs:4.5_week,phivolcs:2026-11`)
- `--format`: `json` (default) or `csv`
- `--output`: output file path (prints to stdout when omitted)
- `--seed`: integer fingerprint seed for reproducible sessions
- `--proxy`: proxy URL (e.g. `socks5://user:pass@host:port`)
- `--timezone`: IANA timezone override (default: auto-derived from egress IP)
- `--locale`: BCP-47 locale override (default: `auto`)
- `--headed`, `--no-humanize`, `--no-dom`, `--no-detail`, `--timeout-ms`
- `--turso-url`: Turso (`turso.tech`) database URL (`libsql://...` or `https://...`); defaults to `TURSO_DATABASE_URL`
- `--turso-auth-token`: Turso auth token; defaults to `TURSO_AUTH_TOKEN`
- `--no-turso-dom`: skip persisting `dom_events` rows to Turso while keeping them in JSON/CSV output
- `--turso-ignore-volatile-fields`: skip rewriting Turso `earthquakes` rows when only volatile telemetry fields (`updated_ms`, `updated_iso`, `significance`, `felt`, `cdi`, `mmi`, `nst`, `dmin`, `rms`, `gap`) change
- `--turso-earthquakes-only`: only persist records with `event_type == "earthquake"` to Turso
- `--turso-min-magnitude`: only persist records at or above this magnitude to Turso

## Saving to Turso (`turso.tech`)

Set `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` (or pass `--turso-url` and `--turso-auth-token`) to automatically upsert scraped results into Turso:

```bash
export TURSO_DATABASE_URL="libsql://your-db-your-org.turso.io"
export TURSO_AUTH_TOKEN="your-auth-token"
uv run usgs-scraper --feed 2.5_day
```

Or with Docker (`scripts/run-docker.sh` forwards `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` automatically):

```bash
TURSO_DATABASE_URL="libsql://your-db-your-org.turso.io" \
TURSO_AUTH_TOKEN="your-auth-token" \
./scripts/run-docker.sh --feed 2.5_day
```

Three tables are created automatically if missing (`dom_events` is skipped when `--no-turso-dom` / `turso-dom: "false"` is set), using feed-level `content_hash` + `metadata_generated_ms` short-circuiting, Python-side diffing, set-based CSV token comparisons, and `ON CONFLICT ... DO UPDATE` plus cross-source/bulletin deduplication:
- `earthquakes` (primary key: `id`, indexed on `time_ms DESC` and `magnitude DESC`; legacy `idx_earthquakes_feed_id` is dropped automatically if present)
- `scrape_feeds` (primary key: `feed_id`, includes `content_hash`)
- `dom_events` (primary key: `(feed_id, title, time_text)`)

### Minimizing Turso writes in GitHub Actions

Use a `concurrency:` lock, deterministic `UTC` timezone, right-sized feed/schedule (`2.5_day` every 15 min rather than `*_month` every minute), and avoid blind retry loops on `TursoError` (Turso bills `rows_written` even on aborted/rolled-back transactions):

```yaml
concurrency:
  group: usgs-scraper-turso
  cancel-in-progress: false

on:
  schedule:
    - cron: "*/15 * * * *"

jobs:
  scrape:
    runs-on: ubuntu-latest
    steps:
      - uses: <owner>/usgs-scraper@main
        with:
          source: all
          feed: "usgs:2.5_day,phivolcs:latest"
          timezone: "UTC"
          turso-dom: "false"
          turso-ignore-volatile-fields: "true"
          turso-earthquakes-only: "true"
          turso-url: ${{ secrets.TURSO_DATABASE_URL }}
          turso-auth-token: ${{ secrets.TURSO_AUTH_TOKEN }}
```

Check the `rows_read` / `rows_written` line printed to stderr on every run to verify actual server-side Turso metering.

## Tests

Run unit tests and live end-to-end tests inside the container:

```bash
docker run --rm --platform linux/amd64 --entrypoint uv usgs-scraper:dev run --no-sync pytest -v
```
