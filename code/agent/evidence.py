"""As-of evidence resolution.

Rules (verified against the dataset and the worked samples):
- A record is visible only if ``reported_on <= as_of`` (inclusive). Limits also need
  ``effective_on <= as_of``.
- Among visible revisions for the same (delivery, event|metric), the latest
  ``reported_on`` wins. A visible row with a NULL count and a ``settles_on`` date is
  *pending*; a settled row that arrives after ``as_of`` is invisible (look-ahead).
- Only ``stage='outcome'`` rows for the request's ``success_event`` count toward the
  primary metric, and rows whose measurement_definition marks them as
  non-authoritative (planning deck, dashboard placeholder, operational export) are
  ignored for qualifying counts.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .data import Store, is_non_authoritative


@dataclass
class Resolved:
    status: str                   # confirmed | pending | unavailable
    value: float | int | None     # count (outcome) or numerator (secondary)
    report_id: str | None = None
    reported_on: str | None = None
    settles_on: str | None = None
    denominator: int | None = None
    window_days: int | None = None
    superseded: list = field(default_factory=list)   # visible but older revisions
    invisible: list = field(default_factory=list)    # reported after as_of
    ignored: list = field(default_factory=list)      # non-authoritative rows
    definition: str | None = None


def resolve_outcome(store: Store, delivery_id: str, event: str, as_of: str) -> Resolved:
    rows = [r for r in store.outcomes_by_delivery.get(delivery_id, [])
            if r["event"] == event and r["stage"] == "outcome"]
    ignored = [r["report_id"] for r in rows if is_non_authoritative(r["measurement_definition"])]
    rows = [r for r in rows if r["report_id"] not in ignored]
    visible = sorted([r for r in rows if r["reported_on"] <= as_of], key=lambda r: (r["reported_on"], r["report_id"]))
    invisible = [r["report_id"] for r in rows if r["reported_on"] > as_of]
    if not visible:
        return Resolved("unavailable", None, invisible=invisible, ignored=ignored)
    last = visible[-1]
    status = "confirmed" if last["count"] is not None else "pending"
    return Resolved(status, last["count"], last["report_id"], last["reported_on"], last["settles_on"],
                    superseded=[r["report_id"] for r in visible[:-1]], invisible=invisible, ignored=ignored,
                    definition=last["measurement_definition"])


def resolve_secondary(store: Store, delivery_id: str, metric: str, as_of: str) -> Resolved:
    rows = [r for r in store.secondary_by_delivery.get(delivery_id, []) if r["metric"] == metric]
    visible = sorted([r for r in rows if r["reported_on"] <= as_of], key=lambda r: (r["reported_on"], r["report_id"]))
    invisible = [r["report_id"] for r in rows if r["reported_on"] > as_of]
    if not visible:
        return Resolved("unavailable", None, invisible=invisible)
    last = visible[-1]
    if last["numerator"] is None:
        status = "pending"
    elif not last["denominator"]:
        status = "unavailable"
    else:
        status = "confirmed"
    return Resolved(status, last["numerator"], last["report_id"], last["reported_on"], last["settles_on"],
                    denominator=last["denominator"], window_days=last["window_days"],
                    superseded=[r["report_id"] for r in visible[:-1]], invisible=invisible)


def funnel_counts(store: Store, delivery_id: str, as_of: str) -> list[dict]:
    """Latest visible funnel-stage counts per event (context only; never the primary metric)."""
    latest = {}
    for r in store.outcomes_by_delivery.get(delivery_id, []):
        if r["stage"] != "funnel" or r["reported_on"] > as_of:
            continue
        cur = latest.get(r["event"])
        if cur is None or r["reported_on"] >= cur["reported_on"]:
            latest[r["event"]] = r
    return list(latest.values())


def resolve_limit(store: Store, scope_id: str, ad_id: str, as_of: str) -> dict:
    """Latest ad limit in force at as_of for (scope, ad). Returns
    {row, superseded, future} where row may be None."""
    rows = [r for r in store.limits_by_scope.get(scope_id, []) if r["ad_id"] == ad_id]
    active = sorted([r for r in rows if r["effective_on"] <= as_of and r["reported_on"] <= as_of],
                    key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))
    future = [r for r in rows if not (r["effective_on"] <= as_of and r["reported_on"] <= as_of)]
    return {"row": active[-1] if active else None, "superseded": active[:-1], "future": future}
