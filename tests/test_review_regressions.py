"""Regression tests for all code-review findings on PR #106."""

from __future__ import annotations

import json
import os
import time
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from twitter_cli import cache, graphql
from twitter_cli.cli import cli
from twitter_cli.client import (
    TwitterClient,
    _is_stale_query_error,
    _twitter_deeplink_to_url,
)
from twitter_cli.exceptions import TwitterAPIError
from twitter_cli.models import UserProfile
from twitter_cli.parser import (
    _extract_author,
    _render_article_text_block,
    parse_tweet_result,
    parse_user_result,
)


# ── 1. GraphQL stale-retry fallthrough, Vite asset URLs, cache TTL ───────


def test_stale_query_retry_scans_bundles_and_nothing_else(monkeypatch) -> None:
    monkeypatch.setattr(graphql, "_cached_query_ids", {})
    monkeypatch.setattr(graphql, "_disk_cache_loaded", True)
    monkeypatch.setattr(graphql, "_bundles_scanned", False)

    stale_id = graphql.FALLBACK_QUERY_IDS["HomeTimeline"]
    fresh_id = "FRESH_FROM_BUNDLE_999"

    def fake_fetch(url: str, headers=None) -> str:
        if url == "https://x.com/i/jf/":
            return '<script src="https://abs.twimg.com/x-web/x-web/assets/index-abc.js"></script>'
        if url == "https://abs.twimg.com/x-web/x-web/assets/index-abc.js":
            # Also exercises Vite /x-web/x-web/assets/ chunk anchoring (no /assets/assets/).
            return 'import("./assets/chunk-1.js");'
        if url == "https://abs.twimg.com/x-web/x-web/assets/chunk-1.js":
            return 'queryId:"%s",operationName:"HomeTimeline"' % fresh_id
        raise AssertionError("Unexpected URL fetched: %s" % url)

    resolved = graphql._resolve_query_id(
        "HomeTimeline",
        prefer_fallback=False,
        url_fetch_fn=fake_fetch,
        exclude_ids={stale_id},
    )
    assert resolved == fresh_id


def test_disk_query_id_cache_preserves_created_at_and_refresh_replaces(monkeypatch, tmp_path) -> None:
    cache_file = tmp_path / "query_ids_cache.json"
    monkeypatch.setattr(graphql, "_qid_cache_path", lambda: cache_file)
    monkeypatch.setattr(graphql, "_cached_query_ids", {})
    monkeypatch.setattr(graphql, "_disk_cache_loaded", False)
    monkeypatch.setattr(graphql, "_bundles_scanned", False)

    old_ts = time.time() - 3600
    cache_file.write_text(
        json.dumps({"created_at": old_ts, "query_ids": {"HomeTimeline": "OLD1OLD1OLD1"}}),
        encoding="utf-8",
    )

    # Incremental save must NOT reset created_at (prevents immortal stale entries).
    graphql._save_disk_query_ids({"Bookmarks": "NEW1NEW1NEW1"})
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert saved["created_at"] == pytest.approx(old_ts, abs=1.0)
    assert saved["query_ids"] == {"HomeTimeline": "OLD1OLD1OLD1", "Bookmarks": "NEW1NEW1NEW1"}

    # refresh_query_ids must replace old entries and reset created_at.
    def fake_fetch(url: str, headers=None) -> str:
        if url == "https://x.com/i/jf/":
            return '<script src="https://abs.twimg.com/x-web/x-web/assets/index-abc.js"></script>'
        return 'queryId:"FRESH1FRESH1",operationName:"UserTweets"'

    refreshed = graphql.refresh_query_ids(fake_fetch)
    assert refreshed == {"UserTweets": "FRESH1FRESH1"}
    reloaded = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "HomeTimeline" not in reloaded["query_ids"]
    assert reloaded["query_ids"] == {"UserTweets": "FRESH1FRESH1"}
    assert reloaded["created_at"] > old_ts


