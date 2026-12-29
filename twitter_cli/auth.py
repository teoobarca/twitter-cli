"""Login: the x.com cookies of one Chrome profile on this machine, read in this process only.

Deliberately smaller than upstream: no other browsers, no cookies from environment variables, no
subprocess and no package fetched at run time. Cookie values are never logged or written to disk.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from Cryptodome.Cipher import AES

from .constants import BEARER_TOKEN, get_user_agent
from .exceptions import AuthenticationError

logger = logging.getLogger(__name__)

# Exact hosts, so nothing else in the profile is ever selected or decrypted. x.com last: it wins.
_HOSTS = (".twitter.com", "twitter.com", ".x.com", "x.com")


def cookie_file() -> Path:
    """Cookie database of the configured Chrome profile (TWITTER_CHROME_PROFILE, default "Default")."""
    if sys.platform != "darwin":
        raise AuthenticationError("Only Chrome on macOS is supported")
    profile = os.environ.get("TWITTER_CHROME_PROFILE", "").strip() or "Default"
    if "/" in profile or profile.startswith("."):
        raise AuthenticationError("TWITTER_CHROME_PROFILE must be a profile folder name, such as Default")
    folder = Path.home() / "Library/Application Support/Google/Chrome" / profile
    network = folder / "Network" / "Cookies"
    return network if network.exists() else folder / "Cookies"


def _rows(path: Path) -> Tuple[int, Iterable[Tuple[str, str, bytes]]]:
    """(database version, x.com cookies) straight from the file: read-only, no copy, no lock."""
    db = sqlite3.connect("%s?mode=ro&immutable=1" % path.as_uri(), uri=True)
    try:
        version = int(db.execute("select value from meta where key = 'version'").fetchone()[0])
        rows = db.execute(
            "select host_key, name, encrypted_value from cookies where host_key in (?, ?, ?, ?)", _HOSTS
        ).fetchall()
    finally:
        db.close()
    return version, sorted(rows, key=lambda row: _HOSTS.index(row[0]))


def _keychain_password() -> bytes:
    """The key Chrome encrypts its cookies with. macOS may ask the user to allow this."""
    done = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-w", "-a", "Chrome", "-s", "Chrome Safe Storage"],
        capture_output=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise AuthenticationError("macOS did not give access to Chrome's cookie key. Allow it in the Keychain dialog.")
    return done.stdout.strip()


def _decrypt(value: bytes, key: bytes, host: str, version: int) -> str:
    """Chrome on macOS: "v10" + AES-128-CBC; since database version 24 the text starts with sha256(host)."""
    if value[:3] != b"v10":
        return ""
    plain = AES.new(key, AES.MODE_CBC, b" " * 16).decrypt(value[3:])
    plain = plain[: -plain[-1]]
    if version >= 24:
        if plain[:32] != hashlib.sha256(host.encode()).digest():
            return ""
        plain = plain[32:]
    return plain.decode("utf-8", "ignore")


def get_cookies() -> Dict[str, str]:
    """Return the login cookies, or raise AuthenticationError saying what to do."""
    path = cookie_file()
    if not path.exists():
        raise AuthenticationError("Chrome profile not found: %s" % path.parent)
    try:
        version, rows = _rows(path)
    except (sqlite3.Error, TypeError, ValueError) as exc:
        raise AuthenticationError("Could not read Chrome's cookie database (%s)" % type(exc).__name__) from exc
    found: Dict[str, str] = {}
    if any(name == "auth_token" for _, name, _ in rows):
        key = hashlib.pbkdf2_hmac("sha1", _keychain_password(), b"saltysalt", 1003, 16)
        for host, name, value in rows:
            text = _decrypt(value, key, host, version)
            if text:
                found[name] = text
    if "auth_token" not in found or "ct0" not in found:
        raise AuthenticationError("Not signed in to x.com in Chrome profile '%s'. Sign in there." % path.parent.name)
    return {
        "auth_token": found["auth_token"],
        "ct0": found["ct0"],
        "cookie_string": "; ".join("%s=%s" % item for item in found.items()),
    }


def verify_cookies(auth_token: str, ct0: str, cookie_string: Optional[str] = None) -> Dict[str, Any]:
    """Ask X whose cookies these are. Raises AuthenticationError when they are rejected."""
    from .client import _signed_send

    headers = {
        "Authorization": "Bearer %s" % BEARER_TOKEN,
        "Cookie": cookie_string or "auth_token=%s; ct0=%s" % (auth_token, ct0),
        "X-Csrf-Token": ct0,
        "X-Twitter-Active-User": "yes",
        "X-Twitter-Auth-Type": "OAuth2Session",
        "User-Agent": get_user_agent(),
    }
    resp = _signed_send("GET", "https://x.com/i/api/1.1/account/settings.json", headers, timeout=10)
    if resp.status_code in (401, 403):
        raise AuthenticationError("X rejected the login (HTTP %d). Sign in to x.com in Chrome again." % resp.status_code)
    return {"screen_name": resp.json().get("screen_name", "")} if resp.status_code == 200 else {}
