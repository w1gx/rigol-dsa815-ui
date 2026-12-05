"""Persistent application configuration, request models and instrument profiles."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .instrument import DETECTORS, F_MAX, F_MIN, TRACE_MODES
from .units import parse_frequency, parse_level, parse_time

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,64}$")


def data_dir() -> Path:
    """Where config, profiles and logs live (override with DSA815_UI_HOME)."""
    env = os.environ.get("DSA815_UI_HOME")
    base = Path(env) if env else Path.home() / ".config" / "dsa815-ui"
    base.mkdir(parents=True, exist_ok=True)
    return base


# --------------------------------------------------------------------------
# Request / config models
# --------------------------------------------------------------------------
class ConnectionConfig(BaseModel):
    host: str = Field("192.168.1.100", min_length=1, max_length=253)
    port: int = Field(5555, ge=1, le=65535)
    timeout: float = Field(5.0, gt=0, le=60)

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", v):
            raise ValueError("invalid host name or IP address")
        return v


class AcquisitionConfig(BaseModel):
    interval: float = Field(0.25, ge=0.0, le=3600, description="Minimum seconds between trace reads")
    mode: Literal["continuous", "single"] = Field(
        "continuous",
        description="continuous: read the trace while the analyzer free-runs; "
                    "single: trigger a sweep and wait for completion (*OPC?) each time",
    )
    peak_count: int = Field(5, ge=0, le=20)
    peak_prominence_db: float = Field(6.0, ge=0, le=100)


class MonitorConfig(BaseModel):
    enabled: bool = False
    threshold_dbm: float = -50.0
    hysteresis_db: float = Field(3.0, ge=0, le=50)
    band_start: Optional[float] = Field(None, description="Hz; None = whole sweep")
    band_stop: Optional[float] = Field(None, description="Hz; None = whole sweep")
    auto_reconnect: bool = True
    log_peaks: bool = False
    log_traces: bool = False
    log_interval: float = Field(1.0, ge=0, le=86400, description="Seconds between log rows")

    @field_validator("band_start", "band_stop", mode="before")
    @classmethod
    def _freq(cls, v: Any) -> Any:
        if v is None or v == "":
            return None
        return parse_frequency(v)

    @field_validator("threshold_dbm", mode="before")
    @classmethod
    def _level(cls, v: Any) -> Any:
        return parse_level(v)

    @model_validator(mode="after")
    def _band(self) -> "MonitorConfig":
        if self.band_start is not None and self.band_stop is not None and self.band_start > self.band_stop:
            raise ValueError("band_start must be <= band_stop")
        return self


class AppConfig(BaseModel):
    connection: ConnectionConfig = ConnectionConfig()
    acquisition: AcquisitionConfig = AcquisitionConfig()
    monitor: MonitorConfig = MonitorConfig()


class InstrumentSettings(BaseModel):
    """Partial instrument configuration. Frequencies/times accept unit strings."""

    center: Optional[float] = None
    span: Optional[float] = None
    start: Optional[float] = None
    stop: Optional[float] = None
    ref_level: Optional[float] = Field(None, ge=-100, le=30)
    scale_div: Optional[float] = Field(None, ge=0.1, le=20)
    attenuation: Optional[float] = Field(None, ge=0, le=30)
    att_auto: Optional[bool] = None
    preamp: Optional[bool] = None
    rbw: Optional[float] = Field(None, ge=10, le=3e6)
    rbw_auto: Optional[bool] = None
    vbw: Optional[float] = Field(None, ge=1, le=3e6)
    vbw_auto: Optional[bool] = None
    sweep_time: Optional[float] = Field(None, ge=1e-6, le=10000)
    sweep_auto: Optional[bool] = None
    detector: Optional[str] = None
    trace_mode: Optional[str] = None
    continuous: Optional[bool] = None

    @field_validator("center", "span", "start", "stop", "rbw", "vbw", mode="before")
    @classmethod
    def _freq(cls, v: Any) -> Any:
        return None if v is None or v == "" else parse_frequency(v)

    @field_validator("ref_level", "scale_div", "attenuation", mode="before")
    @classmethod
    def _lvl(cls, v: Any) -> Any:
        return None if v is None or v == "" else parse_level(v)

    @field_validator("sweep_time", mode="before")
    @classmethod
    def _time(cls, v: Any) -> Any:
        return None if v is None or v == "" else parse_time(v)

    @field_validator("center", "start", "stop")
    @classmethod
    def _range(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and not (F_MIN <= v <= F_MAX):
            raise ValueError(f"frequency must be within {F_MIN:g}..{F_MAX:g} Hz")
        return v

    @field_validator("span")
    @classmethod
    def _span(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and not (0 <= v <= F_MAX):
            raise ValueError(f"span must be within 0..{F_MAX:g} Hz")
        return v

    @field_validator("detector")
    @classmethod
    def _det(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v.upper() not in DETECTORS:
            raise ValueError(f"detector must be one of {DETECTORS}")
        return v.upper() if v else v

    @field_validator("trace_mode")
    @classmethod
    def _tm(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v.upper() not in TRACE_MODES:
            raise ValueError(f"trace_mode must be one of {TRACE_MODES}")
        return v.upper() if v else v

    @model_validator(mode="after")
    def _start_stop(self) -> "InstrumentSettings":
        if self.start is not None and self.stop is not None and self.start >= self.stop:
            raise ValueError("start must be below stop")
        return self


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------
class ConfigStore:
    def __init__(self, base: Path | None = None):
        self.base = base or data_dir()
        self.base.mkdir(parents=True, exist_ok=True)
        self.config_file = self.base / "config.json"
        self.profile_dir = self.base / "profiles"
        self.log_dir = self.base / "logs"
        self.profile_dir.mkdir(exist_ok=True)
        self.log_dir.mkdir(exist_ok=True)

    def load(self) -> AppConfig:
        if self.config_file.exists():
            try:
                return AppConfig.model_validate_json(self.config_file.read_text())
            except ValueError:
                pass  # corrupt/outdated file: fall back to defaults
        return AppConfig()

    def save(self, cfg: AppConfig) -> None:
        tmp = self.config_file.with_suffix(".tmp")
        tmp.write_text(cfg.model_dump_json(indent=2))
        tmp.replace(self.config_file)

    # -- profiles ---------------------------------------------------------
    def _profile_path(self, name: str) -> Path:
        if not PROFILE_NAME_RE.fullmatch(name) or name.strip(". ") == "":
            raise ValueError("profile names may contain letters, digits, space, '_', '-', '.' (max 64)")
        return self.profile_dir / f"{name}.json"

    def list_profiles(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self.profile_dir.glob("*.json")):
            try:
                data = json.loads(p.read_text())
            except ValueError:
                continue
            out.append({"name": p.stem, "settings": data.get("settings", {}), "saved": data.get("saved")})
        return out

    def get_profile(self, name: str) -> dict[str, Any]:
        path = self._profile_path(name)
        if not path.exists():
            raise KeyError(name)
        return json.loads(path.read_text())

    def save_profile(self, name: str, settings: dict[str, Any], saved: str) -> None:
        self._profile_path(name).write_text(json.dumps({"settings": settings, "saved": saved}, indent=2))

    def delete_profile(self, name: str) -> None:
        path = self._profile_path(name)
        if not path.exists():
            raise KeyError(name)
        path.unlink()
