"""
Component 2 - File 1: session_store.py
Simulates the production Redis hot-state layer for active voice calls:
- Tracks per-call cart state, active language, identity verification, and read-back gate.
- Enforces optimistic inventory reservation so live stock is never oversold across calls.
- Guarantees all order-value math uses Distributor_Billing_Price_INR deterministically.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import MaricoDataStore
else:
    from component_1_business_logic.data_loader import MaricoDataStore


@dataclass
class CartItem:
    sku_id: str
    product_name: str
    pack_size: str
    selling_unit: str
    quantity: int
    unit_billing_price_inr: float

    @property
    def line_total_inr(self) -> float:
        return round(self.quantity * self.unit_billing_price_inr, 2)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "product_name": self.product_name,
            "pack_size": self.pack_size,
            "selling_unit": self.selling_unit,
            "quantity": self.quantity,
            "unit_billing_price_inr": self.unit_billing_price_inr,
            "line_total_inr": self.line_total_inr,
        }


@dataclass
class CallSession:
    call_id: str
    retailer_id: str
    retailer_name: str
    distributor_id: str
    active_language: str
    started_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    identity_verified: bool = False  # Guards against CS15 (wrong person disclosure)
    cart: Dict[str, CartItem] = field(default_factory=dict)  # sku_id -> CartItem
    readback_completed: bool = False  # Reset to False on ANY cart edit (CS04/CS17)
    status: str = "ACTIVE"  # ACTIVE | CONFIRMED | CALLBACK | ESCALATED | DECLINED | WRONG_PERSON | DNC_OPT_OUT
    order_id: Optional[str] = None
    callback_window: Optional[str] = None
    escalations: List[Dict[str, Any]] = field(default_factory=list)
    market_insights: List[Dict[str, Any]] = field(default_factory=list)
    transcript: List[Dict[str, str]] = field(default_factory=list)

    @property
    def total_order_value_inr(self) -> float:
        return round(sum(item.line_total_inr for item in self.cart.values()), 2)

    @property
    def total_units(self) -> int:
        return sum(item.quantity for item in self.cart.values())

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "call_id": self.call_id,
            "order_id": self.order_id,
            "retailer_id": self.retailer_id,
            "retailer_name": self.retailer_name,
            "distributor_id": self.distributor_id,
            "active_language": self.active_language,
            "identity_verified": self.identity_verified,
            "status": self.status,
            "readback_completed": self.readback_completed,
            "items": [item.to_dict() for item in self.cart.values()],
            "total_units": self.total_units,
            "total_order_value_inr": self.total_order_value_inr,
            "callback_window": self.callback_window,
            "escalations": self.escalations,
            "market_insights": self.market_insights,
        }


class SessionStore:
    """
    In-memory equivalent of Redis hot state + optimistic stock reservations.
    In 10L/day production, swap the two dicts for Redis HSET / DECRBY atomic ops.
    """

    def __init__(self, store: MaricoDataStore) -> None:
        self.store = store
        self.sessions: Dict[str, CallSession] = {}
        self._reserved_stock: Dict[tuple[str, str], int] = {}

    def create_session(self, retailer_id: str) -> CallSession:
        retailer = self.store.retailers[retailer_id]
        call_id = f"CALL-{uuid.uuid4().hex[:8].upper()}"
        session = CallSession(
            call_id=call_id,
            retailer_id=retailer.retailer_id,
            retailer_name=retailer.retailer_name,
            distributor_id=retailer.distributor_id,
            active_language=retailer.preferred_language,
        )
        self.sessions[call_id] = session
        return session

    def get_session(self, call_id: str) -> CallSession:
        if call_id not in self.sessions:
            raise KeyError(f"Unknown call_id: {call_id}")
        return self.sessions[call_id]

    def get_effective_stock(
        self, distributor_id: str, sku_id: str, exclude_call_id: Optional[str] = None
    ) -> int:
        """
        Available stock minus units currently soft-reserved by OTHER active calls.
        Excludes the current call's existing cart qty for that SKU so edits work cleanly.
        """
        base_stock = self.store.get_stock(distributor_id, sku_id)
        reserved = self._reserved_stock.get((distributor_id, sku_id), 0)
        own_qty = 0
        if exclude_call_id and exclude_call_id in self.sessions:
            own_item = self.sessions[exclude_call_id].cart.get(sku_id)
            own_qty = own_item.quantity if own_item else 0
        return max(0, base_stock - (reserved - own_qty))

    def set_cart_item(self, call_id: str, sku_id: str, new_qty: int) -> CartItem:
        """Atomically updates cart quantity + soft reservation and resets readback gate."""
        session = self.get_session(call_id)
        prod = self.store.products[sku_id]
        key = (session.distributor_id, sku_id)

        old_qty = session.cart[sku_id].quantity if sku_id in session.cart else 0
        delta = new_qty - old_qty

        effective_avail = self.get_effective_stock(
            session.distributor_id, sku_id, exclude_call_id=call_id
        )
        if new_qty > effective_avail:
            raise ValueError(
                f"Requested {new_qty} exceeds available stock ({effective_avail}) "
                f"for {prod.product_name} {prod.pack_size}."
            )

        self._reserved_stock[key] = max(0, self._reserved_stock.get(key, 0) + delta)

        item = CartItem(
            sku_id=prod.sku_id,
            product_name=prod.product_name,
            pack_size=prod.pack_size,
            selling_unit=prod.selling_unit,
            quantity=new_qty,
            unit_billing_price_inr=prod.distributor_billing_price_inr,
        )
        session.cart[sku_id] = item
        session.readback_completed = False
        return item

    def remove_cart_item(self, call_id: str, sku_id: str) -> bool:
        """Removes a SKU from the cart and releases its reserved stock."""
        session = self.get_session(call_id)
        if sku_id not in session.cart:
            return False
        old_qty = session.cart.pop(sku_id).quantity
        key = (session.distributor_id, sku_id)
        self._reserved_stock[key] = max(0, self._reserved_stock.get(key, 0) - old_qty)
        session.readback_completed = False
        return True

    def release_session_reservations(self, call_id: str) -> None:
        """Releases all soft-reserved stock if a call ends without order confirmation."""
        session = self.get_session(call_id)
        for sku_id, item in list(session.cart.items()):
            key = (session.distributor_id, sku_id)
            self._reserved_stock[key] = max(
                0, self._reserved_stock.get(key, 0) - item.quantity
            )


# -----------------------------
# Quick Smoke Test
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    sessions = SessionStore(store)

    s = sessions.create_session("R002")
    print(f"Created session {s.call_id} for {s.retailer_name} (Dist={s.distributor_id})")

    sessions.set_cart_item(s.call_id, "P001", 10)
    print(
        "After adding 10x P001 -> Total INR:",
        s.total_order_value_inr,
        "| Effective stock left for other calls:",
        sessions.get_effective_stock("D001", "P001"),
    )

    sessions.set_cart_item(s.call_id, "P001", 15)
    print(
        "After editing to 15x P001 -> Total INR:",
        s.total_order_value_inr,
        "| Readback reset:",
        s.readback_completed,
    )

    try:
        sessions.set_cart_item(s.call_id, "P001", 999)
    except ValueError as e:
        print("Stock guardrail blocked over-order:", e)