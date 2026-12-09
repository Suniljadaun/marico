# Marico AI-Powered General Trade Telecaller (Project SETU 2.0)

An autonomous, multilingual voice ordering prototype and pan-India 5L–10L outlets/day architecture built for the **Marico AI General Trade Telecalling Build Challenge**.

The system pairs **Gemini Flash-Lite tool calling** with a **deterministic Python + Redis guardrail engine** so the LLM handles natural code-mixed retailer conversations across **10 Indian languages**, while deterministic services own TRAI DNC gating, distributor billing prices, atomic stock reservation, unit disambiguation, mandatory readback, and partitioned DMS order writes.

---

## Key Highlights

- **10 Indian Languages + Mid-Call Switching (`CS05`)**: Hindi, Tamil, Telugu, Marathi, Gujarati, Kannada, Malayalam, Bengali, Odia, and Assamese via browser Web Speech API + Microsoft `edge-tts` neural voices (mapping 1-to-1 to Sarvam Saaras V4 + Bulbul V4 Flash in production).
- **Zero Hallucinated Orders or Oversells**: All cart math uses `Distributor_Billing_Price_INR` (never MRP), blocks out-of-stock SKUs (`CS03`), caps excess quantities via atomic Redis-Lua / striped CAS locks (`scale_store.py`), clarifies box-vs-piece ambiguity (`CS07`), and requires explicit itemised readback before order commit.
- **Fault-Isolated DMS Outbox (`dms_dispatcher.py`)**: Distributor-partitioned async event worker with idempotency-key deduplication, exponential backoff retries, per-distributor circuit breaker, and a durable Dead-Letter Queue (`dms_dlq.jsonl`).
- **Proven Unit Economics (`unit_economics.xlsx`)**: **INR 35.00 Cost per Order** (-65.2% vs. INR 100.51 human telecalling), **INR 151.4 Cr/year Opex savings** at 5 Lakh outlets/day (3,909 peak SIP channels; 7,819 at 10L/day 2× surge headroom), and **0.14-month payback**.

---

## Repository Structure

```text
.
├── Marico_Synthetic_Data.xlsx                       # 100 retailers, 10 distributors, 20 SKUs, 19 scenarios
├── requirements.txt                                 # Zero-cost Python dependencies
└── marico_telecaller/
    ├── load_test.py                                 # Runnable 500-call concurrency & latency benchmark
    ├── component_1_business_logic/
    │   ├── data_loader.py                           # Typed Excel loader for all 6 sheets
    │   ├── scheduler.py                             # TRAI DNC gate + overdue replenishment dial queue
    │   └── recommender.py                           # Spike-normalized SOQ + stock-verified cross-sell
    ├── component_2_order_tools/
    │   ├── session_store.py                         # Stateful call & cart ledger
    │   ├── scale_store.py                           # Redis-Lua & striped-lock atomic stock reservation
    │   ├── order_tools.py                           # Deterministic LLM tool guardrails (stock, units, readback)
    │   ├── event_writer.py                          # Idempotent DMS/CRM JSONL event outbox
    │   └── dms_dispatcher.py                        # Distributor-partitioned async outbox, circuit breaker & DLQ
    ├── component_3_voice_agent/
    │   ├── prompts.py                               # Lean (~850-token) multilingual persona & voice config
    │   ├── agent.py                                 # Gemini Flash-Lite function-calling loop w/ failover
    │   └── test_scenarios.py                        # 11/11 offline guardrail suite + 6 live E2E surprise tests
    ├── component_4_voice_ui/
    │   ├── api.py                                   # FastAPI backend (queue, call turns, Edge-TTS, DMS outbox)
    │   └── index.html                               # Live two-way multilingual voice console & state inspector
    ├── deploy/
    │   ├── Dockerfile                               # Non-root Python 3.12 container (4 Uvicorn workers)
    │   ├── docker-compose.yml                       # Local FastAPI + Redis 7 atomic hot-state stack
    │   └── k8s_livekit_keda.yaml                    # Production K8s + KEDA autoscaling (20->400 pods, 600s drain)
    └── component_5_submission/
        ├── Solution_Presentation_5_Slides.pptx      # 5-slide architecture, stack & integrations deck
        ├── ScalabilityApproach3Slides.pdf           # 3-slide Pilot -> 5L & 10L/day scalability deck
        ├── architecture_10L_scale.md                # Full technical design & 10L surge blueprint
        └── unit_economics.xlsx                      # Dynamic 4-tab financial & concurrency model (142 formulas)
```

---

## Quick Start (Local Windows / macOS / Linux)

### 1. Create a virtual environment and install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure your Gemini API key
Create a `.env` file in the repository root (already excluded by `.gitignore`):
```env
GEMINI_API_KEY=your_gemini_api_key_here
```

### 3. Run the deterministic guardrail test suite (0 API calls)
```powershell
python marico_telecaller\component_3_voice_agent\test_scenarios.py
```
Expected output: **`OFFLINE DETERMINISTIC GUARDRAIL SUITE: 11/11 PASSED`**.

To run the live Gemini E2E surprise scenarios (requires `GEMINI_API_KEY`):
```powershell
python marico_telecaller\component_3_voice_agent\test_scenarios.py --live
```

### 4. Run the Scale, Concurrency & Fault-Tolerance Benchmarks (0 API calls)
```powershell
# 500-call concurrent benchmark (~300+ calls/sec, 0 oversells across 200 SKUs, P99 < 0.2 ms)
python marico_telecaller\load_test.py --calls 500

# 60-thread atomic inventory race test (Redis-Lua when REDIS_URL is set, striped CAS locally)
python marico_telecaller\component_2_order_tools\scale_store.py

# Partitioned DMS outbox test (idempotency dedupe, transient retry recovery, circuit breaker + DLQ)
python marico_telecaller\component_2_order_tools\dms_dispatcher.py
```

### 5. Launch the interactive multilingual Voice UI
```powershell
python marico_telecaller\component_4_voice_ui\api.py
```
Open **`http://127.0.0.1:8000`** in Chrome or Edge (or run `docker compose -f marico_telecaller/deploy/docker-compose.yml up --build` to launch FastAPI + Redis 7 together):
- Click a **DNC** retailer (`R001`, `R025`, `R082`) to verify the hard `403 Forbidden` TRAI block.
- Select any active retailer (e.g., `R062 · Ganesh Provision Store`), speak via microphone or use the quick-test buttons to verify mid-call language switching, OOS substitution, box-vs-piece disambiguation, live cart math, and idempotent DMS JSONL events.

---

## Submission Deliverables (`marico_telecaller/component_5_submission/`)

| Deliverable | Description |
| :--- | :--- |
| `Solution_Presentation_5_Slides.pptx` | 5-slide executive deck covering architecture, zero-cost vs. production stack, guardrails, and ROI |
| `ScalabilityApproach3Slides.pdf` | 3-slide scaling blueprint from Pilot to 5 Lakh/day (3,909 peak SIP) & 10 Lakh/day (2× surge) |
| `unit_economics.xlsx` | 4-tab Excel model comparing human vs. AI CPO, peak-window concurrency, and 5L/10L P&L |
| `architecture_10L_scale.md` | Deep-dive technical architecture covering LiveKit, KEDA, Redis, Kafka DMS mesh, TRAI & DPDP |
