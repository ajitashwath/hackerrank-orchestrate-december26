"""Run the campaign allocation agent over the scored requests.

Usage:
    python code/main.py
    python code/main.py --dataset dataset --out output.csv --eval-dir code/evaluation
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.data import DataStore
from agent.evaluator import HEADER, evaluate_case, write_reports
from agent.planner import plan_case


def _default_dataset(here: str) -> str:
    """Find the kickoff data beside the repo root or beside this file."""
    for base in (os.path.dirname(here), here):
        candidate = os.path.join(base, "dataset")
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(os.path.dirname(here), "dataset")


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    dataset = _default_dataset(here)
    beside_repo = dataset == os.path.join(root, "dataset")
    parser = argparse.ArgumentParser(description="Build campaign allocation plans for the scored requests.")
    parser.add_argument("--dataset", default=dataset)
    parser.add_argument("--requests", default=None, help="Request CSV (defaults to dataset/marketing_requests.csv)")
    out_dir = root if beside_repo else here
    eval_dir = os.path.join(root, "code", "evaluation") if beside_repo else os.path.join(here, "evaluation")
    parser.add_argument("--out", default=os.path.join(out_dir, "output.csv"))
    parser.add_argument("--eval-dir", default=eval_dir)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    started = time.time()
    store = DataStore(args.dataset)
    requests = store.requests
    if args.requests:
        with open(args.requests, newline="", encoding="utf-8") as fh:
            requests = list(csv.DictReader(fh))
    if args.limit:
        requests = requests[: args.limit]

    plans = []
    for req in requests:
        plans.append(plan_case(store, req))

    with open(args.out, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(HEADER)
        for plan in plans:
            row = [plan["case_id"]]
            for key in HEADER[1:-1]:
                if key == "unallocated_budget_usd":
                    value = float(plan[key])
                    row.append(int(value) if value.is_integer() else value)
                else:
                    row.append(json.dumps(plan[key], ensure_ascii=False, separators=(",", ":")))
            row.append(plan["rationale"])
            writer.writerow(row)

    known_ids = set()
    results = []
    for req, plan in zip(requests, plans):
        verdict, reasons = evaluate_case(store, req, plan, _source_ids(store))
        results.append((req["case_id"], verdict, reasons))
    write_reports(store, results, args.eval_dir, time.time() - started)

    passed = sum(1 for _, v, _ in results if v == "PASS")
    failed = sum(1 for _, v, _ in results if v == "FAIL")
    print(f"Wrote {len(plans)} plans to {args.out}")
    print(f"Evaluator: {passed} pass, {len(results) - passed} with notes, {failed} fail")
    return 1 if failed else 0


def _source_ids(store: DataStore) -> set[str]:
    ids = set(store.delivery_by_id) | set(store.ads) | set(store.scope_by_id)
    ids |= set(store.ad_limit_by_id) | set(store.video_segment_by_id) | set(store.ab_tests_by_comparison)
    for reports in store.outcomes_by_delivery.values():
        ids |= {r["report_id"] for r in reports}
    for reports in store.secondary_by_delivery.values():
        ids |= {r["report_id"] for r in reports}
    return ids


if __name__ == "__main__":
    raise SystemExit(main())
