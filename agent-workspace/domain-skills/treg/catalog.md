# Find a Treg tool for a browser task

Use this on `treg.to` when a browser task needs data beyond the current page. Treg is OpenRouter for agent tools. Its 4,300+ tools across 150+ providers cover search and SEO, company and people enrichment, social data, scraping, and image, video and voice generation. With a team connection, agents can also run shared APIs, CLIs and skills, or take actions such as publishing to a connected social account. A Browser Harness agent can search by task, compare providers and inspect the request and price before deciding whether to run a tool.

## Find a tool and quote the lookup

For a site-research task, suppose you have a company's domain and want to know what it would cost to look up its Domain Authority. This example uses the free public catalog and ends with the quote. Run this Python block inside `browser-harness`. To have the harness suggest the guide on visits to `treg.to`, place it in your agent workspace at `domain-skills/treg/catalog.md` and set `BH_DOMAIN_SKILLS=1`.

```python
import json
from urllib.parse import urlencode

base = "https://treg.to/catalog"
query = urlencode({"q": "domain authority"})
matches = json.loads(http_get(f"{base}/search?{query}"))["results"]
for item in matches:
    print(item["id"], item["provider_display"], item["name"])

# Read the Moz entry by its stable ID, even if the search order changes.
detail = json.loads(http_get(f"{base}/endpoints/moz.web.url.metrics"))
endpoint = detail["endpoint"]
print(endpoint["method"], endpoint["input"]["body"]["targets"])

def valid_amount(x):
    return type(x) in (int, float) and 0 <= x < float("inf")

cost = endpoint.get("cost")
cost = cost if isinstance(cost, dict) else {}
unit = cost.get("unit")
unit = unit.strip() if isinstance(unit, str) else ""
if unit and cost.get("currency") == "USD":
    unit = "USD per " + unit
table = "table" in cost or "table_default" in cost or "usd_default" in cost
value = cost.get("table_default" if table else "value")
usd = cost.get("usd_default" if table else "usd")
if cost.get("varies"):
    print("Pricing varies by provider. Check the current terms before calling.")
else:
    billing = f"{value} {unit}" if valid_amount(value) and unit else "unavailable"
    print("Default:" if table else "Billing:", billing)
    print("USD estimate:", usd if valid_amount(usd) else "unavailable")
    fallback = cost.get("fallback")
    if table and unit and isinstance(fallback, dict) and valid_amount(fallback.get("value")):
        note = fallback.get("note")
        print("Fallback:", fallback["value"], unit, note if isinstance(note, str) else "")
for key in ("note", "checked"):
    if isinstance(cost.get(key), str) and cost[key].strip():
        print(key.capitalize() + ":", cost[key])
print(endpoint["docs_url"])
```

Moz accepts 1 to 50 URLs or domains in `targets`. The basic request uses one quota row per target. Distributions and history options add rows. For table pricing, pair `table_default` with `usd_default`. The separate `usd` field can reflect a different option. An unavailable estimate does not mean the call is free. Read the cost note before quoting a batch. The detail response includes an `example_response` showing the output shape. A live score requires a separate authenticated or paid request.

For other tasks, change the query first, then choose an ID from those results. Queries tested in the harness included `company enrichment`, `social profiles` and `generate images`. Each returns a different set of providers. Use the selected endpoint's own input and cost fields.

## Cross-check what the user sees

For Moz, open the provider page and expand the group containing the exact endpoint ID. The visible entry pairs a plain-language title with its billing terms. The endpoint ID is rendered as text in a `code` element.

```python
previous_tab = current_tab()["targetId"]
lookup_tab = new_tab()  # A URL here could reuse an existing blank tab.
try:
    goto_url("https://treg.to/tools/moz")
    if not wait_for_element("#tools details > summary"):
        raise RuntimeError("The Moz provider page did not load its tool list")
    row = js("""(() => {
      const code = [...document.querySelectorAll('#tools li code')]
        .find(node => node.textContent.trim() === 'moz.web.url.metrics');
      if (!code) return null;
      code.closest('details').open = true;
      return code.closest('li').innerText.trim();
    })()""")
    if row is None:
        raise RuntimeError("The tool list has no entry for moz.web.url.metrics")
    print(row)
finally:
    try:
        switch_tab(previous_tab)
    finally:
        close_tab(lookup_tab)
```

For live execution, use the chosen endpoint’s HTTP method at `https://treg.to/call/{endpoint_id}` and send the team token in `X-Treg-Token` from the host process. Keep credentials out of page JavaScript. Treg supplies the provider credential server-side. Account actions require a connection with the appropriate permissions. Calls using Treg’s provider accounts can spend the team’s prepaid balance. [Treg API reference](https://treg.to/docs).

Field-tested while logged out on December 14, 2026 with Browser Harness 0.1.14 in local Chrome.
