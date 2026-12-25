# Campaign Budget Allocation Agent

A deterministic decision engine for marketing budget requests. Given a client's request and the campaign evidence
available at a cutoff date, it decides **which ads to fund, in which placements, and how much each gets**, and explains why.

Every answer is backed by cited records. Budget that the evidence does not support is left unallocated, with a note
on what new evidence would change the decision.

> Built for the HackerRank Orchestrate (December 2026) challenge, *"Are the Campaigns Working?"*.
> The challenge dataset is not included; get it from the official challenge repository.

---

## Highlights

- **Deterministic.** No language model runs at any point. The same input always gives the same output, byte for byte.
- **Evidence-first.** Only data reported on or before the request's cutoff counts. Every claim cites its source records.
- **Safe by default.** Ads with pending, missing or out-of-limit evidence are not funded, and the money is held back rather than guessed with.
- **Explainable.** Each decision comes with metrics, a plain-language rationale and a step-by-step JSON trace.
- **Independently checked.** A separate evaluator re-derives the facts from the raw data instead of reusing the engine's logic.
- **No dependencies.** It runs on the Python standard library. `pytest` is needed only for the tests.

## Results on the challenge data

| Check | Result |
|---|---|
| Scored requests answered | 500 / 500 |
| Evaluator verdicts | 500 PASS, 0 WARN, 0 FAIL |
| Published sample answers matched (allocation and unallocated budget) | 37 / 37 |
| Tests | 121 passing |
| Full run time | about 1 second |

---

## How it works

Each request goes through the same pipeline:

```
request ─► parse ─► resolve evidence ─► check eligibility ─► allocate ─► analyse tests ─► write row + trace
```

| Stage | What happens | Module |
|---|---|---|
| **Parse** | Reads the budget, objective, secondary-metric limit, cutoff date and any request-specific rules | `parse_request.py`, `parse_notes.py` |
| **Resolve evidence** | Picks the latest report visible at the cutoff. A null count means *pending*. Limits apply from their effective date | `evidence.py`, `data.py` |
| **Check eligibility** | Scope eligibility, spend caps, per-ad limits, placement sign-offs and secondary-metric limits | `engine.py`, `creative.py` |
| **Allocate** | Funds eligible options greedily by the client's objective, within every cap. Fixed booking options are handled separately | `engine.py`, `options.py` |
| **Analyse tests** | Reads completed A/B tests visible at the cutoff and, when asked, proposes one new test with its cost and timing | `comparisons.py` |
| **Write** | Builds the output row (allocations, metrics, creative recommendations, comparisons, evidence and rationale) and a per-case trace | `planner.py`, `output.py`, `trace.py` |

Some judgments were recorded once during development and are applied by fixed rules at run time:
- visual sign-off reviews of ad images and video frames;
- ideas borrowed from peer creatives;
- edits for explicit creative requests.

They are stored as plain JSON in `code/agent/`.

---

## Project structure

```
code/
├── main.py                 # Entry point: runs every request, writes output.csv and traces
├── requirements.txt
├── agent/                  # The decision engine
│   ├── data.py             # Loads the SQLite / CSV dataset
│   ├── parse_request.py    # Request parsing
│   ├── parse_notes.py      # Request-specific rules
│   ├── evidence.py         # As-of evidence resolution
│   ├── metrics.py          # Metric calculations
│   ├── engine.py           # Eligibility and allocation
│   ├── options.py          # Fixed booking options
│   ├── creative.py         # Creative sign-off and recommendations
│   ├── comparisons.py      # A/B test analysis and proposals
│   ├── planner.py          # Assembles each decision and its rationale
│   ├── output.py           # CSV writer
│   ├── trace.py            # Per-case JSON traces
│   └── *.json              # Recorded creative reviews, ideas and edits
├── evaluation/
│   ├── main.py             # Independent evaluator: one verdict per case
│   └── samples.py          # Compares against the published sample answers
├── tests/                  # pytest suite
└── tools/
    └── inspect_case.py     # Prints every evidence row behind one case
```

---

## Getting started

**Requirements:** Python 3.11 or later.

```bash
git clone <this-repo-url>
cd <repo-folder>
pip install -r code/requirements.txt    # installs pytest, used only by the tests
```

Place the challenge's `dataset/` folder next to `code/`, or point the `ORCH_DATASET` environment variable at it.

### Usage

| Task | Command |
|---|---|
| Answer all requests (writes `output.csv` and `code/traces/`) | `python code/main.py` |
| Use a dataset stored elsewhere | `python code/main.py --dataset /path/to/dataset --out output.csv` |
| Answer only some cases | `python code/main.py --cases case_100 case_101` |
| Run on the sample requests | `python code/main.py --split sample` |
| Evaluate an output file | `python code/evaluation/main.py --csv output.csv` |
| Compare with the sample answers | `python code/evaluation/samples.py` |
| Run the tests | `python -m pytest code/tests -q` |
| Inspect one case and its plan | `python code/tools/inspect_case.py case_642 --plan` |

---

## Output format

One row per request, with these columns:

| Column | Contents |
|---|---|
| `case_id` | Request identifier |
| `allocations_json` | Funded scope and ad pairs with amounts |
| `unallocated_budget_usd` | Budget deliberately left unspent |
| `decision_metrics_json` | Spend, outcomes, primary metric and secondary metric for each considered option, with their status |
| `creative_recommendations_json` | Creative changes or sign-off notes, when relevant |
| `comparisons_json` | Completed A/B test readings and any proposed test, with cost and timing |
| `evidence_refs_json` | The source records behind each claim |
| `rationale` | A plain-language explanation of the decision |

Each case also gets a JSON trace in `code/traces/`. It lists every lookup the engine made, the records returned and
the reasons for each decision.

## Evaluation

`code/evaluation/main.py` checks every row against the raw evidence, using its own as-of logic rather than the engine's:

- **schema** and **coverage**: valid columns and JSON, every case exactly once;
- **reconcile**: allocations plus unallocated budget equal the budget, with no negative amounts;
- **eligibility** and **caps**: the funded scope and ad are valid and every limit is respected;
- **evidence** and **provenance**: funded options have confirmed outcomes within the secondary limit, and every
  citation exists, belongs to the case and is dated on or before the cutoff;
- **metrics** and **narrative**: the reported numbers match a recomputation, and the rationale names every funded ad.

Any failed hard check gives the case a **FAIL**. A case with only minor issues gets a **WARN**. Otherwise it gets a **PASS**.
