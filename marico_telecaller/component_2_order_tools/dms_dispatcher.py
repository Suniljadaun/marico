"""
Component 2 - Scale Upgrade 2: dms_dispatcher.py
Production-grade Async Distributor-Partitioned DMS Outbox Dispatcher:
- Mirrors Kafka `orders.confirmed` partitioned by `distributor_id` so a slow/offline
  Tally or Botree DMS endpoint never head-of-line blocks healthy distributors.
- Enforces idempotency-key deduplication (zero duplicate distributor invoices on retry).
- Implements per-distributor Circuit Breaker + exponential backoff retries + durable
  Dead-Letter Queue (`outputs/dms_dlq.jsonl`) for zero lost orders at 5L-10L outlets/day.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "outputs"


@dataclass
class CircuitBreakerState:
    failure_count: int = 0
    open_until_mono: float = 0.0
    threshold: int = 3
    cooldown_sec: float = 10.0

    def is_open(self) -> bool:
        return time.monotonic() < self.open_until_mono

    def record_success(self) -> None:
        self.failure_count = 0
        self.open_until_mono = 0.0

    def record_failure(self) -> None:
        self.failure_count += 1
        if self.failure_count >= self.threshold:
            self.open_until_mono = time.monotonic() + self.cooldown_sec


@dataclass
class DispatchMetrics:
    delivered: int = 0
    deduplicated: int = 0
    retried: int = 0
    dlq_parked: int = 0
    circuit_short_circuited: int = 0
    latencies_ms: List[float] = field(default_factory=list)


class PartitionedDMSDispatcher:
    """
    Async outbox worker partitioned by `distributor_id` (1 worker lane per distributor).
    In production, swap the asyncio.Queue lanes for Kafka consumer group partitions
    feeding Botree, Bizom, Tally, and SAP S/4HANA webhooks.
    """

    def __init__(
        self,
        sink_fn: Callable[[Dict[str, Any]], Awaitable[bool]],
        output_dir: Optional[Path] = None,
        max_retries: int = 3,
        base_backoff_sec: float = 0.02,
        breaker_threshold: int = 3,
        breaker_cooldown_sec: float = 5.0,
    ) -> None:
        self.sink_fn = sink_fn
        self.output_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.dlq_path = self.output_dir / "dms_dlq.jsonl"
        self.delivered_path = self.output_dir / "dms_delivered.jsonl"

        self.max_retries = max_retries
        self.base_backoff_sec = base_backoff_sec
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown_sec = breaker_cooldown_sec

        self._seen_keys: Set[str] = set()
        self._breakers: Dict[str, CircuitBreakerState] = {}
        self._queues: Dict[str, asyncio.Queue[Dict[str, Any]]] = {}
        self._workers: Dict[str, asyncio.Task[None]] = {}
        self.metrics = DispatchMetrics()

    def _get_breaker(self, distributor_id: str) -> CircuitBreakerState:
        if distributor_id not in self._breakers:
            self._breakers[distributor_id] = CircuitBreakerState(
                threshold=self.breaker_threshold,
                cooldown_sec=self.breaker_cooldown_sec,
            )
        return self._breakers[distributor_id]

    def _append_jsonl(self, path: Path, payload: Dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")

    async def enqueue(self, event: Dict[str, Any]) -> str:
        """
        Enqueues a confirmed order event into its distributor partition.
        Returns 'ENQUEUED' or 'DUPLICATE_IGNORED'.
        """
        idem_key = event.get("idempotency_key") or f"{event.get('call_id')}:{event.get('order_id')}"
        if idem_key in self._seen_keys:
            self.metrics.deduplicated += 1
            return "DUPLICATE_IGNORED"
        self._seen_keys.add(idem_key)

        dist_id = event.get("distributor_id", "UNKNOWN")
        if dist_id not in self._queues:
            q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
            self._queues[dist_id] = q
            self._workers[dist_id] = asyncio.create_task(self._partition_worker(dist_id, q))

        await self._queues[dist_id].put(event)
        return "ENQUEUED"

    async def _partition_worker(
        self, distributor_id: str, queue: asyncio.Queue[Dict[str, Any]]
    ) -> None:
        breaker = self._get_breaker(distributor_id)
        while True:
            event = await queue.get()
            t0 = time.perf_counter()
            try:
                if breaker.is_open():
                    self.metrics.circuit_short_circuited += 1
                    self._park_dlq(event, reason="CIRCUIT_BREAKER_OPEN")
                    continue

                delivered = False
                last_error = "DMS_REJECTED"
                for attempt in range(1, self.max_retries + 1):
                    try:
                        ok = await self.sink_fn(event)
                        if ok:
                            delivered = True
                            breaker.record_success()
                            break
                    except Exception as exc:
                        last_error = f"{type(exc).__name__}: {exc}"

                    if attempt < self.max_retries:
                        self.metrics.retried += 1
                        backoff = self.base_backoff_sec * (2 ** (attempt - 1))
                        jitter = random.uniform(0.0, backoff * 0.25)
                        await asyncio.sleep(backoff + jitter)

                if delivered:
                    self.metrics.delivered += 1
                    self.metrics.latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    self._append_jsonl(
                        self.delivered_path,
                        {
                            "idempotency_key": event.get("idempotency_key"),
                            "order_id": event.get("order_id"),
                            "distributor_id": distributor_id,
                            "dms_sync_status": "SYNCED",
                            "synced_at_utc": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                else:
                    breaker.record_failure()
                    self._park_dlq(event, reason=last_error)
            finally:
                queue.task_done()

    def _park_dlq(self, event: Dict[str, Any], reason: str) -> None:
        self.metrics.dlq_parked += 1
        self._append_jsonl(
            self.dlq_path,
            {
                "dlq_timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "reason": reason,
                "distributor_id": event.get("distributor_id"),
                "idempotency_key": event.get("idempotency_key"),
                "original_event": event,
            },
        )

    async def drain_and_close(self) -> DispatchMetrics:
        """Waits for all distributor partitions to flush cleanly, then stops workers."""
        await asyncio.gather(*(q.join() for q in self._queues.values()))
        for task in self._workers.values():
            task.cancel()
        await asyncio.gather(*self._workers.values(), return_exceptions=True)
        return self.metrics


async def _run_dispatcher_selftest() -> None:
    """
    Simulates 50 orders across 10 distributors (D001-D010) + 5 duplicate retries:
    - D003 has transient 503 flakiness (recovers on retry 2).
    - D007 has a hard DMS outage (trips circuit breaker & parks cleanly in DLQ).
    - All other 8 distributors sync in parallel with zero head-of-line blocking.
    """
    attempt_counter: Dict[str, int] = {}

    async def mock_dms_webhook(event: Dict[str, Any]) -> bool:
        dist_id = event["distributor_id"]
        key = event["idempotency_key"]
        attempt_counter[key] = attempt_counter.get(key, 0) + 1
        await asyncio.sleep(0.002)  # 2 ms simulated network RTT

        if dist_id == "D007":
            raise ConnectionError("Botree DMS endpoint unreachable (503)")
        if dist_id == "D003" and attempt_counter[key] == 1:
            raise TimeoutError("Transient Tally gateway timeout")
        return True

    test_out = DEFAULT_OUTPUT_DIR / "_dispatcher_selftest"
    for f in ("dms_dlq.jsonl", "dms_delivered.jsonl"):
        p = test_out / f
        if p.exists():
            p.unlink()

    dispatcher = PartitionedDMSDispatcher(
        sink_fn=mock_dms_webhook,
        output_dir=test_out,
        max_retries=3,
        base_backoff_sec=0.005,
        breaker_threshold=2,
        breaker_cooldown_sec=5.0,
    )

    events: List[Dict[str, Any]] = []
    for i in range(50):
        dist = f"D{(i % 10) + 1:03d}"
        events.append(
            {
                "event_type": "SECONDARY_SALES_ORDER_CREATED",
                "idempotency_key": f"CALL-T{i:03d}:ORD-{i:03d}",
                "order_id": f"ORD-{i:03d}",
                "call_id": f"CALL-T{i:03d}",
                "distributor_id": dist,
                "order_value_inr": 5946.0,
            }
        )
    # Inject 5 exact duplicate retries to verify idempotency
    events.extend(events[:5])

    for ev in events:
        await dispatcher.enqueue(ev)

    m = await dispatcher.drain_and_close()
    lats = sorted(m.latencies_ms)
    p50 = lats[len(lats) // 2] if lats else 0.0
    p95 = lats[int(len(lats) * 0.95)] if lats else 0.0

    assert m.delivered == 45, f"Expected 45 delivered (9 healthy/recovered dists x 5), got {m.delivered}"
    assert m.deduplicated == 5, f"Expected 5 duplicates ignored, got {m.deduplicated}"
    assert m.dlq_parked == 5, f"Expected 5 D007 outage orders parked in DLQ, got {m.dlq_parked}"
    assert m.circuit_short_circuited >= 1, "Expected D007 circuit breaker to trip!"

    print("=== PARTITIONED DMS DISPATCHER SELF-TEST PASSED ===")
    print(f"  Delivered: {m.delivered}/45 healthy+transient | Deduplicated: {m.deduplicated} (0 double-billing)")
    print(f"  Transient Retries Recovered (D003): {m.retried} | Outage DLQ Parked (D007): {m.dlq_parked}")
    print(f"  Circuit Breaker Short-Circuits (D007): {m.circuit_short_circuited}")
    print(f"  Healthy Partition Latency -> P50: {p50:.2f} ms | P95: {p95:.2f} ms")


if __name__ == "__main__":
    asyncio.run(_run_dispatcher_selftest())