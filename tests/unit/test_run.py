import os
import sys
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest

from browser_harness import run


def test_stdin_executes_code():
    stdout = StringIO()
    fake_stdin = StringIO("print('hello from stdin')")

    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"), \
         patch("sys.stdin", fake_stdin), \
         patch("sys.stdout", stdout):
        run.main()

    assert stdout.getvalue().strip() == "hello from stdin"


def test_require_existing_daemon_never_auto_starts(monkeypatch):
    monkeypatch.setenv("BH_REQUIRE_EXISTING_DAEMON", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.require_existing_daemon") as mock_require, \
         patch("browser_harness.run.ensure_daemon") as mock_ensure, \
         patch("browser_harness.run.print_update_banner"):
        run.main()

    mock_require.assert_called_once_with()
    mock_ensure.assert_not_called()


def test_c_flag_is_rejected():
    with patch.object(sys, "argv", ["browser-harness", "-c", "print('old path')"]), \
         patch("sys.stdin", StringIO("print('ignored')")):
        try:
            run.main()
        except SystemExit as e:
            assert "browser-harness <<'PY'" in str(e)
        else:
            raise AssertionError("-c should be rejected")


def test_no_args_interactive_stdin_prints_usage():
    fake_stdin = StringIO("")
    fake_stdin.isatty = lambda: True

    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", fake_stdin):
        try:
            run.main()
        except SystemExit as e:
            assert "browser-harness <<'PY'" in str(e)
        else:
            raise AssertionError("interactive no-args invocation should exit with usage")


def test_no_args_empty_stdin_prints_usage():
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("")):
        try:
            run.main()
        except SystemExit as e:
            assert "browser-harness <<'PY'" in str(e)
        else:
            raise AssertionError("empty stdin should exit with usage")


def test_cloud_bootstrap_on_headless_server(monkeypatch):
    """No daemon, no local Chrome, API key + BU_AUTOSPAWN set -> auto-provision cloud daemon."""
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_called_once()


def _autospawn_call(monkeypatch, timeout):
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    if timeout is None:
        monkeypatch.delenv("BU_BROWSER_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("BU_BROWSER_TIMEOUT", timeout)
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_called_once()
    return mock_start.call_args


def test_cloud_bootstrap_forwards_bu_browser_timeout(monkeypatch):
    """BU_BROWSER_TIMEOUT caps the autospawned cloud browser server-side, so a daemon
    that never shuts down stops billing at the cap instead of the API default (60 min)."""
    assert _autospawn_call(monkeypatch, "10").kwargs == {"timeout": 10}


def test_cloud_bootstrap_without_timeout_keeps_api_default(monkeypatch):
    assert _autospawn_call(monkeypatch, None).kwargs == {}


def test_cloud_bootstrap_ignores_invalid_timeout(monkeypatch, capsys):
    for bad in ("0", "241", "1.5", "ten"):
        assert _autospawn_call(monkeypatch, bad).kwargs == {}
        assert "ignoring BU_BROWSER_TIMEOUT" in capsys.readouterr().err


def test_explicit_bu_cdp_url_blocks_cloud_bootstrap(monkeypatch):
    """BU_CDP_URL is documented to override local Chrome discovery (install.md:58-59),
    so it must also block cloud auto-bootstrap. Otherwise start_remote_daemon would
    overwrite BU_CDP_WS in the daemon env and silently bill the user for a cloud
    browser instead of attaching to their explicit endpoint."""
    monkeypatch.setenv("BU_CDP_URL", "http://127.0.0.1:9333")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_not_called()


def test_explicit_bu_cdp_ws_blocks_cloud_bootstrap(monkeypatch):
    """Same precedence guarantee for BU_CDP_WS — install.md:58 promises it overrides
    local Chrome discovery for remote browsers, so cloud auto-bootstrap must defer
    to the explicit WebSocket endpoint the caller already chose."""
    monkeypatch.setenv("BU_CDP_WS", "ws://example.test/devtools/browser/abc")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_not_called()


def test_empty_bu_cdp_url_does_not_block_bootstrap(monkeypatch):
    """An env var set to empty string is conventionally treated as unset; the helper
    must not let `BU_CDP_URL=""` accidentally suppress cloud bootstrap on the headless
    fresh-box path #277 explicitly preserved."""
    monkeypatch.setenv("BU_CDP_URL", "")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_called_once()


def test_bad_stored_cloud_auth_does_not_bootstrap_or_crash(monkeypatch):
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.auth.get_browser_use_api_key", side_effect=run.auth.AuthError("auth file is not valid JSON")), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()

    mock_start.assert_not_called()


def test_both_bu_cdp_url_and_bu_cdp_ws_set_blocks_bootstrap(monkeypatch):
    """When the caller has BOTH endpoints configured (e.g. a parent agent that probes
    BU_CDP_URL first and falls back to a known BU_CDP_WS), bootstrap must still defer
    — the user has been doubly explicit about their intent."""
    monkeypatch.setenv("BU_CDP_URL", "http://127.0.0.1:9333")
    monkeypatch.setenv("BU_CDP_WS", "ws://example.test/devtools/browser/abc")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_not_called()


def test_explicit_endpoint_does_not_break_daemon_alive_short_circuit(monkeypatch):
    """daemon_alive=True must continue to short-circuit auto-bootstrap regardless of
    whether an explicit endpoint is configured — re-using a live daemon was the
    pre-existing fast path and the precedence guard must not regress it."""
    monkeypatch.setenv("BU_CDP_URL", "http://127.0.0.1:9333")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=True), \
         patch("browser_harness.run._local_chrome_listening", return_value=False), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_not_called()


