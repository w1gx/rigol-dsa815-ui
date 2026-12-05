import numpy as np
import pytest

from dsa815_ui.instrument import parse_trace
from dsa815_ui.peaks import find_peaks
from dsa815_ui.simulator import normalize
from dsa815_ui.units import format_frequency, parse_frequency, parse_level, parse_time


@pytest.mark.parametrize("text,hz", [
    ("100", 100.0), (2.5e6, 2.5e6), ("433.92 MHz", 433.92e6), ("433.92M", 433.92e6),
    ("200k", 200e3), ("1.5 GHz", 1.5e9), ("1e3", 1e3), ("10 Hz", 10.0), (".5m", 0.5e6),
])
def test_parse_frequency(text, hz):
    assert parse_frequency(text) == pytest.approx(hz)


@pytest.mark.parametrize("bad", ["abc", "10 parsec", "", "nan", True])
def test_parse_frequency_rejects(bad):
    with pytest.raises(ValueError):
        parse_frequency(bad)


def test_parse_time_and_level():
    assert parse_time("20 ms") == pytest.approx(0.02)
    assert parse_time("5us") == pytest.approx(5e-6)
    assert parse_level("-20 dBm") == -20.0


def test_format_frequency():
    assert format_frequency(433.92e6) == "433.92 MHz"
    assert format_frequency(1.5e9) == "1.5 GHz"
    assert format_frequency(500) == "500 Hz"


def test_parse_trace_with_and_without_header():
    assert parse_trace("-1.0e+01, -2.5e+01,-3").tolist() == [-10.0, -25.0, -3.0]
    data = "-1.0e+01, -2.0e+01"
    assert parse_trace(f"#9{len(data):09d}{data}").tolist() == [-10.0, -20.0]


def test_find_peaks_orders_and_filters():
    x = np.linspace(0, 1000, 1001)
    amps = np.full_like(x, -100.0)
    amps[100], amps[500], amps[800] = -20, -40, -97  # last one is below prominence
    amps[101] = -30
    peaks = find_peaks(x, amps, count=5, min_prominence_db=6)
    assert [p["x"] for p in peaks] == [100.0, 500.0]
    assert peaks[0]["amp"] == -20


def test_find_peaks_global_max_always_reported():
    x = np.arange(10.0)
    amps = np.full(10, -50.0)
    amps[3] = -49.0  # tiny bump, below prominence, but it is the maximum
    assert find_peaks(x, amps, 3, 6)[0]["x"] == 3.0


def test_monitor_band_outside_sweep_does_not_alarm(tmp_path):
    from dsa815_ui.config import MonitorConfig
    from dsa815_ui.engine import Monitor
    from dsa815_ui.instrument import Axis

    mon = Monitor(MonitorConfig(enabled=True, threshold_dbm=-50, band_start=800e6, band_stop=900e6), tmp_path)
    axis = Axis(start=50e6, stop=500e6, span=450e6, sweep_time=0.1, ref_level=0, scale_div=10)
    x = np.linspace(50e6, 500e6, 601)
    amps = np.full(601, -90.0)
    amps[100] = -10.0  # strong signal, but outside the monitored band
    summary, events = mon.process(0.0, x, amps, axis)
    assert summary["in_band"] is False and not events and not mon.alarm

    axis = Axis(start=0, stop=1.5e9, span=1.5e9, sweep_time=0.1, ref_level=0, scale_div=10)
    x = np.linspace(0, 1.5e9, 601)
    amps = np.full(601, -90.0)
    amps[int(868e6 / 2.5e6)] = -30.0
    summary, events = mon.process(1.0, x, amps, axis)
    assert summary["alarm"] and events[0]["kind"] == "alarm"
    amps[:] = -90.0
    summary, events = mon.process(2.0, x, amps, axis)
    assert not summary["alarm"] and events[0]["kind"] == "clear"


def test_simulator_normalize():
    assert normalize("SENSe:FREQuency:CENTer") == ":FREQ:CENT"
    assert normalize(":sense:frequency:center?") == ":FREQ:CENT?"
    assert normalize(":TRACe1:MODE") == ":TRAC1:MODE"
    assert normalize(":CALCulate:MARKer1:PEAK:MAXimum") == ":CALC:MARK1:PEAK:MAX"


@pytest.mark.parametrize("text,expected", [
    ("172.21.72.93", ("172.21.72.93", None)),
    ("172.21.72.93:5025", ("172.21.72.93", 5025)),
    ("dsa815.lab", ("dsa815.lab", None)),
    ("[fe80::1]:5555", ("fe80::1", 5555)),
    ("fe80::1", ("fe80::1", None)),
])
def test_cli_parse_target(text, expected):
    from dsa815_ui.cli import parse_target
    assert parse_target(text) == expected


@pytest.mark.parametrize("env,expected", [
    (None, None), ("", None), ("off", None), ("OFF", None), ("0", None),
    ("saved", ""), ("172.21.72.93:5555", "172.21.72.93:5555"),
])
def test_cli_connect_from_env(monkeypatch, env, expected):
    from dsa815_ui.cli import connect_from_env
    if env is None:
        monkeypatch.delenv("DSA815_UI_CONNECT", raising=False)
    else:
        monkeypatch.setenv("DSA815_UI_CONNECT", env)
    assert connect_from_env() == expected
