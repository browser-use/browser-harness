from pathlib import Path

import pytest
from types import SimpleNamespace

from browser_harness import macos


@pytest.fixture(autouse=True)
def _no_factory_use(tmp_path, monkeypatch):
    """No Factory Use node here unless a test makes one (this Mac may have one)."""
    monkeypatch.setenv("FU_DATA", str(tmp_path / "no-fu-node"))
    monkeypatch.setattr(macos.time, "sleep", lambda s: None)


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


# --- Factory Use: the sandbox denies osascript, the app presses Allow --------

def _factory_use(tmp_path, monkeypatch, chat="c-42"):
    d = tmp_path / "fu-node"
    d.mkdir()
    monkeypatch.setenv("FU_DATA", str(d))
    monkeypatch.setenv("FU_CHAT", chat)
    return d / "chrome-allow"


def _ready_after(monkeypatch, n):
    """daemon_browser_ready() is False n times, then True (the app clicked)."""
    answers = iter([False] * n + [True] * 100)
    monkeypatch.setattr(macos, "daemon_browser_ready", lambda: next(answers))


def _assert_request(path, chat="c-42"):
    import json, time
    req = json.loads(path.read_text())
    assert req["chat"] == chat
    assert 0 <= time.time() - req["at"] < 5
    assert not list(path.parent.glob(".chrome-allow.*"))  # written via a temp file, renamed


def test_mac_approve_untrusted_in_the_box_asks_factory_use_and_waits(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _enable_chrome_toggle(monkeypatch)
    req = _factory_use(tmp_path, monkeypatch)
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: False)
    monkeypatch.setattr(macos.subprocess, "run", lambda *a, **k: pytest.fail("osascript must not run"))
    _ready_after(monkeypatch, 4)  # the first check, then three polls before the app's click lands

    assert macos.approve_remote_debugging() == ("ready", None)
    assert "requested Allow from the Factory Use app" in capsys.readouterr().err
    _assert_request(req)


@pytest.mark.parametrize("stderr", [
    "execution error: Not authorized to send Apple events to System Events. (-1743)",
    "osascript: sandbox: deny(1) appleevent-send com.apple.systemevents",
    "osascript is not allowed assistive access. (-25211)",
])
def test_mac_approve_sandbox_denied_osascript_asks_factory_use(tmp_path, monkeypatch, capsys, stderr):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _enable_chrome_toggle(monkeypatch)
    req = _factory_use(tmp_path, monkeypatch, chat="")
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: True)
    monkeypatch.setattr(
        macos.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=stderr),
    )
    _ready_after(monkeypatch, 2)

    assert macos.approve_remote_debugging() == ("ready", None)
    assert "requested Allow from the Factory Use app" in capsys.readouterr().err
    _assert_request(req, chat="")


def test_mac_approve_osascript_refused_to_run_asks_factory_use(tmp_path, monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _enable_chrome_toggle(monkeypatch)
    req = _factory_use(tmp_path, monkeypatch)
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: None)

    def refused(*a, **k):
        raise PermissionError(1, "Operation not permitted", "osascript")

    monkeypatch.setattr(macos.subprocess, "run", refused)
    _ready_after(monkeypatch, 1)

    assert macos.approve_remote_debugging() == ("ready", None)
    assert req.exists()


def test_mac_approve_factory_use_never_clicks_says_where_to_look(tmp_path, monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _enable_chrome_toggle(monkeypatch)
    _factory_use(tmp_path, monkeypatch)
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: False)
    monkeypatch.setattr(macos, "daemon_browser_ready", lambda: False)
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(macos.time, "monotonic", lambda: next(clock))

    status, detail = macos.approve_remote_debugging()

    assert status == "not-found"
    assert "requested Allow from the Factory Use app" in detail
    assert "Accessibility" in detail


def test_mac_approve_without_factory_use_keeps_the_accessibility_answer(monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    _no_ready_daemon(monkeypatch)
    _enable_chrome_toggle(monkeypatch)
    monkeypatch.setattr(
        macos.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="Not authorized to send Apple events (-1743)"),
    )

    assert macos.approve_remote_debugging() == ("accessibility-required", macos._ACCESSIBILITY_DETAIL)


def test_request_allow_if_boxed_only_when_untrusted_and_factory_use_is_here(tmp_path, monkeypatch):
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: False)
    assert macos.request_allow_if_boxed() is False  # no Factory Use node
    req = _factory_use(tmp_path, monkeypatch)
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: True)
    assert macos.request_allow_if_boxed() is False  # it can click itself
    assert not req.exists()
    monkeypatch.setattr(macos, "_accessibility_trusted", lambda: False)
    assert macos.request_allow_if_boxed() is True
    _assert_request(req)
    monkeypatch.setattr(macos.platform, "system", lambda: "Linux")
    req.unlink()
    assert macos.request_allow_if_boxed() is False
