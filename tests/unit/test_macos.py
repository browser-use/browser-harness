from pathlib import Path

import pytest
from types import SimpleNamespace

from browser_harness import macos


def _enable_chrome_toggle(monkeypatch):
    chrome_root = Path("/tmp/Google Chrome")
    monkeypatch.setattr(macos, "_google_chrome_root", lambda: chrome_root)
    monkeypatch.setattr(
        macos,
        "remote_debugging_toggle_profiles",
        lambda: [chrome_root],
    )


def _no_ready_daemon(monkeypatch):
    monkeypatch.setattr(macos, "daemon_browser_ready", lambda: False)
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: True)


def test_mac_approve_requires_the_persistent_chrome_checkbox(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _no_ready_daemon(monkeypatch)
    monkeypatch.setattr(macos, "_google_chrome_root", lambda: Path("/tmp/Google Chrome"))
    monkeypatch.setattr(macos, "remote_debugging_toggle_profiles", lambda: [])
    monkeypatch.setattr(macos, "unreadable_note", lambda: "")  # this machine's Chrome profile may be unreadable

    status, detail = macos.approve_remote_debugging()

    assert status == "setup-required"
    assert "chrome://inspect/#remote-debugging" in detail


def test_mac_approve_runs_osascript_only_after_checkbox_is_enabled(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _no_ready_daemon(monkeypatch)
    _enable_chrome_toggle(monkeypatch)
    calls = []
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs))
        or SimpleNamespace(returncode=0, stdout="ready\n", stderr=""),
    )

    status, detail = macos.approve_remote_debugging()

    assert (status, detail) == ("ready", None)
    assert calls[0][0] == (["osascript"],)
    assert "Allow remote debugging?" in calls[0][1]["input"]
    assert "AXPress" in calls[0][1]["input"]
    assert "activate" not in calls[0][1]["input"]


def test_mac_approve_returns_not_found_without_a_prompt(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _no_ready_daemon(monkeypatch)
    _enable_chrome_toggle(monkeypatch)
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="not-found\n", stderr=""),
    )

    status, detail = macos.approve_remote_debugging()

    assert status == "not-found"
    assert "retry the browser command" in detail


def test_mac_approve_returns_ready_without_running_osascript(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos, "daemon_browser_ready", lambda: True)
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not run")),
    )

    assert macos.approve_remote_debugging() == ("ready", None)


def test_mac_approve_detects_user_accepting_while_it_checks(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: True)
    _enable_chrome_toggle(monkeypatch)
    readiness = iter([False, True])
    monkeypatch.setattr(macos, "daemon_browser_ready", lambda: next(readiness))
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="not-found\n", stderr=""),
    )

    assert macos.approve_remote_debugging() == ("ready", None)


def test_mac_approve_cli_treats_ready_as_success(monkeypatch, capsys):
    monkeypatch.setattr(macos, "approve_remote_debugging", lambda: ("ready", None))

    assert macos.run_cli([]) == 0
    assert capsys.readouterr().out == "ready\n"


def test_mac_approve_maps_pending_accessibility_consent_to_guidance(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _no_ready_daemon(monkeypatch)
    _enable_chrome_toggle(monkeypatch)
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            macos.subprocess.TimeoutExpired(["osascript"], 5)
        ),
    )

    status, detail = macos.approve_remote_debugging()

    assert status == "accessibility-required"
    assert "Accessibility" in detail


def test_mac_approve_is_unavailable_off_macos(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Linux")

    assert macos.approve_remote_debugging() == (
        "unsupported",
        "mac-approve is only available on macOS",
    )


def test_mac_approve_reports_missing_accessibility_without_running_osascript(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos, "daemon_browser_ready", lambda: False)
    _enable_chrome_toggle(monkeypatch)
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: False)
    monkeypatch.setattr(macos.subprocess, "run", lambda *a, **k: pytest.fail("osascript must not run"))

    status, detail = macos.approve_remote_debugging()

    assert status == "accessibility-required"
    assert "Accessibility" in detail


def test_mac_approve_accepts_any_chromium_family_toggle(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _no_ready_daemon(monkeypatch)
    monkeypatch.setattr(macos, "_google_chrome_root", lambda: Path("/tmp/Google Chrome"))
    monkeypatch.setattr(macos, "remote_debugging_toggle_profiles", lambda: [Path("/tmp/BraveSoftware/Brave-Browser")])
    calls = []
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs))
        or SimpleNamespace(returncode=0, stdout="ready\n", stderr=""),
    )

    assert macos.approve_remote_debugging() == ("ready", None)
    script = calls[0][1]["input"]
    assert '"Brave Browser"' in script
    assert '"Brave Origin"' in script and '"Arc"' in script  # from admin._BROWSER_LAUNCH
    assert '"Microsoft Edge"' in script
    assert "AXHeading" in script
    assert "activate" not in script


def test_mac_approve_script_compiles(tmp_path):
    import shutil, subprocess
    if not shutil.which("osacompile"):
        pytest.skip("requires macOS osacompile")
    res = subprocess.run(
        ["osacompile", "-o", str(tmp_path / "approve.scpt")],
        input=macos._APPLESCRIPT, text=True, capture_output=True, check=False,
    )
    assert res.returncode == 0, res.stderr


def test_mac_approve_names_an_unreadable_local_state_and_still_clicks(monkeypatch, capsys):
    """A sandbox that can't read Local State says so instead of asking to enable the toggle."""
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("BU_CDP_WS", raising=False)
    monkeypatch.delenv("BU_CDP_URL", raising=False)
    _no_ready_daemon(monkeypatch)
    monkeypatch.setattr(macos, "remote_debugging_toggle_profiles", lambda: [])
    monkeypatch.setattr(macos, "unreadable_note", lambda: "cannot read /L/Local State: permission denied")
    monkeypatch.setattr(
        macos.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="ready\n", stderr=""),
    )

    assert macos.approve_remote_debugging() == ("ready", None)
    err = capsys.readouterr().err
    assert "cannot read /L/Local State: permission denied" in err
    assert "enable" not in err


def test_mac_approve_with_bu_cdp_ws_skips_the_toggle_check(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("BU_CDP_WS", "ws://127.0.0.1:9222/devtools/browser/x")
    _no_ready_daemon(monkeypatch)
    monkeypatch.setattr(macos, "remote_debugging_toggle_profiles", lambda: [])
    monkeypatch.setattr(macos, "unreadable_note", lambda: "")
    monkeypatch.setattr(
        macos.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="ready\n", stderr=""),
    )

    assert macos.approve_remote_debugging() == ("ready", None)
