#!/bin/bash
# Install the committed version into its own environment, dependencies exactly as locked by hash.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -z "$(git status --porcelain)" ]] || { echo "commit first: only reviewed, committed code is installed" >&2; exit 1; }
env="$HOME/.local/share/twitter-cli/venv"
UV_PROJECT_ENVIRONMENT="$env" uv sync --frozen --no-dev --no-editable --reinstall-package twitter-cli -q
git rev-parse HEAD > "$HOME/.local/share/twitter-cli/COMMIT"
mkdir -p "$HOME/.local/bin"; ln -sfn "$env/bin/twitter" "$HOME/.local/bin/twitter"
"$HOME/.local/bin/twitter" --version
