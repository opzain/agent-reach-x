# Agent Reach X — project description

**Agent Reach X** is a self-contained, read-only internet research skill and
DeepSeek Harness plugin. It puts eight public data sources — web search and
page reads, GitHub, YouTube, Reddit, X/Twitter, LinkedIn jobs, Instagram public
content, and RSS/Atom/JSON feeds — behind one local command-line interface with
ordered fallbacks, a single JSON envelope, and strict read-only safety.

## One-line description (for GitHub)

> Read-only internet research through eight channels behind one local CLI and
> DeepSeek Harness plugin — ordered fallbacks, JSON envelopes, strict read-only
> safety. Made by Syed Zainuddin (@opzain).

## What it does

- Searches and fetches public web pages.
- Searches and reads public GitHub repositories, users, and issues.
- Reads YouTube videos, channels, and available captions.
- Reads Reddit posts and subreddit feeds when the public endpoint allows it.
- Reads public X/Twitter profiles and posts through public fallbacks.
- Searches public LinkedIn job listings.
- Reads public Instagram profiles and posts.
- Registers, fetches, caches, and digests RSS/Atom feeds with HTTP validators.

## What it never does

It never posts, likes, comments, follows, applies, sends messages, writes to a
remote service, reads the main browser profile or password store, or asks for
passwords. Write-like actions are rejected in the core router before any
backend runs. All local state lives under `~/.agent-reach-x/` (or a configurable
state root), and optional browser sessions are isolated per channel.

## Architecture at a glance

- **Adapters** — one per channel, each with an ordered list of primary and
  fallback backends. SDKs are optional; every adapter has a dependency-free
  standard-library HTTP/HTML path where the service allows it.
- **Core router** — validates input, enforces the read-only rule, dispatches to
  adapters, and normalizes results into a single JSON envelope.
- **Feed manager** — stores feeds and validators in local `feeds.json` with
  atomic writes and produces deduplicated, newest-first digests.
- **CLI** — `arx` with `channels`, `doctor`, `config`, and `add-session`
  management commands plus `<channel> <action>` routing.
- **DSH bundle** — a DeepSeek Harness plugin that registers the
  `agent_reach_x` Host tool, with locale metadata, an icon, and a detail page.

## Verified status (December 2026)

Working end-to-end: `web`, `github`, `rss`.
Partial: `youtube` (search empty without an API key), `x` (public Nitter
fallback), `linkedin` and `instagram` (public web fallback / public content
only).
Blocked: `reddit` (public endpoint returned HTTP 403).

These limits reflect public endpoints, not hidden failures, and are reported
honestly by the tool.

## Ownership

Created, designed, and owned by **Syed Zainuddin** ([@opzain](https://github.com/opzain)).
Inspired by the architecture of [Panniantong/Agent-Reach](https://github.com/Panniantong/Agent-Reach),
independently built as Agent Reach X.
