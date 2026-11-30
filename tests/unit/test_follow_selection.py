import asyncio

from browser_harness import daemon


class CDP:
    url = 'ws://user:secret@localhost:9222/devtools/browser/browser-1?token=secret'
    ws = object()

    async def send_raw(self, method, params=None, session_id=None):
        assert method == 'Target.getTargetInfo'
        assert not params
        return {'targetInfo': {'targetId': {'s1': 't1', 's2': 't2'}[session_id], 'type': 'page'}}


def test_explicit_owner_selection_is_isolated(monkeypatch):
    monkeypatch.setenv('BU_VIEWER_SELECTION', '1')
    d = daemon.Daemon()
    d.cdp = CDP()
    for key, tid, sid in [('alice', 't1', 's1'), ('bob', 't2', 's2')]:
        o = d.owner(key)
        o.current, o.tabs[tid] = tid, sid
        d.tab_owner[tid], d.session_owner[sid] = key, key
    async def run():
        a = await d.handle({'meta': 'viewer_selection', 'owner': 'alice'})
        b = await d.handle({'meta': 'viewer_selection', 'owner': 'bob'})
        assert a['target_id'] == 't1' and b['target_id'] == 't2'
        assert a['browser_identity'] == b['browser_identity']
        assert 'secret' not in str(a)
        for owner in (None, '', 'unknown'):
            assert 'error' in await d.handle({'meta': 'viewer_selection', 'owner': owner})
        assert set(d.owners) == {'alice', 'bob'}
    asyncio.run(run())


def setup_bound(monkeypatch):
    monkeypatch.setenv("BU_VIEWER_SELECTION", "1")
    d = daemon.Daemon()
    d.cdp = CDP()
    o = d.owner("alice")
    o.current, o.tabs["t1"] = "t1", "s1"
    d.tab_owner["t1"], d.session_owner["s1"] = "alice", "alice"
    return d, o


def test_disabled_and_auth_guard(monkeypatch):
    d, _ = setup_bound(monkeypatch)
    monkeypatch.delenv("BU_VIEWER_SELECTION")
    assert asyncio.run(d.handle({"meta": "viewer_selection", "owner": "alice"})) == {"error": "disabled"}
    monkeypatch.setattr(daemon.ipc, "expected_token", lambda: "secret")
    assert asyncio.run(d.handle({"meta": "viewer_selection", "owner": "alice"})) == {"error": "unauthorized"}


def test_unattached_and_mismatched_ownership_never_fall_back(monkeypatch):
    d, o = setup_bound(monkeypatch)
    for mutate in (lambda: d.tab_owner.update(t1="bob"), lambda: d.session_owner.update(s1="bob"), lambda: o.tabs.update(t1=None)):
        d.tab_owner["t1"], d.session_owner["s1"], o.tabs["t1"] = "alice", "alice", "s1"
        mutate()
        assert asyncio.run(d.handle({"meta": "viewer_selection", "owner": "alice"})) == {"error": "not_attached"}


def test_selection_rejects_changed_owner_state_and_connection(monkeypatch):
    async def run(change):
        d, o = setup_bound(monkeypatch)
        started, release = asyncio.Event(), asyncio.Event()
        class Delayed(CDP):
            async def send_raw(self, *args, **kwargs):
                started.set()
                await release.wait()
                return await super().send_raw(*args, **kwargs)
        d.cdp = Delayed()
        task = asyncio.create_task(d.handle({"meta": "viewer_selection", "owner": "alice"}))
        await started.wait()
        change(d, o)
        release.set()
        assert "error" in await task
    for change in (lambda d, o: setattr(o, "selection_generation", o.selection_generation + 1),
                   lambda d, o: d.tab_owner.update(t1="bob"),
                   lambda d, o: setattr(d.cdp, "ws", object()),
                   lambda d, o: d.owners.pop("alice")):
        asyncio.run(run(change))


def test_invalid_endpoint_detached_or_wrong_target(monkeypatch):
    d, o = setup_bound(monkeypatch)
    d.cdp.url = "ws://host/private"
    assert asyncio.run(d.handle({"meta": "viewer_selection", "owner": "alice"})) == {"error": "browser_identity_unavailable"}
    class Detached(CDP):
        async def send_raw(self, *args, **kwargs):
            raise RuntimeError("No session with given id")
    d.cdp = Detached()
    assert asyncio.run(d.handle({"meta": "viewer_selection", "owner": "alice"})) == {"error": "not_attached"}
    o.tabs["t1"] = "s2"
    d.session_owner["s2"] = "alice"
    d.cdp = CDP()
    assert asyncio.run(d.handle({"meta": "viewer_selection", "owner": "alice"})) == {"error": "not_attached"}


def test_identity_binds_endpoint_without_exposing_it():
    from browser_harness.cdp_identity import browser_identity
    base = "ws://host:9222/devtools/browser/id"
    assert browser_identity(base) != browser_identity(base + "?token=secret")
    assert browser_identity(base) != browser_identity(base.replace("host", "other"))
    assert browser_identity("ws://host/devtools/browser/id") == browser_identity("ws://HOST:80/devtools/browser/id")
    assert browser_identity("ws://host/devtools/browser/id#fragment") is None


