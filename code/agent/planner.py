"""Per-case pipeline: parse -> retrieve/resolve -> eligibility -> allocate -> comparisons
-> fields + provenance + trace. Phase 1 uses deterministic template prose only."""
from __future__ import annotations

import re

from . import metrics as M
from .data import Store
from .engine import Allocation, allocate, build_candidates
from . import options as O
from .parse_request import parse
from . import comparisons as C
from .trace import Trace


def fmt_date(d: str | None) -> str:
    if not d:
        return "an unknown date"
    import datetime as _dt
    x = _dt.date.fromisoformat(d)
    return f"{x.strftime('%b')} {x.day}"


def plan_case(store: Store, case_id: str) -> tuple[dict, Trace]:
    req = store.requests[case_id]
    tr = Trace(case_id)
    tr.step("request", {k: req[k] for k in ["campaign_id", "as_of", "decision_deadline", "budget_usd", "objective",
                                           "success_event", "secondary_metric", "secondary_operator",
                                           "secondary_limit_pct", "outcome_value_usd", "incentive_cost_usd"]})
    brief = store.briefs.get(req["campaign_id"])
    tr.step("get_brief", {"campaign_id": req["campaign_id"], "path": brief.path if brief else None})
    params = parse(req)
    tr.step("parse_request", {"spans": params.spans})
    scopes = store.case_scopes(case_id)
    tr.step("get_case_scopes", [{k: s[k] for k in ["scope_id", "region", "audience", "eligible", "max_spend_usd"]} for s in scopes])

    cands = build_candidates(store, req, params)
    for c in cands:
        tr.step("candidate", {
            "scope_id": c.scope_id, "ad_id": c.ad_id, "deliveries": c.deliveries, "spend": c.spend,
            "outcomes": c.outcomes, "outcome_status": c.outcome_status, "outcome_refs": c.outcome_refs,
            "invisible_outcome_rows": [r for o in c.outcome_detail for r in o.invisible],
            "ignored_outcome_rows": [r for o in c.outcome_detail for r in o.ignored],
            "secondary": [c.sec_num, c.sec_den, c.sec_status], "secondary_refs": c.sec_refs,
            "invisible_secondary_rows": [r for s in c.sec_detail for r in s.invisible],
            "limit": c.limit["limit_id"] if c.limit else None,
            "limit_superseded": [l["limit_id"] for l in c.limit_superseded],
            "limit_not_in_force": [l["limit_id"] for l in c.limit_future],
            "cpo": M.r2(c.cpo), "net": M.r2(c.net), "exclusions": c.exclusions})

    allocs, notes = allocate(cands, req, params)
    opts = O.parse_options(req["question"])
    if opts:
        best, evals = O.choose(store, req, params, opts)
        tr.step("booking_options", [{k: v for k, v in e.items() if k != "combo"} for e in evals])
        agg = {}
        if best:
            for o in best["combo"]:
                for l in o.legs:
                    agg[(l.scope_id, l.ad_id)] = agg.get((l.scope_id, l.ad_id), 0) + l.spend
        allocs = [Allocation(ad, sc, round(v, 2), "fixed_option", i + 1) for i, ((sc, ad), v) in enumerate(agg.items())]
        notes = {**notes, "mode": "fixed_options", "unallocated": round(float(req["budget_usd"]) - sum(agg.values()), 2),
                 "option_choice": best and {k: v for k, v in best.items() if k != "combo"},
                 "option_evals": [{k: v for k, v in e.items() if k != "combo"} for e in evals]}
    tr.step("allocate", {"ranked": notes["ranked"],
                         "allocations": [a.__dict__ for a in allocs], "unallocated": notes["unallocated"]})
    comps = C.build(store, req, params, cands, allocs, notes)
    tr.step("comparisons", comps.trace)

    row = {
        "case_id": case_id,
        "allocations_json": [{"ad_variant_id": a.ad_id, "scope": {"scope_id": a.scope_id},
                              "allocation_usd": M.money(a.amount)} for a in allocs],
        "unallocated_budget_usd": M.money(notes["unallocated"]),
        "decision_metrics_json": decision_metrics(cands, req),
        "creative_recommendations_json": comps.creative,
        "comparisons_json": comps.comparisons,
        "evidence_refs_json": evidence_refs(store, req, params, cands, allocs, comps),
        "rationale": rationale(req, cands, allocs, notes, comps, store, params),
    }
    tr.step("output", {"n_alloc": len(allocs)})
    return row, tr


