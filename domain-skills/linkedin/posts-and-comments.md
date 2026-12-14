# LinkedIn: reading posts, comments and activity (logged-in user's Chrome)

Reading only, at human speed: a handful of page views with 2–3 s pauses. Bulk scraping trips LinkedIn's bot detection (HUMAN/PerimeterX) and puts the user's account at risk. Never type into comment boxes, never click Follow or Connect, and close your tab at the end (`cdp("Target.closeTarget", targetId=...)`).

## URL patterns
- Company posts: `/company/<slug>/posts/?feedView=all`. People: `/company/<slug>/people/`. About and website: `/company/<slug>/about/`.
- A member's activity: `/in/<slug>/recent-activity/all/`, `/recent-activity/shares/` (their posts), `/recent-activity/comments/` (posts they commented on, with their comment shown inline).
- Post search: `/search/results/content/?keywords=%22<term>%22&sortBy=%22date_posted%22`.
  - **LinkedIn spell-corrects brand names** ("LockRoom" becomes "locker room").
  - Add `&spellCorrectionEnabled=false`, or click the "Search instead for" link.

## DOM (2026 UI)
- Feed cards no longer carry `data-urn` or `.feed-shared-update-v2`, and there are no `/feed/update/` links on activity pages. Old selectors return nothing.
- The reliable read is `document.body.innerText`. Each card starts with the text "Feed post", so split on it.
- **Finding one post's card:** walk text nodes for a phrase from the post, then go up to the nearest ancestor that contains exactly one `button[aria-label^="Open control menu"]`.
- **Buttons inside a card:**
  - The comment button has `aria-label="Comment"` and the count as its text ("19").
  - The reaction button has `aria-label="Reaction button state: …"`.
  - Clicking the comment button opens "Most relevant" comments.
- **Comments render outside the card container.** Read them from `document.body.innerText`: slice from the post's text to the next "Feed post".
- "Load more comments", "See previous replies" and "See N more comments" are plain text nodes, not buttons, so JS `.click()` on the parent often does nothing. Instead:
  1. Find the text node.
  2. Call `scrollIntoView({block:'center'})` on it.
  3. Read `getBoundingClientRect()` and click the centre with `click(x, y)`.
- Some comments are hidden in "Most relevant" view. The page says so at the bottom.
- Activity pages scroll in the window: `window.scrollBy(0, 1500)` with 2–3 s waits loads more cards.

## Traps
- **Navigating to `/recent-activity/...` often drops the CDP websocket** ("WebSocket connection closed" or "keepalive ping timeout"). To recover:
  1. `restart_daemon()`.
  2. `switch_tab(<your target id>)`.
  3. Check `page_info()['url']`.

  The navigation has usually completed. `current_tab()` can return an empty URL after `switch_tab`; use `page_info()` to confirm where you are.
- Each `browser-harness` run starts a fresh session attached to some tab. Always `switch_tab(<your tab id>)` first and check the URL before any `goto`, so you never navigate the user's tab.
- Clicking a post's header can open the author's profile instead of the post; there is no stable post permalink on activity pages.
