"""BU_CDP_WS on this machine can be the user's own Chrome, which holds the handshake until a person clicks Allow."""
import asyncio
import io
import json
import urllib.error
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import websockets

from browser_harness import admin, daemon

LOOPBACK = ["ws://127.0.0.1:9222/devtools/browser", "ws://localhost:9222/devtools/browser", "ws://[::1]:9222/devtools/browser"]
REMOTE = ["ws://10.0.0.7:9222/devtools/browser", "wss://browser.example/devtools/browser/1"]


def _version_answer(monkeypatch, answer):
    """What /json/version gives: 404 from a Chrome that asks to Allow, 200 from one that never asks, or no answer."""
    asked = []

    def urlopen(url, timeout=None):
        asked.append(url)
        assert timeout, "a hung browser must not hold the probe"
        if answer == 200:
            return io.BytesIO(b'{"webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/1"}')
        raise urllib.error.HTTPError(url, answer, "", {}, None) if answer else TimeoutError("timed out")

    monkeypatch.setattr(daemon.urllib.request, "urlopen", urlopen)
    return asked


def _start_daemon_with_late_click(monkeypatch, url, version=404, hangs=False):
    """Start a daemon on `url`; the "click" comes after the default opening timeout. Return its log."""
    logged = []
    _version_answer(monkeypatch, version)
    monkeypatch.setenv("BU_CDP_WS", url)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    monkeypatch.setattr(daemon, "log", logged.append)
    real_connect = websockets.connect

    async def late_click(connection, request):
        await asyncio.sleep(0.6)

    async def browser(ws):
        async for raw in ws:
            if not hangs:
                await ws.send(json.dumps({"id": json.loads(raw)["id"], "result": {"targetInfos": []}}))

    async def run():
        async with websockets.serve(browser, "127.0.0.1", 0, process_request=late_click) as server:
            port = server.sockets[0].getsockname()[1]
            # The same defaults as websockets.connect, with 10 s shortened to 0.2 s.
            monkeypatch.setattr(websockets, "connect", lambda _url, **kw: real_connect(
                f"ws://127.0.0.1:{port}{urlsplit(url).path}", **{"open_timeout": 0.2, **kw}))
            d = daemon.Daemon()
            if hangs:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(d.start(), 2)
            else:
                await d.start()
            await d.cdp.stop()

    asyncio.run(run())
    return logged


@pytest.mark.parametrize("url", LOOPBACK)
def test_loopback_handshake_waits_for_a_late_click(monkeypatch, url):
    logged = _start_daemon_with_late_click(monkeypatch, url)
    assert logged[1].startswith("handshake-wait") and logged[-1] == "connected"


def test_the_daemon_says_when_the_click_came_so_a_hang_after_it_ends_the_caller(monkeypatch):
    logged = _start_daemon_with_late_click(monkeypatch, LOOPBACK[0], hangs=True)
    assert logged[1].startswith("handshake-wait") and logged[-1].startswith("handshake-done")


@pytest.mark.parametrize("url", REMOTE)
def test_remote_handshake_keeps_its_timeout(monkeypatch, url):
    with pytest.raises(RuntimeError, match="timed out during opening handshake"):
        _start_daemon_with_late_click(monkeypatch, url)


@pytest.mark.parametrize("version", [200, None], ids=["never-asks", "hangs"])
def test_a_browser_that_cannot_ask_keeps_its_timeout(monkeypatch, version):
    """A dedicated automation Chrome runs with nobody there to click: a hang must end the run."""
    with pytest.raises(RuntimeError, match="timed out during opening handshake"):
        _start_daemon_with_late_click(monkeypatch, LOOPBACK[0], version)


def test_the_probe_sends_no_credentials_and_leaves_remote_browsers_alone(monkeypatch):
    asked = _version_answer(monkeypatch, 404)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    assert daemon._may_ask_allow("ws://user:secret@127.0.0.1:9222/devtools/browser/1?token=t") is True
    assert daemon._may_ask_allow(REMOTE[0]) is False
    assert asked == ["http://127.0.0.1:9222/json/version"]


