"""Login: the x.com cookies of one Chrome profile on this machine, read in this process only.

Deliberately smaller than upstream: no other browsers, no cookies from environment variables, no
subprocess and no package fetched at run time. Cookie values are never logged or written to disk.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from .constants import BEARER_TOKEN, get_user_agent
from .exceptions import AuthenticationError

logger = logging.getLogger(__name__)

_CHROME_DIRS = {
    "darwin": Path("Library/Application Support/Google/Chrome"),
    "linux": Path(".config/google-chrome"),
}


def _is_x_domain(domain: str) -> bool:
    host = domain.lstrip(".")
    return host in ("x.com", "twitter.com") or host.endswith((".x.com", ".twitter.com"))


def cookie_file() -> Path:
    """Cookie database of the configured Chrome profile (TWITTER_CHROME_PROFILE, default "Default")."""
    profile = os.environ.get("TWITTER_CHROME_PROFILE", "").strip() or "Default"
    if "/" in profile or profile.startswith("."):
        raise AuthenticationError("TWITTER_CHROME_PROFILE must be a profile folder name, such as Default")
    base = _CHROME_DIRS.get(sys.platform)
    if base is None:
        raise AuthenticationError("Only Chrome on macOS and Linux is supported")
    folder = Path.home() / base / profile
    network = folder / "Network" / "Cookies"
    return network if network.exists() else folder / "Cookies"


def _from_jar(jar: Any) -> Optional[Dict[str, str]]:
    """Keep only x.com/twitter.com cookies; None unless both login cookies are there."""
    # x.com wins over the legacy twitter.com cookie of the same name.
    jar = sorted(jar, key=lambda c: "x.com" in (c.domain or ""))
    found = {c.name: c.value for c in jar if c.name and c.value and _is_x_domain(c.domain or "")}
    if "auth_token" not in found or "ct0" not in found:
        return None
    return {
        "auth_token": found["auth_token"],
        "ct0": found["ct0"],
        "cookie_string": "; ".join("%s=%s" % item for item in found.items()),
    }


def get_cookies() -> Dict[str, str]:
    """Return the login cookies, or raise AuthenticationError saying what to do."""
    path = cookie_file()
    if not path.exists():
        raise AuthenticationError("Chrome profile not found: %s" % path.parent)
    import browser_cookie3

    try:
        jar = browser_cookie3.chrome(cookie_file=str(path), domain_name="x.com")
    except Exception as exc:
        raise AuthenticationError(
            "Could not read Chrome cookies (%s). If macOS asked for Keychain access, allow it." % type(exc).__name__
        ) from exc
    cookies = _from_jar(jar)
    if cookies is None:
        raise AuthenticationError("Not signed in to x.com in Chrome profile '%s'. Sign in there." % path.parent.name)
    return cookies


def verify_cookies(auth_token: str, ct0: str, cookie_string: Optional[str] = None) -> Dict[str, Any]:
    """Ask X whose cookies these are. Raises AuthenticationError when they are rejected."""
    from .client import _get_cffi_session

    headers = {
        "Authorization": "Bearer %s" % BEARER_TOKEN,
        "Cookie": cookie_string or "auth_token=%s; ct0=%s" % (auth_token, ct0),
        "X-Csrf-Token": ct0,
        "X-Twitter-Active-User": "yes",
        "X-Twitter-Auth-Type": "OAuth2Session",
        "User-Agent": get_user_agent(),
    }
    resp = _get_cffi_session().get(
        "https://x.com/i/api/1.1/account/settings.json", headers=headers, timeout=10, allow_redirects=False
    )
    if resp.status_code in (401, 403):
        raise AuthenticationError("X rejected the login (HTTP %d). Sign in to x.com in Chrome again." % resp.status_code)
    return {"screen_name": resp.json().get("screen_name", "")} if resp.status_code == 200 else {}