def test_repeated_cancelled_cdp_requests_are_removed():
    class Socket:
        async def send(self, data):
            pass

    async def run():
        client = daemon._PatientCDPClient("ws://localhost")
        client.ws = Socket()
        for _ in range(30):
            try:
                await asyncio.wait_for(client.send_raw("Target.getTargetInfo"), 0.001)
            except TimeoutError:
                pass
            assert client.pending_requests == {}
    asyncio.run(run())


def test_crashed_selection_rejected_until_load_and_other_owner_unaffected(monkeypatch):
    d, _ = setup_bound(monkeypatch)
    o = d.owner("bob")
    o.current, o.tabs["t2"] = "t2", "s2"
    d.tab_owner["t2"], d.session_owner["s2"] = "bob", "bob"
    async def run():
        d._record_event("Target.targetCrashed", {"targetId": "t1"})
        for _ in range(2):
            assert await d.handle({"meta": "viewer_selection", "owner": "alice"}) == {"error": "not_attached"}
        assert (await d.handle({"meta": "viewer_selection", "owner": "bob"}))["target_id"] == "t2"
        d._record_event("Page.loadEventFired", {}, "s1")
        assert (await d.handle({"meta": "viewer_selection", "owner": "alice"}))["target_id"] == "t1"
    asyncio.run(run())


def test_unowned_crash_reloaded_before_attach_recovers_safely(monkeypatch):
    monkeypatch.setenv("BU_VIEWER_SELECTION", "1")
    d = daemon.Daemon()

    class RecoveryCDP(CDP):
        ready = False

        async def send_raw(self, method, params=None, session_id=None):
            if method == "Target.attachToTarget":
                return {"sessionId": "s1"}
            if method == "Runtime.evaluate":
                if not self.ready:
                    raise RuntimeError("target crashed")
                return {"result": {"type": "string", "value": "complete"}}
            if method == "Target.getTargetInfo":
                return await super().send_raw(method, params, session_id)
            return {}

    d.cdp = RecoveryCDP()
    monkeypatch.setattr(d, "_save", lambda: None)
    async def run():
        d._record_event("Target.targetCrashed", {"targetId": "t1"})
        d._record_event("Page.loadEventFired", {}, "unowned-session")
        o = d.owner("alice")
        d._own("alice", "t1")
        await d._session("alice", o, "t1")
        assert await d.handle({"meta": "viewer_selection", "owner": "alice"}) == {"error": "not_attached"}
        d.cdp.ready = True
        assert (await d.handle({"meta": "viewer_selection", "owner": "alice"}))["target_id"] == "t1"
        assert await d.handle({"meta": "viewer_selection", "owner": "bob"}) == {"error": "owner_required_or_unknown"}
    asyncio.run(run())


def test_second_crash_during_unowned_recovery_probe_is_rejected(monkeypatch):
    monkeypatch.setenv("BU_VIEWER_SELECTION", "1")
    d = daemon.Daemon()
    started, release = asyncio.Event(), asyncio.Event()

    class Delayed(CDP):
        async def send_raw(self, method, params=None, session_id=None):
            if method == "Runtime.evaluate":
                started.set()
                await release.wait()
                return {"result": {"value": "complete"}}
            return await super().send_raw(method, params, session_id)

    d.cdp = Delayed()
    async def run():
        d._record_event("Target.targetCrashed", {"targetId": "t1"})
        o = d.owner("alice")
        o.current, o.tabs["t1"] = "t1", "s1"
        d.tab_owner["t1"], d.session_owner["s1"] = "alice", "alice"
        task = asyncio.create_task(d.handle({"meta": "viewer_selection", "owner": "alice"}))
        await started.wait()
        d._record_event("Target.targetCrashed", {"targetId": "t1"})
        release.set()
        assert await task == {"error": "not_attached"}
        assert await d.handle({"meta": "viewer_selection", "owner": "alice"}) == {"error": "not_attached"}
    asyncio.run(run())


def test_crash_during_selection_rejects_inflight_result(monkeypatch):
    async def run():
        d, _ = setup_bound(monkeypatch)
        started, release = asyncio.Event(), asyncio.Event()
        class Delayed(CDP):
            async def send_raw(self, *args, **kwargs):
                started.set()
                await release.wait()
                return await super().send_raw(*args, **kwargs)
        d.cdp = Delayed()
        task = asyncio.create_task(d.handle({"meta": "viewer_selection", "owner": "alice"}))
        await started.wait()
        d._record_event("Target.targetCrashed", {"targetId": "t1"})
        release.set()
        assert await task == {"error": "not_attached"}
    asyncio.run(run())


def test_failed_cdp_send_removes_pending_request():
    class Socket:
        async def send(self, data):
            raise OSError("send failed")
    async def run():
        client = daemon._PatientCDPClient("ws://localhost")
        client.ws = Socket()
        import pytest
        with pytest.raises(OSError, match="send failed"):
            await client.send_raw("Target.getTargetInfo")
        assert client.pending_requests == {}
    asyncio.run(run())
