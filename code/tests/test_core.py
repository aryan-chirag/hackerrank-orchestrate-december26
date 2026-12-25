"""Phase-1 core tests: as-of resolution, metrics, allocation modes, creative rules,
sample regression and output contract."""
from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import metrics as M  # noqa: E402
from agent.data import Store  # noqa: E402
from agent.engine import build_candidates  # noqa: E402
from agent.evidence import resolve_limit, resolve_outcome, resolve_secondary  # noqa: E402
from agent.output import HEADER, to_csv_row, write_csv  # noqa: E402
from agent.parse_request import parse  # noqa: E402
from agent.planner import plan_case  # noqa: E402


@pytest.fixture(scope="session")
def store():
    return Store.load()


def alloc(row):
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in row["allocations_json"])


# ---------------------------------------------------------------- as-of rules
def test_pending_secondary_ignores_later_report(store):
    # case_01: Seattle text uninstall report settles 06-08, after the 06-05 cutoff
    r = resolve_secondary(store, "delivery_04", "seven_day_uninstall_rate", "2026-06-05")
    assert r.status == "pending" and r.report_id == "secondary-report_04"
    assert "secondary-report_05" in r.invisible


def test_limit_supersession_and_future_window(store):
    # case_82: $84 provisional superseded by $72; $125 next window not in force
    lim = resolve_limit(store, "scope_1381", "ad_135", "2026-10-06")
    assert lim["row"]["limit_id"] == "ad-limit_490" and lim["row"]["max_spend_usd"] == 72
    assert "ad-limit_492" in [l["limit_id"] for l in lim["future"]]


def test_operational_export_ignored_signed_reconciliation_used(store):
    # case_164: signed 7-day reconciliation (23) beats the newer operational export (27)
    r = resolve_outcome(store, "delivery_923", "confirmed_eligible_kit_request", "2026-01-29")
    assert r.value == 23 and r.report_id == "outcome-report_1879"
    assert "outcome-report_5212" in r.ignored and "outcome-report_1882" in r.invisible


# ---------------------------------------------------------------- metrics
def test_metric_helpers():
    assert M.r2(M.cost_per_outcome(72, 12)) == 6
    assert M.r2(M.rate_pct(1, 30)) == 3.33
    assert M.meets(80.0, ">=", 80) is True and M.meets(10.0, "<=", 10) is True
    assert M.net_value(19, 26, 58) == 436
    assert M.projected_outcomes(150, 1453.08, 108) == 11
    assert M.max_tolerable_failures(24, "<=", 6) == 1


# ---------------------------------------------------------------- allocation modes
def test_greedy_caps_case_01(store):
    row, _ = plan_case(store, "case_01")
    assert alloc(row) == [("ad_12", "scope_110", 55), ("ad_13", "scope_29", 110)]
    assert row["unallocated_budget_usd"] == 15


def test_shared_cap_case_82(store):
    row, _ = plan_case(store, "case_82")
    assert alloc(row) == [("ad_135", "scope_1381", 72), ("ad_136", "scope_1382", 38)]
    assert row["unallocated_budget_usd"] == 15


def test_fixed_block_case_54(store):
    row, _ = plan_case(store, "case_54")
    assert alloc(row) == [("ad_41", "scope_336", 150)] and row["unallocated_budget_usd"] == 10


def test_reservation_net_value_case_59(store):
    row, _ = plan_case(store, "case_59")
    assert alloc(row) == [("ad_101", "scope_340", 135)]


# ---------------------------------------------------------------- creative rules
PLACEMENT_WINNERS = {
    "case_61": "ad_64", "case_64": "ad_132", "case_132": "ad_09", "case_157": "ad_98", "case_171": "ad_68",
    "case_242": "ad_97", "case_257": "ad_63", "case_267": "ad_47", "case_276": "ad_46", "case_304": "ad_124",
    "case_326": "ad_61", "case_407": "ad_51", "case_451": "ad_50", "case_452": "ad_72", "case_516": "ad_11",
    "case_572": "ad_131", "case_581": "ad_67", "case_595": "ad_71", "case_599": "ad_58", "case_610": "ad_123",
}


@pytest.mark.parametrize("case_id,winner", sorted(PLACEMENT_WINNERS.items()))
def test_placement_requirement_winner(store, case_id, winner):
    req = store.requests[case_id]
    cands = build_candidates(store, req, parse(req))
    blocked = {c.ad_id for c in cands if any(code == "creative_not_approved" for code, _ in c.exclusions)}
    live = {c.ad_id for c in cands if c.scope.get("eligible") == 1 and c.ad_source == "campaign"}
    assert winner in live and winner not in blocked
    assert live - {winner} <= blocked


