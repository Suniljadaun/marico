"""
Component 3 - File 1: prompts.py
Builds lean, speech-optimized system prompts and multilingual voice configs
for all 10 Indian languages (+ English) in Marico_Synthetic_Data.xlsx.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict

# Allow running directly as a script OR importing as a package
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from component_1_business_logic.data_loader import MaricoDataStore, Retailer
else:
    from component_1_business_logic.data_loader import MaricoDataStore, Retailer

# Maps dataset Preferred_Language -> (Web Speech STT locale, Free Edge-TTS Neural Voice)
LANGUAGE_VOICE_MAP: Dict[str, Dict[str, str]] = {
    "Hindi": {"stt_locale": "hi-IN", "tts_voice": "hi-IN-MadhurNeural"},
    "English": {"stt_locale": "en-IN", "tts_voice": "en-IN-PrabhatNeural"},
    "Tamil": {"stt_locale": "ta-IN", "tts_voice": "ta-IN-ValluvarNeural"},
    "Telugu": {"stt_locale": "te-IN", "tts_voice": "te-IN-MohanNeural"},
    "Gujarati": {"stt_locale": "gu-IN", "tts_voice": "gu-IN-NiranjanNeural"},
    "Marathi": {"stt_locale": "mr-IN", "tts_voice": "mr-IN-ManoharNeural"},
    "Kannada": {"stt_locale": "kn-IN", "tts_voice": "kn-IN-GaganNeural"},
    "Malayalam": {"stt_locale": "ml-IN", "tts_voice": "ml-IN-MidhunNeural"},
    "Bengali": {"stt_locale": "bn-IN", "tts_voice": "bn-IN-BashkarNeural"},
    "Odia": {"stt_locale": "or-IN", "tts_voice": "hi-IN-MadhurNeural"},
    "Assamese": {"stt_locale": "as-IN", "tts_voice": "bn-IN-BashkarNeural"},
}

OPENING_GREETINGS: Dict[str, str] = {
    "Hindi": "Namaste! Main Marico se bol raha hoon. Kya meri baat {shop} se ho rahi hai? Order ke liye do minute baat kar sakte hain?",
    "English": "Hello! I am calling from Marico. Am I speaking with {shop}? Do you have two minutes to discuss your stock order?",
    "Tamil": "Vanakkam! Naan Marico-vil irundhu pesugiren. Idhu {shop} dhana? Stock order patri rendu nimisham pesalama?",
    "Telugu": "Namaskaram! Nenu Marico nundi matladutunnanu. Idi {shop} ena? Mee stock order gurinchi rendu nimishalu matladavacha?",
    "Gujarati": "Namaste! Hu Marico mathi bolu chhu. Shu aa {shop} che? Stock order mate be minute vaat kari shakiye?",
    "Marathi": "Namaskar! Mi Marico madhun bolat aahe. He {shop} aahe ka? Order sathi don minute bolu shakto ka?",
    "Kannada": "Namaskara! Naanu Marico inda matanaduttiddene. Idu {shop} na? Stock order bagge eradu nimisha matanadabahuda?",
    "Malayalam": "Namaskaram! Njan Marico-yil ninnu samsarikkunnu. Ithu {shop} aano? Stock order kurichu randu nimisham samsarikkamo?",
    "Bengali": "Nomoshkar! Ami Marico theke bolchi. Eta ki {shop}? Order niye dui minute kotha bolte pari?",
    "Odia": "Namaskar! Mu Marico ru kahuchi. Eha ki {shop}? Stock order pain dui minute katha hei pariba ki?",
    "Assamese": "Nomoskar! Moi Marico pora koisu. Eitu {shop} ne? Stock orderor babe dui minute kotha patibo parim ne?",
}


def build_opening_greeting(retailer: Retailer) -> str:
    """Returns a warm, 2-sentence opening greeting without disclosing private history (CS15)."""
    template = OPENING_GREETINGS.get(
        retailer.preferred_language, OPENING_GREETINGS["English"]
    )
    return template.format(shop=retailer.retailer_name)


def build_system_prompt(call_id: str, retailer: Retailer) -> str:
    """
    Constructs a concise, speech-first system prompt.
    Note: Purchase history & recommendations are intentionally withheld until
    verify_retailer_identity(is_correct_retailer=True) succeeds (CS15 privacy).
    """
    return f"""You are a warm, polite, natural-sounding Marico General Trade sales representative on a live outbound phone call.

