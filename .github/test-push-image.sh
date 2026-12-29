#!/usr/bin/env bash
set -euo pipefail
source .github/push-image.sh

# Simulate registry failures without login, network access or real delays.
docker() {
  [[ "$*" == "push $expected_image" ]] || exit 1
  attempts=$((attempts + 1))
  if (( attempts <= failures )); then
    echo 'unknown blob' >&2
    return 17
  fi
  return 0
}
sleep() { delays+=" $1"; }

check_push() {
  local expected_image="parser-ci:$1" failures=$2 attempts=0 delays="" status=0
  push_image "$expected_image" || status=$?
  [[ "$attempts" == "$3" && "$delays" == "$4" && "$status" == "$5" ]]
  echo "PASS: $expected_image, attempts=$attempts, delays=[$delays ], exit=$status"
}

check_push app 0 1 "" 0
check_push telegram-vpn 1 2 " 10" 0
check_push app 3 4 " 10 20 40" 0
check_push telegram-vpn 4 4 " 10 20 40" 17