# ---------------------------------------------------------------- sample regression
def test_sample_allocations_match_gold(store):
    from evaluation.samples import compare, load_gold  # noqa
    gold = load_gold(store)
    res = [compare(store, cid, gold[cid]) for cid in store.sample_ids]
    bad = [r["case_id"] for r in res if not (r["alloc_match"] and r["unalloc_match"])]
    assert not bad, f"allocation mismatches vs worked samples: {bad}"
    assert all(not r["metric_diffs"] for r in res)


# ---------------------------------------------------------------- output contract
def test_output_contract(store, tmp_path):
    rows = [plan_case(store, c)[0] for c in store.scored_ids[:40]]
    p = tmp_path / "o.csv"
    write_csv(rows, p)
    raw = p.read_bytes()
    assert b"\r" not in raw
    text = raw.decode("utf-8")
    assert text.splitlines()[0] == ",".join(HEADER)
    parsed = list(csv.DictReader(io.StringIO(text)))
    assert len(parsed) == 40
    for r in parsed:
        for c in HEADER:
            if c.endswith("_json"):
                v = json.loads(r[c])
                assert isinstance(v, list) and all(isinstance(x, dict) for x in v)
                assert "\n" not in r[c]
        req = store.requests[r["case_id"]]
        total = sum(a["allocation_usd"] for a in json.loads(r["allocations_json"]))
        assert abs(total + float(r["unallocated_budget_usd"]) - float(req["budget_usd"])) < 0.01


# ---------------------------------------------------------------- Phase 2 T1 fixes
def test_worst_case_bound_funds_when_worst_case_passes(store):
    # case_642: 0 misroutes among 98 adjudicated, 2 unresolved, denominator 100 -> worst case 2% <= 2%
    row, _ = plan_case(store, "case_642")
    assert alloc(row) == [("ad_191", "scope_1462", 140)]
    m = next(x for x in row["decision_metrics_json"] if x["ad_variant_id"] == "ad_191")
    assert m["secondary"]["worst_case_value"] == 2 and m["secondary"]["best_case_value"] == 0
    assert m["secondary"]["meets_limit"] is True and m["secondary"]["status"] == "pending"
    assert m["secondary"]["value"] is None   # pending rate: value null, bounds in their own fields


def test_worst_case_bound_holds_when_worst_case_fails(store):
    # case_643 (pair): 1 recorded misroute -> worst case 3% > 2%, keep the settled ad_107
    row, _ = plan_case(store, "case_643")
    assert alloc(row) == [("ad_107", "scope_1464", 140)]


def test_single_numbered_image_is_not_a_gallery(store):
    from agent.creative import media_kind
    assert media_kind(store.ads["ad_34"]) == "image"      # one '...-03.jpg' path
    assert media_kind(store.ads["ad_33"]) == "gallery"    # several newline-separated paths
    row, _ = plan_case(store, "case_188")
    assert alloc(row) == [("ad_34", "scope_1156", 118)] and row["unallocated_budget_usd"] == 32


# ---------------------------------------------------------------- audit: creative sign-off rules
def test_body_copy_language_rule(store):
    from agent import creative as CR
    req = "The current Hyderabad inventory requires the offer explanation in Telugu body copy."
    assert CR.check_signoff(req, store.ads["ad_216"])["fails"]          # English copy
    assert not CR.check_signoff(req, store.ads["ad_217"])["fails"]      # Telugu copy
    row, _ = plan_case(store, "case_455")
    assert alloc(row) == [("ad_217", "scope_1301", 120)]


def test_played_length_must_fit_slot(store):
    # ad_193 played 0-10.0s, ad_192 0-3.9s; the slot is at most 4 seconds
    row, _ = plan_case(store, "case_249")
    assert alloc(row) == [("ad_192", "scope_792", 130)]
    assert "played portion 10" in row["rationale"]


def test_recorded_visual_review_applied_both_ways(store):
    # same video, different played windows: case_71 needs the training footage, case_192 the side-on clip view
    row71, _ = plan_case(store, "case_71")
    row192, _ = plan_case(store, "case_192")
    assert alloc(row71) == [("ad_200", "scope_1094", 150)] and "0.4-4.4s" in row71["rationale"]
    assert alloc(row192) == [("ad_201", "scope_1161", 150)]


