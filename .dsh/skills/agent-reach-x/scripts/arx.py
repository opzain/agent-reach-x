#!/usr/bin/env python3
"""Agent Reach X command wrapper.

This file keeps the skill runnable directly without package installation. It
loads the sibling ``arxlib`` package and emits one JSON envelope per command.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from arxlib.cli import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
