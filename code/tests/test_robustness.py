"""Evaluator mutation tests, engine perturbation tests and the 171 paired-case check."""
from __future__ import annotations

import copy
import json
import sys
from collections import defaultdict
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.data import Store  # noqa: E402
from agent.output import to_csv_row  # noqa: E402
from agent.planner import plan_case  # noqa: E402
from evaluation.main import evaluate_row  # noqa: E402


@pytest.fixture(scope="module")
def store():
    return Store.load()


def csv_row(row):
    return to_csv_row(row)


def verdict(store, case_id, row):
    return evaluate_row(store, store.requests[case_id], csv_row(row), None)


# ---------------------------------------------------------------- evaluator catches broken rows
def test_evaluator_passes_agent_row(store):
    row, _ = plan_case(store, "case_01")
    assert verdict(store, "case_01", row)["verdict"] == "PASS"


@pytest.mark.parametrize("mutation,expect", [
    ("over_cap", "caps"), ("ineligible_scope", "eligibility"), ("unreconciled", "reconcile"),
    ("late_citation", "provenance"), ("failing_secondary", "evidence"), ("fake_source", "provenance"),
])
def test_evaluator_flags_mutations(store, mutation, expect):
    row, _ = plan_case(store, "case_01")
    row = copy.deepcopy(row)
    a = row["allocations_json"]
    if mutation == "over_cap":
        a[0]["allocation_usd"] += 50; row["unallocated_budget_usd"] -= 50
    elif mutation == "ineligible_scope":
        a[0]["scope"]["scope_id"] = next(s for s, v in store.scopes.items() if v.get("case_id") == "case_01" and v.get("eligible") == 0) \
            if any(v.get("case_id") == "case_01" and v.get("eligible") == 0 for v in store.scopes.values()) else "scope_999999"
    elif mutation == "unreconciled":
        row["unallocated_budget_usd"] += 7
    elif mutation == "late_citation":
        row["evidence_refs_json"].append({"source_id": "secondary-report_05", "detail": "later uninstall report"})
    elif mutation == "failing_secondary":
        # fund Boston video ad_13/scope_110 (12% uninstalls fails the 10% limit) instead of ad_12
        a[0] = {"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": a[0]["allocation_usd"]}
    elif mutation == "fake_source":
        row["evidence_refs_json"].append({"source_id": "outcome-report_999999", "detail": "invented"})
    v = verdict(store, "case_01", row)
    assert v["verdict"] == "FAIL", v
    assert any(h.startswith(expect) for h in v["hard"]), v["hard"]


# ---------------------------------------------------------------- engine perturbations
def funded_pair(store, case_id):
    row, _ = plan_case(store, case_id)
    a = row["allocations_json"]
    return (a[0]["ad_variant_id"], a[0]["scope"]["scope_id"]) if a else None


PERTURB_CASES = ["case_01", "case_37", "case_41", "case_43", "case_46", "case_54", "case_59", "case_61", "case_76",
                 "case_82", "case_219", "case_349"]


@pytest.mark.parametrize("case_id", PERTURB_CASES)
def test_perturb_ineligible_scope_unfunds(store, case_id):
    pair = funded_pair(store, case_id)
    if pair is None:
        pytest.skip("nothing funded")
    sc = store.scopes[pair[1]]
    old = sc["eligible"]
    try:
        sc["eligible"] = 0
        row, _ = plan_case(store, case_id)
        assert all(a["scope"]["scope_id"] != pair[1] for a in row["allocations_json"])
    finally:
        sc["eligible"] = old


@pytest.mark.parametrize("case_id", PERTURB_CASES)
def test_perturb_zero_cap_unfunds(store, case_id):
    pair = funded_pair(store, case_id)
    if pair is None:
        pytest.skip("nothing funded")
    sc = store.scopes[pair[1]]
    old = sc["max_spend_usd"]
    try:
        sc["max_spend_usd"] = 0
        row, _ = plan_case(store, case_id)
        assert all(a["scope"]["scope_id"] != pair[1] for a in row["allocations_json"])
    finally:
        sc["max_spend_usd"] = old


@pytest.mark.parametrize("case_id", PERTURB_CASES)
def test_perturb_outcome_after_cutoff_unfunds(store, case_id):
    """Push every confirmed outcome report of the funded pair past as_of: the pair must lose funding."""
    pair = funded_pair(store, case_id)
    if pair is None:
        pytest.skip("nothing funded")
    req = store.requests[case_id]
    saved = []
    try:
        for d in store.deliveries_by_scope[pair[1]]:
            if d["ad_id"] != pair[0]:
                continue
            for r in store.outcomes_by_delivery.get(d["delivery_id"], []):
                saved.append((r, r["reported_on"]))
                r["reported_on"] = "2099-01-01"
        row, _ = plan_case(store, case_id)
        assert all((a["ad_variant_id"], a["scope"]["scope_id"]) != pair for a in row["allocations_json"])
        assert verdict(store, case_id, row)["verdict"] != "FAIL"
    finally:
        for r, v in saved:
            r["reported_on"] = v
    assert req["as_of"] < "2099-01-01"


