# Polarsteps — trip data

## URL patterns
- Trip page: `https://www.polarsteps.com/<username>/<tripId>-<slug>` (`?mode=track` for the map view).

## Private API
- The page loads the whole trip from `GET https://api.polarsteps.com/trips/<tripId>`, a JSON document of about 0.5 MB.
- A plain `fetch()` of that URL from the page, or `curl`, returns **404** (Flask's HTML 404), even when the user is logged in. The app's own request carries extra auth that a hand-made request does not. So don't rebuild the request: capture the app's response.
  ```python
  cdp("Network.enable", maxResourceBufferSize=50_000_000, maxTotalBufferSize=200_000_000)
  drain_events(); cdp("Page.reload"); wait(8)
  rid = next(e["params"]["requestId"] for e in drain_events()
             if e.get("method") == "Network.responseReceived"
             and e["params"]["response"]["url"].endswith("/trips/<tripId>"))
  body = cdp("Network.getResponseBody", requestId=rid)["body"]
  ```
- The paths `www.polarsteps.com/api/trips/<id>` and `?include=steps` also appear in the network log, but return 404 to `fetch`.

## Response shape
- Top level: `name`, `start_date` / `end_date` (UTC; a trip that starts at local midnight in Europe shows the previous day, e.g. `…T22:00:00+00:00`), `total_km`, `timezone_id`, `user`, `trip_buddies`, `steps`.
- The steps are in `steps`, **not** `all_steps`. Each step has `display_name`, `start_time`, `location{lat,lon,locality,name}`, `description`, `timezone_id` and `media[]`.
- `media[]` item: `type` (0 = photo; anything else is video), `uuid`, `large_thumbnail_path` (960×1280 JPEG on `media.prod.polarsteps.com`), `small_thumbnail_path`, `path` / `cdn_path` (full resolution on `polarsteps.s3.amazonaws.com`), `full_res_width`/`height`, `lat`/`lon`.

## Traps
- `large_thumbnail_path` URLs are public and work without cookies (hotlinking, `http_get`, `<img>` on another origin).
- Full-resolution `path` / `cdn_path` URLs return **403** without auth, even after you change the host to `media.prod.polarsteps.com`. Use the large thumbnail when you need the image outside polarsteps.com.
- `media[].taken_time` is often `null`, so photo order within a step comes only from `order`.
