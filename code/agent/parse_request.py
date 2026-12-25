"""Deterministic extraction of decision parameters embedded in request text.

The scored questions are generated from a small number of templates, so regular
expressions are both reliable and auditable. Every extracted value records the text
span it came from (``self.spans``) so the trace shows where each constraint
originated. ``tests/test_parse_coverage.py`` checks that every money amount, percent,
date and ID in the corpus is consumed by some rule or explicitly whitelisted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

MONEY = r"\$(\d+(?:\.\d+)?)"
DATE = r"(\d{4}-\d{2}-\d{2})"


def _f(x):
    v = float(x)
    return int(v) if v.is_integer() else v


@dataclass
class Params:
    case_id: str
    question: str
    as_of: str
    min_outcomes: int | None = None
    unit_values: dict = field(default_factory=dict)      # ad_id -> contribution per outcome
    default_unit_value: float | None = None
    incentive_cost: float | None = None
    shared_cap_ads: list = field(default_factory=list)
    shared_cap_history: list = field(default_factory=list)  # [(date, amount)]
    reference_deliveries: list = field(default_factory=list)
    required_creative: str | None = None
    test_media_per_arm: float | None = None
    test_min_media_per_arm: float | None = None
    test_setup_fee: float | None = None
    block_mode: bool = False
    bounded_pending: dict | None = None   # {"den", "known", "unresolved", "per_item"} from the question
    asks: dict = field(default_factory=dict)
    spans: list = field(default_factory=list)

    # ----------------------------------------------------------- consumers
    def unit_value_for(self, ad_id, req, notes=None):
        if ad_id in self.unit_values:
            return self.unit_values[ad_id]
        if notes and notes.get("contribution") is not None:
            return notes["contribution"]
        if self.default_unit_value is not None:
            return self.default_unit_value
        return req.get("outcome_value_usd")

    def incentive(self, req):
        if self.incentive_cost is not None:
            return self.incentive_cost
        return req.get("incentive_cost_usd") or 0.0

    def shared_caps(self):
        if not self.shared_cap_ads or not self.shared_cap_history:
            return {}
        active = [(d, a) for d, a in self.shared_cap_history if d <= self.as_of]
        if not active:
            return {}
        d, a = sorted(active)[-1]
        return {"shared": {"ads": set(self.shared_cap_ads), "cap": float(a), "effective_on": d}}

    def extra_exclusions(self, c, req):
        return []


def _wordnum(tok: str) -> int:
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
    return int(tok) if tok.isdigit() else words[tok.lower()]


def parse(req: dict) -> Params:
    q = req["question"]
    p = Params(case_id=req["case_id"], question=q, as_of=req["as_of"])

    def span(kind, m):
        p.spans.append((kind, m.group(0), m.start(), m.end()))

    m = re.search(r"[Rr]equire at least (\d+) confirmed outcomes", q)
    if m:
        p.min_outcomes = int(m.group(1)); span("min_outcomes", m)

    # signed contribution terms: "$22 per qualifying unit for ad_09 and $25 for ad_11"
    m = re.search(r"(?:effective on " + DATE + r" (?:are|were) )?" + MONEY + r" per qualifying \w+ for (ad_\d+) and " + MONEY + r" for (ad_\d+)", q)
    if m:
        if m.group(1) and m.group(1) > req["as_of"]:
            p.asks["unit_values_not_effective"] = m.group(1)   # terms take effect after the cutoff: not usable
        else:
            p.unit_values[m.group(3)] = _f(m.group(2)); p.unit_values[m.group(5)] = _f(m.group(4))
        span("unit_values", m)

    # shared cap covering two ads with dated revisions
    m = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", q)
    if m:
        p.shared_cap_ads = [m.group(1), m.group(2)]; span("shared_cap_ads", m)
        for mm in re.finditer(r"shared cap published and effective on " + DATE + r" (?:was|is) " + MONEY, q):
            p.shared_cap_history.append((mm.group(1), _f(mm.group(2)))); span("shared_cap", mm)

    m = re.search(r"Book at most one complete block|full-budget alternatives|Use at most one\b", q)
    if m:
        p.block_mode = True; span("block_mode", m)

    for mm in re.finditer(r"\b(delivery_\d+)\b", q):
        p.reference_deliveries.append(mm.group(1)); span("reference_delivery", mm)

    # "fixed 100-checkout cohort: 98 have been adjudicated and two are unresolved ... each unresolved
    #  checkout can add at most one misroute ... denominator stays 100 ... records 0 misroutes among the 98"
    m = re.search(r"fixed (\d+)-\w+ cohort: (\d+) have been adjudicated and (\w+) (?:is|are) unresolved", q)
    k = re.search(r"records (\d+) \w+ among the (\d+) adjudicated", q)
    if m and k and re.search(r"can add at most one", q) and re.search(r"worst-case rate", q):
        p.bounded_pending = {"den": int(m.group(1)), "adjudicated": int(m.group(2)),
                             "unresolved": _wordnum(m.group(3)), "known": int(k.group(1)), "per_item": 1}
        span("bounded_pending", m); span("bounded_known", k)

    m = re.search(r"per \$100 of (?:observed )?ad spend", q)
    if m:
        p.asks["per_100"] = True; span("per_100", m)

    m = re.search(r"test for (ad_\d+) only if the current cohort has a settled count of zero", q)
    if m:
        p.asks["conditional_test_ad"] = m.group(1); span("conditional_test", m)

    m = re.search(r"requires the shipped creative to use ([^.]+)\.", q)
    if m:
        p.required_creative = m.group(1).strip(); span("required_creative", m)

    m = re.search(MONEY + r" of media for each arm", q)
    if m:
        p.test_media_per_arm = _f(m.group(1)); span("test_media_per_arm", m)
    m = re.search(r"at least " + MONEY + r" of media per arm", q) or re.search(MONEY + r"-per-arm minimum", q)
    if m:
        p.test_min_media_per_arm = _f(m.group(1)); span("test_min_media_per_arm", m)
    m = re.search(r"one-time " + MONEY + r" setup fee", q)
    if m:
        p.test_setup_fee = _f(m.group(1)); span("test_setup_fee", m)
    return p
