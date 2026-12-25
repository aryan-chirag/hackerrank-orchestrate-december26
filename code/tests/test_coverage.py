"""Parser coverage: every money amount, percentage, date, ad ID and delivery ID in all 537
questions must be consumed by a parser span, equal a structured request field, or sit in an
explicitly whitelisted context. A new phrasing therefore fails loudly instead of being ignored."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.data import Store  # noqa: E402
from agent.parse_request import parse  # noqa: E402

TOK = re.compile(r"\$\d+(?:\.\d+)?|\d+(?:\.\d+)?%|\b\d{4}-\d{2}-\d{2}\b|\b(?:January|February|March|April|May|June|July|"
                 r"August|September|October|November|December) \d{1,2}\b|\bad_\d+\b|\bdelivery_\d+\b")
# Contexts handled outside parse_request (booking options parser, comparisons date/fee parsing) or
# informational only (they do not change the plan).
WHITELIST = [
    r"fixed booking options.*cannot be prorated",              # agent/options.py
    r"\d+(?:\.\d+)?% \w+ cap in every funded market",          # agent/options.py
    r"(?:report|settle|result|review is on)[^.]*\b(?:by|on) \w+ \d{1,2}",  # comparisons deadline
    r"the \w+ \d{1,2} result deadline|review is on \w+ \d{1,2}|by the \w+ \d{1,2} readout",  # comparisons deadline
    r"display only the top \d+% of the image",                 # visual crop atom: needs image inspection (later phase)
    r"account-wide \d+% rate",                                 # restates the request secondary limit
    r"\$\d+ of media for each arm|at least \$\d+ of media per arm|one-time \$\d+ setup fee",
]


def uncovered(store):
    out = []
    for cid in store.scored_ids + store.sample_ids:
        req = store.requests[cid]
        q = req["question"]
        p = parse(req)
        spans = [(s[2], s[3]) for s in p.spans]
        for w in WHITELIST:
            spans += [(m.start(), m.end()) for m in re.finditer(w, q, re.S)]
        known = {float(req["budget_usd"] or -1), float(req["secondary_limit_pct"] or -1)}
        for m in TOK.finditer(q):
            if any(a <= m.start() < b for a, b in spans):
                continue
            v = m.group(0).strip("$%")
            try:
                if float(v) in known:
                    continue
            except ValueError:
                pass
            out.append((cid, m.group(0), q[max(0, m.start() - 50):m.end() + 30]))
    return out


def test_all_question_tokens_consumed():
    store = Store.load()
    miss = uncovered(store)
    assert not miss, "\n".join(f"{c} {t} :: {ctx}" for c, t, ctx in miss[:40])
