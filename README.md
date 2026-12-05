# DSA815 Web UI

A browser interface for the **Rigol DSA815** spectrum analyzer. It talks SCPI to the analyzer over TCP/IP with PyVISA and the pure-Python `pyvisa-py` backend (resource `TCPIP0::<ip>::5555::SOCKET`, no NI-VISA needed), and is built with Python, FastAPI and Plotly.

![DSA815-UI](./dsa815-ui.png)

## Features

| Area | What you get |
|---|---|
| **Connection** | IP address/host, port and timeout set in the UI. The values are saved and reused next time. |
| **Live spectrum** | Plotly chart streamed over WebSocket (601 points per sweep). Optional max-hold and min-hold overlays, numbered peak markers, crosshair hover, zoom. The Y axis follows the analyzer's reference level and dB/div. Zero span is shown on a time axis. |
| **Frequency / span / amplitude** | Center, span, start, stop, reference level, scale, attenuation (manual or auto), preamp. Frequencies accept units: `433.92 MHz`, `200k`, `1.5G`. |
| **Bandwidth & sweep** | RBW and VBW (manual or auto), sweep time, detector, trace mode. |
| **Peak measurements** | Live peak frequency and level, a table of the N strongest peaks (with a prominence filter), and a peak search with the analyzer's own marker. **Peak → CF** moves the peak to the center frequency. |
| **Remote configuration** | Every setting can be changed from the browser. A SCPI console sends any command. Named configuration profiles can be saved, applied and deleted. Instrument preset. |
| **Continuous RF monitoring** | Threshold alarm with hysteresis, optionally limited to a frequency band. Event log (alarm, clear, connection lost or restored). Waterfall (spectrogram) and peak-over-time charts. Auto-reconnect. CSV logging of peaks and/or full traces. |
| **Export** | Current trace as CSV, or as a standalone interactive Plotly HTML snapshot rendered server-side. |
| **Simulator** | `dsa815-sim` emulates a DSA815 with test signals, so everything can be tried without hardware. |

## Install

Requires Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Run

```bash
dsa815-ui                         # http://127.0.0.1:8000
dsa815-ui --host 0.0.0.0 --port 8080   # reachable from the LAN
```

Options for starting straight into a live sweep:

```bash
dsa815-ui --open --connect                   # saved analyzer address; open the browser
dsa815-ui --open --connect 192.168.10.11      # this address (port 5555), saved for next time
dsa815-ui --connect 192.168.10.11:5555        # e.g. a headless monitoring station
```

- `--open` opens the UI in the default browser. In WSL it uses the Windows browser.
- `--connect` connects at startup and starts acquisition. If the analyzer is unreachable and auto-reconnect is on (the default), it keeps retrying in the background.

Without these options, open the page, enter the analyzer's IP address (*Utility → I/O → LAN* on the DSA815; the port is **5555**), press **Connect**, then press **▶ Run**.

### Without hardware

```bash
dsa815-sim --port 5555 &          # simulator on 127.0.0.1:5555
dsa815-ui
```

Connect to `127.0.0.1:5555`. The simulator produces a carrier at 100 MHz with harmonics, a drifting carrier at 433.92 MHz, a burst at 868.3 MHz (on 3 s of every 10 s, which is useful for testing alarms) and a weak carrier at 1.2 GHz.

## Deploy with Docker Compose (nginx + app)

On the target machine, which needs Docker with the Compose plugin and network access to the analyzer:

```bash
git clone <this repo> && cd rigol-dsa815-ui
cp .env.example .env        # set HTTP_PORT, DSA815_UI_CONNECT, TZ
docker compose up -d --build
```

The UI is then at `http://<host>:<HTTP_PORT>/`.

| `.env` variable | Meaning |
|---|---|
| `HTTP_PORT` | host port nginx listens on (default 80) |
| `DSA815_UI_CONNECT` | analyzer to connect to at startup, which also starts the live sweep: `IP[:PORT]`, `saved` (last address used in the UI), or `off` (connect from the UI) |
| `DSA815_UID` / `DSA815_GID` | user and group the app runs as. They must own `./data`; use the output of `id -u` and `id -g` (default 1000) |
| `TZ` | time zone for event timestamps and the daily CSV log files |

- **nginx** (`deploy/nginx/default.conf`) proxies everything to the app. It passes the WebSocket `/ws` through with long timeouts and gzips the Plotly bundle (4.8 MB becomes 1.7 MB).
- **The app container** runs as `DSA815_UID:DSA815_GID`, not as root. Config, profiles and CSV logs are written to the `./data` folder next to `docker-compose.yml` (`config.json`, `profiles/`, `logs/`). They belong to that user, so you can read, copy or back them up directly, and they survive rebuilds and upgrades. Git ignores the contents of `data/`. If the folder is not writable, the app stops with a message saying so; fix it with `sudo chown -R $(id -u):$(id -g) data`.
- **Run exactly one app container.** The analyzer session and acquisition loop live in that one process, and the DSA815 accepts only one SCPI connection. Don't run a local `dsa815-ui` against the same analyzer at the same time.
- **Updates:** `git pull && docker compose up -d --build`.
- **Logs:** `docker compose logs -f dsa815-ui`.

### Password protection (recommended outside a trusted LAN)

The app has no authentication, and the UI includes a raw SCPI console. Enable HTTP basic auth in nginx:

