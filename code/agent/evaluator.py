"""Independent checks of the generated plans, plus the two report files."""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import date

from .data import DataStore
from .metrics import build_pairs

HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _own_history(store: DataStore, req: dict, ad_id: str, scope_id: str) -> tuple[float, int]:
    """Spend and outcomes from this ad's own deliveries, rebuilt from the raw rows."""
    spend = 0.0
    outcomes = 0
    for d in store.deliveries_by_scope.get(scope_id, []):
        if d["ad_id"] != ad_id or d["delivery_date"] > req["as_of"]:
            continue
        best = None
        for r in store.outcomes_by_delivery.get(d["delivery_id"], []):
            if r["event"] != req["success_event"] or r["reported_on"] > req["as_of"]:
                continue
            if best is None or r["reported_on"] >= best["reported_on"]:
                best = r
        if best is None or best["count"] is None:
            continue
        spend += d["spend_usd"]
        outcomes += int(best["count"])
    return round(spend, 2), outcomes


def _known_source_ids(store: DataStore) -> set[str]:
    ids = set(store.delivery_by_id) | set(store.ads) | set(store.scope_by_id)
    ids |= set(store.ad_limit_by_id)
    ids |= set(store.video_segment_by_id)
    ids |= set(store.ab_tests_by_comparison)
    for reports in store.outcomes_by_delivery.values():
        ids |= {r["report_id"] for r in reports}
    for reports in store.secondary_by_delivery.values():
        ids |= {r["report_id"] for r in reports}
    return ids


def evaluate_case(store: DataStore, req: dict, plan: dict, known_ids: set[str]) -> tuple[str, list[str]]:
    case_id = req["case_id"]
    problems: list[str] = []
    notes: list[str] = []

    for key in HEADER:
        if key not in plan:
            problems.append(f"missing column {key}")
    for key in ("allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"):
        if not isinstance(plan.get(key), list):
            problems.append(f"{key} is not a list")

    budget = _num(req["budget_usd"]) or 0.0
    allocations = plan["allocations_json"] if isinstance(plan["allocations_json"], list) else []
    unallocated = _num(plan["unallocated_budget_usd"])
    total = sum(_num(a.get("allocation_usd")) or 0 for a in allocations)
    if unallocated is None:
        problems.append("unallocated_budget_usd missing")
    elif abs(total + unallocated - budget) > 0.01:
        problems.append(f"budget does not reconcile: {total}+{unallocated} != {budget}")

    pairs = {(p.ad_id, p.scope_id): p for p in build_pairs(store, req)}
    case_scopes = {s["scope_id"] for s in store.scopes_by_case.get(case_id, [])}
    scope_used: dict[str, float] = defaultdict(float)
    for alloc in allocations:
        ad = alloc.get("ad_variant_id")
        scope_id = (alloc.get("scope") or {}).get("scope_id")
        amount = _num(alloc.get("allocation_usd"))
        if ad is None or scope_id is None or amount is None:
            problems.append("allocation missing ad, scope or amount")
            continue
        if scope_id not in case_scopes:
            problems.append(f"allocation uses non-case scope {scope_id}")
            continue
        scope = store.scope_by_id[scope_id]
        if not scope["eligible"]:
            problems.append(f"allocation uses ineligible scope {scope_id}")
        ad_row = store.ads.get(ad)
        if ad_row is None or ad_row["ad_source"] != "campaign" or ad_row["campaign_id"] != req["campaign_id"]:
            problems.append(f"allocation funds non-client ad {ad}")
        pair = pairs.get((ad, scope_id))
        if pair is None:
            problems.append(f"allocation has no delivery evidence for {ad} in {scope_id}")
            continue
        if not pair.secondary_ok:
            problems.append(f"allocation funds {ad} whose secondary metric does not pass")
        if not pair.primary_ok:
            problems.append(f"allocation funds {ad} whose primary metric is not confirmed")
        scope_used[scope_id] += amount
    for scope_id, used in scope_used.items():
        cap = store.scope_by_id[scope_id]["max_spend_usd"]
        if cap is not None and used > cap + 0.01:
            problems.append(f"scope {scope_id} over its ${cap:g} cap")
    for alloc in allocations:
        pair = pairs.get((alloc["ad_variant_id"], alloc["scope"]["scope_id"]))
        if pair and pair.ad_cap_usd is not None and (alloc["allocation_usd"] or 0) > pair.ad_cap_usd + 0.01:
            problems.append(f"{pair.ad_id} over its ad-specific cap")

    # Full-booking projections must come from the ad's own history, never a scope total.
    for pair in pairs.values():
        if pair.projected_outcomes is None or pair.booking_price_usd is None:
            continue
        own_spend, own_outcomes = _own_history(store, req, pair.ad_id, pair.scope_id)
        if own_spend <= 0 or own_outcomes <= 0:
            problems.append(f"projection for {pair.ad_id} has no own history")
            continue
        expected = int(pair.booking_price_usd * own_outcomes / own_spend)
        if (
            expected != pair.projected_outcomes
            or abs(own_spend - pair.spend_usd) > 0.01
            or own_outcomes != pair.qualifying_outcomes
        ):
            problems.append(
                f"projection for {pair.ad_id} in {pair.scope_id} does not use its own "
                f"${own_spend:.2f} spend and {own_outcomes} outcomes"
            )

    for metric in plan["decision_metrics_json"]:
        key = (metric.get("ad_variant_id"), (metric.get("scope") or {}).get("scope_id"))
        pair = pairs.get(key)
        if pair is None:
            problems.append(f"decision metric cites unknown pair {key}")
            continue
        primary = metric.get("primary") or {}
        if pair.primary_value is not None and primary.get("value") is not None:
            if abs((_num(primary["value"]) or 0) - pair.primary_value) > 0.02:
                problems.append(f"primary value mismatch for {key}")
        secondary = metric.get("secondary") or {}
        if secondary.get("meets_limit") != pair.meets_limit and pair.secondary_status != "partial_window":
            problems.append(f"secondary limit flag mismatch for {key}")

    refs = plan["evidence_refs_json"]
    if not refs:
        problems.append("no evidence references")
    for ref in refs:
        if ref.get("source_id") not in known_ids and ref.get("source_id") != case_id:
            problems.append(f"evidence cites unknown source {ref.get('source_id')}")
    for comp in plan["comparisons_json"]:
        if comp.get("status") == "analyzed":
            if comp.get("comparison_id") not in store.ab_tests_by_comparison:
                problems.append("analyzed comparison has unknown id")
            if not comp.get("arms"):
                problems.append("analyzed comparison has no arms")
        elif comp.get("status") == "proposed":
            if comp.get("comparison_id") is not None:
                problems.append("proposed comparison has non-null id")
            if not comp.get("decision_rule"):
                problems.append("proposed comparison has no decision rule")
            if "estimated_cost_usd" in comp and "fits_budget" not in comp:
                problems.append("proposed test has cost but no fits_budget")
        else:
            problems.append("comparison status is neither analyzed nor proposed")
    if not plan["rationale"]:
        problems.append("empty rationale")

    if problems:
        return "FAIL", problems
    if notes:
        return "PASS WITH NOTES", notes
    return "PASS", ["budget, eligibility, caps, metrics and citations check out"]


