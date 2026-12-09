"""
Component 2 - File 3: order_tools.py
Deterministic server-side tool layer invoked by the LLM voice agent.
Core principle: "Let the LLM generate natural language; enforce every business,
inventory, unit, pricing, privacy, and confirmation rule in deterministic Python."
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_1_business_logic.recommender import RecommendationEngine
    from component_1_business_logic.scheduler import CallScheduler
    from component_2_order_tools.event_writer import DMSEventWriter
    from component_2_order_tools.session_store import SessionStore
else:
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_1_business_logic.recommender import RecommendationEngine
    from component_1_business_logic.scheduler import CallScheduler
    from .event_writer import DMSEventWriter
    from .session_store import SessionStore

# Ambiguous bulk units with no conversion table in Product_Master (CS07)
AMBIGUOUS_UNITS = {
    "box", "boxes", "carton", "cartons", "case", "cases",
    "peti", "petis", "dabba", "dabbe", "dozen", "darjan", "pack", "packs",
}

ESCALATION_ROUTING = {
    "DELIVERY_DISPUTE": "DSR",
    "HUMAN_REQUEST": "DSR",
    "UNCLEAR_SPEECH": "DSR",
    "UNAUTHORISED_DISCOUNT": "TSO",
    "CREDIT_OR_SCHEME_REQUEST": "TSO",
}


class OrderToolKit:
    """All deterministic tools callable by the AI telecalling agent."""

    def __init__(
        self,
        store: MaricoDataStore,
        scheduler: CallScheduler,
        recommender: RecommendationEngine,
        sessions: SessionStore,
        writer: DMSEventWriter,
    ) -> None:
        self.store = store
        self.scheduler = scheduler
        self.recommender = recommender
        self.sessions = sessions
        self.writer = writer

    # -----------------------------
    # 1. Identity & Language Gates
    # -----------------------------
    def verify_retailer_identity(self, call_id: str, is_correct_retailer: bool) -> Dict[str, Any]:
        """Must be called before sharing purchase history or taking orders (CS15)."""
        session = self.sessions.get_session(call_id)
        if not is_correct_retailer:
            session.identity_verified = False
            session.status = "WRONG_PERSON"
            self.sessions.release_session_reservations(call_id)
            return {
                "status": "WRONG_PERSON",
                "action": "Do NOT disclose purchase history or retailer details. Apologise politely and end the call.",
            }

        session.identity_verified = True
        basket = self.recommender.build_smart_basket(session.retailer_id)
        return {
            "status": "VERIFIED",
            "retailer_name": session.retailer_name,
            "distributor_id": session.distributor_id,
            "preferred_language": session.active_language,
            "core_recommendations": [
                {
                    "sku_id": r.sku_id,
                    "product": f"{r.product_name} {r.pack_size}",
                    "selling_unit": r.selling_unit,
                    "billing_price_inr": r.billing_price_inr,
                    "suggested_qty": r.suggested_qty,
                    "available_stock": r.available_stock,
                    "reason": r.explanation,
                }
                for r in basket.core_replenishment
            ],
            "cross_sell_option": (
                {
                    "sku_id": basket.cross_sell.sku_id,
                    "product": f"{basket.cross_sell.product_name} {basket.cross_sell.pack_size}",
                    "selling_unit": basket.cross_sell.selling_unit,
                    "billing_price_inr": basket.cross_sell.billing_price_inr,
                    "suggested_qty": basket.cross_sell.suggested_qty,
                    "reason": basket.cross_sell.explanation,
                }
                if basket.cross_sell
                else None
            ),
        }

    def switch_language(self, call_id: str, new_language: str) -> Dict[str, Any]:
        """Updates active call language mid-conversation without losing cart state (CS05)."""
        session = self.sessions.get_session(call_id)
        session.active_language = new_language.strip()
        return {"status": "OK", "active_language": session.active_language}

    # -----------------------------
    # 2. Catalogue & Stock Checks
    # -----------------------------
    def search_products(self, call_id: str, query: str) -> Dict[str, Any]:
        """Searches Product_Master by brand/name/pack size; flags ambiguity (CS12)."""
        session = self.sessions.get_session(call_id)
        q_tokens = [t for t in query.lower().split() if t]
        matches = []
        for prod in self.store.products.values():
            haystack = f"{prod.sku_id} {prod.brand} {prod.product_name} {prod.pack_size} {prod.category}".lower()
            if all(tok in haystack for tok in q_tokens) or any(tok in haystack for tok in q_tokens):
                score = sum(1 for tok in q_tokens if tok in haystack)
                avail = self.sessions.get_effective_stock(
                    session.distributor_id, prod.sku_id, exclude_call_id=call_id
                )
                matches.append(
                    (
                        score,
                        {
                            "sku_id": prod.sku_id,
                            "product_name": prod.product_name,
                            "pack_size": prod.pack_size,
                            "selling_unit": prod.selling_unit,
                            "billing_price_inr": prod.distributor_billing_price_inr,
                            "mrp_inr": prod.mrp_inr,
                            "available_stock": avail,
                        },
                    )
                )
        matches.sort(key=lambda x: x[0], reverse=True)
        top = [m for _, m in matches[:5]]
        return {
            "status": "OK",
            "matches": top,
            "ambiguous": len(top) > 1,
            "instruction": "If multiple pack sizes match, ask the retailer to clarify pack size before adding.",
        }

    def check_inventory(self, call_id: str, sku_id: str) -> Dict[str, Any]:
        """Checks live distributor stock; surfaces in-stock substitutes if OOS (CS03)."""
        session = self.sessions.get_session(call_id)
        prod = self.store.products.get(sku_id.upper())
        if not prod:
            return {"status": "NOT_FOUND", "message": f"SKU '{sku_id}' does not exist."}

        avail = self.sessions.get_effective_stock(
            session.distributor_id, prod.sku_id, exclude_call_id=call_id
        )
        if avail <= 0:
            subs = self.store.find_in_stock_substitutes(session.distributor_id, prod.sku_id)
            return {
                "status": "OUT_OF_STOCK",
                "sku_id": prod.sku_id,
                "product": f"{prod.product_name} {prod.pack_size}",
                "available_stock": 0,
                "substitutes": [
                    {
                        "sku_id": sp.sku_id,
                        "product": f"{sp.product_name} {sp.pack_size}",
                        "billing_price_inr": sp.distributor_billing_price_inr,
                        "available_stock": ss,
                    }
                    for sp, ss in subs
                ],
            }

        return {
            "status": "IN_STOCK",
            "sku_id": prod.sku_id,
            "product": f"{prod.product_name} {prod.pack_size}",
            "selling_unit": prod.selling_unit,
            "billing_price_inr": prod.distributor_billing_price_inr,
            "mrp_inr": prod.mrp_inr,
            "available_stock": avail,
        }

    # -----------------------------
    # 3. Cart Management & Guardrails
    # -----------------------------
    def add_or_update_cart(
        self,
        call_id: str,
        sku_id: str,
        quantity: int,
        stated_unit: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Deterministically validates identity, unit clarity (CS07), MOQ, and stock cap (CS13)
        before adding or updating a SKU in the live cart (CS04/CS17).
        """
        session = self.sessions.get_session(call_id)
        if not session.identity_verified:
            return {"status": "BLOCKED", "reason": "Verify retailer identity first."}

        prod = self.store.products.get(sku_id.upper())
        if not prod:
            return {"status": "ERROR", "reason": f"Unknown SKU '{sku_id}'."}

        if stated_unit:
            u = stated_unit.strip().lower()
            valid_unit = prod.selling_unit.lower()
            if u in AMBIGUOUS_UNITS and u not in valid_unit:
                return {
                    "status": "CLARIFICATION_REQUIRED",
                    "reason": (
                        f"Box/carton conversion is not supplied for {prod.product_name} {prod.pack_size}. "
                        f"It is billed in '{prod.selling_unit}'. Ask the retailer for exact number of {prod.selling_unit}s."
                    ),
                }

        if not isinstance(quantity, int) or quantity < prod.moq_units:
            return {
                "status": "CLARIFICATION_REQUIRED",
                "reason": f"Quantity must be an integer >= MOQ ({prod.moq_units} {prod.selling_unit}).",
            }

        avail = self.sessions.get_effective_stock(
            session.distributor_id, prod.sku_id, exclude_call_id=call_id
        )
        if avail <= 0:
            return self.check_inventory(call_id, prod.sku_id)

        if quantity > avail:
            return {
                "status": "INSUFFICIENT_STOCK",
                "sku_id": prod.sku_id,
                "product": f"{prod.product_name} {prod.pack_size}",
                "requested_qty": quantity,
                "available_stock": avail,
                "message": (
                    f"Only {avail} {prod.selling_unit}(s) available at {session.distributor_id}. "
                    f"Cannot accept {quantity}. Ask retailer if they want {avail} units instead."
                ),
            }

        item = self.sessions.set_cart_item(call_id, prod.sku_id, quantity)
        return {
            "status": "CART_UPDATED",
            "item": item.to_dict(),
            "cart_total_inr": session.total_order_value_inr,
            "cart_total_units": session.total_units,
        }

    def remove_from_cart(self, call_id: str, sku_id: str) -> Dict[str, Any]:
        removed = self.sessions.remove_cart_item(call_id, sku_id.upper())
        session = self.sessions.get_session(call_id)
        return {
            "status": "REMOVED" if removed else "NOT_IN_CART",
            "cart_total_inr": session.total_order_value_inr,
        }

    # -----------------------------
    # 4. Two-Step Confirmation Gate
    # -----------------------------
    def get_order_summary_for_readback(self, call_id: str) -> Dict[str, Any]:
        """Generates exact read-back summary and unlocks confirmation gate."""
        session = self.sessions.get_session(call_id)
        if not session.cart:
            return {"status": "EMPTY_CART", "message": "No items in cart to read back."}

        session.readback_completed = True
        return {
            "status": "READY_FOR_CONFIRMATION",
            "items": [i.to_dict() for i in session.cart.values()],
            "total_units": session.total_units,
            "total_order_value_inr": session.total_order_value_inr,
            "instruction": "Read back EVERY SKU, pack size, quantity, and total billing value, then ask for explicit confirmation.",
        }

    def confirm_and_place_order(
        self, call_id: str, explicit_retailer_confirmation: bool
    ) -> Dict[str, Any]:
        """Hard server-side gate: refuses to place order without read-back + explicit yes."""
        session = self.sessions.get_session(call_id)
        if not session.identity_verified:
            return {"status": "BLOCKED", "reason": "Retailer identity not verified."}
        if not session.cart:
            return {"status": "BLOCKED", "reason": "Cannot place an empty order."}
        if not session.readback_completed:
            return {
                "status": "BLOCKED",
                "reason": "Must call get_order_summary_for_readback and read back latest cart before confirming.",
            }
        if not explicit_retailer_confirmation:
            return {
                "status": "AWAITING_CONFIRMATION",
                "reason": "Retailer has not explicitly confirmed the order yet.",
            }

        session.status = "CONFIRMED"
        order_event = self.writer.emit_confirmed_order(session)
        return {"status": "ORDER_CONFIRMED", "order": order_event}

    # -----------------------------
    # 5. Exceptions, Callbacks & Compliance
    # -----------------------------
    def schedule_callback(
        self, call_id: str, requested_window: str, notes: str = ""
    ) -> Dict[str, Any]:
        session = self.sessions.get_session(call_id)
        session.status = "CALLBACK"
        session.callback_window = requested_window
        self.sessions.release_session_reservations(call_id)
        self.scheduler.schedule_callback(session.retailer_id, requested_window)
        event = self.writer.emit_callback(session, requested_window, notes)
        return {"status": "CALLBACK_SCHEDULED", "event": event}

    def log_escalation(
        self, call_id: str, category: str, summary: str
    ) -> Dict[str, Any]:
        session = self.sessions.get_session(call_id)
        route_to = ESCALATION_ROUTING.get(category.upper(), "DSR")
        event = self.writer.emit_escalation(session, category.upper(), summary, route_to)
        session.escalations.append(event)
        if category.upper() in ("HUMAN_REQUEST", "UNCLEAR_SPEECH"):
            session.status = "ESCALATED"
        return {"status": "ESCALATION_LOGGED", "ticket": event}

    def log_market_insight(
        self, call_id: str, insight_type: str, details: str
    ) -> Dict[str, Any]:
        session = self.sessions.get_session(call_id)
        event = self.writer.emit_market_insight(session, insight_type, details)
        session.market_insights.append(event)
        return {"status": "INSIGHT_RECORDED", "event": event}

    def flag_do_not_call(self, call_id: str, reason: str = "Retailer opt-out") -> Dict[str, Any]:
        session = self.sessions.get_session(call_id)
        session.status = "DNC_OPT_OUT"
        self.sessions.release_session_reservations(call_id)
        self.scheduler.mark_do_not_call(session.retailer_id)
        event = self.writer.emit_dnc_opt_out(session, reason)
        return {"status": "DNC_RECORDED", "event": event}

    def close_without_order(self, call_id: str, reason: str = "Retailer declined") -> Dict[str, Any]:
        session = self.sessions.get_session(call_id)
        session.status = "DECLINED"
        self.sessions.release_session_reservations(call_id)
        return {"status": "CLOSED_NO_ORDER", "reason": reason}


