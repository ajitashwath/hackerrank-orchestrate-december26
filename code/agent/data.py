"""Load the supplied kickoff datasets into memory.

Only the standard library is used. Every database is loaded once and indexed
by the ids the agent needs, so a full 500-request run is a few seconds.
"""
from __future__ import annotations

import csv
import os
import sqlite3
from collections import defaultdict


def _rows(dataset_dir: str, db: str, table: str) -> list[dict]:
    path = os.path.join(dataset_dir, db)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
    finally:
        conn.close()


class DataStore:
    def __init__(self, dataset_dir: str):
        self.dataset_dir = dataset_dir

        self.requests = self._csv("marketing_requests.csv")
        self.request_by_case = {r["case_id"]: r for r in self.requests}

        self.scopes_by_case = defaultdict(list)
        self.scope_by_id = {}
        for s in _rows(dataset_dir, "case_scopes.sqlite", "case_scopes"):
            self.scope_by_id[s["scope_id"]] = s
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)

        self.ads = {}
        self.ads_by_campaign = defaultdict(list)
        for a in _rows(dataset_dir, "ads.sqlite", "ads"):
            self.ads[a["ad_id"]] = a
            self.ads_by_campaign[a["campaign_id"]].append(a)

        self.deliveries_by_scope = defaultdict(list)
        self.delivery_by_id = {}
        for d in _rows(dataset_dir, "delivery_report.sqlite", "delivery_report"):
            self.deliveries_by_scope[d["scope_id"]].append(d)
            self.delivery_by_id[d["delivery_id"]] = d

        self.outcomes_by_delivery = defaultdict(list)
        for o in _rows(dataset_dir, "outcome_reports.sqlite", "outcome_reports"):
            self.outcomes_by_delivery[o["delivery_id"]].append(o)

        self.secondary_by_delivery = defaultdict(list)
        for s in _rows(dataset_dir, "secondary_reports.sqlite", "secondary_reports"):
            self.secondary_by_delivery[s["delivery_id"]].append(s)

        self.ad_limits_by_scope = defaultdict(list)
        self.ad_limit_by_id = {}
        for lim in _rows(dataset_dir, "ad_limits.sqlite", "ad_limits"):
            self.ad_limits_by_scope[lim["scope_id"]].append(lim)
            self.ad_limit_by_id[lim["limit_id"]] = lim

        self.ab_tests_by_comparison = defaultdict(list)
        self.ab_comparisons_by_delivery = defaultdict(list)
        for t in _rows(dataset_dir, "ab_tests.sqlite", "ab_tests"):
            self.ab_tests_by_comparison[t["comparison_id"]].append(t)
            self.ab_comparisons_by_delivery[t["delivery_id"]].append(t)

        self.video_segments_by_delivery = defaultdict(list)
        self.video_segment_by_id = {}
        for v in _rows(dataset_dir, "video_segment_metrics.sqlite", "video_segment_metrics"):
            self.video_segments_by_delivery[v["delivery_id"]].append(v)
            self.video_segment_by_id[v["segment_report_id"]] = v

    def _csv(self, name: str) -> list[dict]:
        path = os.path.join(self.dataset_dir, name)
        with open(path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    # ------------------------------------------------------------------ helpers
    def campaign_ads(self, campaign_id: str) -> list[dict]:
        return [a for a in self.ads_by_campaign[campaign_id] if a["ad_source"] == "campaign"]

    def peer_ads(self, campaign_id: str) -> list[dict]:
        return [a for a in self.ads_by_campaign[campaign_id] if a["ad_source"] == "peer"]

    def scope_limit_usd(self, scope_id: str, ad_id: str, as_of: str, unit_value: float | None):
        """Latest ad-specific spend cap for an ad in a scope, in USD."""
        best = None
        for lim in self.ad_limits_by_scope.get(scope_id, []):
            if lim["ad_id"] != ad_id or lim["reported_on"] > as_of:
                continue
            if (lim["effective_on"] or "") > as_of:
                continue
            if best is None or lim["reported_on"] >= best["reported_on"]:
                best = lim
        if best is None:
            return None, None
        cap = best["max_spend_usd"]
        if cap is None and best["remaining_capacity"] is not None and unit_value:
            cap = best["remaining_capacity"] * unit_value
        return cap, best