# ── 2. Atomic owner-only cache write (symlink safety) ────────────────────


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_open_owner_only_replaces_symlink_without_touching_target(tmp_path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    link = tmp_path / "cache.json"
    link.symlink_to(victim)

    with cache._open_owner_only(link) as f:
        f.write('{"ok": true}')

    assert victim.read_text(encoding="utf-8") == "precious"
    assert not link.is_symlink()
    assert json.loads(link.read_text(encoding="utf-8")) == {"ok": True}


# ── 3. Client: HTTP 400 stale error, TweetDetail ancestors/count<=0, media, deeplinks ─


def test_is_stale_query_error_detects_http_400_persisted_query_not_found() -> None:
    assert _is_stale_query_error(TwitterAPIError(400, "Twitter API error 400: Query: Unspecified"))
    assert _is_stale_query_error(TwitterAPIError(400, "PersistedQueryNotFound"))
    assert not _is_stale_query_error(TwitterAPIError(400, "Bad request: missing text"))


def test_fetch_tweet_detail_preserves_focal_tweet_when_ancestors_exceed_count(tweet_factory) -> None:
    client = TwitterClient.__new__(TwitterClient)
    client._max_count = 200
    client._request_delay = 0.0

    ancestor1 = tweet_factory("100")
    ancestor2 = tweet_factory("101")
    focal = tweet_factory("102")
    reply = tweet_factory("103")

    with patch.object(client, "_graphql_get", return_value={}):
        with patch(
            "twitter_cli.client.parse_timeline_response",
            return_value=([ancestor1, ancestor2, focal, reply], "next-c"),
        ):
            tweets, cursor = client.fetch_tweet_detail("102", count=1, return_cursor=True)

    assert [t.id for t in tweets] == ["102"]
    assert cursor == "next-c"
    assert client.fetch_tweet_detail("102", count=0, return_cursor=True) == ([], None)
    assert client.fetch_tweet_detail("102", count=0, return_cursor=False) == []


def test_twitter_deeplink_to_url_handles_trending_query_and_search_without_slash() -> None:
    assert _twitter_deeplink_to_url("twitter://trending/12345?source=explore") == (
        "https://x.com/i/trending/12345"
    )
    assert _twitter_deeplink_to_url("twitter://search?query=ai%20agents") == (
        "https://x.com/search?q=ai%20agents"
    )


# ── 4. Auth: TWITTER_COOKIE_STRING sync/sanitization, Zen Flatpak, DPAPI ─


# ── 5. Parser: article offsets after emoji & null-safe user dicts ────────


def test_article_ranges_from_x_count_code_points() -> None:
    """Shape returned by TweetResultByRestId: the link covers "here", the style covers "Hello"."""
    rendered = _render_article_text_block(
        {
            "text": "🚀 Hello world, here",
            "entityRanges": [{"key": 0, "offset": 15, "length": 4}],
            "inlineStyleRanges": [{"offset": 2, "length": 5, "style": "Bold"}],
        },
        {"0": {"type": "LINK", "data": {"url": "https://x.com"}}},
    )
    assert rendered == "🚀 **Hello** world, [here](https://x.com)"


def test_article_whole_block_style_with_utf16_length_is_kept() -> None:
    block = {"text": "Results 👇 below", "inlineStyleRanges": [{"offset": 0, "length": 16, "style": "Bold"}]}
    assert len(block["text"]) == 15
    assert _render_article_text_block(block, {}) == "**Results 👇 below**"


def test_article_overshoot_is_only_valid_for_a_whole_block_style() -> None:
    text = "🚀☀🚀 Hi"
    block = {
        "text": text,
        "entityRanges": [{"key": 0, "offset": 4, "length": 3}],
        "inlineStyleRanges": [
            {"offset": 4, "length": 4, "style": "Bold"},
            {"offset": 0, "length": 7, "style": "Italic"},
        ],
    }
    links = {"0": {"type": "LINK", "data": {"url": "https://x.com"}}}
    assert _render_article_text_block(block, links) == text


def test_article_style_keeps_edge_spaces_outside_the_markers() -> None:
    block = {
        "text": "Note: read  this",
        "inlineStyleRanges": [
            {"offset": 0, "length": 6, "style": "Bold"},
            {"offset": 10, "length": 2, "style": "Italic"},
            {"offset": 11, "length": 5, "style": "Italic"},
        ],
    }
    assert _render_article_text_block(block, {}) == "**Note:** read  *this*"


def test_parser_handles_null_nested_user_dicts_and_null_strings() -> None:
    author = _extract_author(
        {
            "rest_id": "42",
            "core": None,
            "avatar": None,
            "relationship_counts": None,
            "relationship_perspectives": None,
        },
        None,
    )
    assert author.id == "42"
    assert author.name == "Unknown"

    profile = parse_user_result(
        {
            "rest_id": "42",
            "core": {"name": None, "screen_name": "alice", "created_at": None},
            "profile_bio": {"description": None},
            "website": {"url": None},
            "legacy": {"description": None, "location": None},
        }
    )
    assert profile is not None
    assert profile.bio == ""
    assert profile.url == ""
    assert profile.name == ""
    assert profile.created_at == ""

    tweet = parse_tweet_result(
        {
            "rest_id": "10",
            "legacy": {"full_text": "hi"},
            "core": {"user_results": {"result": {"rest_id": "42", "legacy": None, "core": None}}},
        }
    )
    assert tweet is not None
    assert tweet.author.id == "42"


# ── 6. Text weighting & Article Markdown edge cases ──────────────────────


# ── 7. CLI: structured error guards, upfront media checks, news, doctor, likes ─


def test_news_rejects_non_positive_max() -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["news", "--max", "0"])
    assert res.exit_code == 2


