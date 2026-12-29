# twitter-cli, read-only fork

Reads X/Twitter from the shell with the login of a local Chrome profile. No API key, no cost.
Fork of [jackwener/twitter-cli](https://github.com/jackwener/twitter-cli) (Apache-2.0) at `ce9670b`.

| Command | What it reads |
|---|---|
| `twitter bookmarks --new` | only bookmarks no earlier `--new` has shown |
| `twitter bookmarks -n 50` | your bookmarks, newest first (`bookmarks folders [id]`) |
| `twitter search "query" --min-likes 300 --since 2026-12-01` | search |
| `twitter tweet <id or url>` | a post with its replies |
| `twitter article <id or url>` | a long X article as Markdown |
| `twitter user <handle>` · `user-posts` · `followers` · `following` | an account |
| `twitter feed [-t following]` · `lists` · `list <id>` · `likes` · `news` | timelines |
| `twitter doctor` | is the login and everything else fine |

In a pipe or for an agent, posts come as brief text: never shortened, links expanded, quoted post and media
included. `--json` gives every field.

## What is different from upstream

- **It cannot write.** Posting, liking, following, bookmarking and uploads are deleted. On top of that every request
  with the login leaves through one function (`client._signed_send`), which refuses anything but a short list of known
  reads on `https://x.com`, with redirects off. Query IDs come from this repo or x.com, never for a POST from a file.
- **The login stays small.** Only cookies of `x.com` and `twitter.com` from one Chrome profile (`TWITTER_CHROME_PROFILE`, default
  `Default`). No other browsers, no tokens from environment variables, no proxy or
  certificate file from the environment. Only those cookies are ever decrypted (`auth.py`, macOS Keychain).
- **Nothing is fetched and run later.** Upstream could download an unpinned package or query IDs from a third
  party repository at run time. Here dependencies are locked by hash, at least 7 days old when locked, and query
  IDs come only from x.com.
- At most 1,000 items per call. X's web API is unofficial; crawling can get the account flagged.

## Work on it

`uv sync --frozen --extra dev`, then `uv run --frozen pytest -q`, `ruff check .`, `mypy twitter_cli`.
`scripts/install.sh` installs the committed version for this user.

**Upstream is never merged automatically.** `scripts/upstream-review.sh` only shows what is new there and which
added lines touch the login, network, processes or dependencies. Read them, port what is needed by hand, run the
tests, have a second model review the diff, then move the reviewed commit in `UPSTREAM_REVIEWED`.
