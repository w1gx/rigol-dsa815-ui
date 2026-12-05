"""End-to-end tests against the bundled simulator (driver and HTTP API)."""

import asyncio
import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

from dsa815_ui.app import create_app
from dsa815_ui.config import ConfigStore
from dsa815_ui.instrument import DSA815
from dsa815_ui.scpi import ScpiClient, ScpiError, ScpiTimeout
from dsa815_ui.simulator import serve


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def sim_port():
    """Run the simulator in a background thread with its own event loop."""
    port = free_port()
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def runner():
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(serve("127.0.0.1", port, latency=0))
        ready.set()
        loop.run_forever()
        server.close()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    ready.wait(5)
    yield port
    loop.call_soon_threadsafe(loop.stop)


def test_driver_roundtrip(sim_port):
    async def go():
        inst = DSA815(ScpiClient("127.0.0.1", sim_port, timeout=3))
        await inst.client.connect()
        idn = await inst.initialize()
        assert "DSA815" in idn
        errors = await inst.apply_settings({"center": 100e6, "span": 20e6, "ref_level": -10.0,
                                            "rbw": 30e3, "detector": "RMS", "preamp": True})
        assert errors == []
        s = await inst.get_settings()
        assert s["center"] == pytest.approx(100e6)
        assert s["span"] == pytest.approx(20e6)
        assert s["ref_level"] == -10.0
        assert s["rbw"] == pytest.approx(30e3) and s["rbw_auto"] is False
        assert s["detector"] == "RMS" and s["preamp"] is True
        # like fw 00.01.16, the simulator ignores :TRAC1:MODE? -> None, session survives
        assert s["trace_mode"] is None and "trace_mode" in inst.unsupported
        assert inst.connected
        trace = await inst.get_trace()
        assert trace.size == 601
        f, a = await inst.marker_peak()
        assert f == pytest.approx(100e6, abs=100e3) and a > -30
        # bad command lands in the error queue
        res = await inst.scpi(":BOGUS:CMD 1")
        assert res["errors"]
        await inst.close()

    asyncio.run(go())


def test_unanswered_query_reopens_session(sim_port):
    """A query the instrument ignores must not be reported as a lost connection,
    and its late reply must not end up in front of the next answer."""
    async def go():
        c = ScpiClient("127.0.0.1", sim_port, timeout=1)
        await c.connect()
        with pytest.raises(ScpiTimeout):
            await c.query(":TRAC1:MODE?", timeout=0.5)
        assert c.connected
        assert "DSA815" in await c.query("*IDN?")
        assert float(await c.query(":SENS:FREQ:SPAN?")) >= 0
        await c.close()
    asyncio.run(go())


def test_connect_refused():
    async def go():
        c = ScpiClient("127.0.0.1", free_port(), timeout=1)
        with pytest.raises(ScpiError):
            await c.connect()
    asyncio.run(go())


def test_api_end_to_end(sim_port, tmp_path):
    app = create_app(ConfigStore(tmp_path))
    with TestClient(app) as client:
        assert client.get("/api/status").json()["connected"] is False
        assert client.get("/api/instrument/settings").status_code == 409

        r = client.post("/api/connect", json={"host": "127.0.0.1", "port": sim_port, "timeout": 3})
        assert r.status_code == 200, r.text
        assert r.json()["connected"] and "DSA815" in r.json()["idn"]

        r = client.put("/api/instrument/settings", json={"center": "433.92 MHz", "span": "2M", "ref_level": -20})
        assert r.status_code == 200, r.text
        assert r.json()["settings"]["center"] == pytest.approx(433.92e6)

        assert client.put("/api/instrument/settings", json={"center": "5 GHz"}).status_code == 422
        assert client.put("/api/instrument/settings", json={"detector": "XYZ"}).status_code == 422

        # single acquisition + peak measurement
        r = client.post("/api/acquisition/single")
        assert r.status_code == 200, r.text
        m = r.json()
        assert len(m["amps"]) == 601 and m["x_unit"] == "Hz"
        assert m["sweep_time"] > 0 and m["rbw"] > 0 and m["vbw"] > 0
        assert m["peaks"] and abs(m["peaks"][0]["x"] - 433.92e6) < 100e3
        assert client.get("/api/measure/peaks?count=3").json()["peaks"]
        assert client.get("/api/trace.csv").text.startswith("x_Hz,")
        assert "plotly" in client.get("/api/trace/snapshot.html").text.lower()

        # SCPI console
        assert "DSA815" in client.post("/api/instrument/scpi", json={"command": "*IDN?"}).json()["reply"]

        # monitoring with a low threshold -> alarm event over the websocket
        r = client.put("/api/monitor", json={"enabled": True, "threshold_dbm": -80, "log_peaks": True,
                                             "log_interval": 0})
        assert r.status_code == 200, r.text
        with client.websocket_connect("/ws") as ws:
            got_trace = got_alarm = False
            deadline = time.time() + 10
            while time.time() < deadline and not (got_trace and got_alarm):
                msg = ws.receive_json()
                got_trace |= msg["type"] == "trace"
                got_alarm |= msg["type"] == "event" and msg["event"]["kind"] == "alarm"
                got_alarm |= msg["type"] == "events" and any(e["kind"] == "alarm" for e in msg["events"])
            assert got_trace and got_alarm
        assert any(e["kind"] == "alarm" for e in client.get("/api/monitor/events").json())
        assert list((tmp_path / "logs").glob("peaks_*.csv"))
        assert client.get("/api/monitor/history").json()

        # profiles
        assert client.post("/api/profiles/ism433").status_code == 200
        client.put("/api/instrument/settings", json={"start": 0, "stop": "1.5G"})
        r = client.post("/api/profiles/ism433/apply")
        assert r.status_code == 200, r.text
        assert r.json()["settings"]["center"] == pytest.approx(433.92e6)
        assert client.post("/api/profiles/..%2Fevil").status_code in (404, 422)
        assert client.delete("/api/profiles/ism433").status_code == 200

        client.put("/api/monitor", json={"enabled": False})
        client.put("/api/acquisition", json={"running": False})
        assert client.post("/api/disconnect").json()["connected"] is False


def test_autoconnect_starts_acquisition(sim_port, tmp_path):
    store = ConfigStore(tmp_path)
    cfg = store.load()
    cfg.connection.host, cfg.connection.port = "127.0.0.1", sim_port
    store.save(cfg)
    app = create_app(store, autoconnect=True)
    with TestClient(app) as client:
        deadline = time.time() + 10
        status = client.get("/api/status").json()
        while time.time() < deadline and not (status["connected"] and status["sweep_count"] > 0):
            time.sleep(0.2)
            status = client.get("/api/status").json()
        assert status["connected"] and status["running"] and status["sweep_count"] > 0
