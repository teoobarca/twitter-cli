"""Twitter GraphQL API client."""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast

import bs4
import certifi
from curl_cffi import requests as _cffi_requests
from x_client_transaction import ClientTransaction
from x_client_transaction.utils import generate_headers as _gen_ct_headers, get_ondemand_file_url

from .cache import _open_owner_only, _tighten_dir

from .constants import (
    BEARER_TOKEN,
    SEC_CH_UA_BITNESS,
    SEC_CH_UA_MOBILE,
    SEC_CH_UA_MODEL,
    get_accept_language,
    get_sec_ch_ua_arch,
    get_sec_ch_ua,
    get_sec_ch_ua_full_version,
    get_sec_ch_ua_full_version_list,
    get_sec_ch_ua_platform,
    get_sec_ch_ua_platform_version,
    get_twitter_client_language,
    get_user_agent,
    sync_chrome_version,
)
from .exceptions import (
    NotFoundError,
    TwitterAPIError,
)
from .graphql import (
    FALLBACK_QUERY_IDS,
    FEATURES,
    _build_graphql_url,
    _invalidate_query_id,
    _resolve_query_id,
    _update_features_from_html,
)
from .models import BookmarkFolder, TwitterList, UserProfile
from .parser import (
    _deep_get,
    _parse_int,
    parse_timeline_response,
    parse_tweet_result,
    parse_user_result,
)

if TYPE_CHECKING:
    from typing import Dict, List, Optional, Set, Tuple  # noqa: F401

    from .models import Tweet  # noqa: F401

logger = logging.getLogger(__name__)

# Shared curl_cffi session (single-threaded CLI)
_cffi_session = None

TimelineInstructionGetter = Callable[[Any], Any]

# Hard safety ceiling to prevent runaway fetches, also for an explicit --max.
_ABSOLUTE_MAX_COUNT = 1000

# X serves these lists over POST; every other POST would change the account.
_READ_OVER_POST = ("SearchTimeline", "Followers", "Following")
_GRAPHQL_PATH = re.compile(r"/i/api/graphql/([A-Za-z0-9_-]+)/([A-Za-z]+)")
_READ_PATHS = ("/i/api/1.1/account/multi/list.json", "/i/api/1.1/account/settings.json", "/home")


def _assert_read_only(url, method):
    # type: (str, str) -> None
    """x.com only, and only the listed reads: everything else is refused, not just known writes."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "x.com" or re.search(r"[\s\\]", url):
        raise TwitterAPIError(0, "Refused: the login is only sent to https://x.com")
    query = _GRAPHQL_PATH.fullmatch(parts.path)
    operation = query.group(2) if query else ""
    if method == "GET" and (operation in FALLBACK_QUERY_IDS or parts.path in _READ_PATHS):
        return
    if method == "POST" and operation in _READ_OVER_POST:
        return
    raise TwitterAPIError(0, "Refused: %s %s is not a known read, and this tool only reads" % (method, parts.path[:80]))


def _signed_send(method, url, headers, body=None, timeout=30):
    # type: (str, str, Dict[str, str], Any, int) -> Any
    """The only place a request with the login leaves from: past the gate, never redirected."""
    _assert_read_only(url, method)
    session = _get_cffi_session()
    if method == "POST":
        return session.post(url, headers=headers, json=body, timeout=timeout, allow_redirects=False)
    return session.get(url, headers=headers, timeout=timeout, allow_redirects=False)


# ── Session management ───────────────────────────────────────────────────


def _best_chrome_target():
    # type: () -> str
    """Detect the best available Chrome impersonation target at runtime.

    curl_cffi versions differ in which Chrome targets they ship.
    e.g. 0.14.0 has chrome133a but not chrome133.
    """
    try:
        from curl_cffi.requests import BrowserType
        available = {e.value for e in BrowserType}
    except ImportError:
        # curl_cffi not installed or BrowserType not available
        logger.debug("curl_cffi.BrowserType not available, using fallback targets")
        available = set()

    # Preference order: modern Chrome versions first, then older fallbacks
    for target in ("chrome136", "chrome133a", "chrome133", "chrome131", "chrome130"):
        if target in available:
            return target
    # Fallback: pick highest chrome* with a pure numeric suffix
    chrome_targets = sorted(
        [v for v in available if v.startswith("chrome") and v.replace("chrome", "").isdigit()],
        key=lambda x: int(x.replace("chrome", "")),
        reverse=True,
    )
    return chrome_targets[0] if chrome_targets else "chrome131"


def _get_cffi_session():
    # type: () -> Any
    """Return shared curl_cffi session with Chrome impersonation."""
    global _cffi_session
    if _cffi_session is None:
        target = _best_chrome_target()
        sync_chrome_version(target)  # align UA/sec-ch-ua with impersonate target
        _cffi_session = _cffi_requests.Session(
            impersonate=cast(Any, target),
            discard_cookies=True,  # the login travels only in headers this code builds, never in a jar
            verify=cast(Any, certifi.where()),  # not a certificate file named by the environment
            trust_env=False,  # never route the login through a proxy from the environment
        )
        logger.info("curl_cffi impersonating %s", target)
    return _cffi_session


def _url_fetch(url, headers=None):
    # type: (str, Optional[Dict[str, str]]) -> str
    """Fetch a public x.com page or script. Never carries the login."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in ("x.com", "abs.twimg.com"):
        raise TwitterAPIError(0, "Refused: scripts are only read from x.com and abs.twimg.com")
    session = _get_cffi_session()
    resp = session.get(url, headers=headers or {}, timeout=30, allow_redirects=False)
    resp.raise_for_status()
    return resp.text


def _is_stale_query_error(exc):
    # type: (TwitterAPIError) -> bool
    """Return whether an API error indicates a stale persisted query ID."""
    if exc.status_code in (404, 422):
        return True
    if exc.status_code not in (0, 400):
        return False
    message = exc.message.lower()
    return any(
        marker in message
        for marker in (
            "query: unspecified",
            "persistedquerynotfound",
            "persisted query not found",
            "query not found",
        )
    )


def _coerce_string(value):
    # type: (Any) -> str
    if isinstance(value, str):
        return value.strip()
    return ""


def _first_text(*values):
    # type: (*Any) -> str
    for value in values:
        text = _coerce_string(value)
        if text:
            return text
    return ""


