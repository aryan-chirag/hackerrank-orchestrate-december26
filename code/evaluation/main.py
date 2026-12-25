"""Deterministic evaluator: one verdict per scored case.

It re-derives the facts it checks directly from the SQLite evidence (its own as-of
resolution, not the agent's engine), so a bug in the agent's resolver shows up as a
disagreement instead of being repeated. It shares two things with the agent: the raw data
loader and the filter for non-authoritative outcome definitions.

Checks per case
  schema        header, JSON columns parse as lists of objects, required allocation keys
  coverage      every scored case_id appears exactly once
  reconcile     allocations + unallocated == budget; no negative amounts
  eligibility   funded scope belongs to the case and is eligible; ad is a campaign ad
  caps          amount <= scope cap and <= ad limit in force at as_of
  evidence      funded pair has confirmed outcomes > 0 and confirmed secondary within the limit
  provenance    every cited source exists, is linked to the case, and is dated on or before as_of
  metrics       decision_metrics spend / outcomes / primary / secondary agree with recomputation
  narrative     rationale present and names every funded ad
Verdict: FAIL if any hard check fails; WARN if only soft checks (metrics rounding, narrative,
trace missing); otherwise PASS.

Usage: python code/evaluation/main.py [--csv output.csv] [--traces code/traces]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.data import CODE_DIR, DEFAULT_DATASET, REPO_ROOT, Store, is_non_authoritative  # noqa: E402

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
EPS = 0.011


# ------------------------------------------------------------ independent resolution
def latest_visible(rows, as_of, key="reported_on"):
    vis = [r for r in rows if (r.get(key) or "") <= as_of]
    return sorted(vis, key=lambda r: (r[key], r.get("report_id") or ""))[-1] if vis else None


def outcome_at(store, did, event, as_of):
    rows = [r for r in store.outcomes_by_delivery.get(did, [])
            if r["stage"] == "outcome" and r["event"] == event and not is_non_authoritative(r.get("measurement_definition"))]
    r = latest_visible(rows, as_of)
    if r is None:
        return "missing", None
    return ("pending", None) if r["count"] is None else ("confirmed", r["count"])


def secondary_at(store, did, metric, as_of):
    rows = [r for r in store.secondary_by_delivery.get(did, []) if r["metric"] == metric]
    r = latest_visible(rows, as_of)
    if r is None:
        return "missing", None, None
    if r["numerator"] is None:
        return "pending", None, None
    return "confirmed", r["numerator"], r["denominator"]


def limit_at(store, scope_id, ad_id, as_of):
    rows = [r for r in store.limits_by_scope.get(scope_id, []) if r["ad_id"] == ad_id
            and r["effective_on"] <= as_of and r["reported_on"] <= as_of]
    return sorted(rows, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))[-1] if rows else None


def question_bound_den(req):
    import re
    m = re.search(r"fixed (\d+)-\w+ cohort", req["question"])
    return int(m.group(1)) if m else None


def question_worst_case(req, store, did):
    """Independent parse of a question-stated worst case for a pending audited rate:
    known failures + unresolved items (each adding at most one), over the fixed denominator."""
    import re
    q = req["question"]
    m = re.search(r"fixed (\d+)-\w+ cohort: (\d+) have been adjudicated and (\w+) (?:is|are) unresolved", q)
    k = re.search(r"records (\d+) \w+ among the (\d+) adjudicated", q)
    if not (m and k and "can add at most one" in q):
        return None
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
    unresolved = int(m.group(3)) if m.group(3).isdigit() else words.get(m.group(3).lower())
    st, n, dd = secondary_at(store, did, req["secondary_metric"], req["as_of"])
    rows = [r for r in store.secondary_by_delivery.get(did, []) if r["metric"] == req["secondary_metric"]
            and r["reported_on"] <= req["as_of"]]
    if st != "pending" or not rows or rows[-1]["denominator"] != int(m.group(1)) or unresolved is None:
        return None
    return int(k.group(1)) + unresolved


def meets(v, op, lim):
    return v <= lim + 1e-9 if op == "<=" else v >= lim - 1e-9


def source_date(store, sid):
    src = store.source_index.get(sid)
    if not src:
        return None
    row = src[1] if isinstance(src[1], dict) else (src[1][0] if src[1] else {})
    if not isinstance(row, dict):
        return None
    return row.get("reported_on") or row.get("effective_on") or row.get("delivery_date")


def linked_ids(store, req):
    """Source IDs reachable from the case: its scopes, their deliveries and reports, limits,
    A/B rows, segments, ads, plus peer deliveries named in the question."""
    import re
    ids = {req["case_id"]}
    scopes = [s["scope_id"] for s in store.case_scopes(req["case_id"])]
    dids = [d["delivery_id"] for d in store.case_deliveries(req["case_id"])]
    dids += re.findall(r"\b(delivery_\d+)\b", req["question"])
    # peer creatives the question names by brand (e.g. "Meesho's first-order ad")
    q = req["question"].lower()
    peer_ads = {a for a, ad in store.ads.items() if ad.get("brand") and ad.get("ad_source") != "campaign"
                and re.search(r"\b" + re.escape(ad["brand"].lower()) + r"\b", q)}
    ids |= peer_ads
    dids += [d["delivery_id"] for d in store.deliveries.values() if d["ad_id"] in peer_ads]
    for sc in scopes:
        ids.add(sc)
        ids |= {r["limit_id"] for r in store.limits_by_scope.get(sc, [])}
    for did in dids:
        if did not in store.deliveries:
            continue
        d = store.deliveries[did]
        ids |= {did, d["ad_id"], d["scope_id"]}
        ids |= {r["report_id"] for r in store.outcomes_by_delivery.get(did, [])}
        ids |= {r["report_id"] for r in store.secondary_by_delivery.get(did, [])}
        for r in store.ab_by_delivery.get(did, []):
            ids |= {r["comparison_id"], r["arm_id"]}
        ids |= {r["segment_report_id"] for r in store.segments_by_delivery.get(did, [])}
    camp = req["campaign_id"]
    ids |= {a for a, ad in store.ads.items() if ad.get("campaign_id") == camp}
    return ids


# ------------------------------------------------------------ per-case evaluation
def pair_view(store, req, sc_id, ad_id):
    """Evaluator's own view of one ad/placement pair at the cutoff (independent of the agent)."""
    as_of = req["as_of"]
    dids = [d for d in store.deliveries_by_scope.get(sc_id, []) if d["ad_id"] == ad_id and d["delivery_date"] <= as_of]
    if not dids:
        return None
    spend, outs, num, den, ok = sum(d["spend_usd"] or 0 for d in dids), 0, 0, 0, True
    for d in dids:
        st, v = outcome_at(store, d["delivery_id"], req["success_event"], as_of)
        sst, n, dd = secondary_at(store, d["delivery_id"], req["secondary_metric"], as_of)
        if st != "confirmed" or sst != "confirmed":
            ok = False
            break
        outs += v; num += n; den += dd
    fundable = ok and outs > 0 and den > 0 and meets(100 * num / den, req["secondary_operator"], req["secondary_limit_pct"])
    return {"spend": spend, "outcomes": outs if ok else None, "fundable": fundable}