# ------------------------------------------------------------------ fields
def decision_metrics(cands, req):
    out = []
    obj = req["objective"]
    unit = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}.get(obj, "USD")
    for c in cands:
        if c.ad_source != "campaign" or c.scope.get("case_id") is None:
            continue
        status = c.outcome_status if c.outcome_status in ("confirmed", "pending") else "unavailable"
        if status == "confirmed" and c.primary_value is None:
            # counts are settled, but the metric has no usable value (zero denominator or no unit value): contract
            # status "unavailable" (output_json.md: "no usable value at the cutoff ... when a denominator is zero")
            status = "unavailable"
        sec = {"name": req["secondary_metric"], "unit": "percent",
               "value": M.r2(c.sec_value) if c.sec_status == "confirmed" else None,
               "status": c.sec_status, "operator": req["secondary_operator"],
               "limit": M.r2(req["secondary_limit_pct"]),
               "meets_limit": c.meets if c.sec_status == "confirmed" else None}
        if c.sec_bound is not None:   # question-stated bound on a pending audit: report best and worst case
            b = c.sec_bound
            # the rate itself is still pending, so its value is null; the stated bounds go in their own fields
            sec.update({"value": None, "meets_limit": c.meets, "basis": "worst_case",
                        "best_case_value": M.r2(b["best_rate"]), "worst_case_value": M.r2(b["worst_rate"])})
        if c.sec_den is not None:
            sec["numerator"] = c.sec_num
            sec["denominator"] = c.sec_den
        out.append({
            "ad_variant_id": c.ad_id, "scope": {"scope_id": c.scope_id},
            "spend_usd": M.money(c.spend),
            "qualifying_outcomes": c.outcomes if c.outcome_status == "confirmed" else None,
            "primary": {"name": obj, "unit": unit, "value": M.r2(c.primary_value), "status": status},
            "secondary": sec,
        })
    return out


