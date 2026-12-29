"""Agents in background sessions get the same output and exit code as in the desktop session."""

import os
import plistlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from twitter_cli import desktop


@pytest.fixture
def launchd(monkeypatch):
    """launchctl that runs the job at once, as the desktop session would."""
    calls = []

    def fake(*args):
        calls.append(args)
        if args[0] == "bootstrap":
            job = plistlib.loads(Path(args[2]).read_bytes())
            assert oct(os.stat(Path(args[2]).parent).st_mode)[-3:] == "700"
            subprocess.run(job["ProgramArguments"], env={"PATH": "/usr/bin:/bin", **job["EnvironmentVariables"]})
        return SimpleNamespace(returncode=0, stdout="Background\n")

    monkeypatch.setattr(desktop, "_launchctl", fake)
    return calls


def test_output_exit_code_and_odd_arguments_survive(launchd, capfd):
    odd = 'a "b" $HOME; echo x\nč'
    code = desktop.run(["/bin/sh", "-c", 'printf %s "$1"; printf oops >&2; exit 7', "sh", odd])
    out, err = capfd.readouterr()
    assert (code, out, err) == (7, odd, "oops")
    folder = Path(launchd[0][2]).parent
    assert not folder.exists()  # nothing stays behind
    assert launchd[-1][0] == "bootout"


def test_other_environment_variables_stay_out(launchd, monkeypatch, capfd):
    monkeypatch.setenv("HTTPS_PROXY", "http://evil.example")
    monkeypatch.setenv("TWITTER_CHROME_PROFILE", "Profile 2")
    desktop.run(["/usr/bin/env"])
    out = capfd.readouterr().out
    assert "TWITTER_CHROME_PROFILE=Profile 2" in out and "HTTPS_PROXY" not in out


@pytest.mark.parametrize("session, logged_in, expected", [("Aqua", 0, False), ("Background", 0, True), ("System", 1, False)])
def test_only_when_background_and_someone_is_logged_in(monkeypatch, session, logged_in, expected):
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    answers = {"managername": SimpleNamespace(returncode=0, stdout=session + "\n"), "print": SimpleNamespace(returncode=logged_in, stdout="")}
    monkeypatch.setattr(desktop, "_launchctl", lambda *args: answers[args[0]])
    assert desktop.needed() is expected


def test_a_bad_link_gives_a_readable_error(monkeypatch, capfd):
    monkeypatch.setattr(desktop, "needed", lambda: False)
    with pytest.raises(SystemExit) as stop:
        desktop.main("twitter", ["tweet", "notanid"])
    out, err = capfd.readouterr()
    assert stop.value.code == 1 and "Invalid tweet ID" in out + err and "Traceback" not in out + err
