"""Server-side Plotly figures (used for standalone HTML snapshots)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import plotly.graph_objects as go

if TYPE_CHECKING:
    from .engine import Engine

TRACE = "#338ced"     # categorical slot 1 (dark mode)
MAXHOLD = "#e76624"   # categorical slot 2 (dark mode)
CRITICAL = "#dc3c3d"  # status: critical (threshold line)
INK = "#efefef"
INK2 = "#9c9c9c"
GRID = "#303030"
SURFACE = "#191919"


def spectrum_figure(engine: "Engine") -> go.Figure:
    msg = engine.trace_message()
    zero_span = msg["x_unit"] == "s"
    x = engine.x
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=x, y=engine.amps, name="Trace", mode="lines",
                             line=dict(color=TRACE, width=2)))
    if engine.max_hold is not None:
        fig.add_trace(go.Scatter(x=x, y=engine.max_hold, name="Max hold", mode="lines",
                                 line=dict(color=MAXHOLD, width=1.5)))
    if engine.peaks:
        fig.add_trace(go.Scatter(
            x=[p["x"] for p in engine.peaks], y=[p["amp"] for p in engine.peaks],
            name="Peaks", mode="markers+text", marker=dict(size=9, color=INK, symbol="triangle-down"),
            text=[f"{p['amp']:.1f} dBm" for p in engine.peaks], textposition="top center",
            textfont=dict(color=INK, size=11)))
    mon = engine.cfg.monitor
    if mon.enabled:
        fig.add_hline(y=mon.threshold_dbm, line=dict(color=CRITICAL, dash="dash", width=1.5),
                      annotation_text=f"Threshold {mon.threshold_dbm:.1f} dBm",
                      annotation_font_color=INK)
    ref, pdiv = msg["ref_level"], msg["scale_div"]
    yrange = [ref - 10 * pdiv, ref] if ref is not None and pdiv else None
    idn = engine.inst.idn if engine.inst else "DSA815"
    fig.update_layout(
        title=dict(text=f"{idn.split(',')[1] if ',' in idn else idn} — {datetime.now():%Y-%m-%d %H:%M:%S}",
                   font=dict(color=INK)),
        template="plotly_dark", paper_bgcolor=SURFACE, plot_bgcolor=SURFACE,
        font=dict(family="system-ui, -apple-system, Segoe UI, sans-serif", color=INK2),
        xaxis=dict(title="Time (s)" if zero_span else "Frequency", ticksuffix="s" if zero_span else "Hz",
                   exponentformat="SI", gridcolor=GRID, zeroline=False),
        yaxis=dict(title="Amplitude (dBm)", range=yrange, gridcolor=GRID, zeroline=False),
        hovermode="x unified", legend=dict(orientation="h", y=1.02, x=1, xanchor="right", yanchor="bottom"),
        margin=dict(l=60, r=20, t=70, b=50),
    )
    return fig
