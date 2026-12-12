#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
IMAGE_TAG="${USGS_SCRAPER_IMAGE:-usgs-scraper:dev}"

if ! docker image inspect "${IMAGE_TAG}" >/dev/null 2>&1; then
  docker build --platform linux/amd64 -t "${IMAGE_TAG}" "${REPO_ROOT}"
fi

DOCKER_ARGS=(
  --rm
  --platform linux/amd64
  --shm-size=512m
  -v "${PWD}:/work"
  -w /work
)

# Preserve compatibility with README examples that pass --output /app/output/...
for arg in "$@"; do
  if [[ "${arg}" == /app/output* ]]; then
    mkdir -p "${PWD}/output"
    DOCKER_ARGS+=(-v "${PWD}/output:/app/output")
    break
  fi
done

if [[ -n "${GITHUB_TOKEN:-}" ]]; then
  DOCKER_ARGS+=(-e GITHUB_TOKEN)
fi

if [[ -n "${TURSO_DATABASE_URL:-}" ]]; then
  DOCKER_ARGS+=(-e TURSO_DATABASE_URL)
fi

if [[ -n "${TURSO_AUTH_TOKEN:-}" ]]; then
  DOCKER_ARGS+=(-e TURSO_AUTH_TOKEN)
fi

exec docker run "${DOCKER_ARGS[@]}" "${IMAGE_TAG}" "$@"
