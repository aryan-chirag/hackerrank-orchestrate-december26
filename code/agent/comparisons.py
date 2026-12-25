"""A/B comparisons: analysis of completed tests visible at the cutoff, and deterministic
proposed-test designs (arms, varied, held fixed, cost vs. remaining budget, result date
vs. stated deadline, decision rule). Creative recommendations are templated here and
can be reworded later, but their numbers and source IDs never change."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import metrics as M
from .creative import (apply_approved_crop, apply_peer_ideas, apply_recorded_edits, apply_signoff_cue)
from .evidence import resolve_limit, resolve_outcome, resolve_secondary

MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}
ASSIGNMENT_PROBLEMS = [
    (r"automatic audience expansion|replenished", "audience expansion refilled one arm outside the random assignment"),
    (r"never used the [^.]*roster", "part of an arm never used the assignment roster"),
    (r"paced to the high-intent", "one arm was paced toward a higher-intent audience after assignment"),
    (r"not (?:randomi[sz]ed|random)|hand-picked|self-selected", "arms were not randomly assigned"),
    (r"different (?:dates|weeks|flight)", "arms ran on different dates"),
]


@dataclass
class CompResult:
    comparisons: list = field(default_factory=list)
    creative: list = field(default_factory=list)
    refs: list = field(default_factory=list)
    trace: dict = field(default_factory=dict)


# ------------------------------------------------------------------ helpers
def ms_ts(ms: int) -> str:
    s = ms / 1000
    mm, ss = int(s // 60), s - 60 * int(s // 60)
    return f"{mm:02d}:{int(ss):02d}" if abs(ss - round(ss)) < 1e-9 else f"{mm:02d}:{ss:04.1f}"


def parse_day(text: str, year: int) -> str | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m:
        return m.group(1)
    m = re.search(r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2})\b", text, re.I)
    if m:
        return date(year, MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()
    return None


def held_fixed_list(text: str) -> list[str]:
    m = re.search(r"Both arms shared ([^.]+)\.", text or "") or re.search(r"observed settings: ([^.]+)\.", text or "")
    if not m:
        return []
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1))
    return [p.strip() for p in parts if p.strip()]


def changed_text(rows: list[dict]) -> str | None:
    for r in rows:
        m = re.search(r"contains the change\.\s*([^.]+\.)", r.get("changed_element") or "")
        if m:
            return m.group(1).strip()
    for r in rows:
        m = re.search(r"\.\s*([A-Z][^.]*(?:Added|Replaced|Changed|Swapped|Removed)[^.]*\.)\s*$", r.get("changed_element") or "")
        if m:
            return m.group(1).strip()
    return None


def served_diff(a: dict, b: dict) -> list[str]:
    diff = []
    if (a.get("ad_copy") or "").strip() != (b.get("ad_copy") or "").strip():
        diff.append("copy")
    if (a.get("cta") or "").strip().lower() != (b.get("cta") or "").strip().lower():
        diff.append("CTA")
    if (a.get("media_path") or "") != (b.get("media_path") or ""):
        diff.append("media")
    return diff


# ------------------------------------------------------------------ completed tests
def analyze_completed(store, req, params, as_of) -> tuple[list, list, dict]:
    case_dids = {d["delivery_id"] for d in store.case_deliveries(req["case_id"])}
    comp_ids = sorted({r["comparison_id"] for did in case_dids for r in store.ab_by_delivery.get(did, [])})
    out, refs, tr = [], [], {}
    event, metric = req["success_event"], req["secondary_metric"]
    for cid in comp_ids:
        rows = store.ab_by_comparison[cid]
        if any(r["reported_on"] > as_of for r in rows):
            tr[cid] = "report not visible at cutoff"
            out.append({"status": "not_available", "comparison_id": cid, "arms": sorted({r["arm_id"] for r in rows}),
                        "varied": [], "held_fixed": [],
                        "finding": f"The {cid} report is dated after the {as_of} cutoff, so it cannot be used."})
            continue
        arms = {}
        for r in sorted(rows, key=lambda r: (r["arm_id"], r["delivery_id"])):
            arms.setdefault(r["arm_id"], []).append(r)
        problems = []
        for pat, msg in ASSIGNMENT_PROBLEMS:
            if any(re.search(pat, r["assignment_method"] or "", re.I) for r in rows):
                problems.append(msg)
        arm_stats = {}
        for arm, arows in arms.items():
            spend = outs = num = den = 0.0
            ok_o = ok_s = True
            ads, scopes, off_panel = set(), set(), []
            for r in arows:
                d = store.deliveries[r["delivery_id"]]
                sc = store.scopes[d["scope_id"]]
                ads.add(d["ad_id"]); scopes.add(d["scope_id"])
                if not (sc.get("case_id") == req["case_id"] and sc.get("eligible") == 1):
                    off_panel.append(d["delivery_id"])
                    continue
                spend += d["spend_usd"] or 0
                o = resolve_outcome(store, d["delivery_id"], event, as_of)
                s = resolve_secondary(store, d["delivery_id"], metric, as_of)
                if o.status == "confirmed":
                    outs += o.value
                else:
                    ok_o = False
                if s.status == "confirmed":
                    num += s.value; den += s.denominator
                else:
                    ok_s = False
            if off_panel:
                problems.append(f"{arm} includes {', '.join(off_panel)} outside the eligible test panel")
            arm_stats[arm] = {"ads": sorted(ads), "spend": spend, "outcomes": outs if ok_o else None,
                              "rate": M.rate_pct(num, den) if ok_s and den else None, "rows": arows}
        arm_ids = sorted(arms)
        diff = []
        if len(arm_ids) == 2:
            a_ad, b_ad = arm_stats[arm_ids[0]]["ads"], arm_stats[arm_ids[1]]["ads"]
            if len(a_ad) == 1 and len(b_ad) == 1:
                diff = served_diff(store.ads[a_ad[0]], store.ads[b_ad[0]])
        change = changed_text(rows)
        held = held_fixed_list(next((r["held_fixed"] for r in rows if r.get("held_fixed")), ""))
        varied = [change.rstrip(".")] if change else diff
        if change and re.search(r"\bboth\b|\bas well as\b|\band\b[^.]*\b(?:changed|differ)", change, re.I):
            problems.append(f"the tested change bundles more than one element ({change.rstrip('.')})")
        if len(diff) > 1:
            problems.append(f"served creatives differ in {' and '.join(diff)}, not one element")
        parts = []
        for arm in arm_ids:
            st = arm_stats[arm]
            lbl = f"{arm} ({'/'.join(st['ads'])})"
            if st["outcomes"] is None:
                parts.append(f"{lbl} outcomes are not confirmed at the cutoff")
                continue
            cpo = M.cost_per_outcome(st["spend"], st["outcomes"]) if st["outcomes"] else None
            sec = f"{M.r2(st['rate'])}% {metric}" if st["rate"] is not None else f"{metric} pending"
            parts.append(f"{lbl} had {M.r2(st['outcomes'])} confirmed outcomes on ${M.money(st['spend'])}"
                         + (f" (${M.money(cpo)} each)" if cpo else "") + f" and {sec}")
        finding = "; ".join(parts) + "."
        if len(arm_ids) == 2 and all(arm_stats[a]["outcomes"] for a in arm_ids):
            a, b = arm_stats[arm_ids[0]], arm_stats[arm_ids[1]]
            if abs(a["spend"] - b["spend"]) < 0.01 and a["outcomes"] != b["outcomes"]:
                (hi_id, hi), (lo_id, lo) = sorted(((arm_ids[0], a), (arm_ids[1], b)), key=lambda t: -t[1]["outcomes"])
                lift = (hi["outcomes"] - lo["outcomes"]) / lo["outcomes"] * 100
                finding += (f" At equal spend {hi_id} ({'/'.join(hi['ads'])}) produced {M.r2(lift)}% more confirmed "
                            f"outcomes than {lo_id}.")
        if problems:
            finding += " The difference cannot be credited to one edit: " + "; ".join(dict.fromkeys(problems)) + "."
        elif len(diff) == 1:
            finding += f" Only the {diff[0]} differed between served ads, so the difference can be credited to that edit as tested."
        finding += language_check(store, change, arm_stats, arm_ids)
        out.append({"status": "analyzed", "comparison_id": cid, "arms": arm_ids, "varied": varied, "held_fixed": held,
                    "finding": finding})
        refs.append({"source_id": cid, "detail": f"Completed comparison reported {rows[0]['reported_on']}: "
                                                 + ("assignment or creative differences block single-edit credit."
                                                    if problems else "arms differ only in the tested element.")})
        tr[cid] = {"arms": {k: {kk: vv for kk, vv in v.items() if kk != "rows"} for k, v in arm_stats.items()},
                   "served_diff": diff, "problems": problems}
    return out, refs, tr


# ------------------------------------------------------------------ proposed tests
TEST_ASK = re.compile(r"(\b(?:propose|recommend|draft|sketch|specify|design|assess|price|plan|write)\b[^.]*\b(?:test|experiment|trial|comparison)\b"
                      r"|A/B design|test slot|follow-up (?:creative )?(?:test|A/B|experiment|comparison)|future test"
                      r"|copy experiment|opening[- ]shot test|isolate)", re.I)


def wants_test(q: str) -> bool:
    q2 = re.sub(r"test[- ](?:drive|mode)s?|starter tests?|passes the tests|the tests\b|test failure", " ", q, flags=re.I)
    return bool(TEST_ASK.search(q2) or re.search(r"\b(?:tests?|testable|experiment|trial)\b|justify switching", q2, re.I))


def language_check(store, change: str | None, arm_stats: dict, arm_ids: list) -> str:
    """A copy-language comparison is read against both the ad copy language and the audience's language setting."""
    m = re.search(r"language from (\w+) to (\w+)", change or "", re.I)
    if not m or len(arm_ids) != 2:
        return ""
    settings = {}
    for arm in arm_ids:
        for r in arm_stats[arm]["rows"]:
            sc = store.scopes[store.deliveries[r["delivery_id"]]["scope_id"]]
            settings.setdefault(arm, set()).add((sc.get("language") or "unknown", sc.get("audience") or ""))
    a, b = settings.get(arm_ids[0], set()), settings.get(arm_ids[1], set())
    copy_txt = f" Language check: the ad copy changed from {m.group(1)} ({arm_ids[0]}) to {m.group(2)} ({arm_ids[1]})"
    if a and a == b and len(a) == 1:
        lang, aud = next(iter(a))
        return (copy_txt + f", while both arms served the same audience language setting ({lang}, “{aud}”), "
                "so the audience's language did not differ between arms.")
    langs = "; ".join(f"{arm}: {', '.join(sorted(l for l, _ in settings.get(arm, set())))}" for arm in arm_ids)
    return copy_txt + f", and the arms' audience language settings differ ({langs}), so the copy effect is mixed with an audience difference."


