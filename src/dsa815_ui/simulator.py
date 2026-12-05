"""A small Rigol DSA815 simulator speaking the SCPI subset used by this project.

Run `dsa815-sim --port 5555` and point the UI at 127.0.0.1:5555 to try
everything without hardware. Simulated signals:

  *  100.000 MHz  CW carrier, -20 dBm
  *  433.920 MHz  drifting carrier, ~-45 dBm
  *  868.300 MHz  bursty signal (on ~30 % of the time), -35 dBm  -> good for alarms
  * 1200.000 MHz  weak carrier, -70 dBm
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import random
import time

import numpy as np

log = logging.getLogger("dsa815.sim")

POINTS = 601

# Long-form SCPI keywords -> short form (enough for the commands we accept)
_SHORT = {
    "SENSE": "SENS", "FREQUENCY": "FREQ", "CENTER": "CENT", "START": "STAR", "SPAN": "SPAN",
    "DISPLAY": "DISP", "WINDOW": "WIN", "TRACE": "TRAC", "SCALE": "SCAL", "RLEVEL": "RLEV",
    "PDIVISION": "PDIV", "POWER": "POW", "ATTENUATION": "ATT", "STATE": "STAT",
    "BANDWIDTH": "BAND", "BWIDTH": "BAND", "BWID": "BAND", "RESOLUTION": "RES", "VIDEO": "VID",
    "SWEEP": "SWE", "POINTS": "POIN", "DETECTOR": "DET", "FUNCTION": "FUNC",
    "INITIATE": "INIT", "CONTINUOUS": "CONT", "IMMEDIATE": "IMM", "CALCULATE": "CALC",
    "MARKER": "MARK", "MAXIMUM": "MAX", "FORMAT": "FORM", "SYSTEM": "SYST", "ERROR": "ERR",
    "PRESET": "PRES", "ASCII": "ASC", "WRITE": "WRIT", "MAXHOLD": "MAXH", "MINHOLD": "MINH",
    "POSITIVE": "POS", "NEGATIVE": "NEG", "SAMPLE": "SAMP", "NORMAL": "NORM",
}

_ENUM_SHORT = {"WRITE": "WRIT", "MAXHOLD": "MAXH", "MINHOLD": "MINH", "POSITIVE": "POS",
               "NEGATIVE": "NEG", "SAMPLE": "SAMP", "NORMAL": "NORM", "VIDEOAVG": "VID",
               "POWERAVG": "POW", "BLANK": "BLANK", "VIEW": "VIEW", "RMS": "RMS",
               "VAVERAGE": "VAV", "QPEAK": "QPE"}


def normalize(header: str) -> str:
    nodes = []
    for node in header.strip().lstrip(":").upper().split(":"):
        digits = ""
        while node and node[-1].isdigit():
            digits = node[-1] + digits
            node = node[:-1]
        query = node.endswith("?")
        node = node.rstrip("?")
        nodes.append(_SHORT.get(node, node) + digits + ("?" if query else ""))
    if nodes and nodes[0] == "SENS":
        nodes = nodes[1:]
    return ":" + ":".join(nodes)


def _round_bw(v: float) -> float:
    """Snap to the 1-3-10 sequence like the real instrument."""
    v = max(10.0, min(1e6, v))
    decade = 10 ** math.floor(math.log10(v))
    for m in (1, 3, 10):
        if v <= m * decade * 1.0001:
            return m * decade
    return 10 * decade


class SimState:
    def __init__(self) -> None:
        self.preset()
        self.errors: list[str] = []
        self.t0 = time.time()

    def preset(self) -> None:
        self.start, self.stop = 0.0, 1.5e9
        self.rlev, self.pdiv = 0.0, 10.0
        self.att, self.att_auto = 10.0, True
        self.preamp = False
        self.rbw, self.rbw_auto = 1e6, True
        self.vbw, self.vbw_auto = 1e6, True
        self.swt, self.swt_auto = 0.1, True
        self.det = "POS"
        self.trace_mode = "WRIT"
        self.cont = True
        self.held: np.ndarray | None = None
        self.marker_x = 0.0
        self.marker_on = False
        self.trace_format = "ASC"
        self._auto()

    # -- coupled parameters --------------------------------------------------
    @property
    def span(self) -> float:
        return self.stop - self.start

    @property
    def center(self) -> float:
        return (self.start + self.stop) / 2

    def set_center(self, f: float) -> None:
        half = self.span / 2
        f = min(max(f, 0.0), 1.5e9)
        half = min(half, f, 1.5e9 - f)
        self.start, self.stop = f - half, f + half

    def set_span(self, s: float) -> None:
        c = self.center
        s = min(max(s, 0.0), 1.5e9)
        half = min(s / 2, c, 1.5e9 - c) if s > 0 else 0.0
        if s > 0 and half < s / 2:  # span does not fit around center -> shift center
            c = min(max(c, s / 2), 1.5e9 - s / 2)
            half = s / 2
        self.start, self.stop = c - half, c + half
        self._auto()

    def _auto(self) -> None:
        if self.rbw_auto:
            self.rbw = _round_bw(self.span / 600 * 3) if self.span > 0 else 1e6
        if self.vbw_auto:
            self.vbw = self.rbw
        if self.att_auto:
            self.att = max(0.0, min(30.0, self.rlev + 10))
        if self.swt_auto:
            self.swt = max(0.01, 2.0 * self.span / (self.rbw * self.vbw) if self.span else 0.01)
            self.swt = min(self.swt, 5.0)
        self.held = None

    # -- spectrum ------------------------------------------------------------
    def trace(self) -> np.ndarray:
        t = time.time() - self.t0
        zero_span = self.span == 0
        freqs = np.full(POINTS, self.center) if zero_span else np.linspace(self.start, self.stop, POINTS)
        bin_w = self.span / (POINTS - 1) if not zero_span else 0.0
        sigma = max(self.rbw / 2.355, bin_w / 2.0, 1.0)

        noise_dbm = -105 + 10 * math.log10(self.rbw / 1e3) + (self.att - 10) - (15 if self.preamp else 0)
        noise_dbm = max(noise_dbm, -150)
        vbw_smooth = max(0.15, min(1.0, math.sqrt(self.vbw / self.rbw)))
        noise_lin = 10 ** (noise_dbm / 10) * np.random.exponential(1.0, POINTS) ** vbw_smooth

        signals = [
            (100e6, -20.0),
            (433.92e6 + 15e3 * math.sin(t * 0.7), -45.0 + 2 * math.sin(t * 0.3)),
            (1200e6, -70.0),
        ]
        if (t % 10.0) < 3.0:  # bursty ISM signal
            signals.append((868.3e6, -35.0))
        # harmonics of the 100 MHz carrier
        signals += [(200e6, -62.0), (300e6, -68.0)]

        total = noise_lin.copy()
        for f0, p in signals:
            d = (freqs - f0) / sigma
            total += 10 ** (p / 10) * np.exp(-0.5 * d * d)
        amps = 10 * np.log10(total)
        amps += np.random.normal(0, 0.15, POINTS)
        amps = np.minimum(amps, self.rlev + 10)  # ADC overload-ish clip

        if self.trace_mode == "MAXH":
            self.held = amps if self.held is None or self.held.size != POINTS else np.maximum(self.held, amps)
            return self.held
        if self.trace_mode == "MINH":
            self.held = amps if self.held is None or self.held.size != POINTS else np.minimum(self.held, amps)
            return self.held
        self.held = None
        return amps


class SimProtocol:
    def __init__(self, state: SimState, quirks: bool = True):
        self.s = state
        # Mimic firmware 00.01.16: some queries are silently ignored (no reply, no error).
        self.quirks = quirks

    def handle(self, line: str) -> str | None:
        replies = []
        for cmd in line.split(";"):
            cmd = cmd.strip()
            if not cmd:
                continue
            try:
                r = self._one(cmd)
            except (ValueError, IndexError):
                self.s.errors.append('-224,"Illegal parameter value"')
                r = None
            if r is not None:
                replies.append(r)
        return ";".join(replies) if replies else None

    def _one(self, cmd: str) -> str | None:
        s = self.s
        parts = cmd.split(None, 1)
        head = normalize(parts[0])
        arg = parts[1].strip() if len(parts) > 1 else ""
        argu = arg.upper()

        def onoff(a: str) -> bool:
            return a.upper() in ("ON", "1", "TRUE")

        def num(a: str) -> float:
            m = a.strip().upper().replace(" ", "")
            mult = 1.0
            for suf, k in (("GHZ", 1e9), ("MHZ", 1e6), ("KHZ", 1e3), ("HZ", 1.0), ("DBM", 1.0),
                           ("DB", 1.0), ("MS", 1e-3), ("US", 1e-6), ("S", 1.0)):
                if m.endswith(suf):
                    m, mult = m[: -len(suf)], k
                    break
            return float(m) * mult

        q = {
            "*IDN?": "Rigol Technologies,DSA815,DSA8SIM000001,00.01.19.00.02",
            "*OPC?": "1",
            ":SYST:ERR?": s.errors.pop(0) if s.errors else '0,"No error"',
            ":FREQ:CENT?": f"{s.center:.6e}",
            ":FREQ:SPAN?": f"{s.span:.6e}",
            ":FREQ:STAR?": f"{s.start:.6e}",
            ":FREQ:STOP?": f"{s.stop:.6e}",
            ":DISP:WIN:TRAC:Y:SCAL:RLEV?": f"{s.rlev:.6e}",
            ":DISP:WIN:TRAC:Y:SCAL:PDIV?": f"{s.pdiv:.6e}",
            ":POW:RF:ATT?": f"{s.att:.6e}",
            ":POW:RF:ATT:AUTO?": str(int(s.att_auto)),
            ":POW:RF:GAIN:STAT?": str(int(s.preamp)),
            ":BAND:RES?": f"{s.rbw:.6e}",
            ":BAND:RES:AUTO?": str(int(s.rbw_auto)),
            ":BAND:VID?": f"{s.vbw:.6e}",
            ":BAND:VID:AUTO?": str(int(s.vbw_auto)),
            ":SWE:TIME?": f"{s.swt:.6e}",
            ":SWE:TIME:AUTO?": str(int(s.swt_auto)),
            ":SWE:POIN?": str(POINTS),
            ":DET:FUNC?": s.det,
            ":TRAC1:MODE?": s.trace_mode,
            ":TRAC:MODE?": s.trace_mode,
            ":INIT:CONT?": str(int(s.cont)),
            ":FORM:TRAC:DATA?": s.trace_format,
            ":UNIT:POW?": "DBM",
        }
        if self.quirks:
            if head in (":TRAC1:MODE?", ":TRAC:MODE?"):
                return None
            if head.startswith(":CALC:MARK") and head[-3:] in (":X?", ":Y?") and not s.marker_on:
                return None
        if head in (":*IDN?", ":*OPC?"):  # normalize() prefixes common commands with ':'
            return q[head[1:]]
        if head in q:
            return q[head]
        if head.startswith(":TRAC:DATA?") or head.startswith(":TRAC1:DATA?"):
            data = ", ".join(f"{v:.6e}" for v in s.trace())
            return f"#9{len(data):09d}{data}"
        if head.startswith(":CALC:MARK") and head.endswith(":X?"):
            return f"{s.marker_x:.6e}"
        if head.startswith(":CALC:MARK") and head.endswith(":Y?"):
            amps = s.trace()
            freqs = np.linspace(s.start, s.stop, POINTS)
            i = int(np.argmin(np.abs(freqs - s.marker_x))) if s.span else 0
            return f"{amps[i]:.6e}"
        if head.endswith("?"):
            s.errors.append('-113,"Undefined header"')
            return None

        # --- setters -------------------------------------------------------
        if head == ":FREQ:CENT":
            s.set_center(num(arg)); s._auto()
        elif head == ":FREQ:SPAN":
            s.set_span(num(arg))
        elif head == ":FREQ:STAR":
            s.start = min(max(num(arg), 0.0), s.stop); s._auto()
        elif head == ":FREQ:STOP":
            s.stop = max(min(num(arg), 1.5e9), s.start); s._auto()
        elif head == ":DISP:WIN:TRAC:Y:SCAL:RLEV":
            s.rlev = max(-100.0, min(20.0, num(arg))); s._auto()
        elif head == ":DISP:WIN:TRAC:Y:SCAL:PDIV":
            s.pdiv = max(0.1, min(20.0, num(arg)))
        elif head == ":POW:RF:ATT":
            s.att, s.att_auto = max(0.0, min(30.0, round(num(arg)))), False
        elif head == ":POW:RF:ATT:AUTO":
            s.att_auto = onoff(arg); s._auto()
        elif head == ":POW:RF:GAIN:STAT":
            s.preamp = onoff(arg)
        elif head == ":BAND:RES":
            s.rbw, s.rbw_auto = _round_bw(num(arg)), False; s._auto()
        elif head == ":BAND:RES:AUTO":
            s.rbw_auto = onoff(arg); s._auto()
        elif head == ":BAND:VID":
            s.vbw, s.vbw_auto = max(1.0, min(3e6, num(arg))), False; s._auto()
        elif head == ":BAND:VID:AUTO":
            s.vbw_auto = onoff(arg); s._auto()
        elif head == ":SWE:TIME":
            s.swt, s.swt_auto = max(0.001, min(1000.0, num(arg))), False
        elif head == ":SWE:TIME:AUTO":
            s.swt_auto = onoff(arg); s._auto()
        elif head == ":DET:FUNC":
            det = _ENUM_SHORT.get(argu, argu)
            if det not in ("POS", "NEG", "SAMP", "NORM", "RMS", "VAV", "QPE"):
                raise ValueError(det)
            s.det = det
        elif head in (":TRAC1:MODE", ":TRAC:MODE"):
            mode = _ENUM_SHORT.get(argu, argu)
            if mode not in ("WRIT", "MAXH", "MINH", "VIEW", "BLANK", "VID", "POW"):
                raise ValueError(mode)
            s.trace_mode, s.held = mode, None
        elif head == ":INIT:CONT":
            s.cont = onoff(arg)
        elif head in (":INIT", ":INIT:IMM"):
            pass
        elif head in (":SYST:PRES", ":*RST"):
            s.preset()
        elif head == ":FORM:TRAC:DATA":
            s.trace_format = _ENUM_SHORT.get(argu, argu)
        elif head == ":UNIT:POW":
            pass
        elif head.startswith(":CALC:MARK") and head.endswith(":STAT"):
            s.marker_on = onoff(arg)
        elif head.startswith(":CALC:MARK") and head.endswith(":PEAK:MAX"):
            amps = s.trace()
            freqs = np.linspace(s.start, s.stop, POINTS)
            s.marker_x = float(freqs[int(np.argmax(amps))])
        elif head.startswith(":CALC:MARK") and head.endswith(":CENT"):
            s.set_center(s.marker_x); s._auto()
        elif head == ":*CLS":
            s.errors.clear()
        else:
            s.errors.append('-113,"Undefined header"')
        return None


async def serve(host: str, port: int, latency: float = 0.002, quirks: bool = True) -> asyncio.AbstractServer:
    state = SimState()

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        log.info("client connected: %s", peer)
        proto = SimProtocol(state, quirks)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                text = line.decode("ascii", errors="replace").strip()
                log.debug("<< %s", text)
                reply = proto.handle(text)
                if reply is not None:
                    if ":TRAC" in text.upper() and "DATA?" in text.upper():
                        # emulate the sweep time a little so the UI rate looks realistic
                        await asyncio.sleep(min(state.swt, 0.2))
                    else:
                        await asyncio.sleep(latency)
                    writer.write(reply.encode("ascii") + b"\n")
                    await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            log.info("client disconnected: %s", peer)
            writer.close()

    server = await asyncio.start_server(client, host, port)
    return server


def main() -> None:
    p = argparse.ArgumentParser(description="Rigol DSA815 SCPI simulator")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--no-quirks", action="store_true",
                   help="answer every query (by default, like fw 00.01.16, :TRAC1:MODE? gets no reply)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    async def run() -> None:
        server = await serve(a.host, a.port, quirks=not a.no_quirks)
        log.info("DSA815 simulator listening on %s:%s", a.host, a.port)
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
