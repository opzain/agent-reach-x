"""Agent Reach X core routing and management API.

The core is intentionally read-only for channel actions.  It validates all
external input, dispatches to an optional sibling ``channels.py`` module, and
returns JSON-serialisable envelopes instead of leaking backend exceptions.
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect as _inspect
import json
import math
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple

from .state import inspect_state_layout, load_config, redact, state_paths

__all__ = [
    "API_VERSION",
    "DispatchResult",
    "READ_ONLY_BLOCKED_ACTIONS",
    "add_session",
    "available_channels",
    "channels_info",
    "config_info",
    "dispatch",
    "doctor_info",
    "error_envelope",
    "load_channels_module",
    "make_envelope",
    "run_channel",
    "success_envelope",
    "validate_action",
    "validate_channel",
]

API_VERSION = "1"
MAX_JSON_BYTES = 1_048_576
MAX_NESTING = 16
MAX_TIMEOUT = 300
DEFAULT_TIMEOUT = 30

# These names are blocked even when a backend exposes them accidentally.  A
# caller cannot use this package to perform a write-like social operation.
READ_ONLY_BLOCKED_ACTIONS = frozenset(
    {
        "add",
        "apply",
        "comment",
        "connect",
        "create",
        "delete",
        "dm",
        "follow",
        "invite",
        "join",
        "like",
        "login",
        "logout",
        "message",
        "post",
        "publish",
        "remove",
        "request_password",
        "reset_password",
        "send",
        "signup",
        "subscribe",
        "unfollow",
        "unlike",
        "update",
        "upload",
        "write",
    }
)

_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "private_key",
        "privatekey",
    }
)
_MUTATING_KEYS = frozenset({"write", "mutate", "mutation", "mutating", "read_only"})


@dataclass
class DispatchResult:
    """Normalised result returned by a channel backend."""

    items: Any
    backend: str
    attempts: List[str]
    meta: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "items": self.items,
            "backend": self.backend,
            "attempts": list(self.attempts),
            "meta": dict(self.meta),
        }


class _UnsupportedBackend(LookupError):
    """Internal marker allowing the next ordered backend to be attempted."""


class _ValidationError(ValueError):
    def __init__(self, message: str, code: str = "invalid_input") -> None:
        super().__init__(message)
        self.code = code


_CHANNELS_MODULE: Optional[ModuleType] = None
_CHANNELS_MODULE_ATTEMPTED = False


def _error_details(exc: BaseException) -> Dict[str, Any]:
    """Convert an exception to safe, concise JSON details."""
    message = str(exc).strip() or exc.__class__.__name__
    # Do not echo arbitrary exception reprs (which may contain headers/tokens).
    return {"code": getattr(exc, "code", "backend_error"), "message": message[:1000], "type": exc.__class__.__name__}


def make_envelope(
    ok: bool,
    result: Any = None,
    error: Any = None,
    *,
    channel: Optional[str] = None,
    action: Optional[str] = None,
    backend: Optional[str] = None,
    meta: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the stable Agent Reach X JSON envelope."""
    envelope: Dict[str, Any] = {"ok": bool(ok)}
    if ok:
        envelope["result"] = result
    else:
        envelope["error"] = error if error is not None else {"code": "error", "message": "request failed"}
    if channel is not None:
        envelope["channel"] = channel
    if action is not None:
        envelope["action"] = action
    if backend is not None:
        envelope["backend"] = backend
    envelope["meta"] = {"api_version": API_VERSION, "read_only": True, **dict(meta or {})}
    return envelope


def success_envelope(result: Any, **kwargs: Any) -> Dict[str, Any]:
    return make_envelope(True, result=result, **kwargs)


def error_envelope(error: Any, **kwargs: Any) -> Dict[str, Any]:
    return make_envelope(False, error=error, **kwargs)


def validate_channel(channel: Any) -> str:
    if not isinstance(channel, str):
        raise _ValidationError("channel must be a string", "invalid_channel")
    value = channel.strip().lower()
    if not _TOKEN_RE.fullmatch(value):
        raise _ValidationError("channel must match [a-z][a-z0-9_-]{0,63}", "invalid_channel")
    return value


