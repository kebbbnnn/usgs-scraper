#!/usr/bin/env bash
set -euo pipefail

IMAGE_TAG="${USGS_SCRAPER_IMAGE:-usgs-scraper:dev}"
OUTPUT_DIR="${PWD}/output"

mkdir -p "${OUTPUT_DIR}"

if ! docker image inspect "${IMAGE_TAG}" >/dev/null 2>&1; then
  docker build --platform linux/amd64 -t "${IMAGE_TAG}" .
fi

docker run --rm --platform linux/amd64 --shm-size=512m \
  -v "${OUTPUT_DIR}:/app/output" \
  "${IMAGE_TAG}" \
  "$@"
