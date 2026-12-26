#!/usr/bin/env python3
"""Standalone, local-state RSS/feed manager for Agent Reach X.

The module deliberately keeps its state in one JSON file and only performs
HTTP GET requests.  ``FeedManager(read_only=True)`` can inspect feeds and use
existing cache data without creating, changing, or deleting any local files.
Normal mode allows ``add``/``remove`` and writes state atomically.

Dependencies:
    pip install feedparser httpx

Example:
    manager = FeedManager("~/.agent-reach-x/feeds.json")
    manager.add("https://example.com/feed.xml", title="Example", alias="example")
    result = manager.fetch("<feed id>")
    digest = manager.digest()
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit, urlunsplit

try:  # Use Agent Reach X's shared feeds.json location when packaged.
    from .state import state_paths as _shared_state_paths  # type: ignore
except Exception:  # pragma: no cover - standalone/module-file execution
    _shared_state_paths = None  # type: ignore

try:  # Keep list/read-only inspection usable when optional deps are absent.
    import feedparser  # type: ignore
except ImportError:  # pragma: no cover - exercised only without dependencies
    feedparser = None  # type: ignore

try:  # Keep state-only operations usable when optional deps are absent.
    import httpx  # type: ignore
except ImportError:  # pragma: no cover - exercised only without dependencies
    httpx = None  # type: ignore


__all__ = [
    "Feed",
    "FetchResult",
    "FeedManager",
    "FeedManagerError",
    "DependencyError",
    "FeedNotFoundError",
    "FeedFetchError",
    "ReadOnlyError",
    "main",
]

_STATE_VERSION = 1
_DEFAULT_USER_AGENT = "agent-reach-x-rss/1.0 (+https://example.invalid/agent-reach-x)"


class FeedManagerError(RuntimeError):
    """Base exception for feed-manager failures."""


class DependencyError(FeedManagerError):
    """Raised when the fetch path needs an unavailable dependency."""


class FeedNotFoundError(FeedManagerError):
    """Raised when a feed id or URL is not registered."""


class FeedFetchError(FeedManagerError):
    """Raised when a feed cannot be fetched and no usable cache exists."""


class ReadOnlyError(FeedManagerError):
    """Raised when an operation would write state in read-only mode."""


@dataclass(frozen=True)
class Feed:
    """A registered feed.

    ``alias`` is the local user-facing name used by the Agent Reach X CLI.
    ``title`` remains the optional display title supplied by callers or read
    from a feed.  Older state files may use ``name`` instead of ``alias``.
    """

    id: str
    url: str
    title: Optional[str] = None
    tags: Tuple[str, ...] = ()
    added_at: Optional[str] = None
    alias: Optional[str] = None

    @property
    def name(self) -> Optional[str]:
        """Compatibility alias for callers that use the CLI's ``--name``."""
        return self.alias

    @classmethod
    def from_state(cls, feed_id: str, value: Mapping[str, Any]) -> "Feed":
        tags_value = value.get("tags", ())
        if isinstance(tags_value, str):
            tags = (tags_value,)
        elif isinstance(tags_value, (list, tuple)):
            tags = tuple(str(tag) for tag in tags_value if str(tag).strip())
        else:
            tags = ()
        alias = _text(value.get("alias")) or _text(value.get("name"))
        return cls(
            id=str(feed_id),
            url=str(value.get("url", "")),
            title=_text(value.get("title")),
            tags=tags,
            added_at=_text(value.get("added_at")),
            alias=alias,
        )

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "id": self.id,
            "url": self.url,
            "title": self.title,
            "tags": list(self.tags),
            "added_at": self.added_at,
        }
        if self.alias:
            # Emit both spellings so old integrations and the documented
            # ``rss add --name`` interface can consume the same record.
            result["alias"] = self.alias
            result["name"] = self.alias
        return result


