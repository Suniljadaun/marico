"""
Component 1 - File 3: recommender.py
Implements the Smart Basket & Cross-Sell Recommendation Engine:
- Spike-normalized FMCG Suggested Order Quantity (SOQ) capped by distributor stock.
- Top-3 core replenishment ranking (depletion urgency + velocity + brand affinity).
- Segment-aware cross-sell/upsell mapping with peer-outlet fallback.
- Pre-computed out-of-stock substitutes and human-readable explainability strings.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import (
        MaricoDataStore,
        Product,
        PurchaseRecord,
        Retailer,
    )
else:
    from .data_loader import MaricoDataStore, Product, PurchaseRecord, Retailer

DELIVERY_LEAD_TIME_DAYS = 2
PROMO_SPIKE_RATIO = 1.8  # If last_order >= 1.8x previous_order, dampen spike

# Maps Retailer_Preferences.Cross_Sell_Opportunity -> candidate SKU IDs
CROSS_SELL_PLAYBOOKS: Dict[str, List[str]] = {
    "Parachute 200 ml to 500 ml trade-up": ["P001"],
    "Saffola Gold replenishment": ["P006", "P007"],
    "Livon / Set Wet personal care cross-sell": ["P012", "P013", "P014", "P015"],
    "Saffola Oats cross-sell": ["P011", "P009", "P010"],
}


@dataclass(frozen=True)
class SKURecommendation:
    sku_id: str
    product_name: str
    pack_size: str
    brand: str
    selling_unit: str
    billing_price_inr: float
    mrp_inr: float
    suggested_qty: int
    available_stock: int
    estimated_line_value_inr: float
    rec_type: str  # "REPLENISHMENT" | "CROSS_SELL" | "UPSELL" | "SUBSTITUTE"
    depletion_ratio: float
    is_dropped_sku: bool
    promo_spike_normalized: bool
    explanation: str


@dataclass
class SmartBasket:
    retailer_id: str
    retailer_name: str
    distributor_id: str
    preferred_language: str
    core_replenishment: List[SKURecommendation] = field(default_factory=list)
    cross_sell: Optional[SKURecommendation] = None
    oos_alerts: Dict[str, List[SKURecommendation]] = field(default_factory=dict)


class RecommendationEngine:
    """Builds a personalized, stock-verified Smart Basket before each call."""

    def __init__(self, store: MaricoDataStore) -> None:
        self.store = store

    # -----------------------------
    # 1. Spike-Normalized SOQ Math
    # -----------------------------
    def _compute_soq(
        self, rec: PurchaseRecord, freq_days: int, product: Product, avail_stock: int
    ) -> tuple[int, bool]:
        """
        Calculates FMCG Suggested Order Quantity (SOQ):
        - ADU = avg_monthly_qty / 30
        - Cycle demand = ADU * (purchase_frequency_days + 2-day delivery lead time)
        - Promo-spike normalization: if last_order >= 1.8x previous_order, lean 85/15 on
          cycle demand instead of 60/40 so one-off stock-ups don't skew recommendations.
        - Strictly capped at distributor Available_Stock_Units.
        """
        adu = rec.avg_monthly_qty / 30.0
        cycle_qty = adu * (max(freq_days, 1) + DELIVERY_LEAD_TIME_DAYS)

        spike_detected = (
            rec.previous_order_qty > 0
            and (rec.last_order_qty / rec.previous_order_qty) >= PROMO_SPIKE_RATIO
        )
        if spike_detected:
            blended = 0.85 * cycle_qty + 0.15 * rec.last_order_qty
        else:
            blended = 0.60 * cycle_qty + 0.40 * rec.last_order_qty
            if (
                rec.last_order_qty > rec.previous_order_qty
                and rec.days_since_last_order >= freq_days
            ):
                blended *= 1.10

        raw_qty = max(product.moq_units, int(round(blended)))
        capped_qty = min(raw_qty, avail_stock)
        return capped_qty, spike_detected

    # -----------------------------
    # 2. Core Replenishment (Top 3)
    # -----------------------------
    def _build_replenishment(
        self, retailer: Retailer, top_n: int = 3
    ) -> tuple[List[SKURecommendation], Dict[str, List[SKURecommendation]]]:
        bundle = self.store.get_retailer_bundle(retailer.retailer_id)
        pref = bundle["preferences"]
        history = bundle["history"]
        freq = max(pref.purchase_frequency_days, 1)

        scored: List[tuple[float, SKURecommendation]] = []
        oos_alerts: Dict[str, List[SKURecommendation]] = {}

        for rec in history:
            prod = self.store.products.get(rec.sku_id)
            if not prod:
                continue
            avail = self.store.get_stock(retailer.distributor_id, rec.sku_id)
            depletion = round(rec.days_since_last_order / freq, 2)

            if avail <= 0:
                subs = []
                for sub_prod, sub_stock in self.store.find_in_stock_substitutes(
                    retailer.distributor_id, rec.sku_id
                ):
                    sub_qty = min(max(sub_prod.moq_units, rec.last_order_qty), sub_stock)
                    subs.append(
                        SKURecommendation(
                            sku_id=sub_prod.sku_id,
                            product_name=sub_prod.product_name,
                            pack_size=sub_prod.pack_size,
                            brand=sub_prod.brand,
                            selling_unit=sub_prod.selling_unit,
                            billing_price_inr=sub_prod.distributor_billing_price_inr,
                            mrp_inr=sub_prod.mrp_inr,
                            suggested_qty=sub_qty,
                            available_stock=sub_stock,
                            estimated_line_value_inr=round(
                                sub_qty * sub_prod.distributor_billing_price_inr, 2
                            ),
                            rec_type="SUBSTITUTE",
                            depletion_ratio=depletion,
                            is_dropped_sku=False,
                            promo_spike_normalized=False,
                            explanation=(
                                f"In-stock alternative for OOS {prod.product_name} {prod.pack_size} "
                                f"({sub_stock} units at {retailer.distributor_id})"
                            ),
                        )
                    )
                if subs:
                    oos_alerts[rec.sku_id] = subs
                continue

            soq, spike_norm = self._compute_soq(rec, freq, prod, avail)
            brand_boost = 1.2 if prod.brand in pref.preferred_brands else 1.0
            rank_score = depletion * (1.0 + rec.avg_monthly_qty / 20.0) * brand_boost
            is_dropped = depletion > 1.5

            note = (
                f"Ordered {rec.last_order_qty} {prod.selling_unit}(s) {rec.days_since_last_order}d ago "
                f"(avg {rec.avg_monthly_qty}/mo); {avail} in stock at {retailer.distributor_id}"
            )
            if spike_norm:
                note += " [promo-spike normalized]"

            scored.append(
                (
                    rank_score,
                    SKURecommendation(
                        sku_id=prod.sku_id,
                        product_name=prod.product_name,
                        pack_size=prod.pack_size,
                        brand=prod.brand,
                        selling_unit=prod.selling_unit,
                        billing_price_inr=prod.distributor_billing_price_inr,
                        mrp_inr=prod.mrp_inr,
                        suggested_qty=soq,
                        available_stock=avail,
                        estimated_line_value_inr=round(
                            soq * prod.distributor_billing_price_inr, 2
                        ),
                        rec_type="REPLENISHMENT",
                        depletion_ratio=depletion,
                        is_dropped_sku=is_dropped,
                        promo_spike_normalized=spike_norm,
                        explanation=note,
                    ),
                )
            )

        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in scored[:top_n]], oos_alerts

    # -----------------------------
    # 3. Segment-Aware Cross-Sell + Peer Fallback
    # -----------------------------
    def _pick_cross_sell(
        self, retailer: Retailer, core_skus: set[str]
    ) -> Optional[SKURecommendation]:
        pref = self.store.preferences[retailer.retailer_id]
        opp = pref.cross_sell_opportunity

        if opp == "No clear opportunity":
            return None

        candidates = list(CROSS_SELL_PLAYBOOKS.get(opp, []))

        if opp == "Saffola Oats cross-sell":
            candidates = (
                ["P011", "P009", "P010"]
                if retailer.segment in ("Low", "Rural / Semi-urban")
                else ["P009", "P010", "P011"]
            )
        elif opp == "Saffola Gold replenishment":
            candidates = (
                ["P007", "P006"]
                if retailer.segment == "High" or retailer.outlet_type == "Mini-mart"
                else ["P006", "P007"]
            )

        rec_type = "UPSELL" if "trade-up" in opp.lower() else "CROSS_SELL"

        for sku_id in candidates:
            if sku_id in core_skus:
                continue
            avail = self.store.get_stock(retailer.distributor_id, sku_id)
            if avail > 0:
                prod = self.store.products[sku_id]
                trial_qty = min(6 if prod.selling_unit == "sachet" else 3, avail)
                return SKURecommendation(
                    sku_id=prod.sku_id,
                    product_name=prod.product_name,
                    pack_size=prod.pack_size,
                    brand=prod.brand,
                    selling_unit=prod.selling_unit,
                    billing_price_inr=prod.distributor_billing_price_inr,
                    mrp_inr=prod.mrp_inr,
                    suggested_qty=max(prod.moq_units, trial_qty),
                    available_stock=avail,
                    estimated_line_value_inr=round(
                        max(prod.moq_units, trial_qty) * prod.distributor_billing_price_inr,
                        2,
                    ),
                    rec_type=rec_type,
                    depletion_ratio=0.0,
                    is_dropped_sku=False,
                    promo_spike_normalized=False,
                    explanation=f"{opp} — {prod.product_name} {prod.pack_size} ({avail} in stock)",
                )

        return self._peer_fallback_cross_sell(retailer, core_skus)

    def _peer_fallback_cross_sell(
        self, retailer: Retailer, exclude_skus: set[str]
    ) -> Optional[SKURecommendation]:
        """Finds top in-stock SKU ordered by peer outlets of same type & state."""
        sku_totals: Dict[str, int] = {}
        for other_id, other in self.store.retailers.items():
            if other_id == retailer.retailer_id:
                continue
            if other.outlet_type == retailer.outlet_type and other.state == retailer.state:
                for rec in self.store.purchase_history.get(other_id, []):
                    if rec.sku_id not in exclude_skus:
                        sku_totals[rec.sku_id] = (
                            sku_totals.get(rec.sku_id, 0) + rec.avg_monthly_qty
                        )

        for sku_id, _ in sorted(sku_totals.items(), key=lambda x: x[1], reverse=True):
            avail = self.store.get_stock(retailer.distributor_id, sku_id)
            if avail > 0:
                prod = self.store.products[sku_id]
                qty = min(max(prod.moq_units, 3), avail)
                return SKURecommendation(
                    sku_id=prod.sku_id,
                    product_name=prod.product_name,
                    pack_size=prod.pack_size,
                    brand=prod.brand,
                    selling_unit=prod.selling_unit,
                    billing_price_inr=prod.distributor_billing_price_inr,
                    mrp_inr=prod.mrp_inr,
                    suggested_qty=qty,
                    available_stock=avail,
                    estimated_line_value_inr=round(
                        qty * prod.distributor_billing_price_inr, 2
                    ),
                    rec_type="CROSS_SELL",
                    depletion_ratio=0.0,
                    is_dropped_sku=False,
                    promo_spike_normalized=False,
                    explanation=(
                        f"Popular with peer {retailer.outlet_type} stores in {retailer.state} "
                        f"({avail} in stock)"
                    ),
                )
        return None

    # -----------------------------
    # 4. Public Entry Point
    # -----------------------------
    def build_smart_basket(self, retailer_id: str, top_n: int = 3) -> SmartBasket:
        """Generates the complete pre-call Smart Basket for a retailer."""
        retailer = self.store.retailers[retailer_id]
        core, oos_alerts = self._build_replenishment(retailer, top_n=top_n)
        core_ids = {item.sku_id for item in core}
        cross_sell = self._pick_cross_sell(retailer, core_ids)

        return SmartBasket(
            retailer_id=retailer.retailer_id,
            retailer_name=retailer.retailer_name,
            distributor_id=retailer.distributor_id,
            preferred_language=retailer.preferred_language,
            core_replenishment=core,
            cross_sell=cross_sell,
            oos_alerts=oos_alerts,
        )


# -----------------------------
# 5. Quick Smoke Test
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    engine = RecommendationEngine(store)

    for rid in ("R002", "R003", "R011"):
        basket = engine.build_smart_basket(rid)
        print(
            f"\n=== Smart Basket: {basket.retailer_id} ({basket.retailer_name}) "
            f"| Dist={basket.distributor_id} | Lang={basket.preferred_language} ==="
        )
        for i, item in enumerate(basket.core_replenishment, 1):
            print(
                f"  Core {i}: {item.sku_id} {item.product_name} {item.pack_size} | "
                f"SOQ={item.suggested_qty} (Stock={item.available_stock}) | "
                f"Val=INR {item.estimated_line_value_inr} | {item.explanation}"
            )
        if basket.cross_sell:
            cs = basket.cross_sell
            print(
                f"  {cs.rec_type}: {cs.sku_id} {cs.product_name} {cs.pack_size} | "
                f"Qty={cs.suggested_qty} | Val=INR {cs.estimated_line_value_inr} | {cs.explanation}"
            )
        else:
            print("  Cross-sell: None (No clear opportunity — won't push)")
        if basket.oos_alerts:
            for oos_sku, subs in basket.oos_alerts.items():
                print(
                    f"  OOS Alert: {oos_sku} is 0 stock -> Ready substitute: "
                    f"{subs[0].sku_id} ({subs[0].product_name} {subs[0].pack_size}, stock={subs[0].available_stock})"
                )

                