def pick_element(q: str, ad: dict) -> str:
    """The creative element a proposed test varies, matched to the ad's media format."""
    el = _element_from_question(q, ad)
    if el not in ("still image", "video opening"):
        return el
    media = (ad.get("media_path") or "").lower()
    if media.endswith(".mp4"):                # a video ad has no still image to swap
        return "video opening"
    if media.endswith((".jpg", ".jpeg", ".png", ".webp")):
        return "still image"
    return "copy"                             # a text-only ad has no media to vary


def _element_from_question(q: str, ad: dict) -> str:
    ql = q.lower()
    if re.search(r"\b(?:booth|video) cut\b", ql) and (ad.get("media_path") or "").endswith(".mp4"):
        return "video opening"   # an edit to the cut itself ("put the poster instructions earlier in the booth cut")
    if re.search(r"opening[- ]shot|opening scene|opening edit|first second|timestamp|video opening", ql):
        return "video opening"
    if re.search(r"\bcta\b|button", ql):
        return "CTA"
    if re.search(r"first line|opening line|headline|first sentence", ql):
        return "first line of the copy"
    if re.search(r"second sentence|sentence about|verification[- ]message|instruction", ql):
        return "instruction sentence in the copy"
    if re.search(r"still|image|photo|visual|framing|artwork", ql):
        return "still image"
    if re.search(r"caption|copy|wording|message|prompt|line", ql):
        return "copy"
    return "video opening" if (ad.get("media_path") or "").endswith(".mp4") else "copy"


