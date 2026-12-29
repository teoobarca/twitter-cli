"""The two boundaries this fork exists for: whose cookies are read, and what may be done with them."""

from types import SimpleNamespace

import pytest

from twitter_cli import auth, client
from twitter_cli.cli import cli
from twitter_cli.exceptions import AuthenticationError, TwitterAPIError


def _cookie(domain, name, value):
    return SimpleNamespace(domain=domain, name=name, value=value)


def test_only_x_cookies_leave_the_jar():
    found = auth._from_jar(
        [
            _cookie(".x.com", "auth_token", "a"),
            _cookie(".x.com", "ct0", "c"),
            _cookie(".twitter.com", "ct0", "old"),
            _cookie(".netflix.com", "session", "secret"),
            _cookie("x.com.evil.example", "auth_token", "evil"),
        ]
    )
    assert found == {"auth_token": "a", "ct0": "c", "cookie_string": "ct0=c; auth_token=a"}


def test_not_signed_in_is_not_a_login():
    assert auth._from_jar([_cookie(".x.com", "guest_id", "1")]) is None


def test_environment_tokens_are_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", "stale")
    monkeypatch.setenv("TWITTER_CT0", "stale")
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(AuthenticationError):
        auth.get_cookies()


def test_profile_cannot_point_elsewhere(monkeypatch):
    monkeypatch.setenv("TWITTER_CHROME_PROFILE", "../../Firefox")
    with pytest.raises(AuthenticationError):
        auth.cookie_file()


@pytest.mark.parametrize(
    "url, method",
    [
        ("https://x.com/i/api/graphql/abc/CreateTweet", "POST"),
        ("https://x.com/i/api/graphql/abc/DeleteBookmark", "POST"),
        ("https://x.com/i/api/1.1/friendships/create.json", "POST"),
        ("https://x.com/i/api/1.1/SearchTimeline", "POST"),
        ("https://x.com/i/api/graphql/abc/Bookmarks", "DELETE"),
        ("https://x.com.evil.example/i/api/graphql/abc/Bookmarks", "GET"),
        ("https://x.com@evil.example/i/api/graphql/abc/Bookmarks", "GET"),
        ("http://x.com/i/api/graphql/abc/Bookmarks", "GET"),
        ("https://upload.twitter.com/i/media/upload.json", "GET"),
    ],
)
def test_gate_refuses_before_any_request(monkeypatch, url, method):
    monkeypatch.setattr(client, "_get_cffi_session", lambda: pytest.fail("a request was attempted"))
    api = object.__new__(client.TwitterClient)
    with pytest.raises(TwitterAPIError, match="Refused"):
        api._api_request(url, method=method)


@pytest.mark.parametrize("name", ["Bookmarks", "TweetDetail"])
def test_gate_lets_reads_through(name):
    client._assert_read_only("https://x.com/i/api/graphql/abc/%s?variables=1" % name, "GET")
    client._assert_read_only("https://x.com/i/api/graphql/abc/SearchTimeline", "POST")


def test_no_command_writes():
    writes = {"post", "reply", "quote", "delete", "like", "unlike", "retweet", "unretweet", "favorite", "unfavorite"}
    writes |= {"bookmark", "unbookmark", "follow", "unfollow", "article-publish"}
    assert not writes & set(cli.commands)