def evidence_refs(store, req, params, cands, allocs, comps):
    refs = []
    seen = set()

    def add(sid, detail):
        if sid and sid not in seen:
            seen.add(sid)
            refs.append({"source_id": sid, "detail": detail})

    add(req["case_id"], f"${M.money(req['budget_usd'])} budget; objective {req['objective']}; "
        f"{req['secondary_metric']} {req['secondary_operator']} {M.r2(req['secondary_limit_pct'])}%; cutoff {req['as_of']}")
    funded = {(a.scope_id, a.ad_id) for a in allocs}
    for c in sorted(cands, key=lambda c: (c.key not in funded, c.scope_id, c.ad_id)):
        s = c.scope
        if s.get("case_id") is None:
            continue
        cap = "no scope cap" if s.get("max_spend_usd") is None else f"spend cap ${M.money(s['max_spend_usd'])}"
        add(c.scope_id, f"{s['region']} {s['audience']}: {'eligible' if s['eligible'] == 1 else 'ineligible'}, {cap}")
        for d in c.deliveries:
            dd = store.deliveries[d]
            add(d, f"{c.ad_id} ran in {s['region']} on {dd['delivery_date']}: ${M.money(dd['spend_usd'])} spend, "
                   f"{dd['impressions']:,} impressions, {dd['clicks']:,} clicks")
        for o in c.outcome_detail:
            if o.report_id:
                if o.status == "confirmed":
                    add(o.report_id, f"{c.ad_id} in {s['region']}: {o.value} {req['success_event']} reported {o.reported_on}")
                else:
                    add(o.report_id, f"{c.ad_id} in {s['region']}: {req['success_event']} pending, expected {o.settles_on}")
        for x in c.sec_detail:
            if x.report_id:
                if x.status == "confirmed":
                    add(x.report_id, f"{c.ad_id} in {s['region']}: {req['secondary_metric']} {x.value} of {x.denominator} "
                                     f"({M.r2(M.rate_pct(x.value, x.denominator))}%) over {x.window_days} days")
                else:
                    add(x.report_id, f"{c.ad_id} in {s['region']}: {req['secondary_metric']} {x.status}"
                                     + (f", expected {x.settles_on}" if x.settles_on else ""))
        if c.limit:
            L = c.limit
            add(L["limit_id"], f"{c.ad_id} in {s['region']}: limit ${M.money(L['max_spend_usd'])} effective {L['effective_on']}")
    for r in comps.refs:
        add(r["source_id"], r["detail"])
    # creatives discussed: campaign ads in eligible case scopes, comparison arms, recommendations
    ad_ids = [c.ad_id for c in cands if c.ad_source == "campaign" and c.scope.get("case_id") and c.scope.get("eligible") == 1]
    ad_ids += [r["ad_variant_id"] for r in comps.creative if r.get("ad_variant_id")]  # a new-ad brief has no base ad
    for cmp in comps.comparisons:
        if cmp.get("comparison_id"):
            for row in store.ab_by_comparison.get(cmp["comparison_id"], []):
                ad_ids.append(store.deliveries[row["delivery_id"]]["ad_id"])
    for a in dict.fromkeys(ad_ids):
        add(a, creative_detail(store.ads[a]))
    # opening segments of the recommended video ad: the baseline for any opening edit
    for r in comps.creative:
        if r.get("element") == "video opening":
            for d in store.case_deliveries(req["case_id"]):
                if d["ad_id"] != r["ad_variant_id"]:
                    continue
                ref_start = next((sg["segment_start_ms"] for sg in store.segments_by_delivery.get(d["delivery_id"], [])
                                  if sg["segment_report_id"] == r.get("source_id")), None)
                for sg in store.segments_by_delivery.get(d["delivery_id"], []):
                    if (ref_start is not None and sg["segment_start_ms"] < ref_start and sg["reported_on"] <= req["as_of"]
                            and sg["playbacks_at_start"]):
                        add(sg["segment_report_id"], f"Earlier segment {M.ms_label(sg)} of {r['ad_variant_id']} in {d['delivery_id']}: "
                            f"{sg['cta_clicks']} CTA clicks from {sg['playbacks_at_start']} playbacks "
                            f"({M.r2(sg['cta_clicks'] / sg['playbacks_at_start'] * 100)} per 100)")
    for did in params.reference_deliveries:
        d = store.deliveries.get(did)
        if not d or d["delivery_date"] > req["as_of"]:
            continue
        add(did, f"Reference extract named in the request: {d['ad_id']} on {d['delivery_date']}, ${M.money(d['spend_usd'])} spend")
        add(d["ad_id"], creative_detail(store.ads[d["ad_id"]]))
        for r in store.outcomes_by_delivery.get(did, []):
            if r["reported_on"] <= req["as_of"] and r["count"] is not None:
                add(r["report_id"], f"{did}: {r['count']} {r['event']} ({r['stage']}). "
                                    + (r.get("measurement_definition") or "")[:140])
    # peer creatives the question names by brand
    q = req["question"].lower()
    for a, ad in store.ads.items():
        if ad.get("ad_source") == "campaign" or not ad.get("brand"):
            continue
        if re.search(r"\b" + re.escape(ad["brand"].lower()) + r"\b", q):
            add(a, "Peer creative named in the request: " + creative_detail(ad))
            peer_d = sorted((d for d in store.deliveries.values() if d["ad_id"] == a and d["delivery_date"] <= req["as_of"]),
                            key=lambda d: (d["delivery_date"], d["delivery_id"]))
            if params.reference_deliveries:
                peer_d = [d for d in peer_d if d["delivery_id"] in params.reference_deliveries]
            for d in peer_d[-2:]:
                    add(d["delivery_id"], f"Peer {ad['brand']} delivery of {a} on {d['delivery_date']}: ${M.money(d['spend_usd'])} "
                                          f"spend; a different advertiser, audience and offer, so not a fair benchmark")
    return refs