ELEMENT_CATEGORY = {"video opening": "media", "still image": "media", "CTA": "CTA", "first line of the copy": "copy",
                    "instruction sentence in the copy": "copy", "copy": "copy"}


def best_segment(store, ad_id: str, case_dids: set, as_of: str):
    best = None
    for did in sorted(case_dids):
        d = store.deliveries[did]
        if d["ad_id"] != ad_id:
            continue
        for s in store.segments_by_delivery.get(did, []):
            if s["reported_on"] > as_of or not s["playbacks_at_start"]:
                continue
            rate = s["cta_clicks"] / s["playbacks_at_start"] * 100
            if best is None or rate > best[0] + 1e-12:
                best = (rate, s)
    return best


def slot_specs(store, req, as_of: str) -> list[dict]:
    """Signed test-slot quotes in force for the case's scopes."""
    year = int(as_of[:4])
    specs, seen = [], set()
    for d in store.case_deliveries(req["case_id"]):
        lim = resolve_limit(store, d["scope_id"], d["ad_id"], as_of)["row"]
        if not lim or lim["limit_id"] in seen:
            continue
        seen.add(lim["limit_id"])
        r = lim["reason"]
        m = re.search(r"Start (\w+ \d+) and allow (\w+) more days?", r)
        if m and "Standard costs" in r:
            start = parse_day(m.group(1), year)
            review = _num(m.group(2))
            for name, mm in (("standard", re.search(r"Standard costs \$(\d+(?:\.\d+)?) total, needs (\d+)[^,]*, has (\d+) available[^,]*, and delivers (\d+) per arm per day", r)),
                             ("accelerated", re.search(r"Accelerated costs \$(\d+(?:\.\d+)?) total, needs (\d+) per arm, can deliver (\d+) per arm per day, and has (\d+) approved", r))):
                if not mm:
                    continue
                if name == "standard":
                    cost, need, avail, per = float(mm.group(1)), int(mm.group(2)), int(mm.group(3)), int(mm.group(4))
                else:
                    cost, need, per, avail = float(mm.group(1)), int(mm.group(2)), int(mm.group(3)), int(mm.group(4))
                specs.append({"limit_id": lim["limit_id"], "slot": name, "total_cost": cost, "media_per_arm": None,
                              "setup_fee": 0, "needed_per_arm": need, "available_per_arm": avail, "per_day": per,
                              "review_days": review, "start": start})
            continue
        media = re.search(r"media floor is \$(\d+(?:\.\d+)?) for each arm", r) or re.search(r"Media is \$(\d+(?:\.\d+)?) per arm", r)
        if not media:
            continue
        setup = re.search(r"setup is \$(\d+(?:\.\d+)?) once", r)
        need = re.search(r"must book (\d+) distinct", r) or re.search(r"takes (\d+) unique eligible people per arm", r)
        avail = re.search(r"with (\d+) available per arm", r)
        per = re.search(r"(\d+) assigned per arm per day", r) or re.search(r"assign (\d+) per arm each day", r)
        review = re.search(r"Allow (\w+) days? after delivery", r)
        start = re.search(r"test slot is (\w+ \d+)", r) or re.search(r"begins (\d{4}-\d{2}-\d{2})", r)
        specs.append({"limit_id": lim["limit_id"], "slot": "signed", "total_cost": None,
                      "media_per_arm": float(media.group(1)), "setup_fee": float(setup.group(1)) if setup else 0.0,
                      "needed_per_arm": int(need.group(1)) if need else None,
                      "available_per_arm": int(avail.group(1)) if avail else None,
                      "per_day": int(per.group(1)) if per else None,
                      "review_days": _num(review.group(1)) if review else 0,
                      "start": parse_day(start.group(1), year) if start else None})
    return specs


