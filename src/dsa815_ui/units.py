"""Parsing and formatting of engineering quantities ("100 MHz", "30k", "20 ms")."""

from __future__ import annotations

import math
import re

_NUM_RE = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([a-zA-Zµμ]*)\s*$")

# Frequency suffixes are case-insensitive: in RF work "m" always means MHz.
FREQ_UNITS = {
    "": 1.0, "hz": 1.0,
    "k": 1e3, "khz": 1e3,
    "m": 1e6, "mhz": 1e6, "meg": 1e6,
    "g": 1e9, "ghz": 1e9,
}

# Time suffixes are case-sensitive-ish; normalised to lower case, "m" == milli.
TIME_UNITS = {
    "": 1.0, "s": 1.0,
    "ms": 1e-3, "m": 1e-3,
    "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "u": 1e-6,
    "ns": 1e-9, "n": 1e-9,
}

LEVEL_UNITS = {"": 1.0, "db": 1.0, "dbm": 1.0}


def _parse(value: float | int | str, table: dict[str, float], what: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"invalid {what}: {value!r}")
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        m = _NUM_RE.match(str(value))
        if not m:
            raise ValueError(f"invalid {what}: {value!r}")
        number, suffix = m.groups()
        key = suffix.lower()
        if key not in table:
            raise ValueError(f"unknown {what} unit {suffix!r} in {value!r}")
        result = float(number) * table[key]
    if not math.isfinite(result):
        raise ValueError(f"invalid {what}: {value!r}")
    return result


def parse_frequency(value: float | int | str) -> float:
    """Return a frequency in Hz. Accepts numbers (Hz) or strings like '433.92 MHz', '30k'."""
    return _parse(value, FREQ_UNITS, "frequency")


def parse_time(value: float | int | str) -> float:
    """Return a time in seconds. Accepts numbers (s) or strings like '20 ms'."""
    return _parse(value, TIME_UNITS, "time")


def parse_level(value: float | int | str) -> float:
    """Return a level in dB/dBm. Accepts numbers or strings like '-20 dBm'."""
    return _parse(value, LEVEL_UNITS, "level")


def format_frequency(hz: float, digits: int = 6) -> str:
    """Format a frequency with an SI prefix, e.g. 433920000 -> '433.92 MHz'."""
    a = abs(hz)
    for div, unit in ((1e9, "GHz"), (1e6, "MHz"), (1e3, "kHz")):
        if a >= div:
            return f"{hz / div:.{digits}g} {unit}"
    return f"{hz:.{digits}g} Hz"