def test_explicit_endpoint_does_not_break_local_chrome_short_circuit(monkeypatch):
    """If a local Chrome is already listening on 9222/9223 the bootstrap must skip
    even when the user *also* set an explicit endpoint pointing somewhere else.
    The auto-bootstrap path is for cloud only; routing between local-default and
    explicit-non-default endpoints is handled later in daemon.py:get_ws_url()."""
    monkeypatch.setenv("BU_CDP_URL", "http://127.0.0.1:9333")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "test-key")
    monkeypatch.setenv("BU_AUTOSPAWN", "1")
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.daemon_alive", return_value=False), \
         patch("browser_harness.run._local_chrome_listening", return_value=True), \
         patch("browser_harness.run.start_remote_daemon") as mock_start, \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"):
        run.main()
    mock_start.assert_not_called()


def test_explicit_cdp_configured_helper_truthy(monkeypatch):
    """Direct unit test of the helper: any non-empty BU_CDP_URL or BU_CDP_WS must
    return True so the bootstrap guard reads as 'caller has been explicit'."""
    for name, value in [
        ("BU_CDP_URL", "http://127.0.0.1:9333"),
        ("BU_CDP_WS", "ws://example.test/devtools/browser/abc"),
        ("BU_CDP_URL", "http://[::1]:9333"),  # IPv6 host
        ("BU_CDP_WS", "wss://cloud.example.com/devtools/browser/x"),  # secure WS
    ]:
        monkeypatch.delenv("BU_CDP_URL", raising=False)
        monkeypatch.delenv("BU_CDP_WS", raising=False)
        monkeypatch.setenv(name, value)
        assert run._explicit_cdp_configured() is True, f"{name}={value!r} should be truthy"


def test_explicit_cdp_configured_helper_falsy(monkeypatch):
    """Helper must return False for unset, empty-string, or both-unset cases —
    those are all 'caller has not chosen an endpoint' from the bootstrap's POV."""
    monkeypatch.delenv("BU_CDP_URL", raising=False)
    monkeypatch.delenv("BU_CDP_WS", raising=False)
    assert run._explicit_cdp_configured() is False, "both unset"
    monkeypatch.setenv("BU_CDP_URL", "")
    assert run._explicit_cdp_configured() is False, "BU_CDP_URL empty string"
    monkeypatch.delenv("BU_CDP_URL", raising=False)
    monkeypatch.setenv("BU_CDP_WS", "")
    assert run._explicit_cdp_configured() is False, "BU_CDP_WS empty string"


def test_local_chrome_listening_rejects_non_chrome():
    """A bare TCP listener on 9222/9223 must not fool the probe — only a real
    /json/version response with a DevTools WebSocket counts as Chrome."""
    with patch("browser_harness.run.urllib.request.urlopen", side_effect=OSError):
        assert run._local_chrome_listening() is False
    for payload in (b"not JSON", b"{}", b"[]", b'{"webSocketDebuggerUrl": ""}', b'{"webSocketDebuggerUrl": 1}'):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = payload
        with patch("browser_harness.run.urllib.request.urlopen", return_value=response) as mock_open:
            assert run._local_chrome_listening() is False
        assert mock_open.call_count == 2


