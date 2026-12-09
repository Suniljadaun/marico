"""
Component 3 - File 2: agent.py
Live multilingual conversational orchestrator powered by Google Gemini (Free Tier)
with Automatic Function Calling bound to our deterministic OrderToolKit, plus
automatic multi-model failover on 503/429 spikes for live-demo reliability.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_1_business_logic.recommender import RecommendationEngine
    from component_1_business_logic.scheduler import CallScheduler
    from component_2_order_tools.event_writer import DMSEventWriter
    from component_2_order_tools.order_tools import OrderToolKit
    from component_2_order_tools.session_store import SessionStore
    from component_3_voice_agent.prompts import (
        LANGUAGE_VOICE_MAP,
        build_opening_greeting,
        build_system_prompt,
    )
else:
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_1_business_logic.recommender import RecommendationEngine
    from component_1_business_logic.scheduler import CallScheduler
    from component_2_order_tools.event_writer import DMSEventWriter
    from component_2_order_tools.order_tools import OrderToolKit
    from component_2_order_tools.session_store import SessionStore
    from .prompts import (
        LANGUAGE_VOICE_MAP,
        build_opening_greeting,
        build_system_prompt,
    )

# Ordered free-tier failover chain (prevents 503 high-demand spikes from breaking live demos)
DEFAULT_MODEL = os.getenv("MARICO_GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODELS: List[str] = [
    DEFAULT_MODEL,
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
]


@dataclass
class TurnResult:
    call_id: str
    agent_text: str
    active_language: str
    voice_config: Dict[str, str]
    latency_ms: int
    model_used: str = DEFAULT_MODEL
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    session_state: Dict[str, Any] = field(default_factory=dict)


class MaricoVoiceAgent:
    """Manages active AI telecalling conversations with deterministic tool execution."""

    def __init__(
        self,
        store: MaricoDataStore,
        scheduler: CallScheduler,
        recommender: RecommendationEngine,
        sessions: SessionStore,
        writer: DMSEventWriter,
        model_name: str = DEFAULT_MODEL,
    ) -> None:
        self.store = store
        self.scheduler = scheduler
        self.recommender = recommender
        self.sessions = sessions
        self.writer = writer
        self.toolkit = OrderToolKit(store, scheduler, recommender, sessions, writer)
        self.model_name = model_name

        self._chats: Dict[str, Any] = {}
        self._chat_configs: Dict[str, Any] = {}
        self._active_model: Dict[str, str] = {}
        self._turn_tool_log: Dict[str, List[Dict[str, Any]]] = {}
        self._client = None

    def _get_client(self):
        """Lazy-initializes google-genai client so offline tests don't require an API key."""
        if self._client is None:
            from google import genai

            api_key = os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError(
                    "GEMINI_API_KEY not set. Run: $env:GEMINI_API_KEY='your_key_here'"
                )
            self._client = genai.Client(api_key=api_key)
        return self._client

    # -----------------------------
    # 1. Bind call_id Into Tool Callables
    # -----------------------------
    def _build_bound_tools(self, call_id: str) -> List[Callable]:
        tk = self.toolkit

        def _track(name: str, args: dict, result: dict) -> dict:
            self._turn_tool_log.setdefault(call_id, []).append(
                {"tool": name, "args": args, "status": result.get("status", "OK")}
            )
            return result

        def verify_retailer_identity(is_correct_retailer: bool) -> dict:
            """Confirm whether the person answering is the target retailer. Call True to unlock Smart Basket, False if wrong person."""
            return _track(
                "verify_retailer_identity",
                {"is_correct_retailer": is_correct_retailer},
                tk.verify_retailer_identity(call_id, is_correct_retailer),
            )

        def switch_language(new_language: str) -> dict:
            """Switch active conversation language when the retailer switches language mid-call (e.g., English, Hindi, Tamil)."""
            return _track(
                "switch_language",
                {"new_language": new_language},
                tk.switch_language(call_id, new_language),
            )

        def search_products(query: str) -> dict:
            """Search Marico product catalogue by brand, product name, or pack size to resolve SKU IDs and check ambiguity."""
            return _track(
                "search_products",
                {"query": query},
                tk.search_products(call_id, query),
            )

        def check_inventory(sku_id: str) -> dict:
            """Check live distributor stock for a SKU ID (e.g., P001). Returns in-stock substitutes if out of stock."""
            return _track(
                "check_inventory",
                {"sku_id": sku_id},
                tk.check_inventory(call_id, sku_id),
            )

        def add_or_update_cart(
            sku_id: str, quantity: int, stated_unit: str = ""
        ) -> dict:
            """Add or update a SKU quantity in the order cart. Pass stated_unit (e.g., 'piece', 'boxes', '1-litre pack') exactly as retailer said it."""
            return _track(
                "add_or_update_cart",
                {"sku_id": sku_id, "quantity": quantity, "stated_unit": stated_unit},
                tk.add_or_update_cart(call_id, sku_id, quantity, stated_unit or None),
            )

        def remove_from_cart(sku_id: str) -> dict:
            """Remove a SKU completely from the current order cart."""
            return _track(
                "remove_from_cart",
                {"sku_id": sku_id},
                tk.remove_from_cart(call_id, sku_id),
            )

        def get_order_summary_for_readback() -> dict:
            """Fetch exact cart items and total billing value in INR to read back to the retailer before asking for confirmation."""
            return _track(
                "get_order_summary_for_readback",
                {},
                tk.get_order_summary_for_readback(call_id),
            )

        def confirm_and_place_order(explicit_retailer_confirmation: bool) -> dict:
            """Finalize and submit the confirmed order to the distributor DMS. Only call after reading back and receiving explicit 'yes'."""
            return _track(
                "confirm_and_place_order",
                {"explicit_retailer_confirmation": explicit_retailer_confirmation},
                tk.confirm_and_place_order(call_id, explicit_retailer_confirmation),
            )

        def schedule_callback(requested_window: str, notes: str = "") -> dict:
            """Record a callback when the retailer is busy and asks to be called later."""
            return _track(
                "schedule_callback",
                {"requested_window": requested_window, "notes": notes},
                tk.schedule_callback(call_id, requested_window, notes),
            )

        def log_escalation(category: str, summary: str) -> dict:
            """Log an escalation ticket. Categories: DELIVERY_DISPUTE, UNAUTHORISED_DISCOUNT, HUMAN_REQUEST, UNCLEAR_SPEECH."""
            return _track(
                "log_escalation",
                {"category": category, "summary": summary},
                tk.log_escalation(call_id, category, summary),
            )

        def log_market_insight(insight_type: str, details: str) -> dict:
            """Record market intelligence such as competitor promotions or pricing feedback without creating an order."""
            return _track(
                "log_market_insight",
                {"insight_type": insight_type, "details": details},
                tk.log_market_insight(call_id, insight_type, details),
            )

        def flag_do_not_call(reason: str = "Retailer requested opt-out") -> dict:
            """Immediately mark retailer as Do-Not-Call when they ask not to be called again."""
            return _track(
                "flag_do_not_call",
                {"reason": reason},
                tk.flag_do_not_call(call_id, reason),
            )

        def close_without_order(reason: str = "Retailer declined") -> dict:
            """Close the call politely when retailer declines to order."""
            return _track(
                "close_without_order",
                {"reason": reason},
                tk.close_without_order(call_id, reason),
            )

        return [
            verify_retailer_identity,
            switch_language,
            search_products,
            check_inventory,
            add_or_update_cart,
            remove_from_cart,
            get_order_summary_for_readback,
            confirm_and_place_order,
            schedule_callback,
            log_escalation,
            log_market_insight,
            flag_do_not_call,
            close_without_order,
        ]

    # -----------------------------
    # 2. Start Call & Handle Turns (with 503/429 Failover)
    # -----------------------------
    def start_call(self, retailer_id: str, bypass_dnc_for_demo: bool = False) -> TurnResult:
        if not bypass_dnc_for_demo and self.scheduler.is_dnc(retailer_id):
            raise PermissionError(
                f"Retailer {retailer_id} is flagged Do-Not-Call (TRAI/DNC blocked)."
            )

        session = self.sessions.create_session(retailer_id)
        retailer = self.store.retailers[retailer_id]
        greeting = build_opening_greeting(retailer)
        session.transcript.append({"role": "agent", "text": greeting})

        from google.genai import types

        client = self._get_client()
        config_kwargs: Dict[str, Any] = {
            "system_instruction": build_system_prompt(session.call_id, retailer),
            "tools": self._build_bound_tools(session.call_id),
            "temperature": 0.3,
        }
        try:
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level="LOW"
            )
        except Exception:
            pass

        gen_config = types.GenerateContentConfig(**config_kwargs)
        self._chat_configs[session.call_id] = gen_config
        self._active_model[session.call_id] = self.model_name

        chat = client.chats.create(
            model=self.model_name,
            config=gen_config,
            history=[
                types.Content(
                    role="model", parts=[types.Part.from_text(text=greeting)]
                )
            ],
        )
        self._chats[session.call_id] = chat

        voice_cfg = LANGUAGE_VOICE_MAP.get(
            session.active_language, LANGUAGE_VOICE_MAP["English"]
        )
        return TurnResult(
            call_id=session.call_id,
            agent_text=greeting,
            active_language=session.active_language,
            voice_config=voice_cfg,
            latency_ms=0,
            model_used=self.model_name,
            tool_calls=[],
            session_state=session.to_summary_dict(),
        )

    def _rebuild_chat_on_model(self, call_id: str, new_model: str):
        """Preserves full transcript history when failing over to a backup model."""
        from google.genai import types

        session = self.sessions.get_session(call_id)
        history = []
        for entry in session.transcript[:-1]:
            role = "model" if entry["role"] == "agent" else "user"
            history.append(
                types.Content(role=role, parts=[types.Part.from_text(text=entry["text"])])
            )

        client = self._get_client()
        chat = client.chats.create(
            model=new_model,
            config=self._chat_configs[call_id],
            history=history,
        )
        self._chats[call_id] = chat
        self._active_model[call_id] = new_model
        return chat

    def send_retailer_message(self, call_id: str, retailer_text: str) -> TurnResult:
        """Processes one retailer utterance with automatic 503/429 multi-model failover."""
        session = self.sessions.get_session(call_id)
        session.transcript.append({"role": "retailer", "text": retailer_text})

        current = self._active_model.get(call_id, self.model_name)
        candidates = list(dict.fromkeys([current] + FALLBACK_MODELS))

        t0 = time.perf_counter()
        response = None
        last_err = None

        for idx, model_id in enumerate(candidates):
            self._turn_tool_log[call_id] = []
            try:
                chat = (
                    self._chats[call_id]
                    if idx == 0
                    else self._rebuild_chat_on_model(call_id, model_id)
                )
                response = chat.send_message(retailer_text)
                break
            except Exception as exc:
                err_str = str(exc)
                last_err = exc
                if any(k in err_str for k in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "NOT_FOUND")):
                    time.sleep(1.0)
                    continue
                raise

        if response is None:
            raise last_err

        latency_ms = int((time.perf_counter() - t0) * 1000)
        agent_text = (response.text or "").strip()
        session.transcript.append({"role": "agent", "text": agent_text})

        voice_cfg = LANGUAGE_VOICE_MAP.get(
            session.active_language, LANGUAGE_VOICE_MAP["English"]
        )
        return TurnResult(
            call_id=call_id,
            agent_text=agent_text,
            active_language=session.active_language,
            voice_config=voice_cfg,
            latency_ms=latency_ms,
            model_used=self._active_model.get(call_id, self.model_name),
            tool_calls=list(self._turn_tool_log.get(call_id, [])),
            session_state=session.to_summary_dict(),
        )