def validate_action(action: Any) -> str:
    if not isinstance(action, str):
        raise _ValidationError("action must be a string", "invalid_action")
    value = action.strip().lower()
    if not _TOKEN_RE.fullmatch(value):
        raise _ValidationError("action must match [a-z][a-z0-9_-]{0,63}", "invalid_action")
    if value in READ_ONLY_BLOCKED_ACTIONS:
        raise _ValidationError(f"action '{value}' is disabled in read-only mode", "read_only_violation")
    return value


def _validate_json_value(value: Any, *, depth: int = 0, key: Optional[str] = None) -> None:
    if depth > MAX_NESTING:
        raise _ValidationError("arguments are nested too deeply", "invalid_arguments")
    if isinstance(value, str):
        if len(value) > 32_768:
            raise _ValidationError("argument string is too long", "invalid_arguments")
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _ValidationError("arguments must contain finite numbers", "invalid_arguments")
        return
    if isinstance(value, Mapping):
        if len(value) > 128:
            raise _ValidationError("too many argument keys", "invalid_arguments")
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                raise _ValidationError("argument keys must be strings", "invalid_arguments")
            lowered = raw_key.strip().lower()
            # Credential material is never looked up or passed through by this
            # core. Rejecting those keys also prevents accidental CLI leakage.
            if lowered in _SENSITIVE_KEYS or any(word in lowered for word in ("password", "credential", "secret", "cookie")):
                raise _ValidationError(f"argument '{raw_key}' is not accepted", "credential_input_blocked")
            if lowered in _MUTATING_KEYS and child not in (False, None, 0, "false", "0"):
                raise _ValidationError(f"argument '{raw_key}' requests a write", "read_only_violation")
            if lowered in {"method", "http_method", "request_method"} and str(child).upper() not in {"GET", "HEAD", "OPTIONS"}:
                raise _ValidationError("only read-only HTTP methods are accepted", "read_only_violation")
            _validate_json_value(child, depth=depth + 1, key=raw_key)
        return
    if isinstance(value, (list, tuple)):
        if len(value) > 256:
            raise _ValidationError("too many argument items", "invalid_arguments")
        for child in value:
            _validate_json_value(child, depth=depth + 1)
        return
    raise _ValidationError(f"unsupported argument type: {type(value).__name__}", "invalid_arguments")


