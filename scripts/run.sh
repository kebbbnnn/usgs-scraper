#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

"${SCRIPT_DIR}/setup-linux.sh"

export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
exec uv run --project "${REPO_ROOT}" --no-sync usgs-scraper "$@"