def test_local_chrome_listening_accepts_devtools_response():
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/x"}'
    with patch("browser_harness.run.urllib.request.urlopen", return_value=response) as mock_open:
        assert run._local_chrome_listening() is True
    mock_open.assert_called_once()


def test_cli_doctor_fix_snap_invokes_guide():
    with patch.object(sys, "argv", ["browser-harness", "doctor", "--fix-snap"]), \
         patch("browser_harness.run.run_doctor_fix_snap", return_value=0) as m:
        with pytest.raises(SystemExit) as ei:
            run.main()
    assert ei.value.code == 0
    m.assert_called_once()


def test_cli_doctor_rejects_unknown_flags():
    err = StringIO()
    with patch.object(sys, "argv", ["browser-harness", "doctor", "--bogus"]), patch("sys.stderr", err):
        with pytest.raises(SystemExit) as ei:
            run.main()
    assert ei.value.code == 2
    assert "usage" in err.getvalue().lower()


def test_cli_update_rejects_unknown_flags():
    err = StringIO()
    with patch.object(sys, "argv", ["browser-harness", "--update", "--bogus"]), \
         patch("sys.stderr", err), \
         patch("browser_harness.run.run_update") as m:
        with pytest.raises(SystemExit) as ei:
            run.main()
    assert ei.value.code == 2
    assert "usage" in err.getvalue().lower()
    m.assert_not_called()


@pytest.mark.parametrize("flag,expected_yes", [(None, False), ("-y", True), ("--yes", True)])
def test_cli_update_forwards_yes_flag(flag, expected_yes):
    argv = ["browser-harness", "--update"] + ([flag] if flag else [])
    with patch.object(sys, "argv", argv), \
         patch("browser_harness.run.run_update", return_value=0) as m:
        with pytest.raises(SystemExit) as ei:
            run.main()
    assert ei.value.code == 0
    m.assert_called_once_with(yes=expected_yes)


def test_script_output_ends_with_the_captcha_note():
    stdout = StringIO()
    note = "[Captcha solver running (cloudflare) on https://a.test/ for 3 s. Wait with solve_captcha(); do not reload, navigate or switch tabs.]"
    with patch.object(sys, "argv", ["browser-harness"]), \
         patch("browser_harness.run.ensure_daemon"), \
         patch("browser_harness.run.print_update_banner"), \
         patch("browser_harness.run._captcha_note", return_value=note) as captcha_note, \
         patch("sys.stdin", StringIO("print('hi')")), \
         patch("sys.stdout", stdout):
        run.main()
    captcha_note.assert_called_once_with()
    assert stdout.getvalue() == f"hi\n{note}\n"
    assert "_captcha_note" not in {s["helper"] for s in run._helper_trace}  # not a step of the agent's script


def test_prog_names_the_wrapping_cli(monkeypatch):
    monkeypatch.setenv("BH_CLI_NAME", "")  # restored after the test: main(prog=...) sets it
    monkeypatch.setenv("BH_TELEMETRY", "0")
    stdout, stderr = StringIO(), StringIO()
    with patch.object(sys, "argv", ["browser-use", "--help"]), patch("sys.stdout", stdout):
        run.main(prog="browser-use")
    assert "browser-use --doctor" in stdout.getvalue() and "browser-harness" not in stdout.getvalue()
    with patch.object(sys, "argv", ["browser-use", "skill", "x"]), patch("sys.stderr", stderr), \
         pytest.raises(SystemExit):
        run.main(prog="browser-use")
    assert stderr.getvalue() == "usage: browser-use skill\n"
    with patch.object(sys, "argv", ["browser-use", "doctor", "--fix-snap"]), patch("sys.stdout", stdout), \
         pytest.raises(SystemExit):
        run.main(prog="browser-use")
    assert "browser-use doctor --fix-snap" in stdout.getvalue()


def test_without_prog_the_name_is_browser_harness(monkeypatch):
    monkeypatch.setenv("BH_CLI_NAME", "")  # restored after the test: main(prog=...) sets it
    monkeypatch.setenv("BH_TELEMETRY", "0")
    stdout = StringIO()
    with patch.object(sys, "argv", ["browser-harness", "--help"]), patch("sys.stdout", stdout):
        run.main()
    assert stdout.getvalue() == run.HELP + "\n"