@dataclass
class FetchResult:
    """Parsed feed data plus cache/freshness information."""

    feed: Feed
    title: Optional[str]
    link: Optional[str]
    updated: Optional[str]
    entries: List[Dict[str, Any]] = field(default_factory=list)
    fetched_at: Optional[str] = None
    checked_at: Optional[str] = None
    status_code: Optional[int] = None
    from_cache: bool = False
    not_modified: bool = False
    stale: bool = False
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "feed": self.feed.to_dict(),
            "title": self.title,
            "link": self.link,
            "updated": self.updated,
            "entries": self.entries,
            "fetched_at": self.fetched_at,
            "checked_at": self.checked_at,
            "status_code": self.status_code,
            "from_cache": self.from_cache,
            "not_modified": self.not_modified,
            "stale": self.stale,
            "error": self.error,
        }


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalise_url(url: str) -> str:
    """Validate and canonicalise an HTTP(S) feed URL."""

    value = str(url).strip()
    if not value:
        raise ValueError("feed URL cannot be empty")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ValueError(f"invalid feed URL: {exc}") from exc
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ValueError("feed URL must use http:// or https:// and include a host")
    # Accessing hostname also validates malformed bracketed IPv6 hosts.
    try:
        _ = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid feed URL: {exc}") from exc
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc,
            parts.path or "/",
            parts.query,
            "",  # Fragments are never sent to an HTTP server.
        )
    )


def _feed_id(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _parse_datetime(value: Any) -> Optional[datetime]:
    """Parse ISO-8601, RFC-2822, date, or struct_time values as UTC."""

    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day)
    elif isinstance(value, (tuple, list)) and len(value) >= 6:
        try:
            return datetime.fromtimestamp(calendar.timegm(tuple(value)), timezone.utc)
        except (OverflowError, OSError, TypeError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError, OverflowError):
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_datetime(value: Any) -> Optional[str]:
    parsed = _parse_datetime(value)
    if parsed is None:
        return None
    return parsed.isoformat().replace("+00:00", "Z")


def _entry_datetime(entry: Mapping[str, Any]) -> Optional[datetime]:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = _parse_datetime(entry.get(key))
        if parsed is not None:
            return parsed
    for key in ("published", "updated", "created", "date"):
        parsed = _parse_datetime(entry.get(key))
        if parsed is not None:
            return parsed
    return None


def _entry_timestamp(entry: Mapping[str, Any]) -> float:
    parsed = _entry_datetime(entry)
    return parsed.timestamp() if parsed is not None else 0.0


def _entry_to_dict(entry: Mapping[str, Any]) -> Dict[str, Any]:
    link = _text(entry.get("link"))
    guid = _text(entry.get("id")) or _text(entry.get("guid"))
    title = _text(entry.get("title"))
    identifier = guid or link
    if not identifier:
        identifier = hashlib.sha256(
            json.dumps(dict(entry), sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
    summary = _text(entry.get("summary")) or _text(entry.get("description"))
    author = _text(entry.get("author"))
    published = _iso_datetime(_entry_datetime(entry))
    content: List[Dict[str, Any]] = []
    raw_content = entry.get("content")
    if isinstance(raw_content, (list, tuple)):
        for item in raw_content:
            if isinstance(item, Mapping):
                value = _text(item.get("value"))
                if value:
                    content.append({"type": _text(item.get("type")), "value": value})
    return {
        "id": identifier,
        "title": title,
        "link": link,
        "summary": summary,
        "author": author,
        "published": published,
        "content": content,
    }


def _atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    """Write JSON with a same-directory temp file, fsync, and atomic replace."""

    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(directory)
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary_path), str(path))
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass
        # fsync the directory where supported, so the rename itself is durable.
        if hasattr(os, "O_DIRECTORY"):
            try:
                directory_fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def _empty_state() -> Dict[str, Any]:
    """Return the canonical feeds.json object format."""
    return {"version": _STATE_VERSION, "feeds": {}, "cache": {}}


