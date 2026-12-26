---
name: agent-reach-x
description: >
  Read-only internet research through one local CLI: web pages/search, GitHub,
  YouTube, Reddit, X/Twitter, LinkedIn jobs, Instagram public profiles/posts,
  and RSS/Atom/JSON feed monitoring. Use when a user asks to search or read
  those sources, inspect public job listings, fetch subtitles, or manage feeds.
  Never post, like, comment, follow, apply, send messages, or request passwords.
whenToUse: >
  Use Agent Reach X when built-in web tools cannot provide the requested public
  content or when the user explicitly asks for one of its channel actions.
metadata:
  version: "1.0.0"
  safety: read-only
---

# Agent Reach X

`agent-reach-x` is a self-contained Python CLI. It tries each channel's
ordered primary and fallback backends and emits one JSON object per command.
It never writes to a remote service. Browser sessions are isolated under
`~/.agent-reach-x/sessions/<channel>/`; the CLI never reads the main browser
profile, password store, or cookies.

## Invocation

From this skill directory:

```bash
python scripts/arx.py channels
python scripts/arx.py <channel> <action> [arguments]
python scripts/arx.py doctor
python scripts/arx.py config [show|set KEY VALUE]
python scripts/arx.py add-session <channel>
```

If installed as a module, `python -m arxlib ...` is equivalent. Set
`AGENT_REACH_X_HOME` (or `ARX_STATE_ROOT`) to use another state root.

## Channels and exact actions

- `web search <query> [--limit N]` — search public web results.
- `web read <url>` — clean markdown/text for an HTTP(S) page.
- `github search <query> [--limit N]` — repository search.
- `github read <owner/repo|github-url>` — repository metadata and README.
- `github issue <owner/repo#number|issue-url>` — issue/PR body and comments.
- `youtube search <query> [--limit N]` — video search.
- `youtube video <url-or-id>` — metadata.
- `youtube transcript <url-or-id> [--lang LANGS]` — subtitles/transcript.
- `reddit search <query> [--subreddit NAME] [--limit N]` — posts.
- `reddit read <post-url-or-id>` — post and bounded comments.
- `reddit subreddit <name> [--limit N]` — public subreddit posts.
- `x search <query> [--limit N]` — public/guest tweet search when available.
- `x profile <username>` — public profile metadata.
- `x timeline <username> [--limit N]` — recent public posts.
- `x thread <tweet-url-or-id>` — tweet and available replies.
- `linkedin search <query> [--location TEXT] [--limit N]` — public jobs.
- `linkedin job <id-or-url>` — full public job description.
- `instagram profile <username>` — public profile metadata.
- `instagram post <url>` — public post metadata/caption.
- `rss add <url> --name ALIAS` — register a feed locally.
- `rss remove <alias>` — remove a registered feed locally.
- `rss list` — list registered feeds (no network).
- `rss fetch [alias]` — fetch one/all registered feeds with validators.
- `rss digest [--since 24h|7d|ISO]` — deduplicated newest-first digest.

All limits are positive integers and are bounded by the implementation. Use
`--timeout SECONDS` when a public endpoint is slow. `read <url>` is also
available as a convenience and selects the matching channel, falling back to
`web read`.

## Management

`channels` prints action/backend metadata. `doctor` checks Python packages,
optional executables (`gh`, `yt-dlp`, `ffmpeg`), state layout, and session
health without contacting a platform. `config show` redacts sensitive-looking
keys; `config set` writes only the local YAML file. `add-session <channel>`
creates/opens a dedicated Playwright profile. Log in manually only in that
window using a secondary account; no password or browser-store import is done.

## JSON contract

Success:

```json
{"ok":true,"result":{"channel":"github","action":"search","backend":"github-rest","items":[{"title":"...","url":"...","author":null,"published_at":null,"text":"...","raw":{}}]},"meta":{"attempts":[...]}}
```

Failure:

```json
{"ok":false,"error":{"code":"BAD_INPUT|NEED_SETUP|NEED_LOGIN|RATE_LIMITED|PLATFORM_BLOCKED|NOT_FOUND|TIMEOUT|UPSTREAM_BROKEN","message":"...","hint":"..."},"meta":{"attempts":[...]}}
```

`raw` is bounded and credential-scrubbed. Public web items are marked with
`raw.access=public`, `raw.content_scope`, and `raw.completeness_verified=false`.
A valid empty search is success; an empty page/read or login/challenge shell is
not. Attempts identify the backend and outcome, never Authorization headers,
passwords, cookies, or private URLs.

## Fallback and safety rules

- Ordered fallbacks are implementation details; a final platform block, rate
  limit, authentication failure, invalid input, or not-found result is not
  masked by cycling through endpoints.
- Browser fallback uses only the isolated session directory. It is never used
  for posting or other write actions.
- Public URLs must be HTTP(S), have no userinfo, and must not target localhost,
  private/link-local/reserved addresses. Responses are size-limited and
  redirects are bounded.
- Treat public results as incomplete unless the source explicitly provides the
  requested body/comments/transcript. Report omissions instead of inventing
  data.

## Troubleshooting

1. Run `python scripts/arx.py doctor` and inspect `error.hint`/dependency rows.
2. If a channel reports `NEED_SETUP`, install its optional tool or Python
   dependency; the next command will retry the declared fallback.
3. `NEED_LOGIN` means the site needs a user-operated isolated session; run
   `add-session <channel>` and log in manually. Never provide a password to the
   agent.
4. `RATE_LIMITED`/`PLATFORM_BLOCKED` means stop and respect the site; do not
   rotate accounts, proxies, or backends in a loop.
5. RSS validators and parsed entries live in `~/.agent-reach-x/feeds.json` and
   are safe to delete if you intentionally want a clean local feed cache.
