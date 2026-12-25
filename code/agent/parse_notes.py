"""Deterministic parsing of free-text ad-limit reasons (signed notes).

Recognised families (verified against all 792 rows):
- Signed indivisible booking / full $N booking  -> fixed block price (no partial placement)
- Signed account finance terms                  -> contribution per qualifying order (before incentive)
- Next-cycle finance revision / Next release    -> not in force for the current booking
- Test-slot terms (media per arm, setup fee, recipients per arm, per-day assignment,
  review days, start date)                      -> proposed-test feasibility inputs
- Placement sign-off requirements (CTA, caption-only, max played seconds, visual cues)
                                                -> creative requirements (see creative.py)
"""
from __future__ import annotations

import re

MONEY = r"\$(\d+(?:\.\d+)?)"
WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def _f(x):
    v = float(x)
    return int(v) if v.is_integer() else v


def _n(tok: str):
    tok = tok.lower()
    return WORDNUM.get(tok, None) if not tok.isdigit() else int(tok)


def parse_limit_reason(reason: str) -> dict:
    out = {}
    r = reason or ""
    m = re.search(r"Signed indivisible booking for the next flight: " + MONEY + r" total", r)
    if m:
        out["block_price"] = _f(m.group(1))
    m = re.search(r"Signed account finance terms for this full " + MONEY + r" booking\. Contribution is " + MONEY +
                  r" per qualifying (\w+)", r)
    if m:
        out["block_price"] = _f(m.group(1))
        out["contribution"] = _f(m.group(2))
        out["contribution_before_incentive"] = "before the per-order incentive" in r
    if re.search(r"Next-cycle finance revision|Not approved for the current booking", r):
        out["not_current"] = True
    if re.search(r"^Earlier provisional|supersedes it", r):
        out["superseded_note"] = True
    # test-slot terms
    m = re.search(r"media floor is " + MONEY + r" for each arm", r) or re.search(r"Media is " + MONEY + r" per arm", r)
    if m:
        out["test_media_per_arm"] = _f(m.group(1))
    m = re.search(r"readout setup is " + MONEY + r" once", r)
    if m:
        out["test_setup_fee"] = _f(m.group(1))
    if "no setup charge" in r:
        out["test_setup_fee"] = 0
    m = re.search(r"must book (\d+) distinct eligible recipients", r) or re.search(r"takes (\d+) unique eligible people per arm", r)
    if m:
        out["test_needed_per_arm"] = int(m.group(1))
    m = re.search(r"with (\d+) available per arm", r)
    if m:
        out["test_available_per_arm"] = int(m.group(1))
    m = re.search(r"(\d+) assigned per arm per day", r) or re.search(r"assign (\d+) per arm each day", r)
    if m:
        out["test_per_day"] = int(m.group(1))
    m = re.search(r"Allow (\w+) (?:more )?days? after delivery", r)
    if m:
        out["test_review_days"] = _n(m.group(1))
    m = re.search(r"test slot is (\w+ \d+)", r)
    if m:
        out["test_start_text"] = m.group(1)
    m = re.search(r"clearance for the new overlay begins (\d{4}-\d{2}-\d{2})", r)
    if m:
        out["test_start"] = m.group(1)
    return out
