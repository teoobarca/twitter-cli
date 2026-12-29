#!/bin/bash
# Install the committed version into its own environment, dependencies exactly as locked by hash.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -z "$(git status --porcelain)" ]] || { echo "commit first: only reviewed, committed code is installed" >&2; exit 1; }
env="$HOME/.local/share/twitter-cli/venv"
rm -f "$HOME/.local/bin/twitter"
# --no-build: wheels only, each checked against its hash in uv.lock; no build tool is downloaded or run.
UV_PROJECT_ENVIRONMENT="$env" uv sync --frozen --no-dev --no-install-project --no-build -q
code="$HOME/.local/share/twitter-cli/code"; mkdir -p "$code"; rm -rf "$code/twitter_cli"
git archive HEAD twitter_cli config.yaml | tar -x -C "$code"
git rev-parse HEAD > "$HOME/.local/share/twitter-cli/COMMIT"
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/twitter" <<'RUN'
#!/bin/bash
root="$HOME/.local/share/twitter-cli"
# -I: ignore PYTHON* variables, the current folder and user packages.
exec "$root/venv/bin/python" -I -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from twitter_cli.cli import cli; cli(prog_name="twitter")' "$root/code" "$@"
RUN
chmod +x "$HOME/.local/bin/twitter"
"$HOME/.local/bin/twitter" --version
