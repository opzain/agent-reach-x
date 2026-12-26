"""Read-only adapters for the Agent Reach X channels.

The module intentionally has no write operations.  Each adapter exposes a small
set of read actions and an ordered list of backends.  Optional SDKs (PyGithub,
PRAW, Tweepy, Instaloader, etc.) are used when installed; every adapter also
has a stdlib HTTP/HTML fallback where the service makes that possible.

Public API
----------
``run_channel(channel, action, args=None, **kwargs)`` is the main entry point
and always returns a list of normalized dictionaries.  ``CHANNEL_ADAPTERS``
and ``CHANNEL_BACKENDS`` expose the registered adapters and their backend
order.  Convenience wrappers such as ``github_search`` are provided for code
that prefers a function per channel.

The adapters only perform GET/read requests.  Posting, likes, comments,
follows, direct messages, and other write actions are rejected by
``run_channel`` before a backend is called.
"""

from __future__ import annotations

import html as _html
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET


# ``core.py``/``http.py`` are used by some Agent Reach X installations.  The
# import is deliberately optional so this file also works as a standalone
# module in a fresh checkout.
try:  # pragma: no cover - the local project may not ship these modules
    from . import http as _project_http  # type: ignore
except Exception:  # pragma: no cover - normal for a standalone checkout
    _project_http = None

try:  # pragma: no cover - see the note above
    from . import core as _project_core  # type: ignore
except Exception:  # pragma: no cover
    _project_core = None


DEFAULT_TIMEOUT = 20.0
DEFAULT_USER_AGENT = "agent-reach-x/1.0 (read-only channel adapter)"


class ChannelError(RuntimeError):
    """Base exception for adapter errors."""


class BackendUnavailable(ChannelError):
    """Raised when an optional backend or a remote read is unavailable."""


class UnsupportedAction(ChannelError):
    """Raised for an action that is not a read-only action."""


Backend = Callable[[Mapping[str, Any]], Any]


# ---------------------------------------------------------------------------
# Small, dependency-free helpers
# ---------------------------------------------------------------------------


