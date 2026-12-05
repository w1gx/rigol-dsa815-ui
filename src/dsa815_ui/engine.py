"""Acquisition loop, live-data fan-out and continuous RF monitoring."""

from __future__ import annotations

import asyncio
import csv
import logging
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .config import AppConfig, ConfigStore, MonitorConfig
from .instrument import DSA815, Axis
from .peaks import find_peaks
from .scpi import ScpiClient, ScpiError
from .units import format_frequency

log = logging.getLogger(__name__)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


class Monitor:
    """Threshold alarm with hysteresis, peak history and CSV logging."""

    def __init__(self, cfg: MonitorConfig, log_dir: Path):
        self.cfg = cfg
        self.log_dir = log_dir
        self.events: deque[dict] = deque(maxlen=1000)
        self.history: deque[dict] = deque(maxlen=3600)
        self.alarm = False
        self._alarm_since = 0.0
        self._alarm_max: tuple[float, float] = (0.0, -1e9)
        self._last_log = 0.0
        self.alarm_count = 0

    def reset_alarm(self) -> None:
        self.alarm = False

    def event(self, kind: str, message: str, **extra: Any) -> dict:
        ev = {"time": now_iso(), "kind": kind, "message": message, **extra}
        self.events.append(ev)
        log.info("event %s: %s", kind, message)
        return ev

    def _band_mask(self, x: np.ndarray, zero_span: bool) -> np.ndarray:
        if zero_span:
            return np.ones_like(x, dtype=bool)
        mask = np.ones_like(x, dtype=bool)
        if self.cfg.band_start is not None:
            mask &= x >= self.cfg.band_start
        if self.cfg.band_stop is not None:
            mask &= x <= self.cfg.band_stop
        return mask

    def process(self, t: float, x: np.ndarray, amps: np.ndarray, axis: Axis) -> tuple[dict, list[dict]]:
        """Evaluate one sweep. Returns (summary, new events)."""
        new_events: list[dict] = []
        cfg = self.cfg
        mask = self._band_mask(x, axis.zero_span)
        if not mask.any():
            # Monitoring band lies outside the current sweep: nothing to evaluate.
            return {
                "peak_f": None, "peak_dbm": None, "alarm": self.alarm, "in_band": False,
                "enabled": cfg.enabled, "threshold_dbm": cfg.threshold_dbm,
                "band_start": cfg.band_start, "band_stop": cfg.band_stop, "alarm_count": self.alarm_count,
            }, new_events
        idx = np.nonzero(mask)[0]
        i = int(idx[np.argmax(amps[idx])])
        peak_x, peak_amp = float(x[i]), float(amps[i])
        peak_f = axis.start if axis.zero_span else peak_x

        self.history.append({"t": t, "peak_f": peak_f, "peak_dbm": round(peak_amp, 2)})

        if cfg.enabled:
            if not self.alarm and peak_amp > cfg.threshold_dbm:
                self.alarm = True
                self.alarm_count += 1
                self._alarm_since = t
                self._alarm_max = (peak_f, peak_amp)
                new_events.append(self.event(
                    "alarm",
                    f"{peak_amp:.1f} dBm at {format_frequency(peak_f)} exceeds {cfg.threshold_dbm:.1f} dBm",
                    freq=peak_f, level=peak_amp,
                ))
            elif self.alarm:
                if peak_amp > self._alarm_max[1]:
                    self._alarm_max = (peak_f, peak_amp)
                if peak_amp < cfg.threshold_dbm - cfg.hysteresis_db:
                    self.alarm = False
                    mf, ma = self._alarm_max
                    new_events.append(self.event(
                        "clear",
                        f"signal below threshold after {t - self._alarm_since:.1f} s "
                        f"(max {ma:.1f} dBm at {format_frequency(mf)})",
                        duration=t - self._alarm_since, freq=mf, level=ma,
                    ))
            if (cfg.log_peaks or cfg.log_traces) and t - self._last_log >= cfg.log_interval:
                self._last_log = t
                self._write_logs(t, peak_f, peak_amp, axis, amps)
        else:
            self.alarm = False

        summary = {
            "peak_f": peak_f, "peak_dbm": round(peak_amp, 2), "alarm": self.alarm, "in_band": True,
            "enabled": cfg.enabled, "threshold_dbm": cfg.threshold_dbm,
            "band_start": cfg.band_start, "band_stop": cfg.band_stop, "alarm_count": self.alarm_count,
        }
        return summary, new_events

    def _write_logs(self, t: float, peak_f: float, peak_amp: float, axis: Axis, amps: np.ndarray) -> None:
        day = datetime.fromtimestamp(t).strftime("%Y%m%d")
        stamp = datetime.fromtimestamp(t).astimezone().isoformat(timespec="milliseconds")
        try:
            if self.cfg.log_peaks:
                path = self.log_dir / f"peaks_{day}.csv"
                new = not path.exists()
                with path.open("a", newline="") as fh:
                    w = csv.writer(fh)
                    if new:
                        w.writerow(["timestamp", "peak_hz", "peak_dbm", "alarm", "threshold_dbm"])
                    w.writerow([stamp, f"{peak_f:.0f}", f"{peak_amp:.2f}", int(self.alarm), self.cfg.threshold_dbm])
            if self.cfg.log_traces:
                path = self.log_dir / f"traces_{day}.csv"
                new = not path.exists()
                with path.open("a", newline="") as fh:
                    w = csv.writer(fh)
                    if new:
                        w.writerow(["timestamp", "start_hz", "stop_hz", "points", "dbm_values..."])
                    w.writerow([stamp, f"{axis.start:.0f}", f"{axis.stop:.0f}", len(amps),
                                *(f"{a:.2f}" for a in amps)])
        except OSError as exc:
            log.error("log write failed: %s", exc)


