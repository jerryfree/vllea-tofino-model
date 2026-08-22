#!/usr/bin/env bash
set -euo pipefail

container="${VLLEA_V1_MODEL_CONTAINER:-vllea-v1-reference-model}"
if ! docker container inspect "${container}" >/dev/null 2>&1; then
    echo "Container ${container} is not present"
    exit 0
fi
docker stop --time 5 "${container}" >/dev/null
docker rm "${container}" >/dev/null
echo "Removed ${container}; shared Open P4 Studio artifacts were retained"
