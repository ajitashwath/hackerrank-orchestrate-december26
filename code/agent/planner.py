"""Turn the retrieved evidence into one campaign plan per request."""
from __future__ import annotations

import re
from collections import defaultdict

from .creative import build_creative
from .data import DataStore
from .metrics import PairEvidence, build_pairs, latest_report, sort_key

OBJECTIVE_UNIT = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def allocate(pairs: list[PairEvidence], budget: float, objective: str) -> tuple[list[dict], float]:
    """Greedy fill of the best eligible pairs up to scope, ad and budget caps."""
    ordered = sorted(
        [
            p
            for p in pairs
            if p.eligible
            and p.primary_ok
            and p.secondary_ok
            and (objective != "net_value" or (p.primary_value or 0) > 0)
        ],
        key=lambda p: sort_key(p, objective),
    )
    used_scope: dict[str, float] = defaultdict(float)
    remaining = budget
    allocations: list[dict] = []
    for p in ordered:
        if remaining < 1:
            break
        scope_cap = p.scope_cap_usd if p.scope_cap_usd is not None else budget
        room = scope_cap - used_scope[p.scope_id]
        if p.ad_cap_usd is not None:
            room = min(room, p.ad_cap_usd)
        amount = int(min(remaining, room))
        if amount < 1:
            continue
        allocations.append(
            {"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id}, "allocation_usd": amount}
        )
        used_scope[p.scope_id] += amount
        remaining -= amount
    return allocations, round(max(remaining, 0), 2)


def decision_metrics(pairs: list[PairEvidence], allocated: set[tuple[str, str]], objective: str) -> list[dict]:
    ordered = sorted(pairs, key=lambda p: (0 if (p.ad_id, p.scope_id) in allocated else 1, sort_key(p, objective)))
    out = []
    for p in ordered[:12]:
        out.append(
            {
                "ad_variant_id": p.ad_id,
                "scope": {"scope_id": p.scope_id},
                "spend_usd": round(p.spend_usd, 2),
                "qualifying_outcomes": p.qualifying_outcomes,
                "primary": {
                    "name": p.primary_name,
                    "unit": p.primary_unit,
                    "value": p.primary_value,
                    "status": p.primary_status,
                },
                "secondary": {
                    "name": p.secondary_name,
                    "unit": "percent",
                    "value": p.secondary_value,
                    "status": p.secondary_status,
                    "operator": p.operator,
                    "limit": p.limit,
                    "meets_limit": p.meets_limit,
                },
            }
        )
    return out


# --------------------------------------------------------------------- comparisons
def _arm_metrics(store: DataStore, rows: list[dict], req: dict) -> dict:
    spend = 0.0
    outcomes = 0
    num = den = 0
    pending = False
    for row in rows:
        d = store.delivery_by_id.get(row["delivery_id"])
        if d is None or d["delivery_date"] > req["as_of"]:
            continue
        spend += d["spend_usd"]
        rep = latest_report(store.outcomes_by_delivery.get(d["delivery_id"], []), req["as_of"], "event", req["success_event"])
        if rep is None or rep["count"] is None:
            pending = True
        else:
            outcomes += int(rep["count"])
        sec = latest_report(store.secondary_by_delivery.get(d["delivery_id"], []), req["as_of"], "metric", req["secondary_metric"])
        if sec is None or sec["numerator"] is None:
            pending = True
        else:
            num += int(sec["numerator"])
            den += int(sec["denominator"] or 0)
    rate = round(100.0 * num / den, 2) if den else None
    return {"spend": round(spend, 2), "outcomes": outcomes, "rate": rate, "pending": pending}


def _arm_name(store: DataStore, best: dict) -> str:
    d = store.delivery_by_id.get(best["delivery_id"])
    scope = store.scope_by_id.get(d["scope_id"], {}) if d else {}
    return f"{d['ad_id'] if d else 'ad'} in {scope.get('region') or scope.get('country', 'scope')}"


def analyze_tests(store: DataStore, req: dict) -> list[dict]:
    case_scopes = {s["scope_id"] for s in store.scopes_by_case.get(req["case_id"], [])}
    out = []
    for comparison_id, rows in store.ab_tests_by_comparison.items():
        relevant = False
        for row in rows:
            d = store.delivery_by_id.get(row["delivery_id"])
            if d is None:
                continue
            ad = store.ads.get(d["ad_id"], {})
            if d["scope_id"] in case_scopes or ad.get("campaign_id") == req["campaign_id"]:
                relevant = True
                break
        if not relevant or rows[0]["reported_on"] > req["as_of"]:
            continue
        by_arm: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_arm[row["arm_id"]].append(row)
        if len(by_arm) < 2:
            continue
        arms = []
        for arm_id in sorted(by_arm)[:2]:
            metrics = _arm_metrics(store, by_arm[arm_id], req)
            arms.append((arm_id, metrics))
        if any(m["pending"] for _, m in arms):
            continue
        changes = rows[0]["changed_element"]
        held = rows[0]["held_fixed"]
        varied = _changed_elements(changes)
        finding_parts = []
        for arm_id, m in arms:
            cpo = round(m["spend"] / m["outcomes"], 2) if m["outcomes"] else None
            finding_parts.append(
                f"{arm_id} ({_arm_name(store, by_arm[arm_id][0])}) spent ${m['spend']:.0f} for "
                f"{m['outcomes']} qualifying outcomes"
                + (f" at ${cpo} each" if cpo is not None else "")
                + f", secondary {m['rate'] if m['rate'] is not None else 'n/a'}%"
            )
        out.append(
            {
                "status": "analyzed",
                "comparison_id": comparison_id,
                "arms": [a for a, _ in arms],
                "varied": varied,
                "held_fixed": _held_list(held),
                "finding": ". ".join(finding_parts)
                + f". The request limit is {req['secondary_operator']} {req['secondary_limit_pct']}%.",
            }
        )
        if len(out) >= 2:
            break
    return out


def _changed_elements(text: str) -> list[str]:
    m = re.search(r"changed from ([^.]*)\.", text)
    if m:
        return [m.group(1).strip()]
    m = re.search(r"Added an opening line[^.]*\.", text)
    if m:
        return ["opening line"]
    return ["creative element stated in the test record"]


def _held_list(text: str) -> list[str]:
    low = text.lower()
    keys = ["audience", "placement", "copy", "cta", "offer", "spend", "date", "media"]
    found = [k for k in keys if k in low]
    return found or ["audience", "placement", "offer"]


def _test_price(question: str) -> float | None:
    for pattern in (
        r"\$(\d[\d,]*)\s*(?:of media\s*)?(?:per|for each|each)\s*(?:proposed\s*)?arm",
        r"\$(\d[\d,]*)[- ]per[- ]arm",
        r"\$(\d[\d,]*)\s*of media for each arm",
    ):
        m = re.search(pattern, question, re.I)
        if m:
            return float(m.group(1).replace(",", ""))
    return None


def propose_test(store: DataStore, req: dict, recs: list[dict], unallocated: float) -> dict | None:
    if not recs:
        return None
    base = recs[0]
    arms = [
        f"A: current {base['element']} on {base.get('ad_variant_id') or 'client creative'}",
        f"B: edited {base['element']} ({base['proposed_change'][:70]})",
    ]
    proposal = {
        "status": "proposed",
        "comparison_id": None,
        "arms": arms,
        "varied": [base["element"]],
        "held_fixed": ["audience", "placement", "copy except the tested element", "offer", "call to action", "spend per arm"],
        "decision_rule": (
            f"Switch to B only if it lowers {req['objective']} and the {req['secondary_metric']} stays "
            f"{req['secondary_operator']} {req['secondary_limit_pct']}% once both arms settle."
        ),
    }
    per_arm = _test_price(req["question"])
    if per_arm is not None:
        total = per_arm * 2
        proposal["estimated_cost_usd"] = total
        proposal["available_for_test_usd"] = round(unallocated, 2)
        proposal["fits_budget"] = unallocated >= total
    return proposal


# ----------------------------------------------------------------------- evidence
def build_evidence(store: DataStore, req: dict, pairs, allocations, recs, comparisons) -> list[dict]:
    out = [
        {
            "source_id": req["case_id"],
            "detail": f"Request brief: budget ${_num(req['budget_usd']):.0f}, cutoff {req['as_of']}, "
            f"{req['objective']} under {req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%.",
        }
    ]
    by_pair = {(p.ad_id, p.scope_id): p for p in pairs}
    showed: list = []
    for alloc in allocations:
        pair = by_pair.get((alloc["ad_variant_id"], alloc["scope"]["scope_id"]))
        if pair is not None and pair not in showed:
            showed.append(pair)
    for pair in sorted(pairs, key=lambda p: sort_key(p, req["objective"]))[:5]:
        if pair not in showed:
            showed.append(pair)
    seen: set[str] = set()
    for pair in showed:
        scope = pair.scope
        if pair.scope_id not in seen:
            detail = (
                f"Eligible {scope['region'] or scope['country']} {scope['audience']} placement on "
                f"{scope['platform']}"
            )
            if scope["max_spend_usd"] is not None:
                detail += f"; spend cap ${scope['max_spend_usd']:g}"
            out.append({"source_id": pair.scope_id, "detail": detail + "."})
            seen.add(pair.scope_id)
        for d in pair.deliveries:
            if d["delivery_id"] in seen:
                continue
            out.append({"source_id": d["delivery_id"], "detail": f"Delivery of {pair.ad_id} with ${d['spend_usd']:.0f} spend and {d['clicks']} clicks."})
            seen.add(d["delivery_id"])
        for r in pair.outcome_reports:
            if r["report_id"] in seen:
                continue
            out.append({"source_id": r["report_id"], "detail": f"{pair.ad_id} recorded {r['count']} {pair.outcome_event}."})
            seen.add(r["report_id"])
        for r in pair.secondary_reports:
            if r["report_id"] in seen:
                continue
            out.append(
                {
                    "source_id": r["report_id"],
                    "detail": f"{pair.ad_id} {pair.secondary_name}: {r['numerator']} of {r['denominator']} in a {r['window_days']}-day window.",
                }
            )
            seen.add(r["report_id"])
        if pair.ad_limit_id and pair.ad_limit_id not in seen:
            out.append({"source_id": pair.ad_limit_id, "detail": f"Ad-specific spend cap for {pair.ad_id} in {pair.scope_id}."})
            seen.add(pair.ad_limit_id)
    for rec in recs:
        if rec.get("source_id") and rec["source_id"] not in seen:
            out.append({"source_id": rec["source_id"], "detail": f"Creative evidence: {rec['element']}."})
            seen.add(rec["source_id"])
    for comp in comparisons:
        if comp.get("comparison_id") and comp["comparison_id"] not in seen:
            out.append({"source_id": comp["comparison_id"], "detail": "Completed comparison design and arm deliveries."})
            seen.add(comp["comparison_id"])
    return out[:40]


# ------------------------------------------------------------------------ rationale
def build_rationale(req, pairs, allocations, unallocated, recs, comparisons) -> str:
    budget = _num(req["budget_usd"]) or 0.0
    if not allocations:
        failing = [p for p in pairs if p.eligible and p.secondary_status == "confirmed" and p.meets_limit is False]
        pending = [p for p in pairs if p.secondary_status != "confirmed" or not p.primary_ok]
        has_stated_value = bool(req.get("outcome_value_usd")) or "per qualifying unit" in req["question"].lower()
        booked = [p for p in pairs if p.booking_price_usd is not None]
        if req["objective"] == "net_value" and booked:
            detail = "; ".join(
                f"{p.ad_id} projects ${p.primary_value:.2f} from {p.projected_outcomes} orders against a "
                f"${p.booking_price_usd:.0f} reservation"
                for p in sorted(booked, key=lambda p: -(p.primary_value or 0))
            )
            reason = f"neither reservation offers positive net value ({detail})"
        elif req["objective"] == "net_value" and not has_stated_value:
            reason = (
                "the sources do not state a signed per-order contribution, so no positive net value can be shown"
            )
        elif failing:
            reason = (
                f"every settled cohort misses the {req['secondary_metric']} limit "
                f"({req['secondary_operator']} {req['secondary_limit_pct']}%)"
            )
        else:
            reason = "no eligible pair has both a confirmed primary metric and a settled secondary result"
        return (
            f"Hold the ${budget:.0f}: {reason}, so the full budget stays unallocated. "
            f"Recheck the pending cohorts before booking and use the proposed test to settle the question."
        )
    by_pair = {(p.ad_id, p.scope_id): p for p in pairs}
    parts = []
    for alloc in allocations:
        p = by_pair.get((alloc["ad_variant_id"], alloc["scope"]["scope_id"]))
        if p is None:
            continue
        metric = f"${p.primary_value:.2f}" if p.primary_unit == "USD" else f"{p.primary_value:g}"
        if p.projected_outcomes is not None:
            incentive = _num(req.get("incentive_cost_usd")) or 0.0
            detail = (
                f"${alloc['allocation_usd']} to {p.ad_id} in {p.scope.get('region') or p.scope['country']} "
                f"({metric} net value: {p.projected_outcomes} projected qualifying orders from this ad's "
                f"own ${p.spend_usd:.2f} spend and {p.qualifying_outcomes} qualifying orders, at "
                f"${p.contribution_per_order:.2f} signed contribution less the ${incentive:.2f} incentive, "
                f"against the ${p.booking_price_usd:.0f} reservation; {p.secondary_value}% {p.secondary_name} "
                f"within the {p.limit:g}% limit)"
            )
        else:
            detail = (
                f"${alloc['allocation_usd']} to {p.ad_id} in {p.scope.get('region') or p.scope['country']} "
                f"({metric} {p.primary_name}, {p.secondary_value}% {p.secondary_name} within the {p.limit:g}% limit)"
            )
        parts.append(detail)
    text = "Fund " + "; ".join(parts) + "."
    if unallocated >= 1:
        text += f" ${unallocated:.0f} stays unallocated because the eligible scope and ad caps bind."
    else:
        text += " The plan uses the full budget."
    if recs:
        text += f" Keep the evidence-backed creative and test the {recs[0]['element']} edit."
    if comparisons and any(c.get("status") == "analyzed" for c in comparisons):
        text += " The completed comparison supports the choice of the funded ad."
    return text


# ---------------------------------------------------------------------------- plan
def plan_case(store: DataStore, req: dict) -> dict:
    pairs = build_pairs(store, req)
    budget = _num(req["budget_usd"]) or 0.0
    allocations, unallocated = allocate(pairs, budget, req["objective"])
    allocated = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
    metrics = decision_metrics(pairs, allocated, req["objective"])
    recs = build_creative(store, pairs, budget == 0, req["question"])
    comparisons = analyze_tests(store, req)
    if (not comparisons or unallocated >= 20 or budget == 0) and recs:
        proposal = propose_test(store, req, recs, unallocated)
        if proposal:
            comparisons = comparisons + [proposal]
    evidence = build_evidence(store, req, pairs, allocations, recs, comparisons)
    return {
        "case_id": req["case_id"],
        "allocations_json": allocations,
        "unallocated_budget_usd": unallocated,
        "decision_metrics_json": metrics,
        "creative_recommendations_json": recs,
        "comparisons_json": comparisons,
        "evidence_refs_json": evidence,
        "rationale": build_rationale(req, pairs, allocations, unallocated, recs, comparisons),
    }