def test_hold_when_only_settled_ad_fails_signoff(store):
    row, _ = plan_case(store, "case_513")
    assert alloc(row) == [] and row["unallocated_budget_usd"] == 135


def test_peer_idea_cites_the_peer_creative(store):
    # "Suggest one idea from the peer creative": the idea comes from the named peer (ad_95), not the client's own copy,
    # and the proposed test keeps varying the media it was built for
    row, tr = plan_case(store, "case_68")
    (rec,) = row["creative_recommendations_json"]
    assert rec["ad_variant_id"] == "ad_92" and rec["source_id"] == "ad_95" and rec["element"] == "still image"
    assert "40% off" in rec["reference"] and "not the 40% discount" in rec["reason"]
    assert any(e["source_id"] == "ad_95" for e in row["evidence_refs_json"])
    assert row["comparisons_json"][0]["varied"] == ["still image"]
    # the reference extract is the client's own ad: the idea comes from the Gong cha creative named in the request
    row, _ = plan_case(store, "case_190")
    assert row["creative_recommendations_json"][0]["source_id"] == "ad_105"


def test_new_still_image_brief(store):
    # "needs a brief for one new still-image ad": scene, headline and CTA, with no base ad
    row, _ = plan_case(store, "case_275")
    (rec,) = row["creative_recommendations_json"]
    assert rec["ad_variant_id"] is None and rec["source_id"] == "ad_78"
    assert all(k in rec["proposed_change"] for k in ("Scene:", "Headline:", "Call to action:"))
    assert row["comparisons_json"] == []


def test_test_element_matches_media_format(store):
    # a proposed test never varies a still image on a video ad, or a video opening on an image or text ad
    for cid in store.scored_ids:
        row, _ = plan_case(store, cid)
        items = [(c["arms"][0].split()[1], c["varied"][0]) for c in row["comparisons_json"] if c["status"] == "proposed"
                 and c["varied"] and c["varied"][0] in ("still image", "video opening") and c["arms"][0].startswith("A: ad_")]
        items += [(r["ad_variant_id"], r["element"]) for r in row["creative_recommendations_json"]
                  if r.get("ad_variant_id") and r["element"] in ("still image", "video opening")]
        for ad, el in items:
            media = (store.ads[ad].get("media_path") or "").lower()
            assert (el == "video opening") == media.endswith(".mp4"), (cid, ad, el)


def test_leftover_budget_says_what_would_change(store):
    for cid in store.scored_ids:
        row, _ = plan_case(store, cid)
        if row["unallocated_budget_usd"] > 0:
            assert "stays unallocated because" in row["rationale"] and "It could be spent if" in row["rationale"], cid
            assert "caps or evidence do not support more spend" not in row["rationale"], cid


def test_conditional_follow_up_test_is_answered(store):
    for cid in store.scored_ids:
        if "settled count of zero" not in store.requests[cid]["question"]:
            continue
        row, _ = plan_case(store, cid)
        proposed = any(c["status"] == "proposed" for c in row["comparisons_json"])
        assert "follow-up creative test" in row["rationale"], cid
        assert proposed == ("follow-up creative test is proposed" in row["rationale"]), cid


def test_contaminated_comparison_is_rerun_on_a_clean_roster(store):
    row, _ = plan_case(store, "case_596")
    (prop,) = [c for c in row["comparisons_json"] if c["status"] == "proposed"]
    assert "clean household roster" in prop["decision_rule"] and "already exposed" in prop["decision_rule"]
    assert prop["arms"] == ["A: ad_41 as currently served",
                            "B: ad_156 (the added opening line “See what happens to your group chats when you switch to the Fold8.”)"]
    (rec,) = row["creative_recommendations_json"]
    assert rec["source_id"] == "ab-test_596" and rec["element"] == "first line of the copy"
    row107, _ = plan_case(store, "case_107")
    assert "no rerun is needed" in row107["rationale"]


def test_artwork_cue_comes_from_the_signed_sign_off(store):
    row, _ = plan_case(store, "case_625")
    (rec,) = row["creative_recommendations_json"]
    assert rec["ad_variant_id"] == "ad_76" and rec["source_id"] == "ad-limit_695"
    assert rec["reference"] == "Renault Kangoo E-Tech Electric" and "artwork itself" in rec["reason"]


