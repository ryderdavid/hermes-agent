"""Reference semantics of the Hermes catalog's arithmetic functions.

The functions run on the device, inside the renderer; the gateway never evaluates a surface. This module
states what they must return, and the golden cases in ``tests/fixtures/ui_surfaces/functions/`` are
produced from it, so every client implementation is checked against one definition.

An argument that is a number is used as it is. A string that reads as a finite number counts as that
number. Anything else (missing, ``null``, a boolean, other text, a list, an object) counts as 0.
"""

from __future__ import annotations

import math
from typing import Any, Callable


def number(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else 0.0
    if isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return 0.0
        return parsed if math.isfinite(parsed) else 0.0
    return 0.0


def _round(value: Any, decimals: Any = 0) -> float:
    """Halves away from zero, on the double ``value * 10**decimals`` (so 1.005 at two places is 1.0:
    the double below 1.005 times 100 is under 100.5). ``decimals`` is clamped to 0..10."""
    scale = 10.0 ** min(max(int(number(decimals)), 0), 10)
    scaled = abs(number(value)) * scale
    whole = math.floor(scaled)
    if scaled - whole >= 0.5:
        whole += 1
    return math.copysign(whole / scale, number(value)) if whole else 0.0


FUNCTIONS: dict[str, Callable[..., float]] = {
    "add": lambda a=None, b=None: number(a) + number(b),
    "subtract": lambda a=None, b=None: number(a) - number(b),
    "multiply": lambda a=None, b=None: number(a) * number(b),
    "divide": lambda a=None, b=None: number(a) / number(b) if number(b) else 0.0,
    "round": lambda value=None, decimals=0: _round(value, decimals),
    "min": lambda a=None, b=None: min(number(a), number(b)),
    "max": lambda a=None, b=None: max(number(a), number(b)),
    "percent": lambda value=None, total=None: number(value) / number(total) * 100 if number(total) else 0.0,
}


def evaluate(name: str, args: dict) -> float:
    """The value of one call. An integral result is still a float here; clients compare numerically."""
    return FUNCTIONS[name](**args)
