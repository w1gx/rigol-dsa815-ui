"""Peak search on a spectrum trace."""

from __future__ import annotations

import numpy as np


def _prominence(amps: np.ndarray, i: int) -> float:
    """Height of peak i above the higher of the two minima separating it from taller peaks."""
    peak = amps[i]
    left = amps[:i][::-1]
    higher = np.nonzero(left > peak)[0]
    left_min = left[: higher[0]].min() if higher.size else (left.min() if left.size else peak)
    right = amps[i + 1:]
    higher = np.nonzero(right > peak)[0]
    right_min = right[: higher[0]].min() if higher.size else (right.min() if right.size else peak)
    return float(peak - max(left_min, right_min))


def find_peaks(
    x: np.ndarray,
    amps: np.ndarray,
    count: int = 5,
    min_prominence_db: float = 6.0,
    min_separation: int = 3,
    threshold: float | None = None,
) -> list[dict]:
    """Return up to `count` peaks as [{'x', 'amp', 'prominence'}], strongest first.

    The global maximum is always reported (prominence = its height above the
    trace minimum); other local maxima must stand at least `min_prominence_db`
    above their surroundings and be `min_separation` bins away from a stronger peak.
    """
    amps = np.asarray(amps, dtype=float)
    x = np.asarray(x, dtype=float)
    n = amps.size
    if n == 0 or count <= 0:
        return []
    if n < 3:
        i = int(np.argmax(amps))
        return [{"x": float(x[i]), "amp": float(amps[i]), "prominence": 0.0}]

    padded = np.concatenate(([-np.inf], amps, [-np.inf]))
    is_max = (padded[1:-1] >= padded[:-2]) & (padded[1:-1] > padded[2:])
    candidates = np.nonzero(is_max)[0]
    floor = float(np.median(amps))
    candidates = candidates[amps[candidates] >= floor]
    candidates = candidates[np.argsort(amps[candidates])[::-1]][: max(50, count * 10)]

    chosen: list[int] = []
    result: list[dict] = []
    gmax = int(np.argmax(amps))
    for i in candidates:
        i = int(i)
        if threshold is not None and amps[i] < threshold:
            break
        if any(abs(i - j) < min_separation for j in chosen):
            continue
        prom = float(amps[i] - amps.min()) if i == gmax else _prominence(amps, i)
        if i != gmax and prom < min_prominence_db:
            continue
        chosen.append(i)
        result.append({"x": float(x[i]), "amp": round(float(amps[i]), 2), "prominence": round(prom, 2)})
        if len(result) >= count:
            break
    return result
