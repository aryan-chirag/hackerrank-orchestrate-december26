"""Campaign budget agent - entry point.

Usage (from the repository root):
    python code/main.py                      # all 500 scored requests -> ./output.csv
    python code/main.py --split sample       # 37 sample requests -> code/out/sample_output.csv
    python code/main.py --cases case_01 case_02 --split sample
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from agent.data import DEFAULT_DATASET, REPO_ROOT, Store  # noqa: E402
from agent.output import write_csv  # noqa: E402
from agent.planner import plan_case  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET))   # ORCH_DATASET, else <repo>/dataset
    ap.add_argument("--split", choices=["scored", "sample"], default="scored")
    ap.add_argument("--cases", nargs="*")
    ap.add_argument("--out")
    ap.add_argument("--traces", default=None)
    args = ap.parse_args(argv)

    t0 = time.time()
    store = Store.load(args.dataset)
    ids = store.scored_ids if args.split == "scored" else store.sample_ids
    if args.cases:
        ids = [c for c in ids if c in set(args.cases)]
    out = Path(args.out) if args.out else (REPO_ROOT / "output.csv" if args.split == "scored"
                                           else HERE / "out" / "sample_output.csv")
    traces_dir = Path(args.traces) if args.traces else (HERE / "traces" if args.split == "scored" else HERE / "out" / "sample_traces")
    out.parent.mkdir(parents=True, exist_ok=True)

    rows = []
    for cid in ids:
        row, tr = plan_case(store, cid)
        rows.append(row)
        tr.write(traces_dir)
    write_csv(rows, out)
    print(f"wrote {len(rows)} rows -> {out} in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