class Engine:
    """Owns the instrument connection and the background acquisition task."""

    AXIS_REFRESH = 2.0  # seconds; picks up front-panel changes

    def __init__(self, store: ConfigStore):
        self.store = store
        self.cfg: AppConfig = store.load()
        self.inst: DSA815 | None = None
        self.monitor = Monitor(self.cfg.monitor, store.log_dir)
        self.running = False
        self._task: asyncio.Task | None = None
        self._subscribers: set[asyncio.Queue] = set()
        self._connect_lock = asyncio.Lock()
        self.last_error: str | None = None
        self._clear_buffers()

    # -- state ----------------------------------------------------------
    def _clear_buffers(self) -> None:
        self.axis: Axis | None = None
        self._axis_time = 0.0
        self._axis_gen = 0  # bumped whenever settings change; stale sweeps are dropped
        self.x: np.ndarray | None = None
        self.amps: np.ndarray | None = None
        self.max_hold: np.ndarray | None = None
        self.min_hold: np.ndarray | None = None
        self.peaks: list[dict] = []
        self.sweep_count = 0
        self.last_trace_time: float | None = None
        self._rate = 0.0

    @property
    def connected(self) -> bool:
        return self.inst is not None and self.inst.connected

    def status(self) -> dict:
        c = self.cfg.connection
        return {
            "connected": self.connected,
            "idn": self.inst.idn if self.inst else "",
            "host": c.host, "port": c.port, "timeout": c.timeout,
            "running": self.running,
            "acquisition": self.cfg.acquisition.model_dump(),
            "monitor": self.cfg.monitor.model_dump(),
            "sweep_count": self.sweep_count,
            "sweep_rate": round(self._rate, 2),
            "last_error": self.last_error,
        }

    def save_config(self) -> None:
        self.store.save(self.cfg)

    def invalidate_axis(self) -> None:
        self._axis_time = 0.0
        self._axis_gen += 1

    def reset_hold(self) -> None:
        self.max_hold = None
        self.min_hold = None

    # -- pub/sub --------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, msg: dict) -> None:
        for q in list(self._subscribers):
            if q.full():
                # Slow client: drop its oldest *trace* message so status/events still get through.
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(msg)

    def publish_status(self) -> None:
        self.publish({"type": "status", **self.status()})

    def _publish_event(self, ev: dict) -> None:
        self.publish({"type": "event", "event": ev})

    # -- connection -----------------------------------------------------
    async def connect(self) -> str:
        async with self._connect_lock:
            await self._close_inst()
            c = self.cfg.connection
            inst = DSA815(ScpiClient(c.host, c.port, c.timeout))
            try:
                await inst.client.connect()
                idn = await inst.initialize()
            except ScpiError as exc:
                await inst.close()
                self.last_error = str(exc)
                self.publish_status()
                raise
            self.inst = inst
            self.last_error = None
            self._clear_buffers()
            self._publish_event(self.monitor.event("connect", f"connected to {c.host}:{c.port} — {idn}"))
            self.publish_status()
            return idn

    async def _close_inst(self) -> None:
        if self.inst is not None:
            await self.inst.close()
            self.inst = None

    async def disconnect(self) -> None:
        await self.stop()
        async with self._connect_lock:
            if self.inst is not None:
                await self._close_inst()
                self._publish_event(self.monitor.event("disconnect", "disconnected by user"))
        self.publish_status()

    def require(self) -> DSA815:
        if not self.connected:
            raise ScpiError("instrument not connected")
        assert self.inst is not None
        return self.inst

    # -- acquisition ----------------------------------------------------
    async def start(self) -> None:
        if self.running:
            return
        if not self.connected and not self.cfg.monitor.auto_reconnect:
            raise ScpiError("instrument not connected")
        self.running = True
        self._task = asyncio.create_task(self._loop(), name="dsa815-acquisition")
        self.publish_status()

    async def stop(self) -> None:
        self.running = False
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.connected and self.cfg.acquisition.mode == "single":
            try:  # leave the analyzer free-running for front-panel use
                await self.require().client.write(":INIT:CONT ON")
            except ScpiError:
                pass
        self.publish_status()

    async def _loop(self) -> None:
        backoff = 1.0
        while self.running:
            t0 = time.monotonic()
            try:
                if not self.connected:
                    if not self.cfg.monitor.auto_reconnect:
                        break
                    try:
                        await self.connect()
                        backoff = 1.0
                    except ScpiError:
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, 30.0)
                        continue
                await self._acquire_once()
            except asyncio.CancelledError:
                raise
            except ScpiError as exc:
                self.last_error = str(exc)
                log.warning("acquisition error: %s", exc)
                if self.inst is not None and not self.inst.connected:
                    self._publish_event(self.monitor.event("connection", f"connection lost: {exc}"))
                    await self._close_inst()
                self.publish_status()
                if not self.cfg.monitor.auto_reconnect:
                    break
                await asyncio.sleep(1.0)
                continue
            except Exception as exc:  # noqa: BLE001 - keep the loop alive on parse glitches
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("unexpected acquisition error")
                self.publish_status()
                await asyncio.sleep(1.0)
                continue
            elapsed = time.monotonic() - t0
            delay = self.cfg.acquisition.interval - elapsed
            await asyncio.sleep(max(delay, 0.01))
        self.running = False
        self.publish_status()

    async def _acquire_once(self) -> None:
        inst = self.require()
        acq = self.cfg.acquisition
        now = time.monotonic()
        gen = self._axis_gen
        if self.axis is None or now - self._axis_time > self.AXIS_REFRESH:
            axis = await inst.get_axis()
            if self.axis is None or (axis.start, axis.stop, axis.span) != (self.axis.start, self.axis.stop, self.axis.span):
                self.reset_hold()
            self.axis = axis
            self._axis_time = now

        if acq.mode == "single":
            await inst.single_sweep(self.axis.sweep_time)
        amps = await inst.get_trace()
        if gen != self._axis_gen:
            return  # settings changed mid-sweep: axis and trace may not match, re-read next time
        axis = self.axis
        n = amps.size
        if axis.zero_span:
            x = np.linspace(0.0, axis.sweep_time, n)
        else:
            x = np.linspace(axis.start, axis.stop, n)

        if self.max_hold is None or self.max_hold.size != n:
            self.max_hold = amps.copy()
            self.min_hold = amps.copy()
        else:
            np.maximum(self.max_hold, amps, out=self.max_hold)
            np.minimum(self.min_hold, amps, out=self.min_hold)

        t = time.time()
        if self.last_trace_time is not None:
            dt = t - self.last_trace_time
            if dt > 0:
                self._rate = 0.8 * self._rate + 0.2 * (1.0 / dt) if self._rate else 1.0 / dt
        self.last_trace_time = t
        self.sweep_count += 1
        self.x, self.amps = x, amps
        self.peaks = find_peaks(x, amps, acq.peak_count, acq.peak_prominence_db)
        summary, events = self.monitor.process(t, x, amps, axis)
        for ev in events:
            self._publish_event(ev)

        self.publish(self.trace_message(summary))

    def trace_message(self, summary: dict | None = None) -> dict:
        axis = self.axis
        return {
            "type": "trace",
            "t": self.last_trace_time,
            "sweep": self.sweep_count,
            "rate": round(self._rate, 2),
            "x_start": float(self.x[0]) if self.x is not None else None,
            "x_stop": float(self.x[-1]) if self.x is not None else None,
            "x_unit": "s" if axis and axis.zero_span else "Hz",
            "center": axis.start if axis and axis.zero_span else None,
            "ref_level": axis.ref_level if axis else None,
            "scale_div": axis.scale_div if axis else None,
            "sweep_time": axis.sweep_time if axis else None,
            "rbw": axis.rbw if axis else None,
            "vbw": axis.vbw if axis else None,
            "amps": np.round(self.amps, 2).tolist() if self.amps is not None else [],
            "max_hold": np.round(self.max_hold, 2).tolist() if self.max_hold is not None else None,
            "min_hold": np.round(self.min_hold, 2).tolist() if self.min_hold is not None else None,
            "peaks": self.peaks,
            "monitor": summary,
        }