def _num(tok):
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
    return int(tok) if tok.isdigit() else words.get(tok.lower(), 0)


def slot_timing(spec: dict) -> dict:
    out = {}
    if spec.get("needed_per_arm") and spec.get("available_per_arm") is not None:
        out["inventory_ok"] = spec["available_per_arm"] >= spec["needed_per_arm"]
    if spec.get("start") and spec.get("needed_per_arm") and spec.get("per_day"):
        days = math.ceil(spec["needed_per_arm"] / spec["per_day"])
        res = date.fromisoformat(spec["start"]) + timedelta(days=days + (spec.get("review_days") or 0))
        out.update({"delivery_days": days, "result_date": res.isoformat()})
    return out


def second_variant_subject(q: str, cands, allocs) -> dict | None:
    """'How would you test the second variant later? The shared cap covers ad_X and ad_Y together.'
    The second variant is ad_Y, the second ad named under the shared cap. It becomes the test subject only when
    it is an eligible campaign ad funded in this plan."""
    if not re.search(r"test the second variant", q, re.I):
        return None
    m = re.search(r"shared cap covers (ad_\d+) and (ad_\d+)", q)
    if not m:
        return None
    second = m.group(2)
    funded = {a.ad_id for a in allocs}
    eligible = any(c.ad_id == second and c.ad_source == "campaign" and c.scope.get("eligible") == 1 for c in cands)
    return {"ad": second, "first": m.group(1), "funded": second in funded, "eligible": eligible,
            "applied": second in funded and eligible}


