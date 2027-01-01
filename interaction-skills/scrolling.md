# Scrolling

Separate page scroll, nested containers, virtualized lists, and dropdown menus, and identify which element is actually consuming wheel events before scrolling.

## Hidden tabs

`scroll(...)` works on a tab that is not visible: it turns focus emulation on
while the wheel turns, so Chrome draws the tab without bringing it to the front.
A raw `cdp("Input.dispatchMouseEvent", type="mouseWheel", ...)` does not: Chrome
leaves it unanswered there. A timeout is not permission to foreground Chrome:
do not call `activate_tab()`.

If background scrolling still fails, stop and name that exact limitation.
Call `activate_tab()` only when the user explicitly asks to see or visibly
switch to the tab. Do not replace wheel input with custom `Runtime.evaluate`
scrolling or a cross-frame JavaScript walker; those paths change page semantics
and require context the agent does not have.
