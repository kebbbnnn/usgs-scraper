# USGS Earthquake Map Scraper

Scraper for [`https://earthquake.usgs.gov/earthquakes/map/`](https://earthquake.usgs.gov/earthquakes/map/) built on [`oss-invisible/playwright`](https://github.com/oss-invisible/playwright) (`invisible-playwright`).

## How it works

The USGS Earthquake Map is an Angular single-page application backed by live GeoJSON feeds and a virtual-scrolled event list (`cdk-virtual-scroll-viewport`).

`UsgsEarthquakeScraper`:
1. Launches `invisible-playwright` (patched stealth Firefox with humanized pointer movement and deterministic session fingerprinting via `seed`).
2. Intercepts the live `.geojson` network responses on `https://earthquake.usgs.gov/earthquakes/map/`.
3. Optionally switches feeds directly through the **Settings** (`usgs-earthquakes-filter`) UI controls.
4. Scrolls the Angular virtual-scroll list (`usgs-event-item`) to capture rendered DOM items, and clicks the top event to capture its `usgs-details-info-box` summary.
5. Exports structured JSON or CSV.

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
```

## Running natively (Linux x86_64 / Windows x86_64)

```bash
uv sync
uv run invisible-playwright fetch
uv run usgs-scraper --feed 2.5_day --seed 42 --output output/earthquakes.json
```

## CLI options

- `--feed`: `2.5_day` (default), `all_day`, `4.5_week`, `2.5_week`, `all_week`, `significant_month`, `4.5_month`, `2.5_month`, `all_month`
- `--format`: `json` (default) or `csv`
- `--output`: output file path (prints to stdout when omitted)
- `--seed`: integer fingerprint seed for reproducible sessions
- `--proxy`: proxy URL (e.g. `socks5://user:pass@host:port`)
- `--timezone`: IANA timezone override (default: auto-derived from egress IP)
- `--locale`: BCP-47 locale override (default: `auto`)
- `--headed`, `--no-humanize`, `--no-dom`, `--no-detail`, `--timeout-ms`
- `--turso-url`: Turso (`turso.tech`) database URL (`libsql://...` or `https://...`); defaults to `TURSO_DATABASE_URL`
- `--turso-auth-token`: Turso auth token; defaults to `TURSO_AUTH_TOKEN`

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

Three tables are created automatically if missing, using `ON CONFLICT ... DO UPDATE` so duplicate records from previous runs are overwritten with the latest scraped values:
- `earthquakes` (primary key: `id`)
- `scrape_feeds` (primary key: `feed_id`)
- `dom_events` (primary key: `(feed_id, title, time_text)`)

## Tests

Run unit tests and live end-to-end tests inside the container:

```bash
docker run --rm --platform linux/amd64 --entrypoint uv usgs-scraper:dev run --no-sync pytest -v
```