def test_language_comparison_checks_copy_and_audience_language(store):
    for cid, lang in (("case_640", "te-IN"), ("case_641", "te-IN")):
        row, _ = plan_case(store, cid)
        (done,) = [c for c in row["comparisons_json"] if c["status"] == "analyzed"]
        assert "from English (arm_01) to Telugu (arm_02)" in done["finding"] and f"({lang}," in done["finding"]


def test_case_588_honours_the_black_sku_handoff(store):
    # ad-limit_933 (in force) reserves the placement for the all-black shoe; the white SKU (ad_219) cannot be used
    row, _ = plan_case(store, "case_588")
    assert alloc(row) == [("ad_218", "scope_1353", 125)]
    assert "ad_219 in California is not funded: ad-limit_933 sign-off" in row["rationale"]


def test_explicit_creative_asks_get_grounded_edits(store):
    cases = [55, 109, 119, 124, 168, 172, 281, 571, 578, 78, 588, 93, 454, 241, 579, 305, 409, 388, 455]
    for n in cases:
        row, _ = plan_case(store, f"case_{n}")
        (rec,) = row["creative_recommendations_json"]
        assert not rec["proposed_change"].startswith("Make one variant of"), n
        assert rec["source_id"] in {e["source_id"] for e in row["evidence_refs_json"]}, n
        varied = [c["varied"][0] for c in row["comparisons_json"] if c["status"] == "proposed"]
        assert varied == [rec["element"]], n          # the edit is the element the proposed test varies
    row, _ = plan_case(store, "case_482")            # identical copy to the converting ad_101: left generic
    assert row["creative_recommendations_json"][0]["proposed_change"].startswith("Make one variant of")


# ---------------------------------------------------------------- compliance-audit fixes
def test_settled_metric_without_a_usable_value_is_unavailable(store):
    # case_55: a confirmed zero count gives a zero-denominator cost per outcome -> "unavailable", count stays 0
    row, _ = plan_case(store, "case_55")
    zero = [m for m in row["decision_metrics_json"] if m["qualifying_outcomes"] == 0]
    assert zero and all(m["primary"]["status"] == "unavailable" and m["primary"]["value"] is None for m in zero)
    for case in ("case_55", "case_59", "case_642"):
        r, _ = plan_case(store, case)
        for m in r["decision_metrics_json"]:
            for side in ("primary", "secondary"):
                assert not (m[side]["status"] == "confirmed" and m[side]["value"] is None)
                assert not (m[side]["status"] == "pending" and m[side]["value"] is not None)


def test_draft_hypothesis_is_quoted_and_today_spend_answered(store):
    row, _ = plan_case(store, "case_100")
    prop = [c for c in row["comparisons_json"] if c["status"] == "proposed"][0]
    h = "could an isolated first-flavor shot improve qualified orders?"
    assert prop["hypothesis"] == h and h in prop["decision_rule"] and "changed" not in prop["arms"][1]
    assert h in row["creative_recommendations_json"][0]["proposed_change"]
    assert "should not change today's spend" in row["rationale"] and "reported by that cutoff" in row["rationale"]
    assert [(a, v) for a, _, v in alloc(row)] == [("ad_127", 95), ("ad_128", 65)]   # allocation unchanged


def test_clean_comparison_given_only_when_needed(store):
    row, _ = plan_case(store, "case_52")   # contaminated: supplemental QR batch with repeat panel shoppers
    prop = [c for c in row["comparisons_json"] if c["status"] == "proposed"]
    assert len(prop) == 1 and "assigned panel only" in prop[0]["decision_rule"] and "delivery_623" in prop[0]["decision_rule"]
    assert row["creative_recommendations_json"][0]["source_id"] == "ab-test_52"
    clean, _ = plan_case(store, "case_457")   # independent roster reconciliation: nothing to rerun
    assert not [c for c in clean["comparisons_json"] if c["status"] == "proposed"]
    assert "no new clean comparison is needed" in clean["rationale"]


def test_visual_cue_that_must_survive_a_refresh(store):
    row, _ = plan_case(store, "case_75")
    rec = row["creative_recommendations_json"][0]
    assert rec["ad_variant_id"] == "ad_54" and rec["source_id"] == "ad-limit_638"
    assert rec["reference"] == "See spend by team, project or key where available" and "refresh" in rec["proposed_change"]


# ---------------------------------------------------------------- second-variant tests
SECOND = {"case_82": "ad_136", "case_165": "ad_136", "case_143": "ad_114", "case_375": "ad_114", "case_207": "ad_132",
          "case_495": "ad_132", "case_221": "ad_140", "case_500": "ad_140", "case_264": "ad_25", "case_392": "ad_25",
          "case_332": "ad_47", "case_401": "ad_47", "case_333": "ad_71", "case_515": "ad_71", "case_383": "ad_86",
          "case_523": "ad_86", "case_386": "ad_108", "case_416": "ad_108"}


