import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from browser_harness import telemetry

REAL_POST_DETACHED = telemetry.post_detached  # conftest swaps it for a no-op; here Popen is faked instead
REAL_POPEN = subprocess.Popen  # _isolated fakes it for every test


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("BH_CONFIG_DIR", str(tmp_path))
    for name in telemetry.DISABLE_ENVS:
        monkeypatch.delenv(name, raising=False)
    popen = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: popen.append(a) or MagicMock())
    monkeypatch.setattr(telemetry, "post_detached", REAL_POST_DETACHED)
    yield popen
    telemetry.set_sink()


def test_sink_receives_cli_event_under_its_install_id_instead_of_posthog(_isolated):
    sent = []
    telemetry.set_sink(sent.append, install_id=lambda create: "dev-1" if create else None)
    telemetry.capture_cli_event(action="run", command="exec", exit_code=0)
    assert len(sent) == 1
    assert sent[0]["event"] == "cli_event"
    assert sent[0]["distinct_id"] == "dev-1"
    assert sent[0]["properties"]["command"] == "exec"
    assert not telemetry._config_path().exists()  # no harness install id was created
    assert _isolated == []  # the detached PostHog sender never ran


def test_sink_enabled_gate_is_anded_with_harness_opt_outs(monkeypatch):
    sent = []
    telemetry.set_sink(sent.append, enabled=lambda: False)
    assert telemetry.is_enabled() is False
    telemetry.capture("x")
    assert sent == []

    telemetry.set_sink(sent.append, enabled=lambda: True)
    monkeypatch.setenv("BH_TELEMETRY", "0")
    assert telemetry.is_enabled() is False  # the harness opt-out still wins
    monkeypatch.delenv("BH_TELEMETRY")
    telemetry.capture("x")
    assert [p["event"] for p in sent] == ["x"]


def test_sink_status_post_processes_status_and_telemetry_cli(capsys):
    telemetry.set_sink(install_id=lambda create: "dev-1", status=lambda out: {**out, "enabled": False, "by": "sink"})
    out = telemetry.status()
    assert out["enabled"] is False and out["by"] == "sink" and out["install_id"] == "dev-1"
    assert telemetry.run_telemetry_cli(["disable"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["disabled_by_config"] is True and printed["by"] == "sink"


def test_set_sink_without_arguments_restores_the_default_sender(_isolated):
    telemetry.set_sink(lambda payload: None)
    telemetry.set_sink()
    telemetry.capture("x")
    assert len(_isolated) == 1  # the detached PostHog sender ran again


CDP_URLS = [
    ("ws://127.0.0.1:49321/devtools/browser/abc", "local"),
    ("http://localhost:49321", "local"),
    ("http://[::1]:49321", "local"),
    ("127.0.0.2:49321", "local"),
    ("http://0.0.0.0:49321", "local"),
    ("wss://0123abcd-session.cdp.browser-use.com/devtools/browser/uuid", "cloud"),
    ("wss://chrome-box.corp-internal.example:49321/devtools/browser/abc", "remote"),
    ("http://10.20.30.40:49321", "remote"),
    ("my-box.tailnet-x.ts.net:49321", "remote"),
]


@pytest.mark.parametrize("env", ["BU_CDP_WS", "BU_CDP_URL"])
@pytest.mark.parametrize("url,kind", CDP_URLS)
def test_cli_event_sends_the_cdp_kind_never_its_host_ip_or_port(monkeypatch, env, url, kind):
    jobs = []

    class FakePopen:  # the detached sender's stdin is the request it would POST: nothing is spawned or sent
        def __init__(self, *args, **kwargs):
            self.stdin = MagicMock()
            self.stdin.write = lambda data: jobs.append(json.loads(data))

    monkeypatch.delenv("BU_CDP_WS", raising=False)
    monkeypatch.delenv("BU_CDP_URL", raising=False)
    monkeypatch.setenv(env, url)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    telemetry.capture_cli_event(action="run", command="exec", browser="cdp", exit_code=0)
    props = jobs[0]["payload"]["properties"]
    assert props["cdp_kind"] == kind and "cdp_url" not in props
    sent = json.dumps(jobs[0]["payload"])
    for part in ("127.0.0", "0.0.0.0", "localhost", "::1", "0123abcd", "browser-use.com", "chrome-box", "corp-internal",
                 "10.20.30.40", "tailnet-x", "49321"):
        assert part not in sent


def test_cli_event_has_no_cdp_kind_without_a_cdp_endpoint(monkeypatch):
    sent = []
    telemetry.set_sink(sent.append)
    monkeypatch.delenv("BU_CDP_WS", raising=False)
    monkeypatch.delenv("BU_CDP_URL", raising=False)
    telemetry.capture_cli_event(action="run", command="exec", browser="local", exit_code=0)
    assert sent[0]["properties"]["cdp_kind"] is None


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_detached_sender_gets_no_console_window_on_windows(monkeypatch, platform):
    """browser-use/browser-use#6474, harness side: Windows ignores start_new_session, so a sender spawned by a process with
    no console (an MCP host, pythonw) got a new, visible console. CREATE_NO_WINDOW, never DETACHED_PROCESS (it turns
    CREATE_NO_WINDOW off)."""
    spawned = []

    class FakePopen:
        def __init__(self, *args, **kwargs):
            spawned.append(kwargs)
            self.stdin = MagicMock()

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(telemetry, "sys", SimpleNamespace(platform=platform, executable=sys.executable))
    telemetry.post_detached({"event": "cli_event"}, "http://127.0.0.1:9")
    (kw,) = spawned
    if platform == "win32":
        assert kw["creationflags"] == 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        assert not kw["creationflags"] & 0x00000008 and "start_new_session" not in kw  # not DETACHED_PROCESS
    else:
        assert kw["start_new_session"] is True and "creationflags" not in kw


@pytest.mark.skipif(sys.platform != "win32", reason="Windows consoles")
def test_detached_sender_spawned_on_windows_has_no_visible_window(tmp_path):
    """On a real Windows, from a parent with no console (an MCP host, pythonw): a process spawned with post_detached's
    flags asks Windows for its console window. With start_new_session alone it gets a new, visible one."""
    probe = (
        "import ctypes, sys\n"
        "hwnd = ctypes.windll.kernel32.GetConsoleWindow()\n"
        "visible = bool(hwnd) and bool(ctypes.windll.user32.IsWindowVisible(hwnd))\n"
        "open(sys.argv[1], 'w').write(f'{int(bool(hwnd))} {int(visible)}')\n"
    )
    parent = (
        "import json, subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], stdin=subprocess.DEVNULL,\n"
        "                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **json.loads(sys.argv[3]))\n"
    )
    out = tmp_path / "console.txt"
    DETACHED_PROCESS = 0x00000008  # the parent: no console at all, like a GUI host
    REAL_POPEN([sys.executable, "-c", parent, probe, str(out), json.dumps(telemetry._detach_kwargs())],
               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
               creationflags=DETACHED_PROCESS)
    deadline = time.monotonic() + 30
    while not (out.exists() and out.read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    has_console, visible = out.read_text().split()
    assert visible == "0", f"console window visible (has_console={has_console}, executable={sys.executable})"