def test_named_local_daemon_becomes_an_owner_when_no_such_daemon_exists(monkeypatch, capsys):
    from browser_harness import run as run_mod
    monkeypatch.setenv("BU_NAME", "gmail1375")
    for k in ("BH_OWNER", "BU_CDP_URL", "BU_CDP_WS", "BH_REQUIRE_EXISTING_DAEMON", "BH_NAMED_LOCAL_DAEMON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: False)

    assert run_mod._alias_named_local_daemon_to_owner() is True
    assert os.environ["BU_NAME"] == "default"
    assert os.environ["BH_OWNER"] == "gmail1375"
    assert capsys.readouterr().err == ""  # said when a script runs, not on import


def test_owner_notice_only_when_a_script_runs_and_under_the_cli_name(monkeypatch, capsys):
    """A host CLI (browser-use) imports run.py for help and doctor too: those print nothing extra, and the
    notice names the command the user typed."""
    monkeypatch.setattr(run, "_owner_alias", "gmail1375")
    monkeypatch.setenv("BH_OWNER", "gmail1375")
    monkeypatch.setenv("BH_TELEMETRY", "0")
    monkeypatch.setenv("BH_CLI_NAME", "")
    with patch.object(sys, "argv", ["x", "--help"]), patch("sys.stdout", StringIO()):
        run.main(prog="browser-use")
    with patch.object(sys, "argv", ["x", "doctor", "--bogus"]), pytest.raises(SystemExit):
        run.main(prog="browser-use")
    assert capsys.readouterr().err == "usage: browser-use doctor [--fix-snap|--json [--require-existing-daemon]]\n"
    with patch.object(sys, "argv", ["x"]), patch("sys.stdin", StringIO("x = 1")), \
         patch("browser_harness.run.ensure_daemon"), patch("browser_harness.run.print_update_banner"):
        run.main(prog="browser-use")
    assert capsys.readouterr().err.startswith("browser-use: BU_NAME=gmail1375 has no browser of its own")
    with patch.object(sys, "argv", ["x"]), patch("sys.stdin", StringIO('start_remote_daemon("r7k2")')), \
         patch("browser_harness.run.start_remote_daemon"), patch("browser_harness.run.print_update_banner"):
        run.main(prog="browser-use")
    assert capsys.readouterr().err == ""  # a cloud start uses no local Chrome


def test_a_name_whose_remote_browser_ended_still_fails_closed(monkeypatch, tmp_path):
    """BU_NAME of a cloud daemon that timed out must keep raising remote-browser-ended, never drive local Chrome."""
    from browser_harness import run as run_mod
    monkeypatch.setenv("BU_NAME", "r7k2")
    for k in ("BH_OWNER", "BU_CDP_URL", "BU_CDP_WS", "BH_REQUIRE_EXISTING_DAEMON", "BH_NAMED_LOCAL_DAEMON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: False)
    monkeypatch.setattr(run_mod._ipc, "read_remote_marker", lambda name: {"kind": "cloud"} if name == "r7k2" else None)

    assert run_mod._alias_named_local_daemon_to_owner() is False
    assert os.environ["BU_NAME"] == "r7k2" and "BH_OWNER" not in os.environ


def test_named_daemon_keeps_its_name_when_it_is_alive_or_remote(monkeypatch):
    from browser_harness import run as run_mod
    monkeypatch.setenv("BU_NAME", "r7k2")
    monkeypatch.delenv("BH_OWNER", raising=False)
    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: True)
    assert run_mod._alias_named_local_daemon_to_owner() is False
    assert os.environ["BU_NAME"] == "r7k2" and "BH_OWNER" not in os.environ

    monkeypatch.setattr(run_mod._ipc, "ping", lambda name, timeout=1.0: False)
    monkeypatch.setenv("BU_CDP_URL", "http://127.0.0.1:9333")
    assert run_mod._alias_named_local_daemon_to_owner() is False
    monkeypatch.delenv("BU_CDP_URL")
    monkeypatch.setenv("BH_NAMED_LOCAL_DAEMON", "1")
    assert run_mod._alias_named_local_daemon_to_owner() is False
    assert os.environ["BU_NAME"] == "r7k2"
