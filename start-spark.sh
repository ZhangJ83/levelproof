#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
docker compose -f compose.spark.yaml config --quiet
docker compose -f compose.spark.yaml up --build "$@"
