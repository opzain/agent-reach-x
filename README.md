# Agent Reach X

**A self-contained, read-only internet research skill and DeepSeek Harness (DSH) plugin — eight channels behind one local CLI.**

Created and owned by **Syed Zainuddin** ([@opzain](https://github.com/opzain)).

Agent Reach X gives an AI agent a single, predictable way to reach public information
across the web without ever letting it post, message, apply, or touch credentials.
It is a clean-room, independently built project inspired by the architecture of
[Agent-Reach](https://github.com/Panniantong/Agent-Reach).

> **What is in this repository?** The complete project — the Python skill/CLI
> source and the DeepSeek Harness plugin bundle, plus documentation. No local
> state, browser sessions, feeds cache, or credentials are included.

---

## Why Agent Reach X

Most "browse the web for me" tools fail in two ways: they either silently break
when a site changes, or they ask an agent to hold credentials it should never
see. Agent Reach X is designed around the opposite assumptions:

- **Read-only by construction.** Write-like actions (post, like, comment, follow,
  apply, send, write, delete, …) are blocked before any backend is called.
- **Many backends, ordered fallbacks.** Each channel declares a primary backend
  and zero or more fallbacks; the first one that succeeds wins.
- **One JSON envelope for everything.** Every invocation prints exactly one
  machine-readable object, so an agent can rely on the shape.
- **No credential hunting.** It never reads the main browser profile, the
  password store, cookies, or environment secrets to "just log in".
- **Isolated state.** Everything it remembers lives under `~/.agent-reach-x/`.
- **Honest about limits.** Empty results, blocked endpoints, and unverified
  content are reported, never invented.

---

## The eight channels

| Channel | What it reads | Native actions |
| --- | --- | --- |
| `web` | Public search results and clean page text | `search`, `fetch` |
| `github` | Repositories, users, issues | `search`, `repo`, `user`, `issues` |
| `youtube` | Videos, channels, captions | `search`, `video`, `channel`, `feed` |
| `reddit` | Posts and subreddit feeds | `search`, `feed`, `subreddit`, `profile` |
| `x` | Public X/Twitter profiles and posts | `search`, `profile`, `feed` |
| `linkedin` | Public job listings | `search`, `profile`, `fetch` |
| `instagram` | Public profiles and posts | `search`, `profile`, `feed`, `fetch` |
| `rss` | RSS / Atom / JSON feeds | `list`, `fetch`, `digest` |

The CLI also exposes management commands: `channels`, `doctor`, `config`, and
`add-session <channel>`.

---

## Design highlights

### Ordered fallbacks
Each channel is a small adapter with a list of backends. Provider SDKs are used
when they are installed, and a dependency-free standard-library HTTP fallback is
used when they are not. When a backend is unavailable the next one is tried in
order — but a genuine platform block or authentication failure is surfaced
honestly instead of being masked by endpoint cycling.

### Strict read-only safety
- A denylist of mutating action names is enforced in the core router.
- Only HTTP GET/read requests are made on behalf of channels.
- Sensitive argument names (password, token, cookie, secret, …) are rejected.
- `raw` payloads are bounded and scrubbed for credential-looking keys.
- Optional browser sessions are isolated per channel under
  `~/.agent-reach-x/sessions/`.

### A stable JSON envelope
```json
{"ok": true, "result": {"channel": "web", "action": "search", "items": []},
 "meta": {"api_version": "1", "read_only": true}}
```
```json
{"ok": false, "error": {"code": "RATE_LIMITED", "message": "...", "hint": "..."},
 "meta": {"attempts": ["..."]}}
```

Error codes include `BAD_INPUT`, `NEED_SETUP`, `NEED_LOGIN`, `RATE_LIMITED`,
`PLATFORM_BLOCKED`, `NOT_FOUND`, `TIMEOUT`, and `UPSTREAM_BROKEN`.

### RSS done properly
Feeds are registered locally with an alias and fetched with HTTP validators
(`ETag` / `Last-Modified`), so repeat fetches are cheap. A deduplicated,
newest-first digest is available for monitoring.

---

## Using it

### As an Agent Skill
The skill lives at `.dsh/skills/agent-reach-x/` with a `SKILL.md` describing
every channel action. From that directory:

```bash
python scripts/arx.py channels
python scripts/arx.py web search "reverse engineering tools" --limit 5
python scripts/arx.py github search "reverse engineering tools" --limit 5
python scripts/arx.py github repo alphaSeclab/awesome-reverse-engineering
python scripts/arx.py youtube video <video-id-or-url>
python scripts/arx.py rss list
python scripts/arx.py rss fetch <alias>
python scripts/arx.py rss digest --since 7d
python scripts/arx.py doctor
```

Set `AGENT_REACH_X_HOME` (or pass `--state-root`) to relocate local state.

### As a DeepSeek Harness plugin
Agent Reach X is also packaged as a real DSH bundle. The bundle declares its
patch in `package.json` and registers a single Host plugin that exposes the
`agent_reach_x` tool to the agent:

- display metadata and an icon for the Plugins page,
- a detail page, and
- one callable tool that wraps the local Python CLI.

It was installed into the `desktop` profile through the plugin manager and
verified live in the Harness tool registry.

---

## Live test summary

Tested end-to-end against the topic "reverse engineering tools" (December 2026):

| Channel | Result | Note |
| --- | --- | --- |
| `web` | Working | DuckDuckGo HTML fallback, no API key needed |
| `github` | Working | Public GitHub REST, unauthenticated |
| `rss` | Working | The Hacker News feed fetched; Ghidra blog had a TLS alert |
| `youtube` | Partial | Search returned empty; video/channel need API key or ID |
| `x` | Partial | Works through public Nitter instances; noisy results |
| `linkedin` | Partial | Falls back to public web search |
| `instagram` | Partial | Public profiles/posts only |
| `reddit` | Blocked | Public JSON endpoint returned HTTP 403 |

These are honest limitations of public, unauthenticated endpoints — not hidden
failures. The project reports them as-is and documents them.

---

## Repository layout

```
.
├── README.md
├── DESCRIPTION.md
├── .gitignore
├── .dsh/skills/agent-reach-x/        # the Agent Skill + Python CLI
│   ├── SKILL.md
│   ├── scripts/arx.py
│   ├── arxlib/
│   │   ├── channels.py               # 8 channel adapters + ordered fallbacks
│   │   ├── core.py                   # routing, validation, JSON envelopes
│   │   ├── cli.py                    # argparse CLI
│   │   ├── rss.py                    # feed manager (ETag / Last-Modified)
│   │   ├── state.py                  # local config/state helpers
│   │   ├── __init__.py
│   │   └── __main__.py
│   └── tests/
└── agent-reach-x-plugin/             # DeepSeek Harness bundle
    ├── package.json                  # declares dsh.bundle.patch
    ├── cordis.patch.yml              # loader patch inserting the plugin row
    ├── index.js                      # Host plugin: registers `agent_reach_x`
    ├── locale/en.json, locale/zh.json
    ├── icon.svg
    └── docs/DETAIL.md, docs/preview.svg
```

## Installing from source

Requirements: Python 3.10+ and Node.js (only for the DSH bundle).

```bash
git clone https://github.com/opzain/agent-reach-x.git
cd agent-reach-x

# 1. Python dependencies (optional but recommended — every channel has a stdlib fallback)
pip install httpx beautifulsoup4 feedparser pyyaml

# 2. Run the CLI straight from the clone
python .dsh/skills/agent-reach-x/scripts/arx.py doctor
python .dsh/skills/agent-reach-x/scripts/arx.py web search "reverse engineering tools" --limit 5

# 3. Install the skill: copy .dsh/skills/agent-reach-x into your DSH skills directory
#    (e.g. <workspace>/.dsh/skills/) and reload.

# 4. Install the DSH plugin bundle (from the plugin manager, or link it into your profile)
#    bundle path: ./agent-reach-x-plugin
```

The bundle resolves the CLI relative to its own location
(`../.dsh/skills/agent-reach-x/scripts/arx.py`), so keep the two directories
side by side. Set `AGENT_REACH_X_CLI` to override the CLI path. Local state is
created on demand under `~/.agent-reach-x/` (override with `AGENT_REACH_X_HOME`
or `--state-root`).

## Privacy & security notes

- This repository contains **no credentials, API keys, tokens, cookies, or
  private keys** — and `.gitignore` blocks the usual suspects (`.env`, `*.key`,
  `*.pem`, `sessions/`, local state).
- The CLI never reads the OS password store, browser cookies, or environment
  credentials to authenticate. Optional SDK backends only use values the caller
  explicitly supplies.
- Public URLs are validated: HTTP(S) only, no userinfo, and no localhost /
  private / link-local / reserved addresses.
- Issues and PRs are welcome. Please do not paste secrets into them.

## Repository notes

- The name, design, and implementation belong to **Syed Zainuddin (@opzain)**.
- Architectural inspiration: [Panniantong/Agent-Reach](https://github.com/Panniantong/Agent-Reach).
- The software is read-only research tooling. Use it in accordance with the
  terms of service of each site and with applicable law.

---

*Made by me, Syed Zainuddin — [@opzain](https://github.com/opzain).*
