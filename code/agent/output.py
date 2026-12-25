"""Assemble output rows in the exact published contract and write output.csv.

Header (exact order) and cell rules (problem_statement.md, SUBMISSION.md):
UTF-8, LF line endings, compact single-line JSON arrays of objects in every *_json
cell, `[]` for empty, `null` for pending/undefined, numeric `0` for measured zero.
"""
from __future__ import annotations

import csv
import io
import json

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = [c for c in HEADER if c.endswith("_json")]


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def to_csv_row(row: dict) -> dict:
    out = {}
    for c in HEADER:
        v = row[c]
        if c in JSON_COLS:
            assert isinstance(v, list) and all(isinstance(x, dict) for x in v), f"{c} must be a list of objects"
            out[c] = dumps(v)
        elif c == "unallocated_budget_usd":
            out[c] = num_str(v)
        else:
            out[c] = str(v).replace("\r\n", " ").replace("\n", " ")
    return out


def num_str(v) -> str:
    f = float(v)
    return str(int(f)) if f.is_integer() else f"{f:.2f}".rstrip("0").rstrip(".")


def write_csv(rows: list[dict], path) -> None:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=HEADER, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    w.writeheader()
    for r in rows:
        w.writerow(to_csv_row(r))
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(buf.getvalue())