def primary_rank(req, v):
    """Lower is better; None when the evaluator cannot rank this objective from the tables alone."""
    if not v or not v["outcomes"] or not v["spend"]:
        return None
    if req["objective"] == "cost_per_outcome":
        return v["spend"] / v["outcomes"]
    if req["objective"] == "max_confirmed_outcomes":
        return -v["outcomes"] / v["spend"]
    if req["objective"] == "net_value" and req.get("outcome_value_usd"):
        return -(v["outcomes"] * (req["outcome_value_usd"] - (req.get("incentive_cost_usd") or 0)) - v["spend"]) / v["spend"]
    return None


def decision_checks(store, req, cols, allocs, unalloc):
    """Objective-level checks: allocation vs its own rationale, unexplained better alternatives, primary recompute."""
    import re
    hard, soft = [], []
    rat = cols.get("rationale", "")
    funded = {((a.get("scope") or {}).get("scope_id"), a.get("ad_variant_id")) for a in allocs}
    region = {s["scope_id"]: s.get("region") or "" for s in store.case_scopes(req["case_id"])}

    def declined(ad, sc):
        for m in re.finditer(rf"\b{re.escape(ad)} in {re.escape(region.get(sc, ''))}\b(?:[^.]|\.\d)*\bnot funded\b(?:[^.]|\.\d)*", rat):
            ids = set(re.findall(r"scope_\d+", m.group(0)))
            if not ids or sc in ids:      # a sentence naming another scope_id is about that scope
                return True
        return False
    for sc, ad in funded:
        if declined(ad, sc):
            hard.append(f"decision: {ad} in {sc} is funded but the rationale says it is not funded")
    # better-ranked fundable alternative that is neither funded nor explained
    views = {}
    for s in store.case_scopes(req["case_id"]):
        if s.get("eligible") != 1:
            continue
        for ad in sorted({d["ad_id"] for d in store.deliveries_by_scope.get(s["scope_id"], [])}):
            if (store.ads.get(ad) or {}).get("ad_source") == "campaign":
                views[(s["scope_id"], ad)] = pair_view(store, req, s["scope_id"], ad)
    worst_funded = max((primary_rank(req, views.get(k)) for k in funded if primary_rank(req, views.get(k)) is not None),
                       default=None)
    if worst_funded is not None:
        for (sc, ad), v in views.items():
            r = primary_rank(req, v)
            if (sc, ad) in funded or not v or not v["fundable"] or r is None:
                continue
            sc_row = store.scopes.get(sc) or {}
            # room left by funded pairs that rank at least as well (money on worse pairs could have gone here)
            room = (sc_row.get("max_spend_usd") if sc_row.get("max_spend_usd") is not None else float("inf")) - sum(
                float(a.get("allocation_usd") or 0) for a in allocs if (a.get("scope") or {}).get("scope_id") == sc
                and (primary_rank(req, views.get((sc, a.get("ad_variant_id")))) or float("-inf")) <= r)
            lim = limit_at(store, sc, ad, req["as_of"])
            if lim is not None:
                room = min(room, lim["max_spend_usd"] if lim["max_spend_usd"] is not None else room,
                           lim["remaining_capacity"] if lim.get("remaining_capacity") is not None else room)
            if room <= 1:
                continue                  # no room left for it in this placement: nothing to explain
            explained = re.search(rf"\b{re.escape(ad)}\b(?:[^.]|\.\d)*\b(not funded|not booked|is held|excluded|cannot|fails|not approved)", rat)
            if r < worst_funded - 0.01 * abs(worst_funded) and not explained:
                hard.append(f"decision: {ad} in {sc} ranks better on {req['objective']} than a funded pair "
                            f"but is neither funded nor explained")
    # primary metric recompute (cost per outcome from the row's own spend and outcomes, and from the tables)
    for m in cols.get("decision_metrics_json", []):
        pr, sc = m.get("primary") or {}, (m.get("scope") or {}).get("scope_id")
        v = views.get((sc, m.get("ad_variant_id")))
        if pr.get("name") == "cost_per_outcome" and pr.get("status") == "confirmed" and pr.get("value") is not None \
                and m.get("qualifying_outcomes") and m.get("spend_usd") is not None:
            if abs(pr["value"] - m["spend_usd"] / m["qualifying_outcomes"]) > 0.011:
                hard.append(f"metrics: {m['ad_variant_id']}/{sc} cost per outcome {pr['value']} != spend/outcomes")
            if v and v["outcomes"] is not None and m["qualifying_outcomes"] != v["outcomes"] and \
                    abs(pr["value"] - v["spend"] / v["outcomes"]) > 0.011:
                soft.append(f"metrics: {m['ad_variant_id']}/{sc} outcomes {m['qualifying_outcomes']} vs tables {v['outcomes']}")
    if unalloc and unalloc > 1:
        for a in allocs:   # budget left while a funded placement still has room under its own caps
            sc, ad, amt = (a.get("scope") or {}).get("scope_id"), a.get("ad_variant_id"), float(a.get("allocation_usd") or 0)
            sc_row = store.scopes.get(sc) or {}
            room = (sc_row.get("max_spend_usd") if sc_row.get("max_spend_usd") is not None else float("inf")) - sum(
                float(b.get("allocation_usd") or 0) for b in allocs if (b.get("scope") or {}).get("scope_id") == sc)
            lim = limit_at(store, sc, ad, req["as_of"])
            if lim is not None and lim["max_spend_usd"] is not None:
                room = min(room, lim["max_spend_usd"] - amt)
            if room > 1 and not re.search(r"block|booking|reservation|option|shared|combined|at most|cap", req["question"], re.I):
                soft.append(f"decision: ${unalloc} unallocated while {ad} in {sc} has ${round(min(room, unalloc), 2)} of room")
    return hard, soft


