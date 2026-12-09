# Marico AI-Powered General Trade Telecaller — Product, Technical Architecture & 10 Lakh/Day Scale Blueprint

**Project:** Marico Project SETU 2.0 — Autonomous Multilingual GT Telecalling Agent  
**Target Scale:** **5,00,000 outlets/day** (Brief Baseline) engineered with **2× Headroom = 10,00,000 outlets/day**  
**Languages:** 10 Indian languages + Hinglish/Tanglish code-switching (Hindi, Tamil, Telugu, Marathi, Gujarati, Kannada, Malayalam, Bengali, Odia, Assamese)  
**Compliance:** TRAI TCCCPR (140/1600 series + DND) & India DPDP Act 2023 / Rules 2025 (Full enforcement May 13, 2027)

---

## 1. Executive Architecture Overview (Prototype vs. Production)

Our architecture decouples **conversational intelligence (LLM)** from **deterministic commercial execution (Python/Go Guardrail Layer + Redis Hot State)**. The LLM never calculates prices, never invents inventory, and never writes directly to the Distributor Management System (DMS).

| Layer | Working Prototype (Zero-Cost Local Demo) | Production Architecture (5L → 10L Outlets/Day) |
|---|---|---|
| **Telephony / Voice Ingress** | Browser WebRTC / Web Speech API (`http://127.0.0.1:8000`) | Multi-Carrier Active-Active SIP Trunks (**Exotel vSIP + Airtel IQ / Jio Business / Plivo**), TLS/SRTP, AI Answering Machine Detection (AMD) |
| **Media & Turn Orchestration** | FastAPI + Async REST (`api.py`) | **LiveKit Agents** (WebRTC/SIP Media Server) + Silero VAD + Barge-In (<200 ms interruption cut) |
| **Speech-to-Text (STT)** | Chrome/Edge Web Speech API (`hi-IN`, `ta-IN`, etc.) | **Sarvam Saarika / Deepgram Nova-3 / Google Chirp 2** streaming ASR (8 kHz narrowband telephony tuned for code-switching) |
| **LLM Reasoning & Tool Calling** | **Gemini 3.5 Flash-Lite / 3.8 Flash** (Multi-model failover) | **Gemini 2.5/3.x Flash-Lite** (Primary, ~₹1.16/min) + **Gemini Flash** (Complex escalation fallback) with strict AFC tool schema |
| **Text-to-Speech (TTS)** | **Microsoft Edge-TTS** (`hi-IN-MadhurNeural`, etc.) | **Sarvam Bulbul V4 Flash** (<250 ms TTFB, ₹3.00–₹3.50/min bundled) or ElevenLabs Flash v2.5 / Azure Neural TTS |
| **Hot Call State & Guardrails** | In-memory `SessionStore` (`session_store.py` + `order_tools.py`) | **Redis Cluster** (optimistic stock reservations, cart state, readback flag, TTL=2h) + Stateless Python/Go Tool API |
| **Durable Scheduling & Retries** | `scheduler.py` priority queue | **Temporal.io** workflows (3-attempt backoff, callback timers, TRAI window enforcement) + **Apache Kafka** event bus |
| **DMS / ERP Integration** | Idempotent JSONL outbox (`outputs/*.jsonl`) | **Kafka → DMS Connector Workers** (Botree, Bizom, FieldAssist, Tally/Busy, SAP S/4HANA) with idempotency keys (`call_id:order_id`) & Dead Letter Queue |
| **Observability & 100% QA** | Deterministic 11-scenario harness (`test_scenarios.py`) | OpenTelemetry latency traces + Post-call LLM-as-a-Judge 100% QA audit + Prometheus/Grafana alerts |

---

## 2. End-to-End Call Flow & Latency Budget (Production Target: <850 ms Turn-to-Turn)

