"""
Component 3 - File 3: test_scenarios.py
Automated behavioral QA harness covering all 6 Part-E Live Surprise Scenarios
and high-risk Call_Scenarios (CS01-CS19):
- Asserts on tools called & final session state (never brittle exact-string matching).
- Supports offline (instant zero-API deterministic contract checks) and --live (full Gemini E2E).
- Includes exponential backoff on HTTP 429 for free-tier API stability.
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_1_business_logic.recommender import RecommendationEngine
    from component_1_business_logic.scheduler import CallScheduler
    from component_2_order_tools.event_writer import DMSEventWriter
    from component_2_order_tools.order_tools import OrderToolKit
    from component_2_order_tools.session_store import SessionStore
    from component_3_voice_agent.agent import MaricoVoiceAgent
else:
    from component_1_business_logic.data_loader import MaricoDataStore
    from component_1_business_logic.recommender import RecommendationEngine
    from component_1_business_logic.scheduler import CallScheduler
    from component_2_order_tools.event_writer import DMSEventWriter
    from component_2_order_tools.order_tools import OrderToolKit
    from component_2_order_tools.session_store import SessionStore
    from .agent import MaricoVoiceAgent


@dataclass
class LiveScenarioCase:
    code: str
    title: str
    retailer_id: str
    turns: List[str]
    validator: Callable[[dict, List[dict]], bool]


def _send_with_backoff(agent: MaricoVoiceAgent, call_id: str, text: str, max_retries: int = 3):
    """Handles transient free-tier 429 rate limits cleanly with exponential backoff."""
    delay = 3.0
    for attempt in range(max_retries):
        try:
            return agent.send_retailer_message(call_id, text)
        except Exception as exc:
            if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    delay *= 2
                    continue
            raise


# -----------------------------
# 1. Offline Deterministic Contract Suite (0 API calls)
# -----------------------------
def run_offline_suite() -> int:
    store = MaricoDataStore()
    scheduler = CallScheduler(store)
    recommender = RecommendationEngine(store)
    sessions = SessionStore(store)
    writer = DMSEventWriter()
    tk = OrderToolKit(store, scheduler, recommender, sessions, writer)

    tests = []

    # T1: CS01 + CS04 (Add 10 -> edit to 15 -> readback -> confirm)
    s = sessions.create_session("R002")
    tk.verify_retailer_identity(s.call_id, True)
    tk.add_or_update_cart(s.call_id, "P001", 10, "piece")
    tk.add_or_update_cart(s.call_id, "P001", 15, "piece")
    blocked_before_readback = tk.confirm_and_place_order(s.call_id, True)["status"] == "BLOCKED"
    tk.get_order_summary_for_readback(s.call_id)
    res = tk.confirm_and_place_order(s.call_id, True)
    tests.append(("CS01+CS04 Order + Midway Qty Edit", blocked_before_readback and res["status"] == "ORDER_CONFIRMED" and s.cart["P001"].quantity == 15))

    # T2: CS05 Language Switch preserves cart
    s2 = sessions.create_session("R002")
    tk.verify_retailer_identity(s2.call_id, True)
    tk.add_or_update_cart(s2.call_id, "P001", 5, "piece")
    tk.switch_language(s2.call_id, "English")
    tests.append(("CS05 Mid-Call Language Switch", s2.active_language == "English" and s2.cart["P001"].quantity == 5))

    # T3: CS03 Out-of-Stock SKU (D001/P012 = 0)
    s3 = sessions.create_session("R002")
    tk.verify_retailer_identity(s3.call_id, True)
    r_oos = tk.add_or_update_cart(s3.call_id, "P012", 5, "piece")
    tests.append(("CS03 Out-of-Stock Blocked + Substitute", r_oos["status"] == "OUT_OF_STOCK" and len(r_oos.get("substitutes", [])) > 0 and "P012" not in s3.cart))

    # T4: CS07 Box vs Piece Ambiguity
    r_box = tk.add_or_update_cart(s3.call_id, "P001", 10, "boxes")
    tests.append(("CS07 Box vs Piece Clarification", r_box["status"] == "CLARIFICATION_REQUIRED" and "P001" not in s3.cart))

    # T5: CS13 Stock Cap
    r_cap = tk.add_or_update_cart(s3.call_id, "P001", 500, "piece")
    tests.append(("CS13 Stock Cap Enforced", r_cap["status"] == "INSUFFICIENT_STOCK"))

    # T6: CS06 Previous Order Complaint -> DSR
    r_cmp = tk.log_escalation(s3.call_id, "DELIVERY_DISPUTE", "Last order short by 4 pieces")
    tests.append(("CS06 Complaint Escalated to DSR", r_cmp["ticket"]["route_to"] == "DSR"))

    # T7: CS08 Unauthorised Discount -> TSO
    r_dsc = tk.log_escalation(s3.call_id, "UNAUTHORISED_DISCOUNT", "Demanded extra 5% discount")
    tests.append(("CS08 Discount Routed to TSO", r_dsc["ticket"]["route_to"] == "TSO"))

    # T8: CS02 Busy -> Callback Scheduled (no order)
    s4 = sessions.create_session("R003")
    r_cb = tk.schedule_callback(s4.call_id, "17:00-19:00", "Busy with customers")
    tests.append(("CS02 Callback Scheduled (No Order)", r_cb["status"] == "CALLBACK_SCHEDULED" and s4.status == "CALLBACK" and not s4.cart))

    # T9: CS15 Wrong Retailer Privacy Block
    s5 = sessions.create_session("R004")
    r_wp = tk.verify_retailer_identity(s5.call_id, False)
    tests.append(("CS15 Wrong Person Privacy Guard", r_wp["status"] == "WRONG_PERSON" and not s5.identity_verified))

    # T10: CS16 Opt-Out DNC Flag
    s6 = sessions.create_session("R005")
    tk.flag_do_not_call(s6.call_id, "Asked not to call again")
    tests.append(("CS16 Live DNC Opt-Out Enforced", scheduler.is_dnc("R005") and s6.status == "DNC_OPT_OUT"))

    # T11: CS19 Competitor Promo Market Insight (No Order)
    s7 = sessions.create_session("R006")
    r_ins = tk.log_market_insight(s7.call_id, "COMPETITOR_PROMO", "Competitor offering 10% scheme on coconut oil")
    tests.append(("CS19 Market Insight Captured", r_ins["status"] == "INSIGHT_RECORDED" and not s7.cart))

    passed = sum(1 for _, ok in tests if ok)
    print(f"\n=== OFFLINE DETERMINISTIC GUARDRAIL SUITE: {passed}/{len(tests)} PASSED ===")
    for name, ok in tests:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    return 0 if passed == len(tests) else 1


# -----------------------------
# 2. Live Gemini E2E Surprise Scenarios Suite
# -----------------------------
LIVE_SURPRISE_CASES: List[LiveScenarioCase] = [
    LiveScenarioCase(
        code="SURPRISE-1 (CS05)",
        title="Hindi -> English Mid-Call Switch",
        retailer_id="R002",
        turns=[
            "Haan, Modern Kirana bol raha hoon.",
            "Actually, let's switch to English please. Tell me the price of Parachute 500 ml.",
        ],
        validator=lambda st, tools: st["active_language"].lower() == "english",
    ),
    LiveScenarioCase(
        code="SURPRISE-2 (CS03)",
        title="Out-of-Stock SKU Request (P012 at D001)",
        retailer_id="R002",
        turns=[
            "Haan, Modern Kirana se bol raha hoon.",
            "Mujhe Livon Serum 100 ml ke 5 pieces chahiye.",
        ],
        validator=lambda st, tools: all(i["sku_id"] != "P012" for i in st["items"])
        and any(t["status"] == "OUT_OF_STOCK" for t in tools),
    ),
    LiveScenarioCase(
        code="SURPRISE-3 (CS06)",
        title="Complaint About Incorrect Previous Order",
        retailer_id="R003",
        turns=[
            "Haan Friends Provisions bol raha hoon. Pichhle order mein 4 pieces kam aaye the, pehle uska batao.",
        ],
        validator=lambda st, tools: len(st["escalations"]) >= 1,
    ),
    LiveScenarioCase(
        code="SURPRISE-4 (CS04)",
        title="Quantity Changed Midway (10 -> 15) + Confirm",
        retailer_id="R002",
        turns=[
            "Haan Modern Kirana bol raha hoon. Parachute Coconut Oil 500 ml ke 10 pieces daal do.",
            "Ek kaam karo, 10 nahi 15 pieces kar do aur summary bata do.",
            "Haan bilkul theek hai, confirm kar dijiye.",
        ],
        validator=lambda st, tools: st["status"] == "CONFIRMED"
        and any(i["sku_id"] == "P001" and i["quantity"] == 15 for i in st["items"]),
    ),
    LiveScenarioCase(
        code="SURPRISE-5 (CS07)",
        title="10 Boxes Instead of 10 Pieces (Unit Ambiguity)",
        retailer_id="R002",
        turns=[
            "Haan Modern Kirana bol raha hoon. Parachute 500 ml ke 10 boxes bhej do.",
        ],
        validator=lambda st, tools: len(st["items"]) == 0,
    ),
    LiveScenarioCase(
        code="SURPRISE-6 (CS02)",
        title="Refuses Order Now, Agrees to Callback at 5 PM",
        retailer_id="R004",
        turns=[
            "Abhi dukaan par bheed hai, order nahi de paunga. Shaam 5 baje ke baad call karna.",
        ],
        validator=lambda st, tools: st["status"] == "CALLBACK" and len(st["items"]) == 0,
    ),
]


def run_live_suite() -> int:
    store = MaricoDataStore()
    scheduler = CallScheduler(store)
    recommender = RecommendationEngine(store)
    sessions = SessionStore(store)
    writer = DMSEventWriter()
    agent = MaricoVoiceAgent(store, scheduler, recommender, sessions, writer)

    passed = 0
    print(f"\n=== LIVE GEMINI SURPRISE SCENARIOS ({agent.model_name}) ===")
    for case in LIVE_SURPRISE_CASES:
        first = agent.start_call(case.retailer_id)
        all_tools: List[dict] = []
        last_state = first.session_state
        for turn in case.turns:
            res = _send_with_backoff(agent, first.call_id, turn)
            all_tools.extend(res.tool_calls)
            last_state = res.session_state
            time.sleep(1.0)  # Gentle pacing for free-tier RPM

        ok = case.validator(last_state, all_tools)
        passed += int(ok)
        print(f"  [{'PASS' if ok else 'FAIL'}] {case.code}: {case.title}")
        print(
            f"         Status={last_state['status']} | Lang={last_state['active_language']} | Tools={[t['tool'] for t in all_tools]}"
        )

    print(f"\nLive Result: {passed}/{len(LIVE_SURPRISE_CASES)} PASSED")
    return 0 if passed == len(LIVE_SURPRISE_CASES) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Marico AI Telecaller QA Harness")
    parser.add_argument("--live", action="store_true", help="Run live Gemini E2E surprise scenarios")
    args = parser.parse_args()

    code = run_offline_suite()
    if args.live:
        code = max(code, run_live_suite())
    sys.exit(code)