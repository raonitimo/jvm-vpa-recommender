# SPDX-License-Identifier: AGPL-3.0-or-later
"""Kubernetes quantity strings <-> program units (cores / bytes).

Only non-negative, finite quantities are accepted: resource requests are never
negative, and rejecting them early keeps garbage out of the engine.

Parsing is done on ``str`` only; anything else raises ``ValueError`` so callers
need a single ``except`` clause.
"""

from __future__ import annotations

import math
import re

_NUMBER = r"(?:\d+(?:\.\d*)?|\.\d+)"
_SUFFIXED = re.compile(rf"^(?P<num>{_NUMBER})(?P<suffix>[A-Za-z]*)$")
_EXPONENT = re.compile(rf"^(?P<num>{_NUMBER})[eE](?P<exp>[+-]?\d+)(?P<suffix>m?)$")

_CPU_SUFFIXES: dict[str, float] = {"": 1.0, "m": 1e-3}
_MEMORY_SUFFIXES: dict[str, float] = {
    "": 1,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "P": 1e15,
    "E": 1e18,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
}


def _parse_quantity(text: object, suffixes: dict[str, float], kind: str) -> float:
    if not isinstance(text, str):
        raise ValueError(f"invalid {kind} quantity {text!r}: expected a string")
    stripped = text.strip()
    # "1E" is an exa suffix but "1E3" is an exponent: try the suffix form first.
    match = _SUFFIXED.match(stripped)
    if match and match["suffix"] in suffixes:
        value = float(match["num"]) * suffixes[match["suffix"]]
    elif (exp := _EXPONENT.match(stripped)) and exp["suffix"] in suffixes:
        value = float(f"{exp['num']}e{exp['exp']}") * suffixes[exp["suffix"]]
    else:
        raise ValueError(f"invalid {kind} quantity {text!r}")
    if not math.isfinite(value):
        raise ValueError(f"invalid {kind} quantity {text!r}: not finite")
    return value


def _require_non_negative_finite(value: float, kind: str) -> None:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid {kind} value {value!r}: must be finite and >= 0")


def parse_cpu(text: str) -> float:
    """Parse a CPU quantity (``250m``, ``0.5``, ``2``) into cores."""
    return _parse_quantity(text, _CPU_SUFFIXES, "cpu")


def parse_memory(text: str) -> float:
    """Parse a memory quantity (``1536Mi``, ``1G``, ``129e6``, ``1024``) into bytes."""
    return _parse_quantity(text, _MEMORY_SUFFIXES, "memory")


def format_cpu(cores: float) -> str:
    """Format cores as millicores (``250m``); whole cores are written without suffix."""
    _require_non_negative_finite(cores, "cpu")
    millicores = round(cores * 1000)
    if millicores % 1000 == 0:
        return str(millicores // 1000)
    return f"{millicores}m"


def format_memory(num_bytes: float) -> str:
    """Format bytes as a plain integer string (valid Kubernetes quantity)."""
    _require_non_negative_finite(num_bytes, "memory")
    return str(round(num_bytes))
