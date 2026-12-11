#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

WITH_DEV=0
for arg in "$@"; do
  case "${arg}" in
    --with-dev) WITH_DEV=1 ;;
    *)
      echo "Unknown option for setup-linux.sh: ${arg}" >&2
      exit 2
      ;;
  esac
done

assert_linux_x86_64() {
  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"
  if [[ "${os}" != "Linux" || "${arch}" != "x86_64" ]]; then
    echo "Error: native setup requires Linux x86_64 (detected ${os}/${arch})." >&2
    echo "Use ${REPO_ROOT}/scripts/run-docker.sh on this platform instead." >&2
    exit 1
  fi
}

run_privileged() {
  if [[ "${EUID}" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    echo "Error: root or sudo is required to install missing system packages: $*" >&2
    exit 1
  fi
}

is_pkg_installed() {
  dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q "install ok installed"
}

is_spec_installed() {
  local spec="$1"
  local pkg
  IFS='|' read -ra candidates <<< "${spec}"
  for pkg in "${candidates[@]}"; do
    if is_pkg_installed "${pkg}"; then
      return 0
    fi
  done
  return 1
}

resolve_spec_package() {
  local spec="$1"
  local pkg
  IFS='|' read -ra candidates <<< "${spec}"
  for pkg in "${candidates[@]}"; do
    if apt-cache show "${pkg}" >/dev/null 2>&1; then
      echo "${pkg}"
      return 0
    fi
  done
  echo "${candidates[-1]}"
}

install_system_deps() {
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "Warning: apt-get not found; assuming system dependencies and xvfb are already installed." >&2
    return 0
  fi

  # "t64|non-t64" pairs keep Ubuntu 24.04+ and Ubuntu 22.04 uniform and idempotent.
  local package_specs=(
    ca-certificates
    curl
    fonts-liberation
    "libasound2t64|libasound2"
    "libatk-bridge2.0-0t64|libatk-bridge2.0-0"
    "libatk1.0-0t64|libatk1.0-0"
    libcairo2
    "libcups2t64|libcups2"
    libdbus-1-3
    libdbus-glib-1-2
    libdrm2
    libexpat1
    libfontconfig1
    libgbm1
    libgdk-pixbuf-2.0-0
    "libglib2.0-0t64|libglib2.0-0"
    "libgtk-3-0t64|libgtk-3-0"
    libnspr4
    libnss3
    libpango-1.0-0
    libpangocairo-1.0-0
    libx11-6
    libx11-xcb1
    libxcb1
    libxcomposite1
    libxdamage1
    libxext6
    libxfixes3
    libxkbcommon0
    libxrandr2
    libxrender1
    libxshmfence1
    "libxt6t64|libxt6"
    xvfb
  )

  local missing_specs=()
  local spec
  for spec in "${package_specs[@]}"; do
    if ! is_spec_installed "${spec}"; then
      missing_specs+=("${spec}")
    fi
  done

  if [[ "${#missing_specs[@]}" -eq 0 ]]; then
    return 0
  fi

  echo "Installing missing system dependencies for invisible-playwright..." >&2
  run_privileged env DEBIAN_FRONTEND=noninteractive apt-get update -qq

  local to_install=()
  for spec in "${missing_specs[@]}"; do
    to_install+=("$(resolve_spec_package "${spec}")")
  done

  run_privileged env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${to_install[@]}"
}

ensure_uv() {
  export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
  if ! command -v uv >/dev/null 2>&1; then
    echo "Installing uv..." >&2
    curl -LsSf https://astral.sh/uv/install.sh | sh >&2
  fi
  if [[ -n "${GITHUB_PATH:-}" ]]; then
    echo "${HOME}/.local/bin" >> "${GITHUB_PATH}"
  fi
}

sync_project() {
  local sync_args=(--project "${REPO_ROOT}")
  if [[ -f "${REPO_ROOT}/uv.lock" ]]; then
    sync_args+=(--locked)
  fi
  if [[ "${WITH_DEV}" -eq 0 ]]; then
    sync_args+=(--no-dev)
  fi
  uv sync "${sync_args[@]}" >&2
}

fetch_browser_assets() {
  uv run --project "${REPO_ROOT}" --no-sync invisible-playwright fetch >/dev/null
  uv run --project "${REPO_ROOT}" --no-sync python -c \
    "from invisible_core._geoip_db import ensure_geoip_mmdb; ensure_geoip_mmdb()"
}

main() {
  assert_linux_x86_64
  install_system_deps
  ensure_uv
  sync_project
  fetch_browser_assets
}

main "$@"
