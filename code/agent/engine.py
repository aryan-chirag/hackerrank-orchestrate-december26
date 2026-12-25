"""Candidate construction, eligibility (with exclusion reasons) and allocation.

A *candidate* is one (scope, ad) pair from the case's delivery report. Each candidate
carries its resolved evidence, computed metrics and every reason it cannot be funded.
Allocation is a deterministic greedy fill over the fundable candidates, ranked on the
request's objective, bounded by scope caps, the ad limit in force, shared caps and the
remaining budget. Unsupported money stays unallocated.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass, field

from . import metrics as M
from .data import Store
from .evidence import resolve_limit, resolve_outcome, resolve_secondary, funnel_counts
from .parse_notes import parse_limit_reason
from . import creative as CR


@dataclass
class Candidate:
    scope_id: str
    ad_id: str
    deliveries: list
    ad_source: str
    scope: dict
    spend: float = 0.0
    impressions: int = 0
    clicks: int = 0
    outcomes: int | None = None
    outcome_status: str = "unavailable"
    outcome_refs: list = field(default_factory=list)
    outcome_detail: list = field(default_factory=list)
    sec_num: int | None = None
    sec_den: int | None = None
    sec_status: str = "unavailable"
    sec_refs: list = field(default_factory=list)
    sec_detail: list = field(default_factory=list)
    sec_value: float | None = None
    meets: bool | None = None
    primary_value: float | None = None
    cpo: float | None = None
    net: float | None = None
    limit: dict | None = None
    limit_superseded: list = field(default_factory=list)
    limit_future: list = field(default_factory=list)
    exclusions: list = field(default_factory=list)
    funnel: list = field(default_factory=list)
    notes: dict = field(default_factory=dict)       # parsed signed-note terms for the limit in force
    unit_value: float | None = None
    block_price: float | None = None
    projected_outcomes: int | None = None
    projected_value: float | None = None
    flags: list = field(default_factory=list)       # non-blocking notes (e.g. visual_unverified)
    visual_evidence: list = field(default_factory=list)   # recorded visual sign-off checks that passed
    sec_bound: dict | None = None                    # question-stated best/worst case for a pending rate
    creative_checks: list = field(default_factory=list)

    @property
    def key(self):
        return (self.scope_id, self.ad_id)

    @property
    def fundable(self):
        return not self.exclusions


def build_candidates(store: Store, req: dict, params) -> list[Candidate]:
    as_of = req["as_of"]
    event = req["success_event"]
    metric = req["secondary_metric"]
    op = req["secondary_operator"]
    limit = req["secondary_limit_pct"]
    groups: "OrderedDict[tuple, list]" = OrderedDict()
    for d in store.case_deliveries(req["case_id"]):
        groups.setdefault((d["scope_id"], d["ad_id"]), []).append(d)

    cands = []
    for (scope_id, ad_id), dels in groups.items():
        scope = store.scopes[scope_id]
        ad = store.ads.get(ad_id, {})
        c = Candidate(scope_id, ad_id, [d["delivery_id"] for d in dels], ad.get("ad_source", "?"), scope)
        visible_dels = [d for d in dels if d["delivery_date"] <= as_of]
        c.spend = sum(d["spend_usd"] for d in visible_dels)
        c.impressions = sum(d["impressions"] for d in visible_dels)
        c.clicks = sum(d["clicks"] for d in visible_dels)

        # primary outcome (pooled over the pair's deliveries when all are settled)
        outs = [resolve_outcome(store, d["delivery_id"], event, as_of) for d in visible_dels]
        c.outcome_detail = outs
        c.outcome_refs = [o.report_id for o in outs if o.report_id]
        if outs and all(o.status == "confirmed" for o in outs):
            c.outcomes = sum(o.value for o in outs)
            c.outcome_status = "confirmed"
        elif any(o.status == "pending" for o in outs):
            c.outcome_status = "pending"
        else:
            c.outcome_status = "unavailable"

        secs = [resolve_secondary(store, d["delivery_id"], metric, as_of) for d in visible_dels]
        c.sec_detail = secs
        c.sec_refs = [s.report_id for s in secs if s.report_id]
        if secs and all(s.status == "confirmed" for s in secs):
            c.sec_num = sum(s.value for s in secs)
            c.sec_den = sum(s.denominator for s in secs)
            c.sec_status = "confirmed"
            c.sec_value = M.rate_pct(c.sec_num, c.sec_den)
            c.meets = M.meets(c.sec_value, op, limit)
        elif any(s.status == "pending" for s in secs):
            c.sec_status = "pending"
            c.sec_den = secs[0].denominator if len(secs) == 1 else None
            b = params.bounded_pending
            if b and len(secs) == 1 and secs[0].denominator == b["den"]:
                best = b["known"]; worst = b["known"] + b["unresolved"] * b["per_item"]
                c.sec_bound = {**b, "best_rate": M.rate_pct(best, b["den"]), "worst_rate": M.rate_pct(worst, b["den"]),
                               "report_id": secs[0].report_id}
                c.sec_num, c.sec_value = worst, M.rate_pct(worst, b["den"])
                c.meets = M.meets(c.sec_value, op, limit)
        else:
            c.sec_status = "unavailable"

        lim = resolve_limit(store, scope_id, ad_id, as_of)
        c.limit, c.limit_superseded, c.limit_future = lim["row"], lim["superseded"], lim["future"]
        c.notes = parse_limit_reason(c.limit["reason"]) if c.limit else {}
        c.block_price = c.notes.get("block_price")
        c.funnel = [f for d in visible_dels for f in funnel_counts(store, d["delivery_id"], as_of)]

        # metrics
        if c.outcome_status == "confirmed":
            c.cpo = M.cost_per_outcome(c.spend, c.outcomes)
            c.unit_value = params.unit_value_for(ad_id, req, c.notes)
            if c.unit_value is not None:
                c.net = M.net_value(c.outcomes, c.unit_value, c.spend, params.incentive(req))
            if c.block_price is not None and params.block_mode:
                c.projected_outcomes = M.projected_outcomes(c.block_price, c.spend, c.outcomes)
                if req["objective"] == "net_value" and c.unit_value is not None:
                    c.projected_value = M.net_value(c.projected_outcomes, c.unit_value, c.block_price, params.incentive(req))
                elif req["objective"] == "cost_per_outcome":
                    c.projected_value = (c.block_price / c.projected_outcomes) if c.projected_outcomes else None
                else:
                    c.projected_value = c.projected_outcomes
        c.primary_value = primary_value(c, req)
        cands.append(c)
    apply_creative_requirements(store, req, params, cands)
    for c in cands:
        apply_eligibility(c, req, params)
    return cands


def apply_creative_requirements(store: Store, req: dict, params, cands: list) -> None:
    live = [c for c in cands if c.ad_source == "campaign" and c.scope.get("case_id") and c.scope.get("eligible") == 1]
    # 1) question-level placement requirement
    if params.required_creative and live:
        ads = [store.ads[a] for a in sorted({c.ad_id for c in live})]
        m = CR.match_question_requirement(params.required_creative, ads)
        for c in live:
            c.creative_checks.append({"source": "question", **m})
            if m["decisive"] and c.ad_id not in m["winners"]:
                c.exclusions.append(("creative_not_approved",
                                     f"placement approval requires '{params.required_creative}', which {c.ad_id} does not use"))
            elif not m["decisive"]:
                c.flags.append("creative_requirement_undecided")
    # 2) scope-level sign-off notes in the limits in force
    by_scope = {}
    for c in cands:
        if c.limit and CR.is_signoff(c.limit["reason"]):
            by_scope.setdefault(c.scope_id, {})[c.limit["limit_id"]] = c.limit["reason"]
    reviews = CR.visual_reviews().get(req["case_id"], {})
    for c in live:
        for lid, reason in by_scope.get(c.scope_id, {}).items():
            res = CR.check_signoff(reason, store.ads[c.ad_id])
            # played-length rule: "maximum N-second video slot ... the played portion must fit"
            m = re.search(r"maximum (\d+)-second video slot", reason)
            if m:
                segs = [g for d in c.deliveries for g in store.segments_by_delivery.get(d, []) if g["reported_on"] <= req["as_of"]]
                if segs:
                    played = (max(g["segment_end_ms"] for g in segs) - min(g["segment_start_ms"] for g in segs)) / 1000
                    (res["passes"] if played <= int(m.group(1)) else res["fails"]).append(
                        f"played portion {M.r2(played)}s vs a {m.group(1)}-second slot")
            rv = reviews.get(c.ad_id)
            if res["unverified"] and rv is not None and not res["fails"]:
                res["unverified"] = []
                res["visual_review"] = rv
                if rv["meets"]:
                    res["passes"].append(f"visual review: {rv['evidence']}")
                    c.visual_evidence.append(f"{lid}: {rv['evidence']}")
                else:
                    res["fails"].append(f"visual review: {rv['evidence']}")
            c.creative_checks.append({"source": lid, **res})
            if res["fails"]:
                c.exclusions.append(("signoff_fail", f"{lid} sign-off: {res['fails'][0]}"))
            if res["unverified"] and not res["fails"]:      # already excluded on a checkable rule
                c.flags.append(f"visual_unverified:{lid}")


def primary_value(c: Candidate, req: dict):
    obj = req["objective"]
    if c.outcome_status != "confirmed":
        return None
    if obj == "cost_per_outcome":
        return c.cpo
    if obj == "net_value":
        return c.net
    if obj == "max_confirmed_outcomes":
        return c.outcomes
    return c.cpo


def apply_eligibility(c: Candidate, req: dict, params) -> None:
    s = c.scope
    ex = c.exclusions
    if c.ad_source != "campaign":
        ex.append(("peer_ad", f"{c.ad_id} is a peer ad, not a client creative"))
    if s.get("case_id") is None:
        ex.append(("peer_scope", f"{c.scope_id} is a peer/reference scope outside this case"))
    elif s.get("eligible") != 1:
        ex.append(("ineligible_scope", f"{c.scope_id} is marked ineligible for this request"))
    elif s.get("max_spend_usd") is not None and s["max_spend_usd"] <= 0:
        ex.append(("zero_scope_cap", f"{c.scope_id} has a $0 spend cap"))
    if c.limit is not None:
        if c.limit.get("max_spend_usd") is not None and c.limit["max_spend_usd"] <= 0:
            ex.append(("zero_ad_limit", f"{c.limit['limit_id']} caps {c.ad_id} at $0 in {c.scope_id}"))
        if c.limit.get("remaining_capacity") == 0:
            ex.append(("no_capacity", f"{c.limit['limit_id']} reports no remaining capacity"))
    if c.outcome_status != "confirmed":
        ex.append(("outcome_" + c.outcome_status, f"qualifying outcome is {c.outcome_status} at {req['as_of']}"))
    elif not c.outcomes:
        ex.append(("zero_outcomes", "no confirmed qualifying outcomes"))
    elif params.min_outcomes and c.outcomes < params.min_outcomes:
        ex.append(("below_min_outcomes", f"{c.outcomes} confirmed outcomes < required {params.min_outcomes}"))
    if c.sec_bound is not None:
        if not c.meets:
            ex.append(("worst_case_fails", f"worst-case {req['secondary_metric']} {M.r2(c.sec_value)}% "
                                           f"fails {req['secondary_operator']} {req['secondary_limit_pct']}%"))
    elif c.sec_status != "confirmed":
        ex.append(("secondary_" + c.sec_status, f"{req['secondary_metric']} is {c.sec_status} at {req['as_of']}"))
    elif c.meets is False:
        ex.append(("secondary_fails", f"{req['secondary_metric']} {M.r2(c.sec_value)}% fails {req['secondary_operator']} {req['secondary_limit_pct']}%"))
    if req["objective"] == "net_value" and c.outcome_status == "confirmed" and c.net is None:
        ex.append(("unit_value_unavailable", "no contribution per qualifying outcome is available for this ad"))
    if params.block_mode:
        if c.block_price is None:
            ex.append(("no_signed_block", "no signed booking block is in force for this ad and scope"))
        elif c.block_price > float(req["budget_usd"] or 0) + 1e-9:
            ex.append(("block_over_budget", f"signed block ${M.money(c.block_price)} exceeds the ${M.money(req['budget_usd'])} budget"))
        elif c.scope.get("max_spend_usd") is not None and c.block_price > c.scope["max_spend_usd"] + 1e-9:
            ex.append(("block_over_scope_cap", f"signed block ${M.money(c.block_price)} exceeds the scope cap"))
        if req["objective"] == "net_value" and c.projected_value is not None and c.projected_value <= 0:
            ex.append(("non_positive_net", f"projected net value ${M.money(c.projected_value)} is not positive"))
    elif req["objective"] == "net_value" and c.net is not None and c.net <= 0:
        ex.append(("non_positive_net", f"net value ${M.money(c.net)} is not positive"))
    for code, msg in params.extra_exclusions(c, req):
        ex.append((code, msg))


def rank_key(c: Candidate, req: dict):
    obj = req["objective"]
    if c.projected_value is not None:
        if obj == "cost_per_outcome":
            return (c.projected_value, -(c.projected_outcomes or 0))
        return (-c.projected_value, -(c.projected_outcomes or 0), c.block_price or 0)
    if obj == "net_value":
        per_dollar = (c.net / c.spend) if c.spend else 0
        return (-per_dollar, c.cpo or 0)
    if obj == "max_confirmed_outcomes":
        per_dollar = (c.outcomes / c.spend) if c.spend else 0
        return (-per_dollar, c.cpo or 0)
    return (c.cpo if c.cpo is not None else float("inf"), -(c.outcomes or 0))


@dataclass
class Allocation:
    ad_id: str
    scope_id: str
    amount: float
    binding: str          # which constraint stopped the fill
    rank: int


def allocate(cands: list[Candidate], req: dict, params) -> tuple[list[Allocation], dict]:
    budget = float(req["budget_usd"] or 0)
    remaining = budget
    scope_left = {}
    for c in cands:
        cap = c.scope.get("max_spend_usd")
        scope_left[c.scope_id] = float("inf") if cap is None else float(cap)
    shared = {k: v for k, v in params.shared_caps().items()}  # name -> {"ads": set, "cap": float}
    fundable = sorted([c for c in cands if c.fundable], key=lambda c: rank_key(c, req))
    allocs = []
    notes = {"ranked": [c.key for c in fundable], "mode": "block" if params.block_mode else "greedy"}
    if params.block_mode:
        if fundable:
            best = fundable[0]
            allocs.append(Allocation(best.ad_id, best.scope_id, round(best.block_price, 2), "signed_block", 1))
        notes["unallocated"] = round(budget - sum(a.amount for a in allocs), 2)
        return allocs, notes
    for i, c in enumerate(fundable, 1):
        if remaining <= 1e-9:
            break
        bounds = {"budget": remaining, "scope_cap": scope_left[c.scope_id]}
        if c.limit is not None and c.limit.get("max_spend_usd") is not None:
            bounds["ad_limit"] = float(c.limit["max_spend_usd"])
        for name, sc in shared.items():
            if c.ad_id in sc["ads"]:
                bounds[f"shared_cap:{name}"] = sc["cap"]
        amount = min(bounds.values())
        if amount <= 1e-9:
            continue
        binding = min(bounds, key=bounds.get)
        amount = round(amount, 2)
        allocs.append(Allocation(c.ad_id, c.scope_id, amount, binding, i))
        remaining -= amount
        scope_left[c.scope_id] -= amount
        for name, sc in shared.items():
            if c.ad_id in sc["ads"]:
                sc["cap"] -= amount
    notes["unallocated"] = round(budget - sum(a.amount for a in allocs), 2)
    return allocs, notes
