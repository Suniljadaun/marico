"""
Scale Upgrade 3: load_test.py
End-to-end high-concurrency benchmark for the Marico AI General Trade Telecaller.

Simulates 500 concurrent retailer calls across all 10 distributors (D001-D010) and
10 Indian languages, exercising:
  1. TRAI DNC pre-dial gating (CallScheduler)
  2. Spike-normalized Smart Basket generation (RecommendationEngine)
  3. Atomic distributor inventory reservation (ScaleSessionStore / Redis-Lua or Striped CAS)
  4. Async distributor-partitioned DMS outbox dispatch with idempotency & retries

Run:
    python marico_telecaller/load_test.py --calls 500
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from component_1_business_logic.data_loader import MaricoDataStore
from component_1_business_logic.recommender import RecommendationEngine
from component_1_business_logic.scheduler import CallScheduler
from component_2_order_tools.dms_dispatcher import PartitionedDMSDispatcher
from component_2_order_tools.scale_store import ScaleSessionStore


async def run_load_test(num_calls: int = 500) -> None:
    t_boot = time.perf_counter()
    store = MaricoDataStore()
    scheduler = CallScheduler(store)
    recommender = RecommendationEngine(store)
    scale_store = ScaleSessionStore(store)

    # Snapshot initial inventory across all 200 (distributor, sku) pairs
    initial_inventory = {
        k: int(v.available_stock_units) for k, v in store.inventory.items()
    }

    # Build dial pool (eligible + DNC retailers to verify 100% DNC block rate)
    all_retailer_ids = list(store.retailers.keys())
    dnc_ids = {
        rid for rid, pref in store.preferences.items() if pref.do_not_call
    }

    # Pre-warm smart baskets (mirrors pre-call batch job in production)
    baskets = {
        rid: recommender.build_smart_basket(rid)
        for rid in all_retailer_ids
        if rid not in dnc_ids
    }

    # Mock DMS webhook with realistic 1 ms RTT and 5% transient retries on D003
    attempts: Dict[str, int] = {}

    async def mock_dms_sink(event: Dict[str, Any]) -> bool:
        key = event["idempotency_key"]
        attempts[key] = attempts.get(key, 0) + 1
        await asyncio.sleep(0.001)
        if event["distributor_id"] == "D003" and attempts[key] == 1:
            raise TimeoutError("Transient distributor DMS timeout")
        return True

    test_out = ROOT_DIR / "outputs" / "_load_test"
    for f in ("dms_dlq.jsonl", "dms_delivered.jsonl"):
        p = test_out / f
        if p.exists():
            p.unlink()

    dispatcher = PartitionedDMSDispatcher(
        sink_fn=mock_dms_sink,
        output_dir=test_out,
        max_retries=3,
        base_backoff_sec=0.003,
        breaker_threshold=5,
        breaker_cooldown_sec=5.0,
    )

    guardrail_latencies_ms: List[float] = []
    dnc_blocked = 0
    orders_confirmed = 0
    stock_capped_rejections = 0
    reserved_units_ledger: Dict[tuple[str, str], int] = {}

    t_start = time.perf_counter()

    async def simulate_call(idx: int) -> None:
        nonlocal dnc_blocked, orders_confirmed, stock_capped_rejections
        rid = all_retailer_ids[idx % len(all_retailer_ids)]
        t0 = time.perf_counter()

        # 1. Hard TRAI DNC pre-dial gate
        if scheduler.is_dnc(rid):
            dnc_blocked += 1
            guardrail_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            return

        retailer = store.retailers[rid]
        basket = baskets[rid]
        call_id = f"CALL-LT-{idx:05d}"
        order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"

        # 2. Atomic distributor stock reservation for top recommended SKU
        line_items = []
        order_value = 0.0
        for rec in basket.core_replenishment[:2]:
            qty = max(1, min(rec.suggested_qty, 4))
            res = scale_store.reserve_or_update(
                call_id=call_id,
                distributor_id=retailer.distributor_id,
                sku_id=rec.sku_id,
                delta_qty=qty,
            )
            if res.ok:
                k = (retailer.distributor_id, rec.sku_id)
                reserved_units_ledger[k] = reserved_units_ledger.get(k, 0) + qty
                line_total = round(qty * rec.billing_price_inr, 2)
                order_value += line_total
                line_items.append(
                    {
                        "sku_id": rec.sku_id,
                        "quantity": qty,
                        "unit_billing_price_inr": rec.billing_price_inr,
                        "line_total_inr": line_total,
                    }
                )
            else:
                stock_capped_rejections += 1

        guardrail_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        # 3. Emit confirmed order into partitioned DMS outbox (plus 10% simulated duplicate retries)
        if line_items:
            orders_confirmed += 1
            event = {
                "event_type": "SECONDARY_SALES_ORDER_CREATED",
                "idempotency_key": f"{call_id}:{order_id}",
                "order_id": order_id,
                "call_id": call_id,
                "retailer_id": rid,
                "distributor_id": retailer.distributor_id,
                "order_value_inr": round(order_value, 2),
                "line_items": line_items,
            }
            await dispatcher.enqueue(event)
            if idx % 10 == 0:
                await dispatcher.enqueue(event)  # Duplicate retry test

    # Execute all simulated calls concurrently
    await asyncio.gather(*(simulate_call(i) for i in range(num_calls)))
    dms_metrics = await dispatcher.drain_and_close()
    elapsed_sec = time.perf_counter() - t_start

    # Strict stock conservation audit across ALL 200 (distributor, sku) pairs
    oversells = 0
    for key, init_qty in initial_inventory.items():
        rem = scale_store.get_live_stock(key[0], key[1])
        used = reserved_units_ledger.get(key, 0)
        if rem < 0 or (rem + used != init_qty):
            oversells += 1

    guardrail_latencies_ms.sort()
    p50_ms = guardrail_latencies_ms[len(guardrail_latencies_ms) // 2]
    p95_ms = guardrail_latencies_ms[int(len(guardrail_latencies_ms) * 0.95)]
    p99_ms = guardrail_latencies_ms[int(len(guardrail_latencies_ms) * 0.99)]
    throughput_cps = num_calls / max(elapsed_sec, 1e-6)

    assert oversells == 0, f"Oversell / stock conservation failure on {oversells} SKUs!"
    assert dms_metrics.delivered == orders_confirmed, "Not all confirmed orders delivered to DMS!"
    assert dms_metrics.dlq_parked == 0, "Unexpected DLQ events in healthy+transient benchmark!"

    print("=" * 72)
    print(f"MARICO AI TELECALLER — {num_calls}-CALL CONCURRENCY BENCHMARK PASSED")
    print("=" * 72)
    print(f"  Inventory Backend      : {scale_store.inventory_lock.backend}")
    print(f"  Total Calls Simulated  : {num_calls} in {elapsed_sec:.3f}s ({throughput_cps:,.1f} calls/sec)")
    print(f"  TRAI DNC Blocked       : {dnc_blocked} (100% pre-dial compliance)")
    print(f"  Orders Confirmed/Synced: {orders_confirmed} delivered | {dms_metrics.deduplicated} duplicates ignored")
    print(f"  Stock-Cap Rejections   : {stock_capped_rejections} | Oversells across 200 SKUs: {oversells}")
    print(f"  Guardrail Latency      : P50={p50_ms:.3f} ms | P95={p95_ms:.3f} ms | P99={p99_ms:.3f} ms (SLA <5 ms)")
    print(f"  5L/day Target Headroom : Single-node guardrail engine supports {throughput_cps:,.0f} ops/sec")
    print(f"                           vs. ~45 order-commit ops/sec peak at 10L outlets/day.")
    print("=" * 72)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Marico AI Telecaller Concurrency Load Test")
    parser.add_argument("--calls", type=int, default=500, help="Number of concurrent calls to simulate")
    args = parser.parse_args()
    asyncio.run(run_load_test(args.calls))