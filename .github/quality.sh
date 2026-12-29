#!/usr/bin/env bash
set -euo pipefail

git ls-files -z -- '*.py' | xargs -0 ruff check --config ruff.toml --
# Apply formatting to touched files so unrelated legacy code stays untouched.
base=${1:?pass the base commit}
if [[ "$base" =~ ^0+$ ]]; then
  base=$(git hash-object -t tree /dev/null)
fi
git diff --name-only --diff-filter=ACMR -z "$base" HEAD -- '*.py' |
  xargs -0 -r ruff format --config ruff.toml --check --
