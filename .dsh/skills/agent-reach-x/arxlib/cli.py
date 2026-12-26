"""Argparse command line interface for Agent Reach X.

The CLI emits exactly one JSON object for every invocation.  Channel commands
are routed as ``<channel> <action> [args]``; management commands are
``channels``, ``doctor``, ``config``, and ``add-session <channel>``.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import core
from .core import error_envelope, success_envelope
from .state import load_config, redact, save_config, state_paths

# Ensure UTF-8 stdout on Windows (cp1252) to avoid UnicodeEncodeError
# when printing emoji or non-Latin characters from channel results.
if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", write_through=True)
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", write_through=True)
    except Exception:
        pass

_SAFE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_SENSITIVE_WORDS = ("password", "passwd", "secret", "token", "credential", "cookie", "private_key", "privatekey")
_MAX_LIMIT = 100


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arx",
        description="Agent Reach X read-only internet research CLI",
        add_help=True,
    )
    parser.add_argument("--timeout", type=float, default=core.DEFAULT_TIMEOUT, help="network timeout in seconds (max 300)")
    parser.add_argument("--state-root", dest="state_root", help="local state root (or use AGENT_REACH_X_HOME)")
    parser.add_argument("--args", "--json-args", dest="json_args", help="JSON object merged into channel arguments")
    parser.add_argument("--pretty", action="store_true", help="indent the JSON response")
    parser.add_argument("command", nargs="?", help="management command or channel name")
    parser.add_argument("action", nargs="?", help="channel action")
    parser.add_argument("rest", nargs=argparse.REMAINDER, help="action arguments")
    return parser


def _safe_error(message: str, code: str = "BAD_INPUT", *, hint: Optional[str] = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": str(message)[:1000]}
    if hint:
        error["hint"] = hint
    return error


def _json_object(text: str) -> Mapping[str, Any]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"--args must be valid JSON: {exc}") from exc
    if not isinstance(value, Mapping):
        raise ValueError("--args must be a JSON object")
    return value


def _parse_scalar(text: str) -> Any:
    # CLI values remain strings unless they are unambiguously JSON scalars.
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return text
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return text


def _safe_param_key(key: str) -> str:
    key = key.strip().replace("-", "_")
    if not _SAFE_KEY.fullmatch(key):
        raise ValueError(f"invalid argument name: {key!r}")
    lowered = key.lower()
    if any(word in lowered for word in _SENSITIVE_WORDS):
        raise ValueError(f"argument {key!r} is not accepted")
    return key


def _parse_action_args(tokens: Sequence[str], action: str, initial: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Parse flexible action flags without allowing unsafe key/value input."""
    params: Dict[str, Any] = dict(initial or {})
    positionals: List[str] = []
    index = 0
    while index < len(tokens):
        token = str(tokens[index])
        if token == "--":
            positionals.extend(str(item) for item in tokens[index + 1 :])
            break
        if token.startswith("--"):
            body = token[2:]
            if not body:
                raise ValueError("empty option")
            if "=" in body:
                raw_key, raw_value = body.split("=", 1)
                key = _safe_param_key(raw_key)
                value = _parse_scalar(raw_value)
            else:
                key = _safe_param_key(body)
                if key.startswith("no_"):
                    value = False
                elif index + 1 < len(tokens) and not str(tokens[index + 1]).startswith("-"):
                    index += 1
                    value = _parse_scalar(str(tokens[index]))
                else:
                    value = True
            if key == "limit":
                try:
                    value = int(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError("limit must be a positive integer") from exc
                if value < 1 or value > _MAX_LIMIT:
                    raise ValueError(f"limit must be between 1 and {_MAX_LIMIT}")
            params[key] = value
        else:
            positionals.append(token)
        index += 1

    # Common positional conventions documented by SKILL.md.
    if positionals:
        if "query" not in params and action in {"search"}:
            params["query"] = " ".join(positionals)
        elif action in {"read", "fetch", "video", "transcript", "issue", "job", "profile", "post", "thread", "subreddit", "repository", "repo", "user", "channel"}:
            params.setdefault("url", positionals[0])
            if len(positionals) > 1:
                params.setdefault("extra", positionals[1:])
        elif "query" not in params:
            params["query"] = " ".join(positionals)
    return params


def _management_channels() -> Dict[str, Any]:
    records = core.channels_info()
    # If an older adapter only exposes CHANNEL_ADAPTERS, core normalises those;
    # this branch keeps the CLI useful if a custom adapter returned no metadata.
    return success_envelope({"channels": records, "count": len(records)}, backend="channels", meta={"attempts": ["channels.metadata"], "read_only": True})


def _management_doctor(root: Optional[str]) -> Dict[str, Any]:
    result = core.doctor_info(root)
    return success_envelope(result, backend="doctor", meta={"attempts": ["doctor.local"], "read_only": True})


def _config_command(args: Sequence[str], root: Optional[str]) -> Dict[str, Any]:
    if not args or args[0].lower() in {"show", "get"}:
        return success_envelope(core.config_info(root), backend="config", meta={"attempts": ["config.read"], "read_only": True})
    if args[0].lower() != "set" or len(args) != 3:
        return error_envelope(_safe_error("usage: config [show|set KEY VALUE]", "BAD_INPUT"), backend="config", meta={"attempts": ["config.validate"]})
    key = args[1].strip()
    lowered = key.lower()
    if not _SAFE_KEY.fullmatch(key) or any(word in lowered for word in _SENSITIVE_WORDS):
        return error_envelope(_safe_error("config key is invalid or sensitive", "BAD_INPUT"), backend="config", meta={"attempts": ["config.validate"]})
    try:
        value = _parse_scalar(args[2])
        config = load_config(root)
        config[key] = value
        path = save_config(config, root)
    except Exception as exc:
        return error_envelope(_safe_error(str(exc), "CONFIG_WRITE_FAILED"), backend="config", meta={"attempts": ["config.write"]})
    # Local configuration is the sole intentional write in this management
    # command; no remote service or credential store is touched.
    return success_envelope({"path": str(path), "config": redact(config)}, backend="config", meta={"attempts": ["config.write"], "local_write": True, "read_only_remote": True})


def _rss_command(action: str, tokens: Sequence[str], root: Optional[str], timeout: float) -> Dict[str, Any]:
    """Route RSS actions to the optional local feed manager.

    Feed registration/removal modifies only ``feeds.json`` under the selected
    state root.  Network operations remain HTTP GET-only.
    """
    try:
        from .rss import FeedManager  # type: ignore
    except Exception as exc:
        return error_envelope(_safe_error(f"RSS support unavailable: {exc}", "NEED_SETUP"), channel="rss", action=action, backend="rss", meta={"attempts": ["rss.import"]})
    path = state_paths(root)["feeds"]
    # RSS manager's own state is feeds.json, as required by the package layout.
    manager = FeedManager(path, read_only=(action not in {"add", "remove"}), timeout=timeout)
    try:
        if action == "list":
            value = [feed.to_dict() for feed in manager.list()]
        elif action == "add":
            if not tokens:
                raise ValueError("rss add requires URL")
            url = tokens[0]
            name = None
            remaining = list(tokens[1:])
            for idx, token in enumerate(remaining):
                if token == "--name" and idx + 1 < len(remaining):
                    name = remaining[idx + 1]
                    break
            if not name:
                raise ValueError("rss add requires --name ALIAS")
            value = manager.add(url, title=name).to_dict()
        elif action == "remove":
            if not tokens:
                raise ValueError("rss remove requires ALIAS")
            value = manager.remove(tokens[0]).to_dict()
        elif action == "fetch":
            value = manager.fetch(tokens[0] if tokens else None)
            if hasattr(value, "to_dict"):
                value = value.to_dict()
            elif isinstance(value, list):
                value = [item.to_dict() if hasattr(item, "to_dict") else item for item in value]
        elif action == "digest":
            since = None
            if "--since" in tokens:
                idx = list(tokens).index("--since")
                if idx + 1 < len(tokens):
                    since = tokens[idx + 1]
            value = manager.digest(since=since)
        else:
            raise ValueError(f"unsupported rss action: {action}")
    except Exception as exc:
        return error_envelope(_safe_error(str(exc), "UPSTREAM_BROKEN"), channel="rss", action=action, backend="rss", meta={"attempts": [f"rss.{action}"]})
    return success_envelope(value, channel="rss", action=action, backend="rss", meta={"attempts": [f"rss.{action}"], "read_only_remote": True, "local_write": action in {"add", "remove"}})


def execute(argv: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    parser = _parser()
    namespace = parser.parse_args(list(argv) if argv is not None else None)
    command = namespace.command
    action = namespace.action
    root = namespace.state_root
    if not command:
        return error_envelope(_safe_error("a command is required; use --help for usage", "BAD_INPUT"), backend="cli", meta={"attempts": ["cli.parse"]})
    command = str(command).strip().lower()
    rest = list(namespace.rest or [])
    # argparse.REMAINDER leaves a leading ``--`` in some invocations.
    if rest and rest[0] == "--":
        rest = rest[1:]
    if command == "channels":
        if action or rest:
            return error_envelope(_safe_error("usage: channels", "BAD_INPUT"), backend="cli", meta={"attempts": ["cli.validate"]})
        return _management_channels()
    if command == "doctor":
        if action or rest:
            return error_envelope(_safe_error("usage: doctor", "BAD_INPUT"), backend="cli", meta={"attempts": ["cli.validate"]})
        return _management_doctor(root)
    if command == "config":
        config_args = ([] if action is None else [str(action)]) + rest
        return _config_command(config_args, root)
    if command == "add-session":
        if not action or rest:
            return error_envelope(_safe_error("usage: add-session <channel>", "BAD_INPUT"), backend="cli", meta={"attempts": ["cli.validate"]})
        return core.add_session(action, root, headless=False)
    if not action:
        return error_envelope(_safe_error("usage: <channel> <action> [args]", "BAD_INPUT"), backend="cli", meta={"attempts": ["cli.validate"]})
    try:
        timeout = core.validate_timeout(namespace.timeout)
        initial: Mapping[str, Any] = {}
        if namespace.json_args is not None:
            initial = _json_object(namespace.json_args)
        params = _parse_action_args(rest, str(action).lower(), initial)
        if command == "rss":
            return _rss_command(str(action).lower(), rest, root, timeout)
    except ValueError as exc:
        return error_envelope(_safe_error(str(exc), "BAD_INPUT"), channel=command, action=str(action), backend="cli", meta={"attempts": ["cli.parse"]})
    return core.dispatch(command, str(action), params, timeout)


def _dump(value: Mapping[str, Any], pretty: bool = False) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=False, indent=2 if pretty else None, separators=None if pretty else (",", ":"), default=str)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point; always prints one JSON envelope."""
    try:
        # ``execute`` uses argparse, whose SystemExit is handled below so users
        # still receive the package's JSON contract for invalid invocations.
        pretty = bool("--pretty" in (list(argv) if argv is not None else sys.argv[1:]))
        result = execute(argv)
    except SystemExit as exc:
        if int(exc.code or 0) == 0:
            return 0
        result = error_envelope(_safe_error("invalid command line; use --help for usage", "BAD_INPUT"), backend="cli", meta={"attempts": ["cli.parse"]})
        pretty = False
    except Exception as exc:
        result = error_envelope(_safe_error(str(exc), "CLI_ERROR"), backend="cli", meta={"attempts": ["cli.execute"]})
        pretty = False
    print(_dump(result, pretty=pretty))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