def propose(store, req, params, cands, allocs, notes, completed) -> tuple[list, list, list, dict]:
    """Design one proposed test when the request asks for one or a signed test slot is in force.
    Returns (comparisons, creative recommendations, evidence refs, trace)."""
    q = req["question"]
    if not wants_test(q) and not slot_specs(store, req, req["as_of"]):
        return [], [], [], {"proposed": "no test requested and no signed test slot in force"}
    subject, second_variant = _test_subject(q, cands, allocs)
    if subject is None:
        return [], [], [], {"proposed": "no campaign ad available to test"}
    ad = store.ads[subject]
    element = pick_element(q, ad)
    tr = {"subject": subject, "element": element}
    if second_variant:
        tr["second_variant"] = second_variant
    # conditional tests: "only if the current cohort has a settled count of zero"
    if re.search(r"only if the current cohort has a settled count of zero", q):
        settled_zero = any(c.ad_id == subject and c.outcome_status == "confirmed" and c.outcomes == 0 for c in cands)
        tr["settled_zero"] = settled_zero
        if not settled_zero:
            return [], [], [], {**tr, "proposed": "condition not met (settled count is not zero)"}
    refs = []
    reference, src = _test_reference(store, req, ad, subject, element, tr, refs)
    cut = re.search(r"put the ([\w -]+?) earlier in the ((?:booth|video) cut)", q, re.I) if element == "video opening" else None
    if cut and not reference:      # quote the copy line that mentions what moves earlier
        keyword = re.escape(cut.group(1).split()[0].rstrip("s"))
        reference = next((s for s in re.split(r"(?<=[.!?…])\s+", ad.get("ad_copy") or "") if re.search(keyword, s, re.I)), None)
    rec = {"ad_variant_id": subject, "element": element,
           "proposed_change": _proposed_change(subject, element, reference, cut),
           "reason": "Test a single change so the result can be credited to it.", "source_id": src}
    if reference:
        rec["reference"] = reference
    comp = _test_design(req, subject, element, cut)
    _price_test(store, req, params, notes, comp, refs, tr)
    return [comp], [rec], refs, tr


def _test_subject(q: str, cands, allocs):
    """The ad to test: one named in a test clause, else the second variant under a shared cap when asked,
    else the top funded ad, else the best-ranked eligible campaign ad."""
    named = re.search(r"test for (ad_\d+)", q) or re.search(r"(ad_\d+)[^.]*\b(?:test|experiment)\b", q)
    if named:
        return named.group(1), None
    subject = allocs[0].ad_id if allocs else None
    second_variant = second_variant_subject(q, cands, allocs)
    if second_variant and second_variant["applied"]:
        subject = second_variant["ad"]
    if subject is None:
        live = [c for c in cands if c.ad_source == "campaign" and c.scope.get("eligible") == 1]
        subject = live[0].ad_id if live else None
    return subject, second_variant


def _test_reference(store, req, ad, subject, element, tr, refs):
    """What the change starts from: the strongest video moment (segment metrics) for a video opening, otherwise
    the relevant sentence of the copy. Returns (reference, source_id)."""
    if element != "video opening":
        sentences = re.split(r"(?<=[.!?])\s+|\n", (ad.get("ad_copy") or "").strip())
        idx = 1 if element == "instruction sentence in the copy" and len(sentences) > 1 else 0
        return (sentences[idx] if sentences and sentences[idx] else None), subject
    case_dids = {d["delivery_id"] for d in store.case_deliveries(req["case_id"])}
    seg = best_segment(store, subject, case_dids, req["as_of"])
    if not seg:
        return None, subject
    rate, s = seg
    reference = f"{ms_ts(s['segment_start_ms'])}–{ms_ts(s['segment_end_ms'])}"
    src = s["segment_report_id"]
    tr["segment"] = {"id": src, "rate_per_100": round(rate, 2)}
    refs.append({"source_id": src, "detail": f"{s['cta_clicks']} CTA clicks from {s['playbacks_at_start']} playbacks "
                                             f"at {reference} ({M.r2(rate)} per 100), the strongest moment in {subject}."})
    return reference, src


def _proposed_change(subject, element, reference, cut) -> str:
    if cut:
        return (f"Make one variant of {subject} whose {cut.group(2)} shows the {cut.group(1)} in the opening, "
                f"with the copy and CTA unchanged.")
    if element == "video opening" and reference:
        return f"Move the moment at {reference} to the opening."
    return f"Make one variant of {subject} that changes only the {element}."