def evaluate_row(store, req, row, trace_dir: Path | None):
    hard, soft, passed = [], [], []
    as_of = req["as_of"]
    cols = {}
    for c in HEADER:
        if c.endswith("_json"):
            try:
                v = json.loads(row[c])
                assert isinstance(v, list) and all(isinstance(x, dict) for x in v)
                cols[c] = v
            except Exception as e:  # noqa: BLE001
                hard.append(f"schema: {c} is not a JSON list of objects ({e.__class__.__name__})")
                cols[c] = []
    allocs = cols["allocations_json"]
    for a in allocs:
        if not (a.get("ad_variant_id") and isinstance(a.get("scope"), dict) and a["scope"].get("scope_id")
                and isinstance(a.get("allocation_usd"), (int, float))):
            hard.append(f"schema: allocation missing ad_variant_id/scope.scope_id/allocation_usd: {a}")
    if not hard:
        passed.append("schema")
    # reconcile
    try:
        unalloc = float(row["unallocated_budget_usd"])
    except ValueError:
        unalloc = None
        hard.append("reconcile: unallocated_budget_usd is not a number")
    total = sum(float(a.get("allocation_usd") or 0) for a in allocs)
    if unalloc is not None:
        if abs(total + unalloc - float(req["budget_usd"])) > EPS:
            hard.append(f"reconcile: allocated {total} + unallocated {unalloc} != budget {req['budget_usd']}")
        elif unalloc < -EPS or any(float(a.get("allocation_usd") or 0) <= 0 for a in allocs):
            hard.append("reconcile: negative or zero amount")
        else:
            passed.append("reconcile")
    # eligibility, caps, evidence
    scope_tot, ok_alloc = Counter(), True
    for a in allocs:
        ad_id, sc_id, amt = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), float(a.get("allocation_usd") or 0)
        sc = store.scopes.get(sc_id)
        ad = store.ads.get(ad_id)
        if not sc or sc.get("case_id") != req["case_id"]:
            hard.append(f"eligibility: {sc_id} is not a scope of this case"); ok_alloc = False; continue
        if sc.get("eligible") != 1:
            hard.append(f"eligibility: {sc_id} is not eligible"); ok_alloc = False
        if not ad or ad.get("campaign_id") != req["campaign_id"]:
            hard.append(f"eligibility: {ad_id} is not an ad of {req['campaign_id']}"); ok_alloc = False
        scope_tot[sc_id] += amt
        lim = limit_at(store, sc_id, ad_id, as_of)
        if lim is not None and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + EPS:
            hard.append(f"caps: {ad_id} in {sc_id} gets ${amt} above {lim['limit_id']} ${lim['max_spend_usd']}"); ok_alloc = False
        if lim is not None and lim.get("remaining_capacity") == 0:
            hard.append(f"caps: {lim['limit_id']} shows no remaining capacity for {ad_id}"); ok_alloc = False
        dids = [d["delivery_id"] for d in store.deliveries_by_scope.get(sc_id, [])
                if d["ad_id"] == ad_id and d["delivery_date"] <= as_of]
        outs, num, den, o_ok, s_ok = 0, 0, 0, bool(dids), bool(dids)
        for did in dids:
            st, v = outcome_at(store, did, req["success_event"], as_of)
            if st == "confirmed":
                outs += v
            else:
                o_ok = False
            st2, n, dd = secondary_at(store, did, req["secondary_metric"], as_of)
            if st2 == "confirmed" and dd:
                num += n; den += dd
            else:
                s_ok = False
        if not s_ok and len(dids) == 1:
            bound = question_worst_case(req, store, dids[0])
            if bound is not None:
                num, den, s_ok = bound, question_bound_den(req), True
        if not o_ok or outs <= 0:
            hard.append(f"evidence: {ad_id} in {sc_id} has no confirmed positive outcomes at {as_of}"); ok_alloc = False
        if not s_ok or not den:
            hard.append(f"evidence: {req['secondary_metric']} for {ad_id} in {sc_id} is not confirmed at {as_of}"); ok_alloc = False
        elif not meets(num / den * 100, req["secondary_operator"], req["secondary_limit_pct"]):
            hard.append(f"evidence: {ad_id} in {sc_id} {req['secondary_metric']} {num}/{den} fails "
                        f"{req['secondary_operator']} {req['secondary_limit_pct']}%"); ok_alloc = False
    for sc_id, amt in scope_tot.items():
        cap = store.scopes[sc_id].get("max_spend_usd")
        if cap is not None and amt > cap + EPS:
            hard.append(f"caps: {sc_id} total ${amt} exceeds scope cap ${cap}"); ok_alloc = False
    if ok_alloc:
        passed.append("eligibility+caps+evidence")
    # provenance
    linked = linked_ids(store, req)
    bad_prov = False
    refs = cols["evidence_refs_json"]
    if not refs:
        hard.append("provenance: no evidence refs"); bad_prov = True
    for e in refs:
        sid = e.get("source_id")
        if not sid or not (e.get("detail") or "").strip():
            hard.append(f"provenance: ref without source_id/detail: {e}"); bad_prov = True; continue
        if sid != req["case_id"] and sid not in store.source_index:
            hard.append(f"provenance: {sid} does not exist"); bad_prov = True; continue
        if sid not in linked:
            soft.append(f"provenance: {sid} is not linked to this case"); bad_prov = True
        d = source_date(store, sid)
        if d and d > as_of:
            hard.append(f"provenance: {sid} is dated {d}, after the {as_of} cutoff"); bad_prov = True
    cited = {e.get("source_id") for e in refs}
    for a in allocs:
        if a.get("ad_variant_id") not in cited and (a.get("scope") or {}).get("scope_id") not in cited:
            soft.append(f"provenance: funded {a.get('ad_variant_id')} has no supporting citation")
    if not bad_prov:
        passed.append("provenance")
    # metrics recompute
    bad_m = False
    for m in cols["decision_metrics_json"]:
        ad_id, sc_id = m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id") if isinstance(m.get("scope"), dict) else m.get("scope_id")
        if not ad_id or not sc_id:
            continue
        dids = [d for d in store.deliveries_by_scope.get(sc_id, []) if d["ad_id"] == ad_id and d["delivery_date"] <= as_of]
        spend = round(sum(d["spend_usd"] or 0 for d in dids), 2)
        if m.get("spend_usd") is not None and abs(float(m["spend_usd"]) - spend) > EPS:
            soft.append(f"metrics: {ad_id}/{sc_id} spend {m['spend_usd']} vs recomputed {spend}"); bad_m = True
        sec = m.get("secondary") or {}
        if sec.get("status") == "confirmed" and sec.get("denominator"):
            v = sec["numerator"] / sec["denominator"] * 100
            if sec.get("value") is not None and abs(float(sec["value"]) - round(v, 2)) > EPS:
                soft.append(f"metrics: {ad_id}/{sc_id} secondary {sec['value']} vs {round(v, 2)}"); bad_m = True
            if sec.get("meets_limit") is not None and bool(sec["meets_limit"]) != meets(v, req["secondary_operator"], req["secondary_limit_pct"]):
                hard.append(f"metrics: {ad_id}/{sc_id} meets_limit flag disagrees with the rate"); bad_m = True
    if not bad_m:
        passed.append("metrics")
    # narrative
    rat = (row.get("rationale") or "").strip()
    if not rat:
        soft.append("narrative: empty rationale")
    else:
        def named(a):
            sc = store.scopes.get((a.get("scope") or {}).get("scope_id")) or {}
            return a.get("ad_variant_id") in rat or (sc.get("region") and sc["region"] in rat)
        missing = [a["ad_variant_id"] for a in allocs if a.get("ad_variant_id") and not named(a)]
        if missing:
            soft.append(f"narrative: rationale does not name funded {', '.join(missing)}")
        else:
            passed.append("narrative")
    # decision: objective ranking, rationale consistency, primary metric
    cols["rationale"] = row.get("rationale") or ""
    dh, ds = decision_checks(store, req, cols, allocs, unalloc)
    hard += dh; soft += ds
    if not dh and not ds:
        passed.append("decision")
    # reasoning: comparisons and creative claims
    import re
    q = req["question"]
    bad_r = False
    comps = cols["comparisons_json"]
    for cmp in comps:
        if cmp.get("status") == "analyzed":
            cid = cmp.get("comparison_id")
            rows_ab = store.ab_by_comparison.get(cid, [])
            if not rows_ab or cid not in linked:
                hard.append(f"reasoning: analyzed comparison {cid} is not a recorded test for this case"); bad_r = True
            elif any(r["reported_on"] > as_of for r in rows_ab):
                hard.append(f"reasoning: {cid} is reported after the cutoff"); bad_r = True
            elif set(cmp.get("arms") or []) - {r["arm_id"] for r in rows_ab}:
                hard.append(f"reasoning: {cid} lists arms that are not in the test"); bad_r = True
        for k in ("arms", "varied", "held_fixed"):
            if not isinstance(cmp.get(k), list):
                soft.append(f"reasoning: comparison is missing list field {k}"); bad_r = True
    proposed = [c for c in comps if c.get("status") == "proposed"]
    priced = re.search(r"of media (?:for each|per) arm|setup fee|price the|signed (?:test|slot|placement) (?:inventory|quote)|slot quotes", q, re.I)
    dated = re.search(r"(?:report|settle)[^.]* by \w+ \d{1,2}|result deadline|review is on|by the \w+ \d{1,2} readout|settled result by", q, re.I)
    if priced and proposed and not all("estimated_cost_usd" in c and "fits_budget" in c for c in proposed):
        soft.append("reasoning: the request prices the test but the proposed design has no cost/fit fields"); bad_r = True
    if dated and proposed and not any("fits_deadline" in c for c in proposed):
        soft.append("reasoning: the request dates the test result but fits_deadline is missing"); bad_r = True
    for c in proposed:
        if "estimated_cost_usd" in c and "available_for_test_usd" in c and "fits_budget" in c:
            if bool(c["fits_budget"]) != (c["estimated_cost_usd"] <= c["available_for_test_usd"] + EPS):
                hard.append("reasoning: fits_budget disagrees with the cost and available budget"); bad_r = True
            if unalloc is not None and abs(c["available_for_test_usd"] - unalloc) > EPS:
                soft.append("reasoning: available_for_test_usd differs from the budget left after rollout"); bad_r = True
    for r in cols["creative_recommendations_json"]:
        src = r.get("source_id")
        if r.get("reference") and src and src not in cited:
            soft.append(f"reasoning: creative reference source {src} is not cited in evidence_refs"); bad_r = True
        if src and src != req["case_id"] and src not in store.source_index:
            hard.append(f"reasoning: creative recommendation cites unknown source {src}"); bad_r = True
    if not bad_r:
        passed.append("reasoning")
    # trace: the agent's own steps behind this decision
    steps = []
    if trace_dir is not None:
        tp = trace_dir / f"{req['case_id']}.json"
        if tp.exists():
            passed.append("trace")
            tr = json.loads(tp.read_text(encoding="utf-8"))
            funded_keys = {((a.get("scope") or {}).get("scope_id"), a.get("ad_variant_id")) for a in allocs}
            for st in tr["steps"]:
                res = st.get("result")
                if st["tool"] in ("parse_request", "allocate", "booking_options", "comparisons"):
                    steps.append(f"{st['step']}:{st['tool']}")
                elif st["tool"] == "candidate" and isinstance(res, dict) and (res.get("scope_id"), res.get("ad_id")) in funded_keys:
                    steps.append(f"{st['step']}:candidate {res.get('ad_id')}/{res.get('scope_id')}")
        else:
            soft.append("trace: no agent trace file")
    verdict = "FAIL" if hard else ("WARN" if soft else "PASS")
    return {"case_id": req["case_id"], "verdict": verdict, "passed": passed, "hard": hard, "soft": soft, "steps": steps,
            "funded": [(a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), a.get("allocation_usd")) for a in allocs],
            "unallocated": row.get("unallocated_budget_usd")}