@pytest.mark.parametrize("case_id", PERTURB_CASES)
def test_perturb_failing_secondary_unfunds(store, case_id):
    pair = funded_pair(store, case_id)
    if pair is None:
        pytest.skip("nothing funded")
    req = store.requests[case_id]
    saved = []
    try:
        for d in store.deliveries_by_scope[pair[1]]:
            if d["ad_id"] != pair[0]:
                continue
            for r in store.secondary_by_delivery.get(d["delivery_id"], []):
                if r["metric"] == req["secondary_metric"] and r["denominator"]:
                    saved.append((r, r["numerator"]))
                    r["numerator"] = r["denominator"] if req["secondary_operator"] == "<=" else 0
        row, _ = plan_case(store, case_id)
        assert all((a["ad_variant_id"], a["scope"]["scope_id"]) != pair for a in row["allocations_json"])
    finally:
        for r, v in saved:
            r["numerator"] = v


# ---------------------------------------------------------------- paired cases
def test_paired_cases_follow_evidence(store):
    """171 pairs share a question but differ in evidence. Every row must pass the evaluator's hard
    checks, and when the pair's decisions differ the set of fundable (ad, scope) candidates or their
    caps must differ too (the decision is a function of the evidence, not the question text)."""
    from agent.engine import build_candidates
    from agent.parse_request import parse
    groups = defaultdict(list)
    for c in store.scored_ids:
        groups[store.requests[c]["question"]].append(c)
    pairs = [g for g in groups.values() if len(g) >= 2]
    assert len(pairs) == 171
    differing, unexplained = 0, []
    for g in pairs:
        sig = {}
        for c in g:
            row, _ = plan_case(store, c)
            assert verdict(store, c, row)["verdict"] != "FAIL", c
            req = store.requests[c]
            cands = build_candidates(store, req, parse(req))
            fund = tuple(sorted((x.ad_id, x.scope_id, x.limit["max_spend_usd"] if x.limit else None,
                                 x.scope.get("max_spend_usd"), round(x.primary_value or 0, 4)) for x in cands if x.fundable))
            sig[c] = (json.dumps(row["allocations_json"], sort_keys=True), fund, req["budget_usd"])
        a, b = sig[g[0]], sig[g[1]]
        if a[0] != b[0]:
            differing += 1
            if a[1] == b[1] and a[2] == b[2]:
                unexplained.append(g)
    assert not unexplained, unexplained
    print(f"paired: {len(pairs)} pairs, {differing} with different allocations")


def test_evaluator_flags_wrong_fits_budget(store):
    row, _ = plan_case(store, "case_637")
    row = copy.deepcopy(row)
    prop = next(c for c in row["comparisons_json"] if c["status"] == "proposed")
    prop["fits_budget"] = True          # $50 test vs $30 left: must be false
    v = verdict(store, "case_637", row)
    assert v["verdict"] == "FAIL" and any(h.startswith("reasoning") for h in v["hard"])


def test_evaluator_flags_unrecorded_comparison(store):
    row, _ = plan_case(store, "case_01")
    row = copy.deepcopy(row)
    row["comparisons_json"][0]["comparison_id"] = "ab-test_999999"
    v = verdict(store, "case_01", row)
    assert v["verdict"] == "FAIL" and any(h.startswith("reasoning") for h in v["hard"])


# ---------------------------------------------------------------- audit: decision-level evaluator checks
def _mutated(store, cid, f):
    row, _ = plan_case(store, cid)
    row = copy.deepcopy(row)
    f(row)
    return verdict(store, cid, row)


def test_evaluator_flags_worse_ranked_swap(store):
    v = _mutated(store, "case_323", lambda r: r["allocations_json"][0].update(ad_variant_id="ad_01"))
    assert v["verdict"] == "FAIL" and any(h.startswith("decision") for h in v["hard"])


def test_evaluator_flags_allocation_contradicting_rationale(store):
    # funding the creative the rationale itself rejects (case_61) or the wrong-CTA ad (case_103)
    for cid, ad in (("case_61", "ad_63"), ("case_103", "ad_54")):
        v = _mutated(store, cid, lambda r, ad=ad: r["allocations_json"][0].update(ad_variant_id=ad))
        assert v["verdict"] == "FAIL" and any("rationale says it is not funded" in h for h in v["hard"])


def test_evaluator_recomputes_primary_metric(store):
    def lie(r):
        for m in r["decision_metrics_json"]:
            if m["ad_variant_id"] == "ad_05":
                m["primary"]["value"] = 1.0
    v = _mutated(store, "case_323", lie)
    assert v["verdict"] == "FAIL" and any(h.startswith("metrics") for h in v["hard"])


def test_evaluator_warns_on_unused_room(store):
    def half(r):
        a = r["allocations_json"][0]
        h = a["allocation_usd"] // 2
        a["allocation_usd"] -= h
        r["unallocated_budget_usd"] += h
    v = _mutated(store, "case_323", half)
    assert v["verdict"] != "PASS" and any("of room" in s for s in v["soft"])


def test_block_rationale_names_the_rejected_block(store):
    row, _ = plan_case(store, "case_54")
    assert "alternative $71 block for ad_42" in row["rationale"]
    assert verdict(store, "case_54", row)["verdict"] == "PASS"
