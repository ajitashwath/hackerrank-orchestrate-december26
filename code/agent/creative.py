"""Deterministic creative review of the ads that matter to a decision.

The agent looks at the media type, the copy, the peer ads, and the video
segment engagement it can see by the cutoff. Each recommendation names the
exact element it relies on (a timestamp, a copy line, or an image detail).
"""
from __future__ import annotations

from .data import DataStore
from .metrics import PairEvidence


def _ts(ms: int) -> str:
    seconds = ms / 1000.0
    return f"{int(seconds // 60):02d}:{seconds % 60:04.1f}".replace(".0", "")


def _first_sentence(text: str | None) -> str:
    if not text:
        return ""
    first = text.strip().split("\n")[0]
    for mark in (". ", "? ", "! "):
        if mark in first:
            first = first.split(mark)[0] + mark.strip()
            break
    return first.strip()


def video_segment_recommendation(store: DataStore, pair: PairEvidence, ad: dict) -> dict | None:
    segments = []
    for d in pair.deliveries:
        segments.extend(store.video_segments_by_delivery.get(d["delivery_id"], []))
    if not segments:
        return None
    segments.sort(key=lambda s: s["segment_start_ms"])
    opening = next((s for s in segments if s["segment_start_ms"] == 0), segments[0])
    best = None
    for s in segments:
        if not s["playbacks_at_start"]:
            continue
        score = (s["cta_clicks"] or 0) / s["playbacks_at_start"] * 100
        if best is None or score > best[0]:
            best = (score, s)
    if best is None:
        return None
    score, seg = best
    open_score = ((opening["cta_clicks"] or 0) / opening["playbacks_at_start"] * 100) if opening["playbacks_at_start"] else 0
    if seg is opening and open_score >= 0:
        reference = f"{_ts(opening['segment_start_ms'])}–{_ts(opening['segment_end_ms'])}"
        change = "Keep the current opening and cut a second version that repeats the strongest call to action earlier."
        reason = (
            f"The opening window drew {opening['cta_clicks'] or 0} CTA clicks from "
            f"{opening['playbacks_at_start']} playbacks ({open_score:.2f} per 100), the strongest window seen."
        )
    else:
        reference = f"{_ts(seg['segment_start_ms'])}–{_ts(seg['segment_end_ms'])}"
        change = f"Open the video with the scene at {reference}, which drew the most CTA clicks per 100 playbacks."
        reason = (
            f"That window drew {seg['cta_clicks'] or 0} CTA clicks from {seg['playbacks_at_start']} playbacks "
            f"({score:.2f} per 100), versus {open_score:.2f} per 100 in the current opening."
        )
    return {
        "ad_variant_id": ad["ad_id"],
        "element": "video opening",
        "proposed_change": change,
        "reference": reference,
        "reason": reason,
        "source_id": seg["segment_report_id"],
    }


def copy_recommendation(pair: PairEvidence) -> dict:
    ad = pair.ad
    line = _first_sentence(ad["ad_copy"])
    cta = ad["cta"] or "no CTA label"
    return {
        "ad_variant_id": ad["ad_id"],
        "element": "opening line and call to action",
        "proposed_change": f"Keep the opening line “{line}” and the “{cta}” button. Test one variant that states the offer in the first sentence.",
        "reference": line or ad["media_path"],
        "reason": (
            f"This ad produced {pair.qualifying_outcomes} qualifying outcomes from "
            f"${pair.spend_usd:.0f} of observed spend, with the secondary rate at "
            f"{pair.secondary_value if pair.secondary_value is not None else 'n/a'}%."
        ),
        "source_id": ad["ad_id"],
    }


def peer_recommendation(store: DataStore, campaign_id: str, selected: list[PairEvidence]) -> dict | None:
    peers = store.peer_ads(campaign_id)
    if not peers:
        return None
    peer = peers[0]
    base = selected[0].ad if selected else None
    return {
        "ad_variant_id": base["ad_id"] if base else None,
        "element": "incentive wording from the peer creative",
        "proposed_change": f"Borrow the peer hook “{_first_sentence(peer['ad_copy'])}” as a testable second sentence. Keep the client offer unchanged.",
        "reference": peer["ad_id"],
        "reason": "The peer ran a different offer, audience and window, so its result cannot set a benchmark for this buy. Use it only as an idea for a controlled edit.",
        "source_id": peer["ad_id"],
    }


def build_creative(store: DataStore, pairs: list[PairEvidence], budget_zero: bool, question: str) -> list[dict]:
    funded = [p for p in pairs if p.primary_ok and p.secondary_ok]
    pool = funded or [p for p in pairs if p.primary_ok] or pairs
    recs: list[dict] = []
    for pair in pool[:2]:
        ad = pair.ad
        rec = None
        if ad["media_path"].lower().endswith(".mp4"):
            rec = video_segment_recommendation(store, pair, ad)
        if rec is None:
            rec = copy_recommendation(pair)
        recs.append(rec)
    if recs and any(word in question.lower() for word in ("peer", "competitor", "borrow", "similar compan")):
        peer = peer_recommendation(store, pool[0].ad["campaign_id"], pool)
        if peer:
            recs.append(peer)
    return recs
