# Campaign budget allocation agent

A deterministic Python agent that answers marketing budget requests: which ads to fund, in which placements, and how
to split the budget. Each answer comes with the metrics behind it, the evidence it cites, any creative change or A/B
test worth running, and a plain-language rationale. Spend that the evidence does not support is left unallocated,
with a note on what would change that.

Built for the HackerRank Orchestrate (December 2026) challenge, "Are the Campaigns Working?". The challenge dataset is
not included here; get it from the official challenge repository.

## How it works

For each request, `code/agent/` runs the same pipeline:

1. **Parse** the request: budget, objective, secondary limit, cutoff date and request-specific rules (`parse_request.py`, `parse_notes.py`).
2. **Resolve evidence** as of the cutoff: the latest report wins, a null count is pending, and limits apply from their effective date (`evidence.py`, `data.py`).
3. **Check eligibility**: scope eligibility, caps, ad limits, signed placement sign-offs and secondary-metric limits (`engine.py`, `creative.py`).
4. **Allocate** greedily by the client's objective within every cap (`engine.py`, `options.py` for fixed booking options).
5. **Analyse and propose tests**: completed A/B tests visible at the cutoff, and one proposed test with cost and timing when asked (`comparisons.py`).
6. **Write** the row: allocations, metrics, creative recommendations, comparisons, evidence references and rationale (`planner.py`, `output.py`), plus a per-case trace (`trace.py`).

No language model runs at any point: every number, eligibility decision and sentence comes from code and templates,
so the same input always gives the same output. A few recorded judgments made during development (visual sign-off
reviews, peer-creative ideas and creative edits) are kept as JSON in `code/agent/`.

## Setup

Python 3.11 or later. Only the tests need a package:

```bash
pip install -r code/requirements.txt
```

Put the challenge's `dataset/` folder next to `code/`, or point `ORCH_DATASET` at it.

## Usage

| Task | Command |
|---|---|
| Run all requests (writes `output.csv` and `code/traces/`) | `python code/main.py` |
| Use a dataset elsewhere | `python code/main.py --dataset /path/to/dataset --out output.csv` |
| Check every output row against the evidence | `python code/evaluation/main.py --csv output.csv` |
| Compare with the published sample answers | `python code/evaluation/samples.py` |
| Run the tests | `python -m pytest code/tests -q` |
| Inspect one case's evidence and plan | `python code/tools/inspect_case.py case_642 --plan` |
