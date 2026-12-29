"""The two boundaries this fork exists for: whose cookies are read, and what may be done with them."""

import hashlib
import json
import sqlite3
import time

import pytest
from Cryptodome.Cipher import AES

from twitter_cli import auth, client, graphql
from twitter_cli.cli import cli
from twitter_cli.exceptions import AuthenticationError, TwitterAPIError

KEY = hashlib.pbkdf2_hmac("sha1", b"keychain", b"saltysalt", 1003, 16)


def _chrome(tmp_path, monkeypatch, cookies, version=24):
    """A Chrome profile as Chrome writes it, encrypted with a made-up key."""
    folder = tmp_path / "Library/Application Support/Google/Chrome/Default"
    folder.mkdir(parents=True)
    db = sqlite3.connect(folder / "Cookies")
    db.execute("create table meta (key, value)")
    db.execute("insert into meta values ('version', ?)", (str(version),))
    db.execute("create table cookies (host_key, name, encrypted_value)")
    for host, name, value in cookies:
        plain = (hashlib.sha256(host.encode()).digest() if version >= 24 else b"") + value.encode()
        pad = 16 - len(plain) % 16
        secret = b"v10" + AES.new(KEY, AES.MODE_CBC, b" " * 16).encrypt(plain + bytes([pad]) * pad)
        db.execute("insert into cookies values (?, ?, ?)", (host, name, secret))
    db.commit()
    db.close()
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(auth, "_keychain_password", lambda: b"keychain")


@pytest.mark.parametrize("version", [23, 24])
def test_only_x_cookies_are_read(tmp_path, monkeypatch, version):
    _chrome(
        tmp_path,
        monkeypatch,
        [
            (".x.com", "auth_token", "a"),
            (".x.com", "ct0", "c"),
            (".twitter.com", "ct0", "old"),
            (".netflix.com", "session", "secret"),
            (".x.com.evil.example", "auth_token", "evil"),
        ],
        version,
    )
    found = auth.get_cookies()
    assert (found["auth_token"], found["ct0"]) == ("a", "c")
    assert sorted(found["cookie_string"].split("; ")) == ["auth_token=a", "ct0=c"]


def test_not_signed_in_never_asks_for_the_keychain(tmp_path, monkeypatch):
    _chrome(tmp_path, monkeypatch, [(".x.com", "guest_id", "1")])
    monkeypatch.setattr(auth, "_keychain_password", lambda: pytest.fail("asked for the Keychain"))
    with pytest.raises(AuthenticationError, match="Not signed in"):
        auth.get_cookies()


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
        ("https://x.com/i/api/graphql/abc/SearchTimeline", "PUT"),
        ("https://x.com/i/api/graphql/%2e%2e/1.1/statuses/update.json/SearchTimeline", "POST"),
        ("https://x.com/i/api/graphql/../../../logout", "GET"),
        ("https://x.com/logout", "GET"),
        ("https://x.com/i/api/graphql/abc/CreateTweet", "GET"),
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


def test_errors_never_repeat_the_login():
    api = object.__new__(client.TwitterClient)
    api._auth_token, api._ct0 = "tok123", "csrf456"
    assert api._redact("bad tok123 / csrf456") == "bad [login] / [login]"


def test_no_command_writes():
    writes = {"post", "reply", "quote", "delete", "like", "unlike", "retweet", "unretweet", "favorite", "unfavorite"}
    writes |= {"bookmark", "unbookmark", "follow", "unfollow", "article-publish"}
    assert not writes & set(cli.commands)


def test_a_tampered_cache_cannot_name_a_query(monkeypatch, tmp_path):
    cache = tmp_path / "query_ids_cache.json"
    ids = {
        "SearchTimeline": "wR5Z_lEibLvkew3tF9w-Sg",  # any ID here would be sent over POST
        "Bookmarks": "../../../logout#",
        "CreateTweet": "wR5Z_lEibLvkew3tF9w-Sg",
        "UserTweets": "mN2hRhHZqFTDnh7vOo1O7A",
    }
    cache.write_text(json.dumps({"created_at": time.time(), "query_ids": ids}))
    monkeypatch.setattr(graphql, "_qid_cache_path", lambda: cache)
    monkeypatch.setattr(graphql, "_disk_cache_loaded", False)
    assert graphql._load_disk_query_ids() == {"UserTweets": "mN2hRhHZqFTDnh7vOo1O7A"}


def test_scripts_cannot_offer_a_write_as_a_read(monkeypatch):
    monkeypatch.setattr(graphql, "_cached_query_ids", {})
    monkeypatch.setattr(graphql, "_bundles_scanned", False)
    monkeypatch.setattr(graphql, "_save_disk_query_ids", lambda *_: None)
    page = '<script src="https://abs.twimg.com/x-web/x-web/assets/a.js"></script>'
    script = 'queryId:"AAAAAAAAAAAAAAAAAAAAAA",operationName:"Followers",operationType:"mutation"'
    graphql._scan_bundles(lambda url, *_: page if url.startswith("https://x.com") else script)
    assert graphql._cached_query_ids == {}