def _coerce_args(args: Optional[Mapping[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
    """Return a mutable argument dictionary without mutating caller data."""
    if args is None:
        result: Dict[str, Any] = {}
    elif isinstance(args, Mapping):
        result = dict(args)
    else:
        raise TypeError("channel args must be a mapping or None")
    result.update(kwargs)
    return result


def _limit(args: Mapping[str, Any], default: int = 10, maximum: int = 100) -> int:
    value = args.get("limit", default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _first(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    return None


def _author_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return _text(_first(value, "name", "display_name", "username", "screen_name", "login", "handle", "id"))
    return _text(value)


def _iso_date(value: Any) -> str:
    """Normalize common date values to a string without requiring dateutil."""
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return _text(value.isoformat())
        except Exception:
            pass
    return _text(value)


_RAW_MAX_CHARS = 4096
_RAW_MAX_KEYS = 40
_RAW_MAX_ITEMS = 40
_RAW_SENSITIVE_WORDS = ("password", "passwd", "secret", "token", "cookie", "credential", "authorization", "private_key", "privatekey")


def _bounded_raw(value: Any, *, depth: int = 0) -> Any:
    """Return a small, JSON-safe, credential-redacted raw summary.

    SDK objects and upstream envelopes can be very large (and may contain
    access tokens).  ``raw`` is therefore deliberately bounded by depth,
    collection size, and a final serialized-character limit.
    """
    if depth > 3:
        return "<truncated>"
    if isinstance(value, Mapping):
        result: Dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _RAW_MAX_KEYS:
                result["_truncated_keys"] = True
                break
            key_text = _text(key)[:120]
            if any(word in key_text.lower() for word in _RAW_SENSITIVE_WORDS):
                result[key_text] = "<redacted>"
            else:
                result[key_text] = _bounded_raw(item, depth=depth + 1)
    elif isinstance(value, (list, tuple, set)):
        result = [_bounded_raw(item, depth=depth + 1) for item in list(value)[:_RAW_MAX_ITEMS]]
        if len(value) > _RAW_MAX_ITEMS:
            result.append("<truncated>")
    elif value is None or isinstance(value, (bool, int, float)):
        result = value
    elif isinstance(value, str):
        # Scrub common inline credential forms even when an SDK stores them in
        # a free-form string rather than under a sensitive mapping key.
        scrubbed = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", value)
        scrubbed = re.sub(r"(?i)(\b(?:token|secret|password|passwd|cookie|authorization)\s*[=:]\s*)[^\s&;,]+", r"\1<redacted>", scrubbed)
        result = scrubbed[:_RAW_MAX_CHARS]
        if len(scrubbed) > _RAW_MAX_CHARS:
            result += "..."
    elif hasattr(value, "isoformat"):
        result = _iso_date(value)
    elif hasattr(value, "__dict__"):
        try:
            result = _bounded_raw(vars(value), depth=depth + 1)
        except Exception:
            result = _text(value)[:_RAW_MAX_CHARS]
    else:
        result = _text(value)[:_RAW_MAX_CHARS]

    try:
        encoded = json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))
    except Exception:
        encoded = json.dumps(_text(result)[:_RAW_MAX_CHARS], ensure_ascii=False)
    if len(encoded) > _RAW_MAX_CHARS:
        # Keep the raw field JSON-serializable while guaranteeing the bound.
        return {"truncated": True, "text": encoded[: _RAW_MAX_CHARS - 32] + "..."}
    return result


def normalize_item(raw: Any, channel: str = "", source: str = "") -> Dict[str, Any]:
    """Normalize one backend record to a stable, bounded item dictionary."""
    if isinstance(raw, Mapping):
        record: Mapping[str, Any] = raw
    else:
        record = {"text": _text(raw)}

    identifier = _first(record, "id", "id_str", "guid", "uuid", "key", "full_name", "login", "username")
    title = _first(record, "title", "name", "subject", "full_name")
    body = _first(record, "text", "body", "description", "snippet", "content", "selftext", "summary")
    url = _first(record, "url", "html_url", "permalink", "link", "web_url", "canonical_url")
    author = _first(record, "author", "user", "owner", "creator", "byline", "username", "login")
    published = _first(
        record,
        "published_at",
        "published",
        "created_at",
        "updated_at",
        "date",
        "timestamp",
    )

    title_text = _text(title)
    body_text = _text(body)
    if not body_text and title_text:
        body_text = title_text

    return {
        "id": _text(identifier),
        "channel": _text(channel),
        "source": _text(source or channel),
        "title": title_text,
        "text": body_text,
        "url": _text(url),
        "author": _author_text(author),
        "published_at": _iso_date(published),
        "raw": _bounded_raw(raw),
    }


def _records(value: Any) -> List[Any]:
    """Extract records from common SDK/REST envelopes."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        # A plain item (for example a GitHub user) should remain one item.
        for key in ("items", "results", "entries", "posts", "videos", "tweets", "children"):
            nested = value.get(key)
            if isinstance(nested, (list, tuple)):
                if key == "children":
                    return [item.get("data", item) if isinstance(item, Mapping) else item for item in nested]
                return list(nested)
        data = value.get("data")
        if isinstance(data, list):
            return list(data)
        if isinstance(data, Mapping):
            # Reddit wraps listings as {data: {children: [...]}}; several
            # SDKs also return {data: {items: [...]}}.  Unwrap only known
            # collection envelopes so an ordinary item with a nested data
            # payload is not accidentally split into multiple records.
            nested_records = _records(data)
            if nested_records != [data]:
                return nested_records
        return [value]
    if isinstance(value, (str, bytes)):
        return [value]
    if isinstance(value, Iterable):
        return list(value)
    return [value]


def normalize_items(value: Any, channel: str = "", source: str = "") -> List[Dict[str, Any]]:
    """Normalize a backend result, preserving backend order."""
    return [normalize_item(item, channel=channel, source=source) for item in _records(value)]


def _jsonable(value: Any) -> Any:
    """Convert a small SDK object to a mapping when possible."""
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "data"):
        data = getattr(value, "data")
        if isinstance(data, Mapping):
            return dict(data)
    if hasattr(value, "__dict__"):
        try:
            return {k: v for k, v in vars(value).items() if not k.startswith("_")}
        except Exception:
            pass
    return value


def _headers(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    result = {"User-Agent": DEFAULT_USER_AGENT, "Accept-Language": "en-US,en;q=0.7"}
    if extra:
        result.update({str(k): str(v) for k, v in extra.items()})
    return result


def _safe_public_url(value: Any) -> str:
    """Validate a public HTTP(S) URL before making a read-only request.

    User-supplied URLs must not include credentials or target local/private
    network addresses.  This guard is intentionally conservative and does not
    perform DNS lookups; literal IPs are checked directly and local hostnames
    are rejected by name.
    """
    url = _text(value)
    if not url:
        raise ChannelError("url is required")
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise ChannelError(f"invalid url: {exc}") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ChannelError("url must use http:// or https://")
    if parsed.username or parsed.password:
        raise ChannelError("url userinfo is not accepted")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ChannelError("url host is required")
    if host in {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"} or host.endswith(".local"):
        raise ChannelError("local hostnames are not accepted")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_unspecified or address.is_multicast):
        raise ChannelError("private or reserved network addresses are not accepted")
    return url


_MISSING = object()


def _project_http_call(kind: str, url: str, headers: Mapping[str, str], timeout: float) -> Any:
    """Try a project HTTP helper, if one is available.

    Different Agent Reach X revisions used different helper names.  This
    adapter accepts the common spellings and falls back to stdlib transport if
    no helper or compatible signature exists.
    """
    module = _project_http
    if module is None:
        return _MISSING
    names = (
        ("get_json", "request_json", "fetch_json", "http_json")
        if kind == "json"
        else ("get_text", "request_text", "fetch_text", "http_text")
    )
    for name in names:
        fn = getattr(module, name, None)
        if not callable(fn):
            continue
        try:
            return fn(url, headers=dict(headers), timeout=timeout)
        except TypeError:
            try:
                return fn(url)
            except Exception:
                continue
        except Exception:
            # A helper that exists but cannot reach the service should not
            # prevent the stdlib fallback from being attempted.
            continue
    return _MISSING


def _request_bytes_stdlib(url: str, headers: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT) -> bytes:
    url = _safe_public_url(url)
    request = Request(url, headers=_headers(headers), method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:  # nosec B310 - URL is caller supplied for read-only GET
            return response.read()
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise BackendUnavailable(f"GET {url!r} failed: {exc}") from exc


def _request_text_stdlib(url: str, headers: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT) -> str:
    url = _safe_public_url(url)
    project = _project_http_call("text", url, _headers(headers), timeout)
    if project is not _MISSING:
        if isinstance(project, bytes):
            return project.decode("utf-8", "replace")
        return _text(project)
    body = _request_bytes_stdlib(url, headers=headers, timeout=timeout)
    return body.decode("utf-8", "replace")


def _request_json_stdlib(url: str, headers: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT) -> Any:
    url = _safe_public_url(url)
    project = _project_http_call("json", url, _headers(headers), timeout)
    if project is not _MISSING:
        if isinstance(project, (str, bytes)):
            try:
                return json.loads(project)
            except Exception as exc:
                raise BackendUnavailable(f"invalid JSON returned for {url!r}") from exc
        return project
    text = _request_text_stdlib(url, headers=headers, timeout=timeout)
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise BackendUnavailable(f"invalid JSON returned for {url!r}") from exc


def _request_text_requests(url: str, headers: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT) -> str:
    url = _safe_public_url(url)
    try:
        import requests  # type: ignore
    except Exception as exc:
        raise BackendUnavailable("requests is not installed") from exc
    try:
        response = requests.get(url, headers=_headers(headers), timeout=timeout)
        response.raise_for_status()
        return response.text
    except Exception as exc:
        raise BackendUnavailable(f"GET {url!r} failed: {exc}") from exc


def _request_json_requests(url: str, headers: Optional[Mapping[str, str]] = None, timeout: float = DEFAULT_TIMEOUT) -> Any:
    text = _request_text_requests(url, headers=headers, timeout=timeout)
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise BackendUnavailable(f"invalid JSON returned for {url!r}") from exc


class _DocumentParser(HTMLParser):
    """Tiny HTML metadata/text parser used when BeautifulSoup is absent."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: List[str] = []
        self.text_parts: List[str] = []
        self.meta: Dict[str, str] = {}
        self._in_title = False
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr = {str(k).lower(): (v or "") for k, v in attrs}
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "template"):
            self._skip_depth += 1
        if tag == "title":
            self._in_title = True
        if tag == "meta":
            key = attr.get("property") or attr.get("name") or attr.get("itemprop")
            value = attr.get("content", "")
            if key and value:
                self.meta[key.lower()] = value

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        if tag in ("script", "style", "noscript", "template") and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        clean = " ".join(data.split())
        if not clean:
            return
        if self._in_title:
            self.title_parts.append(clean)
        self.text_parts.append(clean)


def _parse_document(body: str, url: str) -> Dict[str, Any]:
    parser = _DocumentParser()
    try:
        parser.feed(body)
    except Exception:
        pass
    title = _text(parser.meta.get("og:title") or parser.meta.get("twitter:title") or " ".join(parser.title_parts))
    description = _text(
        parser.meta.get("og:description")
        or parser.meta.get("twitter:description")
        or parser.meta.get("description")
    )
    canonical = parser.meta.get("og:url") or url
    text = description or " ".join(parser.text_parts)
    return {"url": canonical, "title": title, "text": text[:20000]}


def _extract_search_results(body: str, base_url: str, limit: int) -> List[Dict[str, Any]]:
    """Extract ordinary result links from DuckDuckGo/Bing-like HTML."""
    patterns = [
        r'<a[^>]+class=["\'][^"\']*(?:result__a|b_algo)[^"\']*["\'][^>]+href=["\']([^"\']+)',
        r'<a[^>]+href=["\']([^"\']+)["\'][^>]+class=["\'][^"\']*(?:result__a|b_algo)[^"\']*["\']',
    ]
    links: List[str] = []
    for pattern in patterns:
        links.extend(re.findall(pattern, body, flags=re.I))
    if not links:
        links = re.findall(r'<a[^>]+href=["\'](https?://[^"\']+)', body, flags=re.I)
    result: List[Dict[str, Any]] = []
    seen = set()
    for href in links:
        href = _html.unescape(href)
        if href.startswith("//"):
            href = "https:" + href
        href = urljoin(base_url, href)
        parsed = urlparse(href)
        if parsed.scheme not in ("http", "https"):
            continue
        # Search engines often wrap the actual target in a ``uddg`` parameter.
        query = parse_qs(parsed.query)
        if query.get("uddg"):
            href = query["uddg"][0]
        if href in seen:
            continue
        seen.add(href)
        result.append({"url": href, "title": href, "text": ""})
        if len(result) >= limit:
            break
    return result


def _html_item(body: str, url: str) -> Dict[str, Any]:
    item = _parse_document(body, url)
    # JSON-LD is useful for posts/videos and is still safe to parse locally.
    for match in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', body, flags=re.I | re.S):
        try:
            data = json.loads(_html.unescape(match.strip()))
        except Exception:
            continue
        if isinstance(data, Mapping):
            item.update({k: data[k] for k in ("name", "headline", "description", "datePublished", "url") if k in data})
            break
    return item


def _source_name(fn: Backend) -> str:
    return getattr(fn, "__name__", repr(fn))


# ---------------------------------------------------------------------------
# Web adapter
# ---------------------------------------------------------------------------


def _web_search_duckduckgo(args: Mapping[str, Any]) -> Any:
    query = _text(args.get("query") or args.get("q"))
    if not query:
        raise ChannelError("web search requires query")
    url = "https://html.duckduckgo.com/html/?" + urlencode({"q": query})
    body = _request_text_requests(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    return _extract_search_results(body, url, _limit(args))


def _web_search_duckduckgo_stdlib(args: Mapping[str, Any]) -> Any:
    query = _text(args.get("query") or args.get("q"))
    if not query:
        raise ChannelError("web search requires query")
    url = "https://html.duckduckgo.com/html/?" + urlencode({"q": query})
    body = _request_text_stdlib(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    return _extract_search_results(body, url, _limit(args))


def _web_search_bing(args: Mapping[str, Any]) -> Any:
    query = _text(args.get("query") or args.get("q"))
    if not query:
        raise ChannelError("web search requires query")
    url = "https://www.bing.com/search?" + urlencode({"q": query, "count": _limit(args)})
    body = _request_text_stdlib(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    return _extract_search_results(body, url, _limit(args))


def _web_fetch_requests(args: Mapping[str, Any]) -> Any:
    url = _safe_public_url(args.get("url"))
    body = _request_text_requests(url, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    return [_html_item(body, url)]


def _web_fetch_jina(args: Mapping[str, Any]) -> Any:
    url = _safe_public_url(args.get("url"))
    # Jina AI reader accepts the full URL including scheme: https://r.jina.ai/http://... or https://r.jina.ai/https://...
    jina_url = "https://r.jina.ai/" + url
    body = _request_text_stdlib(jina_url, headers={"Accept": "text/plain"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    return [{"url": url, "title": url, "text": body[:20000]}]


def _web_fetch_stdlib(args: Mapping[str, Any]) -> Any:
    url = _safe_public_url(args.get("url"))
    body = _request_text_stdlib(url, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    return [_html_item(body, url)]


# ---------------------------------------------------------------------------
# GitHub adapter
# ---------------------------------------------------------------------------


def _github_item(value: Any) -> Any:
    value = _jsonable(value)
    if isinstance(value, Mapping):
        return dict(value)
    return value


def _github_pygithub(args: Mapping[str, Any]) -> Any:
    try:
        from github import Github  # type: ignore
    except Exception as exc:
        raise BackendUnavailable("PyGithub is not installed") from exc
    # Credentials are intentionally never read from environment or stores.
    # Public unauthenticated PyGithub requests remain available.
    try:
        client = Github()
        action = _text(args.get("action")) or "search"
        limit = _limit(args, maximum=100)
        if action == "search":
            query = _text(args.get("query") or args.get("q"))
            if not query:
                raise ChannelError("github search requires query")
            kind = _text(args.get("kind") or args.get("type") or "repositories").lower()
            if kind in ("repo", "repos", "repository", "repositories"):
                values = client.search_repositories(query=query)
            elif kind in ("issue", "issues"):
                values = client.search_issues(query=query)
            elif kind in ("user", "users"):
                values = client.search_users(query=query)
            elif kind == "code":
                values = client.search_code(query=query)
            else:
                raise ChannelError(f"unsupported github search kind: {kind}")
            return [_github_item(item) for _, item in zip(range(limit), values)]
        if action in ("repo", "repository"):
            name = _text(args.get("repo") or args.get("full_name") or args.get("name"))
            if not name:
                raise ChannelError("github repo requires repo/full_name")
            return [_github_item(client.get_repo(name))]
        if action in ("user", "profile"):
            username = _text(args.get("username") or args.get("user") or args.get("login"))
            if not username:
                raise ChannelError("github profile requires username")
            return [_github_item(client.get_user(username))]
        if action == "issues":
            repo = _text(args.get("repo") or args.get("full_name"))
            if not repo:
                raise ChannelError("github issues requires repo")
            values = client.get_repo(repo).get_issues(state=_text(args.get("state") or "open"))
            return [_github_item(item) for _, item in zip(range(limit), values)]
        raise UnsupportedAction(f"unsupported github action: {action}")
    except (ChannelError, UnsupportedAction):
        raise
    except Exception as exc:
        raise BackendUnavailable(f"PyGithub read failed: {exc}") from exc


def _github_rest(args: Mapping[str, Any]) -> Any:
    action = _text(args.get("action")) or "search"
    limit = _limit(args, maximum=100)
    headers = {"Accept": "application/vnd.github+json"}
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if action == "search":
        query = _text(args.get("query") or args.get("q"))
        if not query:
            raise ChannelError("github search requires query")
        kind = _text(args.get("kind") or args.get("type") or "repositories").lower()
        kind = {"repo": "repositories", "repos": "repositories", "issue": "issues", "user": "users"}.get(kind, kind)
        if kind not in ("repositories", "issues", "users", "code", "commits"):
            raise ChannelError(f"unsupported github search kind: {kind}")
        url = "https://api.github.com/search/" + kind + "?" + urlencode({"q": query, "per_page": limit})
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    if action in ("repo", "repository"):
        name = _text(args.get("repo") or args.get("full_name") or args.get("name"))
        if not name:
            raise ChannelError("github repo requires repo/full_name")
        url = "https://api.github.com/repos/" + "/".join(quote(part, safe="") for part in name.split("/"))
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    if action in ("user", "profile"):
        username = _text(args.get("username") or args.get("user") or args.get("login"))
        if not username:
            raise ChannelError("github profile requires username")
        url = "https://api.github.com/users/" + quote(username, safe="")
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    if action == "issues":
        repo = _text(args.get("repo") or args.get("full_name"))
        if not repo:
            raise ChannelError("github issues requires repo")
        url = "https://api.github.com/repos/" + "/".join(quote(part, safe="") for part in repo.split("/")) + "/issues?" + urlencode({"state": args.get("state", "open"), "per_page": limit})
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    raise UnsupportedAction(f"unsupported github action: {action}")


# ---------------------------------------------------------------------------
# YouTube adapter
# ---------------------------------------------------------------------------


def _youtube_api(args: Mapping[str, Any]) -> Any:
    key = os.getenv("YOUTUBE_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        raise BackendUnavailable("YOUTUBE_API_KEY/GOOGLE_API_KEY is not configured")
    action = _text(args.get("action")) or "search"
    limit = _limit(args, maximum=50)
    headers = {"Accept": "application/json"}
    if action == "search":
        query = _text(args.get("query") or args.get("q"))
        if not query:
            raise ChannelError("youtube search requires query")
        params = {"part": "snippet", "q": query, "maxResults": limit, "type": args.get("type", "video"), "key": key}
        url = "https://www.googleapis.com/youtube/v3/search?" + urlencode(params)
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    if action in ("channel", "profile", "feed"):
        channel_id = _text(args.get("channel_id") or args.get("channel"))
        if not channel_id:
            raise ChannelError("youtube channel action requires channel_id")
        params = {"part": "snippet,contentDetails", "id": channel_id, "key": key}
        url = "https://www.googleapis.com/youtube/v3/channels?" + urlencode(params)
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    if action == "video":
        video_id = _text(args.get("video_id") or args.get("id"))
        if not video_id:
            raise ChannelError("youtube video requires video_id")
        params = {"part": "snippet,contentDetails", "id": video_id, "key": key}
        url = "https://www.googleapis.com/youtube/v3/videos?" + urlencode(params)
        return _request_json_stdlib(url, headers=headers, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    raise UnsupportedAction(f"unsupported youtube action: {action}")


def _youtube_rss(args: Mapping[str, Any]) -> Any:
    action = _text(args.get("action")) or "feed"
    if action == "video":
        video_id = _text(args.get("video_id") or args.get("id"))
        if not video_id and args.get("url"):
            video_id = parse_qs(urlparse(_text(args["url"])).query).get("v", [""])[0]
        if not video_id:
            raise ChannelError("youtube video requires video_id or url")
        url = "https://www.youtube.com/watch?v=" + quote(video_id, safe="")
        return [_html_item(_request_text_stdlib(url), url)]
    channel_id = _text(args.get("channel_id") or args.get("channel"))
    feed_url = _text(args.get("feed_url"))
    if not feed_url and channel_id:
        feed_url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + quote(channel_id, safe="")
    if not feed_url and args.get("url"):
        feed_url = _text(args["url"])
    if not feed_url:
        raise BackendUnavailable("youtube RSS requires channel_id, feed_url, or url")
    body = _request_text_stdlib(feed_url, headers={"Accept": "application/atom+xml,application/xml"})
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise BackendUnavailable("youtube RSS response was not valid XML") from exc
    result = []
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    for entry in root.findall("atom:entry", ns)[: _limit(args, maximum=50)]:
        link = entry.find("atom:link", ns)
        title = entry.findtext("atom:title", default="", namespaces=ns)
        published = entry.findtext("atom:published", default="", namespaces=ns)
        author = entry.findtext("atom:author/atom:name", default="", namespaces=ns)
        video_id = entry.findtext("yt:videoId", default="", namespaces=ns)
        href = link.attrib.get("href", "") if link is not None else ""
        result.append({"id": video_id, "title": title, "url": href, "author": author, "published_at": published})
    return result


def _youtube_html_search(args: Mapping[str, Any]) -> Any:
    query = _text(args.get("query") or args.get("q"))
    if not query:
        raise ChannelError("youtube search requires query")
    url = "https://www.youtube.com/results?" + urlencode({"search_query": query})
    body = _request_text_stdlib(url)
    links = re.findall(r'href=["\'](/watch\?v=[A-Za-z0-9_-]{6,})', body)
    result: List[Dict[str, Any]] = []
    seen = set()
    for link in links:
        if link in seen:
            continue
        seen.add(link)
        result.append({"id": parse_qs(urlparse(link).query).get("v", [""])[0], "url": urljoin("https://www.youtube.com", link)})
        if len(result) >= _limit(args, maximum=50):
            break
    return result


# ---------------------------------------------------------------------------
# Reddit adapter
# ---------------------------------------------------------------------------


def _reddit_praw(args: Mapping[str, Any]) -> Any:
    """Optional PRAW backend, disabled unless a caller explicitly supplies a client.

    Agent Reach X never reads Reddit passwords, client secrets, cookies, or
    browser profiles.  A direct Python embed may pass an already-configured
    read-only ``reddit_client`` object; the CLI/core path cannot pass such an
    object through JSON and therefore falls back to the public endpoint.
    """
    reddit = args.get("reddit_client")
    if reddit is None:
        raise BackendUnavailable("PRAW backend requires an explicitly supplied read-only reddit_client")
    try:
        # If caller didn't pass a pre-configured client, this backend is unavailable.
        # We do not construct a client from env credentials.
        raise BackendUnavailable("PRAW backend requires a pre-configured reddit_client in args")
        action = _text(args.get("action")) or "feed"
        limit = _limit(args, maximum=100)
        subreddit = _text(args.get("subreddit") or args.get("sub") or "all")
        if action == "search":
            query = _text(args.get("query") or args.get("q"))
            if not query:
                raise ChannelError("reddit search requires query")
            values = reddit.subreddit(subreddit).search(query, limit=limit, sort=args.get("sort", "relevance"), time_filter=args.get("time", "all"))
        elif action in ("feed", "subreddit"):
            values = reddit.subreddit(subreddit).new(limit=limit)
        elif action in ("profile", "user"):
            username = _text(args.get("username") or args.get("user"))
            if not username:
                raise ChannelError("reddit profile requires username")
            values = reddit.redditor(username).submissions.new(limit=limit)
        else:
            raise UnsupportedAction(f"unsupported reddit action: {action}")
        result = []
        for value in values:
            result.append({
                "id": getattr(value, "id", ""),
                "title": getattr(value, "title", ""),
                "text": getattr(value, "selftext", ""),
                "url": getattr(value, "url", ""),
                "author": getattr(getattr(value, "author", None), "name", ""),
                "published_at": getattr(value, "created_utc", ""),
            })
        return result
    except (ChannelError, UnsupportedAction):
        raise
    except Exception as exc:
        raise BackendUnavailable(f"PRAW read failed: {exc}") from exc


def _reddit_public(args: Mapping[str, Any]) -> Any:
    action = _text(args.get("action")) or "feed"
    limit = _limit(args, maximum=100)
    subreddit = _text(args.get("subreddit") or args.get("sub") or "all")
    if action == "search":
        query = _text(args.get("query") or args.get("q"))
        if not query:
            raise ChannelError("reddit search requires query")
        path = "search.json?" + urlencode({"q": query, "limit": limit, "restrict_sr": bool(args.get("subreddit") or args.get("sub"))})
    elif action in ("feed", "subreddit"):
        path = f"r/{quote(subreddit, safe="")}/new.json?" + urlencode({"limit": limit})
    elif action in ("profile", "user"):
        username = _text(args.get("username") or args.get("user"))
        if not username:
            raise ChannelError("reddit profile requires username")
        path = f"user/{quote(username, safe="")}/submitted.json?" + urlencode({"limit": limit})
    else:
        raise UnsupportedAction(f"unsupported reddit action: {action}")
    url = "https://www.reddit.com/" + path
    return _request_json_stdlib(url, headers={"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))


# ---------------------------------------------------------------------------
# X (Twitter) adapter
# ---------------------------------------------------------------------------


def _x_tweepy(args: Mapping[str, Any]) -> Any:
    try:
        import tweepy  # type: ignore
    except Exception as exc:
        raise BackendUnavailable("Tweepy is not installed") from exc
    # Bearer token must be supplied by caller via args, not environment.
    token = _text(args.get("bearer_token") or args.get("x_bearer_token") or args.get("twitter_bearer_token"))
    if not token:
        raise BackendUnavailable("X bearer token is required in args")
    try:
        client = tweepy.Client(bearer_token=token, wait_on_rate_limit=True)
        action = _text(args.get("action")) or "search"
        limit = _limit(args, default=10, maximum=100)
        expansions = ["author_id"]
        tweet_fields = ["created_at", "text", "public_metrics"]
        if action == "search":
            query = _text(args.get("query") or args.get("q"))
            if not query:
                raise ChannelError("x search requires query")
            response = client.search_recent_tweets(query=query, max_results=max(10, min(limit, 100)), expansions=expansions, tweet_fields=tweet_fields, user_fields=["username", "name"])
        elif action in ("profile", "user"):
            username = _text(args.get("username") or args.get("user"))
            if not username:
                raise ChannelError("x profile requires username")
            response = client.get_user(username=username, user_fields=["created_at", "description", "name", "username"])
        elif action == "feed":
            user_id = _text(args.get("user_id"))
            if not user_id:
                username = _text(args.get("username") or args.get("user"))
                if not username:
                    raise ChannelError("x feed requires user_id or username")
                user = client.get_user(username=username)
                user_id = _text(getattr(user, "data", {}).get("id") if getattr(user, "data", None) else "")
            response = client.get_users_tweets(user_id=user_id, max_results=max(5, min(limit, 100)), tweet_fields=tweet_fields, expansions=expansions, user_fields=["username", "name"])
        else:
            raise UnsupportedAction(f"unsupported x action: {action}")
        data = getattr(response, "data", response)
        if data is None:
            return []
        if isinstance(data, Mapping):
            data = [data]
        return [_jsonable(item) for item in data]
    except (ChannelError, UnsupportedAction):
        raise
    except Exception as exc:
        raise BackendUnavailable(f"Tweepy read failed: {exc}") from exc


def _x_snscrape(args: Mapping[str, Any]) -> Any:
    try:
        from snscrape.modules.twitter import TwitterSearchScraper  # type: ignore
    except Exception as exc:
        raise BackendUnavailable("snscrape is not installed") from exc
    action = _text(args.get("action")) or "search"
    if action != "search":
        raise BackendUnavailable("snscrape fallback supports search only")
    query = _text(args.get("query") or args.get("q"))
    if not query:
        raise ChannelError("x search requires query")
    result = []
    try:
        for index, tweet in enumerate(TwitterSearchScraper(query).get_items()):
            if index >= _limit(args, maximum=100):
                break
            result.append({
                "id": getattr(tweet, "id", ""),
                "text": getattr(tweet, "rawContent", ""),
                "url": getattr(tweet, "url", ""),
                "author": getattr(getattr(tweet, "user", None), "username", ""),
                "published_at": getattr(tweet, "date", ""),
            })
    except Exception as exc:
        raise BackendUnavailable(f"snscrape read failed: {exc}") from exc
    return result


def _x_public_html(args: Mapping[str, Any]) -> Any:
    action = _text(args.get("action")) or "search"
    supplied_url = _text(args.get("url"))
    if action == "search":
        query = _text(args.get("query") or args.get("q"))
        if not query:
            raise ChannelError("x search requires query")
        supplied_url = supplied_url or "https://nitter.net/search?" + urlencode({"f": "tweets", "q": query})
    elif action in ("profile", "user", "feed"):
        username = _text(args.get("username") or args.get("user"))
        if not username and not supplied_url:
            raise ChannelError("x profile/feed requires username or url")
        supplied_url = supplied_url or "https://nitter.net/" + quote(username, safe="")
    else:
        raise UnsupportedAction(f"unsupported x action: {action}")
    body = _request_text_stdlib(supplied_url)
    parsed = _extract_search_results(body, supplied_url, _limit(args)) if action == "search" else [_html_item(body, supplied_url)]
    return parsed


# ---------------------------------------------------------------------------
# LinkedIn adapter
# ---------------------------------------------------------------------------


def _linkedin_sdk(args: Mapping[str, Any]) -> Any:
    """Optional, read-only use of linkedin-api when credentials are present.

    Credentials must be supplied by the caller via ``args`` (not environment
    variables) to respect the strict read-only, no-credential-store policy.
    """
    try:
        from linkedin_api import Linkedin  # type: ignore
    except Exception as exc:
        raise BackendUnavailable("linkedin-api is not installed") from exc
    username = _text(args.get("username") or args.get("linkedin_username"))
    password = _text(args.get("password") or args.get("linkedin_password"))
    if not username or not password:
        raise BackendUnavailable("linkedin-api requires username and password in args")
    try:
        client = Linkedin(username, password)
        action = _text(args.get("action")) or "profile"
        if action in ("profile", "user"):
            profile = _text(args.get("profile") or args.get("username") or args.get("user"))
            if not profile:
                raise ChannelError("linkedin profile requires profile/username")
            return [client.get_profile(profile)]
        if action == "search":
            query = _text(args.get("query") or args.get("q"))
            if not query:
                raise ChannelError("linkedin search requires query")
            return client.search_people(keywords=query, limit=_limit(args, maximum=100))
        raise UnsupportedAction(f"unsupported linkedin action: {action}")
    except (ChannelError, UnsupportedAction):
        raise
    except Exception as exc:
        raise BackendUnavailable(f"linkedin-api read failed: {exc}") from exc


def _linkedin_public(args: Mapping[str, Any], transport: Callable[..., str]) -> Any:
    action = _text(args.get("action")) or "profile"
    url = _text(args.get("url"))
    if action == "search":
        query = _text(args.get("query") or args.get("q"))
        if not query:
            raise ChannelError("linkedin search requires query")
        # Use the public search page; no LinkedIn session or write endpoint is
        # touched.  The result links are normalized like web search results.
        url = url or "https://www.google.com/search?" + urlencode({"q": f"site:linkedin.com/in {query}"})
        body = transport(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
        return _extract_search_results(body, url, _limit(args))
    if action in ("profile", "user", "fetch"):
        if not url:
            profile = _text(args.get("profile") or args.get("username") or args.get("user"))
            if not profile:
                raise ChannelError("linkedin profile/fetch requires url or profile")
            if profile.startswith("http"):
                url = profile
            else:
                url = "https://www.linkedin.com/in/" + quote(profile, safe="-_") + "/"
        body = transport(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
        return [_html_item(body, url)]
    raise UnsupportedAction(f"unsupported linkedin action: {action}")


def _linkedin_public_requests(args: Mapping[str, Any]) -> Any:
    return _linkedin_public(args, _request_text_requests)


def _linkedin_public_stdlib(args: Mapping[str, Any]) -> Any:
    return _linkedin_public(args, _request_text_stdlib)


# ---------------------------------------------------------------------------
# Instagram adapter
# ---------------------------------------------------------------------------


def _instagram_instaloader(args: Mapping[str, Any]) -> Any:
    try:
        import instaloader  # type: ignore
    except Exception as exc:
        raise BackendUnavailable("Instaloader is not installed") from exc
    action = _text(args.get("action")) or "profile"
    username = _text(args.get("username") or args.get("user") or args.get("profile"))
    if not username:
        raise ChannelError("instagram profile/feed requires username")
    try:
        loader = instaloader.Instaloader(download_pictures=False, download_videos=False, download_video_thumbnails=False, save_metadata=False, download_comments=False)
        # Login is optional for public profiles and is only used for reads.
        # Credentials must be supplied by the caller via args, not environment.
        login = _text(args.get("login") or args.get("instagram_username"))
        password = _text(args.get("password") or args.get("instagram_password"))
        if login and password:
            loader.login(login, password)
        profile = instaloader.Profile.from_username(loader.context, username)
        if action in ("profile", "user"):
            return [{
                "id": getattr(profile, "userid", ""),
                "title": getattr(profile, "full_name", ""),
                "text": getattr(profile, "biography", ""),
                "url": f"https://www.instagram.com/{username}/",
                "author": username,
            }]
        if action in ("feed", "posts"):
            result = []
            for index, post in enumerate(profile.get_posts()):
                if index >= _limit(args, maximum=100):
                    break
                result.append({
                    "id": getattr(post, "shortcode", ""),
                    "text": getattr(post, "caption", "") or "",
                    "url": f"https://www.instagram.com/p/{getattr(post, 'shortcode', '')}/",
                    "author": username,
                    "published_at": getattr(post, "date_utc", ""),
                })
            return result
        raise UnsupportedAction(f"unsupported instagram action: {action}")
    except (ChannelError, UnsupportedAction):
        raise
    except Exception as exc:
        raise BackendUnavailable(f"Instaloader read failed: {exc}") from exc


def _instagram_public(args: Mapping[str, Any], transport: Callable[..., str]) -> Any:
    action = _text(args.get("action")) or "profile"
    url = _text(args.get("url"))
    if action == "search":
        query = _text(args.get("query") or args.get("q"))
        if not query:
            raise ChannelError("instagram search requires query")
        url = url or "https://www.google.com/search?" + urlencode({"q": f"site:instagram.com {query}"})
        body = transport(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
        return _extract_search_results(body, url, _limit(args))
    username = _text(args.get("username") or args.get("user") or args.get("profile"))
    if not url:
        if not username:
            raise ChannelError("instagram profile/feed requires username or url")
        url = "https://www.instagram.com/" + quote(username, safe="._-") + "/"
    body = transport(url, headers={"Accept": "text/html"}, timeout=float(args.get("timeout", DEFAULT_TIMEOUT)))
    item = _html_item(body, url)
    if username:
        item.setdefault("author", username)
    return [item]


def _instagram_public_requests(args: Mapping[str, Any]) -> Any:
    return _instagram_public(args, _request_text_requests)


def _instagram_public_stdlib(args: Mapping[str, Any]) -> Any:
    return _instagram_public(args, _request_text_stdlib)


# ---------------------------------------------------------------------------
# Adapter registry and dispatch
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelAdapter:
    """A channel and its ordered read-only backend functions."""

    name: str
    backends: Mapping[str, Tuple[Backend, ...]]

    @property
    def actions(self) -> Tuple[str, ...]:
        return tuple(self.backends.keys())

    def run(self, action: str, args: Mapping[str, Any]) -> List[Dict[str, Any]]:
        action = _text(action).lower()
        if action not in self.backends:
            raise UnsupportedAction(f"unsupported {self.name} action: {action}")
        # Inject action into args so backends can inspect it
        call_args = dict(args)
        call_args["action"] = action
        errors: List[str] = []
        for backend in self.backends[action]:
            try:
                result = backend(call_args)
                return normalize_items(result, channel=self.name, source=_source_name(backend))
            except UnsupportedAction:
                raise
            except ChannelError as exc:
                errors.append(f"{_source_name(backend)}: {exc}")
            except Exception as exc:  # a broken optional SDK should not stop fallback
                errors.append(f"{_source_name(backend)}: {exc}")
        detail = "; ".join(errors) or "no backend registered"
        raise ChannelError(f"all {self.name} backends failed for {action}: {detail}")


# Action aliases keep the public API friendly without adding write methods.
_ACTION_ALIASES = {
    "lookup": "fetch",
    "read": "fetch",
    "latest": "feed",
    "timeline": "feed",
    "thread": "feed",
    "videos": "feed",
    "channels": "channel",
    "issue": "issues",
    "transcript": "video",
    "job": "fetch",
    "post": "fetch",
}
_CHANNEL_ALIASES = {"twitter": "x", "instagram.com": "instagram", "ig": "instagram", "gh": "github"}
_BLOCKED_ACTIONS = {
    "post",
    "publish",
    "create",
    "update",
    "delete",
    "like",
    "likes",
    "comment",
    "comments",
    "follow",
    "unfollow",
    "dm",
    "message",
    "messages",
    "send",
    "write",
}


CHANNEL_ADAPTERS: Dict[str, ChannelAdapter] = {
    "web": ChannelAdapter(
        "web",
        {
            "search": (_web_search_duckduckgo, _web_search_duckduckgo_stdlib, _web_search_bing),
            "fetch": (_web_fetch_requests, _web_fetch_stdlib),
        },
    ),
    "github": ChannelAdapter(
        "github",
        {
            "search": (_github_pygithub, _github_rest),
            "repo": (_github_pygithub, _github_rest),
            "repository": (_github_pygithub, _github_rest),
            "user": (_github_pygithub, _github_rest),
            "profile": (_github_pygithub, _github_rest),
            "issues": (_github_pygithub, _github_rest),
        },
    ),
    "youtube": ChannelAdapter(
        "youtube",
        {
            "search": (_youtube_api, _youtube_rss, _youtube_html_search),
            "channel": (_youtube_api, _youtube_rss),
            "profile": (_youtube_api, _youtube_rss),
            "feed": (_youtube_api, _youtube_rss),
            "video": (_youtube_api, _youtube_rss),
        },
    ),
    "reddit": ChannelAdapter(
        "reddit",
        {
            "search": (_reddit_praw, _reddit_public),
            "feed": (_reddit_praw, _reddit_public),
            "subreddit": (_reddit_praw, _reddit_public),
            "profile": (_reddit_praw, _reddit_public),
            "user": (_reddit_praw, _reddit_public),
        },
    ),
    "x": ChannelAdapter(
        "x",
        {
            "search": (_x_tweepy, _x_snscrape, _x_public_html),
            "profile": (_x_tweepy, _x_public_html),
            "user": (_x_tweepy, _x_public_html),
            "feed": (_x_tweepy, _x_public_html),
        },
    ),
    "linkedin": ChannelAdapter(
        "linkedin",
        {
            "search": (_linkedin_sdk, _linkedin_public_requests, _linkedin_public_stdlib),
            "profile": (_linkedin_sdk, _linkedin_public_requests, _linkedin_public_stdlib),
            "user": (_linkedin_sdk, _linkedin_public_requests, _linkedin_public_stdlib),
            "fetch": (_linkedin_public_requests, _linkedin_public_stdlib),
        },
    ),
    "instagram": ChannelAdapter(
        "instagram",
        {
            "search": (_instagram_public_requests, _instagram_public_stdlib),
            "profile": (_instagram_instaloader, _instagram_public_requests, _instagram_public_stdlib),
            "user": (_instagram_instaloader, _instagram_public_requests, _instagram_public_stdlib),
            "feed": (_instagram_instaloader, _instagram_public_requests, _instagram_public_stdlib),
            "posts": (_instagram_instaloader, _instagram_public_requests, _instagram_public_stdlib),
            "fetch": (_instagram_public_requests, _instagram_public_stdlib),
        },
    ),
}

# Expose plain function tuples for callers that want to inspect/replace a
# backend without knowing about the dataclass.
CHANNEL_BACKENDS: Dict[str, Dict[str, Tuple[Backend, ...]]] = {
    channel: dict(adapter.backends) for channel, adapter in CHANNEL_ADAPTERS.items()
}

# CHANNELS metadata for core.channels_info() direct path
CHANNELS: Dict[str, Dict[str, Any]] = {
    channel: {
        "name": channel,
        "actions": list(adapter.actions),
        "backends": {
            action: [_source_name(fn) for fn in fns]
            for action, fns in adapter.backends.items()
        },
    }
    for channel, adapter in CHANNEL_ADAPTERS.items()
}

# RSS channel is handled separately via the FeedManager in rss.py
# Add it to CHANNELS so it appears in `channels` and `doctor` output
CHANNELS["rss"] = {
    "name": "rss",
    "actions": ["add", "remove", "list", "fetch", "digest"],
    "backends": {
        "add": ["rss.FeedManager.add"],
        "remove": ["rss.FeedManager.remove"],
        "list": ["rss.FeedManager.list"],
        "fetch": ["rss.FeedManager.fetch"],
        "digest": ["rss.FeedManager.digest"],
    },
    "available": True,
    "backend": "rss.py",
    "read_only": True,
}


def list_channels() -> Tuple[str, ...]:
    """Return registered channel names in stable order."""
    return tuple(CHANNEL_ADAPTERS.keys())


def backend_order(channel: str, action: str) -> Tuple[str, ...]:
    """Return backend function names in the exact dispatch order."""
    name = _CHANNEL_ALIASES.get(_text(channel).lower(), _text(channel).lower())
    action_name = _ACTION_ALIASES.get(_text(action).lower(), _text(action).lower())
    adapter = CHANNEL_ADAPTERS.get(name)
    if adapter is None or action_name not in adapter.backends:
        return ()
    return tuple(_source_name(fn) for fn in adapter.backends[action_name])


def run_channel(channel: str, action: str = "search", args: Optional[Mapping[str, Any]] = None, **kwargs: Any) -> List[Dict[str, Any]]:
    """Dispatch a read-only action and return normalized item dictionaries.

    Examples::

        run_channel("github", "search", {"query": "python", "limit": 5})
        run_channel("reddit", "feed", subreddit="learnpython")
        run_channel("web", "fetch", {"url": "https://example.com"})

    ``args`` and keyword arguments are merged, with keyword arguments taking
    precedence.  A blocked write action raises :class:`UnsupportedAction`
    before any optional dependency or network call is touched.
    """
    channel_name = _CHANNEL_ALIASES.get(_text(channel).lower(), _text(channel).lower())
    action_name = _text(action).lower()
    if action_name in _BLOCKED_ACTIONS:
        raise UnsupportedAction(f"{action_name!r} is not a read-only channel action")
    action_name = _ACTION_ALIASES.get(action_name, action_name)
    adapter = CHANNEL_ADAPTERS.get(channel_name)
    if adapter is None:
        raise ChannelError(f"unknown channel: {channel}")
    return adapter.run(action_name, _coerce_args(args, **kwargs) if args is not None else _coerce_args(None, **kwargs))


# A short alias is useful in integrations that already call their dispatcher
# ``run``.  It deliberately points at the same safety-checked function.
dispatch = run_channel


# Convenience wrappers ------------------------------------------------------


def web_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("web", "search", {"query": query, **kwargs})


def web_fetch(url: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("web", "fetch", {"url": url, **kwargs})


def github_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("github", "search", {"query": query, **kwargs})


def youtube_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("youtube", "search", {"query": query, **kwargs})


def reddit_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("reddit", "search", {"query": query, **kwargs})


def x_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("x", "search", {"query": query, **kwargs})


def linkedin_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("linkedin", "search", {"query": query, **kwargs})


def instagram_search(query: str, **kwargs: Any) -> List[Dict[str, Any]]:
    return run_channel("instagram", "search", {"query": query, **kwargs})


__all__ = [
    "BackendUnavailable",
    "ChannelAdapter",
    "ChannelError",
    "CHANNEL_ADAPTERS",
    "CHANNEL_BACKENDS",
    "UnsupportedAction",
    "backend_order",
    "dispatch",
    "github_search",
    "instagram_search",
    "list_channels",
    "linkedin_search",
    "normalize_item",
    "normalize_items",
    "reddit_search",
    "run_channel",
    "web_fetch",
    "web_search",
    "x_search",
    "youtube_search",
]
