# X: read timelines and replies from the page's own GraphQL responses

Tested signed out on public profile and post pages, December 2026. Signed-in pages were not tested. They may still return the older payload shape in the table below, which is listed from memory, so read both.

Capturing the JSON that the page fetches gives full text, counts, media and links. DOM scraping loses rows, because the timeline removes off-screen posts.

## Capture

Hook `fetch` and `XMLHttpRequest` with `Page.addScriptToEvaluateOnNewDocument` before you navigate. Keep each response whose URL matches `/graphql/<hash>/<OperationName>`, then read the saved list from the page after each scroll.

- **Do not match exact operation names.** They change. The profile timeline was `UserTweets` and is now `UserOriginalsTimeline`. Match loosely, then confirm that the body contains an `instructions` array.
- **Do not hardcode the hash.** It changes with deployments. Capturing avoids it, and avoids building the request headers.
- `TweetDetail` holds a post with its replies. `TweetResultByRestId` holds only the post.

## Background tab

`Target.createTarget` with `background=True`, plus `Emulation.setFocusEmulationEnabled` on that session, makes `document.visibilityState` report `visible`. Pages load without taking the user's focus.

## Payload shape

Find `instructions` anywhere in the body, because the path above it differs by operation. Entry IDs use `entryId` or `entry_id`.

- `tweet-<id>`: one post, at `content.itemContent.tweet_results.result`.
- `conversationthread-<id>`: replies, at `content.items[].item.itemContent.tweet_results.result`.

| Field | Newer shape | Older shape |
|---|---|---|
| Text | `details.full_text` | `legacy.full_text` |
| Long text | `note_tweet.note_tweet_results.result.text` | same |
| Time | `details.created_at_ms` | `legacy.created_at` |
| Counts | `counts.favorite_count` | `legacy.favorite_count` |
| Media | `media_entities2` | `legacy.extended_entities.media` |
| Links | `url_entities` | `legacy.entities.urls` |
| Handle | `core.user_results.result.core.screen_name` | `core.user_results.result.legacy.screen_name` |
| Quoted post | `quoted_tweet_results.result` | `quoted_status_result.result` |

## Traps

- `full_text` is cut short on long posts. Prefer `note_tweet` when it is present.
- Post IDs exceed JavaScript's safe integer range. Keep them as strings in the page.
- Signed out, a profile shows about five posts and then a login wall. `/i/bookmarks` redirects to `/i/jf/onboarding/web?...&mode=login`.
- `pbs.twimg.com` returns 403 to Python's default `urllib` user agent. Send a browser-style one.
