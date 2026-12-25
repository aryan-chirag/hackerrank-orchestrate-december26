"""Deterministic metric arithmetic. No model ever computes these numbers."""
from __future__ import annotations

import math


def r2(x):
    """Round to 2 decimals; return int when the value is whole (matches sample style)."""
    if x is None:
        return None
    v = round(float(x) + 0.0, 2)
    return int(v) if float(v).is_integer() else v


def money(x):
    if x is None:
        return None
    v = round(float(x), 2)
    return int(v) if v.is_integer() else v


def cost_per_outcome(spend, outcomes):
    if spend is None or not outcomes:
        return None
    return spend / outcomes


def rate_pct(num, den):
    if num is None or not den:
        return None
    return 100.0 * num / den


def meets(value, op, limit):
    """Inclusive comparison against the secondary limit (a value exactly at a floor passes)."""
    if value is None or limit is None:
        return None
    eps = 1e-9
    if op == "<=":
        return value <= limit + eps
    if op == ">=":
        return value >= limit - eps
    if op == "<":
        return value < limit
    if op == ">":
        return value > limit
    raise ValueError(f"unknown operator {op}")


def net_value(outcomes, unit_value, spend, incentive=0.0):
    if outcomes is None or unit_value is None or spend is None:
        return None
    return outcomes * (unit_value - (incentive or 0.0)) - spend


def per_100(outcomes, spend):
    if outcomes is None or not spend:
        return None
    return 100.0 * outcomes / spend


def stress_rate(num, den, extra=1):
    """Rate after `extra` additional failures inside the same reviewed cohort."""
    if num is None or not den:
        return None
    return 100.0 * (num + extra) / den


def max_tolerable_failures(den, op, limit):
    """Largest numerator that still meets a '<=' limit for a fixed denominator."""
    if not den or limit is None:
        return None
    if op in ("<=", "<"):
        k = math.floor(den * limit / 100.0 + 1e-9)
        if op == "<" and k * 100.0 / den >= limit:
            k -= 1
        return max(k, 0)
    return None


def min_successes_for_floor(den, limit):
    if not den or limit is None:
        return None
    return math.ceil(den * limit / 100.0 - 1e-9)


def projected_outcomes(price, hist_spend, hist_outcomes):
    """Whole qualifying outcomes a fixed block buys at the historical rate (rounded down)."""
    if not hist_spend or hist_outcomes is None:
        return None
    return math.floor(price * hist_outcomes / hist_spend + 1e-9)


def ms_label(seg) -> str:
    def f(ms):
        x = ms / 1000
        return f"{int(x)}" if abs(x - round(x)) < 1e-9 else f"{x:.1f}"
    return f"{f(seg['segment_start_ms'])}–{f(seg['segment_end_ms'])}s"
