"""Developer tool: print every evidence row for a case plus the agent's decision.

    python code/tools/inspect_case.py case_43 [--plan]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.data import Store  # noqa: E402


def show(store: Store, cid: str, plan: bool):
    r = store.requests[cid]
    print(f"######## {cid} {r['campaign_id']} as_of={r['as_of']} dl={r['decision_deadline']} ${r['budget_usd']} "
          f"{r['objective']} ov={r['outcome_value_usd']} inc={r['incentive_cost_usd']} {r['success_event']} "
          f"{r['secondary_metric']}{r['secondary_operator']}{r['secondary_limit_pct']}")
    print("Q:", r["question"])
    for s in store.case_scopes(cid):
        print(f" SCOPE {s['scope_id']} {s['region']} | {s['audience']} | {s['platform']}/{s['channel']}/{s['os']}/{s['language']}/{s['age_band']} elig={s['eligible']} cap={s['max_spend_usd']}")
        for l in store.limits_by_scope.get(s["scope_id"], []):
            print(f"   LIMIT {l['limit_id']} {l['ad_id']} max={l['max_spend_usd']} rc={l['remaining_capacity']} eff={l['effective_on']} rep={l['reported_on']} :: {l['reason']}")
        for d in store.deliveries_by_scope.get(s["scope_id"], []):
            print(f"   DELIV {d['delivery_id']} {d['ad_id']} {d['delivery_date']} imp={d['impressions']} clk={d['clicks']} int={d['interactions']} vs={d['video_starts']} spend={d['spend_usd']}")
            for o in sorted(store.outcomes_by_delivery[d["delivery_id"]], key=lambda o: o["reported_on"]):
                print(f"     OUT {o['report_id']} {o['stage']} {o['event']}={o['count']} rep={o['reported_on']} set={o['settles_on']} {('// ' + o['measurement_definition']) if o['measurement_definition'] else ''}")
            for x in store.secondary_by_delivery[d["delivery_id"]]:
                print(f"     SEC {x['report_id']} {x['metric']} {x['numerator']}/{x['denominator']} w={x['window_days']} rep={x['reported_on']} set={x['settles_on']}")
            for a in store.ab_by_delivery[d["delivery_id"]]:
                print(f"     AB {a['comparison_id']} {a['arm_id']} rep={a['reported_on']}\n        AM: {a['assignment_method']}\n        CE: {a['changed_element']}\n        HF: {a['held_fixed']}")
            for g in store.segments_by_delivery[d["delivery_id"]]:
                print(f"     SEG {g['segment_report_id']} {g['segment_start_ms']}-{g['segment_end_ms']}ms {g['playbacks_at_start']}->{g['playbacks_at_end']} cta={g['cta_clicks']} rep={g['reported_on']}")
    ads = sorted({d["ad_id"] for d in store.case_deliveries(cid)} | {a for a in __import__('re').findall(r'ad_\d+', r['question'])})
    for a in ads:
        ad = store.ads.get(a)
        if ad:
            print(f" AD {a} [{ad['ad_source']}/{ad['brand']}] cta={ad['cta']!r} media={ad['media_path']!r}\n    copy={ad['ad_copy']!r}")
    for ref in __import__('re').findall(r'delivery_\d+', r['question']):
        d = store.deliveries.get(ref)
        if d and d['scope_id'] not in {s['scope_id'] for s in store.case_scopes(cid)}:
            s = store.scopes[d['scope_id']]
            print(f" REF {ref} scope={d['scope_id']} case={s['case_id']} {s['region']} {s['audience']} ad={d['ad_id']} spend={d['spend_usd']} date={d['delivery_date']}")
            for o in store.outcomes_by_delivery[ref]:
                print(f"     OUT {o['report_id']} {o['stage']} {o['event']}={o['count']} rep={o['reported_on']} {o['measurement_definition'] or ''}")
            for x in store.secondary_by_delivery[ref]:
                print(f"     SEC {x['report_id']} {x['metric']} {x['numerator']}/{x['denominator']} rep={x['reported_on']}")
    if plan:
        from agent.planner import plan_case
        row, tr = plan_case(store, cid)
        print("PLAN alloc:", json.dumps(row["allocations_json"]), "unalloc:", row["unallocated_budget_usd"])
        print("PLAN rationale:", row["rationale"])


if __name__ == "__main__":
    st = Store.load()
    plan = "--plan" in sys.argv
    for c in [a for a in sys.argv[1:] if a.startswith("case_")]:
        show(st, c, plan)
        print()