def _extract_post_count(text):
    # type: (str) -> Optional[int]
    match = re.search(r"([\d,.]+)\s*([KMB])?\s+(?:posts?|tweets?)", text or "", re.IGNORECASE)
    if not match:
        return None
    raw = match.group(1).replace(",", "").strip()
    try:
        numeric = float(raw)
    except ValueError:
        return None
    suffix = (match.group(2) or "").upper()
    if suffix == "K":
        numeric *= 1_000
    elif suffix == "M":
        numeric *= 1_000_000
    elif suffix == "B":
        numeric *= 1_000_000_000
    return int(round(numeric))


def _twitter_deeplink_to_url(url):
    # type: (Optional[str]) -> Optional[str]
    if not url:
        return None
    if url.startswith(("https://", "http://")):
        return url
    if url.startswith("twitter://trending/"):
        parsed = urllib.parse.urlparse(url)
        trend_id = _extract_trend_id(url) or parsed.path.rsplit("/", 1)[-1]
        return "https://x.com/i/trending/%s" % urllib.parse.quote(trend_id)
    if url.startswith(("twitter://search/", "twitter://search?")):
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        raw_query = query.get("query", [""])[0]
        if raw_query:
            return "https://x.com/search?q=%s" % urllib.parse.quote(raw_query)
        return "https://x.com/explore"
    return url


def _extract_query_from_url(url):
    # type: (Optional[str]) -> str
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    return _first_text(params.get("query", [""])[0], params.get("q", [""])[0])


def _extract_trend_id(url):
    # type: (Optional[str]) -> Optional[str]
    if not url:
        return None
    match = re.search(r"(?:twitter://trending/|/i/trending/)(\d+)", url)
    if match:
        return match.group(1)
    return None


def _normalize_explore_story(raw, rank):
    # type: (Any, int) -> Optional[Dict[str, Any]]
    if not isinstance(raw, dict):
        return None

    typename = raw.get("__typename") or raw.get("itemType") or ""
    metadata = raw.get("trend_metadata") or {}
    social_context = raw.get("social_context") or {}
    url_obj = metadata.get("url") or raw.get("trend_url") or raw.get("url") or {}
    raw_url = url_obj.get("url") if isinstance(url_obj, dict) else _coerce_string(url_obj)

    title = _first_text(
        raw.get("name"),
        raw.get("title"),
        raw.get("headline"),
        raw.get("display_text"),
        raw.get("text"),
        _deep_get(raw, "content", "title"),
    )
    if not title:
        return None

    context = _first_text(
        social_context.get("text"),
        metadata.get("domain_context"),
        raw.get("context"),
        raw.get("description"),
    )
    category = _first_text(metadata.get("domain_context"))

    return {
        "rank": rank,
        "title": title,
        "name": title,
        "category": category,
        "context": context,
        "query": _extract_query_from_url(raw_url) or title,
        "url": _twitter_deeplink_to_url(raw_url),
        "post_count": _extract_post_count(context),
        "trend_id": _extract_trend_id(raw_url),
        "is_ai_trend": bool(raw.get("is_ai_trend")),
        "type": typename,
    }


def _extract_explore_item_contents(instructions):
    # type: (Any) -> List[Dict[str, Any]]
    items = []  # type: List[Dict[str, Any]]
    for instruction in instructions or []:
        for entry in instruction.get("entries", []) or []:
            content = entry.get("content", {}) or {}
            item_content = content.get("itemContent")
            if isinstance(item_content, dict):
                items.append(item_content)
            for module_item in content.get("items", []) or []:
                module_content = _deep_get(module_item, "item", "itemContent")
                if isinstance(module_content, dict):
                    items.append(module_content)
    return items


def _normalize_explore_items(instructions, count=20):
    # type: (Any, int) -> List[Dict[str, Any]]
    stories = []  # type: List[Dict[str, Any]]
    seen = set()
    for raw in _extract_explore_item_contents(instructions):
        story = _normalize_explore_story(raw, rank=len(stories) + 1)
        if not story:
            continue
        key = (story.get("title"), story.get("url"))
        if key in seen:
            continue
        seen.add(key)
        stories.append(story)
        if len(stories) >= count:
            break
    return stories


def _created_tweet_result(data):
    # type: (Dict[str, Any]) -> Optional[Dict[str, Any]]
    """Extract tweet result from CreateTweet or CreateNoteTweet responses."""
    return (
        _deep_get(data, "data", "create_tweet", "tweet_results", "result")
        or _deep_get(data, "data", "notetweet_create", "tweet_results", "result")
        or _deep_get(data, "data", "create_note_tweet", "tweet_results", "result")
    )


# ── TwitterClient ────────────────────────────────────────────────────────