```text
[Temporal Dialer] ──(TRAI DNC + Window Check)──► [Multi-Carrier SIP Trunk (140/1600)]
                                                            │ (8 kHz RTP / SRTP)
                                                            ▼
                                                 [LiveKit SIP Ingress]
                                                            │
      ┌─────────────────────────────────────────────────────┴──────────────────────────────────────────────┐
      ▼                                                                                                    ▼
[Streaming STT] ──(180 ms)──► [LLM Orchestrator + Pre-Call Smart Basket] ──(280 ms)──► [Streaming TTS] ──(220 ms)──► Audio Out
                                      │
                                      ▼ (Deterministic Tool Calls: ~40 ms)
                       [Guardrail API + Redis Hot State]
                         • verify_retailer_identity()
                         • search_products() / check_inventory()
                         • add_or_update_cart() [Billing Price + Unit Check + Stock Cap]
                         • get_order_readback_summary() [Mandatory Pre-Confirm Gate]
                         • confirm_and_submit_order() [Idempotent Kafka Event]
                         • escalate_to_human() [DSR / TSO / Distributor Routing]
                                      │
                                      ▼ (Async Outbox)
           [Apache Kafka] ──► [DMS Sync Workers (Botree/Bizom/SAP)] + [TSO/DSR CRM Tickets] + [BigQuery/Analytics]
```

**Production Voice-to-Voice Latency Budget (P50 / P95):**
1. **Endpointing (Silero VAD + Smart Turn Detection):** 150 ms / 250 ms
2. **Streaming ASR Finalization:** 150 ms / 240 ms
3. **LLM Time-to-First-Token (TTFT) + Redis Tool Call:** 280 ms / 450 ms (pre-computed Smart Basket eliminates mid-call DB joins)
4. **Streaming TTS Time-to-First-Byte (TTFB):** 180 ms / 250 ms
5. **SIP / RTP Network Hop (Mumbai/Hyderabad PoP):** 60 ms / 100 ms
- **Total Perceived Turn Latency:** **~820 ms P50** (human-natural conversational cadence; <1.3 s P95).

---

## 3. Core Business Logic & Deterministic Guardrails

Grounded directly in `Marico_Synthetic_Data.xlsx` (100 retailers, 20 SKUs, 1,000 purchase history rows, 200 distributor inventory rows, 19 call scenarios):

### A. When to Call (`scheduler.py`)
1. **Hard TRAI Gate:** Block `Do_Not_Call_Flag == Yes` (3% of dataset: `R001`, `R025`, `R082`) and live opt-outs (`CS16`) before dialing.
2. **Window Alignment:** Dial strictly inside `Preferred_Calling_Window` (`17:00–19:00`: 40.2%, `12:00–14:00`: 28.9%, `15:00–17:00`: 18.6%, `10:00–12:00`: 12.4% of eligible outlets).
3. **Priority Scoring (0–100):**
   - **Bucket 1 (Score 100):** Scheduled callbacks (`CS02`) within ±15 min of promised slot.
   - **Bucket 2 (Score 60–99):** Overdue replenishment (`Days_Since_Last_Order / Purchase_Frequency_Days ≥ 1.0`), weighted by `Typical_Order_Value_INR` and `Outlet_Segment` (High > Medium > Low > Rural).
   - **Bucket 3 (Score <60):** Routine cadence & new-launch outreach.
4. **Contactability Cap:** Max **3 attempts/cycle** spaced across different windows (industry data shows ~93% of all connects happen within 3 attempts; prevents telecom spam-flagging).

### B. What & How Much to Recommend (`recommender.py`)
- **Promo-Spike Normalized SOQ (Suggested Order Quantity):**
  $$\text{SOQ}_{\text{raw}} = \text{clip}\left(\text{Avg\_Order\_Qty} \times \frac{\text{Days\_Since\_Last\_Order}}{\text{Purchase\_Frequency\_Days}},\; 0.5\times\text{Avg},\; 1.6\times\text{Avg}\right)$$
  Clamping at $1.6\times$ prevents festival/promo spikes from causing over-stocking; final SOQ is hard-capped at `min(SOQ_raw, Available_Stock_Units)` and rounded to `MOQ_Units`.
- **Top-3 Smart Basket:** Ranked by urgency ratio × billing value, filtered strictly to `Available_Stock_Units > 0` at the retailer's mapped `Distributor_ID`.
- **OOS Substitution (`CS03`):** If a top recurring SKU is out of stock (16/200 inventory rows in dataset), automatically pre-attach an in-stock same-category / same-brand substitute (e.g., `P012` OOS at `D001` → alternative in-stock Livon/hair-care SKU).
- **Segment-Aware Cross-Sell:** Driven by `Cross_Sell_Opportunity` (e.g., `Parachute 200 ml → 500 ml` trade-up, `Saffola Oats`, `Livon/Set Wet`) with a **peer-outlet cluster fallback** (top in-stock SKU bought by same `Outlet_Segment` + `Outlet_Type` peers) when `Cross_Sell_Opportunity == "No clear opportunity"`.

