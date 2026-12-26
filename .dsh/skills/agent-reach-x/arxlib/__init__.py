"""Agent Reach X read-only core package.

The public entry points live in :mod:`arxlib.core`; ``python -m arxlib``
invokes :mod:`arxlib.cli`.
"""
from .core import (
    API_VERSION,
    DispatchResult,
    add_session,
    available_channels,
    channels_info,
    config_info,
    dispatch,
    doctor_info,
    error_envelope,
    make_envelope,
    run_channel,
    success_envelope,
)

__all__ = [
    "API_VERSION",
    "DispatchResult",
    "add_session",
    "available_channels",
    "channels_info",
    "config_info",
    "dispatch",
    "doctor_info",
    "error_envelope",
    "make_envelope",
    "run_channel",
    "success_envelope",
]

__version__ = "1.0.0"