def write_reports(store: DataStore, results: list[tuple[str, str, list[str]]], out_dir: str, elapsed: float):
    os.makedirs(out_dir, exist_ok=True)
    counts = defaultdict(int)
    for _, verdict, _ in results:
        counts[verdict] += 1

    lines = [
        "# Evaluation report",
        "",
        "The evaluator reruns the metric reconstruction from the raw reports at each `as_of` cutoff and",
        "checks every generated plan: budget reconciliation, scope eligibility, scope and ad spend caps,",
        "primary/secondary values against the source records, citation IDs, and comparison structure.",
        "",
        f"- Cases judged: {len(results)}",
        f"- PASS: {counts['PASS']}",
        f"- PASS WITH NOTES: {counts['PASS WITH NOTES']}",
        f"- FAIL: {counts['FAIL']}",
        f"- Runtime: {elapsed:.1f}s",
        "",
        "## Verdicts",
        "",
        "| case_id | verdict | reason |",
        "| --- | --- | --- |",
    ]
    for case_id, verdict, reasons in results:
        reason = "; ".join(reasons).replace("|", "/")
        if len(reason) > 300:
            reason = reason[:297] + "..."
        lines.append(f"| {case_id} | {verdict} | {reason} |")
    with open(os.path.join(out_dir, "evaluation.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")

    requests = len(results)
    usage = [
        "# Token usage and cost report",
        "",
        "Run: full scored set used for the submitted `output.csv`.",
        "",
        "## Model calls",
        "",
        "| provider | model | calls | input tokens | output tokens |",
        "| --- | --- | --- | --- | --- |",
        "| none (deterministic Python agent) | none | 0 | 0 | 0 |",
        "",
        "The agent makes no model calls. Every plan is derived from the kickoff SQLite reports and CSVs",
        "with deterministic rules: metric reconstruction at the cutoff, greedy allocation under the scope",
        "and ad caps, creative review of copy and video segments, and comparison analysis. The run is",
        "therefore reproducible and free of token cost.",
        "",
        "## Totals",
        "",
        f"- Requests in the run: {requests}",
        "- Model calls: 0",
        "- Total tokens: 0",
        f"- Average tokens per request: 0",
        "- Estimated total cost: USD 0.00",
        "- Estimated cost per request: USD 0.00",
        "",
        "## Notes on reproducibility",
        "",
        "Output is deterministic except for dictionary ordering, which is stable in Python 3.7+.",
        "No API keys or credentials are used or stored.",
    ]
    with open(os.path.join(out_dir, "usage_report.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(usage) + "\n")
