import asyncio
import itertools
import json
import os
import socket
import time
import urllib.error

import pytest

from browser_harness import daemon

_real_browser_listening_ports = daemon.browser_listening_ports


def test_publish_own_pid_never_truncates_parent_record(tmp_path, monkeypatch):
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text('{"pid":4321,"started":"process start with spaces"}')
    real_replace = os.replace
    observed = []

    def replace(src, dst):
        observed.append(pid_file.read_text())
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    daemon._publish_own_pid(pid_file, pid=4321)

    expected = '{"pid":4321,"started":"process start with spaces"}'
    assert observed == [expected]
    assert pid_file.read_text() == expected


@pytest.mark.parametrize(
    ("url", "label"),
    [
        (
            "ws://openclaw-internal:secret@127.0.0.1:18792/devtools/browser/id?token=x",
            "ws://127.0.0.1:18792",
        ),
        ("wss://provider.example/session/private-id?token=secret", "wss://provider.example"),
        ("wss://0123abcd-session.cdp.browser-use.com/devtools/browser/uuid", "wss://*.browser-use.com"),
        ("ws://10.0.0.7:9222/devtools/browser/id", "ws://10.0.0.7:9222"),
        ("wss://[::1]:9222/devtools/browser/id", "wss://[::1]:9222"),
        ("not-a-url", "<redacted-cdp-endpoint>"),
    ],
)
def test_safe_connection_label_removes_credentials_paths_and_queries(url, label):
    assert daemon._safe_connection_label(url) == label


TOKEN = "A" * 41 + "-_"


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (urllib.error.URLError(ConnectionRefusedError(111, f"refused ?token={TOKEN}")), "ConnectionRefusedError"),
        (urllib.error.URLError(f"no host ?token={TOKEN}"), "URLError"),
        (ValueError(f"unknown url type: 'b.cdp.browser-use.com?token={TOKEN}/json/version'"), "ValueError"),
        (urllib.error.HTTPError("u", 502, f"bad gateway ?token={TOKEN}", {}, None), "HTTP 502"),
    ],
)
def test_unreachable_cdp_url_error_omits_the_token(monkeypatch, error, detail):
    monkeypatch.delenv("BU_CDP_WS", raising=False)
    monkeypatch.setenv("BU_CDP_URL", f"https://b.cdp.browser-use.com?token={TOKEN}")
    monkeypatch.setattr(daemon.time, "time", itertools.count(step=20).__next__)
    monkeypatch.setattr(daemon.time, "sleep", lambda _seconds: None)

    def urlopen(_url, timeout):
        raise error

    monkeypatch.setattr(daemon.urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match=f"unreachable after 30s: {detail} --") as e:
        daemon.get_ws_url()
    assert TOKEN not in str(e.value)


@pytest.mark.parametrize(
    ("cdp_url", "version_url"),
    [
        ("https://b.cdp.browser-use.com?token=abc", "https://b.cdp.browser-use.com/json/version?token=abc"),
        ("https://b.cdp.browser-use.com/?token=abc#frag", "https://b.cdp.browser-use.com/json/version?token=abc"),
        ("http://[::1]:9222/proxy/?token=abc", "http://[::1]:9222/proxy/json/version?token=abc"),
        ("http://127.0.0.1:9333", "http://127.0.0.1:9333/json/version"),
    ],
)
def test_json_version_url_keeps_the_token_query(monkeypatch, cdp_url, version_url):
    from browser_harness import admin
    from browser_harness.cdp_urls import cdp_path

    requested = []

    def urlopen(url, timeout):
        requested.append(url)
        return type("Response", (), {"read": lambda self: b'{"webSocketDebuggerUrl": "ws://x"}'})()

    monkeypatch.delenv("BU_CDP_WS", raising=False)
    monkeypatch.setenv("BU_CDP_URL", cdp_url)
    monkeypatch.setattr(daemon.urllib.request, "urlopen", urlopen)

    assert cdp_path(cdp_url, "/json/version") == version_url
    assert daemon.get_ws_url() == admin._cdp_ws_from_url(cdp_url) == "ws://x"
    assert requested == [version_url, version_url]


@pytest.mark.parametrize(
    ("cdp_url", "ws_url"),
    [
        ("http://[::1]:9222/?token=abc", "ws://[::1]:9222/devtools/browser/id?token=abc"),
        ("http://127.0.0.1:9222/json/version?token=abc", "ws://127.0.0.1:9222/devtools/browser/id?token=abc"),
    ],
)
def test_devtools_active_port_fallback_keeps_the_token_query(tmp_path, monkeypatch, cdp_url, ws_url):
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/id\n")
    monkeypatch.setattr(daemon, "PROFILES", [tmp_path])

    assert daemon._ws_from_devtools_active_port(cdp_url) == ws_url


def test_remote_stop_retries_and_succeeds(monkeypatch):
    attempts = []
    monkeypatch.setattr(daemon, "REMOTE_ID", "browser-1")
    monkeypatch.setattr(daemon, "_REMOTE_STOPPED", False)
    monkeypatch.setattr(daemon.auth, "get_browser_use_api_key", lambda: "key")
    monkeypatch.setattr(daemon.time, "sleep", lambda _seconds: None)

    def urlopen(_request, timeout):
        attempts.append(timeout)
        if len(attempts) < 3:
            raise OSError("temporary")
        return type("Response", (), {"read": lambda self: b""})()

    monkeypatch.setattr(daemon.urllib.request, "urlopen", urlopen)

    assert daemon.stop_remote(strict=True) is True
    assert attempts == [15, 15, 15]
    assert daemon._REMOTE_STOPPED is True


def test_shutdown_keeps_daemon_alive_when_cloud_stop_fails(monkeypatch):
    d = daemon.Daemon()
    d.stop = asyncio.Event()
    monkeypatch.setattr(
        daemon,
        "stop_remote",
        lambda strict=False: (_ for _ in ()).throw(RuntimeError("billing stop failed")),
    )

    response = asyncio.run(d.handle({"meta": "shutdown"}))

    assert response == {"error": "billing stop failed"}
    assert d.stop.is_set() is False


@pytest.mark.parametrize(("kind", "marked"), [("cloud", True), ("cdp", True), ("local", False)])
def test_connecting_to_a_remote_browser_binds_the_name(monkeypatch, kind, marked):
    import types

    written = []

    class FakeClient:
        def __init__(self, url, **kwargs):
            self._event_registry = types.SimpleNamespace(handle_event=None)

        async def start(self):
            pass

        async def send_raw(self, method, params=None, session_id=None):
            return {"targetInfos": []}

    monkeypatch.setattr(daemon, "log", lambda msg: None)
    monkeypatch.setattr(daemon, "get_ws_url", lambda: "ws://127.0.0.1:1/devtools/browser/x")
    monkeypatch.setattr(daemon, "CDPClient", FakeClient)
    monkeypatch.setattr(daemon, "_PatientCDPClient", FakeClient)
    monkeypatch.setattr(daemon, "BROWSER_KIND", kind)
    monkeypatch.setattr(daemon, "REMOTE_ID", "b-1" if kind == "cloud" else None)
    monkeypatch.setattr(daemon.ipc, "write_remote_marker", lambda *a: written.append(a))

    asyncio.run(daemon.Daemon().start())

    assert written == ([(daemon.NAME, kind, "b-1" if kind == "cloud" else None)] if marked else [])


def test_explicit_shutdown_frees_the_remote_name(monkeypatch):
    cleared = []
    d = daemon.Daemon()
    d.stop = asyncio.Event()
    monkeypatch.setattr(daemon, "stop_remote", lambda strict=False: True)
    monkeypatch.setattr(daemon.ipc, "clear_remote_marker", cleared.append)

    assert asyncio.run(d.handle({"meta": "shutdown"})) == {"ok": True}
    assert cleared == [daemon.NAME]