def validate_params(params: Any) -> Any:
    if params is None:
        params = {}
    _validate_json_value(params)
    try:
        encoded = json.dumps(params, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise _ValidationError("arguments must be JSON-compatible", "invalid_arguments") from exc
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        raise _ValidationError("arguments exceed size limit", "invalid_arguments")
    return params


def validate_timeout(timeout: Any) -> float:
    if isinstance(timeout, bool):
        raise _ValidationError("timeout must be a number", "invalid_timeout")
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise _ValidationError("timeout must be a number", "invalid_timeout") from exc
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT:
        raise _ValidationError(f"timeout must be between 0 and {MAX_TIMEOUT} seconds", "invalid_timeout")
    return value


def _module_candidates() -> Iterable[Tuple[str, Optional[Path]]]:
    yield ("arxlib.channels", None)
    yield ("channels", None)
    sibling = Path(__file__).resolve().parent.parent / "channels.py"
    if sibling.is_file():
        yield ("arx_agent_reach_x_channels", sibling)


def load_channels_module() -> Optional[ModuleType]:
    """Load optional channels integration once, without credential discovery."""
    global _CHANNELS_MODULE, _CHANNELS_MODULE_ATTEMPTED
    if _CHANNELS_MODULE_ATTEMPTED:
        return _CHANNELS_MODULE
    _CHANNELS_MODULE_ATTEMPTED = True
    for name, path in _module_candidates():
        try:
            if path is None:
                module = importlib.import_module(name)
            else:
                spec = importlib.util.spec_from_file_location(name, path)
                if spec is None or spec.loader is None:
                    continue
                module = importlib.util.module_from_spec(spec)
                sys.modules.setdefault(name, module)
                spec.loader.exec_module(module)
        except (ImportError, ModuleNotFoundError, FileNotFoundError):
            continue
        except Exception:
            # A broken optional adapter should be reported by doctor, not make
            # ``arxlib`` itself impossible to import.
            continue
        _CHANNELS_MODULE = module
        return module
    return None


def _normalise_channel_metadata(raw: Any) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    if isinstance(raw, Mapping):
        iterable = []
        for key, value in raw.items():
            if isinstance(value, Mapping):
                record = dict(value)
                record.setdefault("name", key)
            else:
                record = {"name": key, "description": value}
            iterable.append(record)
    elif isinstance(raw, (list, tuple, set)):
        iterable = list(raw)
    else:
        iterable = []
    for entry in iterable:
        if isinstance(entry, str):
            record = {"name": entry}
        elif isinstance(entry, Mapping):
            record = dict(entry)
            record.setdefault("name", record.get("id") or record.get("channel"))
        else:
            continue
        try:
            name = validate_channel(record.get("name"))
        except _ValidationError:
            continue
        record["name"] = name
        actions = record.get("actions", record.get("read_actions", []))
        if isinstance(actions, str):
            actions = [actions]
        if isinstance(actions, (list, tuple, set)):
            clean_actions: List[str] = []
            for action in actions:
                try:
                    clean_actions.append(validate_action(action))
                except _ValidationError:
                    continue
            record["actions"] = clean_actions
        else:
            record["actions"] = []
        # Do not expose arbitrary objects in the JSON response.
        output: Dict[str, Any] = {"name": name, "actions": record.get("actions", [])}
        for key in ("id", "description", "display_name", "backend", "available", "read_only", "url", "login_url"):
            value = record.get(key)
            if value is not None and isinstance(value, (str, bool, int, float)):
                output[key] = value
        output.setdefault("read_only", True)
        records.append(output)
    records.sort(key=lambda value: value["name"])
    return records


def channels_info() -> List[Dict[str, Any]]:
    """Return safe channel/action/backend metadata from the optional adapter.

    Newer adapters expose ``CHANNELS`` directly.  The shipped adapter also
    exposes ``CHANNEL_ADAPTERS``/``CHANNEL_BACKENDS``; those are converted here
    so ``channels`` and ``doctor`` remain useful across both API shapes.
    """
    module = load_channels_module()
    if module is None:
        return []
    raw = getattr(module, "CHANNELS", None)
    records = _normalise_channel_metadata(raw)
    if not records:
        adapters = getattr(module, "CHANNEL_ADAPTERS", None)
        if isinstance(adapters, Mapping):
            generated: List[Dict[str, Any]] = []
            for name, adapter in adapters.items():
                try:
                    channel_name = validate_channel(name)
                except _ValidationError:
                    continue
                actions: List[str] = []
                backends_by_action: Dict[str, List[str]] = {}
                backend_map = getattr(adapter, "backends", None)
                if isinstance(backend_map, Mapping):
                    for raw_action, funcs in backend_map.items():
                        try:
                            action_name = validate_action(raw_action)
                        except _ValidationError:
                            continue
                        actions.append(action_name)
                        if isinstance(funcs, (list, tuple)):
                            backends_by_action[action_name] = [
                                getattr(fn, "__name__", str(fn)) for fn in funcs if callable(fn)
                            ]
                generated.append({
                    "name": channel_name,
                    "actions": sorted(set(actions)),
                    "backends": backends_by_action,
                    "available": True,
                    "backend": "channels.py",
                    "read_only": True,
                })
            records = sorted(generated, key=lambda value: value["name"])
    for record in records:
        record.setdefault("available", True)
        record.setdefault("backend", "channels.py")
        record.setdefault("read_only", True)
    return records


def available_channels() -> List[str]:
    return [record["name"] for record in channels_info()]


def _call_with_signature(func: Callable[..., Any], variants: Sequence[Tuple[Tuple[Any, ...], Dict[str, Any]]]) -> Any:
    """Choose one compatible call without retrying a possibly-mutating call."""
    try:
        signature = _inspect.signature(func)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        for positional, keyword in variants:
            try:
                signature.bind(*positional, **keyword)
            except TypeError:
                continue
            return func(*positional, **keyword)
        raise TypeError("backend callable has an unsupported signature")
    # C-extension callables may have no signature. Use the canonical form once.
    positional, keyword = variants[0]
    return func(*positional, **keyword)


def _lookup_handler(module: ModuleType, channel: str, action: str) -> Optional[Tuple[str, Callable[..., Any]]]:
    for mapping_name in ("HANDLERS", "CHANNEL_HANDLERS", "READ_HANDLERS"):
        mapping = getattr(module, mapping_name, None)
        if not isinstance(mapping, Mapping):
            continue
        nested = mapping.get(channel)
        if isinstance(nested, Mapping):
            func = nested.get(action)
            if callable(func):
                return f"{mapping_name}.{channel}.{action}", func
        for key in (f"{channel}.{action}", f"{channel}:{action}"):
            func = mapping.get(key)
            if callable(func):
                return f"{mapping_name}.{key}", func
    for name in (f"handle_{channel}_{action}", f"{channel}_{action}"):
        func = getattr(module, name, None)
        if callable(func):
            return name, func
    getter = getattr(module, "get_handler", None)
    if callable(getter):
        try:
            func = getter(channel, action)
        except (LookupError, NotImplementedError):
            func = None
        if callable(func):
            return f"get_handler({channel},{action})", func
    return None


def _normalise_backend_result(value: Any, backend: str, attempts: List[str]) -> DispatchResult:
    if isinstance(value, DispatchResult):
        if not value.backend:
            value.backend = backend
        if not value.attempts:
            value.attempts = list(attempts)
        return value
    if isinstance(value, tuple) and len(value) == 3:
        items, returned_backend, returned_attempts = value
        if isinstance(returned_attempts, (list, tuple)):
            attempts = [str(item) for item in returned_attempts]
        return DispatchResult(items, str(returned_backend or backend), attempts, {})
    if isinstance(value, Mapping):
        # A backend may return an envelope-like mapping. Preserve only result
        # data and useful metadata; the core adds the outer envelope.
        if value.get("ok") is False:
            message = value.get("error", "backend returned an error")
            raise RuntimeError(str(message))
        if "result" in value and set(value).issubset({"ok", "result", "backend", "attempts", "meta"}):
            items = value.get("result")
        elif "items" in value:
            items = value.get("items")
        elif "data" in value and len(value) <= 5:
            items = value.get("data")
        else:
            items = dict(value)
        returned_backend = str(value.get("backend") or backend)
        returned_attempts = value.get("attempts")
        if isinstance(returned_attempts, (list, tuple)):
            attempts = [str(item) for item in returned_attempts]
        meta = value.get("meta") if isinstance(value.get("meta"), Mapping) else {}
        return DispatchResult(items, returned_backend, attempts, dict(meta))
    return DispatchResult(value, backend, attempts, {})


def run_channel(channel: str, action: str, params: Any = None, timeout: Any = DEFAULT_TIMEOUT) -> DispatchResult:
    """Run a validated read-only channel action with ordered fallback dispatch.

    Dispatch order is ``channels.run_channel`` then ``channels.dispatch`` then
    an explicit handler mapping/named handler.  Missing/unsupported adapters
    are skipped; an actual backend error is raised so callers cannot mistake a
    partial result for success.
    """
    channel = validate_channel(channel)
    action = validate_action(action)
    params = validate_params(params)
    timeout_value = validate_timeout(timeout)
    module = load_channels_module()
    attempts: List[str] = []
    if module is None:
        raise _UnsupportedBackend("channels.py is not installed")

    run = getattr(module, "run_channel", None)
    if callable(run):
        label = "channels.run_channel"
        attempts.append(label)
        variants = [
            ((channel, action, params), {"timeout": timeout_value}),
            ((channel, action, params, timeout_value), {}),
            ((channel, action, params), {}),
        ]
        try:
            value = _call_with_signature(run, variants)
        except (NotImplementedError, LookupError) as exc:
            # A declared but unsupported channel can use the next fallback.
            last_unsupported = exc
        except Exception:
            raise
        else:
            return _normalise_backend_result(value, "channels.run_channel", attempts)
    else:
        last_unsupported = _UnsupportedBackend("run_channel is unavailable")

    dispatch_func = getattr(module, "dispatch", None)
    if callable(dispatch_func):
        label = "channels.dispatch"
        attempts.append(label)
        variants = [
            ((channel, action, params), {"timeout": timeout_value}),
            ((channel, action, params, timeout_value), {}),
            ((channel, action, params), {}),
        ]
        try:
            value = _call_with_signature(dispatch_func, variants)
        except (NotImplementedError, LookupError):
            pass
        else:
            return _normalise_backend_result(value, "channels.dispatch", attempts)

    handler_info = _lookup_handler(module, channel, action)
    if handler_info is not None:
        label, handler = handler_info
        attempts.append(label)
        variants = [
            ((params,), {"timeout": timeout_value}),
            ((channel, action, params), {"timeout": timeout_value}),
            ((params,), {}),
            ((channel, action, params), {}),
        ]
        value = _call_with_signature(handler, variants)
        return _normalise_backend_result(value, label, attempts)

    raise _UnsupportedBackend(f"no read-only backend for {channel}:{action}")


def dispatch(channel: Any, action: Any, params: Any = None, timeout: Any = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """Validate and dispatch one channel command, returning an envelope."""
    started = time.monotonic()
    channel_text: Optional[str] = None
    action_text: Optional[str] = None
    try:
        channel_text = validate_channel(channel)
        action_text = validate_action(action)
        timeout_value = validate_timeout(timeout)
        params = validate_params(params)
        result = run_channel(channel_text, action_text, params, timeout_value)
        meta = {"elapsed_ms": round((time.monotonic() - started) * 1000, 3), "attempts": result.attempts, **result.meta}
        # Keep channel/action/backend in the result object as documented by
        # SKILL.md, while retaining them at the envelope level for consumers
        # that route on top-level metadata.
        payload = {"channel": channel_text, "action": action_text, "backend": result.backend, "items": result.items}
        return success_envelope(payload, channel=channel_text, action=action_text, backend=result.backend, meta=meta)
    except _ValidationError as exc:
        return error_envelope(_error_details(exc), channel=channel_text, action=action_text, backend="validation", meta={"elapsed_ms": round((time.monotonic() - started) * 1000, 3)})
    except _UnsupportedBackend as exc:
        return error_envelope({"code": "backend_unavailable", "message": str(exc)}, channel=channel_text, action=action_text, backend="unavailable", meta={"elapsed_ms": round((time.monotonic() - started) * 1000, 3)})
    except Exception as exc:
        return error_envelope(_error_details(exc), channel=channel_text, action=action_text, backend="channels.py", meta={"elapsed_ms": round((time.monotonic() - started) * 1000, 3)})


def config_info(root: Optional[str | Path] = None) -> Dict[str, Any]:
    """Return redacted config and layout information without writing files."""
    paths = state_paths(root)
    try:
        config = redact(load_config(root))
        error: Optional[Dict[str, Any]] = None
    except Exception as exc:
        config = {}
        error = _error_details(exc)
    result: Dict[str, Any] = {"state_root": str(paths["root"]), "paths": {key: str(value) for key, value in paths.items()}, "config": config, "layout": inspect_state_layout(root)}
    if error:
        result["config_error"] = error
    return result


def doctor_info(root: Optional[str | Path] = None) -> Dict[str, Any]:
    """Run local, read-only diagnostics."""
    module = load_channels_module()
    checks: Dict[str, Any] = {
        "state": inspect_state_layout(root),
        "channels_module": {"available": module is not None, "name": getattr(module, "__name__", None)},
        "channels": channels_info(),
        "credentials": {"password_store_read": False, "environment_credentials_read": False},
    }
    try:
        import playwright.sync_api  # type: ignore
    except Exception as exc:
        checks["playwright"] = {"available": False, "message": "Playwright is not installed; add-session cannot open a profile."}
    else:
        checks["playwright"] = {"available": True, "message": "Playwright Python package is installed; browser binary is checked when add-session runs."}
    healthy = bool(module is not None and checks["channels" ])
    # A missing optional channels module is a setup warning, not an exception;
    # doctor remains useful on a newly installed package.
    return {"healthy": healthy, "checks": checks, "read_only": True}


_OPEN_PLAYWRIGHT: List[Any] = []


def add_session(channel: Any, root: Optional[str | Path] = None, *, headless: bool = False) -> Dict[str, Any]:
    """Open an isolated Playwright profile for a channel.

    No default browser profile, password store, or environment credential is
    consulted. The profile is created only below ``~/.agent-reach-x/sessions``.
    """
    started = time.monotonic()
    try:
        channel_text = validate_channel(channel)
    except _ValidationError as exc:
        return error_envelope(_error_details(exc), channel=str(channel) if channel is not None else None, action="add-session", backend="validation")
    module = load_channels_module()
    metadata = {record["name"]: record for record in channels_info()}
    if metadata and channel_text not in metadata:
        return error_envelope({"code": "unknown_channel", "message": f"channel '{channel_text}' is not configured"}, channel=channel_text, action="add-session", backend="validation")
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return error_envelope({"code": "playwright_unavailable", "message": "Playwright is not installed. Install it with 'pip install playwright' and then run 'python -m playwright install chromium'."}, channel=channel_text, action="add-session", backend="playwright", meta={"elapsed_ms": round((time.monotonic() - started) * 1000, 3)})
    paths = state_paths(root)
    # Importing Playwright happens before any local mutation so a setup error is
    # fully read-only. The profile itself is isolated under the documented root.
    try:
        paths["root"].mkdir(parents=True, exist_ok=True)
        paths["sessions"].mkdir(parents=True, exist_ok=True)
        profile = paths["sessions"] / channel_text
        suffix = 2
        while profile.exists():
            profile = paths["sessions"] / f"{channel_text}-{suffix}"
            suffix += 1
        profile.mkdir(parents=False, exist_ok=False)
        playwright = sync_playwright().start()
        browser_type = getattr(playwright, "chromium", None)
        if browser_type is None:
            raise RuntimeError("Playwright Chromium backend is unavailable")
        context = browser_type.launch_persistent_context(str(profile), headless=bool(headless))
    except Exception as exc:
        # Best-effort removal is limited to the just-created empty profile; do
        # not touch an existing profile or any unrelated state.
        try:
            if "profile" in locals() and profile.is_dir() and not any(profile.iterdir()):
                profile.rmdir()
        except Exception:
            pass
        message = str(exc).strip() or exc.__class__.__name__
        if "executable" in message.lower() or "browser" in message.lower() or "chromium" in message.lower():
            message = "Playwright is installed but Chromium is unavailable. Run 'python -m playwright install chromium' and retry."
        return error_envelope({"code": "playwright_setup_error", "message": message[:1000]}, channel=channel_text, action="add-session", backend="playwright", meta={"elapsed_ms": round((time.monotonic() - started) * 1000, 3)})
    _OPEN_PLAYWRIGHT.extend((playwright, context))
    return success_envelope({"channel": channel_text, "profile": str(profile), "isolated": True, "headless": bool(headless)}, channel=channel_text, action="add-session", backend="playwright", meta={"elapsed_ms": round((time.monotonic() - started) * 1000, 3)})


# Management aliases used by small embedders.
list_channels = channels_info
config = config_info
doctor = doctor_info

