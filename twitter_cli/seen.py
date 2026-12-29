"""Which bookmarks were already handed over by ``twitter bookmarks --new``. Only post IDs are stored."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional, Tuple

from .cache import _open_owner_only, _tighten_dir
from .models import Tweet

_KEEP = 1000
_PAGE = 20


def _path() -> Path:
    return Path.home() / ".twitter-cli" / "bookmarks_seen.json"


def load() -> List[str]:
    try:
        ids = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(item) for item in ids] if isinstance(ids, list) else []


def save(new: List[Tweet], before: List[str]) -> None:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _tighten_dir(path.parent)
    ids = list(dict.fromkeys([tweet.id for tweet in new] + before))[:_KEEP]
    with _open_owner_only(path) as handle:
        json.dump(ids, handle)


def fetch_new(client: Any, limit: int, before: List[str]) -> Tuple[List[Tweet], Optional[str]]:
    """Newest bookmarks up to the first one already seen, page by page.

    Returns the cursor only when ``limit`` was hit first, so the caller can say that older ones are left.
    """
    known = set(before)
    new: List[Tweet] = []
    cursor: Optional[str] = None
    while True:
        page, cursor = client.fetch_bookmarks(min(_PAGE, limit - len(new)), cursor=cursor, return_cursor=True)
        fresh = [tweet for tweet in page if tweet.id not in known]
        new += fresh
        if not cursor or not page or len(fresh) < len(page):
            return new, None
        if len(new) >= limit:
            return new, cursor