class TwitterClient:
    """Twitter GraphQL API client using cookie authentication."""

    def __init__(self, auth_token, ct0, rate_limit_config=None, cookie_string=None):
        # type: (str, str, Optional[Dict[str, Any]], Optional[str]) -> None
        self._auth_token = auth_token
        self._ct0 = ct0
        self._cookie_string = cookie_string  # Full browser cookie string
        rl = rate_limit_config or {}
        self._request_delay = float(rl.get("requestDelay", 2.5))
        self._max_retries = int(rl.get("maxRetries", 3))
        self._retry_base_delay = float(rl.get("retryBaseDelay", 5.0))
        self._max_count = min(int(rl.get("maxCount", 200)), _ABSOLUTE_MAX_COUNT)
        self._client_transaction = None  # type: Optional[Any]
        self._ct_init_attempted = False
        # Eagerly initialize ClientTransaction on construction
        self._ensure_client_transaction()

    # ── Read operations ──────────────────────────────────────────────

    def fetch_home_timeline(self, count=20, include_promoted=False, cursor=None, return_cursor=False):
        # type: (int, bool, Optional[str], bool) -> Any
        """Fetch home timeline tweets."""
        return self._fetch_timeline(
            "HomeTimeline",
            count,
            lambda data: _deep_get(data, "data", "home", "home_timeline_urt", "instructions"),
            include_promoted=include_promoted,
            start_cursor=cursor,
            return_cursor=return_cursor,
        )

    def fetch_following_feed(self, count=20, include_promoted=False, cursor=None, return_cursor=False):
        # type: (int, bool, Optional[str], bool) -> Any
        """Fetch chronological following feed."""
        return self._fetch_timeline(
            "HomeLatestTimeline",
            count,
            lambda data: _deep_get(data, "data", "home", "home_timeline_urt", "instructions"),
            include_promoted=include_promoted,
            start_cursor=cursor,
            return_cursor=return_cursor,
        )

    def fetch_bookmarks(self, count=50, cursor=None, return_cursor=False):
        # type: (int, Optional[str], bool) -> Any
        """Fetch bookmarked tweets.

        When ``return_cursor`` is True, returns ``(tweets, next_cursor)`` for
        resumable batched pagination.
        """
        def get_instructions(data):
            # type: (Any) -> Any
            instructions = _deep_get(data, "data", "bookmark_timeline", "timeline", "instructions")
            if instructions is None:
                instructions = _deep_get(data, "data", "bookmark_timeline_v2", "timeline", "instructions")
            return instructions

        return self._fetch_timeline(
            "Bookmarks",
            count,
            get_instructions,
            start_cursor=cursor,
            return_cursor=return_cursor,
        )

    def fetch_bookmark_folders(self):
        # type: () -> List[BookmarkFolder]
        """Fetch all bookmark folders with pagination."""
        folders = []  # type: List[BookmarkFolder]
        cursor = None  # type: Optional[str]
        max_pages = 10

        for _ in range(max_pages):
            variables = {}  # type: Dict[str, Any]
            if cursor:
                variables["cursor"] = cursor

            data = self._graphql_get("BookmarkFoldersSlice", variables, FEATURES)
            slice_data = _deep_get(
                data, "data", "viewer", "user_results", "result",
                "bookmark_collections_slice",
            )
            if not isinstance(slice_data, dict):
                break

            for item in slice_data.get("items", []):
                folder_id = item.get("id")
                folder_name = item.get("name", "")
                if folder_id:
                    folders.append(BookmarkFolder(id=folder_id, name=folder_name))

            next_cursor = _deep_get(slice_data, "slice_info", "next_cursor")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        return folders

    def fetch_bookmark_folder_timeline(self, folder_id, count=50):
        # type: (str, int) -> List[Tweet]
        """Fetch tweets from a bookmark folder."""
        def get_instructions(data):
            # type: (Any) -> Any
            return _deep_get(
                data, "data", "bookmark_collection_timeline", "timeline", "instructions",
            )

        return self._fetch_timeline(
            "BookmarkFolderTimeline",
            count,
            get_instructions,
            extra_variables={
                "bookmark_collection_id": folder_id,
                "includePromotedContent": False,
            },
            override_base_variables=True,
        )

    def resolve_user_id(self, identifier):
        # type: (str) -> str
        """Resolve a user identifier (screen_name or numeric user_id) to numeric user_id.

        If identifier is all digits, returns it as-is. Otherwise fetches the user profile.
        """
        if identifier.isdigit():
            return identifier
        profile = self.fetch_user(identifier)
        return profile.id

    _USER_FEATURES = {
        "hidden_profile_subscriptions_enabled": True,
        "rweb_tipjar_consumption_enabled": True,
        "responsive_web_graphql_exclude_directive_enabled": True,
        "verified_phone_label_enabled": False,
        "subscriptions_verification_info_is_identity_verified_enabled": True,
        "subscriptions_verification_info_verified_since_enabled": True,
        "highlights_tweets_tab_ui_enabled": True,
        "responsive_web_twitter_article_notes_tab_enabled": True,
        "subscriptions_feature_can_gift_premium": True,
        "creator_subscriptions_tweet_preview_api_enabled": True,
        "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
        "responsive_web_graphql_timeline_navigation_enabled": True,
    }

    def fetch_user_by_id(self, user_id):
        # type: (str) -> UserProfile
        """Fetch user profile by numeric user ID (UserByRestId)."""
        variables = {
            "userId": user_id,
            "withSafetyModeUserFields": True,
        }
        data = self._graphql_get("UserByRestId", variables, self._USER_FEATURES)
        result = _deep_get(data, "data", "user", "result")
        profile = parse_user_result(result) if isinstance(result, dict) else None
        if not profile:
            raise NotFoundError("User %s not found" % user_id)
        return profile

    def fetch_user(self, screen_name):
        # type: (str) -> UserProfile
        """Fetch user profile by screen name or numeric user ID."""
        if screen_name.isdigit():
            return self.fetch_user_by_id(screen_name)
        variables = {
            "screen_name": screen_name,
            "withSafetyModeUserFields": True,
        }
        data = self._graphql_get("UserByScreenName", variables, self._USER_FEATURES)
        result = _deep_get(data, "data", "user", "result")
        if not isinstance(result, dict):
            raise NotFoundError("User @%s not found" % screen_name)

        profile = parse_user_result(result)
        if profile is None:
            if result.get("__typename") == "UserUnavailable" or not result:
                raise NotFoundError("User @%s not found" % screen_name)
            legacy = result.get("legacy") or {}
            core = result.get("core") or {}
            avatar = result.get("avatar") or {}
            location_obj = result.get("location") or {}
            return UserProfile(
                id=result.get("rest_id", ""),
                name=core.get("name") or legacy.get("name", ""),
                screen_name=core.get("screen_name") or legacy.get("screen_name", screen_name),
                bio=legacy.get("description", ""),
                location=location_obj.get("location") or legacy.get("location", ""),
                url=_deep_get(legacy, "entities", "url", "urls", 0, "expanded_url") or "",
                followers_count=_parse_int(legacy.get("followers_count"), 0),
                following_count=_parse_int(legacy.get("friends_count"), 0),
                tweets_count=_parse_int(legacy.get("statuses_count"), 0),
                likes_count=_parse_int(legacy.get("favourites_count"), 0),
                verified=bool(result.get("is_blue_verified") or legacy.get("verified", False)),
                profile_image_url=avatar.get("image_url") or legacy.get("profile_image_url_https", ""),
                created_at=core.get("created_at") or legacy.get("created_at", ""),
            )
        if not profile.screen_name:
            profile.screen_name = screen_name
        return profile

    def fetch_user_tweets(self, user_id, count=20):
        # type: (str, int) -> List[Tweet]
        """Fetch tweets posted by a user."""
        return self._fetch_timeline(
            "UserTweets",
            count,
            lambda data: (
                _deep_get(data, "data", "user", "result", "timeline", "timeline", "instructions")
                or _deep_get(data, "data", "user", "result", "timeline_v2", "timeline", "instructions")
            ),
            extra_variables={
                "userId": user_id,
                "includePromotedContent": True,
                "withQuickPromoteEligibilityTweetFields": True,
                "withVoice": True,
                "withV2Timeline": True,
            },
        )

    def fetch_user_likes(self, user_id, count=20):
        # type: (str, int) -> List[Tweet]
        """Fetch tweets liked by a user."""

        def get_likes_instructions(data):
            # type: (Any) -> Any
            # New path (2024+): data.user.result.timeline.timeline.instructions
            instructions = _deep_get(data, "data", "user", "result", "timeline", "timeline", "instructions")
            if instructions is None:
                # Legacy path: data.user.result.timeline_v2.timeline.instructions
                instructions = _deep_get(data, "data", "user", "result", "timeline_v2", "timeline", "instructions")
            return instructions

        return self._fetch_timeline(
            "Likes",
            count,
            get_likes_instructions,
            extra_variables={
                "userId": user_id,
                "includePromotedContent": False,
                "withClientEventToken": False,
                "withBirdwatchNotes": False,
                "withVoice": True,
            },
            override_base_variables=True,
        )

    def fetch_search(self, query, count=20, product="Top"):
        # type: (str, int, str) -> List[Tweet]
        """Search tweets by query.

        Args:
            query: Search query string.
            count: Max number of tweets to return.
            product: Search tab — "Top", "Latest", "People", "Photos", "Videos".
        """
        # Twitter migrated SearchTimeline from GET to POST — use _graphql_post.
        return self._fetch_timeline(
            "SearchTimeline",
            count,
            lambda data: _deep_get(
                data, "data", "search_by_raw_query", "search_timeline", "timeline", "instructions",
            ),
            extra_variables={
                "rawQuery": query,
                "querySource": "typed_query",
                "product": product,
            },
            override_base_variables=True,
            use_post=True,
        )

    def fetch_explore_news(self, count=20):
        # type: (int) -> List[Dict[str, Any]]
        """Fetch personalized Explore > News story cards."""
        if count <= 0:
            return []
        count = min(count, self._max_count)

        page = self._graphql_get(
            "ExplorePage",
            {"cursor": "", "context": "news"},
            FEATURES,
        )
        timelines = _deep_get(page, "data", "explore_page", "body", "timelines") or []
        news_timeline_id = None
        for timeline in timelines:
            if timeline.get("id") == "news":
                news_timeline_id = _deep_get(timeline, "timeline", "id")
                break
        if not news_timeline_id:
            raise TwitterAPIError(0, "Explore News timeline was not found")

        data = self._graphql_get(
            "GenericTimelineById",
            {
                "timelineId": news_timeline_id,
                "count": min(count + 5, 40),
                "withQuickPromoteEligibilityTweetFields": True,
            },
            FEATURES,
        )
        instructions = _deep_get(data, "data", "timeline", "timeline", "instructions")
        return _normalize_explore_items(instructions, count=count)

    def fetch_tweet_detail(self, tweet_id, count=20, cursor=None, return_cursor=False):
        # type: (str, int, Optional[str], bool) -> Any
        """Fetch a tweet and its conversation thread (replies).

        When ``cursor`` is None, verifies that the focal tweet is present in
        the response (raising NotFoundError instead of silently returning empty
        or reply-only results) and places it first before truncating to ``count``.
        """
        if count <= 0:
            return ([], None) if return_cursor else []

        result = self._fetch_timeline(
            "TweetDetail",
            count,
            lambda data: _deep_get(data, "data", "tweetResult", "result", "timeline", "instructions")
            or _deep_get(data, "data", "threaded_conversation_with_injections_v2", "instructions"),
            extra_variables={
                "focalTweetId": tweet_id,
                "referrer": "tweet",
                "with_rux_injections": False,
                "includePromotedContent": True,
                "rankingMode": "Relevance",
                "withCommunity": True,
                "withQuickPromoteEligibilityTweetFields": True,
                "withBirdwatchNotes": True,
                "withVoice": True,
            },
            override_base_variables=True,
            field_toggles={
                "withArticleRichContentState": True,
                "withArticlePlainText": False,
                "withGrokAnalyze": False,
                "withDisallowedReplyControls": False,
            },
            start_cursor=cursor,
            return_cursor=return_cursor,
            truncate=cursor is not None,
        )
        if return_cursor:
            tweets, next_cursor = result
        else:
            tweets, next_cursor = result, None

        if cursor is None:
            focal_tweet = next((tweet for tweet in tweets if tweet.id == tweet_id), None)
            if focal_tweet is None:
                raise NotFoundError(
                    "Tweet %s was not returned by the TweetDetail response" % tweet_id
                )
            limit = min(count, getattr(self, "_max_count", count))
            tweets = ([focal_tweet] + [tweet for tweet in tweets if tweet.id != tweet_id])[:limit]

        if return_cursor:
            return tweets, next_cursor
        return tweets

    def fetch_article(self, tweet_id):
        # type: (str) -> Tweet
        """Fetch a Twitter Article by tweet ID."""
        logger.debug("fetch_article: tweet_id=%s", tweet_id)

        data = self._graphql_get(
            "TweetResultByRestId",
            variables={
                "tweetId": tweet_id,
                "withCommunity": False,
                "includePromotedContent": False,
                "withVoice": False,
            },
            features={
                "longform_notetweets_consumption_enabled": True,
                "responsive_web_twitter_article_tweet_consumption_enabled": True,
                "longform_notetweets_rich_text_read_enabled": True,
                "longform_notetweets_inline_media_enabled": True,
                "articles_preview_enabled": True,
                "responsive_web_graphql_exclude_directive_enabled": True,
                "verified_phone_label_enabled": False,
            },
            field_toggles={
                "withArticleRichContentState": True,
                "withArticlePlainText": True,
            },
        )

        result = _deep_get(data, "data", "tweetResult", "result")
        if not result:
            raise NotFoundError("Article not found: tweet_id=%s" % tweet_id)

        tweet = parse_tweet_result(result)
        if tweet is None or (tweet.article_title is None and tweet.article_text is None):
            raise NotFoundError("Tweet %s has no article content" % tweet_id)

        logger.info("fetch_article: tweet_id=%s", tweet_id)
        return tweet


    def fetch_lists(self) -> list[TwitterList]:
        """Fetch up to ten pages of Lists the current user owns or follows."""
        lists: dict[str, TwitterList] = {}
        cursor = None
        seen_cursors: set[str] = set()

        for _ in range(10):
            variables: dict[str, Any] = {"count": 100}
            if cursor:
                variables["cursor"] = cursor
            data = self._graphql_get("ListsManagementPageTimeline", variables, FEATURES)
            instructions = _deep_get(
                data, "data", "viewer", "list_management_timeline", "timeline", "instructions",
            )
            if not isinstance(instructions, list):
                raise TwitterAPIError(0, "Unexpected response shape for Lists")

            cursor = None
            for instruction in instructions:
                if not isinstance(instruction, dict):
                    raise TwitterAPIError(0, "Invalid Lists timeline instruction")
                # Later pages can append items to an existing module.
                if "moduleEntryId" in instruction:
                    entries = [{
                        "entryId": instruction["moduleEntryId"],
                        "content": {"items": instruction.get("moduleItems")},
                    }]
                else:
                    entries = instruction.get("entries", [])
                if not isinstance(entries, list):
                    raise TwitterAPIError(0, "Invalid Lists timeline entries")
                for entry in entries:
                    if not isinstance(entry, dict) or not isinstance(entry.get("content"), dict):
                        raise TwitterAPIError(0, "Invalid Lists timeline entry")
                    content = entry["content"]
                    if content.get("cursorType") == "Bottom":
                        cursor = content.get("value")
                        if cursor is not None and not isinstance(cursor, str):
                            raise TwitterAPIError(0, "Invalid Lists pagination cursor")
                        continue
                    # Exclude suggestions, even if they contain valid List records.
                    entry_id = entry.get("entryId")
                    if not isinstance(entry_id, str) or not entry_id.startswith(
                        "owned-subscribed-list-module"
                    ):
                        continue
                    items = content.get("items")
                    if not isinstance(items, list):
                        raise TwitterAPIError(0, "Invalid Lists module")
                    for item in items:
                        raw = _deep_get(item, "item", "itemContent", "list")
                        if not isinstance(raw, dict):
                            continue
                        list_id = raw.get("id_str")
                        if not isinstance(list_id, str) or not list_id or list_id in lists:
                            continue
                        lists[list_id] = TwitterList(
                            id=list_id,
                            name=str(raw.get("name") or ""),
                            description=str(raw.get("description") or ""),
                            member_count=_parse_int(raw.get("member_count"), 0),
                            subscriber_count=_parse_int(raw.get("subscriber_count"), 0),
                            private=str(raw.get("mode")).lower() == "private",
                        )

            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)

        return list(lists.values())

    def fetch_list_timeline(self, list_id, count=20, cursor=None, return_cursor=False):
        # type: (str, int, Optional[str], bool) -> Any
        """Fetch tweets from a Twitter List."""
        return self._fetch_timeline(
            "ListLatestTweetsTimeline",
            count,
            lambda data: _deep_get(data, "data", "list", "tweets_timeline", "timeline", "instructions"),
            extra_variables={"listId": list_id},
            override_base_variables=True,
            start_cursor=cursor,
            return_cursor=return_cursor,
        )

    def fetch_followers(self, user_id, count=20):
        # type: (str, int) -> List[UserProfile]
        """Fetch followers of a user."""
        return self._fetch_user_list(
            "Followers", user_id, count,
            lambda data: _deep_get(data, "data", "user", "result", "timeline", "timeline", "instructions"),
            use_post=True,
        )

    def fetch_following(self, user_id, count=20):
        # type: (str, int) -> List[UserProfile]
        """Fetch users that a user is following."""
        return self._fetch_user_list(
            "Following", user_id, count,
            lambda data: _deep_get(data, "data", "user", "result", "timeline", "timeline", "instructions"),
            use_post=True,
        )

    # ── Write operations ─────────────────────────────────────────────

    # Supported image/video MIME types and max file sizes
    _SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
    _SUPPORTED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/webm"}
    _MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB
    _MAX_VIDEO_SIZE = 512 * 1024 * 1024  # 512 MB (X hard cap for tweet_video)
    # Keep raw chunk <= 2 MB so base64 + form encoding stays safely below X's 5 MB segment limit
    _VIDEO_CHUNK_SIZE = 2 * 1024 * 1024
    _VIDEO_PROCESS_TIMEOUT = 300  # seconds to wait for async video processing


    def fetch_me(self):
        # type: () -> UserProfile
        """Fetch the currently authenticated user's profile.

        Twitter's /account/multi/list.json endpoint changed its response format:
        - Old: list of dicts with nested "user" objects (rich fields)
        - New: {"users": [...]} with minimal fields (user_id, name, screen_name)

        When the response only has minimal fields, we use the screen_name to
        fetch the full profile via the GraphQL UserByScreenName endpoint.
        """
        url = "https://x.com/i/api/1.1/account/multi/list.json"
        data = self._api_get(url)

        screen_name = None

        # New format: {"users": [{"user_id": ..., "screen_name": ..., ...}]}
        if isinstance(data, dict) and "users" in data:
            users = data["users"]
            if isinstance(users, list) and users:
                user_data = users[0]
                screen_name = user_data.get("screen_name")

        # Old format: [{"user": {"id_str": ..., ...}}]
        elif isinstance(data, list) and data:
            user_data = data[0].get("user", {})
            if user_data:
                # Old format had rich fields — try to build profile directly
                sn = user_data.get("screen_name", "")
                if user_data.get("followers_count") is not None:
                    return UserProfile(
                        id=str(user_data.get("id_str", "")),
                        name=user_data.get("name", ""),
                        screen_name=sn,
                        bio=user_data.get("description", ""),
                        location=user_data.get("location", ""),
                        url=_deep_get(user_data, "entities", "url", "urls", 0, "expanded_url") or "",
                        followers_count=_parse_int(user_data.get("followers_count"), 0),
                        following_count=_parse_int(user_data.get("friends_count"), 0),
                        tweets_count=_parse_int(user_data.get("statuses_count"), 0),
                        likes_count=_parse_int(user_data.get("favourites_count"), 0),
                        verified=bool(user_data.get("verified", False)),
                        profile_image_url=user_data.get("profile_image_url_https", ""),
                        created_at=user_data.get("created_at", ""),
                    )
                screen_name = sn

        # Use screen_name to fetch full profile via GraphQL
        if screen_name:
            logger.info("Fetching full profile for @%s via GraphQL", screen_name)
            return self.fetch_user(screen_name)

        raise TwitterAPIError(0, "Failed to fetch current user info")


    # ── Internal: timeline / user list fetchers ──────────────────────

    def _fetch_timeline(self, operation_name, count, get_instructions, extra_variables=None, override_base_variables=False, field_toggles=None, use_post=False, include_promoted=False, start_cursor=None, return_cursor=False, truncate=True):
        # type: (str, int, Callable[[Any], Any], Optional[Dict[str, Any]], bool, Optional[Dict[str, Any]], bool, bool, Optional[str], bool, bool) -> Any
        """Generic timeline fetcher with pagination and deduplication.

        Args:
            override_base_variables: If True, use only extra_variables + count/cursor
                instead of the default timeline base variables. Needed for
                endpoints like SearchTimeline that reject unknown variables.
            use_post: If True, send request via POST instead of GET. Required for
                endpoints like SearchTimeline that Twitter migrated to POST.
            truncate: If True (default), slice returned tweets to ``count``.
        """
        if count <= 0:
            return ([], None) if return_cursor else []

        # Enforce max count cap
        count = min(count, self._max_count)

        tweets = []  # type: List[Tweet]
        seen_ids = set()  # type: Set[str]
        cursor = start_cursor  # type: Optional[str]
        continuation_cursor = None  # type: Optional[str]
        attempts = 0
        max_attempts = int(math.ceil(count / 20.0)) + 2

        while len(tweets) < count and attempts < max_attempts:
            attempts += 1
            variables: Dict[str, Any]
            if override_base_variables:
                variables = {"count": min(count - len(tweets) + 5, 40)}
            else:
                variables = {
                    "count": min(count - len(tweets) + 5, 40),
                    "includePromotedContent": include_promoted,
                    "latestControlAvailable": True,
                    "requestContext": "launch",
                }
            if extra_variables:
                variables.update(extra_variables)
            if cursor:
                variables["cursor"] = cursor

            if use_post:
                data = self._graphql_post(operation_name, variables, FEATURES)
            else:
                data = self._graphql_get(operation_name, variables, FEATURES, field_toggles=field_toggles)
            new_tweets, next_cursor = parse_timeline_response(data, get_instructions)

            for tweet in new_tweets:
                if tweet.id and tweet.id not in seen_ids:
                    seen_ids.add(tweet.id)
                    tweets.append(tweet)

            if not next_cursor:
                continuation_cursor = None
                break
            if next_cursor == cursor:
                logger.debug("Timeline pagination stopped because cursor did not advance: %s", next_cursor)
                continuation_cursor = None
                break
            continuation_cursor = next_cursor
            cursor = next_cursor

            if not new_tweets:
                logger.debug("Timeline page returned no tweets but exposed next cursor; continuing pagination")

            # Rate-limit: sleep between paginated requests with jitter
            if len(tweets) < count and self._request_delay > 0:
                jitter = self._request_delay * random.uniform(0.7, 1.5)
                logger.debug("Sleeping %.1fs between requests", jitter)
                time.sleep(jitter)

        result_tweets = tweets[:count] if truncate else tweets
        if return_cursor:
            return result_tweets, continuation_cursor
        return result_tweets

    def _fetch_user_list(self, operation_name, user_id, count, get_instructions, use_post=False):
        # type: (str, str, int, Callable[[Any], Any], bool) -> List[UserProfile]
        """Generic user list fetcher (for followers/following) with pagination.

        Honours explicit ``count`` requests up to ``_ABSOLUTE_MAX_COUNT`` instead
        of clamping to ``rateLimit.maxCount`` (issue #50).
        """
        if count <= 0:
            return []
        if count > _ABSOLUTE_MAX_COUNT:
            logger.warning(
                "Requested %d users exceeds the safety ceiling; fetching %d",
                count,
                _ABSOLUTE_MAX_COUNT,
            )
            count = _ABSOLUTE_MAX_COUNT
        users = []  # type: List[UserProfile]
        seen_ids = set()  # type: Set[str]
        cursor = None  # type: Optional[str]
        attempts = 0
        max_attempts = int(math.ceil(count / 20.0)) + 2

        while len(users) < count and attempts < max_attempts:
            attempts += 1
            variables = {
                "userId": user_id,
                "count": min(count - len(users) + 5, 40),
                "includePromotedContent": False,
            }  # type: Dict[str, Any]
            if cursor:
                variables["cursor"] = cursor

            if use_post:
                data = self._graphql_post(operation_name, variables, FEATURES)
            else:
                data = self._graphql_get(operation_name, variables, FEATURES)
            instructions = get_instructions(data)
            if not instructions:
                logger.warning("No user list instructions found")
                break

            new_users = []  # type: List[UserProfile]
            next_cursor = None  # type: Optional[str]
            for instruction in instructions:
                entries = instruction.get("entries", [])
                for entry in entries:
                    content = entry.get("content", {})
                    entry_type = content.get("entryType", "")

                    if entry_type == "TimelineTimelineItem":
                        item = content.get("itemContent", {})
                        user_results = _deep_get(item, "user_results", "result")
                        if user_results:
                            user = parse_user_result(user_results)
                            if user:
                                new_users.append(user)
                    elif entry_type == "TimelineTimelineCursor":
                        if content.get("cursorType") == "Bottom":
                            next_cursor = content.get("value")

            for user in new_users:
                if user.id and user.id not in seen_ids:
                    seen_ids.add(user.id)
                    users.append(user)

            if not next_cursor:
                break
            if next_cursor == cursor:
                logger.debug("User list pagination stopped because cursor did not advance: %s", next_cursor)
                break
            cursor = next_cursor

            if not new_users:
                logger.debug("User list page returned no users but exposed next cursor; continuing pagination")

            if len(users) < count and self._request_delay > 0:
                time.sleep(self._request_delay * random.uniform(0.7, 1.5))

        return users[:count]

    # ── Internal: GraphQL request methods ────────────────────────────

    def _graphql_get(self, operation_name, variables, features, field_toggles=None):
        # type: (str, Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]) -> Dict[str, Any]
        """Issue GraphQL GET request with automatic stale-queryId retry."""
        query_id = _resolve_query_id(operation_name, prefer_fallback=True, url_fetch_fn=_url_fetch)
        url = _build_graphql_url(query_id, operation_name, variables, features, field_toggles)

        try:
            return self._api_get(url)
        except TwitterAPIError as exc:
            # Stale queryIds surface as HTTP 404/422 or GraphQL "Query: Unspecified".
            if _is_stale_query_error(exc):
                logger.info("Retrying %s with live queryId after stale-query response", operation_name)
                _invalidate_query_id(operation_name)
                refreshed_query_id = _resolve_query_id(
                    operation_name,
                    prefer_fallback=False,
                    url_fetch_fn=_url_fetch,
                    exclude_ids={query_id},
                )
                if refreshed_query_id != query_id:
                    retry_url = _build_graphql_url(refreshed_query_id, operation_name, variables, features, field_toggles)
                    return self._api_get(retry_url)
            raise

    def _graphql_post(self, operation_name, variables, features=None):
        # type: (str, Dict[str, Any], Optional[Dict[str, Any]]) -> Dict[str, Any]
        """Issue GraphQL POST request with automatic stale-queryId retry."""
        query_id = _resolve_query_id(operation_name, prefer_fallback=True, url_fetch_fn=_url_fetch)

        def _do_post(qid):
            # type: (str) -> Dict[str, Any]
            url = "https://x.com/i/api/graphql/%s/%s" % (qid, operation_name)
            body = {"variables": variables, "queryId": qid}  # type: Dict[str, Any]
            if features:
                body["features"] = features
            return self._api_request(url, method="POST", body=body)

        try:
            return _do_post(query_id)
        except TwitterAPIError as exc:
            if _is_stale_query_error(exc):
                logger.info("Retrying POST %s with live queryId after stale-query response", operation_name)
                _invalidate_query_id(operation_name)
                refreshed = _resolve_query_id(
                    operation_name,
                    prefer_fallback=False,
                    url_fetch_fn=_url_fetch,
                    exclude_ids={query_id},
                )
                if refreshed != query_id:
                    return _do_post(refreshed)
            raise

    # ── Internal: HTTP request engine ────────────────────────────────

    def _api_get(self, url):
        # type: (str) -> Dict[str, Any]
        """Make authenticated GET request to Twitter API."""
        return self._api_request(url, method="GET")

    def _api_request(self, url, method="GET", body=None):
        # type: (str, str, Optional[Dict[str, Any]]) -> Dict[str, Any]
        """Make authenticated request to Twitter API with retry on rate limits.

        Uses curl_cffi for Chrome TLS/JA3/HTTP2 fingerprint impersonation.
        Handles both GET and POST. Retries on HTTP 429 and JSON error code 88.
        """
        _assert_read_only(url, method)
        headers = self._build_headers(url=url, method=method)

        for attempt in range(self._max_retries + 1):
            try:
                response = _signed_send(method, url, headers, body)

                status_code = response.status_code
                if status_code == 429 and attempt < self._max_retries:
                    wait = self._retry_base_delay * (2 ** attempt) + random.uniform(0, 2)
                    logger.warning(
                        "Rate limited (429), retrying in %.1fs (attempt %d/%d)",
                        wait, attempt + 1, self._max_retries,
                    )
                    time.sleep(wait)
                    continue
                if status_code >= 400:
                    message = "Twitter API error %d: %s" % (status_code, self._redact(response.text[:500]))
                    raise TwitterAPIError(status_code, message)

                payload = response.text
            except TwitterAPIError:
                raise
            except Exception as exc:
                raise TwitterAPIError(0, "Twitter API network error: %s" % self._redact(str(exc)))

            try:
                parsed = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                raise TwitterAPIError(0, "Twitter API returned invalid JSON")

            if isinstance(parsed, dict) and parsed.get("errors"):
                err_msg = parsed["errors"][0].get("message", "Unknown error")
                # Rate limit can also surface as a JSON error (code 88)
                err_code = parsed["errors"][0].get("code", 0)
                if err_code == 88 and attempt < self._max_retries:
                    wait = self._retry_base_delay * (2 ** attempt) + random.uniform(0, 2)
                    logger.warning(
                        "Rate limited (code 88), retrying in %.1fs (attempt %d/%d)",
                        wait, attempt + 1, self._max_retries,
                    )
                    time.sleep(wait)
                    continue
                # Write operation rate limits (retweet/like/bookmark limits)
                # Code 348 = "retweet limit", 327 = "already retweeted"
                # Provide user-friendly message
                if err_code in (348, 349):
                    raise TwitterAPIError(
                        429, "Rate limited: %s (try again later, recommended wait: 15+ minutes)" % err_msg
                    )
                raise TwitterAPIError(0, "Twitter API returned errors: %s" % err_msg)

            # GraphQL write mutations return errors in data.errors (separate from top-level)
            if isinstance(parsed, dict) and "data" in parsed:
                data_obj = parsed["data"]
                if isinstance(data_obj, dict):
                    for key, val in data_obj.items():
                        if isinstance(val, dict) and val.get("errors"):
                            inner_errors = val["errors"]
                            if inner_errors:
                                inner_msg = inner_errors[0].get("message", "Unknown error")
                                raise TwitterAPIError(0, "Twitter API: %s" % inner_msg)

            return parsed

        # Should not be reached, but just in case
        raise TwitterAPIError(429, "Rate limited after %d retries" % self._max_retries)

    def _redact(self, text):
        # type: (str) -> str
        """Error text comes from outside; make sure it never repeats the login."""
        for secret in (getattr(self, "_auth_token", ""), getattr(self, "_ct0", "")):
            if secret:
                text = text.replace(secret, "[login]")
        return text

    # ── Internal: Anti-detection / headers ───────────────────────────

    @staticmethod
    def _ct_cache_path():
        # type: () -> str
        """Return path for transaction cache file."""
        home = os.path.expanduser("~")
        return os.path.join(home, ".twitter-cli", "transaction_cache.json")

    def _load_ct_cache(self):
        # type: () -> bool
        """Try to load ClientTransaction from cache.  Returns True on success."""
        try:
            cache_path = self._ct_cache_path()
            if not os.path.exists(cache_path):
                return False
            with open(cache_path, "r", encoding="utf-8") as f:
                cache = json.load(f)
            # Check TTL (1 hour)
            if time.time() - cache.get("created_at", 0) > 3600:
                return False
            home_html = cache.get("home_html", "")
            ondemand_text = cache.get("ondemand_text", "")
            if not home_html or not ondemand_text:
                return False
            home_page_response = bs4.BeautifulSoup(home_html, "html.parser")
            self._client_transaction = ClientTransaction(
                home_page_response=home_page_response,
                ondemand_file_response=ondemand_text,
            )
            _update_features_from_html(home_html)
            logger.info("ClientTransaction loaded from cache")
            return True
        except Exception as exc:
            logger.debug("Failed to load CT cache: %s", exc)
            return False

    def _save_ct_cache(self, home_html, ondemand_text):
        # type: (str, str) -> None
        """Save transaction data to cache file with owner-only permissions."""
        try:
            cache_path = self._ct_cache_path()
            cache_dir = os.path.dirname(cache_path)
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            _tighten_dir(Path(cache_dir))
            cache = {
                "home_html": home_html,
                "ondemand_text": ondemand_text,
                "created_at": time.time(),
            }
            with _open_owner_only(Path(cache_path)) as f:
                json.dump(cache, f)
            logger.debug("Saved CT cache to %s", cache_path)
        except Exception as exc:
            logger.debug("Failed to save CT cache: %s", exc)

    def _ct_bootstrap_cookie(self):
        # type: () -> Optional[str]
        """Return session cookie header for authenticated bootstrap, if available."""
        cookie_string = getattr(self, "_cookie_string", None)
        if cookie_string:
            return cookie_string
        auth_token = getattr(self, "_auth_token", "")
        ct0 = getattr(self, "_ct0", "")
        if auth_token and ct0:
            return "auth_token=%s; ct0=%s" % (auth_token, ct0)
        return None

    def _ensure_client_transaction(self):
        # type: () -> None
        """Initialize ClientTransaction for x-client-transaction-id header.

        Tries cache first (1h TTL), then fetches fresh responsive-web bootstrap
        HTML from x.com. Prefers unauthenticated ``https://x.com/i/jf/`` first
        (avoids sending session cookies or caching authenticated HTML on disk)
        and falls back to authenticated ``https://x.com/home`` if needed.
        Validates the full ``ClientTransaction(...)`` initialization inside the
        candidate loop so an incomplete/interstitial page cleanly falls back.
        """
        if self._ct_init_attempted:
            return
        self._ct_init_attempted = True

        # Try loading from cache first
        if self._load_ct_cache():
            return

        last_exc: Optional[Exception] = None
        try:
            # Use curl_cffi for ClientTransaction init to maintain consistent
            # Chrome TLS fingerprint. Using Python requests here would leak
            # a different TLS fingerprint on the same IP — a detection vector.
            cffi_session = _get_cffi_session()
            base_headers = dict(_gen_ct_headers())
            cookie_header = self._ct_bootstrap_cookie()

            candidates = [("https://x.com/i/jf/", dict(base_headers), False)]
            if cookie_header:
                auth_headers = dict(base_headers)
                auth_headers["Cookie"] = cookie_header
                candidates.append(("https://x.com/home", auth_headers, True))

            for bootstrap_url, req_headers, is_authenticated in candidates:
                try:
                    if is_authenticated:
                        resp = _signed_send("GET", bootstrap_url, req_headers, timeout=10)
                    else:
                        resp = cffi_session.get(
                            bootstrap_url, headers=req_headers, timeout=10, allow_redirects=False,
                        )
                    resp_status = getattr(resp, "status_code", 200)
                    if isinstance(resp_status, int) and resp_status >= 400:
                        raise ValueError("HTTP %s from %s" % (resp_status, bootstrap_url))
                    soup = bs4.BeautifulSoup(resp.content, "html.parser")
                    ondemand_url = get_ondemand_file_url(response=soup)
                    if not ondemand_url:
                        raise ValueError("No ondemand.s URL found at %s" % bootstrap_url)

                    # Fetch ondemand JS bundle without session cookies (CDN asset).
                    ondemand_file = cffi_session.get(
                        ondemand_url, headers=base_headers, timeout=10, allow_redirects=False,
                    )
                    ondemand_status = getattr(ondemand_file, "status_code", 200)
                    if isinstance(ondemand_status, int) and ondemand_status >= 400:
                        raise ValueError(
                            "HTTP %s from %s" % (ondemand_status, ondemand_url)
                        )
                    ct = ClientTransaction(
                        home_page_response=soup,
                        ondemand_file_response=ondemand_file.text,
                    )
                    self._client_transaction = ct
                    logger.info(
                        "ClientTransaction initialized for x-client-transaction-id (via %s)",
                        bootstrap_url,
                    )
                    _update_features_from_html(resp.text)
                    # Only cache unauthenticated HTML to disk to avoid persisting
                    # account state from authenticated /home payloads.
                    if not is_authenticated:
                        self._save_ct_cache(resp.text, ondemand_file.text)
                    return
                except Exception as exc:
                    last_exc = exc
                    logger.debug(
                        "ClientTransaction bootstrap candidate %s failed: %s", bootstrap_url, exc
                    )
                    continue

            raise last_exc or ValueError("Failed to initialize ClientTransaction from x.com")
        except Exception as exc:
            logger.warning(
                "Failed to init ClientTransaction: %s — x-client-transaction-id is "
                "UNAVAILABLE. Write requests will be REFUSED (unsigned POSTs risk "
                "account flags/suspension). Run `twitter doctor` to diagnose.",
                exc,
            )

    def _build_headers(self, url="", method="GET"):
        # type: (str, str) -> Dict[str, str]
        """Build shared headers for authenticated API calls."""
        headers = {
            "Authorization": "Bearer %s" % BEARER_TOKEN,
            "Cookie": self._cookie_string or "auth_token=%s; ct0=%s" % (self._auth_token, self._ct0),
            "X-Csrf-Token": self._ct0,
            "X-Twitter-Active-User": "yes",
            "X-Twitter-Auth-Type": "OAuth2Session",
            "X-Twitter-Client-Language": get_twitter_client_language(),
            "User-Agent": get_user_agent(),
            "Origin": "https://x.com",
            "Referer": "https://x.com/",
            "Accept": "*/*",
            "Accept-Language": get_accept_language(),
            "sec-ch-ua": get_sec_ch_ua(),
            "sec-ch-ua-mobile": SEC_CH_UA_MOBILE,
            "sec-ch-ua-platform": get_sec_ch_ua_platform(),
            "sec-ch-ua-arch": get_sec_ch_ua_arch(),
            "sec-ch-ua-bitness": SEC_CH_UA_BITNESS,
            "sec-ch-ua-full-version": get_sec_ch_ua_full_version(),
            "sec-ch-ua-full-version-list": get_sec_ch_ua_full_version_list(),
            "sec-ch-ua-model": SEC_CH_UA_MODEL,
            "sec-ch-ua-platform-version": get_sec_ch_ua_platform_version(),
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        if method == "POST":
            headers["Content-Type"] = "application/json"
            headers["Referer"] = "https://x.com/compose/post"
            headers["Priority"] = "u=1, i"
        # Generate x-client-transaction-id. X gates writes and POST queries on
        # this header; an unsigned POST is treated as automation and can trigger
        # 344 errors or account suspension. Fail CLOSED by default.
        tid = None
        if self._client_transaction and url:
            try:
                path = urllib.parse.urlparse(url).path
                tid = self._client_transaction.generate_transaction_id(
                    method=method, path=path,
                )
            except Exception as exc:
                logger.debug("Failed to generate transaction id: %s", exc)
        if tid:
            headers["X-Client-Transaction-Id"] = tid
        elif method == "POST":
            msg = (
                "REFUSING unsigned write: x-client-transaction-id is not available "
                "(ClientTransaction failed to init). X treats unsigned POST requests as "
                "automation and can flag or suspend the account. Fix the ClientTransaction "
                "bootstrap."
            )
            logger.error("%s", msg)
            raise TwitterAPIError(0, msg)
        return headers