def test_doctor_refresh_and_error_exit_code(monkeypatch, tmp_path) -> None:
    runner = CliRunner()
    monkeypatch.setattr(
        "twitter_cli.cli.get_cookies",
        lambda: {"auth_token": "super_secret_auth", "ct0": "super_secret_ct0", "cookie_string": "auth_token=super_secret_auth; ct0=super_secret_ct0"},
    )
    monkeypatch.setattr(
        "twitter_cli.cli.TwitterClient.fetch_me",
        lambda _self: UserProfile(id="1", name="Alice", screen_name="alice"),
    )
    monkeypatch.setattr("twitter_cli.cli.TwitterClient._ensure_client_transaction", lambda _self: None)
    monkeypatch.setattr(
        "twitter_cli.cli.refresh_query_ids",
        lambda _fetch: {"HomeTimeline": "LIVE_ID"},
    )
    res = runner.invoke(cli, ["doctor", "--refresh", "--json"])
    assert res.exit_code == 0
    assert "super_secret_auth" not in res.output
    assert "super_secret_ct0" not in res.output
    data = json.loads(res.output)["data"]
    qid_check = next(c for c in data["checks"] if c["category"] == "query_ids")
    assert qid_check["status"] == "pass"
    assert "Refreshed 1 live queryIds" in qid_check["message"]

    # Expired query_ids cache -> warning
    qid_cache = tmp_path / "expired_qids.json"
    qid_cache.write_text(
        json.dumps({"created_at": time.time() - 90000, "query_ids": {"HomeTimeline": "OLD"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("twitter_cli.cli._qid_cache_path", lambda: qid_cache)
    res_exp = runner.invoke(cli, ["doctor", "--json"])
    assert res_exp.exit_code == 0
    qid_exp = next(c for c in json.loads(res_exp.output)["data"]["checks"] if c["category"] == "query_ids")
    assert qid_exp["status"] == "warning"
    assert "expired" in qid_exp["message"]


def test_likes_own_numeric_id_does_not_warn_private_likes(monkeypatch, tweet_factory) -> None:
    from twitter_cli import cli as cli_module

    me = UserProfile(id="42", name="Alice", screen_name="alice")
    fake_client = MagicMock()
    fake_client.fetch_user.return_value = me
    fake_client.fetch_me.return_value = me
    fake_client.fetch_user_likes.return_value = [tweet_factory("1")]

    monkeypatch.setattr(cli_module, "_get_client", lambda *_a, **_kw: fake_client)
    runner = CliRunner()
    res = runner.invoke(cli, ["likes", "42"])
    assert res.exit_code == 0
    assert "private since June 2024" not in res.output
