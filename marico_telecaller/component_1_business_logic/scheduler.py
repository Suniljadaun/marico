"""
Component 1 - File 2: scheduler.py
Implements the outbound campaign dialler rules:
- Hard gates: DNC scrub, calling-window matching, and 3-attempt fatigue cap.
- Priority buckets & 0-100 scoring (urgency + order value + segment weight).
- Callback override queue and calling-window load profiling.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import MaricoDataStore
else:
    from .data_loader import MaricoDataStore

MAX_ATTEMPTS_PER_CYCLE = 3

SEGMENT_WEIGHTS: Dict[str, float] = {
    "High": 100.0,
    "Medium": 75.0,
    "Rural / Semi-urban": 60.0,
    "Low": 50.0,
}

BUCKET_ORDER: Dict[str, int] = {
    "CALLBACK_DUE": 1,
    "OVERDUE_REPLENISHMENT": 2,
    "PRE_STOCKOUT": 3,
    "ASSORTMENT_REACTIVATION": 4,
}


@dataclass(frozen=True)
class ScheduledCall:
    retailer_id: str
    retailer_name: str
    preferred_language: str
    distributor_id: str
    calling_window: str
    bucket: str
    priority_score: float
    max_depletion_ratio: float
    attempt_count: int
    reason: str


class CallScheduler:
    """Decides WHO to call, WHEN to call, and in WHAT order."""

    def __init__(self, store: MaricoDataStore) -> None:
        self.store = store
        self.runtime_dnc: Set[str] = set()
        self.attempts: Dict[str, int] = {}
        self.callbacks: Dict[str, str] = {}  # retailer_id -> requested window

        # Precompute max Typical_Order_Value_INR for 0-100 normalization
        values = [p.typical_order_value_inr for p in store.preferences.values()]
        self._max_order_val = max(values) if values else 1.0

    # -----------------------------
    # 1. Runtime State Mutators
    # -----------------------------
    def mark_do_not_call(self, retailer_id: str) -> None:
        """Immediately suppresses a retailer after an opt-out (CS16)."""
        self.runtime_dnc.add(retailer_id)
        self.callbacks.pop(retailer_id, None)

    def schedule_callback(self, retailer_id: str, window: str) -> None:
        """Promotes a retailer to Bucket 1 (CALLBACK_DUE) for a specific window (CS02)."""
        if not self.is_dnc(retailer_id):
            self.callbacks[retailer_id] = window

    def record_attempt(self, retailer_id: str) -> int:
        """Tracks dial attempts; >=3 triggers fallback to WhatsApp/SMS."""
        self.attempts[retailer_id] = self.attempts.get(retailer_id, 0) + 1
        return self.attempts[retailer_id]

    # -----------------------------
    # 2. Compliance & Window Gates
    # -----------------------------
    def is_dnc(self, retailer_id: str) -> bool:
        pref = self.store.preferences.get(retailer_id)
        return (pref.do_not_call if pref else True) or (retailer_id in self.runtime_dnc)

    @staticmethod
    def _window_contains_hour(window: str, hour_24: int) -> bool:
        """Checks if an integer hour (e.g., 17) falls inside '17:00-19:00'."""
        try:
            start_s, end_s = window.split("-")
            start_h = int(start_s.split(":")[0])
            end_h = int(end_s.split(":")[0])
            return start_h <= hour_24 < end_h
        except Exception:
            return False

    def is_eligible(
        self, retailer_id: str, current_hour: Optional[int] = None
    ) -> Tuple[bool, str]:
        """Evaluates all 3 hard gates before dialling."""
        if retailer_id not in self.store.retailers:
            return False, "UNKNOWN_RETAILER"
        if self.is_dnc(retailer_id):
            return False, "BLOCKED_DNC"
        if self.attempts.get(retailer_id, 0) >= MAX_ATTEMPTS_PER_CYCLE:
            return False, "MAX_ATTEMPTS_FALLBACK_WHATSAPP"

        pref = self.store.preferences[retailer_id]
        active_window = self.callbacks.get(retailer_id, pref.preferred_calling_window)

        if current_hour is not None and not self._window_contains_hour(
            active_window, current_hour
        ):
            return False, f"OUTSIDE_WINDOW ({active_window})"

        return True, "ELIGIBLE"

    # -----------------------------
    # 3. Priority Scoring & Queue
    # -----------------------------
    def _score_retailer(self, retailer_id: str) -> ScheduledCall:
        bundle = self.store.get_retailer_bundle(retailer_id)
        retailer = bundle["retailer"]
        pref = bundle["preferences"]
        history = bundle["history"]

        freq = max(pref.purchase_frequency_days, 1)
        in_stock_ratios = [
            rec.days_since_last_order / freq
            for rec in history
            if self.store.get_stock(retailer.distributor_id, rec.sku_id) > 0
        ]
        max_ratio = max(in_stock_ratios) if in_stock_ratios else 0.0

        # Bucket assignment
        if retailer_id in self.callbacks:
            bucket = "CALLBACK_DUE"
            reason = f"Retailer-requested callback in {self.callbacks[retailer_id]}"
        elif max_ratio >= 1.0:
            bucket = "OVERDUE_REPLENISHMENT"
            reason = f"Overdue SKU cycle ({max_ratio:.2f}x of {freq}d frequency)"
        elif max_ratio >= 0.8:
            bucket = "PRE_STOCKOUT"
            reason = f"Approaching restock window ({max_ratio:.2f}x of {freq}d frequency)"
        else:
            bucket = "ASSORTMENT_REACTIVATION"
            reason = f"Routine check-in / {pref.cross_sell_opportunity}"

        # Weighted 0-100 score: 50% urgency + 30% order value + 20% segment
        urgency_score = min(max_ratio / 2.0, 1.0) * 100.0
        value_score = (pref.typical_order_value_inr / self._max_order_val) * 100.0
        segment_score = SEGMENT_WEIGHTS.get(retailer.segment, 50.0)
        priority = round(
            0.50 * urgency_score + 0.30 * value_score + 0.20 * segment_score, 2
        )

        active_window = self.callbacks.get(retailer_id, pref.preferred_calling_window)
        return ScheduledCall(
            retailer_id=retailer_id,
            retailer_name=retailer.retailer_name,
            preferred_language=retailer.preferred_language,
            distributor_id=retailer.distributor_id,
            calling_window=active_window,
            bucket=bucket,
            priority_score=priority,
            max_depletion_ratio=round(max_ratio, 2),
            attempt_count=self.attempts.get(retailer_id, 0),
            reason=reason,
        )

    def build_call_queue(
        self, current_hour: Optional[int] = None, limit: Optional[int] = None
    ) -> List[ScheduledCall]:
        """Builds a sorted outbound dial queue for a given hour (or full day if None)."""
        queue: List[ScheduledCall] = []
        for retailer_id in self.store.retailers:
            ok, _ = self.is_eligible(retailer_id, current_hour=current_hour)
            if ok:
                queue.append(self._score_retailer(retailer_id))

        queue.sort(key=lambda c: (BUCKET_ORDER[c.bucket], -c.priority_score))
        return queue[:limit] if limit else queue

    def get_window_distribution(self) -> Dict[str, int]:
        """Counts eligible (non-DNC) retailers per calling window for capacity planning."""
        dist: Dict[str, int] = {}
        for rid, pref in self.store.preferences.items():
            if not self.is_dnc(rid):
                w = self.callbacks.get(rid, pref.preferred_calling_window)
                dist[w] = dist.get(w, 0) + 1
        return dict(sorted(dist.items()))


# -----------------------------
# 4. Quick Smoke Test
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    scheduler = CallScheduler(store)

    print("R001 eligibility:", scheduler.is_eligible("R001"))

    # Simulate a callback request from R002 for 17:00-19:00
    scheduler.schedule_callback("R002", "17:00-19:00")

    print("\nEligible retailers by calling window:", scheduler.get_window_distribution())

    peak_queue = scheduler.build_call_queue(current_hour=17, limit=5)
    print(f"\nTop 5 Priority Calls at 17:00 (from {len(scheduler.build_call_queue(17))} eligible):")
    for idx, call in enumerate(peak_queue, 1):
        print(
            f"  {idx}. [{call.bucket}] {call.retailer_id} ({call.retailer_name}) | "
            f"Score={call.priority_score} | Lang={call.preferred_language} | {call.reason}"
        )