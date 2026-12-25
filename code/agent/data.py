"""Evidence store: loads every supplied SQLite table, the campaign briefs and the
request files into memory and exposes typed, as-of-aware accessors.

The dataset is small (a few thousand rows per table), so everything is loaded once
and indexed by the join keys verified during the audit:

    case_id -> case_scopes -> delivery_report (scope_id) -> outcome / secondary /
    ab_tests / video_segment_metrics (delivery_id);  ads (ad_id);  ad_limits
    (scope_id, ad_id);  briefs (campaign_id).
"""
from __future__ import annotations

import csv
import os
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CODE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = Path(os.environ.get("ORCH_DATASET") or (REPO_ROOT / "dataset"))

TABLES = {
    "ab_tests": "ab_tests.sqlite",
    "ad_limits": "ad_limits.sqlite",
    "ads": "ads.sqlite",
    "case_scopes": "case_scopes.sqlite",
    "delivery_report": "delivery_report.sqlite",
    "outcome_reports": "outcome_reports.sqlite",
    "secondary_reports": "secondary_reports.sqlite",
    "video_segment_metrics": "video_segment_metrics.sqlite",
}

# measurement_definition phrases that mark a row as NOT an authoritative qualifying count.
NON_AUTHORITATIVE_PATTERNS = [
    r"planning attribution",
    r"dashboard placeholder",
    r"operational dashboard export",
    r"provisional browser-session",
    r"tracked starts of the next step in the peer exercise",
]


def _rows(db_path: Path, table: str) -> list[dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


def _read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _num(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except ValueError:
        return v
    return int(f) if f.is_integer() else f


@dataclass
class Brief:
    campaign_id: str
    brand_title: str
    text: str
    total_budget: float | None = None
    testing_allowance: float | None = None
    path: str = ""


@dataclass
class Store:
    dataset_dir: Path
    tables: dict = field(default_factory=dict)
    requests: dict = field(default_factory=dict)  # case_id -> request dict (scored + sample)
    scored_ids: list = field(default_factory=list)
    sample_ids: list = field(default_factory=list)
    briefs: dict = field(default_factory=dict)

    # ---------------------------------------------------------------- loading
    @classmethod
    def load(cls, dataset_dir: Path | str | None = None) -> "Store":
        d = Path(dataset_dir) if dataset_dir else DEFAULT_DATASET
        s = cls(dataset_dir=d)
        for name, fname in TABLES.items():
            s.tables[name] = _rows(d / fname, name)
        s._index()
        s._load_requests()
        s._load_briefs()
        return s

    def _index(self):
        t = self.tables
        self.ads = {r["ad_id"]: r for r in t["ads"]}
        self.scopes = {r["scope_id"]: r for r in t["case_scopes"]}
        self.scopes_by_case = defaultdict(list)
        for r in t["case_scopes"]:
            if r["case_id"]:
                self.scopes_by_case[r["case_id"]].append(r)
        self.deliveries = {r["delivery_id"]: r for r in t["delivery_report"]}
        self.deliveries_by_scope = defaultdict(list)
        for r in t["delivery_report"]:
            self.deliveries_by_scope[r["scope_id"]].append(r)
        self.outcomes_by_delivery = defaultdict(list)
        for r in t["outcome_reports"]:
            self.outcomes_by_delivery[r["delivery_id"]].append(r)
        self.secondary_by_delivery = defaultdict(list)
        for r in t["secondary_reports"]:
            self.secondary_by_delivery[r["delivery_id"]].append(r)
        self.limits_by_scope = defaultdict(list)
        for r in t["ad_limits"]:
            self.limits_by_scope[r["scope_id"]].append(r)
        self.ab_by_delivery = defaultdict(list)
        self.ab_by_comparison = defaultdict(list)
        for r in t["ab_tests"]:
            self.ab_by_delivery[r["delivery_id"]].append(r)
            self.ab_by_comparison[r["comparison_id"]].append(r)
        self.segments_by_delivery = defaultdict(list)
        for r in t["video_segment_metrics"]:
            self.segments_by_delivery[r["delivery_id"]].append(r)
        for v in self.segments_by_delivery.values():
            v.sort(key=lambda r: r["segment_start_ms"])
        # global id index for provenance validation
        self.source_index = {}
        for name, key in [("ads", "ad_id"), ("case_scopes", "scope_id"), ("delivery_report", "delivery_id"),
                          ("outcome_reports", "report_id"), ("secondary_reports", "report_id"),
                          ("ad_limits", "limit_id"), ("video_segment_metrics", "segment_report_id")]:
            for r in t[name]:
                self.source_index[r[key]] = (name, r)
        for cid in self.ab_by_comparison:
            self.source_index[cid] = ("ab_tests", self.ab_by_comparison[cid])
        for r in t["ab_tests"]:
            self.source_index.setdefault(r["arm_id"], ("ab_arm", r))

    def _load_requests(self):
        num_cols = ["budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct"]
        for fname, bucket in [("marketing_requests.csv", self.scored_ids),
                              ("sample_marketing_requests.csv", self.sample_ids)]:
            p = self.dataset_dir / fname
            if not p.exists():
                continue
            for r in _read_csv(p):
                for c in num_cols:
                    r[c] = _num(r.get(c))
                r["split"] = "scored" if bucket is self.scored_ids else "sample"
                self.requests[r["case_id"]] = r
                bucket.append(r["case_id"])

    def _load_briefs(self):
        for p in sorted((self.dataset_dir / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"Campaign ID\*\*\s*`([^`]+)`", text)
            if not m:
                continue
            title = text.splitlines()[0].lstrip("# ").strip()
            tb = re.search(r"Total budget\*\*\s*USD\s*([\d,\.]+)", text)
            ta = re.search(r"Testing allowance\*\*\s*Up to USD\s*([\d,\.]+)", text)
            self.briefs[m.group(1)] = Brief(
                campaign_id=m.group(1), brand_title=title, text=text,
                total_budget=float(tb.group(1).replace(",", "")) if tb else None,
                testing_allowance=float(ta.group(1).replace(",", "")) if ta else None,
                path=str(p.relative_to(self.dataset_dir.parent)).replace("\\", "/"),
            )

    # ------------------------------------------------------------- accessors
    def case_scopes(self, case_id: str) -> list[dict]:
        return list(self.scopes_by_case.get(case_id, []))

    def case_deliveries(self, case_id: str) -> list[dict]:
        out = []
        for s in self.case_scopes(case_id):
            out.extend(self.deliveries_by_scope.get(s["scope_id"], []))
        return out


def is_non_authoritative(defn: str | None) -> bool:
    if not defn:
        return False
    d = defn.lower()
    return any(re.search(p, d) for p in NON_AUTHORITATIVE_PATTERNS)