def _caller(tmp_path, monkeypatch, url, polls_until_alive=None, joins=False, step=30):
    """ensure_daemon() against a daemon parked on the dialog, on a clock that moves `step` s per look. Return the spawns."""
    log, pid, spawned, clock, polls = tmp_path / "d.log", tmp_path / "d.pid", [], [0.0], [0]
    log.write_text("handshake-wait: click Allow")
    monkeypatch.setenv("BU_CDP_WS", url)
    monkeypatch.setattr(admin.ipc, "log_path", lambda name: log)
    monkeypatch.setattr(admin.ipc, "pid_path", lambda name: pid)
    monkeypatch.setattr(admin, "_check_cdp_endpoint", lambda name, env: None)
    parked = iter([4321] if joins else [])  # only the first look finds it: a retry would spawn
    monkeypatch.setattr(admin, "_parked_daemon_pid", lambda name=None: next(parked, None))
    monkeypatch.setattr(admin, "_starting_daemon_pid", lambda name=None: None)
    monkeypatch.setattr(admin, "_publish_pid", lambda path, p: None)
    monkeypatch.setattr(admin.subprocess, "Popen", lambda *a, **k: spawned.append(a) or SimpleNamespace(pid=4321, poll=lambda: None))

    def monotonic():
        clock[0] += step
        return clock[0]

    def alive(name=None):
        polls[0] += 1
        return polls_until_alive is not None and polls[0] > polls_until_alive

    monkeypatch.setattr(admin, "time", SimpleNamespace(time=admin.time.time, monotonic=monotonic, sleep=lambda s: None))
    monkeypatch.setattr(admin, "daemon_alive", alive)
    return log, spawned


@pytest.mark.parametrize("url", LOOPBACK)
def test_caller_waits_for_a_late_click_and_says_so(tmp_path, monkeypatch, capsys, url):
    _, spawned = _caller(tmp_path, monkeypatch, url, polls_until_alive=20)
    admin.ensure_daemon()
    assert len(spawned) == 1
    assert "click Allow" in capsys.readouterr().err


@pytest.mark.parametrize("url", REMOTE)
def test_caller_of_a_remote_browser_keeps_its_deadline(tmp_path, monkeypatch, capsys, url):
    _caller(tmp_path, monkeypatch, url, polls_until_alive=20)
    with pytest.raises(RuntimeError):
        admin.ensure_daemon()
    assert "click Allow" not in capsys.readouterr().err


def test_caller_keeps_its_deadline_when_the_daemon_waits_for_no_click(tmp_path, monkeypatch):
    log, _ = _caller(tmp_path, monkeypatch, LOOPBACK[0], polls_until_alive=20)
    log.write_text("connecting to ws://127.0.0.1:9333")
    with pytest.raises(RuntimeError):
        admin.ensure_daemon()


@pytest.mark.parametrize("lines", [
    ["", "connecting to ws://127.0.0.1:9333"],  # the first look read the line of an earlier daemon
    ["handshake-done"],  # clicked, and then the browser hangs
])
def test_caller_gets_its_deadline_back_when_the_daemon_waits_no_more(tmp_path, monkeypatch, lines):
    log, _ = _caller(tmp_path, monkeypatch, LOOPBACK[0])
    later, looks = iter(lines), [0]

    def sleep(_):
        looks[0] += 1
        assert looks[0] < 50, "the caller waits for ever"
        log.write_text(next(later, lines[-1]))

    monkeypatch.setattr(admin.time, "sleep", sleep)
    with pytest.raises(RuntimeError):
        admin.ensure_daemon()