def creative_detail(ad):
    first = re.split(r"(?<=[.!?])\s+|\n", (ad.get("ad_copy") or "").strip())[0]
    media = ad.get("media_path") or ""
    kind = "video" if media.endswith(".mp4") else ("no attached media" if not media else "image")
    return f"{ad.get('brand')} creative ({kind}, CTA '{ad.get('cta')}'); copy opens “{first[:120]}”"


def reference_notes(store, req, params):
    """Why a peer or reference delivery cannot set a target for this client (definitions differ)."""
    out = []
    for did in params.reference_deliveries:
        d = store.deliveries.get(did)
        if not d or d["delivery_date"] > req["as_of"]:
            continue
        ad = store.ads.get(d["ad_id"], {})
        rows = [r for r in store.outcomes_by_delivery.get(did, []) if r["reported_on"] <= req["as_of"]]
        own_event = any(r["stage"] == "outcome" and r["event"] == req["success_event"] for r in rows)
        sc = store.scopes.get(d["scope_id"], {})
        why = []
        if ad.get("ad_source") != "campaign":
            brand = ad.get("brand") or ""
            why.append(f"it is {'an' if brand[:1].upper() in 'AEIOU' and brand else 'a'} {brand} peer creative")
        if not own_event:
            evs = sorted({r["event"] for r in rows if r["stage"] == "outcome"})
            if evs:
                why.append(f"it reports {', '.join(evs)} rather than {req['success_event']}")
        for r in rows:
            m = re.search(r"window (\d{4}-\d{2}-\d{2}) through (\d{4}-\d{2}-\d{2})", r.get("measurement_definition") or "")
            if r["stage"] == "funnel" and re.search(r"all counted|including clicks and reactions", r.get("measurement_definition") or "", re.I):
                why.append(f"its {r['count']} {r['event'].replace('_', ' ')}s count every click and reaction"
                           + (f" from {m.group(1)} to {m.group(2)}" if m else ""))
        if sc.get("case_id") == req["case_id"] and sc.get("eligible") != 1:
            why.append(f"it ran in {sc.get('region')}, which is ineligible for this request")
        if why:
            out.append(f"{did} cannot set a target for this client: " + "; ".join(dict.fromkeys(why)) + ".")
    return out


def rationale(req, cands, allocs, notes, comps, store=None, params=None):
    """The row's rationale: one sentence group per concern, always in the same order."""
    byk = {c.key: c for c in cands}
    lim_txt = f"{req['secondary_operator']} {M.r2(req['secondary_limit_pct'])}%"
    parts = _funding_sentences(req, cands, allocs, notes, byk, lim_txt)
    if notes.get("mode") != "fixed_options":
        parts += _not_funded_sentences(cands)
    if store is not None and params:
        parts += reference_notes(store, req, params)
    parts += _audit_bound_sentences(req, cands)
    parts += _funnel_sentences(req, allocs, byk)
    parts += _comparison_sentences(req, comps)
    parts += _follow_up_sentences(comps)
    parts += conditional_test_note(req, cands)
    if notes["unallocated"] > 0:
        parts.append(leftover_note(req, cands, allocs, notes))
    return " ".join(parts)