### C. Hard Server-Side Guardrails (`order_tools.py`)
- **Billing Price Only:** All line totals use `Distributor_Billing_Price_INR` (never MRP; MRP is reference only).
- **Unit Ambiguity Gate (`CS07`):** Any mention of *box / carton / case / peti / dozen* triggers a mandatory `CLARIFICATION_REQUIRED` status—forcing the agent to confirm exact selling units (e.g., pieces or 1-litre packs) before touching the cart.
- **Optimistic Stock Reservation (`CS13`):** Active calls reserve units in Redis (`Effective_Stock = DB_Stock - Active_Reservations`) to prevent overselling low-stock SKUs across concurrent calls to the same distributor.
- **Mandatory Readback Gate:** `confirm_and_submit_order()` is **hard-blocked** until `get_order_readback_summary()` has been executed for the **current** cart state. Any midway edit (`CS04`) automatically resets `readback_completed = False`.
- **Human Escalation Routing (`CS06`, `CS08`, `CS15`):**
  - Delivery/shortage/damaged goods (`CS06`) → **DSR / Distributor Ticket**
  - Extra scheme / trade discount / credit limit (`CS08`) → **TSO (Territory Sales Officer) Approval Ticket**
  - Wrong person / privacy (`CS15`) → Immediate polite exit without disclosing account details.

---

## 4. Scalability Math: Pilot → 5 Lakh/Day (Brief) → 10 Lakh/Day (2× Headroom)

In Indian GT telecalling, **telephony concurrency during the `17:00–19:00` peak window**—not average daily volume—determines system sizing. Using the exact window distribution from `Marico_Synthetic_Data.xlsx` (**40% traffic in the 2-hour 17:00–19:00 peak**) and **Little's Law** ($C = \lambda \times \bar{T}$):

| Sizing Parameter | Pilot (1 State) | 5 Lakh/Day (Brief Target) | 10 Lakh/Day (2× Scale Headroom) | Basis / Formula |
|---|---:|---:|---:|---|
| **Target Retailers / Day** | 10,000 | **5,00,000** | **10,00,000** | Brief requirement vs. 2× surge capacity |
| **Total Dial Attempts / Day** | 17,000 | 8,50,000 | 17,00,000 | 1.7 avg attempts/outlet (3-attempt policy) |
| **Connected Calls / Day (65% cum.)** | 6,500 | 3,25,000 | 6,50,000 | Industry B2B GT connect benchmark |
| **Peak 2h Window Share (17:00–19:00)** | 40% | 40% | 40% | Exact `Retailer_Preferences` distribution |
| **Peak Dial Attempts (in 7,200 s)** | 6,800 | 3,40,000 | 6,80,000 | $0.40 \times \text{Daily Dials}$ |
| **Peak Dial Rate (Avg / 1.5× Burst CPS)** | 0.9 / 1.4 CPS | **47.2 / 71 CPS** | **94.4 / 142 CPS** | $\text{Peak Dials} / 7{,}200\text{ s}$ |
| **Peak Connected Calls (in 7,200 s)** | 2,600 | 1,30,000 | 2,60,000 | $0.40 \times \text{Connected Calls}$ |
| **Concurrent Connected Calls (AHT = 120 s)** | 43 | **2,167** | **4,333** | $( \text{Peak Connected} / 7{,}200 ) \times 120$ |
| **Concurrent Ringing / AMD Channels (25 s)** | 15 | 729 | 1,458 | $( \text{Peak Unconnected} / 7{,}200 ) \times 25$ |
| **Total Peak SIP Channels (+35% Erlang/Callback)** | **80** | **~3,900 – 4,000** | **~7,800 – 8,000** | Includes missed-call inbound spillover |
| **LiveKit Agent Pods (20 calls / 4vCPU-8GB pod)** | 4 pods | **180 – 200 pods** | **360 – 400 pods** | KEDA autoscaled on active jobs (not CPU) |
| **Off-Peak Standby Pods (20:00–09:00 IST)** | 2 pods | 6 pods | 10 pods | ~65% compute savings vs. static fleet |
| **Peak DMS Order Events / Sec** | <1 /s | ~12 /s | ~24 /s | Trivially handled by 12-partition Kafka |

