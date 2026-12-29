"""Run the command in the desktop session when it was started from a background one.

macOS gives Chrome's cookie key only to processes of the logged-in desktop. Agents often live elsewhere
(a background service, ssh), so the same command is handed to a one-off launchd job there. Only its output
comes back, through a private folder that is removed at once; the key and the login never leave the job.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import List, Optional

_LAUNCHCTL = "/bin/launchctl"
_PASSED_ON = ("HOME", "USER", "LANG", "LC_ALL", "OUTPUT", "TWITTER_CHROME_PROFILE")
_WAIT_SECONDS = 600
# The exit code is moved into place last, so a finished job always has complete output.
_RUN = (
    'd=$1; cd "$2" 2>/dev/null || cd /; shift 2; "$@" >"$d/out" 2>"$d/err" </dev/null; '
    'echo $? >"$d/part"; mv "$d/part" "$d/code"'
)


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([_LAUNCHCTL, *args], capture_output=True, text=True, timeout=20)


def needed() -> bool:
    """True in a background session of a user who is also logged in to the desktop."""
    if sys.platform != "darwin":
        return False
    if _launchctl("managername").stdout.strip() == "Aqua":
        return False
    return _launchctl("print", "gui/%d" % os.getuid()).returncode == 0


def run(command: List[str]) -> Optional[int]:
    """Run ``command`` in the desktop session and return its exit code; None when that was not possible."""
    folder = Path(tempfile.mkdtemp(prefix="twitter-"))  # 0700
    label = "dev.hamper.twitter.%s" % uuid.uuid4().hex[:12]
    domain = "gui/%d" % os.getuid()
    job = {
        "Label": label,
        "ProgramArguments": ["/bin/sh", "-c", _RUN, "sh", str(folder), os.getcwd(), *command],
        "EnvironmentVariables": {key: os.environ[key] for key in _PASSED_ON if key in os.environ},
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "Umask": 0o077,
    }
    plist = folder / "job.plist"
    try:
        plist.write_bytes(plistlib.dumps(job))
        if _launchctl("bootstrap", domain, str(plist)).returncode != 0:
            return None
        deadline = time.monotonic() + _WAIT_SECONDS
        while not (folder / "code").exists():
            if time.monotonic() > deadline:
                sys.stderr.write("twitter: the desktop session did not answer in time\n")
                return 1
            time.sleep(0.1)
        sys.stdout.write((folder / "out").read_text(encoding="utf-8", errors="replace"))
        sys.stderr.write((folder / "err").read_text(encoding="utf-8", errors="replace"))
        return int((folder / "code").read_text().strip() or 1)
    finally:
        _launchctl("bootout", "%s/%s" % (domain, label))
        shutil.rmtree(folder, ignore_errors=True)


def main(launcher: str, args: List[str]) -> None:
    """Entry point of the installed command."""
    from .cli import _exit_with_error, cli
    from .exceptions import TwitterError

    offline = not args or args[0] in ("completion", "--version") or "--help" in args
    if not offline and "TWITTER_IN_DESKTOP" not in os.environ and needed():
        code = run(["/usr/bin/env", "TWITTER_IN_DESKTOP=1", launcher, *args])
        if code is not None:
            sys.exit(code)
    sys.argv = ["twitter", *args]
    try:
        cli(prog_name="twitter")
    except (TwitterError, RuntimeError) as exc:
        _exit_with_error(exc)  # one readable line instead of a traceback