def test_second_variant_is_the_second_ad_under_the_shared_cap(store):
    for case, ad in SECOND.items():
        row, _ = plan_case(store, case)
        prop = [c for c in row["comparisons_json"] if c["status"] == "proposed"]
        assert len(prop) == 1, case
        p = prop[0]
        assert p["arms"][0].startswith(f"A: {ad} ") and p["arms"][1].startswith(f"B: {ad} "), case
        assert f"of {ad}." in p["decision_rule"], case
        rec = row["creative_recommendations_json"][0]
        assert rec["ad_variant_id"] == ad and rec["source_id"] == ad and ad in rec["proposed_change"], case
        assert f"The second variant under the shared cap is {ad}" in row["rationale"], case
        assert ad in {a["ad_variant_id"] for a in row["allocations_json"]}, case   # funded today


def test_second_variant_rule_needs_an_eligible_funded_campaign_ad():
    from types import SimpleNamespace as NS
    from agent.comparisons import second_variant_subject
    q = "How would you test the second variant later? The shared cap covers ad_1 and ad_2 together."
    cand = lambda ad, el=1, src="campaign": NS(ad_id=ad, ad_source=src, scope={"eligible": el})
    funded = [NS(ad_id="ad_1"), NS(ad_id="ad_2")]
    assert second_variant_subject(q, [cand("ad_1"), cand("ad_2")], funded)["applied"] is True
    assert second_variant_subject(q, [cand("ad_1"), cand("ad_2")], funded[:1])["applied"] is False   # not funded
    assert second_variant_subject(q, [cand("ad_1"), cand("ad_2", el=0)], funded)["applied"] is False  # ineligible
    assert second_variant_subject(q, [cand("ad_1"), cand("ad_2", src="peer")], funded)["applied"] is False
    assert second_variant_subject("Recommend a test. The shared cap covers ad_1 and ad_2.", [cand("ad_2")], funded) is None
    assert second_variant_subject("How would you test the second variant later?", [cand("ad_2")], funded) is None


def test_second_variant_rule_leaves_other_tests_alone(store):
    row, _ = plan_case(store, "case_100")   # draft question without a "second variant" ask: top funded ad stays
    prop = [c for c in row["comparisons_json"] if c["status"] == "proposed"][0]
    assert prop["arms"][0].startswith("A: ad_127 ") and "second variant" not in row["rationale"]


# ---------------------------------------------------------------- judge-audit fixes
def test_signed_crop_only_no_copy_or_cta_test(store):
    row, _ = plan_case(store, "case_638")   # "keep the copy and CTA unchanged. No other asset changes are approved."
    assert alloc(row) == [("ad_188", "scope_1453", 150)]
    assert not [c for c in row["comparisons_json"] if c["status"] == "proposed"]
    assert [c["status"] for c in row["comparisons_json"]] == ["analyzed"]
    rec = row["creative_recommendations_json"]
    assert len(rec) == 1 and rec[0]["element"] == "still image" and "top 76%" in rec[0]["proposed_change"]
    assert "CTA unchanged" in rec[0]["proposed_change"] and "no creative test is proposed" in row["rationale"]


def test_follow_up_placement_is_not_a_test_request(store):
    from agent.comparisons import wants_test
    assert not wants_test("Finance wants to reserve the Northeast Ramp follow-up before the review closes.")
    assert wants_test("Recommend a follow-up creative test for ad_75.")
    row, _ = plan_case(store, "case_103")
    assert row["comparisons_json"] == [] and row["creative_recommendations_json"] == []
    assert alloc(row) == [("ad_55", "scope_1115", 108)]   # funded under the signed "Request a demo" requirement


def test_booth_cut_change_varies_the_video(store):
    row, _ = plan_case(store, "case_426")
    p = [c for c in row["comparisons_json"] if c["status"] == "proposed"][0]
    assert p["varied"] == ["video opening"] and "copy" in p["held_fixed"] and "CTA" in p["held_fixed"]
    assert p["result_date"] == "2026-12-14" and p["fits_deadline"] is False and p["estimated_cost_usd"] == 46
    rec = row["creative_recommendations_json"][0]
    assert rec["element"] == "video opening" and "booth cut" in rec["proposed_change"]

