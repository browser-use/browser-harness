import base64
import json
import os
import time

from browser_harness import helpers, recorder


class _FakeCDP:
    """Stand-in for helpers.cdp that records its calls."""

    def __init__(self, result=None, error=None):
        self.calls = []
        self._result = result
        self._error = error

    def __call__(self, method, **params):
        self.calls.append((method, params))
        if self._error is not None:
            raise self._error
        return self._result


def _screenshot_ok():
    return _FakeCDP(result={"data": base64.b64encode(b"jpeg-bytes").decode()})


def _events(directory):
    lines = (directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_capture_uses_the_screenshot_ipc_timeout(tmp_path, monkeypatch):
    """Frames must get the same budget capture_screenshot() uses.

    On the default 5s IPC timeout every cloud screenshot times out, and the
    handler in _capture swallows it — the recording keeps growing with no
    frames in it.
    """
    cdp = _screenshot_ok()
    monkeypatch.setattr(helpers, "cdp", cdp)
    monkeypatch.setattr(helpers, "js", lambda expression: {})

    recorder._capture(tmp_path, "click_at_xy", (10, 20), {})

    method, params = cdp.calls[0]
    assert method == "Page.captureScreenshot"
    assert params["_response_timeout"] == helpers.SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS
    assert params["_response_timeout"] > helpers.DEFAULT_IPC_RESPONSE_TIMEOUT_SECONDS

    event = _events(tmp_path)[0]
    assert event["frame"] == "0001.jpg"
    assert (tmp_path / "0001.jpg").read_bytes() == b"jpeg-bytes"


def test_dropped_frame_is_recorded_and_never_raises(tmp_path, monkeypatch):
    """A failed screenshot stays non-fatal, but stops being invisible.

    Drives the real IPC timeout rather than a hand-made TimeoutError: _send()
    is what actually raises when a cloud screenshot overruns, and a stand-in
    with a message of its own would hide an empty one on the real exception.
    """

    class _Socket:
        def settimeout(self, _value):
            pass

        def close(self):
            pass

    def _timeout(_conn, _token, _req):
        raise TimeoutError("timed out")

    monkeypatch.setattr(helpers.ipc, "connect", lambda _name, timeout=None: (_Socket(), None))
    monkeypatch.setattr(helpers.ipc, "request", _timeout)
    monkeypatch.setattr(helpers, "js", lambda expression: {})

    recorder._capture(tmp_path, "click_at_xy", (10, 20), {})

    event = _events(tmp_path)[0]
    assert "frame" not in event
    assert not list(tmp_path.glob("*.jpg"))

    detail = event["frame_error"]
    assert detail.startswith("_IPCResponseTimeout: ")
    # The whole point of the key: it has to say what timed out, and for how long.
    assert "Page.captureScreenshot" in detail
    assert f"{helpers.SCREENSHOT_IPC_RESPONSE_TIMEOUT_SECONDS:g}s" in detail


def test_frame_error_stays_useful_for_a_message_less_exception(tmp_path, monkeypatch):
    """Any bare `raise SomeError` must not record a dangling 'SomeError: '."""
    monkeypatch.setattr(helpers, "cdp", _FakeCDP(error=RuntimeError()))
    monkeypatch.setattr(helpers, "js", lambda expression: {})

    recorder._capture(tmp_path, "click_at_xy", (10, 20), {})

    assert _events(tmp_path)[0]["frame_error"] == "RuntimeError: no detail"


def test_each_owner_has_its_own_active_recording(tmp_path, monkeypatch):
    """Agents sharing the default daemon recorded into each other's recording."""
    monkeypatch.setattr(recorder, "_recordings_root", lambda: tmp_path)
    monkeypatch.delenv("BU_NAME", raising=False)
    markers = {}
    for owner in ("agent-a", "agent b/..", None):
        for k in ("BH_OWNER", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            monkeypatch.delenv(k, raising=False)
        if owner:
            monkeypatch.setenv("BH_OWNER", owner)
        markers[owner] = recorder._marker().name

    assert markers == {"agent-a": ".active-default-agent-a", "agent b/..": ".active-default-agent_b___", None: ".active-default"}


def test_auto_is_stale_tracks_events_jsonl_when_frames_are_dropped(tmp_path, monkeypatch):
    """Auto-recording staleness follows events.jsonl, not only JPG frames (#833)."""
    monkeypatch.setenv("BH_RECORD_IDLE", "60")
    rec_dir = tmp_path / "session-1"
    rec_dir.mkdir()
    (rec_dir / "meta.json").write_text(json.dumps({"auto": True}), encoding="utf-8")

    # Fresh auto-recording with neither events nor frames is not stale.
    assert recorder._auto_is_stale(rec_dir) is False

    # Dropped-frame-only recording (no JPGs) becomes stale once events.jsonl ages past the gap.
    events = rec_dir / "events.jsonl"
    events.write_text(json.dumps({"helper": "click_at_xy", "frame_error": "Timeout"}) + "\n", encoding="utf-8")
    stale_ts = time.time() - 120
    os.utime(events, (stale_ts, stale_ts))
    assert recorder._auto_is_stale(rec_dir) is True

    # An older successful JPG must not roll over a recording whose latest dropped-frame action is fresh.
    frame = rec_dir / "0001.jpg"
    frame.write_bytes(b"jpeg-bytes")
    os.utime(frame, (stale_ts, stale_ts))
    fresh_ts = time.time()
    os.utime(events, (fresh_ts, fresh_ts))
    assert recorder._auto_is_stale(rec_dir) is False

    # Explicit recordings never auto-roll even when events.jsonl is stale.
    (rec_dir / "meta.json").write_text(json.dumps({"auto": False}), encoding="utf-8")
    os.utime(events, (stale_ts, stale_ts))
    assert recorder._auto_is_stale(rec_dir) is False


def test_auto_is_stale_falls_back_to_jpg_mtime_without_events_jsonl(tmp_path, monkeypatch):
    """Older or incomplete recordings without events.jsonl still fall back to JPG mtime."""
    monkeypatch.setenv("BH_RECORD_IDLE", "60")
    rec_dir = tmp_path / "session-legacy"
    rec_dir.mkdir()
    (rec_dir / "meta.json").write_text(json.dumps({"auto": True}), encoding="utf-8")
    frame = rec_dir / "0001.jpg"
    frame.write_bytes(b"jpeg-bytes")

    assert recorder._auto_is_stale(rec_dir) is False

    stale_ts = time.time() - 120
    os.utime(frame, (stale_ts, stale_ts))
    assert recorder._auto_is_stale(rec_dir) is True


def test_observe_rolls_over_stale_frameless_auto_recording(tmp_path, monkeypatch):
    """observe() starts a new auto-recording after idle gap even when prior actions dropped frames."""
    monkeypatch.setattr(recorder, "_recordings_root", lambda: tmp_path)
    monkeypatch.setattr(recorder, "_SETTLE_SECONDS", 0)
    monkeypatch.setenv("BH_RECORD", "1")
    monkeypatch.setenv("BH_RECORD_IDLE", "60")
    monkeypatch.setattr(helpers, "cdp", _FakeCDP(error=RuntimeError("no frame")))
    monkeypatch.setattr(helpers, "js", lambda expression: {})

    recorder.observe("click_at_xy", (10, 20), {})
    first_dir = recorder.recording_dir()
    assert first_dir is not None
    assert not list(tmp_path.glob(f"{os.path.basename(first_dir)}/*.jpg"))

    # Age events.jsonl past the idle gap and trigger another action -> must roll over.
    stale_ts = time.time() - 120
    os.utime(os.path.join(first_dir, "events.jsonl"), (stale_ts, stale_ts))
    recorder.observe("click_at_xy", (30, 40), {})
    second_dir = recorder.recording_dir()
    assert second_dir is not None
    assert second_dir != first_dir
    assert len(_events(tmp_path / os.path.basename(first_dir))) == 1
    assert len(_events(tmp_path / os.path.basename(second_dir))) == 1
