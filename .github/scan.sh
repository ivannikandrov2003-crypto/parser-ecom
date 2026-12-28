#!/usr/bin/env bash
set -euo pipefail

# Trivy 0.77.0. Scan saved images without giving the scanner a Docker socket.
scanner=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
dir=${1:?pass the output directory}
mkdir -p "$dir"
cache=$(mktemp -d)
trap 'rm -rf "$cache"' EXIT
for image in app telegram-vpn; do
  docker save "parser-ci:$image" -o "$dir/$image.tar"
  docker run --rm -v "$dir:/images:ro" -v "$cache:/root/.cache/trivy" "$scanner" \
    image --input "/images/$image.tar" --scanners vuln --no-progress \
    --severity HIGH,CRITICAL --exit-code 0
  docker run --rm -v "$dir:/images:ro" -v "$cache:/root/.cache/trivy" "$scanner" \
    image --input "/images/$image.tar" --scanners vuln --no-progress --skip-db-update \
    --severity CRITICAL --ignore-unfixed --exit-code 1
done