def _funding_sentences(req, cands, allocs, notes, byk, lim_txt) -> list[str]:
    """What gets the money (or why the budget is held)."""
    parts = []
    if notes.get("mode") == "fixed_options":
        choice = notes.get("option_choice")
        if not choice:
            return ["Hold the budget: no fixed booking option clears the caps and the secondary limit."]
        bad_event = re.sub(r'_rate$', '', req['secondary_metric']).replace('_', ' ')
        parts.append(f"Book {' + '.join(choice['options'])} for ${M.money(choice['spend'])}: {choice['outcomes']} projected "
                     f"qualifying outcomes and {choice['bad']} projected {bad_event} events from "
                     f"{choice['installs']} installs ({M.r2(choice['rate'])}%, within {lim_txt}).")
        better = [e for e in notes["option_evals"] if e["blocked"] and e["outcomes"] > choice["outcomes"]
                  and not any("overlaps" in w for w in e["blocked"])]
        if better:
            b = max(better, key=lambda e: e["outcomes"])
            parts.append(f"{' + '.join(b['options'])} would project {b['outcomes']} but {b['blocked'][0]}.")
        return parts
    if not allocs:
        return ["Hold the budget: no eligible ad and placement clears the settled-evidence, limit and placement checks at the cutoff."]
    net_value = req["objective"] == "net_value"
    for a in allocs:
        c = byk[(a.scope_id, a.ad_id)]
        region = c.scope["region"]
        if notes.get("mode") == "block" and c.projected_outcomes is not None:
            val = f", ${M.money(c.projected_value)} projected net value" if net_value else ""
            parts.append(f"Book the ${M.money(a.amount)} block for {a.ad_id} in {region}: about {c.projected_outcomes} "
                         f"projected outcomes at its historical rate ({M.r2(c.outcomes)} from ${M.money(c.spend)}){val}, "
                         f"with {req['secondary_metric']} at {M.r2(c.sec_value)}% vs {lim_txt}.")
            for o in cands:        # name the signed blocks that lost the comparison
                if o is c or o.exclusions or o.projected_outcomes is None or o.block_price is None:
                    continue
                o_val = f" and ${M.money(o.projected_value)} projected net value" if net_value else ""
                parts.append(f"The alternative ${M.money(o.block_price)} block for {o.ad_id} in {o.scope['region']} "
                             f"projects {o.projected_outcomes} outcomes{o_val} "
                             f"({M.r2(o.outcomes)} from ${M.money(o.spend)}), so it is not booked.")
            continue
        metric = (f"${M.r2(c.cpo)} per qualifying outcome" if req["objective"] == "cost_per_outcome"
                  else f"${M.money(c.net)} net value" if net_value
                  else f"{c.outcomes} confirmed outcomes")
        parts.append(f"Fund {a.ad_id} in {region} with ${M.money(a.amount)} ({metric}, "
                     f"{req['secondary_metric']} {M.r2(c.sec_value)}% vs {lim_txt}).")
        if c.visual_evidence:
            parts.append(f"{a.ad_id} meets the placement sign-off ({c.visual_evidence[0]}).")
    return parts


def _not_funded_sentences(cands) -> list[str]:
    """Up to three excluded campaign ads in this case, eligible scopes first, each with its first reason."""
    in_case = [c for c in cands if c.exclusions and c.ad_source == "campaign" and c.scope.get("case_id")]
    blocked = ([c for c in in_case if c.scope.get("eligible") == 1]
               + [c for c in in_case if c.scope.get("eligible") != 1])
    return [f"{c.ad_id} in {c.scope['region']} is not funded: {c.exclusions[0][1]}." for c in blocked[:3]]