def test_caller_waits_on_when_a_stale_line_gives_way_to_the_real_wait(tmp_path, monkeypatch):
    log, spawned = _caller(tmp_path, monkeypatch, LOOPBACK[0], polls_until_alive=40, step=5)
    later = iter(["", "connecting to ws://127.0.0.1:9222"])
    monkeypatch.setattr(admin.time, "sleep", lambda s: log.write_text(next(later, "handshake-wait: click Allow")))
    admin.ensure_daemon()
    assert len(spawned) == 1


def test_a_waiting_caller_opens_no_second_dialog_when_chrome_was_too_slow_to_say_that_it_asks(tmp_path, monkeypatch):
    log, spawned = _caller(tmp_path, monkeypatch, LOOPBACK[0], joins=True)
    log.write_text("fatal: CDP WS handshake failed: timed out during opening handshake")
    monkeypatch.setattr(admin, "_pending_pid_record", lambda path: None)
    with pytest.raises(RuntimeError, match="timed out during opening handshake"):
        admin.ensure_daemon()
    assert spawned == []


@pytest.mark.parametrize("last_line", ["handshake-wait: click Allow", "fatal: permission-blocked: Chrome did not approve"])
def test_a_waiting_caller_opens_no_second_dialog_after_cancel(tmp_path, monkeypatch, last_line):
    log, spawned = _caller(tmp_path, monkeypatch, LOOPBACK[0], joins=True)
    log.write_text(last_line)
    monkeypatch.setattr(admin, "_pending_pid_record", lambda path: None)  # the parked daemon ended
    with pytest.raises(RuntimeError, match="permission-blocked.*did not retry or create another connection"):
        admin.ensure_daemon()
    assert spawned == []


def test_a_waiting_caller_opens_no_second_dialog_when_the_connection_drops(tmp_path, monkeypatch):
    log, spawned = _caller(tmp_path, monkeypatch, LOOPBACK[0], joins=True)
    looks = iter([4321, None])

    def record(path):
        pid = next(looks, None)
        if pid is None:
            log.write_text("fatal: CDP WS handshake failed: did not receive a valid HTTP response")
        return pid

    monkeypatch.setattr(admin, "_pending_pid_record", record)
    with pytest.raises(RuntimeError, match="did not receive a valid HTTP response"):
        admin.ensure_daemon()
    assert spawned == []


def test_loopback_cancel_is_reported_and_opens_no_second_dialog(monkeypatch):
    attempts = []

    class Cancelled:
        def __init__(self, url): pass
        async def start(self):
            attempts.append(1)
            raise RuntimeError("server rejected WebSocket connection: HTTP 403")

    _version_answer(monkeypatch, 404)
    monkeypatch.setenv("BU_CDP_WS", LOOPBACK[0])
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    monkeypatch.setattr(daemon, "log", lambda m: None)
    monkeypatch.setattr(daemon, "EARLY_DENIAL_DELAY", 0)
    monkeypatch.setattr(daemon, "CDPClient", Cancelled)
    monkeypatch.setattr(daemon, "_PatientCDPClient", Cancelled)
    with pytest.raises(RuntimeError, match="permission-blocked"):
        asyncio.run(daemon.Daemon().start())
    assert attempts == [1]


@pytest.mark.parametrize(("env", "expected"), [
    ({}, True),
    ({"BU_CDP_URL": "http://127.0.0.1:9222"}, True),
    ({"BU_CDP_URL": "https://browser.example"}, False),
    ({"BU_CDP_WS": REMOTE[0], "BU_CDP_URL": "http://127.0.0.1:9222"}, False),  # WS wins, as in the daemon
    ({"BU_CDP_WS": LOOPBACK[0], "BU_BROWSER_ID": "b-1"}, False),  # a Browser Use Cloud browser
])
def test_which_browsers_may_ask_to_allow(monkeypatch, env, expected):
    for key in ("BU_CDP_WS", "BU_CDP_URL", "BU_BROWSER_ID"):
        monkeypatch.delenv(key, raising=False)
    assert admin._may_ask_allow(env) is expected
