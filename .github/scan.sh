#!/usr/bin/env bash
set -euo pipefail

# Trivy 0.77.0. Scan saved images without giving the scanner a Docker socket.
scanner=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
dir=${1:?pass the output directory}
mkdir -p "$dir"
cache=$(mktemp -d)
trap 'rm -rf "$cache"' EXIT
scan() {
  docker run --rm --user "$(id -u):$(id -g)" -e TRIVY_CACHE_DIR=/cache \
    -v "$dir:/images:ro" -v "$cache:/cache" "$scanner" \
    image --input "/images/$image.tar" --scanners vuln --no-progress "$@"
}
status=0
for image in app telegram-vpn; do
  docker save "parser-ci:$image" -o "$dir/$image.tar"
  scan --severity HIGH,CRITICAL --exit-code 0
  scan --skip-db-update --severity CRITICAL --ignore-unfixed --exit-code 1 || status=1
done
exit "$status"