def _test_design(req, subject, element, cut) -> dict:
    """Arms, the single varied element, what is held fixed, and the result that would make us switch."""
    op = "at or below" if req["secondary_operator"] == "<=" else "at or above"
    arm_b = (f"B: {subject} with the {cut.group(1)} earlier in the {cut.group(2)}" if cut
             else f"B: {subject} with the {element} changed")
    return {"status": "proposed", "comparison_id": None,
            "arms": [f"A: {subject} as currently served", arm_b],
            "varied": [element],
            "held_fixed": ["audience", "placement", "offer", "delivery dates", "spend per arm"]
                          + [e for e in ("copy", "CTA", "media") if e != ELEMENT_CATEGORY[element]],
            "decision_rule": (f"Split the eligible audience at random. Once both arms settle, switch to B if cost per "
                              f"{req['success_event'].replace('_', ' ')} falls and {req['secondary_metric']} stays {op} "
                              f"{M.r2(req['secondary_limit_pct'])}%. Keep A if the result is unclear.")}


def _stated_deadline(q: str, year: int) -> str | None:
    m = (re.search(r"(?:report|settle[sd]?|result|review is on)[^.]*?\b(?:by|on)\s+((?:\w+ \d{1,2})|\d{4}-\d{2}-\d{2})", q)
         or re.search(r"the (\w+ \d{1,2}) result deadline", q) or re.search(r"review is on (\w+ \d{1,2})", q)
         or re.search(r"by the (\w+ \d{1,2}) readout", q))
    return parse_day(m.group(1), year) if m else None


def _price_test(store, req, params, notes, comp, refs, tr) -> None:
    """Cost and timing, in place on `comp`: from the signed test slots when any are in force (the largest feasible
    slot wins; otherwise each slot's blocking reason is listed), else from the media-per-arm terms."""
    available = float(notes.get("unallocated", 0) or 0)
    specs = slot_specs(store, req, req["as_of"])
    media = params.test_media_per_arm or params.test_min_media_per_arm
    setup = getattr(params, "test_setup_fee", None) or 0.0
    if specs:
        deadline = _stated_deadline(req["question"], int(req["as_of"][:4]))
        evals = []
        for sp in specs:
            t = slot_timing(sp)
            cost = sp["total_cost"] if sp["total_cost"] is not None else 2 * sp["media_per_arm"] + sp["setup_fee"]
            ok_time = (t.get("result_date") <= deadline) if (deadline and t.get("result_date")) else None
            evals.append({**sp, **t, "cost": cost, "deadline": deadline, "fits_deadline": ok_time})
        feasible = [e for e in evals if e.get("inventory_ok", True) and e["fits_deadline"] is not False
                    and e["cost"] <= available + 1e-9]
        chosen = max(feasible, key=lambda e: e.get("needed_per_arm") or 0) if feasible else evals[0]
        tr["slots"] = evals
        if not feasible:
            comp["feasible"] = False
            comp["blocking"] = [r for r in (_slot_blocker(e, available) for e in evals) if r]
        comp["estimated_cost_usd"] = M.r2(chosen["cost"])
        if chosen.get("result_date"):
            comp["result_date"] = chosen["result_date"]
        if chosen.get("deadline"):
            comp["fits_deadline"] = bool(chosen["fits_deadline"]) and chosen.get("inventory_ok", True)
        refs.append({"source_id": chosen["limit_id"], "detail": f"Signed test terms used to price the test at ${M.money(chosen['cost'])}"
                     + (f" with a result date of {chosen['result_date']}" if chosen.get("result_date") else "") + "."})
    elif media:
        comp["estimated_cost_usd"] = M.r2(2 * media + setup)
    if "estimated_cost_usd" in comp:
        comp["available_for_test_usd"] = M.r2(available)
        comp["fits_budget"] = comp["estimated_cost_usd"] <= available + 1e-9


def _slot_blocker(e: dict, available: float) -> str | None:
    nm = f"the {e['slot']} slot" if e["slot"] != "signed" else "the signed slot"
    if e.get("inventory_ok") is False:
        return f"{nm} needs {e['needed_per_arm']} per arm but only {e['available_per_arm']} are available"
    if e["fits_deadline"] is False:
        return f"{nm} reports {e['result_date']}, after the {e['deadline']} deadline"
    if e["cost"] > available + 1e-9:
        return f"{nm} costs ${M.money(e['cost'])}, more than the ${M.money(available)} left"
    return None