def _audit_bound_sentences(req, cands) -> list[str]:
    """A pending audit whose worst case the question bounds: best and worst rate, and what would reverse the plan."""
    parts = []
    limit = req["secondary_limit_pct"]
    for c in cands:
        if c.sec_bound is None or c.scope.get("eligible") != 1:
            continue
        b = c.sec_bound
        cap = int(limit * b["den"] / 100 + 1e-9)
        tol = cap - b["known"]
        state = (f"{c.ad_id}'s audit ({b['report_id']}) is still open: {b['known']} recorded among {b['adjudicated']} adjudicated "
                 f"items and {b['unresolved']} unresolved, so the rate is {M.r2(b['best_rate'])}% at best and "
                 f"{M.r2(b['worst_rate'])}% at worst against the {M.r2(limit)}% limit. ")
        if c.meets:
            verdict = (f"The worst case passes, so it can be funded today; it tolerates {tol} total "
                       f"{'misroute' if tol == 1 else 'misroutes'} in the cohort, and a reconciled count above {cap} would reverse the plan.")
        else:
            verdict = (f"The worst case fails, so it is held; settling the {b['unresolved']} open items with "
                       f"{max(cap - b['known'], 0)} or fewer additional failures would make it fundable.")
        parts.append(state + verdict)
    return parts


def _funnel_sentences(req, allocs, byk) -> list[str]:
    """'... disagree': an upstream funnel count is not the confirmed outcome count."""
    if not re.search(r"\bdisagree\b", req["question"]):
        return []
    parts = []
    for a in allocs[:1]:
        c = byk[(a.scope_id, a.ad_id)]
        if c.funnel and c.outcomes is not None:
            f = max(c.funnel, key=lambda f: f.get("count") or 0)
            parts.append(f"The {f['event'].replace('_', ' ')} count ({f['count']}) is an upstream funnel step; only "
                         f"{M.r2(c.outcomes)} became confirmed {req['success_event'].replace('_', ' ')}s by the cutoff, "
                         f"and funding follows the confirmed count.")
    return parts


def _comparison_sentences(req, comps) -> list[str]:
    """Completed tests (can the result be credited?) and proposed tests (subject, effect on today's spend, cost, timing)."""
    q = req["question"]
    second_variant = (comps.trace.get("proposed") or {}).get("second_variant") if hasattr(comps, "trace") else None
    parts = []
    for cmp in comps.comparisons:
        finding = cmp.get("finding", "")
        if cmp["status"] == "analyzed" and "cannot be credited" in finding:
            parts.append(f"{cmp['comparison_id']} cannot credit a single edit: {finding.split('one edit: ', 1)[-1]}")
        elif cmp["status"] == "analyzed" and "can be credited" in finding:
            tail = ("; no rerun is needed." if re.search(r"\brerun\b", q, re.I)
                    else "; no new clean comparison is needed." if re.search(r"clean comparison if needed", q, re.I)
                    else ".")
            parts.append(f"{cmp['comparison_id']} isolates one change, so its result can be credited as tested" + tail)
        if cmp["status"] != "proposed":
            continue
        if second_variant and second_variant.get("applied"):
            sv = second_variant
            parts.append(f"The second variant under the shared cap is {sv['ad']} (after {sv['first']}), so the proposed "
                         f"comparison tests {sv['ad']} later.")
        if cmp.get("hypothesis") and re.search(r"awaiting approval", q):
            parts.append(f"The proposed creative comparison should not change today's spend: the draft question "
                         f"“{cmp['hypothesis']}” is still awaiting approval and has no result by {fmt_date(req['as_of'])}, "
                         f"so today's allocation rests only on evidence reported by that cutoff.")
        if "estimated_cost_usd" in cmp:
            parts.append(_test_cost_sentence(cmp))
    return parts


def _test_cost_sentence(cmp) -> str:
    cost, left = cmp["estimated_cost_usd"], cmp["available_for_test_usd"]
    gap = cost - left
    if cmp["fits_budget"]:
        verdict = "so it fits" + (f" with ${M.money(-gap)} to spare" if gap < 0 else "")
    else:
        verdict = f"a ${M.money(gap)} shortfall, so defer it"
    t = f"The proposed test costs ${M.money(cost)} against ${M.money(left)} left after the rollout, " + verdict
    if "fits_deadline" in cmp:
        t += (f"; its result is due {fmt_date(cmp['result_date'])}, "
              + ("in time for the stated date" if cmp["fits_deadline"] else "too late for the stated date"))
    if cmp.get("blocking"):
        t += ". No signed slot works today: " + "; ".join(cmp["blocking"])
    return t + "."


