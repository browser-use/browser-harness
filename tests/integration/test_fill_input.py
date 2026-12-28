import json

from .test_network_idle import harness


def test_fill_input_does_not_type_into_the_previous_field(harness):
    result = json.loads(harness("""
import json
from urllib.parse import quote

new_tab('data:text/html,' + quote('<input id="previous" value="keep"><input id="target" disabled>'))
wait_for_load()
js("document.querySelector('#previous').focus()")
try:
    fill_input('#target', 'new')
except RuntimeError as exc:
    error = str(exc)
else:
    error = None
js("document.querySelector('#target').disabled = false")
fill_input('#target', 'new')
print(json.dumps({'error': error, 'previous': js("document.querySelector('#previous').value"),
                  'target': js("document.querySelector('#target').value")}))
"""))
    assert result == {
        "error": "fill_input: could not focus element: '#target'",
        "previous": "keep",
        "target": "new",
    }