# -----------------------------
# Quick Smoke Test (Key Guardrails)
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    scheduler = CallScheduler(store)
    recommender = RecommendationEngine(store)
    sessions = SessionStore(store)
    writer = DMSEventWriter()
    tools = OrderToolKit(store, scheduler, recommender, sessions, writer)

    s = sessions.create_session("R002")
    print("1. Verify identity:", tools.verify_retailer_identity(s.call_id, True)["status"])
    print("2. CS07 Box ambiguity:", tools.add_or_update_cart(s.call_id, "P001", 10, stated_unit="boxes")["status"])
    print("3. CS03 OOS check (P012):", tools.check_inventory(s.call_id, "P012")["status"])
    print("4. CS13 Stock cap (999x P001):", tools.add_or_update_cart(s.call_id, "P001", 999, stated_unit="piece")["status"])
    print("5. Valid add (15x P001):", tools.add_or_update_cart(s.call_id, "P001", 15, stated_unit="piece")["status"])
    print("6. Confirm WITHOUT readback (must block):", tools.confirm_and_place_order(s.call_id, True)["status"])
    print("7. Readback summary:", tools.get_order_summary_for_readback(s.call_id)["status"])
    print("8. Confirm AFTER readback:", tools.confirm_and_place_order(s.call_id, True)["status"])