#!/bin/bash
# Show what upstream added since the last reviewed commit. Reads only: nothing is merged or run.
set -euo pipefail
cd "$(dirname "$0")/.."
git remote get-url upstream >/dev/null 2>&1 || git remote add upstream https://github.com/jackwener/twitter-cli.git
git fetch -q --no-tags upstream main
from="$(cat UPSTREAM_REVIEWED)"
echo "== new commits since $from"; git log --format='%h %ad %an  %s' --date=short "$from..upstream/main"
echo; echo "== changed files"; git diff --stat "$from" upstream/main | tail -30
echo; echo "== added lines worth reading first"
git diff "$from" upstream/main -- . ':!tests' ':!README.md' | grep -E '^\+' | grep -nE \
  'https?://|subprocess|Popen|os\.system|eval\(|exec\(|import_module|base64|b64decode|socket|urlopen|requests|session\.|environ|cookie|auth_token|ct0|open\(|dependencies|>=|url = ' || echo none
