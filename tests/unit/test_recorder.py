import base64
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, current_thread

import pytest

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


@pytest.mark.parametrize("automatic,prefix", [(True, "session"), (False, "rec")])
def test_same_second_recordings_have_distinct_directories(tmp_path, monkeypatch, automatic, prefix):
    monkeypatch.setenv("BH_RECORD", "1")
    monkeypatch.setattr(recorder, "_recordings_root", lambda: tmp_path)
    monkeypatch.setattr(recorder.ipc, "owner", lambda: current_thread().name)
    monkeypatch.setattr(recorder.time, "strftime", lambda pattern: pattern.split("-%")[0] + "-20300101-120000")
    monkeypatch.setattr(recorder, "_SETTLE_SECONDS", 0)
    monkeypatch.setattr(helpers, "js", lambda expression: {})
    monkeypatch.setattr(helpers, "cdp", _screenshot_ok())
    first = tmp_path / f"{prefix}-20300101-120000"
    both_ready = Barrier(2, timeout=5)
    mkdir = Path.mkdir

    def synchronized_mkdir(path, *args, **kwargs):
        if path == first:
            both_ready.wait()
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", synchronized_mkdir)

    def record():
        if automatic:
            recorder.observe("click_at_xy", (10, 20), {})
        else:
            recorder.start_recording()
        return Path(recorder.recording_dir())

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = [job.result() for job in (pool.submit(record), pool.submit(record))]

    assert {left, right} == {first, first.with_name(first.name + "-2")}
    for directory in (left, right):
        assert [event["frame"] for event in _events(directory)] == ["0001.jpg"]
        assert json.loads((directory / "meta.json").read_text(encoding="utf-8"))["name"] == directory.name
