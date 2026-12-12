"""Reconstruct the primary and secondary metrics for each ad x scope pair.

Snapshots are cumulative: for one delivery and event we use the newest report
that was published on or before the request's ``as_of`` cutoff. A report with a
null count and a future ``settles_on`` is treated as pending, never as zero.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from .data import DataStore


def latest_report(reports: Iterable[dict], as_of: str, key: str, value: str) -> dict | None:
    best = None
    for r in reports:
        if r[key] != value or r["reported_on"] > as_of:
            continue
        if best is None or r["reported_on"] >= best["reported_on"]:
            best = r
    return best


@dataclass
class PairEvidence:
    ad_id: str
    scope_id: str
    ad: dict
    scope: dict
    deliveries: list[dict] = field(default_factory=list)
    spend_usd: float = 0.0
    impressions: int = 0
    clicks: int = 0
    qualifying_outcomes: int = 0
    outcome_reports: list[dict] = field(default_factory=list)
    secondary_reports: list[dict] = field(default_factory=list)
    primary_name: str = "cost_per_outcome"
    primary_value: float | None = None
    primary_unit: str = "USD"
    primary_status: str = "unavailable"
    secondary_name: str = ""
    secondary_value: float | None = None
    secondary_unit: str = "percent"
    secondary_status: str = "unavailable"
    operator: str = "<="
    limit: float = 0.0
    meets_limit: bool | None = None
    outcome_event: str = ""
    ad_limit_id: str | None = None
    ad_cap_usd: float | None = None
    scope_cap_usd: float | None = None
    eligible: bool = False
    booking_price_usd: float | None = None
    contribution_per_order: float | None = None
    projected_outcomes: int | None = None

    @property
    def primary_ok(self) -> bool:
        return self.primary_status == "confirmed" and self.primary_value is not None

    @property
    def secondary_ok(self) -> bool:
        return self.secondary_status == "confirmed" and self.meets_limit is True


def unit_values(req: dict) -> tuple[float | None, dict[str, float]]:
    """Signed per-unit contribution from the column or from the request text."""
    column = _num(req.get("outcome_value_usd"))
    mapping: dict[str, float] = {}
    question = req.get("question") or ""
    pair = re.compile(
        r"\$(\d+(?:\.\d+)?)\s+per qualifying (?:unit|order)\s+for\s+(ad_\d+)\s+and\s+\$(\d+(?:\.\d+)?)\s+for\s+(ad_\d+)"
    )
    for m in pair.finditer(question):
        mapping[m.group(2)] = float(m.group(1))
        mapping[m.group(4)] = float(m.group(3))
    single = re.compile(r"\$(\d+(?:\.\d+)?)\s+per qualifying (?:unit|order)\s+for\s+(ad_\d+)")
    for m in single.finditer(question):
        mapping.setdefault(m.group(2), float(m.group(1)))
    return column, mapping


CONTRIBUTION_RE = re.compile(
    r"Contribution is \$(\d+(?:\.\d+)?) per qualifying order", re.I
)


def signed_contribution(store: DataStore, scope_id: str, ad_id: str, as_of: str):
    """Signed per-order contribution stated in the ad-limit terms at the cutoff."""
    best = None
    for lim in store.ad_limits_by_scope.get(scope_id, []):
        if lim["ad_id"] != ad_id or lim["reported_on"] > as_of:
            continue
        if (lim["effective_on"] or "") > as_of:
            continue
        m = CONTRIBUTION_RE.search(lim["reason"] or "")
        if not m:
            continue
        if best is None or (lim["effective_on"] or "") >= (best[1]["effective_on"] or ""):
            best = (float(m.group(1)), lim)
    return best


def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def build_pairs(store: DataStore, req: dict) -> list[PairEvidence]:
    as_of = req["as_of"]
    campaign_id = req["campaign_id"]
    event = req["success_event"]
    secondary_metric = req["secondary_metric"]
    operator = req["secondary_operator"] or "<="
    limit = _num(req["secondary_limit_pct"]) or 0.0
    objective = req["objective"]
    unit_value, value_by_ad = unit_values(req)

    grouped: dict[tuple[str, str], list[dict]] = {}
    for scope in store.scopes_by_case.get(req["case_id"], []):
        for d in store.deliveries_by_scope.get(scope["scope_id"], []):
            if d["delivery_date"] > as_of:
                continue
            ad = store.ads.get(d["ad_id"])
            if ad is None or ad["ad_source"] != "campaign" or ad["campaign_id"] != campaign_id:
                continue
            grouped.setdefault((d["ad_id"], d["scope_id"]), []).append(d)

    pairs: list[PairEvidence] = []
    for (ad_id, scope_id), deliveries in grouped.items():
        scope = store.scope_by_id[scope_id]
        pair = PairEvidence(
            ad_id=ad_id,
            scope_id=scope_id,
            ad=store.ads[ad_id],
            scope=scope,
            deliveries=sorted(deliveries, key=lambda d: d["delivery_date"]),
            outcome_event=event,
            primary_name=objective,
            secondary_name=secondary_metric,
            operator=">=" if operator == ">=" else "<=",
            limit=limit,
            eligible=bool(scope["eligible"]) and (scope["max_spend_usd"] is None or scope["max_spend_usd"] > 0),
            scope_cap_usd=scope["max_spend_usd"],
        )
        pair.impressions = sum(d["impressions"] for d in deliveries)
        pair.clicks = sum(d["clicks"] for d in deliveries)

        # ---- primary outcome counts (latest snapshot per delivery) -------------
        resolved_spend = 0.0
        pending = False
        missing = False
        for d in pair.deliveries:
            rep = latest_report(store.outcomes_by_delivery.get(d["delivery_id"], []), as_of, "event", event)
            if rep is None:
                missing = True
                continue
            pair.outcome_reports.append(rep)
            if rep["count"] is None:
                pending = True
                continue
            pair.qualifying_outcomes += int(rep["count"])
            resolved_spend += d["spend_usd"]
        if missing and not pending:
            pending = True
        pair.spend_usd = round(resolved_spend if not pending else sum(d["spend_usd"] for d in deliveries), 2)

        if objective == "net_value":
            pair.primary_unit = "USD"
        elif objective == "max_confirmed_outcomes":
            pair.primary_unit = "count"
        else:
            pair.primary_unit = "USD"

        # ---- ad-specific spend cap --------------------------------------------
        unit_for_cap = pair.primary_value if objective == "cost_per_outcome" else None
        cap, limit_row = store.scope_limit_usd(scope_id, ad_id, as_of, unit_for_cap)
        pair.ad_cap_usd = cap
        pair.ad_limit_id = limit_row["limit_id"] if limit_row else None

        if pending:
            pair.primary_status = "partial_window" if pair.qualifying_outcomes else "pending"
        if not pending:
            if objective == "cost_per_outcome":
                if pair.qualifying_outcomes > 0 and resolved_spend > 0:
                    pair.primary_value = round(resolved_spend / pair.qualifying_outcomes, 2)
                    pair.primary_status = "confirmed"
                else:
                    pair.primary_value = None
                    pair.primary_status = "unavailable"
            elif objective == "net_value":
                value = value_by_ad.get(ad_id, unit_value)
                if value is not None and pair.outcome_reports:
                    pair.primary_value = round(pair.qualifying_outcomes * value - resolved_spend, 2)
                    pair.primary_status = "confirmed"
                else:
                    # Full-booking alternatives state their contribution in the ad-limit
                    # terms. Project the booking's whole outcomes from the ad's history,
                    # subtract the incentive, then the reservation price.
                    terms = signed_contribution(store, scope_id, ad_id, as_of)
                    cap_usd, _ = store.scope_limit_usd(scope_id, ad_id, as_of, None)
                    price = cap_usd if cap_usd is not None else (pair.scope_cap_usd or _num(req.get("budget_usd")))
                    if terms and price and pair.spend_usd > 0 and pair.outcome_reports:
                        contribution, _lim = terms
                        incentive = _num(req.get("incentive_cost_usd")) or 0.0
                        projected = int(price * pair.qualifying_outcomes / pair.spend_usd)
                        pair.booking_price_usd = float(price)
                        pair.contribution_per_order = contribution
                        pair.projected_outcomes = projected
                        pair.primary_value = round(projected * (contribution - incentive) - float(price), 2)
                        pair.primary_status = "confirmed"
                    else:
                        pair.primary_value = None
                        pair.primary_status = "unavailable"
            else:  # max_confirmed_outcomes
                if pair.outcome_reports:
                    pair.primary_value = float(pair.qualifying_outcomes)
                    pair.primary_status = "confirmed"
                else:
                    pair.primary_status = "unavailable"

        # ---- secondary rate (pooled over the reviewed cohort) -----------------
        num = 0
        den = 0
        sec_pending = False
        sec_seen = False
        for d in pair.deliveries:
            rep = latest_report(store.secondary_by_delivery.get(d["delivery_id"], []), as_of, "metric", secondary_metric)
            if rep is None:
                sec_pending = True
                continue
            pair.secondary_reports.append(rep)
            if rep["numerator"] is None:
                sec_pending = True
                continue
            num += int(rep["numerator"])
            den += int(rep["denominator"] or 0)
            sec_seen = True
        if den > 0:
            value = round(100.0 * num / den, 2)
            meets = (value <= limit) if pair.operator == "<=" else (value >= limit)
        else:
            value = None
            meets = None
        if sec_pending and not sec_seen:
            pair.secondary_value = None
            pair.secondary_status = "pending"
            pair.meets_limit = None
        elif sec_pending:
            pair.secondary_value = value
            pair.secondary_status = "partial_window"
            pair.meets_limit = meets
        elif den > 0:
            pair.secondary_value = value
            pair.secondary_status = "confirmed"
            pair.meets_limit = meets
        else:
            pair.secondary_value = None
            pair.secondary_status = "unavailable"
            pair.meets_limit = None

        pairs.append(pair)

    return pairs


def sort_key(pair: PairEvidence, objective: str):
    """Lower is better. Pairs with confirmed metrics come first."""
    good = pair.primary_ok and pair.secondary_ok
    if objective == "cost_per_outcome":
        metric = pair.primary_value if pair.primary_value is not None else 9e9
    elif objective == "net_value":
        ratio = (pair.primary_value or 0) / pair.spend_usd if pair.spend_usd else 0
        metric = -ratio
    else:
        metric = -(pair.primary_value or 0)
    return (0 if good else 1, metric, pair.ad_id, pair.scope_id)
