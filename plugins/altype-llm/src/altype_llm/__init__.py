"""Standalone LLM command plugin for Altype (gptel-style composable presets)."""

from .cli import main, run_details, run_request
from .presets import PresetError, PresetInfo, PresetRegistry, builtin_presets, resolve_effective
from .transports import AIError, Transport, default_transport

__all__ = [
    "AIError",
    "PresetError",
    "PresetInfo",
    "PresetRegistry",
    "Transport",
    "builtin_presets",
    "default_transport",
    "main",
    "resolve_effective",
    "run_details",
    "run_request",
]