```bash
printf 'admin:%s\n' "$(openssl passwd -apr1 'your-password')" > deploy/nginx/auth/htpasswd
printf 'auth_basic "DSA815";\nauth_basic_user_file /etc/nginx/auth/htpasswd;\n' > deploy/nginx/auth/auth.conf
docker compose exec nginx nginx -s reload
```

Delete both files and reload to switch it off again. Git ignores everything in `deploy/nginx/auth/`. Basic auth sends the password with every request, so for anything beyond a LAN put TLS in front: a TLS-terminating proxy, or a `listen 443 ssl` block added to `default.conf`.

## Continuous monitoring

1. Set the sweep to cover the band of interest.
2. In **Continuous RF monitoring**, set a threshold (dBm), a hysteresis, and optionally a band start and stop inside the sweep.
3. Tick **Monitoring enabled**. Acquisition starts automatically.

An alarm is raised when the peak in the band goes above the threshold. It clears when the peak drops below *threshold − hysteresis*. The clear event records the duration and the maximum level seen. If the band lies outside the current sweep, nothing is evaluated and the readout shows *band outside sweep*.

With **auto-reconnect**, a lost LAN connection is retried with back-off (up to 30 s between attempts) and acquisition resumes on its own. Peak and trace logs are written as daily CSV files to `~/.config/dsa815-ui/logs/` (the path is shown in the panel).

### Acquisition modes

- **Free-running** (default): the analyzer sweeps continuously and the app reads trace 1 every *interval* seconds. This is the fastest mode.
- **Synchronized sweep**: each read triggers one sweep (`:INIT`) and waits for `*OPC?`. Every trace is then a complete, fresh sweep, which matters for slow sweeps and narrow RBW. When acquisition stops, the analyzer is put back into continuous sweep.

## Data directory

Config (`config.json`), profiles (`profiles/*.json`) and logs (`logs/`) are stored in `~/.config/dsa815-ui`. Change it with `--data-dir` or the `DSA815_UI_HOME` environment variable.

## REST API

Interactive documentation is available at **`/docs`** (Swagger). The main endpoints:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | connection, acquisition and monitor state |
| PUT | `/api/connection` | store host, port and timeout |
| POST | `/api/connect`, `/api/disconnect` | open or close the instrument connection |
| GET / PUT | `/api/instrument/settings` | read or partially write settings (`{"center": "100 MHz", "span": "20M"}`) |
| POST | `/api/instrument/preset`, `/api/instrument/peak-to-center` | instrument actions |
| POST | `/api/instrument/scpi` | raw SCPI: `{"command": "*IDN?"}` |
| GET | `/api/measure/peak` | peak search with marker 1 on the analyzer |
| GET | `/api/measure/peaks?count=5` | peak list from the latest trace |
| GET / PUT | `/api/acquisition` | start or stop (`{"running": true}`), interval, mode |
| POST | `/api/acquisition/single` | acquire one trace |
| GET | `/api/trace`, `/api/trace.csv`, `/api/trace/snapshot.html` | latest trace |
| GET / PUT | `/api/monitor` | monitoring config |
| GET / DELETE | `/api/monitor/events` | event log |
| GET | `/api/monitor/history` | peak-over-time history |
| GET, POST, DELETE | `/api/profiles[/{name}[/apply]]` | configuration profiles |
| WS | `/ws` | live stream: `status`, `trace`, `event` messages |

Example:

```bash
curl -X PUT localhost:8000/api/instrument/settings \
     -H 'Content-Type: application/json' \
     -d '{"center":"433.92 MHz","span":"2 MHz","rbw":"10k","ref_level":-20}'
```

## Project layout

```
src/dsa815_ui/
  scpi.py        async wrapper around a PyVISA session (serialized I/O, timeout recovery, IEEE blocks)
  instrument.py  DSA815 driver: settings map, trace, marker peak, error queue
  engine.py      acquisition loop, WebSocket fan-out, monitor (alarms, history, CSV logs)
  peaks.py       peak search with a prominence filter
  config.py      pydantic models with unit parsing, persistent config and profiles
  app.py         FastAPI routes and WebSocket
  plotting.py    server-side Plotly figure for HTML snapshots
  simulator.py   DSA815 SCPI simulator
  static/        index.html, app.js, style.css (Plotly.js is served from the plotly package, so no internet is needed)
tests/           unit tests and end-to-end tests against the simulator
```

## Notes

- The DSA815 allows **one active LAN SCPI session** in practice. Close other tools (UltraSpectrum, scripts) before connecting.
- All SCPI traffic goes through one lock, so the SCPI console, settings changes and the live acquisition never interleave on the socket.
- Some queries get no reply at all on firmware 00.01.16.00.03: `:TRAC1:MODE?`, and marker queries while the marker is off. A query that times out reopens the VISA session, so a late reply cannot mix into the next answer, and is reported as a timeout, not a lost connection. Settings the analyzer does not report are shown disabled in the UI and are not queried again in that session.
- The simulator reproduces these quirks by default. Use `dsa815-sim --no-quirks` to make it answer everything.
- With the start frequency at 0 Hz, the strongest "peak" is usually the analyzer's LO feedthrough at 0 Hz. Start at 9 kHz or above, or use a monitoring band, to ignore it.
- The web server has no authentication. Keep it on `127.0.0.1` (the default) or a trusted network.

## Tests

```bash
pytest
```
