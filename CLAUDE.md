# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

A web UI for a Rigol DSA815 spectrum analyzer. The stack is FastAPI, a Plotly.js frontend and SCPI over PyVISA with pyvisa-py (`TCPIP0::<ip>::5555::SOCKET`). The user's analyzer is at `172.21.72.93:5555` and runs firmware `00.01.16.00.03`. Development happens in WSL2, and the browser runs on Windows.

## Commands

```bash
source .venv/bin/activate              # venv already exists; reinstall with: pip install -e ".[dev]"
pytest                                 # all tests (~7 s, uses the bundled simulator)
pytest tests/test_integration.py::test_api_end_to_end -q     # single test
dsa815-sim --port 5555                 # simulated DSA815 (add --no-quirks to answer every query)
dsa815-ui                              # http://127.0.0.1:8000
dsa815-ui --open --connect [IP[:PORT]] # open the browser, connect at startup and start sweeping
dsa815-ui --data-dir /tmp/x            # isolated config/profiles/logs (default ~/.config/dsa815-ui)
```

Deployment: `docker compose up -d --build` (see `docker-compose.yml`, `Dockerfile`, `deploy/nginx/default.conf`, `.env.example`). In the container, auto-connect comes from `DSA815_UI_CONNECT` (`IP[:PORT]`, `saved` or `off`), which `cli.connect_from_env()` reads. Data lives in the bind-mounted `./data`, and the container runs as `DSA815_UID:DSA815_GID` from `.env`, so the host user owns the files. `cli.py` exits with a clear message if the data dir is not writable. The app must run as exactly one process and container. To test the stack without the real analyzer, add a `sim` service with a compose override (`command: dsa815-sim --host 0.0.0.0`), set `DSA815_UI_CONNECT=sim:5555` and use a separate `-p` project name and `HTTP_PORT`.

There is no linter configured. The environment has no Node.js and no usable headless browser: Chromium lacks system libraries, and downloading Node was blocked. Frontend JS therefore cannot be executed or syntax-checked here. Re-read JS edits carefully and tell the user the UI is unverified. Backend changes need a `dsa815-ui` restart. Changes under `static/` only need a browser hard refresh (Ctrl+F5).

When running servers in the background from Bash, stop them by PID (`cmd & PID=$!; kill $PID`). `pkill -f "dsa815-ui ..."` matches the invoking shell's own command line and kills it.

## Architecture

Layers, bottom to top. Each file depends only on the ones above it in this list.

- **`scpi.py` – `ScpiClient`**: an async wrapper around a blocking PyVISA session. Every call runs in `asyncio.to_thread`, guarded by both an `asyncio.Lock` (ordering) and a `threading.Lock`. The thread lock matters because a cancelled coroutine's worker thread keeps running. Error semantics are the core of connection stability:
  - `ScpiTimeout`: no reply. The session is **reopened** right away, so a late reply cannot desync the stream, and the client stays `connected`.
  - `ScpiError`: real I/O failure. The session is closed.
  - Also works around a pyvisa-py bug: a refused connection looks like a successful open, so the client checks `SO_ERROR` after opening.
- **`instrument.py` – `DSA815`**: the SCPI command map. `SETTINGS` maps each name to its query, its set template and its type; `APPLY_ORDER` and `AUTO_FLAG` handle manual-value versus AUTO coupling, and start/stop take precedence over center/span. `get_settings()` records settings whose query times out in `self.unsupported` and stops querying them. On the user's firmware, `:TRAC1:MODE?` never answers, and `:CALC:MARK<n>:X?/Y?` doesn't answer while the marker is off. `get_axis()` reads start/stop/span/SWT/ref level/scale/RBW/VBW.
- **`engine.py` – `Engine` + `Monitor`**: owns the connection and the single background acquisition task, and publishes messages through per-WebSocket `asyncio.Queue`s (maxsize 4, oldest dropped).
  - The axis is re-read every `AXIS_REFRESH` = 2 s to pick up front-panel changes.
  - `invalidate_axis()` bumps `_axis_gen`; a sweep whose generation changed mid-read is discarded. Call it after any API action that changes instrument settings.
  - Max/min hold is computed server-side and reset whenever the axis changes.
  - `Monitor` handles the threshold alarm with hysteresis, band limiting (no evaluation if the band is outside the sweep), peak history and daily CSV logs.
  - The loop is the place for auto-reconnect: "connection lost" is reported only when `inst.connected` is false, not on `ScpiTimeout`.
- **`app.py` – `create_app(store, autoconnect=, open_url=)`**: the factory holds the REST routes and `/ws`. `guarded()` maps `ScpiError` to HTTP 502, and `inst()` returns 409 when not connected. Plotly.js is served from the Python `plotly` package at `/vendor/plotly.min.js`, so the UI works offline. `FastAPI(telemetry={"logs": False})` works around FastAPI 0.16x and opentelemetry-api 1.46, where every HTTP error response otherwise raises a `TypeError`.
- **`config.py`**: pydantic models. `InstrumentSettings` and `MonitorConfig` accept unit strings (`"433.92 MHz"`, `"200k"`, `"20 ms"`) through `units.py`. `ConfigStore` persists `config.json`, `profiles/*.json` and `logs/` in the data directory.
- **`simulator.py`**: an asyncio TCP server implementing the same SCPI subset. By default it reproduces the firmware quirks above, and the tests rely on that. When adding a new SCPI command to the driver, add it to the simulator too, or the integration tests will time out.
- **`static/app.js`**: plain JS, no build step.

WebSocket message types: `status`, `trace` (amps, hold traces, peaks, axis info, `sweep_time`/`rbw`/`vbw`, monitor summary), `event`, `events`, `history`. The x axis is sent as `x_start`/`x_stop`/n and rebuilt client-side; `x_unit` is `"s"` in zero span.

## Frontend conventions

- `Plotly.react` detects data changes **by array reference**. Always pass new arrays, as the waterfall does with `.slice()` plus `datarevision`; mutating an array in place silently freezes the chart.
- Live numeric readouts use fixed formatting so they don't jump. `xFormatFor(m)` picks one unit and a fixed number of decimals per sweep from the point spacing; levels use 2 decimals; there are also `fmtSwt` and `fmtBw`. Use `tabular-nums`, and right-align numeric table columns.
- Colors come from CSS variables in `style.css` (dark by default, light through `prefers-color-scheme`), read through `readTheme()`. Series 1, 2 and 3 are the live trace, max hold and min hold; `--critical` is reserved for the threshold and alarms.
- Sidebar forms in `.settings` apply checkboxes and selects immediately. Text inputs are marked `.dirty` and only the dirty fields are sent on Apply. A setting the instrument doesn't report (`null`) is shown disabled.
