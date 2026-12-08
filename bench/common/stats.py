"""Small summary helpers (no numpy: the engine venv does not carry it)."""
import math


def pct(values, p):
    """p-th percentile, linear interpolation; None for no values."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] if lo == hi else v[lo] + (v[hi] - v[lo]) * (k - lo)


def dist(values):
    v = [x for x in values if x is not None]
    if not v:
        return {"n": 0}
    return {"n": len(v), "p50": pct(v, 50), "p95": pct(v, 95), "max": max(v),
            "mean": round(sum(v) / len(v), 3)}


def rate(hits, total):
    return None if not total else round(hits / total, 4)
