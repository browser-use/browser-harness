# Driving Roar over CDP

Roar is a CEF browser (Chromium kernel) for the Mac: a visible, signed-in
browser whose tabs agents drive through its CDP endpoint and its own MCP tool
servers (`roarstudio` and `roarmac`). The daemon already speaks CDP to any
browser through `BU_CDP_URL` / `BU_CDP_WS`; this page points it at Roar.

## Roar's endpoint

- CDP lives on `127.0.0.1:9222`: `GET /json/version` and `GET /json/list`
  describe the browser and its tabs, `PUT /json/new?<url>` opens a tab,
  `GET /json/close/<id>` closes it; every page has a
  `/devtools/page/<id>` WebSocket session.
- The endpoint is token-gated: every HTTP request and every WebSocket upgrade
  needs an `X-Roar-Token` header. A query parameter does not work.
- The token and the browser WebSocket URL live in the newest `*.cdp.json` file
  under `~/Library/Application Support/Roar/agent-mcp/`. Read them fresh each
  session; the browser id changes on every Roar launch:

```bash
cat "$(ls -t "$HOME/Library/Application Support/Roar/agent-mcp/"*.cdp.json | head -1)"
# {"wsEndpoint": "ws://127.0.0.1:9222/devtools/browser/<id>",
#  "wsHeaders": "{\"X-Roar-Token\":\"<token>\"}"}
```

## Point the harness at Roar

Setting either variable makes `BROWSER_KIND` `"cdp"`
(`src/browser_harness/daemon.py`); the daemon then drives Roar's tabs like any
other CDP browser:

```bash
# the HTTP endpoint; the daemon resolves it to a ws URL via /json/version
export BU_CDP_URL="http://127.0.0.1:9222"

# or the browser WebSocket URL straight from wsEndpoint
export BU_CDP_WS="ws://127.0.0.1:9222/devtools/browser/<id>"
```

## The token caveat

Roar wants the `X-Roar-Token` header on both the `/json/version` lookup and the
WebSocket handshake; neither path carries it today:

- `BU_CDP_URL` resolution is a plain `urllib` GET without headers, so Roar
  answers `403` and the daemon reports `permission-blocked`.
- The WebSocket client (`cdp_use.CDPClient`) accepts `additional_headers`, but
  the daemon builds it from the URL alone, so Roar refuses the upgrade.

Both sides can close the gap: a Roar-side option to exempt loopback clients
from the token, or a harness hook that passes an `X-Roar-Token` header through
(the client already supports one). Clients that set headers themselves, such as
page-level sessions and Roar's MCP servers, talk to Roar as-is.
