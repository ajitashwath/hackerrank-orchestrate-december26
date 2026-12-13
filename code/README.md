# Campaign allocation agent

Deterministic Python agent that builds one media plan per request in
`dataset/marketing_requests.csv`, then evaluates every plan.

## Setup

Python 3.10 or newer, standard library only. No API keys and no model calls.

```bash
python code/main.py
```

The run reads `dataset/` and writes:

- `output.csv` at the repository root
- `code/evaluation/evaluation.md` (one verdict per case)
- `code/evaluation/usage_report.md` (model calls, tokens, cost)

Other useful flags: `--requests dataset/sample_marketing_requests.csv`,
`--out /tmp/sample.csv`, `--limit 10`.

`main.py` looks for `dataset/` beside the repository root first, then beside
`main.py` itself. The same command therefore also works when `code.zip` is
unzipped on its own next to a `dataset/` folder.

## How the agent works

1. **Retrieve** (`agent/data.py`). Load the requests, scopes, ads, deliveries,
   outcome snapshots, secondary reports, ad limits, completed tests and video
   segments once into memory.
2. **Reconstruct metrics** (`agent/metrics.py`). For every ad × scope pair, use
   the newest snapshot published on or before `as_of`. A null count with a
   future `settles_on` stays `pending`; a null numerator is never zero. Pool the
   reviewed cohort for the secondary rate and apply the request operator/limit.
   Cost per outcome, net contribution (outcomes × value − spend) and confirmed
   outcome counts follow the request objective. When the request offers
   full-budget alternatives, the signed per-order contribution comes from the
   `ad_limits` terms text and the reservation price from the ad cap. Projected
   outcomes are the reservation price times the ad's historical outcomes per
   ad dollar, rounded down; net value subtracts the incentive and the
   reservation price.
3. **Allocate** (`agent/planner.py`). Rank pairs that are in an eligible scope,
   have a confirmed primary metric and pass the secondary limit. Fill greedily
   up to the scope cap, the ad-specific cap and the budget. The rest stays in
   `unallocated_budget_usd`.
4. **Creative review** (`agent/creative.py`). For funded video ads, compare CTA
   clicks per 100 playbacks in the opening window against later windows and
   propose an opening edit with the exact timestamp. For stills, cite the copy
   line and CTA. Peer copy is used only as an idea, never as a benchmark.
5. **Comparisons** (`agent/planner.py`). Analyze completed tests whose deliveries
   belong to the case scopes or the campaign, reporting spend, outcomes, cost
   per outcome and the secondary rate for each arm. When more evidence would help
   (unused budget, a zero budget, or a test request), propose a test with arms,
   what changes, what stays fixed, and the decision rule. Test prices in the
   request are doubled into `estimated_cost_usd` and checked against the balance.
6. **Evidence** (`agent/planner.py`). Every plan cites the case, its scopes, the
   deliveries, the outcome and secondary report IDs, ad limits and the creative
   or comparison records used.

`python code/main.py` is the single generation path: it reads the dataset, runs
the whole pipeline and writes `output.csv`. The evaluator is a second, optional
check on the file that path produced.

The evaluator (`agent/evaluator.py`) independently rebuilds the metrics and
checks header, case coverage, budget reconciliation, scope eligibility,
scope and ad caps, secondary-limit compliance, metric values, citation IDs and
comparison structure. For each full-booking projection it also rebuilds the
ad's own spend and outcome totals from the raw delivery rows and recomputes the
projection, so a scope total cannot pass the check. Verdicts are written per
case.

## Reproducibility

The pipeline is deterministic and uses no model, so it has no token cost and
produces the same `output.csv` on every run. `evaluation/usage_report.md`
records the zero model calls and zero tokens.