def _follow_up_sentences(comps) -> list[str]:
    """Creative follow-ups decided in comparisons.build: an approved crop, or a rerun of a contaminated test."""
    trace = comps.trace if hasattr(comps, "trace") else {}
    parts = []
    crop = trace.get("approved_crop")
    if crop:
        parts.append(f"{crop['ad']} goes live with the signed top-{crop['crop_pct']}% crop and its copy and CTA unchanged; "
                     f"no other asset change is approved, so no creative test is proposed.")
    rr = trace.get("rerun")
    if rr and rr.get("rerun"):
        default_clean = ("Households already exposed would bring their earlier exposure into the new "
                         "result, so the rerun uses a fresh household roster with one assignment per eligible household.")
        parts.append(f"Rerun {rr['comparison_id']} before carrying {rr['treatment']}'s line forward: " + "; ".join(rr["why"])
                     + ". " + rr.get("clean", default_clean))
    return parts


def conditional_test_note(req, cands) -> list[str]:
    """'Recommend a follow-up creative test for ad_X only if the current cohort has a settled count of zero.'"""
    m = re.search(r"test for (ad_\d+) only if the current cohort has a settled count of zero", req["question"])
    if not m:
        return []
    ad = m.group(1)
    mine = [c for c in cands if c.ad_id == ad and c.ad_source == "campaign" and c.scope.get("eligible") == 1]
    if any(c.outcome_status == "confirmed" and c.outcomes == 0 for c in mine):
        return [f"{ad}'s current cohort has settled at zero confirmed outcomes, so the condition is met and the "
                f"follow-up creative test is proposed."]
    pend = [c for c in mine if c.outcome_status == "pending"]
    if pend:
        due = sorted(o.settles_on for c in pend for o in c.outcome_detail if o.status == "pending" and o.settles_on)
        return [f"The follow-up creative test for {ad} stays pending: its current cohort has not settled by "
                f"{fmt_date(req['as_of'])}" + (f" (the count is due {fmt_date(due[-1])})" if due else "")
                + ". Propose it only if the cohort settles at zero; a settled count above zero means no follow-up test."]
    if any(c.outcome_status == "confirmed" and c.outcomes for c in mine):
        n = max(c.outcomes for c in mine if c.outcome_status == "confirmed" and c.outcomes)
        return [f"{ad}'s current cohort settled at {M.r2(n)} confirmed outcomes, above zero, so no follow-up creative test is proposed."]
    return [f"No settled count is available for {ad}'s current cohort, so the follow-up creative test stays pending."]


