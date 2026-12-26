"""Local, non-secret state helpers for Agent Reach X.

The state directory is deliberately small and predictable. None of the helpers
read operating-system credential stores, browser profiles, or environment values
other than the optional state-root override.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

STATE_DIR_NAME = ".agent-reach-x"
STATE_ROOT_ENV_VARS = ("AGENT_REACH_X_HOME", "ARX_STATE_ROOT")

DEFAULT_CONFIG: Dict[str, Any] = {"read_only": True, "timeout": 30}
_SENSITIVE_WORDS = ("password", "passwd", "secret", "token", "credential", "cookie", "private_key", "privatekey")


def get_state_root(root: Optional[os.PathLike[str] | str] = None) -> Path:
    """Return the configured state root without creating it."""
    if root is not None:
        return Path(root).expanduser()
    for name in STATE_ROOT_ENV_VARS:
        value = os.environ.get(name)
        if value:
            return Path(value).expanduser()
    return Path.home() / STATE_DIR_NAME


def state_paths(root: Optional[os.PathLike[str] | str] = None) -> Dict[str, Path]:
    """Return all documented paths used by Agent Reach X."""
    base = get_state_root(root)
    return {"root": base, "config": base / "config.yaml", "feeds": base / "feeds.json", "sessions": base / "sessions", "cache": base / "cache"}


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _dump_simple_yaml(value: Mapping[str, Any]) -> str:
    lines = []
    for key, item in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key):
            raise ValueError("config keys must be simple strings")
        if isinstance(item, (dict, list)):
            encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            lines.append(f"{key}: {encoded}")
        else:
            lines.append(f"{key}: {_yaml_scalar(item)}")
    return "\n".join(lines) + "\n"


def _parse_scalar(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    lowered = text.lower()
    if lowered in {"yes", "on"}:
        return True
    if lowered in {"no", "off"}:
        return False
    return text


def _parse_simple_yaml(text: str) -> Dict[str, Any]:
    """Parse conservative top-level YAML if PyYAML is unavailable."""
    result: Dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise ValueError("invalid config line")
        key, raw = stripped.split(":", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key):
            raise ValueError("invalid config key")
        result[key] = _parse_scalar(raw)
    return result


def _merge_defaults(config: Mapping[str, Any]) -> Dict[str, Any]:
    result = dict(DEFAULT_CONFIG)
    result.update(dict(config))
    return result


def load_config(root: Optional[os.PathLike[str] | str] = None) -> Dict[str, Any]:
    """Load local config safely, returning defaults when absent.

    No credential-store or browser-profile lookup is performed. Malformed files
    raise ``ValueError`` so callers can report a useful error.
    """
    path = state_paths(root)["config"]
    if not path.is_file():
        return dict(DEFAULT_CONFIG)
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return dict(DEFAULT_CONFIG)
    try:
        parsed: Any = json.loads(text)
    except Exception:
        try:
            import yaml  # type: ignore
        except Exception:
            parsed = _parse_simple_yaml(text)
        else:
            parsed = yaml.safe_load(text)
    if parsed is None:
        return dict(DEFAULT_CONFIG)
    if not isinstance(parsed, Mapping):
        raise ValueError("config.yaml must contain a mapping")
    return _merge_defaults(parsed)


def redact(value: Any) -> Any:
    """Return a display-safe copy with sensitive-looking keys redacted."""
    if isinstance(value, Mapping):
        result: Dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if any(word in key_text.lower() for word in _SENSITIVE_WORDS):
                result[key_text] = "<redacted>"
            else:
                result[key_text] = redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def save_config(config: Mapping[str, Any], root: Optional[os.PathLike[str] | str] = None) -> Path:
    """Explicitly write config.yaml; read-only commands never call this."""
    if not isinstance(config, Mapping):
        raise TypeError("config must be a mapping")
    try:
        json.dumps(config)
    except (TypeError, ValueError) as exc:
        raise ValueError("config must be JSON-compatible") from exc
    paths = state_paths(root)
    paths["root"].mkdir(parents=True, exist_ok=True)
    paths["config"].write_text(_dump_simple_yaml(config), encoding="utf-8")
    return paths["config"]


def ensure_state_layout(root: Optional[os.PathLike[str] | str] = None) -> Dict[str, Path]:
    """Create the documented local layout (explicitly mutating operation)."""
    paths = state_paths(root)
    paths["root"].mkdir(parents=True, exist_ok=True)
    paths["sessions"].mkdir(parents=True, exist_ok=True)
    paths["cache"].mkdir(parents=True, exist_ok=True)
    if not paths["config"].exists():
        paths["config"].write_text(_dump_simple_yaml(DEFAULT_CONFIG), encoding="utf-8")
    if not paths["feeds"].exists():
        # RSS FeedManager stores registrations and validators in this single
        # JSON document.  Keep the shape valid even before the first add.
        paths["feeds"].write_text('{"version":1,"feeds":{},"cache":{}}\n', encoding="utf-8")
    return paths


def inspect_state_layout(root: Optional[os.PathLike[str] | str] = None) -> Dict[str, Any]:
    """Inspect state layout without creating or modifying anything."""
    paths = state_paths(root)
    return {"root": str(paths["root"]), "exists": paths["root"].is_dir(), "files": {"config": paths["config"].is_file(), "feeds": paths["feeds"].is_file()}, "directories": {"sessions": paths["sessions"].is_dir(), "cache": paths["cache"].is_dir()}}


def new_session_dir(channel: str, root: Optional[os.PathLike[str] | str] = None) -> Path:
    """Create a new isolated session directory for ``channel``."""
    if not isinstance(channel, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", channel):
        raise ValueError("invalid channel name")
    paths = ensure_state_layout(root)
    base = paths["sessions"] / channel
    candidate = base
    index = 2
    while candidate.exists():
        candidate = paths["sessions"] / f"{channel}-{index}"
        index += 1
    candidate.mkdir(parents=False, exist_ok=False)
    return candidate


state_root = get_state_root
get_paths = state_paths
read_config = load_config
inspect = inspect_state_layout

__all__ = ["DEFAULT_CONFIG", "STATE_DIR_NAME", "ensure_state_layout", "get_state_root", "get_paths", "inspect_state_layout", "load_config", "new_session_dir", "redact", "save_config", "state_paths"]
