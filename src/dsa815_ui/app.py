"""FastAPI application: REST API, WebSocket live stream and the web UI."""

from __future__ import annotations

import asyncio
import csv
import inspect
import io
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import (AcquisitionConfig, ConfigStore, ConnectionConfig, InstrumentSettings,
                     MonitorConfig)
from .engine import Engine
from .peaks import find_peaks
from .scpi import ScpiError
from .units import format_frequency

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


class ScpiCommand(BaseModel):
    command: str = Field(..., min_length=1, max_length=512)
    timeout: Optional[float] = Field(None, gt=0, le=120)


class AcquisitionUpdate(BaseModel):
    running: Optional[bool] = None
    interval: Optional[float] = Field(None, ge=0, le=3600)
    mode: Optional[str] = None
    peak_count: Optional[int] = Field(None, ge=0, le=20)
    peak_prominence_db: Optional[float] = Field(None, ge=0, le=100)


def create_app(store: ConfigStore | None = None, *, autoconnect: bool = False,
               open_url: str | None = None) -> FastAPI:
    """Build the app.

    autoconnect: at startup, connect to the saved analyzer and start acquisition.
    open_url:    at startup, open this URL in the user's browser.
    """
    store = store or ConfigStore()
    engine = Engine(store)

    async def startup_connect() -> None:
        c = engine.cfg.connection
        try:
            log.info("auto-connect to %s:%s", c.host, c.port)
            await engine.connect()
        except ScpiError as exc:
            if not engine.cfg.monitor.auto_reconnect:
                log.error("auto-connect failed: %s", exc)
                return
            log.warning("auto-connect failed (%s); will keep retrying", exc)
        try:
            await engine.start()
        except ScpiError as exc:
            log.error("could not start acquisition: %s", exc)

    async def startup_open() -> None:
        await asyncio.sleep(0.5)  # the lifespan runs just before the socket accepts connections
        from .browser import open_browser
        await asyncio.to_thread(open_browser, open_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = []
        if autoconnect:
            tasks.append(asyncio.create_task(startup_connect()))
        if open_url:
            tasks.append(asyncio.create_task(startup_open()))
        yield
        for t in tasks:
            t.cancel()
        await engine.stop()
        if engine.inst is not None:
            await engine.inst.close()

    kwargs: dict[str, Any] = {}
    if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
        # FastAPI >= 0.16x ships OpenTelemetry hooks whose log exporter is incompatible
        # with opentelemetry-api 1.46 (every HTTP error response raises a TypeError).
        # The app does not use OTel logs, so switch that part off.
        kwargs["telemetry"] = {"logs": False}
    app = FastAPI(title="Rigol DSA815 Web UI", version=__version__, lifespan=lifespan, **kwargs)
    app.state.engine = engine
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def inst():
        try:
            return engine.require()
        except ScpiError as exc:
            raise HTTPException(409, str(exc)) from exc

    async def guarded(coro):
        """Map instrument errors onto HTTP errors."""
        try:
            return await coro
        except ScpiError as exc:
            engine.last_error = str(exc)
            if not engine.connected:
                engine.publish_status()
            raise HTTPException(502, f"instrument error: {exc}") from exc

    # ------------------------------------------------------------------ UI
    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @lru_cache(maxsize=1)
    def plotly_js() -> str:
        from plotly.offline import get_plotlyjs
        return get_plotlyjs()

    @app.get("/vendor/plotly.min.js", include_in_schema=False)
    async def plotly_bundle() -> Response:
        # Served from the Python plotly package so the UI works without internet access.
        return Response(plotly_js(), media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})

    # ---------------------------------------------------------- connection
    @app.get("/api/status")
    async def status() -> dict:
        return engine.status()

    @app.get("/api/connection")
    async def get_connection() -> ConnectionConfig:
        return engine.cfg.connection

    @app.put("/api/connection")
    async def set_connection(cfg: ConnectionConfig) -> ConnectionConfig:
        engine.cfg.connection = cfg
        engine.save_config()
        engine.publish_status()
        return cfg

    @app.post("/api/connect")
    async def connect(cfg: Optional[ConnectionConfig] = None) -> dict:
        if cfg is not None:
            engine.cfg.connection = cfg
            engine.save_config()
        was_running = engine.running
        await engine.stop()
        await guarded(engine.connect())
        if was_running or engine.cfg.monitor.enabled:
            await engine.start()
        return engine.status()

    @app.post("/api/disconnect")
    async def disconnect() -> dict:
        await engine.disconnect()
        return engine.status()

    # ---------------------------------------------------------- instrument
    @app.get("/api/instrument/settings")
    async def get_settings() -> dict:
        return await guarded(inst().get_settings())

    @app.put("/api/instrument/settings")
    async def put_settings(settings: InstrumentSettings) -> dict:
        values = settings.model_dump(exclude_none=True)
        if not values:
            raise HTTPException(422, "no settings given")
        errors = await guarded(inst().apply_settings(values))
        engine.invalidate_axis()
        engine.reset_hold()
        return {"errors": errors, "settings": await guarded(inst().get_settings())}

    @app.post("/api/instrument/preset")
    async def preset() -> dict:
        await guarded(inst().preset())
        engine.invalidate_axis()
        engine.reset_hold()
        return await guarded(inst().get_settings())

    @app.post("/api/instrument/peak-to-center")
    async def peak_to_center() -> dict:
        await guarded(inst().marker_to_center())
        engine.invalidate_axis()
        engine.reset_hold()
        return await guarded(inst().get_settings())

    @app.post("/api/instrument/scpi")
    async def scpi(cmd: ScpiCommand) -> dict:
        result = await guarded(inst().scpi(cmd.command, cmd.timeout))
        engine.invalidate_axis()
        return result

    # --------------------------------------------------------- measurement
    @app.get("/api/measure/peak")
    async def measure_peak() -> dict:
        """Peak search with the instrument's marker 1 (uses the analyzer's own peak search)."""
        f, a = await guarded(inst().marker_peak())
        return {"freq": f, "freq_text": format_frequency(f), "amplitude_dbm": a, "source": "instrument marker 1"}

    @app.get("/api/measure/peaks")
    async def measure_peaks(count: int = Query(5, ge=1, le=50),
                            prominence: float = Query(6.0, ge=0, le=100)) -> dict:
        """Peak list computed from the most recent trace."""
        if engine.amps is None:
            raise HTTPException(409, "no trace acquired yet — start acquisition first")
        peaks = find_peaks(engine.x, engine.amps, count, prominence)
        return {"x_unit": engine.trace_message()["x_unit"],
                "peaks": [{**p, "x_text": format_frequency(p["x"])} for p in peaks]}

    # --------------------------------------------------------- acquisition
    @app.get("/api/acquisition")
    async def get_acq() -> dict:
        return {"running": engine.running, **engine.cfg.acquisition.model_dump()}

    @app.put("/api/acquisition")
    async def put_acq(upd: AcquisitionUpdate) -> dict:
        data = engine.cfg.acquisition.model_dump()
        data.update(upd.model_dump(exclude_none=True, exclude={"running"}))
        try:
            engine.cfg.acquisition = AcquisitionConfig(**data)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        engine.save_config()
        if upd.running is True:
            await guarded(engine.start())
        elif upd.running is False:
            await engine.stop()
        engine.publish_status()
        return {"running": engine.running, **engine.cfg.acquisition.model_dump()}

    @app.post("/api/acquisition/single")
    async def single() -> dict:
        """Acquire exactly one trace (independent of the running loop)."""
        if engine.running:
            raise HTTPException(409, "stop continuous acquisition first")
        await guarded(engine._acquire_once())
        return engine.trace_message()

    @app.post("/api/trace/reset-hold")
    async def reset_hold() -> dict:
        engine.reset_hold()
        return {"ok": True}

    @app.get("/api/trace")
    async def get_trace() -> dict:
        if engine.amps is None:
            raise HTTPException(409, "no trace acquired yet")
        return engine.trace_message()

    @app.get("/api/trace.csv")
    async def trace_csv() -> Response:
        if engine.amps is None:
            raise HTTPException(409, "no trace acquired yet")
        buf = io.StringIO()
        w = csv.writer(buf)
        unit = engine.trace_message()["x_unit"]
        w.writerow([f"x_{unit}", "trace_dbm", "max_hold_dbm", "min_hold_dbm"])
        for i, x in enumerate(engine.x):
            w.writerow([f"{x:.6g}", f"{engine.amps[i]:.2f}",
                        f"{engine.max_hold[i]:.2f}" if engine.max_hold is not None else "",
                        f"{engine.min_hold[i]:.2f}" if engine.min_hold is not None else ""])
        name = f"dsa815_trace_{datetime.now():%Y%m%d_%H%M%S}.csv"
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/trace/snapshot.html")
    async def snapshot() -> HTMLResponse:
        """Standalone interactive Plotly figure of the current trace, rendered server-side."""
        if engine.amps is None:
            raise HTTPException(409, "no trace acquired yet")
        from .plotting import spectrum_figure
        fig = spectrum_figure(engine)
        name = f"dsa815_snapshot_{datetime.now():%Y%m%d_%H%M%S}.html"
        return HTMLResponse(fig.to_html(include_plotlyjs=True, full_html=True),
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ----------------------------------------------------------- monitoring
    @app.get("/api/monitor")
    async def get_monitor() -> dict:
        return {**engine.cfg.monitor.model_dump(), "alarm": engine.monitor.alarm,
                "alarm_count": engine.monitor.alarm_count, "log_dir": str(store.log_dir)}

    @app.put("/api/monitor")
    async def put_monitor(cfg: MonitorConfig) -> dict:
        was_enabled = engine.cfg.monitor.enabled
        engine.cfg.monitor = cfg
        engine.monitor.cfg = cfg
        engine.save_config()
        if cfg.enabled != was_enabled:
            engine._publish_event(engine.monitor.event(
                "monitor", "monitoring enabled" if cfg.enabled else "monitoring disabled"))
            engine.monitor.reset_alarm()
        if cfg.enabled and not engine.running and (engine.connected or cfg.auto_reconnect):
            await guarded(engine.start())
        engine.publish_status()
        return await get_monitor()

    @app.get("/api/monitor/events")
    async def events(limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
        return list(engine.monitor.events)[-limit:]

    @app.delete("/api/monitor/events")
    async def clear_events() -> dict:
        engine.monitor.events.clear()
        engine.monitor.alarm_count = 0
        return {"ok": True}

    @app.get("/api/monitor/history")
    async def history(limit: int = Query(600, ge=1, le=3600)) -> list[dict]:
        return list(engine.monitor.history)[-limit:]

    # ------------------------------------------------------------- profiles
    @app.get("/api/profiles")
    async def list_profiles() -> list[dict]:
        return store.list_profiles()

    @app.post("/api/profiles/{name}")
    async def save_profile(name: str) -> dict:
        """Save the instrument's current configuration under `name`."""
        settings = await guarded(inst().get_settings())
        try:
            store.save_profile(name, settings, datetime.now().isoformat(timespec="seconds"))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"name": name, "settings": settings}

    @app.post("/api/profiles/{name}/apply")
    async def apply_profile(name: str) -> dict:
        try:
            data = store.get_profile(name)
        except KeyError as exc:
            raise HTTPException(404, f"no profile {name!r}") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        stored = dict(data.get("settings", {}))
        # Apply the frequency range via start/stop only; center/span are redundant.
        stored.pop("center", None)
        stored.pop("span", None)
        try:
            settings = InstrumentSettings(**stored)
        except ValueError as exc:
            raise HTTPException(422, f"profile invalid: {exc}") from exc
        errors = await guarded(inst().apply_settings(settings.model_dump(exclude_none=True)))
        engine.invalidate_axis()
        engine.reset_hold()
        return {"errors": errors, "settings": await guarded(inst().get_settings())}

    @app.delete("/api/profiles/{name}")
    async def delete_profile(name: str) -> dict:
        try:
            store.delete_profile(name)
        except KeyError as exc:
            raise HTTPException(404, f"no profile {name!r}") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"ok": True}

    # ------------------------------------------------------------ websocket
    @app.websocket("/ws")
    async def ws(socket: WebSocket) -> None:
        await socket.accept()
        queue = engine.subscribe()
        try:
            await socket.send_json({"type": "status", **engine.status()})
            await socket.send_json({"type": "events", "events": list(engine.monitor.events)[-200:]})
            await socket.send_json({"type": "history", "history": list(engine.monitor.history)[-600:]})
            if engine.amps is not None:
                await socket.send_json(engine.trace_message())
            receiver = asyncio.create_task(_drain(socket))
            try:
                while True:
                    getter = asyncio.create_task(queue.get())
                    done, _ = await asyncio.wait({getter, receiver}, return_when=asyncio.FIRST_COMPLETED)
                    if receiver in done:
                        getter.cancel()
                        break
                    await socket.send_json(getter.result())
            finally:
                receiver.cancel()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            engine.unsubscribe(queue)

    return app


async def _drain(socket: WebSocket) -> None:
    """Consume (and ignore) client messages; returns when the client goes away."""
    try:
        while True:
            await socket.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        return
