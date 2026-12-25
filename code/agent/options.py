"""Fixed booking options stated in the question (signed media plan).

Example (case_293): "Seattle video: spend $60 on ad_13 in Seattle for 12 qualifying orders from
20 installs with 3 expected uninstalls. ... Two-market bundle: spend $42 on Seattle ad_13 for 10
qualifying orders and $58 on Boston ad_12 for 7. The bundle projects 1 uninstall from 12 Seattle
installs and 1 from 18 Boston installs. Buy each option at most once. The bundle overlaps both
standalone buys."

Every subset of options is checked: each option at most once, overlapping options exclusive,
total <= budget, per (scope, ad) spend <= scope cap and the ad limit in force, the combined
projected secondary rate within the limit, and any per-market cap. The feasible subset with the
most projected outcomes wins (ties: lower spend). Options cannot be prorated.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

from . import metrics as M
from .evidence import resolve_limit

NUM = r"(\d+(?:\.\d+)?)"


@dataclass
class Leg:
    market: str
    ad_id: str
    spend: float
    outcomes: int
    installs: int | None = None
    bad: int | None = None
    scope_id: str | None = None


@dataclass
class Option:
    name: str
    legs: list = field(default_factory=list)

    @property
    def spend(self):
        return sum(l.spend for l in self.legs)

    @property
    def outcomes(self):
        return sum(l.outcomes for l in self.legs)


def parse_options(q: str) -> list[Option]:
    if not re.search(r"fixed booking options", q):
        return []
    opts = []
    for m in re.finditer(r"([A-Z][\w\- ]+?): spend \$" + NUM + r" on (ad_\d+) in (\w[\w ]*?) for (\d+) qualifying \w+ from (\d+) \w+ with (\d+) expected", q):
        opts.append(Option(m.group(1).strip(), [Leg(m.group(4).strip(), m.group(3), float(m.group(2)), int(m.group(5)),
                                                    int(m.group(6)), int(m.group(7)))]))
    m = re.search(r"([A-Z][\w\- ]+?bundle): spend \$" + NUM + r" on (\w[\w ]*?) (ad_\d+) for (\d+) qualifying \w+ and \$" + NUM
                  + r" on (\w[\w ]*?) (ad_\d+) for (\d+)\.", q)
    if m:
        legs = [Leg(m.group(3).strip(), m.group(4), float(m.group(2)), int(m.group(5))),
                Leg(m.group(7).strip(), m.group(8), float(m.group(6)), int(m.group(9)))]
        p = re.search(r"bundle projects (\d+) \w+ from (\d+) (\w[\w ]*?) installs and (\d+) from (\d+) (\w[\w ]*?) installs", q)
        if p:
            proj = {p.group(3).strip(): (int(p.group(1)), int(p.group(2))), p.group(6).strip(): (int(p.group(4)), int(p.group(5)))}
            for l in legs:
                if l.market in proj:
                    l.bad, l.installs = proj[l.market]
        opts.append(Option(m.group(1).strip(), legs))
    return opts


def choose(store, req, params, opts: list[Option]):
    q = req["question"]
    as_of = req["as_of"]
    scopes = {s["region"]: s for s in store.case_scopes(req["case_id"])}
    for o in opts:
        for l in o.legs:
            l.scope_id = scopes.get(l.market, {}).get("scope_id")
    market_cap = re.search(r"(\d+(?:\.\d+)?)% \w+ cap in every funded market", q)
    market_cap = float(market_cap.group(1)) if market_cap else None
    overlap_all = bool(re.search(r"bundle overlaps both standalone", q))
    evals = []
    for k in range(1, len(opts) + 1):
        for combo in itertools.combinations(opts, k):
            why = []
            if overlap_all and len(combo) > 1 and any("bundle" in o.name.lower() for o in combo):
                why.append("the bundle overlaps the standalone buys")
            spend = sum(o.spend for o in combo)
            if spend > float(req["budget_usd"]) + 1e-9:
                why.append(f"${M.money(spend)} exceeds the ${M.money(req['budget_usd'])} budget")
            per = {}
            for o in combo:
                for l in o.legs:
                    per.setdefault((l.scope_id, l.ad_id), []).append(l)
            for (sc, ad), legs in per.items():
                if sc is None:
                    why.append(f"no case scope for {legs[0].market}"); continue
                scope = store.scopes[sc]
                amt = sum(l.spend for l in legs)
                if scope.get("eligible") != 1:
                    why.append(f"{sc} is not eligible")
                if scope.get("max_spend_usd") is not None and amt > scope["max_spend_usd"] + 1e-9:
                    why.append(f"${M.money(amt)} on {ad} exceeds the {sc} cap ${M.money(scope['max_spend_usd'])}")
                lim = resolve_limit(store, sc, ad, as_of)["row"]
                if lim and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 1e-9:
                    why.append(f"${M.money(amt)} on {ad} exceeds {lim['limit_id']} ${M.money(lim['max_spend_usd'])}")
                if market_cap is not None:
                    bad = sum(l.bad or 0 for l in legs); inst = sum(l.installs or 0 for l in legs)
                    if inst and not M.meets(bad / inst * 100, "<=", market_cap):
                        why.append(f"{legs[0].market} projects {M.r2(bad / inst * 100)}%, above the {M.r2(market_cap)}% market cap")
            bad = sum(l.bad or 0 for o in combo for l in o.legs)
            inst = sum(l.installs or 0 for o in combo for l in o.legs)
            rate = bad / inst * 100 if inst else None
            if rate is not None and not M.meets(rate, req["secondary_operator"], req["secondary_limit_pct"]):
                why.append(f"combined {M.r2(rate)}% misses the {req['secondary_operator']} {M.r2(req['secondary_limit_pct'])}% limit")
            evals.append({"options": [o.name for o in combo], "spend": spend, "outcomes": sum(o.outcomes for o in combo),
                          "bad": bad, "installs": inst, "rate": rate, "blocked": why, "combo": combo})
    feasible = [e for e in evals if not e["blocked"]]
    best = max(feasible, key=lambda e: (e["outcomes"], -e["spend"])) if feasible else None
    return best, evals
