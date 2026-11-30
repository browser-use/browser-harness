import asyncio
import json
import os
import socket
import time

import pytest

from browser_harness import daemon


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
        def __init__(self, url):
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


def test_set_session_adopts_fresh_session_and_detaches_superseded_on_already_attached_tab():
    """Issue #1014: a 0.1.13 client attaches a fresh session before every set_session and
    ignores the daemon reply, so each fresh session is adopted and the superseded one detached."""
    d = _daemon()
    _run(d, cmd("a"))
    original = d.owners["a"].tabs["tab-1"]

    duplicates = []
    returned = []
    for _ in range(5):
        [attach] = _run(d, cmd("a", "Target.attachToTarget", targetId="tab-1", flatten=True))
        dup = attach["result"]["sessionId"]
        duplicates.append(dup)
        [r] = _run(d, meta("a", "set_session", session_id=dup, target_id="tab-1"))
        returned.append(r["session_id"])

    assert returned == duplicates
    assert [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == [original, *duplicates[:-1]]
    assert original in d.cdp.stale and duplicates[-1] not in d.cdp.stale
    assert all(dup in d.cdp.stale and dup not in d.session_owner for dup in duplicates[:-1])
    assert d.session_owner == {duplicates[-1]: "a"} and d.owners["a"].tabs["tab-1"] == duplicates[-1]


def test_set_session_switching_back_and_forth_detaches_superseded():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    first = d.owners["a"].tabs["tab-1"]

    [attach_b] = _run(d, cmd("a", "Target.attachToTarget", targetId="person-tab", flatten=True))
    second = attach_b["result"]["sessionId"]
    [to_b] = _run(d, meta("a", "set_session", session_id=second, target_id="person-tab"))

    [attach_a_again] = _run(d, cmd("a", "Target.attachToTarget", targetId="tab-1", flatten=True))
    dup_a = attach_a_again["result"]["sessionId"]
    [back_to_a] = _run(d, meta("a", "set_session", session_id=dup_a, target_id="tab-1"))

    assert to_b == {"target_id": "person-tab", "session_id": second}
    assert back_to_a == {"target_id": "tab-1", "session_id": dup_a}
    assert [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == [first]
    assert first in d.cdp.stale and first not in d.session_owner and dup_a not in d.cdp.stale
    assert d.session_owner == {dup_a: "a", second: "a"}
    assert ("Network.disable", {}, first) in d.cdp.calls
    assert ("Network.disable", {}, second) in d.cdp.calls
    assert d.cdp.sent("Network.enable")[-1] == dup_a


def test_set_session_with_same_session_id_does_not_detach_it():
    d = _daemon()
    _run(d, cmd("a"))
    original = d.owners["a"].tabs["tab-1"]

    [r] = _run(d, meta("a", "set_session", session_id=original, target_id="tab-1"))

    assert r == {"target_id": "tab-1", "session_id": original}
    assert d.cdp.sent("Target.detachFromTarget") == []
    assert original not in d.cdp.stale and d.session_owner == {original: "a"}


def test_set_session_ignores_detach_failure_when_superseded_session_is_already_gone():
    d = _daemon()
    _run(d, cmd("a"))
    original = d.owners["a"].tabs["tab-1"]
    [attach] = _run(d, cmd("a", "Target.attachToTarget", targetId="tab-1", flatten=True))
    dup = attach["result"]["sessionId"]
    d.cdp.fail["Target.detachFromTarget"] = RuntimeError("No session with given id")

    [r] = _run(d, meta("a", "set_session", session_id=dup, target_id="tab-1"))

    assert r == {"target_id": "tab-1", "session_id": dup}
    assert original not in d.session_owner and d.owners["a"].tabs["tab-1"] == dup and dup not in d.cdp.stale


def test_set_session_detaches_orphan_if_tab_closed_before_lock():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    [attach] = _run(d, cmd("a", "Target.attachToTarget", targetId="person-tab", flatten=True))
    sid = attach["result"]["sessionId"]
    real_take = d._take

    async def drop_after_take(key, tid, **how):
        await real_take(key, tid, **how)
        if tid == "person-tab":
            d._drop(tid)
    d._take = drop_after_take

    [r] = _run(d, meta("a", "set_session", session_id=sid, target_id="person-tab"))

    assert r["error"].startswith("tab-closed: your tab person-tab")
    assert [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == [sid]
    assert sid in d.cdp.stale and sid not in d.session_owner and "person-tab" not in d.owners["a"].tabs


def test_set_session_recovers_when_adopted_session_is_already_stale():
    d = _daemon()
    _run(d, cmd("a"))
    original = d.owners["a"].tabs["tab-1"]
    [attach] = _run(d, cmd("a", "Target.attachToTarget", targetId="tab-1", flatten=True))
    dup = attach["result"]["sessionId"]
    d.cdp.stale.add(dup)

    [r] = _run(d, meta("a", "set_session", session_id=dup, target_id="tab-1"))

    assert r["session_id"] not in (original, dup) and d.owners["a"].tabs["tab-1"] == r["session_id"]
    assert [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == [original]
    assert dup not in d.session_owner and original not in d.session_owner


def test_switch_tab_reuses_live_session_without_reattaching():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    first = d.owners["a"].tabs["tab-1"]

    same = [r["session_id"] for r in _run(d, *(meta("a", "switch_tab", target_id="tab-1") for _ in range(5)))]
    to_b, back_to_a = _run(d, meta("a", "switch_tab", target_id="person-tab"), meta("a", "switch_tab", target_id="tab-1"))

    assert set(same) == {first}
    assert back_to_a["session_id"] == first
    assert [p["targetId"] for m, p, _s in d.cdp.calls if m == "Target.attachToTarget"] == ["tab-1", "person-tab"]
    assert d.session_owner == {first: "a", to_b["session_id"]: "a"}


def test_switch_tab_reattaches_when_cached_session_is_stale():
    d = _daemon(PERSON)
    _run(d, cmd("a"))
    stale_a = d.owners["a"].tabs["tab-1"]
    d.cdp.stale.add(stale_a)

    # Same-tab switch detects the stale session and reattaches cleanly
    [reattached] = _run(d, meta("a", "switch_tab", target_id="tab-1"))
    fresh_a = reattached["session_id"]
    assert fresh_a != stale_a and stale_a not in d.session_owner and d.owners["a"].tabs["tab-1"] == fresh_a

    # Switching away and back when the background tab's session went stale also reattaches
    _run(d, meta("a", "switch_tab", target_id="person-tab"))
    d.cdp.stale.add(fresh_a)
    [back] = _run(d, meta("a", "switch_tab", target_id="tab-1"))
    assert back["session_id"] not in (stale_a, fresh_a)
    assert fresh_a not in d.session_owner
    assert d.owners["a"].current == "tab-1"


def test_switch_tab_keeps_old_tab_when_stale_target_was_also_closed():
    d = _daemon(PERSON)
    _run(d, cmd("a"), meta("a", "switch_tab", target_id="person-tab"))
    stale_a = d.owners["a"].tabs["tab-1"]
    person_sid = d.owners["a"].tabs["person-tab"]
    d.cdp.stale.add(stale_a)
    real = d.cdp.send_raw

    async def close_after_info(method, params=None, session_id=None):
        r = await real(method, params, session_id)
        if method == "Target.getTargetInfo" and params["targetId"] == "tab-1":
            d.cdp.pages.pop("tab-1", None)
        return r
    d.cdp.send_raw = close_after_info

    [r] = _run(d, meta("a", "switch_tab", target_id="tab-1"))

    assert r["error"].startswith("tab-closed: your tab tab-1")
    assert d.owners["a"].current == "person-tab"
    assert [m for m, _p, s in d.cdp.calls if s == person_sid and m.startswith("Network.")][-2:] == ["Network.disable", "Network.enable"]


def test_session_detaches_orphan_if_tab_dropped_while_attaching():
    d = _daemon(("popup", "https://login.example/"))
    _run(d, cmd("a"))
    attached = []
    real = d.cdp.send_raw

    async def drop_on_attach(method, params=None, session_id=None):
        r = await real(method, params, session_id)
        if method == "Target.attachToTarget" and params["targetId"] == "popup":
            attached.append(r["sessionId"])
            d._drop("popup", "taken")
        return r
    d.cdp.send_raw = drop_on_attach

    [r] = _run(d, meta("a", "switch_tab", target_id="popup"))

    assert r["error"].startswith("tab-closed: your tab popup")
    assert attached and [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == attached


def test_set_session_legacy_v0_1_13_ignoring_reply_keeps_its_session_live():
    """Pinned v0.1.13 helpers.switch_tab() attaches a fresh session, calls set_session,
    then returns the raw session id it attached, ignoring the daemon reply. A repeated
    switch must therefore keep that incoming session live and detach the superseded one."""
    d = _daemon(("tab-a", "https://a.example/"), ("tab-b", "https://b.example/"))

    def legacy_switch(tid):
        [attach] = _run(d, cmd("a", "Target.attachToTarget", targetId=tid, flatten=True))
        sid = attach["result"]["sessionId"]
        _run(d, meta("a", "set_session", session_id=sid, target_id=tid))  # reply ignored, as in v0.1.13
        return sid

    sid1 = legacy_switch("tab-a")
    [typed1] = _run(d, {**cmd("a"), "session_id": sid1})
    sid2 = legacy_switch("tab-b")
    sid3 = legacy_switch("tab-a")
    [typed3] = _run(d, {**cmd("a"), "session_id": sid3})

    assert typed1 == {"result": {}} and typed3 == {"result": {}}
    assert [p["sessionId"] for m, p, _s in d.cdp.calls if m == "Target.detachFromTarget"] == [sid1]
    assert sid1 in d.cdp.stale and sid3 not in d.cdp.stale and sid2 not in d.cdp.stale
    assert d.owners["a"].tabs == {"tab-a": sid3, "tab-b": sid2} and d.owners["a"].current == "tab-a"
    assert d.session_owner == {sid2: "a", sid3: "a"}
    assert d.cdp.sent("Input.insertText") == [sid1, sid3]
    assert ("Network.disable", {}, sid2) in d.cdp.calls and d.cdp.sent("Network.enable")[-1] == sid3


def test_set_session_waits_for_commands_before_detaching_superseded_session():
    d = _daemon(("tab-a", "https://a.example/"))

    async def go():
        old = (await d.handle(meta("a", "switch_tab", target_id="tab-a")))["session_id"]
        attached = await d.handle(cmd("a", "Target.attachToTarget", targetId="tab-a", flatten=True))
        incoming = attached["result"]["sessionId"]
        started, finish = asyncio.Event(), asyncio.Event()
        send = d.cdp.send_raw

        async def capture(method, params=None, session_id=None):
            if method == "Page.captureScreenshot":
                started.set()
                await finish.wait()
            return await send(method, params, session_id)

        d.cdp.send_raw = capture
        pending = asyncio.create_task(d.handle({**cmd("a", "Page.captureScreenshot"), "session_id": old}))
        await started.wait()
        switched = await d.handle(meta("a", "set_session", target_id="tab-a", session_id=incoming))
        assert switched["session_id"] == incoming
        assert old not in d.cdp.stale
        assert await d.handle({**cmd("a"), "session_id": old}) == {"error": "Session with given id not found"}
        finish.set()
        assert await pending == {"result": {}}
        assert old in d.cdp.stale and old not in d.session_owner

    asyncio.run(go())


def test_set_session_revalidates_after_concurrent_replacement():
    d = _daemon(("tab-a", "https://a.example/"))

    async def go():
        await d.handle(meta("a", "switch_tab", target_id="tab-a"))
        sid_a = (await d.handle(cmd("a", "Target.attachToTarget", targetId="tab-a", flatten=True)))["result"]["sessionId"]
        sid_b = (await d.handle(cmd("a", "Target.attachToTarget", targetId="tab-a", flatten=True)))["result"]["sessionId"]
        in_switch, resume_switch = asyncio.Event(), asyncio.Event()
        send = d.cdp.send_raw

        async def stall_enable(method, params=None, session_id=None):
            if method == "Network.enable" and session_id == sid_a and not d.owners["a"].lock.locked() and not in_switch.is_set():
                in_switch.set()
                await resume_switch.wait()
            return await send(method, params, session_id)

        d.cdp.send_raw = stall_enable
        first = asyncio.create_task(d.handle(meta("a", "set_session", target_id="tab-a", session_id=sid_a)))
        await in_switch.wait()
        second = await d.handle(meta("a", "set_session", target_id="tab-a", session_id=sid_b))
        assert second["session_id"] == sid_b
        resume_switch.set()
        first_res = await first
        assert first_res["session_id"] == sid_b
        assert sid_a in d.cdp.stale and sid_a not in d.session_owner

    asyncio.run(go())


def test_failed_detach_keeps_retiring_session_blocked_until_sweep_retries():
    d = _daemon(("tab-a", "https://a.example/"))

    async def go():
        old = (await d.handle(meta("a", "switch_tab", target_id="tab-a")))["session_id"]
        incoming = (await d.handle(cmd("a", "Target.attachToTarget", targetId="tab-a", flatten=True)))["result"]["sessionId"]
        fail_once = {"fail": True}
        send = d.cdp.send_raw

        async def flaky_detach(method, params=None, session_id=None):
            if method == "Target.detachFromTarget" and params.get("sessionId") == old and fail_once["fail"]:
                fail_once["fail"] = False
                raise RuntimeError("transient detach timeout")
            return await send(method, params, session_id)

        d.cdp.send_raw = flaky_detach
        switched = await d.handle(meta("a", "set_session", target_id="tab-a", session_id=incoming))
        assert switched["session_id"] == incoming
        assert old in d.retiring_sessions and d.session_owner.get(old) == "a"
        assert old not in d.cdp.stale
        assert await d.handle({**cmd("a"), "session_id": old}) == {"error": "Session with given id not found"}

        await d.sweep()
        assert old in d.cdp.stale
        assert old not in d.retiring_sessions and old not in d.session_owner

    asyncio.run(go())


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