def _legacy_feed_record(index: int, value: Any) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Convert one legacy list item into a feed record and cache record.

    Early Agent Reach X revisions initialized ``feeds.json`` as ``[]`` and
    stored records as a list.  Accept strings, URL records, and records that
    already contain validator/entry fields; writes migrate to the canonical
    object format without changing the public Feed API.
    """
    if isinstance(value, str):
        record: Dict[str, Any] = {"url": value}
    elif isinstance(value, Mapping):
        record = dict(value)
    else:
        raise FeedManagerError(f"legacy feed entry {index} must be a URL or object")
    url = _text(record.get("url")) or _text(record.get("link"))
    if not url:
        raise FeedManagerError(f"legacy feed entry {index} has no URL")
    canonical = _normalise_url(url)
    record["url"] = canonical
    feed_id = _text(record.get("id")) or _feed_id(canonical)
    cache_keys = {
        "etag",
        "last_modified",
        "fetched_at",
        "last_checked",
        "title",
        "link",
        "updated",
        "entries",
    }
    inline_cache = {
        key: record[key]
        for key in cache_keys
        if key in record
    }
    for key in cache_keys:
        record.pop(key, None)
    record.pop("id", None)
    return feed_id, record, inline_cache


def _normalise_state(value: Any) -> Dict[str, Any]:
    """Load canonical or legacy feeds.json data without writing it."""
    if value is None:
        return _empty_state()
    if isinstance(value, list):
        feeds: Dict[str, Dict[str, Any]] = {}
        cache: Dict[str, Dict[str, Any]] = {}
        for index, item in enumerate(value):
            feed_id, record, inline_cache = _legacy_feed_record(index, item)
            # Keep distinct legacy duplicate URLs instead of silently replacing
            # a registration; add() will deduplicate on the next explicit add.
            base_id = feed_id
            suffix = 2
            while feed_id in feeds and feeds[feed_id].get("url") != record["url"]:
                feed_id = f"{base_id}-{suffix}"
                suffix += 1
            feeds[feed_id] = record
            if inline_cache:
                cache[feed_id] = inline_cache
        return {"version": _STATE_VERSION, "feeds": feeds, "cache": cache}
    if not isinstance(value, Mapping):
        raise FeedManagerError("RSS state must contain an object or legacy list")

    raw_feeds = value.get("feeds", {})
    raw_cache = value.get("cache", {})
    # A transitional object may use a list under ``feeds`` while validators
    # remain at the top level.  Normalize it through the same legacy path.
    if isinstance(raw_feeds, list):
        state = _normalise_state(raw_feeds)
        if isinstance(raw_cache, Mapping):
            state["cache"].update({str(k): dict(v) for k, v in raw_cache.items() if isinstance(v, Mapping)})
        return state
    if not isinstance(raw_feeds, Mapping):
        raise FeedManagerError("RSS state 'feeds' must be an object or list")
    if not isinstance(raw_cache, Mapping):
        raise FeedManagerError("RSS state 'cache' must be an object")
    feeds: Dict[str, Dict[str, Any]] = {}
    for raw_id, raw_record in raw_feeds.items():
        if not isinstance(raw_record, Mapping):
            raise FeedManagerError(f"RSS feed {raw_id!r} must be an object")
        record = dict(raw_record)
        url = _text(record.get("url")) or _text(record.get("link"))
        if not url:
            raise FeedManagerError(f"registered feed {raw_id!r} has no URL")
        record["url"] = _normalise_url(url)
        feeds[str(raw_id)] = record
    cache: Dict[str, Dict[str, Any]] = {
        str(raw_id): dict(raw_cache_value)
        for raw_id, raw_cache_value in raw_cache.items()
        if isinstance(raw_cache_value, Mapping)
    }
    return {
        "version": int(value.get("version", _STATE_VERSION)),
        "feeds": feeds,
        "cache": cache,
    }


class FeedManager:
    """Manage registered feeds and a local conditional-request cache.

    ``read_only=True`` means no local state file is created or changed.  In
    that mode ``list`` and cached ``fetch``/``digest`` remain available; a
    network fetch still uses HTTP GET and never performs a remote write.  The
    normal mode writes feed registrations and cache validators atomically.
    """

    def __init__(
        self,
        state_path: Optional[os.PathLike[str] | str] = None,
        *,
        read_only: bool = False,
        timeout: float = 20.0,
        user_agent: str = _DEFAULT_USER_AGENT,
        max_entries: int = 200,
    ) -> None:
        configured_path = state_path or os.environ.get("AGENT_REACH_X_RSS_STATE")
        if configured_path:
            default_path = Path(configured_path).expanduser()
        elif _shared_state_paths is not None:
            # ``state_paths`` honors AGENT_REACH_X_HOME/ARX_STATE_ROOT and
            # returns the package's documented feeds.json path.
            default_path = Path(_shared_state_paths()["feeds"])
        else:
            default_path = Path.home() / ".agent-reach-x" / "feeds.json"
        self.state_path = default_path
        self.read_only = bool(read_only)
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise ValueError("timeout must be positive")
        self.user_agent = str(user_agent).strip() or _DEFAULT_USER_AGENT
        self.max_entries = max(1, int(max_entries))

    def _load_state(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return _empty_state()
        try:
            with self.state_path.open("r", encoding="utf-8") as handle:
                raw_state = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise FeedManagerError(
                f"cannot read RSS state {self.state_path}: {exc}"
            ) from exc
        return _normalise_state(raw_state)

    def _save_state(self, state: Mapping[str, Any]) -> None:
        if self.read_only:
            raise ReadOnlyError(
                "RSS manager is read-only; local state was not changed"
            )
        _atomic_write_json(self.state_path, state)

    @staticmethod
    def _feed_from_state(feed_id: str, value: Mapping[str, Any]) -> Feed:
        feed = Feed.from_state(feed_id, value)
        if not feed.url:
            raise FeedManagerError(f"registered feed {feed_id!r} has no URL")
        return feed

    def _resolve_feed(self, identifier: str, state: Optional[Mapping[str, Any]] = None) -> Feed:
        state = state or self._load_state()
        feeds = state.get("feeds", {})
        key = str(identifier).strip()
        if key in feeds and isinstance(feeds[key], Mapping):
            return self._feed_from_state(key, feeds[key])
        try:
            canonical = _normalise_url(key)
        except ValueError:
            canonical = None
        for feed_id, value in feeds.items():
            if not isinstance(value, Mapping):
                continue
            feed = self._feed_from_state(str(feed_id), value)
            if canonical and feed.url == canonical:
                return feed
            # Aliases are intentionally local-only and are compared
            # case-insensitively.  ``title`` is also accepted for compatibility
            # with the CLI's historical ``add(..., title=name)`` call.
            names = (feed.alias, feed.name, feed.title)
            if any(candidate and candidate.casefold() == key.casefold() for candidate in names):
                return feed
        raise FeedNotFoundError(f"feed id, alias, or URL not registered: {identifier}")

    def add(
        self,
        url: str,
        *,
        title: Optional[str] = None,
        alias: Optional[str] = None,
        name: Optional[str] = None,
        tags: Iterable[str] = (),
    ) -> Feed:
        """Register a feed locally; no network request is made.

        ``alias`` and ``name`` are synonyms.  ``title`` remains supported for
        the existing public API and is used as an alias when no explicit alias
        is supplied, matching the CLI's ``rss add URL --name ALIAS`` behavior.
        """

        if self.read_only:
            raise ReadOnlyError("cannot add a feed in read-only mode")
        canonical = _normalise_url(url)
        clean_title = _text(title)
        clean_alias = _text(alias) or _text(name) or clean_title
        clean_tags = tuple(
            dict.fromkeys(str(tag).strip() for tag in tags if str(tag).strip())
        )
        state = self._load_state()
        feeds = state["feeds"]
        # Avoid ambiguous local aliases.  An existing feed may be updated with
        # its own alias, but a new alias cannot silently point at another URL.
        if clean_alias:
            for existing_id, value in feeds.items():
                if not isinstance(value, Mapping):
                    continue
                existing_alias = _text(value.get("alias")) or _text(value.get("name"))
                if existing_alias and existing_alias.casefold() == clean_alias.casefold():
                    existing_url = _text(value.get("url"))
                    if existing_url and existing_url != canonical:
                        raise ValueError(f"feed alias already exists: {clean_alias}")
        for existing_id, value in feeds.items():
            if isinstance(value, Mapping) and value.get("url") == canonical:
                existing = self._feed_from_state(str(existing_id), value)
                updated = dict(value)
                changed = False
                if clean_title is not None and clean_title != existing.title:
                    updated["title"] = clean_title
                    changed = True
                if clean_alias is not None and clean_alias != existing.alias:
                    updated["alias"] = clean_alias
                    changed = True
                if clean_tags and clean_tags != existing.tags:
                    updated["tags"] = list(clean_tags)
                    changed = True
                if changed:
                    feeds[str(existing_id)] = updated
                    self._save_state(state)
                    return self._feed_from_state(str(existing_id), updated)
                return existing
        feed_id = _feed_id(canonical)
        # Extremely unlikely hash collision: keep the id deterministic while
        # ensuring we never replace another URL's registration.
        suffix = 2
        while feed_id in feeds and feeds[feed_id].get("url") != canonical:
            feed_id = f"{_feed_id(canonical)}-{suffix}"
            suffix += 1
        record = {
            "url": canonical,
            "title": clean_title,
            "alias": clean_alias,
            "tags": list(clean_tags),
            "added_at": _utc_now(),
        }
        feeds[feed_id] = record
        state["cache"].setdefault(feed_id, {})
        self._save_state(state)
        return self._feed_from_state(feed_id, record)

    def remove(self, identifier: str) -> Feed:
        """Remove a feed and its local cache; never contacts the feed server."""

        if self.read_only:
            raise ReadOnlyError("cannot remove a feed in read-only mode")
        state = self._load_state()
        feed = self._resolve_feed(identifier, state)
        state["feeds"].pop(feed.id, None)
        state["cache"].pop(feed.id, None)
        self._save_state(state)
        return feed

    def list(self) -> List[Feed]:
        """Return registered feeds without touching the network."""

        state = self._load_state()
        result = [
            self._feed_from_state(str(feed_id), value)
            for feed_id, value in state["feeds"].items()
            if isinstance(value, Mapping)
        ]
        result.sort(key=lambda item: ((item.title or "").casefold(), item.url))
        return result

    def fetch(
        self,
        identifier: str,
        *,
        force: bool = False,
        allow_stale: bool = True,
    ) -> FetchResult:
        """Fetch one feed and return a FetchResult with entries.

        This is a public wrapper around ``_fetch_one`` so callers can fetch
        a single feed by id, alias, or URL.
        """
        return self._fetch_one(identifier, force=force, allow_stale=allow_stale)

    @staticmethod
    def _cache_result(
        feed: Feed,
        cache: Mapping[str, Any],
        *,
        status_code: Optional[int],
        checked_at: Optional[str],
        not_modified: bool = False,
        stale: bool = False,
        error: Optional[str] = None,
    ) -> FetchResult:
        entries = cache.get("entries", [])
        if not isinstance(entries, list):
            entries = []
        return FetchResult(
            feed=feed,
            title=_text(cache.get("title")) or feed.title,
            link=_text(cache.get("link")),
            updated=_text(cache.get("updated")),
            entries=[item for item in entries if isinstance(item, dict)],
            fetched_at=_text(cache.get("fetched_at")),
            checked_at=checked_at,
            status_code=status_code,
            from_cache=True,
            not_modified=not_modified,
            stale=stale,
            error=error,
        )

    def _fetch_one(
        self,
        identifier: str,
        *,
        force: bool = False,
        allow_stale: bool = True,
    ) -> FetchResult:
        """Fetch one feed with conditional ETag/Last-Modified requests.

        A 304 response returns the cached parsed entries.  If a request fails,
        a cached result is returned as ``stale=True`` when ``allow_stale`` is
        enabled; otherwise ``FeedFetchError`` is raised.  Cache writes are
        skipped entirely in read-only mode.
        """

        state = self._load_state()
        feed = self._resolve_feed(identifier, state)
        cache_value = state["cache"].get(feed.id, {})
        cache: Dict[str, Any] = dict(cache_value) if isinstance(cache_value, Mapping) else {}
        if feedparser is None or httpx is None:
            raise DependencyError("fetch requires both feedparser and httpx")

        request_headers: Dict[str, str] = {"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}
        if not force:
            etag = _text(cache.get("etag"))
            last_modified = _text(cache.get("last_modified"))
            if etag:
                request_headers["If-None-Match"] = etag
            if last_modified:
                request_headers["If-Modified-Since"] = last_modified
        checked_at = _utc_now()
        try:
            with httpx.Client(
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": self.user_agent},
            ) as client:
                response = client.get(feed.url, headers=request_headers)
        except Exception as exc:  # httpx may expose transport-specific errors.
            if allow_stale and cache.get("entries"):
                return self._cache_result(
                    feed,
                    cache,
                    status_code=None,
                    checked_at=checked_at,
                    stale=True,
                    error=str(exc),
                )
            raise FeedFetchError(f"could not fetch {feed.url}: {exc}") from exc

        if response.status_code == 304:
            if not cache.get("entries"):
                # A validator without parsed content is not useful; retry once
                # without validators to recover a complete cache.
                if not force:
                    return self.fetch(identifier, force=True, allow_stale=allow_stale)
                raise FeedFetchError(
                    f"feed {feed.url} returned 304 but no cached entries exist"
                )
            cache["last_checked"] = checked_at
            if not self.read_only:
                state["cache"][feed.id] = cache
                self._save_state(state)
            return self._cache_result(
                feed,
                cache,
                status_code=304,
                checked_at=checked_at,
                not_modified=True,
            )

        try:
            response.raise_for_status()
        except Exception as exc:
            if allow_stale and cache.get("entries"):
                return self._cache_result(
                    feed,
                    cache,
                    status_code=getattr(response, "status_code", None),
                    checked_at=checked_at,
                    stale=True,
                    error=str(exc),
                )
            raise FeedFetchError(
                f"feed {feed.url} returned HTTP {response.status_code}: {exc}"
            ) from exc

        try:
            parsed = feedparser.parse(response.content)
        except Exception as exc:
            if allow_stale and cache.get("entries"):
                return self._cache_result(
                    feed,
                    cache,
                    status_code=response.status_code,
                    checked_at=checked_at,
                    stale=True,
                    error=f"feedparser error: {exc}",
                )
            raise FeedFetchError(f"could not parse {feed.url}: {exc}") from exc

        feed_meta = parsed.get("feed", {}) if isinstance(parsed, Mapping) else {}
        if not isinstance(feed_meta, Mapping):
            feed_meta = {}
        raw_entries = parsed.get("entries", []) if isinstance(parsed, Mapping) else []
        if not isinstance(raw_entries, (list, tuple)):
            raw_entries = []
        entries = [_entry_to_dict(entry) for entry in raw_entries if isinstance(entry, Mapping)]
        entries.sort(key=_entry_timestamp, reverse=True)
        entries = entries[: self.max_entries]
        title = _text(feed_meta.get("title")) or feed.title
        link = _text(feed_meta.get("link"))
        updated = _iso_datetime(
            feed_meta.get("updated_parsed")
            or feed_meta.get("published_parsed")
            or feed_meta.get("updated")
            or feed_meta.get("published")
        )
        fetched_at = _utc_now()
        response_etag = _text(response.headers.get("etag"))
        response_last_modified = _text(response.headers.get("last-modified"))
        new_cache: Dict[str, Any] = {
            "etag": response_etag,
            "last_modified": response_last_modified,
            "fetched_at": fetched_at,
            "last_checked": checked_at,
            "title": title,
            "link": link,
            "updated": updated,
            "entries": entries,
        }
        if not self.read_only:
            state["cache"][feed.id] = new_cache
            self._save_state(state)
        return FetchResult(
            feed=feed,
            title=title,
            link=link,
            updated=updated,
            entries=entries,
            fetched_at=fetched_at,
            checked_at=checked_at,
            status_code=response.status_code,
            from_cache=False,
        )

    def digest(
        self,
        identifiers: Optional[Sequence[str]] = None,
        *,
        since: Optional[Any] = None,
        limit_per_feed: int = 20,
    ) -> Dict[str, Any]:
        """Fetch registered feeds and return a deduplicated newest-first digest."""

        if limit_per_feed < 0:
            raise ValueError("limit_per_feed must be zero or greater")
        cutoff = _parse_datetime(since)
        feeds = self.list() if not identifiers else [
            self._resolve_feed(identifier) for identifier in identifiers
        ]
        items: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        for feed in feeds:
            try:
                result = self.fetch(feed.id)
            except FeedManagerError as exc:
                errors.append({"feed_id": feed.id, "url": feed.url, "error": str(exc)})
                continue
            candidates = list(result.entries)
            candidates.sort(key=_entry_timestamp, reverse=True)
            if limit_per_feed:
                candidates = candidates[:limit_per_feed]
            elif limit_per_feed == 0:
                candidates = []
            for item in candidates:
                published = _parse_datetime(item.get("published"))
                if cutoff is not None and (published is None or published < cutoff):
                    continue
                enriched = dict(item)
                enriched["feed_id"] = feed.id
                enriched["feed_url"] = feed.url
                enriched["feed_title"] = result.title or feed.title
                enriched["stale"] = result.stale
                items.append(enriched)

        items.sort(key=_entry_timestamp, reverse=True)
        deduplicated: List[Dict[str, Any]] = []
        seen = set()
        for item in items:
            key = item.get("id") or item.get("link")
            if key in seen:
                continue
            seen.add(key)
            deduplicated.append(item)
        return {
            "generated_at": _utc_now(),
            "feeds": [feed.to_dict() for feed in feeds],
            "items": deduplicated,
            "errors": errors,
        }


def _json_default(value: Any) -> str:
    return str(value)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", help="JSON state path (default: ~/.agent-reach-x/rss-state.json)")
    parser.add_argument("--read-only", action="store_true", help="never create or modify local state")
    parser.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout in seconds")
    subparsers = parser.add_subparsers(dest="command", required=True)

    add_parser = subparsers.add_parser("add", help="register a feed URL")
    add_parser.add_argument("url")
    add_parser.add_argument("--title")
    add_parser.add_argument("--tag", action="append", default=[])

    remove_parser = subparsers.add_parser("remove", help="remove a feed id or URL")
    remove_parser.add_argument("identifier")

    subparsers.add_parser("list", help="list registered feeds")

    fetch_parser = subparsers.add_parser("fetch", help="fetch one feed")
    fetch_parser.add_argument("identifier")
    fetch_parser.add_argument("--force", action="store_true", help="ignore validators")
    fetch_parser.add_argument("--no-stale", action="store_true", help="fail instead of returning stale cache")

    digest_parser = subparsers.add_parser("digest", help="fetch feeds and build a digest")
    digest_parser.add_argument("--feed", dest="identifiers", action="append", default=[])
    digest_parser.add_argument("--since")
    digest_parser.add_argument("--limit-per-feed", type=int, default=20)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    manager = FeedManager(args.state, read_only=args.read_only, timeout=args.timeout)
    try:
        if args.command == "add":
            output: Any = manager.add(args.url, title=args.title, tags=args.tag).to_dict()
        elif args.command == "remove":
            output = manager.remove(args.identifier).to_dict()
        elif args.command == "list":
            output = [feed.to_dict() for feed in manager.list()]
        elif args.command == "fetch":
            output = manager.fetch(
                args.identifier,
                force=args.force,
                allow_stale=not args.no_stale,
            ).to_dict()
        elif args.command == "digest":
            output = manager.digest(
                args.identifiers or None,
                since=args.since,
                limit_per_feed=args.limit_per_feed,
            )
        else:  # argparse's required subparser makes this unreachable.
            parser.error("a command is required")
            return 2
    except (FeedManagerError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "type": type(exc).__name__}), file=sys.stderr)
        return 2
    print(json.dumps(output, ensure_ascii=False, indent=2, default=_json_default))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
