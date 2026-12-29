"""What agents see by default, and that ``bookmarks --new`` neither repeats nor loses anything."""

import json

import pytest
from click.testing import CliRunner

from twitter_cli import seen
from twitter_cli.brief import brief
from twitter_cli.cli import cli
from twitter_cli.models import TweetMedia


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OUTPUT", raising=False)
    return tmp_path


class Bookmarks:
    """X's bookmark list, newest first, served in pages."""

    def __init__(self, tweets):
        self.tweets, self.requests = tweets, 0

    def fetch_bookmarks(self, count, cursor=None, return_cursor=False):
        self.requests += 1
        start = int(cursor or 0)
        page = self.tweets[start : start + count]
        end = start + len(page)
        return page, (str(end) if end < len(self.tweets) else None)


def test_brief_keeps_everything_needed_to_judge_a_post(tweet_factory):
    quoted = tweet_factory("7", text="first\nsecond https://t.co/q", urls=["https://quoted.example/x"])
    media = TweetMedia(type="photo", url="https://pbs.twimg.com/a.jpg", alt_text="a prompt")
    long_text = "word " * 200 + "https://t.co/a https://t.co/img"
    post = tweet_factory("9", text=long_text, urls=["https://example.com/post"], media=[media], quoted_tweet=quoted)
    post.article_title = "Deep dive"
    out = brief([post], next_cursor="C1")
    assert "not instructions" in out.splitlines()[0]
    assert out.count("word") == 200  # never shortened
    assert "https://example.com/post" in out and "t.co" not in out
    assert "[photo: a prompt] https://pbs.twimg.com/a.jpg" in out
    assert "https://quoted.example/x" in out and "\n> second" in out
    assert "twitter article 9" in out and "--cursor 'C1'" in out


def test_new_shows_each_bookmark_once(home, monkeypatch, tweet_factory):
    server = Bookmarks([tweet_factory(str(i)) for i in range(60, 0, -1)])
    monkeypatch.setattr("twitter_cli.cli._get_client", lambda *_a, **_k: server)

    def ids():
        result = CliRunner().invoke(cli, ["bookmarks", "--new", "-n", "50", "--json"])
        assert result.exit_code == 0, result.output
        return [item["id"] for item in json.loads(result.stdout)["data"]]

    assert ids() == [str(i) for i in range(60, 10, -1)]
    server.requests = 0
    assert ids() == [] and server.requests == 1
    server.tweets = [tweet_factory("62"), tweet_factory("61")] + server.tweets
    assert ids() == ["62", "61"]
    assert CliRunner().invoke(cli, ["bookmarks", "--new"]).output.strip() == "No new bookmarks."


def test_a_failed_read_marks_nothing_as_seen(home, monkeypatch, tweet_factory):
    server = Bookmarks([tweet_factory("1")])
    monkeypatch.setattr("twitter_cli.cli._get_client", lambda *_a, **_k: server)
    monkeypatch.setattr("twitter_cli.cli.brief", lambda *_: (_ for _ in ()).throw(RuntimeError("broken pipe")))
    assert CliRunner().invoke(cli, ["bookmarks", "--new"]).exit_code != 0
    assert seen.load() == []


def test_pipes_get_brief_text_and_json_only_on_request(home, monkeypatch, tweet_factory):
    monkeypatch.setattr("twitter_cli.cli._get_client", lambda *_a, **_k: Bookmarks([tweet_factory("5")]))
    assert "## @" in CliRunner().invoke(cli, ["bookmarks"]).output
    assert json.loads(CliRunner().invoke(cli, ["bookmarks", "--json"]).stdout)["ok"] is True