def evaluate(csv_path: Path, trace_dir: Path | None, split="scored", dataset=None):
    store = Store.load(dataset) if dataset else Store.load()
    text = csv_path.read_bytes()
    file_issues = []
    if b"\r\n" in text:
        file_issues.append("file uses CRLF line endings")
    rows = list(csv.DictReader(text.decode("utf-8").splitlines()))
    with open(csv_path, encoding="utf-8", newline="") as f:
        header = next(csv.reader(f))
    if header != HEADER:
        file_issues.append(f"header mismatch: {header}")
    ids = store.scored_ids if split == "scored" else store.sample_ids
    seen = Counter(r["case_id"] for r in rows)
    missing = [c for c in ids if seen[c] == 0]
    dup = [c for c, n in seen.items() if n > 1]
    extra = [c for c in seen if c not in set(ids)]
    if missing or dup or extra:
        file_issues.append(f"coverage: missing={missing[:5]} dup={dup[:5]} extra={extra[:5]}")
    byid = {r["case_id"]: r for r in rows}
    results = [evaluate_row(store, store.requests[c], byid[c], trace_dir) for c in ids if c in byid]
    return file_issues, results


def write_report(file_issues, results, out_md: Path, out_json: Path, csv_path: Path):
    cnt = Counter(r["verdict"] for r in results)
    lines = ["# Evaluation report", "",
             f"Evaluated `{csv_path.name}` with the deterministic evaluator (`code/evaluation/main.py`).", "",
             "The evaluator re-derives every checked fact from the SQLite evidence with its own as-of, eligibility, "
             "cap and metric logic. It does not import the agent's planner, engine or allocation code. It does reuse "
             "the agent's table loader and its filter for non-authoritative outcome definitions, so a defect in those "
             "two would affect both sides. "
             "Hard checks: schema, coverage, budget reconciliation, eligibility, caps, confirmed outcome and secondary "
             "evidence for funded pairs (or a question-stated worst case that meets the limit), citation existence and "
             "cutoff, analyzed comparisons that are recorded, visible and use the test's own arms, and test-budget "
             "arithmetic. Decision checks: cost per outcome recomputed from the row's own spend and outcomes, no "
             "allocation that contradicts the row's own rationale, and no better-ranked fundable pair with room left "
             "unfunded without a stated reason. Reasoning checks: cost/fit fields when the request prices a test, "
             "fits_deadline when it dates the result, creative references backed by cited sources. Each verdict lists "
             "the agent trace steps (code/traces/<case_id>.json) behind the decision. Soft checks: metric "
             "recomputation, citation linkage, rationale naming funded ads, trace presence, unused room under caps. "
             "Known limits: the evaluator cannot judge image or video content, and it does not grade the quality of "
             "creative recommendations or prose.", "",
             f"**File checks:** {'none failed' if not file_issues else '; '.join(file_issues)}", "",
             f"**Verdicts:** {len(results)} cases. PASS {cnt.get('PASS', 0)}, WARN {cnt.get('WARN', 0)}, FAIL {cnt.get('FAIL', 0)}.", "",
             "| case_id | verdict | funded (ad, scope, $) | unallocated | checks passed | trace steps | issues |",
             "|---|---|---|---|---|---|---|"]
    for r in results:
        funded = "; ".join(f"{a} {s} ${v}" for a, s, v in r["funded"]) or "none"
        issues = "; ".join(r["hard"] + r["soft"]).replace("|", "/") or "all checks passed"
        lines.append(f"| {r['case_id']} | {r['verdict']} | {funded} | {r['unallocated']} | {', '.join(r['passed'])} | "
                     f"{'; '.join(r['steps']) or 'n/a'} | {issues} |")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    out_json.write_text(json.dumps({"file_issues": file_issues, "results": results}, indent=1), encoding="utf-8", newline="\n")
    return cnt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default=str(REPO_ROOT / "output.csv"))
    ap.add_argument("--traces", default=str(CODE_DIR / "traces"))
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET))
    ap.add_argument("--split", default="scored", choices=["scored", "sample"])
    ap.add_argument("--out", default=str(CODE_DIR / "evaluation" / "evaluation.md"))
    a = ap.parse_args()
    csv_path = Path(a.csv)
    issues, results = evaluate(csv_path, Path(a.traces) if a.traces else None, a.split, a.dataset)
    out_md = Path(a.out)
    cnt = write_report(issues, results, out_md, out_md.with_suffix(".json"), csv_path)
    print(f"file issues: {issues or 'none'}")
    print(f"verdicts: {len(results)}  " + "  ".join(f"{k}={v}" for k, v in sorted(cnt.items())))
    hard = Counter(h.split(":")[0] for r in results for h in r["hard"])
    soft = Counter(h.split(":")[0] for r in results for h in r["soft"])
    print("hard issue kinds:", dict(hard)); print("soft issue kinds:", dict(soft))


if __name__ == "__main__":
    main()
