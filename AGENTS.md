# twitter-cli (read-only fork)

Read `README.md` first: what differs from upstream is the point of this repo.

- Keep it read-only. Never bring back a write command, environment tokens, other browsers, a proxy or a run-time download.
- Every request that carries the login goes through `_api_request` → `_assert_read_only`, redirects off.
- New dependency: only with a clear need, popular, and locked (`uv lock` skips releases younger than 7 days).
- Never merge or cherry-pick upstream blindly; follow "Upstream is never merged automatically" in the README.
- Never print, log or store cookie values. Tests never use the real login.
- Before a commit: `uv run --frozen pytest -q`, `ruff check .`, `mypy twitter_cli`.
