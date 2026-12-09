"""
Component 4 - File 1: api.py
FastAPI backend powering the Live Two-Way Voice Demo & Ops Console:
- Serves the browser UI at http://127.0.0.1:8000
- Exposes priority dial queue, live call start/turn endpoints, and persisted DMS outputs
- Streams free Microsoft Neural Indian speech (MP3) via edge-tts StreamingResponse
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

# Allow running directly as a script OR via uvicorn
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from component_1_business_logic.data_loader import MaricoDataStore
from component_1_business_logic.recommender import RecommendationEngine
from component_1_business_logic.scheduler import CallScheduler
from component_2_order_tools.event_writer import DMSEventWriter
from component_2_order_tools.session_store import SessionStore
from component_3_voice_agent.agent import MaricoVoiceAgent

# -----------------------------
# 1. Initialize Shared Services
# -----------------------------
store = MaricoDataStore()
scheduler = CallScheduler(store)
recommender = RecommendationEngine(store)
sessions = SessionStore(store)
writer = DMSEventWriter()
agent = MaricoVoiceAgent(store, scheduler, recommender, sessions, writer)

app = FastAPI(title="Marico AI General Trade Telecaller", version="1.0.0")
UI_PATH = Path(__file__).resolve().parent / "index.html"


# -----------------------------
# 2. Pydantic Request Schemas
# -----------------------------
class StartCallRequest(BaseModel):
    retailer_id: str
    bypass_dnc_for_demo: bool = False


class TurnRequest(BaseModel):
    call_id: str
    text: str


class TTSRequest(BaseModel):
    text: str
    voice: str = "hi-IN-MadhurNeural"


# -----------------------------
# 3. API Endpoints
# -----------------------------
@app.get("/")
async def serve_ui():
    """Serves the browser-based two-way voice & ops console."""
    if not UI_PATH.exists():
        raise HTTPException(status_code=404, detail="index.html not found yet.")
    return FileResponse(UI_PATH)


@app.get("/api/queue")
async def get_call_queue(hour: Optional[int] = None):
    """Returns prioritized dial queue, window load distribution, and DNC list."""
    queue = scheduler.build_call_queue(current_hour=hour, limit=25)
    dnc_list = [
        {
            "retailer_id": r.retailer_id,
            "retailer_name": r.retailer_name,
            "preferred_language": r.preferred_language,
            "distributor_id": r.distributor_id,
        }
        for r in store.retailers.values()
        if scheduler.is_dnc(r.retailer_id)
    ]
    return {
        "window_distribution": scheduler.get_window_distribution(),
        "queue": [asdict(c) for c in queue],
        "dnc_blocked": dnc_list,
    }


@app.post("/api/call/start")
async def start_call(req: StartCallRequest):
    """Starts an outbound AI call and returns greeting, voice config, and Smart Basket."""
    try:
        turn = agent.start_call(
            req.retailer_id, bypass_dnc_for_demo=req.bypass_dnc_for_demo
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Retailer {req.retailer_id} not found.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    basket = recommender.build_smart_basket(req.retailer_id)
    return {
        "call_id": turn.call_id,
        "agent_text": turn.agent_text,
        "active_language": turn.active_language,
        "voice_config": turn.voice_config,
        "model_used": turn.model_used,
        "session_state": turn.session_state,
        "smart_basket": {
            "core": [asdict(x) for x in basket.core_replenishment],
            "cross_sell": asdict(basket.cross_sell) if basket.cross_sell else None,
            "oos_alerts": {k: [asdict(s) for s in v] for k, v in basket.oos_alerts.items()},
        },
    }


@app.post("/api/call/message")
async def send_message(req: TurnRequest):
    """Processes one spoken/typed retailer utterance and returns reply + live state."""
    try:
        turn = agent.send_retailer_message(req.call_id, req.text)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unknown call_id: {req.call_id}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return {
        "call_id": turn.call_id,
        "agent_text": turn.agent_text,
        "active_language": turn.active_language,
        "voice_config": turn.voice_config,
        "latency_ms": turn.latency_ms,
        "model_used": turn.model_used,
        "tool_calls": turn.tool_calls,
        "session_state": turn.session_state,
    }


@app.post("/api/tts")
async def synthesize_tts(req: TTSRequest):
    """Streams real neural Indian voice MP3 audio via edge-tts."""
    import edge_tts

    async def audio_stream():
        communicate = edge_tts.Communicate(req.text, req.voice)
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                yield chunk["data"]

    return StreamingResponse(audio_stream(), media_type="audio/mpeg")


@app.get("/api/outputs")
async def list_emitted_outputs():
    """Returns latest persisted DMS orders, callbacks, escalations, and insights."""
    result: Dict[str, List[Dict[str, Any]]] = {}
    for name in ("orders", "callbacks", "escalations", "market_insights", "dnc_updates"):
        path = writer.output_dir / f"{name}.jsonl"
        rows: List[Dict[str, Any]] = []
        if path.exists():
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            for line in lines[-10:]:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
        result[name] = list(reversed(rows))
    return result


if __name__ == "__main__":
    import uvicorn

    print("Starting Marico AI Telecaller Console at http://127.0.0.1:8000")
    uvicorn.run(app, host="127.0.0.1", port=8000)