# -----------------------------
# 3. Interactive CLI Test Mode
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    scheduler = CallScheduler(store)
    recommender = RecommendationEngine(store)
    sessions = SessionStore(store)
    writer = DMSEventWriter()
    agent = MaricoVoiceAgent(store, scheduler, recommender, sessions, writer)

    rid = sys.argv[1] if len(sys.argv) > 1 else "R002"
    print(f"Starting simulated outbound call to {rid} (primary model: {agent.model_name})")
    first = agent.start_call(rid)
    print(f"\n[AI Agent - {first.active_language}]: {first.agent_text}")

    while True:
        user_msg = input("\n[Retailer] (type 'quit' to exit): ").strip()
        if user_msg.lower() in ("quit", "exit"):
            break
        res = agent.send_retailer_message(first.call_id, user_msg)
        if res.tool_calls:
            print(f"  [Tools ({res.model_used}, {res.latency_ms}ms)]: {res.tool_calls}")
        print(f"[AI Agent - {res.active_language}]: {res.agent_text}")
        if res.session_state["status"] in (
            "CONFIRMED", "CALLBACK", "WRONG_PERSON", "DNC_OPT_OUT", "DECLINED"
        ):
            print("\n=== CALL ENDED | FINAL STATE ===")
            print(res.session_state)
            break