def build(store, req, params, cands, allocs, notes) -> CompResult:
    """Completed-test analysis, the proposed test, then the request-specific creative rules, applied in a fixed
    order (each may replace what an earlier step produced). Each step that fires is recorded in the trace."""
    res = CompResult()
    done, refs, tr = analyze_completed(store, req, params, req["as_of"])
    res.comparisons.extend(done)
    res.refs.extend(refs)
    res.trace["completed"] = tr
    prop, creative, prefs, ptr = propose(store, req, params, cands, allocs, notes, done)
    res.comparisons.extend(prop)
    res.creative.extend(creative)
    res.refs.extend(prefs)
    res.trace["proposed"] = ptr
    steps = [
        ("peer_idea", lambda: apply_peer_ideas(store, req, res.creative)),
        ("creative_edit", lambda: apply_recorded_edits(req, res.creative)),
        ("rerun", lambda: rerun_proposal(store, req, res, tr)),
        ("signoff_cue", lambda: apply_signoff_cue(store, req, cands, allocs, res.creative)),
        ("approved_crop", lambda: apply_approved_crop(store, req, allocs, res)),
        ("draft_hypothesis", lambda: apply_draft_hypothesis(req, res)),
    ]
    for name, step in steps:
        result = step()
        if result:
            res.trace[name] = result
    return res


DRAFT_Q = re.compile(r"draft creative question is ‘([^’]+)’")


def apply_draft_hypothesis(req, res) -> dict | None:
    """'The draft creative question is ‘...?’ The test is awaiting approval.' The proposed comparison and its
    single-element creative variant carry the client's own hypothesis instead of a generic 'element changed'."""
    m = DRAFT_Q.search(req["question"])
    if not m:
        return None
    h = m.group(1).strip()
    prop = [c for c in res.comparisons if c["status"] == "proposed"]
    if len(prop) != 1:
        return None
    cmp = prop[0]
    el = cmp["varied"][0]
    subj = cmp["arms"][0][3:].split(" as currently served")[0]
    cmp["hypothesis"] = h
    cmp["arms"][1] = f"B: {subj} with the draft {el} change"
    cmp["decision_rule"] = f"Tests the draft question “{h}” by changing only the {el} of {subj}. " + cmp["decision_rule"]
    for r in res.creative:
        if r.get("ad_variant_id") == subj and str(r.get("proposed_change", "")).startswith("Make one variant of"):
            r["proposed_change"] = f"To answer the draft question “{h}”, make one variant of {subj} that changes only the {el}."
            r["reason"] = (f"The draft test is awaiting approval; varying only the {el} lets its result be credited to "
                           f"that change, and today's allocation does not depend on it.")
    return {"hypothesis": h, "subject": subj, "element": el}