### Key Scaling Engineering Decisions
1. **Multi-Carrier SIP Trunking (Telephony Fails First):** Never depend on a single carrier. Split the 4,000–8,000 SIP channels active-active across **Exotel vSIP + Airtel IQ + Jio Business** with weighted round-robin routing, regional DID pools (local state caller IDs lift pickup by 7–10%), and automatic carrier failover.
2. **Kubernetes + KEDA Predictive Pre-Warming:** Autoscale LiveKit Agent pods on **active job count / Redis queue depth** (never CPU), pre-warm 15 minutes before each calling window (`11:45`, `14:45`, `16:45` IST), and set `terminationGracePeriodSeconds: 600` (> max call duration) so deployments never drop live retailer calls.
3. **Regional Multi-AZ Deployment (India Data Residency):** Deploy active-active clusters in **Mumbai (`ap-south-1`)** and **Hyderabad (`ap-south-2`)** to keep SIP media hops <60 ms nationwide and guarantee 100% India data residency.
4. **Pre-Call Smart Basket Materialization:** Nightly batch + incremental DMS inventory webhooks pre-compute every retailer's `SmartBasket` JSON in Redis before `09:30 IST`. Zero heavy SQL joins happen during a live phone call.
5. **Distributor-Sharded Inventory Reservations:** Redis keys `inv:{distributor_id}:{sku_id}` isolate lock contention to the distributor level (~100–300 retailers per distributor), preventing global bottlenecks even at 10L calls/day.

---

## 5. Multi-Geography & 10-Language Scaling Strategy

- **Language-Specific Voice Pipelines:** Map each retailer's `Preferred_Language` to region-native ASR/TTS pairs (`hi-IN`, `ta-IN`, `te-IN`, `mr-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `bn-IN`, `or-IN`, `as-IN`) with mid-call dynamic switching (`switch_language` tool) for Hinglish/Tanglish speakers.
- **Spoken-First Prompts (Zero Markdown):** Keep system prompts lean (<900 tokens) and enforce spoken Indian number phrasing (*"dus piece"*, *"ek litre"*), 1–2 sentence turns, and zero symbols (`₹`, bullets, SKU codes) in TTS output.
- **Local Dialect & Product Lexicon Injection:** Inject distributor-region phonetic aliases (e.g., *"Pouch"*, *"Petti"*, *"Dabba"*, *"Nariyal Tel"*, *"Saffola peela"*) into ASR hotword boosting and `search_products()` synonym maps.

---

## 6. Governance, Compliance & Phased Rollout Roadmap

### Regulatory Compliance (India 2026–2027)
- **TRAI TCCCPR (140 / 1600 Series):** Register Marico's Principal Entity on DLT, use whitelisted transactional/service headers for existing B2B trade relationships, enforce real-time DND scrubbing + instant in-call DNC opt-out (`dnc_updates.jsonl` → global blocklist within <5 s).
- **DPDP Act 2023 & Rules 2025 (Full Enforcement: May 13, 2027):** B2B proprietor phone numbers and call recordings constitute personal data under DPDPA. Play a 3-second regional-language recording/AI disclosure at call start, maintain auditable consent logs, store recordings encrypted in India with 90-day retention auto-purge, and support erasure/opt-out requests.

### 4-Phase Production Rollout (Prototype → 5L+ Outlets)
| Phase | Timeline | Scope | Exit Gate / KPI Target |
|---|---|---|---|
| **Phase 1: Shadow Pilot** | Weeks 1–4 | 2,000 outlets, 2 states (Hindi + Tamil), 20 distributors | >95% order accuracy vs human audit; <1.0 s P50 latency; zero DNC/stock-cap breaches |
| **Phase 2: Regional Scale** | Months 2–3 | 50,000 outlets, 5 languages, live Botree/Bizom DMS webhook sync | ≥28% order conversion on connected calls; +8–12% AOV via Smart Basket; <5% escalation rate |
| **Phase 3: National SETU 2.0 Scale** | Months 4–6 | **5,00,000 outlets/day**, all 10 languages, active-active Mumbai + Hyderabad clusters | Cost per order ≤₹12–₹18 (vs ₹45–₹85 human); 99.9% DMS sync SLA; 100% automated QA |
| **Phase 4: 2× Peak & Autonomous Optimization** | Months 7–12 | **10,00,000 outlets/day** festival surge capacity + WhatsApp voice/order-confirmation loop + closed-loop RL on SOQ acceptance | +15% assortment penetration (Saffola Foods / Personal Care); full DPDP May 2027 audit readiness |
