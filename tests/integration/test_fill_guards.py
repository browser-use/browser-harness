"""Real key dispatch against local fields with synchronous focus handlers."""
import json

from .test_network_idle import harness


def test_fill_rejects_readonly_and_stops_on_redirect(harness):
    cases = json.loads(harness("""
import json
new_tab('data:text/html,<input id=p value=keep><input id=t value=old>')
wait_for_load()
cases = {}
for key in ['readonly', 'a', 'Backspace', 'x', 'y']:
    js(f'''
        p.value = 'keep'; p.focus(); p.select();
        t.value = 'old'; t.readOnly = '{key}' === 'readonly';
        t.onkeydown = event => {{ if (event.key === '{key}') p.focus() }};
        window.events = [];
        p.oninput = () => events.push('stray input');
        t.className = 'active'; p.className = '';
        p.onfocus = () => {{t.className = ''; p.className = 'active'}};
        t.onchange = e => {{if (!e.isTrusted) events.push('change')}};
        void 0
    ''')
    try:
        fill_input('.active', 'xy')
    except RuntimeError as exc:
        cases[key] = [str(exc), js('[p.value, t.value, events]')]
print(json.dumps(cases))
"""))
    for key, value in [('readonly', 'old'), ('a', 'old'), ('Backspace', 'old'), ('x', ''), ('y', 'x')]:
        error, (previous, target, events) = cases[key]
        assert ('read-only' if key == 'readonly' else 'lost focus') in error
        assert previous == 'keep'
        assert target == value
        assert events == []


def test_fill_preserves_editors_and_framework_events(harness):
    result = json.loads(harness("""
import json
new_tab('data:text/html,<textarea id=t>old</textarea><div id=d contenteditable>old</div>')
wait_for_load()
fill_input('#d', 'edit')
fill_input('#t', 'start')
js("window.events=[]; for (const name of ['keydown','input','keyup','change']) t.addEventListener(name, e=>events.push([name,e.isTrusted]))")
fill_input('#t', '!', clear_first=False)
print(json.dumps(js('[d.textContent, t.value, events]')))
"""))
    assert result == ['edit', 'start!', [
        ['keydown', True], ['input', True], ['keyup', True], ['input', False], ['change', False],
    ]]


def test_failed_backspace_releases_delete_guard(harness):
    assert harness("""
from unittest.mock import patch
from browser_harness import helpers

new_tab('data:text/html,<input id=p value=keep><input id=t value=old>')
wait_for_load()
with patch.object(helpers, 'press_key', side_effect=RuntimeError('dispatch failed')):
    try:
        fill_input('#t', 'xy')
    except RuntimeError as exc:
        assert str(exc) == 'dispatch failed'
    else:
        raise AssertionError('expected dispatch failure')
js("p.focus(); p.setSelectionRange(4, 4)")
press_key('Backspace')
print(js('p.value'))
""") == 'kee'