def leftover_note(req, cands, allocs, notes) -> str:
    """Why money is left over, and what new evidence or event would let it be spent."""
    byk = {c.key: c for c in cands}
    lim = f"{req['secondary_operator']} {M.r2(req['secondary_limit_pct'])}%"
    metric = req["secondary_metric"]
    now, change, caps = [], [], []
    if notes.get("mode") == "fixed_options":
        ch = notes.get("option_choice")
        now.append(f"the chosen booking options cost ${M.money(ch['spend'])} in total" if ch
                   else "no fixed booking option clears the caps and the secondary limit")
        change.append("a further signed booking option fits the remaining budget and keeps the projected rate within the limit")
    for a in allocs:
        c = byk.get((a.scope_id, a.ad_id))
        if c is None:
            continue
        where = f"{a.ad_id} in {c.scope['region']}"
        if a.binding == "scope_cap":
            now.append(f"{where} has reached the ${M.money(c.scope['max_spend_usd'])} spend cap on {a.scope_id}")
            caps.append(a.scope_id)
        elif a.binding == "ad_limit":
            lid = (c.limit or {}).get("limit_id", "the signed ad limit")
            now.append(f"{where} is held at the ${M.money(c.limit['max_spend_usd'])} allowed by {lid}")
            change.append(f"{lid} is revised to allow more spend on {a.ad_id}")
        elif a.binding.startswith("shared_cap"):
            now.append(f"{where} has used the room left under the shared cap")
            change.append("the shared cap is raised")
        elif a.binding == "signed_block":
            now.append(f"the signed block for {where} is a fixed ${M.money(a.amount)} booking")
            change.append(f"another signed block fits the remaining ${M.money(notes['unallocated'])}")
    if caps:
        caps = list(dict.fromkeys(caps))
        change.insert(0, f"the client raises the {caps[0]} cap" if len(caps) == 1
                      else f"the client raises the {', '.join(caps[:-1])} and {caps[-1]} caps")
    funded = {(a.scope_id, a.ad_id) for a in allocs}
    held = [c for c in cands if c.exclusions and c.key not in funded and c.ad_source == "campaign" and c.scope.get("case_id")]
    held.sort(key=lambda c: c.scope.get("eligible") != 1)
    seen = set()
    for c in held:
        code, msg = c.exclusions[0]
        where = f"{c.ad_id} in {c.scope['region']}"
        if (c.ad_id, code) in seen or len(seen) >= 3:
            continue
        seen.add((c.ad_id, code))
        if code == "outcome_pending":
            due = sorted(o.settles_on for o in c.outcome_detail if o.status == "pending" and o.settles_on)
            now.append(f"{where}'s qualifying outcomes are still pending" + (f" until {fmt_date(due[-1])}" if due else ""))
            change.append(f"{c.ad_id}'s outcomes settle above zero with {metric} {lim}")
        elif code == "outcome_unavailable":
            now.append(f"{where} has no usable outcome report by the cutoff")
            change.append(f"a settled outcome report arrives for {where}")
        elif code in ("zero_outcomes", "below_min_outcomes"):
            now.append(f"{where} has {'no' if code == 'zero_outcomes' else 'too few'} confirmed qualifying outcomes")
            change.append(f"{c.ad_id} converts in a settled cohort")
        elif code == "secondary_fails":
            now.append(f"{where} has {metric} at {M.r2(c.sec_value)}%, outside {lim}")
            change.append(f"{c.ad_id}'s {metric} comes back {lim}")
        elif code == "secondary_pending":
            now.append(f"{where}'s {metric} is still pending")
            change.append(f"{c.ad_id}'s {metric} settles {lim}")
        elif code == "secondary_unavailable":
            now.append(f"{where} has no usable {metric} report")
            change.append(f"a usable {metric} report shows {c.ad_id} within {lim}")
        elif code == "worst_case_fails":
            now.append(f"{where}'s worst-case {metric} fails {lim}")
            change.append("the open audit items settle within the tolerance stated above")
        elif code == "signoff_fail":
            lid = msg.split(" ", 1)[0]
            now.append(f"{where} does not meet the {lid} sign-off")
            change.append(f"a version of {c.ad_id} meets the {lid} sign-off")
        elif code == "ineligible_scope":
            now.append(f"{c.scope['region']} ({c.scope_id}) is not cleared for this request")
            change.append(f"the client clears {c.scope['region']} for this request")
        elif code == "unit_value_unavailable":
            now.append(f"{where} has no contribution value per qualifying outcome")
            change.append(f"a signed contribution value is provided for {c.ad_id}")
        elif code == "non_positive_net":
            now.append(f"{where} does not return a positive net value")
            change.append(f"{c.ad_id} earns more per outcome or costs less")
        else:
            now.append(f"{where}: {msg}")
    if not now:
        now.append("no other eligible ad and placement has settled evidence that clears the checks")
    if not change:
        change.append("an eligible ad and placement reports settled evidence that clears the checks")
    change = list(dict.fromkeys(change))[:4]
    ch = change[0] if len(change) == 1 else ", ".join(change[:-1]) + " or " + change[-1]
    return (f"${M.money(notes['unallocated'])} stays unallocated because " + "; ".join(dict.fromkeys(now)) + ". "
            f"It could be spent if {ch}.")