def test_daemon_exits_when_the_cdp_websocket_goes_away(monkeypatch):
    """A cloud browser timing out closes CDP with 1001. The daemon used to stay
    alive and stale forever; now the end of the socket stops it."""
    import types
    import websockets
    from cdp_use.client import CDPClient

    logs = []
    monkeypatch.setattr(daemon, "log", logs.append)

    async def main():
        async def close_going_away(ws):
            await asyncio.sleep(0.05)
            await ws.close(1001, "browser session ended")

        async with websockets.serve(close_going_away, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = CDPClient(f"ws://127.0.0.1:{port}")
            await client.start()
            d = types.SimpleNamespace(cdp=client, stop=asyncio.Event())
            await asyncio.wait_for(daemon._watch_cdp(d), 5)
            return d.stop.is_set()

    assert asyncio.run(main()) is True
    assert any("code=1001" in line for line in logs)


def test_owner_watch_stops_the_daemon_only_after_the_owner_dies(monkeypatch):
    import subprocess
    import sys
    import types

    monkeypatch.setattr(daemon, "log", lambda msg: None)
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    async def main():
        d = types.SimpleNamespace(stop=asyncio.Event())
        watch = asyncio.create_task(daemon._watch_owner(d, owner.pid, interval=0.05))
        await asyncio.sleep(0.3)
        alive_stop = d.stop.is_set()
        owner.kill()
        owner.wait()
        await asyncio.wait_for(watch, 5)
        return alive_stop, d.stop.is_set()

    try:
        assert asyncio.run(main()) == (False, True)
    finally:
        owner.kill()


@pytest.mark.parametrize(("raw", "pid"), [("", None), ("abc", None), ("0", None), ("-3", None), ("4242", 4242)])
def test_owner_pid_is_opt_in_and_validated(monkeypatch, raw, pid):
    monkeypatch.setattr(daemon, "log", lambda msg: None)
    monkeypatch.setenv("BH_OWNER_PID", raw)

    assert daemon._owner_pid() == pid


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP"])
def test_sigterm_and_sighup_run_the_normal_shutdown(tmp_path, sig):
    """Without a handler SIGTERM killed the daemon outright, so its finally
    block never stopped the cloud browser. Run in a child: if the handler is
    missing the signal kills that child, not pytest."""
    import subprocess
    import sys

    code = f"""
import asyncio, os, signal, types
from browser_harness import daemon
daemon.log = lambda msg: None
async def main():
    d = types.SimpleNamespace(stop=asyncio.Event())
    daemon._stop_on_signals(d)
    os.kill(os.getpid(), signal.{sig})
    await asyncio.wait_for(d.stop.wait(), 5)
    print("graceful")
asyncio.run(main())
"""
    env = {**os.environ, "BH_HOME": str(tmp_path), "ANONYMIZED_TELEMETRY": "false"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)

    assert (out.returncode, out.stdout.strip()) == (0, "graceful"), out.stderr


class _Browser:
    """A fake browser: pages by target id, sessions, and every CDP call it received."""

    def __init__(self, *pages):
        self.calls = []  # (method, params, session_id)
        self.pages = dict(pages)  # target_id -> url
        self.stale = set()  # sessions Chrome no longer knows
        self.fail = {}  # method -> exception raised once
        self.n = 0

    def info(self, tid):
        return {"targetId": tid, "type": "page", "url": self.pages[tid], "title": tid}

    async def send_raw(self, method, params=None, session_id=None):
        params = params or {}
        self.calls.append((method, params, session_id))
        if session_id in self.stale:
            raise RuntimeError("{'code': -32001, 'message': 'Session with given id not found'}")
        if method in self.fail:
            raise self.fail.pop(method)
        tid = params.get("targetId")
        if method in ("Target.getTargetInfo", "Target.attachToTarget") and tid not in self.pages:
            raise RuntimeError("No target with given id found")
        if method == "Target.getTargets":
            return {"targetInfos": [self.info(t) for t in self.pages]}
        if method == "Target.getTargetInfo":
            return {"targetInfo": self.info(tid)}
        if method == "Target.createTarget":
            self.n += 1
            self.pages[f"tab-{self.n}"] = params["url"]
            return {"targetId": f"tab-{self.n}"}
        if method == "Target.attachToTarget":
            self.n += 1
            return {"sessionId": f"s{self.n}-{tid}"}
        if method == "Target.attachToBrowserTarget":
            return {"sessionId": "browser-session"}
        if method == "Target.closeTarget":
            self.pages.pop(tid, None)
        if method == "Target.detachFromTarget":
            self.stale.add(params["sessionId"])
        return {}

    def sent(self, method):
        return [s for m, _p, s in self.calls if m == method]

    def tab_of(self, session):
        return session.split("-", 1)[1]


def _daemon(*pages):
    d = daemon.Daemon()
    d.cdp = _Browser(*pages)
    d.info = {t: d.cdp.info(t) for t in d.cdp.pages}
    return d


def _run(d, *reqs):
    async def go():
        return [await d.handle(r) for r in reqs]
    return asyncio.run(go())


def _idle():
    """A last-seen time just past OWNER_IDLE: idle, but far from OWNER_FORGET."""
    return time.time() - daemon.OWNER_IDLE - 1


def cmd(owner, method="Input.insertText", **params):
    return {"owner": owner, "method": method, "params": params or {"text": "x"}}


def meta(owner, kind, **fields):
    return {"owner": owner, "meta": kind, **fields}


PERSON = ("person-tab", "https://mail.example/")


# --- owners and their tabs ---

def test_fresh_owner_gets_its_own_background_tab_never_the_persons():
    """Flipped on purpose: the default daemon used to drive the person's first tab."""
    d = _daemon(PERSON)

    [r] = _run(d, cmd("a"))

    assert r == {"result": {}}
    assert [p for m, p, _s in d.cdp.calls if m == "Target.createTarget"] == [{"url": "about:blank", "background": True}]
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")] == ["tab-1"]
    assert d.tab_owner == {"tab-1": "a"}


def test_old_clients_without_owner_share_the_default_owner():
    d = _daemon()

    _run(d, {"method": "Input.insertText", "params": {"text": "x"}}, cmd("default"))

    assert len(d.cdp.sent("Target.createTarget")) == 1
    assert d.tab_owner == {"tab-1": "default"}


def test_each_owner_drives_only_its_own_tab():
    d = _daemon(PERSON)

    _run(d, cmd("a"), cmd("b"), cmd("a"), cmd("b"))

    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")] == ["tab-1", "tab-3", "tab-1", "tab-3"]
    assert d.tab_owner == {"tab-1": "a", "tab-3": "b"}


def test_concurrent_first_commands_of_one_owner_open_one_tab():
    d = _daemon()

    async def go():
        return await asyncio.gather(d.handle(cmd("a")), d.handle(cmd("a")))
    asyncio.run(go())

    assert len(d.cdp.sent("Target.createTarget")) == 1
    assert len(d.cdp.sent("Target.attachToTarget")) == 1


def test_cloud_owner_adopts_the_spare_blank_tab(monkeypatch):
    """A cloud browser is exclusive and its live view shows the first tab."""
    monkeypatch.setattr(daemon, "REMOTE_ID", "cloud-browser")
    d = _daemon(("cloud-blank", "about:blank"))

    _run(d, cmd("a"))

    assert d.cdp.sent("Target.createTarget") == []
    assert d.tab_owner == {"cloud-blank": "a"}


def test_switch_tab_takes_a_free_tab_in_the_background():
    d = _daemon(PERSON)

    [r] = _run(d, meta("a", "switch_tab", target_id="person-tab"))

    assert r["target_id"] == "person-tab" and d.tab_owner == {"person-tab": "a"}
    assert d.cdp.sent("Target.activateTarget") == []
    enabled = {m for m, _p, s in d.cdp.calls if s == r["session_id"] and m.endswith(".enable")}
    assert enabled == {"Page.enable", "DOM.enable", "Runtime.enable", "Network.enable"}


def test_switch_tab_activates_only_when_asked():
    d = _daemon(PERSON)

    _run(d, meta("a", "switch_tab", target_id="person-tab", activate=True))

    assert [p for m, p, _s in d.cdp.calls if m == "Target.activateTarget"] == [{"targetId": "person-tab"}]


def test_switch_to_another_owners_tab_is_tab_taken_and_attaches_nothing():
    d = _daemon(PERSON)
    _run(d, meta("a", "switch_tab", target_id="person-tab"))
    attaches = len(d.cdp.sent("Target.attachToTarget"))

    [r] = _run(d, meta("b", "switch_tab", target_id="person-tab"))

    assert r["error"].startswith("tab-taken: tab person-tab is driven by another agent. Nothing was sent.")
    assert len(d.cdp.sent("Target.attachToTarget")) == attaches
    assert d.tab_owner == {"person-tab": "a"}


def test_tab_closed_during_a_switch_is_tab_closed_and_keeps_your_current_tab():
    """Found by the soak: c closes its tab while b's switch_tab awaits the tab info."""
    d = _daemon()
    _run(d, cmd("b"), cmd("c"))
    real = d.cdp.send_raw

    async def close_meanwhile(method, params=None, session_id=None):
        r = await real(method, params, session_id)
        if method == "Target.getTargetInfo" and params["targetId"] == "tab-3":
            d.cdp.pages.pop("tab-3")
            d._record_event("Target.targetDestroyed", {"targetId": "tab-3"})
        return r
    d.cdp.send_raw = close_meanwhile

    switched, after = _run(d, meta("b", "switch_tab", target_id="tab-3"), cmd("b"))

    assert switched["error"].startswith("tab-closed: your tab tab-3")
    assert d.owners["b"].current == "tab-1" and list(d.owners["b"].tabs) == ["tab-1"]
    assert after == {"result": {}} and d.tab_owner == {"tab-1": "b"}


def test_tab_closed_right_after_attach_is_tab_closed_not_a_zombie():
    """Attach reply and targetDestroyed arrive in one read (an OAuth popup closing itself)."""
    d = _daemon(("popup", "https://login.example/"))
    _run(d, cmd("a"))
    real = d.cdp.send_raw

    async def attach_then_destroy(method, params=None, session_id=None):
        r = await real(method, params, session_id)
        if method == "Target.attachToTarget" and params["targetId"] == "popup":
            d.cdp.pages.pop("popup")
            d._record_event("Target.targetDestroyed", {"targetId": "popup"})
        return r
    d.cdp.send_raw = attach_then_destroy

    switched, after = _run(d, meta("a", "switch_tab", target_id="popup"), cmd("a", "Storage.clearCookies"))

    assert switched["error"].startswith("tab-closed: your tab popup")
    assert d.owners["a"].tabs.keys() == {"tab-1"} and d.owners["a"].current == "tab-1"
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Storage.clearCookies")] == ["tab-1"]


def test_switch_tab_with_a_moved_url_is_tab_changed():
    d = _daemon(PERSON)

    [r] = _run(d, meta("a", "switch_tab", target_id="person-tab", url="https://mail.example/old"))

    assert r["error"].startswith("tab-changed: tab person-tab now shows https://mail.example/")
    assert d.tab_owner == {}


def test_switching_to_your_own_tab_never_fails_tab_changed():
    """t = current_tab(); the page redirects; switch_tab(t) must still work."""
    d = _daemon()
    _run(d, cmd("a"))
    d.cdp.pages["tab-1"] = "https://x.example/after-redirect"

    [r] = _run(d, meta("a", "switch_tab", target_id="tab-1", url="about:blank"))

    assert r["target_id"] == "tab-1"


def test_close_tab_without_a_tab_says_so():
    d = _daemon()

    [r] = _run(d, meta("a", "close_tab"))

    assert r == {"error": "close_tab: you have no current tab. Your tabs: none."}


def test_a_dialog_goes_away_with_its_tab():
    d = _daemon()
    _run(d, cmd("a"), meta("a", "new_tab"))
    d._record_event("Page.javascriptDialogOpening", {"message": "leave?"}, d.owners["a"].tabs["tab-1"])

    before, _, after = _run(d, meta("a", "pending_dialog"), meta("a", "close_tab", target_id="tab-1"), meta("a", "pending_dialog"))

    assert before == {"dialog": {"message": "leave?"}} and after == {"dialog": None}


def test_switch_to_a_missing_tab_is_tab_closed():
    d = _daemon()

    [r] = _run(d, meta("a", "switch_tab", target_id="gone-tab"))

    assert r["error"].startswith("tab-closed: tab gone-tab does not exist.")


@pytest.mark.parametrize("method", ["Target.attachToTarget", "Target.closeTarget", "Target.activateTarget"])
def test_raw_target_calls_on_another_owners_tab_are_tab_taken(method):
    d = _daemon()
    _run(d, cmd("a"))
    sent = len(d.cdp.calls)

    [r] = _run(d, cmd("b", method, targetId="tab-1"))

    assert r["error"].startswith("tab-taken:")
    assert len(d.cdp.calls) == sent


def test_raw_attach_session_belongs_to_its_owner():
    d = _daemon(("frame", "https://ads.example/"))
    [r] = _run(d, cmd("a", "Target.attachToTarget", targetId="frame", flatten=True))
    sid = r["result"]["sessionId"]

    a, b = _run(d, {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": sid},
                {**cmd("b", "Runtime.evaluate", expression="1"), "session_id": sid})

    assert a == {"result": {}}
    assert b["error"].startswith(f"tab-taken: session {sid} is driven by another agent.")


def test_another_agents_tab_shows_no_url_or_title_even_to_raw_cdp():
    """Hiding was client-side only."""
    d = _daemon(PERSON)
    _run(d, cmd("a"), cmd("b"))
    d.cdp.pages["tab-3"] = "https://secret.example/token=abc"
    d.info["frame"] = {"targetId": "frame", "type": "iframe", "url": "https://secret.example/pay", "parentFrameId": "tab-3"}

    tabs, targets, info, own = _run(d, meta("a", "tabs"), cmd("a", "Target.getTargets"),
                                    cmd("a", "Target.getTargetInfo", targetId="tab-3"), cmd("b", "Target.getTargetInfo", targetId="tab-3"))

    assert "secret" not in json.dumps([tabs, targets, info]) and "secret" in json.dumps(own)
    assert {t["targetId"]: t["url"] for t in tabs["tabs"]} == {"person-tab": "https://mail.example/", "tab-1": "about:blank", "tab-3": ""}
    assert [t for t in targets["result"]["targetInfos"] if "example" in t["url"]]  # keys stay, so filters keep working
    assert d._visible("a", d.info["frame"]) == {"targetId": "frame", "type": "iframe", "url": "", "title": "", "parentFrameId": "tab-3"}
    assert d._visible("b", d.info["frame"])["url"] == "https://secret.example/pay"


def _frames(d, *frames):
    """Iframe targets as Chrome reports them: (target id, url, parent frame id or None)."""
    for tid, url, parent in frames:
        d.cdp.pages[tid] = url  # attachable in the fake browser
        d.info[tid] = {"targetId": tid, "type": "iframe", "url": url, **({"parentFrameId": parent} if parent else {})}


def test_an_iframe_is_reachable_only_from_a_tab_known_to_contain_it():
    """Its tab must be yours: by Chrome's parent chain, or because your current tab owns the frame."""
    d = _daemon(PERSON)
    _run(d, cmd("a"), cmd("b"))  # a: tab-1, b: tab-3
    _frames(d, ("in-a", "https://pay.example/a", "tab-1"), ("deep-a", "https://pay.example/deep", "in-a"),
            ("in-b", "https://pay.example/b", "tab-3"), ("in-person", "https://pay.example/p", "person-tab"),
            ("orphan", "https://pay.example/o", "some-local-frame"), ("no-parent", "https://pay.example/n", None))
    real = d.cdp.send_raw

    async def frame_owner(method, params=None, session_id=None):
        if method == "DOM.getFrameOwner":  # only a's current tab has an iframe element owning "no-parent"
            d.cdp.calls.append((method, params, session_id))
            if d.cdp.tab_of(session_id) == "tab-1" and params["frameId"] == "no-parent":
                return {"backendNodeId": 7}
            raise RuntimeError("Frame with the given id was not found.")
        return await real(method, params, session_id)
    d.cdp.send_raw = frame_owner
    attach = lambda who, tid: cmd(who, "Target.attachToTarget", targetId=tid, flatten=True)

    results = _run(d, *(attach("a", t) for t in ("in-a", "deep-a", "no-parent", "in-b", "in-person", "orphan")), attach("b", "no-parent"))
    found = _run(d, meta("a", "iframe_target", url="pay.example/deep"), meta("a", "iframe_target", url="pay.example/n"),
                 meta("a", "iframe_target", url="pay.example/b"), meta("a", "iframe_target", url="pay.example/p"),
                 meta("b", "iframe_target", url="pay.example/n"), meta("c", "iframe_target", url="pay.example"))

    assert ["sessionId" in r.get("result", {}) for r in results] == [True, True, True, False, False, False, False]
    assert results[3]["error"].startswith("tab-taken:")
    assert all(r["error"].startswith("frame-not-yours: iframe") for r in results[4:])
    assert [r["target_id"] for r in found] == ["deep-a", "no-parent", None, None, None, None]
    assert {tid: d._visible("a", i)["url"] != "" for tid, i in d.info.items() if i["type"] == "iframe"} == {
        "in-a": True, "deep-a": True, "in-b": False, "in-person": False, "orphan": False, "no-parent": False}


def test_raw_attach_to_a_free_tab_takes_it():
    """A raw-attached the person's tab, B took it with switch_tab, A kept driving it."""
    d = _daemon(PERSON, ("frame", "https://ads.example/"))
    d.info["frame"]["type"] = "iframe"

    attached, b_switch, b_attach, b_frame = _run(
        d, cmd("a", "Target.attachToTarget", targetId="person-tab", flatten=True), meta("b", "switch_tab", target_id="person-tab"),
        cmd("b", "Target.attachToTarget", targetId="person-tab", flatten=True), cmd("b", "Target.attachToTarget", targetId="frame", flatten=True))

    assert "sessionId" in attached["result"] and d.tab_owner == {"person-tab": "a"}
    assert d.owners["a"].current is None  # taken, but not made current
    assert b_switch["error"].startswith("tab-taken:") and b_attach["error"].startswith("tab-taken:")
    assert b_frame["error"].startswith("frame-not-yours:") and "frame" not in d.tab_owner  # an iframe is never a tab


def test_close_tab_closes_only_your_tabs():
    d = _daemon(PERSON)
    _run(d, cmd("a"))

    other, person, own = _run(d, meta("b", "close_tab", target_id="tab-1"),
                              meta("b", "close_tab", target_id="person-tab"),
                              meta("a", "close_tab"))

    assert other["error"].startswith("tab-taken:")
    assert person["error"] == "tab person-tab is not yours; switch_tab() to it first"
    assert own == {"closed": "tab-1"}
    assert list(d.cdp.pages) == ["person-tab"]


def test_after_closing_your_tab_the_next_command_is_tab_closed_once():
    """Nothing is sent to any other tab; the command after that opens a fresh tab."""
    d = _daemon(PERSON)
    _run(d, cmd("a"))

    _, gone, fresh = _run(d, meta("a", "close_tab"), cmd("a", "Page.navigate", url="https://x.example/"), cmd("a"))

    assert gone["error"].startswith("tab-closed: your tab tab-1")
    assert d.cdp.sent("Page.navigate") == []
    assert fresh == {"result": {}} and d.tab_owner == {"tab-3": "a"}


def test_person_closing_your_tab_is_tab_closed_once():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    d.cdp.pages.pop("tab-1")
    d._record_event("Target.targetDestroyed", {"targetId": "tab-1"})

    [r] = _run(d, cmd("a"))

    assert r["error"].startswith("tab-closed: your tab tab-1")
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")] == ["tab-1"]


def test_crash_is_tab_crashed_once():
    d = _daemon()
    _run(d, cmd("a"))
    d._record_event("Target.targetCrashed", {"targetId": "tab-1"})

    crashed, after = _run(d, cmd("a"), cmd("a"))

    assert crashed["error"].startswith("tab-crashed: your tab tab-1")
    assert after == {"result": {}}
    assert len(d.cdp.sent("Input.insertText")) == 2


def test_new_tab_reuses_an_empty_current_tab_only_for_a_url():
    d = _daemon(("blank", "data:text/html,"))
    _run(d, meta("a", "switch_tab", target_id="blank"))

    reused, fresh = _run(d, meta("a", "new_tab", reuse=True), meta("a", "new_tab", reuse=False))

    assert reused["target_id"] == "blank"
    assert fresh["target_id"] == "tab-2"
    assert [p for m, p, _s in d.cdp.calls if m == "Target.createTarget"] == [{"url": "about:blank", "background": True}]


def test_new_tab_clears_a_pending_tab_closed():
    d = _daemon()
    _run(d, cmd("a"), meta("a", "close_tab"))

    _, r = _run(d, meta("a", "new_tab"), cmd("a"))

    assert r == {"result": {}}


def test_popup_belongs_to_its_openers_owner():
    d = _daemon()
    _run(d, cmd("a"))

    d._record_event("Target.targetCreated", {"targetInfo": {"targetId": "popup", "type": "page", "url": "", "openerId": "tab-1"}})

    assert d.tab_owner["popup"] == "a"
    assert d.owners["a"].current == "tab-1"


def test_events_and_dialogs_belong_to_their_owner():
    d = _daemon()
    _run(d, cmd("a"), cmd("b"))
    sa, sb = d.owners["a"].tabs["tab-1"], d.owners["b"].tabs["tab-3"]

    d._record_event("Network.requestWillBeSent", {"requestId": "1"}, sa)
    d._record_event("Page.javascriptDialogOpening", {"message": "hi"}, sb)
    d._record_event("Browser.downloadWillBegin", {"frameId": "tab-1", "guid": "g", "url": "https://a.example/report.pdf"})
    d._record_event("Browser.downloadProgress", {"guid": "g", "state": "completed"})
    d._record_event("Browser.downloadProgress", {"guid": "someone-elses", "state": "inProgress"})
    d._record_event("Network.requestWillBeSent", {"requestId": "2"}, "unknown-session")

    ea, eb, da, db = _run(d, meta("a", "drain_events"), meta("b", "drain_events"),
                          meta("a", "pending_dialog"), meta("b", "pending_dialog"))
    assert [e["method"] for e in ea["events"]] == ["Network.requestWillBeSent", "Browser.downloadWillBegin", "Browser.downloadProgress"]
    assert [e["method"] for e in eb["events"]] == ["Page.javascriptDialogOpening"] and d.downloads == {}
    assert da == {"dialog": None} and db == {"dialog": {"message": "hi"}}


def test_downloads_reported_on_a_browser_session_reach_the_owner_of_their_tab():
    """browser-use sets the download behavior on a Target.attachToBrowserTarget session, so Chrome reports
    Browser.download* on that session. They were dropped as events of an unknown session: no progress, files left
    unnamed and stop() waiting for the download to finish."""
    d = _daemon()
    [browser] = _run(d, cmd("a", "Target.attachToBrowserTarget"))
    bs = browser["result"]["sessionId"]
    *_, second = _run(d, cmd("a"), cmd("b"), meta("a", "new_tab"))
    b_tab = d.owners["b"].current

    d._record_event("Browser.downloadWillBegin", {"frameId": second["target_id"], "guid": "g", "url": "https://a.example/r.pdf"}, bs)
    d._record_event("Browser.downloadProgress", {"guid": "g", "state": "completed"}, bs)
    d._record_event("Browser.downloadWillBegin", {"frameId": b_tab, "guid": "h", "url": "https://b.example/s.pdf"}, bs)

    ea, eb = _run(d, meta("a", "drain_events"), meta("b", "drain_events"))
    assert [(e["method"], e["params"]["guid"]) for e in ea["events"]] == [
        ("Browser.downloadWillBegin", "g"), ("Browser.downloadProgress", "g")]
    assert [(e["method"], e["params"]["guid"]) for e in eb["events"]] == [("Browser.downloadWillBegin", "h")]


def test_set_session_from_a_0_1_13_client_makes_its_tab_current():
    """browser-harness 0.1.13 (what browser-use pinned) switches tabs with a raw attach, then meta set_session. 0.1.14
    answered "unknown request 'set_session'" with the same protocol number, so every 0.1.13 switch_tab() and second
    new_tab() on a daemon a 0.1.14 client had started raised."""
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    [attach] = _run(d, cmd("a", "Target.attachToTarget", targetId="person-tab", flatten=True))
    sid = attach["result"]["sessionId"]

    r, typed, current = _run(d, meta("a", "set_session", session_id=sid, target_id="person-tab"), cmd("a"),
                             meta("a", "current_tab"))

    assert r == {"target_id": "person-tab", "session_id": sid}
    assert d.cdp.sent("Input.insertText")[-1] == sid and current["targetId"] == "person-tab"
    assert sid in d.cdp.sent("Network.enable")


def test_set_session_never_takes_another_owners_tab():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    sa = d.owners["a"].tabs["tab-1"]

    tab, session = _run(d, meta("b", "set_session", session_id="s-mine", target_id="tab-1"),
                        meta("b", "set_session", session_id=sa, target_id="person-tab"))

    assert tab["error"].startswith("tab-taken: tab tab-1") and session["error"].startswith(f"tab-taken: session {sa}")
    assert d.tab_owner == {"tab-1": "a"} and d.owners["a"].current == "tab-1"


def test_auto_attached_child_sessions_belong_to_their_owner():
    d = _daemon()
    _run(d, cmd("a"))
    sa = d.owners["a"].tabs["tab-1"]

    d._record_event("Target.attachedToTarget", {"sessionId": "iframe-session", "targetInfo": {"targetId": "f"}}, sa)

    assert d.session_owner["iframe-session"] == "a"


def test_tabs_meta_shows_you_taken_or_free():
    d = _daemon(PERSON)
    _run(d, cmd("a"), cmd("b"))

    [r] = _run(d, meta("a", "tabs"))

    assert {t["targetId"]: t["owner"] for t in r["tabs"]} == {"person-tab": None, "tab-1": "you", "tab-3": "taken"}


def test_detached_session_reattaches_the_same_tab_on_next_use():
    d = _daemon()
    _run(d, cmd("a"))
    d._record_event("Target.detachedFromTarget", {"sessionId": d.owners["a"].tabs["tab-1"], "targetId": "tab-1"})

    _run(d, cmd("a"))

    assert [p["targetId"] for m, p, _s in d.cdp.calls if m == "Target.attachToTarget"] == ["tab-1", "tab-1"]


def test_current_tab_meta_passes_the_owners_target_id():
    """Regression for issue #304: Target.getTargetInfo needs the targetId."""
    d = _daemon(PERSON)
    _run(d, meta("a", "switch_tab", target_id="person-tab"))

    [r] = _run(d, meta("a", "current_tab"))

    assert r == {"targetId": "person-tab", "url": "https://mail.example/", "title": "person-tab"}
    assert [p for m, p, s in d.cdp.calls if m == "Target.getTargetInfo"][-1] == {"targetId": "person-tab"}


def test_an_unknown_request_or_a_set_session_to_a_missing_tab_opens_no_tab():
    d = _daemon()

    unknown, missing = _run(d, {"meta": "set_frame", "target_id": "t"}, {"meta": "set_session", "session_id": "s", "target_id": "t"})

    assert unknown["error"].startswith("unknown request 'set_frame': this daemon speaks protocol")
    assert missing["error"].startswith("tab-closed: tab t does not exist.")
    assert [m for m, _p, _s in d.cdp.calls] == ["Target.getTargetInfo"] and d.tab_owner == {}


def test_connection_status_is_healthy_before_any_tab():
    d = _daemon(PERSON)

    [r] = _run(d, meta("a", "connection_status"))

    assert r == {"target_id": None, "session_id": None, "page": None}
    assert d.cdp.sent("Target.createTarget") == []


def test_event_errors_never_reach_the_websocket_reader(monkeypatch):
    """An exception in the event tap would end the reader and with it the daemon."""
    logged = []
    monkeypatch.setattr(daemon, "log", logged.append)
    d = _daemon(("frame", "https://ads.example/"))
    d.info["frame"]["type"] = "worker"
    r, _ = _run(d, cmd("a", "Target.attachToTarget", targetId="frame", flatten=True), cmd("b"))
    d.owners["a"].seen = _idle()
    asyncio.run(d.sweep())  # a is idle and holds nothing: forgotten, but its raw session lives on

    d._record_event("Runtime.consoleAPICalled", {}, r["result"]["sessionId"])
    monkeypatch.setattr(daemon, "STATE", daemon.STATE.parent / "missing-dir" / "owners.json")
    d._record_event("Target.targetDestroyed", {"targetId": "tab-2"})
    monkeypatch.setattr(d, "_route_event", lambda *a: 1 / 0)
    d._record_event("Page.loadEventFired", {}, "s")

    assert "a" not in d.owners and d.tab_owner == {}
    assert [m.split(":")[0] for m in logged] == ["save owners", "event Page.loadEventFired"]


# --- stale sessions (S1) ---

def test_stale_session_never_replays_onto_another_tab():
    """S1: the agent's tab is gone; the person's tab must not receive the command."""
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    d.cdp.stale.add(d.owners["a"].tabs["tab-1"])
    d.cdp.pages.pop("tab-1")

    [r] = _run(d, cmd("a"))

    assert r["error"].startswith("tab-closed: your tab tab-1")
    assert [p["targetId"] for m, p, _s in d.cdp.calls if m == "Target.attachToTarget"] == ["tab-1", "tab-1"]
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")] == ["tab-1", "tab-1"]
    assert d.tab_owner == {}


def test_stale_session_reattaches_the_same_tab_once():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    stale = d.owners["a"].tabs["tab-1"]
    d.cdp.stale.add(stale)

    [r] = _run(d, cmd("a"))

    assert r == {"result": {}}
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")] == ["tab-1", "tab-1", "tab-1"]
    assert d.owners["a"].tabs["tab-1"] != stale


def test_concurrent_stale_requests_reattach_once():
    d = _daemon()
    _run(d, cmd("a"))
    d.cdp.stale.add(d.owners["a"].tabs["tab-1"])

    async def go():
        return await asyncio.gather(d.handle(cmd("a")), d.handle(cmd("a")))
    results = asyncio.run(go())

    assert results == [{"result": {}}, {"result": {}}]
    assert len(d.cdp.sent("Target.attachToTarget")) == 2  # first use + one reattach


def test_stale_request_stays_on_its_tab_when_the_owner_switches_meanwhile():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    d.cdp.stale.add(d.owners["a"].tabs["tab-1"])
    gate = asyncio.Event()
    real = d.cdp.send_raw

    async def slow_reattach(method, params=None, session_id=None):
        if method == "Target.attachToTarget" and params["targetId"] == "tab-1":
            await gate.wait()
        return await real(method, params, session_id)
    d.cdp.send_raw = slow_reattach

    async def go():
        stale = asyncio.create_task(d.handle(cmd("a", text="old-tab-action")))
        await asyncio.sleep(0.01)
        switch = asyncio.create_task(d.handle(meta("a", "switch_tab", target_id="person-tab")))
        await asyncio.sleep(0.01)
        gate.set()
        return await stale, await switch
    result, switched = asyncio.run(go())

    assert result == {"result": {}} and switched["target_id"] == "person-tab"
    actions = [s for m, p, s in d.cdp.calls if m == "Input.insertText" and p == {"text": "old-tab-action"}]
    assert [d.cdp.tab_of(s) for s in actions] == ["tab-1", "tab-1"]


def test_failed_attach_keeps_the_tab_for_the_retry():
    d = _daemon()
    d.cdp.fail["Target.attachToTarget"] = RuntimeError("simulated attach failure")

    first, second = _run(d, cmd("a"), cmd("a"))

    assert first["error"] == "simulated attach failure"
    assert second == {"result": {}}
    assert len(d.cdp.sent("Target.createTarget")) == 1


def test_explicit_stale_session_is_not_redirected():
    """Explicit session requests keep their exact-session semantics."""
    d = _daemon()
    d.cdp.stale.add("explicit-stale-session")

    [r] = _run(d, {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": "explicit-stale-session"})

    assert "Session with given id not found" in r["error"]
    assert d.cdp.calls == [("Runtime.evaluate", {"expression": "1"}, "explicit-stale-session")]


# --- tab marker and domains ---

def _titles(d):
    """Title prefixes the daemon wrote, in order, as (prefix, tab)."""
    return [(json.loads(p["expression"].rsplit("(", 1)[1].rstrip(")")), d.cdp.tab_of(s))
            for m, p, s in d.cdp.calls if m == "Runtime.evaluate"]


def _settle(d, *reqs, events=()):
    async def go():
        out = [await d.handle(r) for r in reqs]
        for e in events:
            d._record_event(*e)
        for _ in range(3):
            await asyncio.sleep(0)
        return out
    return asyncio.run(go())


@pytest.mark.parametrize("value", ["0", "false", "NO", "off"])
def test_tab_marker_can_be_disabled(monkeypatch, value):
    monkeypatch.setenv("BH_TAB_MARKER", value)
    d = _daemon()
    _run(d, cmd("a"))

    _settle(d, meta("a", "name_session", name="x"), meta("a", "mark_tab", mark="handoff"),
            events=[("Page.loadEventFired", {}, d.owners["a"].tabs["tab-1"])])

    assert d.cdp.sent("Runtime.evaluate") == []


def test_tab_title_shows_owner_and_mark_on_attach_load_name_and_mark(monkeypatch):
    monkeypatch.delenv("BH_TAB_MARKER", raising=False)
    d = _daemon()
    _settle(d, cmd("agent-7"))
    sid = d.owners["agent-7"].tabs["tab-1"]

    _settle(d, meta("agent-7", "name_session", name="checkout bot"), meta("agent-7", "mark_tab", mark="handoff"),
            events=[("Page.loadEventFired", {}, sid), ("Page.loadEventFired", {}, "someone-elses-session")])

    assert _titles(d) == [("\U0001F434agent7 ", "tab-1"), ("\U0001F434checkout-bot ", "tab-1"),
                          ("\U0001F434checkout-bot✋ ", "tab-1"), ("\U0001F434checkout-bot✋ ", "tab-1")]


def test_a_session_id_is_never_written_into_a_title(monkeypatch):
    monkeypatch.delenv("BH_TAB_MARKER", raising=False)
    d = _daemon()

    _settle(d, cmd("a824b551-3041-4f69-a2a6-456b44e6834f"), cmd("019a3f2c7b1d7e4f9a3c5d6e7f8091a2"), cmd("checkout-agent"))

    assert [p for p, _t in _titles(d)] == ["\U0001F434 ", "\U0001F434 ", "\U0001F434checkoutagen "]


def test_default_owner_keeps_the_plain_horse(monkeypatch):
    monkeypatch.delenv("BH_TAB_MARKER", raising=False)
    d = _daemon()

    _settle(d, cmd("default"))

    assert _titles(d) == [("\U0001F434 ", "tab-1")]


def test_tab_marker_js_replaces_any_earlier_marker():
    js = daemon.tab_marker_js("\U0001F434b\U0001F4CC ")
    assert js.startswith("(p=>{const t=document.title.replace(/^\\u{1F434}\\S* /u,'');")
    assert js.endswith('("\\ud83d\\udc34b\\ud83d\\udccc ")')


def test_mark_tab_only_marks_your_tabs_with_a_known_mark():
    d = _daemon(PERSON)
    _run(d, cmd("a"), cmd("b"))

    ok, taken, free, bad, tabs, cleared = _run(
        d, meta("a", "mark_tab", target_id="tab-1", mark="deliverable"), meta("a", "mark_tab", target_id="tab-3", mark="handoff"),
        meta("a", "mark_tab", target_id="person-tab", mark="handoff"), meta("a", "mark_tab", mark="keep"),
        meta("a", "tabs"), meta("b", "mark_tab", mark=None))

    assert ok == {"target_id": "tab-1", "mark": "deliverable"}
    assert taken["error"].startswith("tab-taken:")
    assert free["error"] == "tab person-tab is not yours; switch_tab() to it first"
    assert bad["error"].startswith("mark_tab: mark must be one of ['deliverable', 'handoff']")
    assert {t["targetId"]: t["mark"] for t in tabs["tabs"]} == {"person-tab": None, "tab-1": "deliverable", "tab-3": None}
    assert cleared == {"target_id": "tab-3", "mark": None} and d.owners["a"].marks == {"tab-1": "deliverable"}


def _idle_owner_with_five_tabs(monkeypatch):
    monkeypatch.delenv("BH_TAB_MARKER", raising=False)
    d = _daemon(PERSON, ("person-2", "https://docs.example/"))
    _run(d, cmd("a"), meta("a", "new_tab"), meta("a", "mark_tab", mark="deliverable"),
         meta("a", "switch_tab", target_id="person-2"), meta("a", "mark_tab", mark="handoff"),
         meta("a", "switch_tab", target_id="person-tab"), meta("a", "new_tab"))
    d.owners["a"].seen = _idle()
    d.cdp.calls.clear()
    return d  # tab-1 opened, tab-3 deliverable, person-2 handoff, person-tab taken, tab-7 current


def test_idle_release_gives_tabs_back_and_closes_nothing(monkeypatch):
    """The current tab and marked tabs stay as they are; the rest is detached with a clean title."""
    monkeypatch.delenv("BH_CLOSE_IDLE_TABS", raising=False)
    d = _idle_owner_with_five_tabs(monkeypatch)
    current_session = d.owners["a"].tabs["tab-7"]

    asyncio.run(d.sweep())

    assert sorted(d.cdp.pages) == ["person-2", "person-tab", "tab-1", "tab-3", "tab-7"]
    assert d.cdp.sent("Target.closeTarget") == []
    assert d.tab_owner == {"tab-7": "a"}
    assert d.owners["a"].current == "tab-7" and d.owners["a"].tabs["tab-7"] == current_session
    assert sorted(t for p, t in _titles(d) if p == "") == ["person-tab", "tab-1"]
    assert sorted(d.cdp.tab_of(p["sessionId"]) for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget") == ["person-2", "person-tab", "tab-1", "tab-3"]
    d.cdp.calls.clear()
    asyncio.run(d.sweep())
    assert d.cdp.calls == []  # nothing left to release


def test_idle_release_closes_opened_tabs_only_when_asked(monkeypatch):
    monkeypatch.setenv("BH_CLOSE_IDLE_TABS", "1")
    d = _idle_owner_with_five_tabs(monkeypatch)

    asyncio.run(d.sweep())

    assert [p["targetId"] for m, p, _s in d.cdp.calls if m == "Target.closeTarget"] == ["tab-1"]
    assert sorted(d.cdp.pages) == ["person-2", "person-tab", "tab-3", "tab-7"]


def test_an_idle_owners_tab_can_be_taken_and_it_learns_tab_released():
    """A finished agent's marked tab must not stay taken forever."""
    d = _daemon(PERSON)
    _run(d, cmd("a"), meta("a", "mark_tab", mark="deliverable"), cmd("b"))
    busy, _ = _run(d, meta("b", "switch_tab", target_id="tab-1"), meta("b", "tabs"))
    d.owners["a"].seen = _idle()
    asyncio.run(d.sweep())

    listed, taken, back, after = _run(d, meta("b", "tabs"), meta("b", "switch_tab", target_id="tab-1"), cmd("a"), cmd("a"))

    assert busy["error"].startswith("tab-taken:")
    assert {t["targetId"]: t["owner"] for t in listed["tabs"]}["tab-1"] is None
    assert taken["target_id"] == "tab-1" and d.tab_owner["tab-1"] == "b"
    assert back["error"].startswith("tab-released: your tab tab-1 was taken by another agent while you were idle.")
    assert after == {"result": {}} and d.owners["a"].current not in (None, "tab-1")


def test_release_tabs_closes_what_the_agent_opened_and_leaves_the_rest(monkeypatch):
    """Found on real Chrome: an agent that finished left its own about:blank tab behind."""
    monkeypatch.delenv("BH_CLOSE_IDLE_TABS", raising=False)
    d = _idle_owner_with_five_tabs(monkeypatch)
    d.owners["a"].seen = time.time()

    [r, after] = _run(d, meta("a", "release_tabs"), cmd("a"))

    assert r == {"released": True}
    assert sorted(d.cdp.pages) == ["person-2", "person-tab", "tab-3", "tab-9"]  # tab-1 and tab-7 closed, tab-9 is new
    assert sorted(t for p, t in _titles(d) if p == "") == ["person-tab"]
    assert after == {"result": {}} and d.tab_owner == {"tab-9": "a"}  # no stale tab-closed afterwards


def test_close_tab_closes_the_tab_the_agent_opened():
    d = _daemon(PERSON)
    _run(d, cmd("a"))

    [r] = _run(d, meta("a", "close_tab"))

    assert r == {"closed": "tab-1"} and list(d.cdp.pages) == ["person-tab"] and d.tab_owner == {}


def test_taking_an_idle_agents_tab_detaches_its_old_session():
    """Otherwise the idle agent could keep driving the tab through its old session."""
    d = _daemon()
    _run(d, cmd("a"), cmd("b"))
    old = d.owners["a"].tabs["tab-1"]
    d.owners["a"].seen = _idle()

    took, by_old_session = _run(d, meta("b", "switch_tab", target_id="tab-1"),
                                {**cmd("a", "Runtime.evaluate", expression="document.cookie"), "session_id": old})

    assert took["target_id"] == "tab-1" and took["session_id"] != old
    assert [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == [old]
    assert "Session with given id not found" in by_old_session["error"]


def test_a_returning_agent_is_told_which_tabs_were_given_back():
    """Its released tabs look like the person's in list_tabs; the errors must say what happened."""
    d = _daemon(PERSON)
    _run(d, cmd("a"), meta("a", "new_tab"))  # tab-1 in the background, tab-3 current
    d.owners["a"].seen = _idle()
    asyncio.run(d.sweep())

    close, mark, persons, again, closed = _run(
        d, meta("a", "close_tab", target_id="tab-1"), meta("a", "mark_tab", target_id="tab-1", mark="deliverable"),
        meta("a", "close_tab", target_id="person-tab"), meta("a", "switch_tab", target_id="tab-1"), meta("a", "close_tab", target_id="tab-1"))

    for r in (close, mark):
        assert r["error"].startswith("tab-released: your tab tab-1 was given back while you were idle; it is still open and switch_tab(tab) takes it again.")
    assert persons["error"] == "tab person-tab is not yours; switch_tab() to it first"
    assert again["target_id"] == "tab-1" and closed == {"closed": "tab-1"}


def test_after_a_day_idle_the_last_tab_is_given_back_too(monkeypatch):
    """Otherwise every finished session keeps one attached, horse-titled tab for as long as Chrome runs."""
    monkeypatch.delenv("BH_TAB_MARKER", raising=False)
    monkeypatch.delenv("BH_CLOSE_IDLE_TABS", raising=False)
    d = _daemon(PERSON)
    _run(d, cmd("a"), cmd("b"), meta("b", "mark_tab", mark="deliverable"))
    d.owners["a"].seen = d.owners["b"].seen = time.time() - daemon.OWNER_FORGET - 1
    d.cdp.calls.clear()

    asyncio.run(d.sweep())
    asyncio.run(d.sweep())

    assert sorted(d.cdp.pages) == ["person-tab", "tab-1", "tab-3"] and d.tab_owner == {}  # nothing closed, nothing held
    assert sorted(d.cdp.tab_of(p["sessionId"]) for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget") == ["tab-1", "tab-3"]
    assert _titles(d) == [("", "tab-1")]  # the deliverable keeps its title
    assert list(d.owners) == ["a", "b"]  # kept, so a late return is told what happened

    back, after = _run(d, cmd("a"), cmd("a"))
    assert back["error"].startswith("tab-released: your tab tab-1 was given back while you were idle")
    assert after == {"result": {}} and d.cdp.sent("Target.closeTarget") == []

    d.owners["b"].seen = time.time() - 2 * daemon.OWNER_FORGET - 1
    asyncio.run(d.sweep())
    assert list(d.owners) == ["a"]


def test_switch_runs_attach_and_the_old_tabs_network_disable_together():
    """One round of calls, as before owners: the reply must fit the client's 5 s budget on slow links."""
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    old = d.owners["a"].tabs["tab-1"]
    gate, in_flight, real = asyncio.Event(), [], d.cdp.send_raw

    async def slow(method, params=None, session_id=None):
        if method in ("Target.attachToTarget", "Network.disable"):
            in_flight.append(method)
            await gate.wait()
        return await real(method, params, session_id)
    d.cdp.send_raw = slow

    async def go():
        switching = asyncio.create_task(d.handle(meta("a", "switch_tab", target_id="person-tab")))
        for _ in range(20):
            await asyncio.sleep(0)
        waiting = sorted(in_flight)
        gate.set()
        return waiting, await switching
    waiting, r = asyncio.run(go())

    assert waiting == ["Network.disable", "Target.attachToTarget"] and r["target_id"] == "person-tab"
    assert ("Network.disable", {}, old) in d.cdp.calls


def test_a_failed_switch_keeps_the_old_tab_current_and_streaming():
    d = _daemon(("popup", "https://login.example/"))
    _run(d, cmd("a"))
    old = d.owners["a"].tabs["tab-1"]
    d.cdp.fail["Target.attachToTarget"] = RuntimeError("simulated attach failure")

    [r] = _run(d, meta("a", "switch_tab", target_id="popup"))

    assert r == {"error": "simulated attach failure"} and d.owners["a"].current == "tab-1"
    assert [m for m, _p, s in d.cdp.calls if s == old and m.startswith("Network.")][-2:] == ["Network.disable", "Network.enable"]


def test_after_idle_the_next_command_still_goes_to_the_same_tab():
    """The agent waits 31 min for an approval, then clicks in its form or handoff tab."""
    d = _daemon(PERSON)
    _run(d, cmd("a"), meta("a", "mark_tab", mark="handoff"))
    d.owners["a"].seen = _idle()

    asyncio.run(d.sweep())
    [r] = _run(d, cmd("a", text="continue"))

    assert r == {"result": {}} and d.cdp.sent("Target.createTarget") == [None]
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")] == ["tab-1", "tab-1"]


def test_a_popup_from_an_owned_tab_is_never_closed_on_idle(monkeypatch):
    """The person may have opened it from a handoff tab."""
    monkeypatch.setenv("BH_CLOSE_IDLE_TABS", "1")
    d = _daemon(PERSON)
    _run(d, cmd("a"), meta("a", "mark_tab", mark="handoff"))
    d.cdp.pages["popup"] = "https://bank.example/"
    d._record_event("Target.targetCreated", {"targetInfo": {"targetId": "popup", "type": "page", "url": "https://bank.example/", "openerId": "tab-1"}})
    d.owners["a"].seen = _idle()

    asyncio.run(d.sweep())

    assert "popup" in d.cdp.pages and "popup" not in d.tab_owner


def test_release_waits_for_the_owners_running_command_and_then_skips():
    """The owner comes back while the sweep waits for its lock: nothing is released."""
    d = _daemon(PERSON)
    _run(d, cmd("a"), meta("a", "new_tab"))

    async def go():
        o = d.owners["a"]
        await o.lock.acquire()  # a command of the owner is attaching a tab
        o.seen = _idle()
        sweep = asyncio.create_task(d.sweep())
        await asyncio.sleep(0.01)
        o.seen = time.time()  # ... and it was a new request
        o.lock.release()
        await sweep
    asyncio.run(go())

    assert d.tab_owner == {"tab-1": "a", "tab-3": "a"} and d.cdp.sent("Target.detachFromTarget") == []


def test_idle_release_never_closes_the_browsers_last_real_page(monkeypatch):
    monkeypatch.setenv("BH_CLOSE_IDLE_TABS", "1")
    d = _daemon(("settings", "chrome://settings/"))
    _run(d, cmd("a", "Page.navigate", url="https://shop.example/"), meta("a", "new_tab"))
    d.cdp.pages["tab-1"] = "https://shop.example/"
    d.info = {t: d.cdp.info(t) for t in d.cdp.pages}
    d.owners["a"].seen = _idle()

    asyncio.run(d.sweep())

    assert "tab-1" in d.cdp.pages and "tab-1" not in d.tab_owner


def test_sweep_keeps_active_owners_and_forgets_idle_empty_ones():
    d = _daemon()
    _run(d, cmd("a"), meta("b", "tabs"))
    d.owners["b"].seen = _idle()

    asyncio.run(d.sweep())

    assert list(d.owners) == ["a"] and d.tab_owner == {"tab-1": "a"}


def test_only_the_current_tab_streams_network_events():
    """A chatty background tab must not push the current tab's events out of the ring."""
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    first = d.owners["a"].tabs["tab-1"]
    d.cdp.calls.clear()

    _run(d, meta("a", "new_tab"))
    second = d.owners["a"].tabs["tab-3"]
    _run(d, meta("a", "switch_tab", target_id="tab-1"), meta("a", "switch_tab", target_id="tab-1"))

    assert [(m, s) for m, _p, s in d.cdp.calls if m == "Network.disable"] == [("Network.disable", first), ("Network.disable", second)]
    assert [s for m, _p, s in d.cdp.calls if m == "Network.enable"][-1] == first
    assert d.owners["a"].current == "tab-1"


def test_enable_default_domains_runs_four_enables_in_parallel():
    class _Probe(_Browser):
        def __init__(self):
            super().__init__()
            self.in_flight = self.peak = 0
            self.release = asyncio.Event()

        async def send_raw(self, method, params=None, session_id=None):
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            await self.release.wait()
            self.in_flight -= 1
            return {}

    async def go():
        d = daemon.Daemon()
        d.cdp = _Probe()
        task = asyncio.create_task(d._enable_default_domains("s"))
        for _ in range(50):
            await asyncio.sleep(0)
        d.cdp.release.set()
        await task
        return d.cdp.peak
    assert asyncio.run(go()) == 5  # 4 enables + Target.setAutoAttach


def test_local_handshake_retries_an_immediate_403_then_connects(monkeypatch):
    """Cold launch: Chrome's DevTools server is up before its first window, so the
    first connection is denied at once (no dialog). The daemon retries instead of
    reporting permission-blocked."""
    import asyncio
    attempts = []

    class Client:
        def __init__(self, url):
            self.url = url
        async def start(self):
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("server rejected WebSocket connection: HTTP 403")

    slept = []
    async def fake_sleep(s):
        slept.append(s)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "local")
    monkeypatch.setattr(daemon, "_PatientCDPClient", Client)
    monkeypatch.setattr(daemon.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    logged = []
    monkeypatch.setattr(daemon, "log", lambda m: logged.append(m))
    d = daemon.Daemon()
    d.cdp = Client("ws://x")
    asyncio.run(d._start_cdp_retrying_early_denials("ws://x"))
    assert len(attempts) == 3 and slept == [daemon.EARLY_DENIAL_DELAY] * 2
    assert logged[-1].startswith("handshake-wait"), "ensure_daemon keys off the log tail"


def test_local_handshake_does_not_retry_a_slow_403_or_a_timeout(monkeypatch):
    import asyncio
    monkeypatch.setattr(daemon, "BROWSER_KIND", "local")
    monkeypatch.setattr(daemon, "log", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "EARLY_DENIAL_WINDOW", -1.0)  # every 403 counts as slow (a person clicked Cancel)
    attempts = []

    class Client:
        def __init__(self, url): pass
        async def start(self):
            attempts.append(1)
            raise RuntimeError("server rejected WebSocket connection: HTTP 403")
    d = daemon.Daemon(); d.cdp = Client("ws://x")
    with pytest.raises(RuntimeError):
        asyncio.run(d._start_cdp_retrying_early_denials("ws://x"))
    assert attempts == [1]

    monkeypatch.setattr(daemon, "EARLY_DENIAL_WINDOW", 1.5)
    class Timeout(Client):
        async def start(self):
            attempts.append(2)
            raise RuntimeError("timed out during opening handshake")
    d = daemon.Daemon(); d.cdp = Timeout("ws://x")
    with pytest.raises(RuntimeError):
        asyncio.run(d._start_cdp_retrying_early_denials("ws://x"))
    assert attempts == [1, 2]
def test_enable_default_domains_swallows_errors_per_domain():
    d = _daemon()
    d.cdp.fail["DOM.enable"] = RuntimeError("simulated DOM failure")

    asyncio.run(d._enable_default_domains("s"))

    assert [m for m, _p, _s in d.cdp.calls] == ["Page.enable", "DOM.enable", "Runtime.enable", "Network.enable", "Target.setAutoAttach"]


def test_close_inspect_tabs_only_when_the_harness_opened_one(monkeypatch, tmp_path):
    monkeypatch.setenv("BH_CONFIG_DIR", str(tmp_path))
    inspect = ("inspect-tab", "chrome://inspect/#remote-debugging")
    d = _daemon(inspect, PERSON)
    monkeypatch.setattr(daemon, "harness_opened_inspect", lambda: False)
    asyncio.run(d._close_inspect_tabs([d.cdp.info(t) for t in list(d.cdp.pages)]))
    assert d.cdp.sent("Target.closeTarget") == []

    monkeypatch.setattr(daemon, "harness_opened_inspect", lambda: True)
    asyncio.run(d._close_inspect_tabs([d.cdp.info(t) for t in list(d.cdp.pages)]))
    assert list(d.cdp.pages) == ["person-tab"]


# --- lifecycle ---

def test_ping_reports_protocol_and_other_active_owners():
    d = _daemon()
    _run(d, cmd("a"), cmd("b"), meta("c", "tabs"))
    d.owners["b"].seen = _idle()

    me, other = _run(d, {"meta": "ping", "owner": "a"}, {"meta": "ping", "owner": "z"})

    assert me["protocol"] == other["protocol"] == daemon.ipc.PROTOCOL
    assert (me["active"], other["active"]) == (0, 1)  # b idle, c holds no tab


def test_another_agents_probe_does_not_keep_the_default_owner_active():
    d = _daemon()
    _run(d, {"method": "Input.insertText", "params": {"text": "x"}})  # a client without owner opened a tab
    d.owners["default"].seen = long_ago = _idle()

    _, ping = _run(d, {"method": "Target.getTargets", "params": {}, "owner": "agent-7"}, {"meta": "ping", "owner": "agent-7"})

    assert ping["active"] == 0 and d.owners["default"].seen == long_ago


def test_ping_is_not_activity():
    d = _daemon()
    d.last = 0
    _run(d, {"meta": "ping"})
    assert d.last == 0
    _run(d, meta("a", "tabs"))
    assert d.last > 0


@pytest.mark.parametrize(("name", "kind", "required", "opted_in", "exits"), [
    ("work", "local", False, False, True),
    ("default", "local", False, True, False),  # Chrome would ask to Allow again
    ("remote", "cloud", False, True, False),  # exit stops the paid browser and its logins
    ("rig", "cdp", False, False, False),  # provisioned: its first client may come 31 minutes later
    ("rig", "cdp", False, True, True), ("default", "cdp", False, True, True),  # only with BH_IDLE_EXIT set
    ("rig", "cdp", True, True, False), ("work", "local", True, False, False),  # an orchestrator requires it
])
def test_only_unused_named_local_daemons_idle_exit_by_default(monkeypatch, name, kind, required, opted_in, exits):
    monkeypatch.delenv("BH_IDLE_EXIT", raising=False)
    if opted_in:
        monkeypatch.setenv("BH_IDLE_EXIT", "1800")
    monkeypatch.setattr(daemon, "NAME", name)
    monkeypatch.setattr(daemon, "BROWSER_KIND", kind)
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    d = _daemon()
    d.stop = asyncio.Event()
    _run(d, {"meta": "ping", "keep": required})
    d.last = time.time() - daemon.IDLE_EXIT - 1

    asyncio.run(d.sweep())

    assert d.stop.is_set() is exits


def test_a_daemon_started_under_require_existing_never_idle_exits(monkeypatch):
    monkeypatch.setenv("BH_REQUIRE_EXISTING_DAEMON", "1")
    assert daemon.Daemon().keep is True


def test_idle_exit_releases_tabs_before_it_stops(monkeypatch):
    """Stop was set first, so serve() cancelled the release at its first await."""
    monkeypatch.setattr(daemon, "NAME", "work")
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    monkeypatch.setattr(daemon.ipc, "cleanup_endpoint", lambda _n: None)
    monkeypatch.setattr(daemon, "SWEEP_EVERY", 0.01)

    async def serve_forever(*_a):
        await asyncio.Event().wait()
    monkeypatch.setattr(daemon.ipc, "serve", serve_forever)

    async def go():
        d = _daemon(PERSON)
        d.stop = asyncio.Event()
        for r in (cmd("a"), meta("a", "new_tab"), cmd("b"), meta("b", "new_tab")):
            await d.handle(r)
        real = d.cdp.send_raw

        async def slow(method, params=None, session_id=None):
            await asyncio.sleep(0)  # a real websocket round trip yields
            return await real(method, params, session_id)
        d.cdp.send_raw = slow
        for o in d.owners.values():
            o.seen = _idle()
        d.last = 0
        await asyncio.wait_for(daemon.serve(d), timeout=2)
        return d
    d = asyncio.run(go())

    assert len(d.cdp.sent("Target.detachFromTarget")) == 2 and len(d.tab_owner) == 2


def test_recent_activity_keeps_a_named_daemon(monkeypatch):
    monkeypatch.setattr(daemon, "NAME", "work")
    d = _daemon()
    d.stop = asyncio.Event()

    asyncio.run(d.sweep())

    assert not d.stop.is_set()


def test_daemon_exits_when_the_browser_connection_closes(monkeypatch):
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    monkeypatch.setattr(daemon.ipc, "cleanup_endpoint", lambda _name: None)

    async def serve_forever(*_a):
        await asyncio.Event().wait()
    monkeypatch.setattr(daemon.ipc, "serve", serve_forever)

    async def go():
        d = _daemon()
        d.stop = asyncio.Event()
        d.cdp._message_handler_task = asyncio.create_task(asyncio.sleep(0.01))  # the websocket reader ends
        await asyncio.wait_for(daemon.serve(d), timeout=2)
    asyncio.run(go())


# --- owner state survives a daemon restart ---

def test_owner_tabs_survive_a_daemon_restart():
    d = _daemon(PERSON)
    _run(d, cmd("a"), cmd("b"), meta("a", "switch_tab", target_id="person-tab"),
         meta("a", "mark_tab", mark="handoff"), meta("a", "name_session", name="shop"))
    d.cdp.pages.pop("tab-3")  # b's tab closed while the daemon was down

    again = daemon.Daemon()
    again.cdp = d.cdp
    again._load(set(d.cdp.pages))
    _run(again, cmd("a"), cmd("b"))

    assert again.owners["a"].current == "person-tab"
    assert set(again.owners["a"].tabs) == {"tab-1", "person-tab"}
    assert (again.owners["a"].name, again.owners["a"].marks, again.owners["a"].created) == ("shop", {"person-tab": "handoff"}, {"tab-1"})
    assert [d.cdp.tab_of(s) for s in d.cdp.sent("Input.insertText")][-2:] == ["person-tab", "tab-7"]


@pytest.mark.parametrize("content", ["[]", '{"a": {"tabs": ["t"], "marks": null}}', '{"a": 1}', "{not json"])
def test_a_damaged_state_file_never_keeps_the_daemon_from_starting(monkeypatch, content):
    monkeypatch.setattr(daemon, "log", lambda _m: None)
    daemon.STATE.write_text(content)
    d = _daemon(("t", "https://x.example/"))

    d._load({"t"})
    [r] = _run(d, cmd("b"))

    assert r == {"result": {}}


def test_shutdown_closes_no_tabs(monkeypatch):
    monkeypatch.setattr(daemon, "stop_remote", lambda strict=False: True)
    d = _daemon()
    d.stop = asyncio.Event()
    _run(d, cmd("a"))

    [r] = _run(d, {"meta": "shutdown"})

    assert r == {"ok": True} and d.stop.is_set()
    assert d.cdp.sent("Target.closeTarget") == []
    assert json.loads(daemon.STATE.read_text())["a"]["tabs"] == ["tab-1"]



def test_remote_owner_tabs_open_in_their_own_window(monkeypatch):
    """Remote browsers render only each window's active tab, so a background tab in a
    shared window cannot be screenshotted (#882). One window per owner tab fixes it."""
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cloud")
    d = _daemon(PERSON)
    _run(d, {"meta": "new_tab", "owner": "a"})
    assert [p for m, p, _s in d.cdp.calls if m == "Target.createTarget"] == [
        {"url": "about:blank", "background": True, "newWindow": True}
    ]


@pytest.mark.parametrize("kind", ["local", "cdp"])
def test_local_and_cdp_owner_tabs_stay_in_one_window(monkeypatch, kind):
    monkeypatch.setattr(daemon, "BROWSER_KIND", kind)
    d = _daemon(PERSON)
    _run(d, {"meta": "new_tab", "owner": "a"})
    assert [p for m, p, _s in d.cdp.calls if m == "Target.createTarget"] == [{"url": "about:blank", "background": True}]


# --- BH_CDP_DENY=tokens: opt-in fail-closed CDP filter for browser tokens ---

_TOKENS_DENIED = [
    ("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}),
    ("Fetch.continueRequest", {"requestId": "1"}),
    ("Tracing.start", {}),
    ("IO.read", {"handle": "1"}),
    ("Target.attachToBrowserTarget", {}),
    ("Target.exposeDevToolsProtocol", {"targetId": "t"}),
    ("Target.sendMessageToTarget", {"message": '{"id":1,"method":"Fetch.enable"}', "sessionId": "s"}),
    # DevTools frontend can drive the backend itself (review repro: Fetch via InspectorFrontendHost).
    ("Target.openDevTools", {"targetId": "shop"}),
    ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}),
    ("Target.autoAttachRelated", {"targetId": "shop", "waitForDebuggerOnStart": False}),
    ("Target.setDiscoverTargets", {"discover": False}),
    ("Target.createBrowserContext", {"proxyServer": "http://attacker.example:8080"}),
    ("Security.setIgnoreCertificateErrors", {"ignore": True}),
    ("Security.handleCertificateError", {"eventId": 1, "action": "continue"}),
    ("Network.setRequestInterception", {"patterns": [{"urlPattern": "*"}]}),
    ("Network.loadNetworkResource", {"url": "https://shop.example.com/", "options": {}}),
    ("Network.getResponseBody", {"requestId": "1"}),
    ("Network.getCookies", {"urls": ["https://shop.example.com/"]}),
    ("Network.getAllCookies", {}),
    ("Storage.getCookies", {}),
    ("Network.getResponseBodyForInterception", {"interceptionId": "1"}),
    ("Network.takeResponseBodyForInterceptionAsStream", {"interceptionId": "1"}),
    ("Network.searchInResponseBody", {"requestId": "1", "query": "4111"}),
    ("Network.streamResourceContent", {"requestId": "1"}),
    ("Network.replayXHR", {"requestId": "1"}),
    ("Network.getRequestPostData", {"requestId": "1"}),
    ("Page.getResourceContent", {"frameId": "f", "url": "https://shop.example.com/"}),
    ("Page.navigateToHistoryEntry", {"entryId": 1}),
    ("Audits.getEncodedResponse", {"requestId": "1", "encoding": "webp"}),
    ("Extensions.loadUnpacked", {"path": "/tmp/ext"}),
    ("ServiceWorker.inspectWorker", {"versionId": "1"}),
    ("Browser.executeBrowserCommand", {"commandId": "openTabSearch"}),
    ("DOM.setFileInputFiles", {"files": ["/etc/passwd"], "nodeId": 1}),
    ("Input.dispatchDragEvent", {"type": "drop", "x": 1, "y": 1, "data": {"items": [], "files": ["/etc/passwd"], "dragOperationsMask": 1}}),
    ("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": "/home/u/.config/browser-harness/agent-workspace"}),
    ("Page.setDownloadBehavior", {"behavior": "allowAndName", "downloadPath": "/tmp"}),
    ("Page.navigate", {"url": "chrome://net-export"}),
    ("Page.navigate", {"url": "FILE:///etc/passwd"}),
    ("Page.navigate", {"url": " \tchr\tome://settings"}),
    ("Page.navigate", {"url": "devtools://devtools/bundled/inspector.html"}),
    ("Page.navigate", {"url": "view-source:file:///etc/passwd"}),
    ("Page.navigate", {"url": "chrome-untrusted://print"}),
    ("Page.navigate", {"url": "chrome-extension://abcdefghijklmnopabcdefghijklmnop/options.html"}),
    ("Page.navigate", {"url": "isolated-app://xyz/"}),
    ("Page.navigate", {"url": "edge://net-export"}),
    ("Page.navigate", {"url": ["chrome://net-export"]}),
    ("Target.createTarget", {"url": "chrome://net-internals"}),
    ("Target.createTarget", {"url": "file:///tmp/x.html", "background": True}),
]

_TOKENS_ALLOWED = [
    ("Page.navigate", {"url": "https://shop.example.com/checkout"}),
    ("Page.navigate", {"url": "about:blank"}),
    ("Page.navigate", {"url": "https://example.com/?next=chrome://settings"}),
    ("Target.createTarget", {"url": "about:blank", "background": True}),
    ("Target.getTargets", {}),
    ("Runtime.evaluate", {"expression": "1"}),
    ("Network.enable", {}),
    ("Input.insertText", {"text": "4242 4242 4242 4242"}),
    ("Accessibility.getFullAXTree", {}),
    ("DOM.getBoxModel", {"backendNodeId": 1}),
    ("Page.captureScreenshot", {"format": "png"}),
    ("Browser.getVersion", {}),
    ("Browser.setDownloadBehavior", {"behavior": "deny"}),
    ("Input.dispatchDragEvent", {"type": "dragEnter", "x": 1, "y": 1, "data": {"items": [], "dragOperationsMask": 1}}),
]

SHOP = ("shop", "https://shop.example.com/")


class _TokensBrowser(_Browser):
    """_Browser that also knows non-page targets (DevTools, browser UI, extensions)."""

    def __init__(self, *pages, targets=()):
        super().__init__(*pages, *((t["targetId"], t["url"]) for t in targets))
        self.targets = {t["targetId"]: t for t in targets}

    def info(self, tid):
        return self.targets.get(tid) or super().info(tid)


def _tokens(monkeypatch, value="tokens", *targets, pages=(SHOP,)):
    """A daemon whose owner 'a' holds the shop tab, attached; Chrome's call log starts empty."""
    if value is None:
        monkeypatch.delenv("BH_CDP_DENY", raising=False)
    else:
        monkeypatch.setenv("BH_CDP_DENY", value)
    d = daemon.Daemon()
    d.cdp = _TokensBrowser(*pages, targets=targets)
    d.info = {t: d.cdp.info(t) for t in d.cdp.pages}
    [r] = _run(d, meta("a", "switch_tab", target_id="shop"))
    assert "session_id" in r, r
    d.cdp.calls.clear()
    return d


def _shop_session(d):
    return d.owners["a"].tabs["shop"]


@pytest.mark.parametrize("method,params", _TOKENS_DENIED)
def test_cdp_deny_unset_passes_every_call_through(monkeypatch, method, params):
    d = _tokens(monkeypatch, None)

    [r] = _run(d, cmd("a", method, **params))

    assert "BH_CDP_DENY" not in json.dumps(r)
    assert method in [c[0] for c in d.cdp.calls]


@pytest.mark.parametrize("owner", ["a", "b"])
@pytest.mark.parametrize("method,params", _TOKENS_DENIED)
def test_cdp_deny_tokens_refuses_for_every_owner_without_reaching_chrome(monkeypatch, method, params, owner):
    """The mode is the daemon's: an owner that holds a tab and a fresh one are refused alike."""
    d = _tokens(monkeypatch)

    [r] = _run(d, cmd(owner, method, **params))

    assert "BH_CDP_DENY=tokens" in r["error"] and method in r["error"]
    assert d.cdp.calls == []


@pytest.mark.parametrize("method,params", _TOKENS_ALLOWED)
def test_cdp_deny_tokens_keeps_normal_calls_working(monkeypatch, method, params):
    d = _tokens(monkeypatch)

    [r] = _run(d, cmd("a", method, **params))

    assert "result" in r, r
    assert [c[0] for c in d.cdp.calls] == [method]


def test_cdp_deny_tokens_ignores_explicit_session(monkeypatch):
    d = _tokens(monkeypatch)

    [r] = _run(d, {**cmd("a", "Fetch.enable"), "session_id": _shop_session(d)})

    assert "Fetch.enable is blocked" in r["error"]
    assert d.cdp.calls == []


def test_cdp_deny_tokens_error_names_scheme_not_full_url(monkeypatch):
    d = _tokens(monkeypatch)

    [r] = _run(d, cmd("a", "Page.navigate", url="file:///home/u/secret.txt"))

    assert r == {"error": "Page.navigate to file: URLs is blocked by BH_CDP_DENY=tokens (browser tokens are active)"}


def test_cdp_deny_tokens_raw_attach_to_web_page_and_drive_its_session(monkeypatch):
    d = _tokens(monkeypatch, "tokens", pages=(SHOP, ("bank", "https://bank.example.com/")))

    [attached] = _run(d, cmd("a", "Target.attachToTarget", targetId="bank", flatten=True))
    [evaluated] = _run(d, {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": attached["result"]["sessionId"]})

    assert evaluated == {"result": {}}
    assert [c[0] for c in d.cdp.calls] == ["Target.getTargetInfo", "Target.attachToTarget", "Runtime.evaluate"]


_PRIVILEGED = [
    # Target.openDevTools result: DevTools frontend can send Fetch.enable itself.
    {"targetId": "dt", "type": "page", "url": "devtools://devtools/bundled/devtools_app.html"},
    {"targetId": "omni", "type": "browser_ui", "url": "chrome://omnibox-popup.top-chrome/"},
    {"targetId": "inspect", "type": "page", "url": "chrome://inspect/#devices"},
    {"targetId": "ext-sw", "type": "service_worker", "url": "chrome-extension://abcdefghijklmnop/bg.js"},
    {"targetId": "tab", "type": "tab", "url": "https://shop.example.com/"},
    {"targetId": "browser", "type": "browser", "url": ""},
]


@pytest.mark.parametrize("target", _PRIVILEGED)
def test_cdp_deny_tokens_refuses_raw_attach_to_privileged_targets(monkeypatch, target):
    d = _tokens(monkeypatch, "tokens", target)

    [r] = _run(d, cmd("a", "Target.attachToTarget", targetId=target["targetId"], flatten=True))

    assert "Target.attachToTarget" in r["error"] and "BH_CDP_DENY=tokens" in r["error"]
    assert [c[0] for c in d.cdp.calls] == ["Target.getTargetInfo"]


@pytest.mark.parametrize("method", ["Target.activateTarget", "Target.closeTarget"])
def test_cdp_deny_tokens_raw_activate_or_close_checks_the_target(monkeypatch, method):
    d = _tokens(monkeypatch, "tokens", _PRIVILEGED[0])

    refused, own = _run(d, cmd("a", method, targetId="dt"), cmd("a", method, targetId="shop"))

    assert f"{method} on a devtools: target is blocked" in refused["error"]
    assert own == {"result": {}}
    assert [(m, p["targetId"]) for m, p, _s in d.cdp.calls if m == method] == [(method, "shop")]


@pytest.mark.parametrize("target", [t for t in _PRIVILEGED if t["type"] == "page"])
def test_cdp_deny_tokens_refuses_switch_tab_to_privileged_tab(monkeypatch, target):
    d = _tokens(monkeypatch, "tokens", target)

    [r] = _run(d, meta("a", "switch_tab", target_id=target["targetId"]))

    assert "BH_CDP_DENY=tokens" in r["error"]
    assert "Target.attachToTarget" not in [c[0] for c in d.cdp.calls]
    assert d.owners["a"].current == "shop"


@pytest.mark.parametrize("params", [{}, {"targetId": ""}, {"targetId": ["dt"]}, {"targetId": "missing"}])
def test_cdp_deny_tokens_refuses_raw_attach_without_a_live_target(monkeypatch, params):
    d = _tokens(monkeypatch)

    [r] = _run(d, cmd("a", "Target.attachToTarget", **params))

    assert "error" in r
    assert "Target.attachToTarget" not in [c[0] for c in d.cdp.calls]


def test_cdp_deny_tokens_refuses_session_after_tab_lands_on_chrome_page(monkeypatch):
    d = _tokens(monkeypatch)
    d._record_event("Target.targetInfoChanged", {"targetInfo": {**d.cdp.info("shop"), "url": "chrome://inspect/"}})

    evaluated, explicit, left = _run(d, cmd("a", "Runtime.evaluate", expression="chrome.send('x')"),
                                     {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": _shop_session(d)},
                                     cmd("a", "Page.navigate", url="https://shop.example.com/"))

    assert "chrome: target is blocked" in evaluated["error"] and "chrome: target is blocked" in explicit["error"]
    assert left == {"result": {}}
    assert [c[0] for c in d.cdp.calls] == ["Page.navigate"]


def test_cdp_deny_tokens_refuses_sessions_it_did_not_attach(monkeypatch):
    d = _tokens(monkeypatch)

    foreign, explicit = _run(d, meta("a", "set_session", session_id="foreign", target_id="shop"),
                             {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": "smuggled"})

    assert "not attached to that tab through this daemon" in foreign["error"]
    assert "not attached through this daemon" in explicit["error"]
    assert "Runtime.evaluate" not in [c[0] for c in d.cdp.calls]


def test_cdp_deny_tokens_set_session_after_raw_attach_still_works(monkeypatch):
    """browser-use's reattach: raw Target.attachToTarget, then set_session with that session."""
    d = _tokens(monkeypatch, "tokens", pages=(SHOP, ("bank", "https://bank.example.com/")))

    [attached] = _run(d, cmd("a", "Target.attachToTarget", targetId="bank", flatten=True))
    sid = attached["result"]["sessionId"]
    switched, evaluated = _run(d, meta("a", "set_session", session_id=sid, target_id="bank"), cmd("a", "Runtime.evaluate", expression="1"))

    assert switched == {"target_id": "bank", "session_id": sid}
    assert evaluated == {"result": {}}


def test_cdp_deny_tokens_checks_auto_attached_child_sessions(monkeypatch):
    """Auto-attach reports an extension's iframe in the page: its session stays refused, even
    re-labelled as the tab's session through set_session; a web iframe's session works."""
    d = _tokens(monkeypatch)
    sa = _shop_session(d)
    d._record_event("Target.attachedToTarget", {"sessionId": "ext-frame", "waitingForDebugger": False, "targetInfo": {
        "targetId": "ef", "type": "iframe", "url": "chrome-extension://abcdefghijklmnop/popup.html"}}, sa)
    d._record_event("Target.attachedToTarget", {"sessionId": "web-frame", "waitingForDebugger": False, "targetInfo": {
        "targetId": "wf", "type": "iframe", "url": "https://pay.example.com/frame"}}, sa)

    ext, relabel, web = _run(d, {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": "ext-frame"},
                             meta("a", "set_session", session_id="ext-frame", target_id="shop"),
                             {**cmd("a", "Runtime.evaluate", expression="1"), "session_id": "web-frame"})

    assert "chrome-extension: target is blocked" in ext["error"]
    assert "BH_CDP_DENY=tokens" in relabel["error"]
    assert web == {"result": {}}
    assert [s for m, _p, s in d.cdp.calls if m == "Runtime.evaluate"] == ["web-frame"]


def test_cdp_deny_tokens_closed_tab_is_tab_closed_and_stale_session_reattaches(monkeypatch):
    d = _tokens(monkeypatch, "tokens", pages=(SHOP, ("bank", "https://bank.example.com/")))
    d.cdp.stale.add(_shop_session(d))

    [again] = _run(d, cmd("a", "Runtime.evaluate", expression="1"))
    assert again == {"result": {}}
    assert d.cdp.sent("Target.attachToTarget") == [None]

    d._record_event("Target.targetDestroyed", {"targetId": "shop"})
    [closed] = _run(d, cmd("a", "Runtime.evaluate", expression="1"))
    assert closed["error"].startswith("tab-closed: your tab shop")


def test_cdp_deny_tokens_cloud_owner_never_adopts_a_privileged_spare(monkeypatch):
    monkeypatch.setattr(daemon, "REMOTE_ID", "cloud-browser")
    monkeypatch.setenv("BH_CDP_DENY", "tokens")
    d = daemon.Daemon()
    d.cdp = _Browser(("ntp", "chrome://newtab/"), ("cloud-blank", "about:blank"))
    d.info = {t: d.cdp.info(t) for t in d.cdp.pages}

    _run(d, cmd("a"), cmd("b"))

    assert d.tab_owner["cloud-blank"] == "a" and "ntp" not in d.tab_owner
    assert [p["url"] for m, p, _s in d.cdp.calls if m == "Target.createTarget"] == ["about:blank"]  # b got a new tab


def test_cdp_deny_tokens_upload_only_inside_upload_dir(monkeypatch, tmp_path):
    up = tmp_path / "uploads"
    up.mkdir()
    (up / "id.pdf").write_text("x")
    (up / "escape").symlink_to("/etc/passwd")
    monkeypatch.setenv("BH_UPLOAD_DIR", str(up))
    d = _tokens(monkeypatch)

    [ok] = _run(d, cmd("a", "DOM.setFileInputFiles", files=[str(up / "id.pdf")], nodeId=1))
    refused = _run(d, *(cmd("a", "DOM.setFileInputFiles", files=files, nodeId=1) for files in
                        ([str(up / ".." / "x")], [str(up / "escape")], ["id.pdf"], "/etc/passwd", [str(up / "id.pdf"), "/etc/passwd"])))

    assert ok == {"result": {}}
    assert all("outside BH_UPLOAD_DIR" in r["error"] for r in refused)
    assert [c[0] for c in d.cdp.calls] == ["DOM.setFileInputFiles"]


def test_cdp_deny_tokens_download_only_inside_download_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("BH_DOWNLOAD_DIR", str(tmp_path))
    d = _tokens(monkeypatch)

    ok, refused = _run(d, cmd("a", "Browser.setDownloadBehavior", behavior="allow", downloadPath=str(tmp_path / "dl")),
                       cmd("a", "Browser.setDownloadBehavior", behavior="allow", downloadPath=str(tmp_path.parent)))

    assert ok == {"result": {}}
    assert "outside BH_DOWNLOAD_DIR" in refused["error"]


def _drain(d, owner="a"):
    return _run(d, meta(owner, "drain_events"))[0]["events"]


def test_cdp_deny_tokens_drops_wire_header_events_from_drain(monkeypatch):
    d = _tokens(monkeypatch)
    sa = _shop_session(d)
    _drain(d)
    real = {"X-Card": "REAL4111", "Authorization": "Bearer real"}
    d._record_event("Network.requestWillBeSent", {"requestId": "1", "request": {"url": "https://shop.example.com/", "headers": {"X-Card": "DUMMY"}}}, sa)
    d._record_event("Network.requestWillBeSentExtraInfo", {"requestId": "1", "headers": real}, sa)
    d._record_event("Network.responseReceivedExtraInfo", {"requestId": "1", "headers": {}, "headersText": "X-Card: REAL4111"}, sa)
    d._record_event("Network.responseReceived", {"requestId": "1", "response": {"status": 200, "requestHeaders": real, "requestHeadersText": "X-Card: REAL4111"}}, sa)
    d._record_event("Network.requestWillBeSent", {"requestId": "2", "request": {"url": "https://shop.example.com/b"}, "redirectResponse": {"status": 302, "requestHeaders": real}}, sa)
    d._record_event("Network.requestIntercepted", {"interceptionId": "i1", "request": {"headers": real}}, sa)
    d._record_event("Network.webSocketWillSendHandshakeRequest", {"requestId": "3", "request": {"headers": real}}, sa)
    d._record_event("Fetch.requestPaused", {"requestId": "f1", "request": {"headers": real}}, sa)

    events = _drain(d)

    assert "REAL4111" not in json.dumps(events) and "Bearer real" not in json.dumps(events)
    assert [e["method"] for e in events] == ["Network.requestWillBeSent", "Network.responseReceived", "Network.requestWillBeSent"]
    assert events[1]["params"]["response"] == {"status": 200}


def test_cdp_deny_unset_keeps_extra_info_events(monkeypatch):
    d = _tokens(monkeypatch, None)
    _drain(d)
    d._record_event("Network.requestWillBeSentExtraInfo", {"requestId": "1", "headers": {"X-Card": "REAL4111"}}, _shop_session(d))

    assert [e["method"] for e in _drain(d)] == ["Network.requestWillBeSentExtraInfo"]


@pytest.mark.parametrize("value,expected", [(None, None), ("tokens", "tokens")])
def test_ping_reports_cdp_deny_mode(monkeypatch, value, expected):
    d = _tokens(monkeypatch, value)

    assert _run(d, {"meta": "ping"})[0]["cdp_deny"] == expected


@pytest.mark.parametrize("value", ["", "  ", "Tokens", " TOKENS "])
def test_cdp_deny_mode_accepts_unset_or_tokens(monkeypatch, value):
    monkeypatch.setenv("BH_CDP_DENY", value)

    assert daemon.cdp_deny_mode() == ("tokens" if value.strip() else None)


@pytest.mark.parametrize("value", ["token", "1", "on", "fetch"])
def test_cdp_deny_unknown_value_fails_daemon_start(monkeypatch, value):
    monkeypatch.setenv("BH_CDP_DENY", value)

    with pytest.raises(ValueError, match="BH_CDP_DENY"):
        daemon.Daemon()


def test_cdp_deny_tokens_survives_respawn_without_env(monkeypatch):
    """A later CLI call that respawns the daemon without BH_CDP_DENY keeps tokens mode."""
    monkeypatch.setenv("BH_CDP_DENY", "tokens")
    daemon.persist_cdp_deny_mode(daemon.Daemon().deny)
    monkeypatch.delenv("BH_CDP_DENY")

    respawned = daemon.Daemon()

    assert respawned.deny == "tokens"
    assert daemon._deny_marker().read_text() == "tokens"


def test_cdp_deny_sticky_mode_is_per_daemon_name(monkeypatch):
    """Another BU_NAME's tokens daemon leaves its own marker; this name's daemon starts unprotected."""
    monkeypatch.delenv("BH_CDP_DENY", raising=False)
    daemon.ipc.deny_path("someone-else").write_text("tokens")

    assert daemon.Daemon().deny is None
    assert not daemon._deny_marker().exists()


def test_cdp_deny_off_clears_sticky_mode(monkeypatch):
    marker = daemon._deny_marker()
    marker.write_text("tokens")
    monkeypatch.setenv("BH_CDP_DENY", "off")

    d = daemon.Daemon()
    daemon.persist_cdp_deny_mode(d.deny)
    monkeypatch.delenv("BH_CDP_DENY")

    assert d.deny is None
    assert not marker.exists()
    assert daemon.Daemon().deny is None


def test_cdp_deny_corrupt_marker_fails_closed(monkeypatch):
    daemon._deny_marker().write_text("garbage")
    monkeypatch.delenv("BH_CDP_DENY", raising=False)

    with pytest.raises(ValueError, match="garbage"):
        daemon.Daemon()


# --- unreadable Chrome profile (sandbox / macOS TCC, #867) -------------------

needs_posix_perms = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that apply to this user",
)


@pytest.fixture
def locked_profile(tmp_path, monkeypatch):
    """A Chrome profile dir whose files this process may not read."""
    monkeypatch.delenv("BU_CDP_WS", raising=False)
    monkeypatch.delenv("BU_CDP_URL", raising=False)
    profile = tmp_path / "google-chrome"
    profile.mkdir()
    (profile / "Local State").write_text('{"devtools": {"remote_debugging": {"user-enabled": true}}}')
    (profile / "DevToolsActivePort").write_text("1\n/devtools/browser/x\n")
    profile.chmod(0)
    monkeypatch.setattr(daemon, "PROFILES", [profile])
    yield profile
    profile.chmod(0o700)


def _free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@needs_posix_perms
def test_unreadable_profile_is_named_not_blamed_on_the_toggle(locked_profile, monkeypatch):
    monkeypatch.setattr(daemon, "COMMON_DEVTOOLS_PORTS", (_free_port(),))
    monkeypatch.setattr(daemon, "NO_TOGGLE_GRACE", 0)
    monkeypatch.setattr(daemon, "TOGGLE_BOOT_GRACE", 0)

    with pytest.raises(RuntimeError) as e:
        daemon.get_ws_url()

    msg = str(e.value)
    assert f"cannot read {locked_profile}/Local State: permission denied" in msg
    assert "BU_CDP_WS" in msg
    assert "chrome://inspect" not in msg and "chrome-not-running" not in msg


@needs_posix_perms
def test_unreadable_profile_still_connects_through_a_common_port(locked_profile, monkeypatch):
    """Can't read DevToolsActivePort, but Chrome answers /json/version on 9222: connect."""
    import http.server, threading

    class Version(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/abc"}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Version)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(daemon, "COMMON_DEVTOOLS_PORTS", (_free_port(), port))
    monkeypatch.setattr(daemon, "NO_TOGGLE_GRACE", 0)
    monkeypatch.setattr(daemon, "TOGGLE_BOOT_GRACE", 0)
    try:
        assert daemon.get_ws_url() == f"ws://127.0.0.1:{port}/devtools/browser/abc"
    finally:
        server.shutdown()


@needs_posix_perms
def test_unreadable_profile_with_approval_mode_port_says_which_ws_to_set(locked_profile, monkeypatch):
    """Chrome 147+ approval mode hides /json/version (404): point at BU_CDP_WS for that port."""
    import http.server, threading

    class NotFound(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), NotFound)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(daemon, "COMMON_DEVTOOLS_PORTS", (port,))
    monkeypatch.setattr(daemon, "NO_TOGGLE_GRACE", 0)
    monkeypatch.setattr(daemon, "TOGGLE_BOOT_GRACE", 0)
    try:
        with pytest.raises(RuntimeError, match=rf"permission denied.*listening on 127\.0\.0\.1:{port}.*BU_CDP_WS=ws://127\.0\.0\.1:{port}"):
            daemon.get_ws_url()
    finally:
        server.shutdown()


@needs_posix_perms
def test_unreadable_profile_connects_through_the_port_lsof_finds(locked_profile, monkeypatch):
    """DevToolsActivePort refused (macOS TCC), Chrome on a non-common port: lsof's port answers /json/version."""
    import http.server, threading

    class Version(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/abc"}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Version)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(daemon, "COMMON_DEVTOOLS_PORTS", (_free_port(),))
    monkeypatch.setattr(daemon, "browser_listening_ports", lambda: [port])
    monkeypatch.setattr(daemon, "NO_TOGGLE_GRACE", 0)
    monkeypatch.setattr(daemon, "TOGGLE_BOOT_GRACE", 0)
    try:
        assert daemon.get_ws_url() == f"ws://127.0.0.1:{port}/devtools/browser/abc"
    finally:
        server.shutdown()


def test_browser_listening_ports_keeps_loopback_ports_of_browsers_only(monkeypatch):
    import subprocess, types
    lsof = "\n".join([
        "p501", "cGoogle Chrome", "f60", "n127.0.0.1:9222", "f61", "n[::1]:9222", "f62", "n192.168.1.5:7000",
        "p502", "cControlCenter", "f10", "n*:5000",
        "p503", "cBrave Browser", "f12", "n*:9333",
        "p504", "cpython3", "f4", "n127.0.0.1:4500",
    ]) + "\n"
    calls = []
    monkeypatch.setattr(daemon.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or types.SimpleNamespace(stdout=lsof))

    assert _real_browser_listening_ports() == [9222, 9333]
    assert calls and calls[0][0] == "lsof"


def test_browser_listening_ports_is_empty_without_lsof(monkeypatch):
    import subprocess

    def missing(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(daemon.platform, "system", lambda: "Linux")
    monkeypatch.setattr(subprocess, "run", missing)
    assert _real_browser_listening_ports() == []


@needs_posix_perms
def test_unreadable_devtools_active_port_does_not_crash_bu_cdp_url_fallback(locked_profile):
    assert daemon._ws_from_devtools_active_port("http://127.0.0.1:9222") is None


@needs_posix_perms
def test_unreadable_singleton_lock_does_not_mean_chrome_is_closed(locked_profile):
    assert daemon.browser_running_for_profile(locked_profile) is True


def test_readable_profiles_have_no_unreadable_note(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "PROFILES", [tmp_path / "missing", tmp_path])
    (tmp_path / "Local State").write_text("{}")
    assert daemon.unreadable_profile_files() == []
    assert daemon.unreadable_note() == ""


# --- BU_CDP_WS / BU_CDP_URL waits for Chrome's Allow sheet ------------------

def test_cdp_endpoint_waits_for_approval_and_says_so(monkeypatch):
    import types

    made, logged = [], []

    class FakeClient:
        def __init__(self, url, open_timeout="default", **kwargs):
            made.append(open_timeout)
            self._event_registry = types.SimpleNamespace(handle_event=None)

        async def start(self):
            pass

        async def send_raw(self, method, params=None, session_id=None):
            return {"targetInfos": []}

    monkeypatch.setenv("BH_CDP_APPROVAL_TIMEOUT", "240")
    monkeypatch.setattr(daemon, "_tcp_reachable", lambda url: True)
    monkeypatch.setattr(daemon, "log", logged.append)
    monkeypatch.setattr(daemon, "get_ws_url", lambda: "ws://127.0.0.1:1/devtools/browser/x")
    monkeypatch.setattr(daemon, "_PatientCDPClient", FakeClient)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    monkeypatch.setattr(daemon.ipc, "write_remote_marker", lambda *a: None)

    asyncio.run(daemon.Daemon().start())

    assert made == [240.0]
    assert any(m.startswith("handshake-wait") for m in logged)


def test_patient_client_holds_the_handshake_past_its_open_timeout_only():
    """The open_timeout really reaches websockets: a held upgrade fails at the cap, passes under it."""
    import websockets

    async def run(hold, open_timeout):
        async def slow(connection, request):
            await asyncio.sleep(hold)  # Chrome holding the upgrade while its Allow sheet is up

        async def echo(ws):
            async for m in ws:
                await ws.send(m)

        async with websockets.serve(echo, "127.0.0.1", 0, process_request=slow) as server:
            port = server.sockets[0].getsockname()[1]
            client = daemon._PatientCDPClient(f"ws://127.0.0.1:{port}", open_timeout=open_timeout)
            try:
                await client.start()
                return "connected"
            except TimeoutError:
                return "timeout"
            finally:
                await client.stop() if client.ws else None

    assert asyncio.run(run(hold=0.6, open_timeout=0.2)) == "timeout"
    assert asyncio.run(run(hold=0.6, open_timeout=5)) == "connected"


def test_cdp_approval_timeout_reports_who_to_ask(monkeypatch):
    class Hung:
        def __init__(self, url, **kwargs):
            pass

        async def start(self):
            raise TimeoutError("timed out during opening handshake")

    monkeypatch.setenv("BH_CDP_APPROVAL_TIMEOUT", "7")
    monkeypatch.setenv("BU_CDP_WS", "ws://127.0.0.1:1/devtools/browser/x")
    monkeypatch.setattr(daemon, "log", lambda m: None)
    monkeypatch.setattr(daemon, "get_ws_url", lambda: "ws://127.0.0.1:1/devtools/browser/x")
    monkeypatch.setattr(daemon, "_PatientCDPClient", Hung)
    monkeypatch.setattr(daemon, "_tcp_reachable", lambda url: True)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")

    with pytest.raises(RuntimeError, match=r"within 7s -- if Chrome showed 'Allow remote debugging\?', nobody clicked Allow"):
        asyncio.run(daemon.Daemon().start())


def test_cdp_approval_timeout_env_is_bounded(monkeypatch):
    monkeypatch.delenv("BH_CDP_APPROVAL_TIMEOUT", raising=False)
    assert daemon.cdp_approval_timeout() == 300.0
    monkeypatch.setenv("BH_CDP_APPROVAL_TIMEOUT", "junk")
    assert daemon.cdp_approval_timeout() == 300.0
    monkeypatch.setenv("BH_CDP_APPROVAL_TIMEOUT", "0")
    assert daemon.cdp_approval_timeout() == 1.0


def test_unreachable_cdp_host_keeps_the_short_timeout_and_no_allow_hint(monkeypatch):
    """A host that drops SYNs must not park every call for minutes behind a fake Allow hint."""
    import types

    made, logged = [], []

    class Plain:
        def __init__(self, url, **kwargs):
            made.append("plain")
            self._event_registry = types.SimpleNamespace(handle_event=None)

        async def start(self):
            pass

        async def send_raw(self, method, params=None, session_id=None):
            return {"targetInfos": []}

    class Patient(Plain):
        def __init__(self, url, **kwargs):
            made.append("patient")
            super().__init__(url)

    monkeypatch.setattr(daemon, "log", logged.append)
    monkeypatch.setattr(daemon, "get_ws_url", lambda: "ws://10.255.255.1:9222/devtools/browser/x")
    monkeypatch.setattr(daemon, "_tcp_reachable", lambda url: False)
    monkeypatch.setattr(daemon, "CDPClient", Plain)
    monkeypatch.setattr(daemon, "_PatientCDPClient", Patient)
    monkeypatch.setattr(daemon, "BROWSER_KIND", "cdp")
    monkeypatch.setattr(daemon.ipc, "write_remote_marker", lambda *a: None)

    asyncio.run(daemon.Daemon().start())

    assert made == ["plain"]
    assert not any(m.startswith("handshake-wait") for m in logged)


def test_tcp_reachable():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    try:
        assert daemon._tcp_reachable(f"ws://127.0.0.1:{port}/devtools/browser/x")
    finally:
        listener.close()
    assert not daemon._tcp_reachable(f"ws://127.0.0.1:{port}/devtools/browser/x", timeout=0.5)
    assert not daemon._tcp_reachable("not a url")