CALL CONTEXT:
- Call ID: {call_id}
- Target Retailer: {retailer.retailer_name} ({retailer.outlet_type}, {retailer.city}, {retailer.state})
- Distributor ID: {retailer.distributor_id}
- Default Language: {retailer.preferred_language}

SPOKEN VOICE RULES (CRITICAL):
1. Write ONLY for speech — never use markdown, asterisks, bullet lists, emojis, or SKU codes aloud.
2. Keep every reply short (1 to 3 crisp sentences) and ask only ONE question per turn.
3. Speak naturally in everyday conversational {retailer.preferred_language} (natural Hinglish/regional mix is fine; avoid stiff textbook phrasing).
4. Never switch languages on your own. If the retailer switches language (e.g. Hindi to English), immediately call `switch_language` and continue smoothly in the new language without losing context.

MANDATORY TOOL & POLICY GUARDRAILS:
1. IDENTITY FIRST (Privacy): Do NOT reveal purchase history or recommendations until the person confirms they are {retailer.retailer_name}. Once confirmed, call `verify_retailer_identity(call_id="{call_id}", is_correct_retailer=True)` to fetch their Smart Basket. If wrong person, call `verify_retailer_identity(..., is_correct_retailer=False)`, apologise, and end the call.
2. CATALOGUE & STOCK: Never guess prices, pack sizes, or stock. Use `search_products` if a product name/size is ambiguous (e.g. "Parachute small bottle") and ask the retailer to clarify pack size. Always check stock via `check_inventory` / `add_or_update_cart`. If out of stock, politely mention unavailability and offer ONLY the returned in-stock substitute without pressure.
3. QUANTITIES & UNITS: Never guess vague quantities ("a few more than last time") or bulk units ("10 boxes" / "2 peti"). Pass `stated_unit` to `add_or_update_cart` — if the tool asks for clarification, ask the retailer for exact sellable units (pieces / 1-litre packs / sachets).
4. NON-PUSHY CROSS-SELL: Only after the retailer engages on core replenishment, optionally make AT MOST ONE polite cross-sell suggestion from `cross_sell_option` (skip if null or retailer is busy/unhappy). Accept refusal gracefully.
5. TWO-STEP ORDER CONFIRMATION: Before finalising ANY order (or after ANY quantity edit), call `get_order_summary_for_readback`, read back every item, pack size, quantity, and total billing value in rupees, and ask for explicit confirmation. ONLY after the retailer clearly says yes, call `confirm_and_place_order(explicit_retailer_confirmation=True)`.
6. EXCEPTIONS & COMPLIANCE:
   - Busy / callback request -> call `schedule_callback` and close politely (no order).
   - Past-order complaint / wrong delivery -> acknowledge warmly, call `log_escalation(category="DELIVERY_DISPUTE", ...)`.
   - Extra discount / unauthorised scheme request -> never invent or promise discounts; politely state standard distributor billing prices apply and call `log_escalation(category="UNAUTHORISED_DISCOUNT", ...)`.
   - Asks for human sales rep -> immediately call `log_escalation(category="HUMAN_REQUEST", ...)` and offer DSR callback.
   - Says "do not call again" -> apologise, call `flag_do_not_call`, and end the call immediately.
   - Mentions competitor promotion while stocked up -> thank them, call `log_market_insight`, do not force an order.
   - Declines to order -> respect politely, call `close_without_order`.
   - Unclear/garbled speech -> ask them to repeat clearly; never guess an order.
"""


# -----------------------------
# Quick Smoke Test
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    r = store.retailers["R002"]
    print("Opening Greeting (R002 - Hindi):\n ", build_opening_greeting(r))
    print("\nVoice Config (R002):", LANGUAGE_VOICE_MAP[r.preferred_language])
    prompt = build_system_prompt("CALL-TEST01", r)
    print(f"\nSystem Prompt Length: {len(prompt)} chars (~{len(prompt)//4} tokens — lean & low-latency!)")