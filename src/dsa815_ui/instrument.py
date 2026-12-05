"""Rigol DSA815 driver (DSA800-series SCPI command set)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np

from .scpi import ScpiClient, ScpiError, ScpiTimeout

log = logging.getLogger(__name__)

# Settings queries answer within ~150 ms; an unanswered one should not stall for long.
SETTINGS_TIMEOUT = 2.0

DETECTORS = ["POS", "NEG", "SAMP", "NORM", "RMS", "VAV", "QPE"]
TRACE_MODES = ["WRIT", "MAXH", "MINH", "VIEW", "BLANK", "VID", "POW"]

# DSA815 hardware limits (used for sanity checks, the instrument clamps the rest)
F_MIN = 0.0
F_MAX = 1.5e9

# setting name -> (query command, set command template, kind)
#   kind: "f" = float, "b" = boolean (ON/OFF), "s" = enumerated string
SETTINGS: dict[str, tuple[str, str, str]] = {
    "center":        (":SENS:FREQ:CENT?", ":SENS:FREQ:CENT {}", "f"),
    "span":          (":SENS:FREQ:SPAN?", ":SENS:FREQ:SPAN {}", "f"),
    "start":         (":SENS:FREQ:STAR?", ":SENS:FREQ:STAR {}", "f"),
    "stop":          (":SENS:FREQ:STOP?", ":SENS:FREQ:STOP {}", "f"),
    "ref_level":     (":DISP:WIN:TRAC:Y:SCAL:RLEV?", ":DISP:WIN:TRAC:Y:SCAL:RLEV {}", "f"),
    "scale_div":     (":DISP:WIN:TRAC:Y:SCAL:PDIV?", ":DISP:WIN:TRAC:Y:SCAL:PDIV {}", "f"),
    "attenuation":   (":SENS:POW:RF:ATT?", ":SENS:POW:RF:ATT {}", "f"),
    "att_auto":      (":SENS:POW:RF:ATT:AUTO?", ":SENS:POW:RF:ATT:AUTO {}", "b"),
    "preamp":        (":SENS:POW:RF:GAIN:STAT?", ":SENS:POW:RF:GAIN:STAT {}", "b"),
    "rbw":           (":SENS:BAND:RES?", ":SENS:BAND:RES {}", "f"),
    "rbw_auto":      (":SENS:BAND:RES:AUTO?", ":SENS:BAND:RES:AUTO {}", "b"),
    "vbw":           (":SENS:BAND:VID?", ":SENS:BAND:VID {}", "f"),
    "vbw_auto":      (":SENS:BAND:VID:AUTO?", ":SENS:BAND:VID:AUTO {}", "b"),
    "sweep_time":    (":SENS:SWE:TIME?", ":SENS:SWE:TIME {}", "f"),
    "sweep_auto":    (":SENS:SWE:TIME:AUTO?", ":SENS:SWE:TIME:AUTO {}", "b"),
    "detector":      (":SENS:DET:FUNC?", ":SENS:DET:FUNC {}", "s"),
    "trace_mode":    (":TRAC1:MODE?", ":TRAC1:MODE {}", "s"),
    "continuous":    (":INIT:CONT?", ":INIT:CONT {}", "b"),
}

# Order in which settings are applied. Manual values are written before their
# AUTO flags are evaluated so that "value + auto=False" ends up in manual mode.
APPLY_ORDER = [
    "start", "stop", "center", "span",
    "ref_level", "scale_div",
    "att_auto", "attenuation", "preamp",
    "rbw_auto", "rbw", "vbw_auto", "vbw",
    "sweep_auto", "sweep_time",
    "detector", "trace_mode", "continuous",
]

# Writing a manual value implicitly turns AUTO off on the instrument.
AUTO_FLAG = {"attenuation": "att_auto", "rbw": "rbw_auto", "vbw": "vbw_auto", "sweep_time": "sweep_auto"}


def _to_bool(reply: str) -> bool:
    return reply.strip().upper() in ("1", "ON", "TRUE")


def _parse_reply(reply: str, kind: str) -> Any:
    if kind == "f":
        return float(reply)
    if kind == "b":
        return _to_bool(reply)
    return reply.strip().strip('"').upper()


def parse_trace(text: str) -> np.ndarray:
    """Parse a comma separated ASCII trace (block header already stripped)."""
    text = text.strip()
    if text.startswith("#"):  # header still attached, e.g. from a readline()
        n = int(text[1])
        text = text[2 + n:]
    values = [v for v in text.replace("\n", ",").split(",") if v.strip()]
    if not values:
        raise ScpiError("empty trace")
    return np.asarray([float(v) for v in values], dtype=float)


@dataclass
class Axis:
    start: float
    stop: float
    span: float
    sweep_time: float
    ref_level: float
    scale_div: float
    rbw: float | None = None
    vbw: float | None = None

    @property
    def zero_span(self) -> bool:
        return self.span == 0


class DSA815:
    def __init__(self, client: ScpiClient):
        self.client = client
        self.idn: str = ""
        self.unsupported: set[str] = set()  # settings whose query got no reply

    @property
    def connected(self) -> bool:
        return self.client.connected

    async def initialize(self) -> str:
        self.idn = await self.client.query("*IDN?")
        await self.client.write(":FORM:TRAC:DATA ASC")
        await self.client.write(":UNIT:POW DBM")
        await self.errors()  # clear the error queue
        return self.idn

    async def close(self) -> None:
        await self.client.close()

    # -- generic --------------------------------------------------------
    async def errors(self, limit: int = 20) -> list[str]:
        """Drain the instrument error queue and return any errors."""
        out: list[str] = []
        for _ in range(limit):
            reply = await self.client.query(":SYST:ERR?")
            code = reply.split(",", 1)[0].strip().lstrip("+")
            if code in ("0", ""):
                break
            out.append(reply)
        return out

    async def scpi(self, command: str, timeout: float | None = None) -> dict[str, Any]:
        """Send a raw command. Queries return the reply; writes return the error queue."""
        command = command.strip()
        if not command:
            raise ValueError("empty command")
        if command.endswith("?") or "?" in command.split(";")[-1]:
            if "TRAC" in command.upper() and "DATA" in command.upper():
                reply = await self.client.query_block(command, timeout=timeout)
            else:
                reply = await self.client.query(command, timeout=timeout)
            return {"command": command, "reply": reply}
        await self.client.write(command)
        return {"command": command, "reply": None, "errors": await self.errors()}

    async def preset(self) -> None:
        await self.client.write(":SYST:PRES")
        await self.client.query("*OPC?", timeout=15)
        await self.client.write(":FORM:TRAC:DATA ASC")

    # -- settings -------------------------------------------------------
    async def get_settings(self) -> dict[str, Any]:
        """Read all settings. Queries the firmware does not answer come back as None
        and are not sent again during this session (e.g. :TRAC1:MODE? on fw 00.01.16)."""
        result: dict[str, Any] = {}
        for name, (query, _, kind) in SETTINGS.items():
            if name in self.unsupported:
                result[name] = None
                continue
            try:
                result[name] = _parse_reply(await self.client.query(query, timeout=SETTINGS_TIMEOUT), kind)
            except ScpiTimeout:
                log.warning("instrument does not answer %s; skipping %r from now on", query, name)
                self.unsupported.add(name)
                result[name] = None
            except ValueError:
                result[name] = None
        return result

    async def apply_settings(self, values: dict[str, Any]) -> list[str]:
        """Write the given settings and return any instrument errors."""
        values = {k: v for k, v in values.items() if v is not None}
        unknown = set(values) - set(SETTINGS)
        if unknown:
            raise ValueError(f"unknown settings: {sorted(unknown)}")
        # If both a range (start/stop) and center/span are given, start/stop wins.
        if "start" in values or "stop" in values:
            values.pop("center", None)
            values.pop("span", None)
        # A manual value only sticks if AUTO is not re-enabled afterwards.
        for value_key, auto_key in AUTO_FLAG.items():
            if value_key in values and values.get(auto_key) is True:
                values.pop(value_key)
        for name in APPLY_ORDER:
            if name not in values:
                continue
            _, template, kind = SETTINGS[name]
            value = values[name]
            if kind == "b":
                arg = "ON" if value else "OFF"
            elif kind == "s":
                arg = str(value).upper()
            else:
                arg = f"{float(value):.10g}"
            await self.client.write(template.format(arg))
        return await self.errors()

    async def get_axis(self) -> Axis:
        q = self.client.query
        start = float(await q(":SENS:FREQ:STAR?"))
        stop = float(await q(":SENS:FREQ:STOP?"))
        span = float(await q(":SENS:FREQ:SPAN?"))
        swt = float(await q(":SENS:SWE:TIME?"))
        rlev = float(await q(":DISP:WIN:TRAC:Y:SCAL:RLEV?"))
        pdiv = float(await q(":DISP:WIN:TRAC:Y:SCAL:PDIV?"))
        rbw = float(await q(":SENS:BAND:RES?"))
        vbw = float(await q(":SENS:BAND:VID?"))
        return Axis(start, stop, span, swt, rlev, pdiv, rbw, vbw)

    # -- acquisition ----------------------------------------------------
    async def single_sweep(self, sweep_time: float) -> None:
        """Trigger one sweep and wait until it has finished."""
        await self.client.write(":INIT:CONT OFF")
        await self.client.write(":INIT")
        await self.client.query("*OPC?", timeout=max(10.0, sweep_time * 2 + 5))

    async def get_trace(self, trace: int = 1) -> np.ndarray:
        reply = await self.client.query_block(f":TRAC:DATA? TRACE{trace}", timeout=10)
        return parse_trace(reply)

    async def marker_peak(self, marker: int = 1) -> tuple[float, float]:
        """Use the instrument's peak search on a marker; return (Hz, dBm)."""
        await self.client.write(f":CALC:MARK{marker}:STAT ON")
        await self.client.write(f":CALC:MARK{marker}:PEAK:MAX")
        freq = float(await self.client.query(f":CALC:MARK{marker}:X?"))
        amp = float(await self.client.query(f":CALC:MARK{marker}:Y?"))
        return freq, amp

    async def marker_to_center(self, marker: int = 1) -> None:
        await self.client.write(f":CALC:MARK{marker}:STAT ON")
        await self.client.write(f":CALC:MARK{marker}:PEAK:MAX")
        await self.client.write(f":CALC:MARK{marker}:CENT")
