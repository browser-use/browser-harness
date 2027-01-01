"""scroll() in a tab behind another one, against a real headless Chrome.

Set BH_TEST_CHROME to a Chrome/Chromium binary (or have one on PATH); skipped otherwise.
"""
import json

from .test_network_idle import harness  # noqa: F401 - the fixture

TALL = "data:text/html,<body style='height:5000px;width:5000px'>"


def test_scroll_moves_a_hidden_tab_and_leaves_it_hidden(harness):  # noqa: F811
    # Chrome never answered the wheel event there: TimeoutError, and the page had not moved.
    r = json.loads(harness(f"""
import json
new_tab({TALL!r}); wait_for_load()
new_tab({TALL!r}); wait_for_load()
before = js("document.visibilityState")
for _ in range(5): scroll(100, 100, dy=100)
scroll(100, 100, dy=0, dx=70)
print(json.dumps({{"before": before, "at": js("[scrollX, scrollY]"), "after": js("document.visibilityState")}}))
"""))
    assert r == {"before": "hidden", "at": [70, 500], "after": "hidden"}


def test_scroll_leaves_the_focus_emulation_of_its_caller_on(harness):  # noqa: F811
    r = json.loads(harness(f"""
import json
new_tab({TALL!r}); wait_for_load()
new_tab({TALL!r}); wait_for_load()
cdp("Emulation.setFocusEmulationEnabled", enabled=True)
before = js("document.visibilityState")
scroll(100, 100, dy=100)
print(json.dumps({{"before": before, "after": js("document.visibilityState"), "focus": js("document.hasFocus()")}}))
"""))
    assert r == {"before": "visible", "after": "visible", "focus": True}
