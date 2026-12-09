"""
Component 2 - File 2: event_writer.py
Simulates the production Kafka/Outbox async event sink for Indian FMCG DMS
(Botree / Bizom / FieldAssist / Tally) and CRM/TSO approval workflows:
- Idempotent secondary-sales order writer (prevents duplicate billing on retries).
- Separate structured event streams for callbacks, escalations, market insights, and DNC opt-outs.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Set

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_2_order_tools.session_store import CallSession
else:
    from .session_store import CallSession

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "outputs"


class DMSEventWriter:
    """Writes idempotent, DMS-ready JSON events to local JSONL streams."""

    def __init__(self, output_dir: Optional[Path] = None) -> None:
        self.output_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._emitted_idempotency_keys: Set[str] = set()

    def _append_jsonl(self, filename: str, payload: Dict[str, Any]) -> Path:
        path = self.output_dir / filename
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return path

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat()

    # -----------------------------
    # 1. Secondary Sales Order (DMS)
    # -----------------------------
    def emit_confirmed_order(self, session: CallSession) -> Dict[str, Any]:
        """
        Emits a DMS-ready Secondary Sales Order JSON record.
        Enforces idempotency so retries never create duplicate distributor invoices.
        """
        if not session.order_id:
            session.order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"

        idempotency_key = f"{session.call_id}:{session.order_id}"
        payload = {
            "event_type": "SECONDARY_SALES_ORDER_CREATED",
            "idempotency_key": idempotency_key,
            "timestamp_utc": self._utc_now(),
            "channel": "AI_TELECALLING",
            "order_id": session.order_id,
            "call_id": session.call_id,
            "retailer_id": session.retailer_id,
            "retailer_name": session.retailer_name,
            "distributor_id": session.distributor_id,
            "language_used": session.active_language,
            "pricing_basis": "DISTRIBUTOR_BILLING_PRICE_INR",
            "confirmation_status": "CONFIRMED_BY_RETAILER",
            "dms_sync_status": "PENDING_DMS_SYNC",
            "total_units": session.total_units,
            "order_value_inr": session.total_order_value_inr,
            "line_items": [item.to_dict() for item in session.cart.values()],
        }

        if idempotency_key not in self._emitted_idempotency_keys:
            self._append_jsonl("orders.jsonl", payload)
            self._emitted_idempotency_keys.add(idempotency_key)
        return payload

    # -----------------------------
    # 2. Callback Task (CS02)
    # -----------------------------
    def emit_callback(
        self, session: CallSession, requested_window: str, notes: str = ""
    ) -> Dict[str, Any]:
        payload = {
            "event_type": "CALLBACK_SCHEDULED",
            "timestamp_utc": self._utc_now(),
            "call_id": session.call_id,
            "retailer_id": session.retailer_id,
            "retailer_name": session.retailer_name,
            "distributor_id": session.distributor_id,
            "requested_window": requested_window,
            "notes": notes,
        }
        self._append_jsonl("callbacks.jsonl", payload)
        return payload

    # -----------------------------
    # 3. Escalation / Dispute Ticket (CS06, CS08, CS10, CS18)
    # -----------------------------
    def emit_escalation(
        self,
        session: CallSession,
        category: str,
        summary: str,
        route_to: str = "DSR",
    ) -> Dict[str, Any]:
        """
        Routes operational exceptions with clear ownership:
        - DELIVERY_DISPUTE / HUMAN_REQUEST -> DSR (Distributor Sales Rep)
        - UNAUTHORISED_DISCOUNT -> TSO (Territory Sales Officer)
        """
        payload = {
            "event_type": "HUMAN_ESCALATION_CREATED",
            "ticket_id": f"ESC-{uuid.uuid4().hex[:6].upper()}",
            "timestamp_utc": self._utc_now(),
            "call_id": session.call_id,
            "retailer_id": session.retailer_id,
            "retailer_name": session.retailer_name,
            "distributor_id": session.distributor_id,
            "category": category,
            "route_to": route_to,
            "summary": summary,
            "status": "OPEN",
        }
        self._append_jsonl("escalations.jsonl", payload)
        return payload

    # -----------------------------
    # 4. Market Insight / Competitor Promo (CS19)
    # -----------------------------
    def emit_market_insight(
        self, session: CallSession, insight_type: str, details: str
    ) -> Dict[str, Any]:
        payload = {
            "event_type": "MARKET_INSIGHT_CAPTURED",
            "timestamp_utc": self._utc_now(),
            "call_id": session.call_id,
            "retailer_id": session.retailer_id,
            "distributor_id": session.distributor_id,
            "insight_type": insight_type,
            "details": details,
        }
        self._append_jsonl("market_insights.jsonl", payload)
        return payload

    # -----------------------------
    # 5. Compliance DNC Opt-Out Audit (CS16)
    # -----------------------------
    def emit_dnc_opt_out(
        self, session: CallSession, reason: str = "Retailer requested opt-out"
    ) -> Dict[str, Any]:
        payload = {
            "event_type": "DNC_OPT_OUT_RECORDED",
            "timestamp_utc": self._utc_now(),
            "call_id": session.call_id,
            "retailer_id": session.retailer_id,
            "reason": reason,
        }
        self._append_jsonl("dnc_updates.jsonl", payload)
        return payload


# -----------------------------
# Quick Smoke Test
# -----------------------------
if __name__ == "__main__":
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_2_order_tools.session_store import SessionStore

    store = MaricoDataStore()
    sessions = SessionStore(store)
    writer = DMSEventWriter()

    s = sessions.create_session("R002")
    sessions.set_cart_item(s.call_id, "P001", 15)
    sessions.set_cart_item(s.call_id, "P006", 10)

    order_event = writer.emit_confirmed_order(s)
    # Emit twice to confirm idempotency (second call won't duplicate in orders.jsonl)
    writer.emit_confirmed_order(s)

    esc_event = writer.emit_escalation(
        s,
        category="UNAUTHORISED_DISCOUNT",
        summary="Asked for extra 5% cash discount",
        route_to="TSO",
    )
    print("Emitted DMS Order:", json.dumps(order_event, indent=2))
    print("\nEmitted Escalation Ticket:", esc_event["ticket_id"], "->", esc_event["route_to"])
    print("Saved inside:", writer.output_dir)