def rerun_proposal(store, req, res, done_tr: dict) -> dict | None:
    """'Specify any rerun': a completed comparison whose treatment arm pulled in deliveries outside the eligible
    panel is re-specified as a rerun of the same tested change on a clean household roster."""
    q = req["question"]
    if not re.search(r"\brerun\b|clean comparison if needed", q, re.I):
        return None
    for cmp in res.comparisons:
        cid = cmp.get("comparison_id")
        t = done_tr.get(cid) if cid else None
        if cmp["status"] != "analyzed" or not t or not any("outside the eligible test panel" in p for p in t["problems"]):
            return {"comparison_id": cid, "rerun": False, "why": "completed comparison is clean"} if t else None
        rows = store.ab_by_comparison.get(cid, [])
        arms = sorted(t["arms"])
        if len(arms) != 2 or any(len(t["arms"][a]["ads"]) != 1 for a in arms):
            return None
        ctrl, treat = t["arms"][arms[0]]["ads"][0], t["arms"][arms[1]]["ads"][0]
        tr_rows = [r for r in rows if r["arm_id"] == arms[1]]
        ce = next((r["changed_element"] for r in tr_rows if r.get("changed_element")), "")
        line = re.search(r"“([^”]+)”", ce)
        line = line.group(1) if line else None
        audit = " ".join(r.get("assignment_method") or "" for r in rows)
        off = [d for p in t["problems"] for d in re.findall(r"delivery_\d+", p)]
        why = [f"{', '.join(off)} sits outside the eligible test panel"]
        if re.search(r"already exposed households", audit, re.I):
            why.append("the refill block reused already exposed households through the legacy CRM household mapping"
                       if re.search(r"legacy CRM household mapping", audit, re.I) else "it reused already exposed households")
        if re.search(r"cannot clear household overlap", audit, re.I):
            why.append("the reconciliation cannot clear household overlap")
        if re.search(r"only households that responded to the opt-in reminder", audit, re.I):
            why.append("the earlier treatment delivery holds only households that answered the opt-in reminder")
        shopper = not re.search(r"household", audit, re.I) and re.search(r"repeat shoppers from the assigned panel", audit, re.I)
        if shopper:
            why.append("the supplemental store-code batch was invited from the open countertop QR list and contains "
                       "repeat shoppers from the assigned panel")
            if re.search(r"No cross-list receipt or shopper key has been signed off", audit, re.I):
                why.append("receipt counts reconcile within each delivery only, with no signed cross-list shopper key")
        elif not re.search(r"household", audit, re.I):
            return None
        sec = req["secondary_metric"]
        op = "at or below" if req["secondary_operator"] == "<=" else "at or above"
        change = f"the added opening line “{line}”" if line else "the tested change"
        settle = (f"Once both arms settle, carry the line forward if cost per {req['success_event'].replace('_', ' ')} "
                  f"falls and {sec} stays {op} {M.r2(req['secondary_limit_pct'])}%; otherwise keep A.")
        if shopper:
            comp = {"status": "proposed", "comparison_id": None,
                    "arms": [f"A: {ctrl} as currently served", f"B: {treat} ({change})"],
                    "varied": list(cmp["varied"]),
                    "held_fixed": list(dict.fromkeys(cmp["held_fixed"] + ["assigned panel only",
                                                                          "one assignment per panel shopper"])),
                    "decision_rule": (f"Rerun {cid} on the assigned panel only: give each panel shopper one arm once, leave "
                                      f"out {', '.join(off)} and the supplemental store-code batch from the open countertop "
                                      f"QR list, and reconcile receipts and rejected codes across both arms with one signed "
                                      f"shopper key, so no repeat shopper is counted in both. " + settle)}
            res.comparisons[:] = [c for c in res.comparisons if c["status"] != "proposed"] + [comp]
            rec = {"ad_variant_id": ctrl, "element": "first line of the copy" if re.search(r"first sentence", ce) else "copy",
                   "proposed_change": f"Rerun {change} from {treat} against {ctrl} on the assigned panel only before carrying it into {ctrl}.",
                   "reason": f"{cid} cannot credit the line yet: " + "; ".join(why) + ".", "source_id": cid}
            if line:
                rec["reference"] = line
            res.creative[:] = [rec]
            return {"comparison_id": cid, "rerun": True, "control": ctrl, "treatment": treat, "why": why,
                    "clean": ("Repeat shoppers counted in both arms would blur the result, so the clean comparison keeps "
                              "the assigned panel only, with one arm per shopper and one signed shopper key across both arms.")}
        comp = {"status": "proposed", "comparison_id": None,
                "arms": [f"A: {ctrl} as currently served", f"B: {treat} ({change})"],
                "varied": list(cmp["varied"]),
                "held_fixed": list(dict.fromkeys(cmp["held_fixed"] + ["one assignment per eligible household"])),
                "decision_rule": (f"Rerun {cid} on a clean household roster: draw a fresh roster from the household "
                                  f"eligibility audit, assign each eligible household to one arm once, and leave out the "
                                  f"households already exposed in {cid}, whose earlier exposure and extra device assignment "
                                  f"would carry over into the new result. Once both arms settle, carry the line forward if "
                                  f"cost per {req['success_event'].replace('_', ' ')} falls and {sec} stays {op} "
                                  f"{M.r2(req['secondary_limit_pct'])}%; otherwise keep A.")}
        res.comparisons[:] = [c for c in res.comparisons if c["status"] != "proposed"] + [comp]
        rec = {"ad_variant_id": ctrl, "element": "first line of the copy" if re.search(r"first sentence", ce) else "copy",
               "proposed_change": f"Rerun {change} from {treat} against {ctrl} on a clean household roster before carrying it into {ctrl}.",
               "reason": f"{cid} cannot credit the line yet: " + "; ".join(why) + ".", "source_id": cid}
        if line:
            rec["reference"] = line
        res.creative[:] = [rec]
        return {"comparison_id": cid, "rerun": True, "control": ctrl, "treatment": treat, "why": why}
    return None
