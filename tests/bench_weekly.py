"""回放 6000 张票据、32 路并发的性能基准。

运行：python3 -m tests.bench_weekly
验收：95% 查询不超过 250ms，峰值内存不超过 256MiB。
"""

import resource
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.access import Actor
from app.service import CatalogService

TICKETS = 6000
CONCURRENCY = 32
REQUESTS_PER_WORKER = 8
P95_LIMIT_MS = 250
MEMORY_LIMIT_BYTES = 256 * 1024 * 1024
VIEWER = Actor("bench-viewer", "viewer")
PUBLISHER = Actor("bench-publisher", "publisher")


def seed_6000(service):
    generation = service.seed()["generation"]
    events, batches = [], {}
    for index in range(TICKETS):
        batch = f"B{index % 40}"
        checks = 6 + (index % 95)
        errors = index % max(1, checks // 4)
        events.append({"id": f"T-{index:05d}", "sequence": 1,
                       "record": {"id": f"T-{index:05d}", "kind": "ticket", "learner": f"学员{index % 12}",
                                  "batch": batch, "week": 7, "checks": checks, "errors": errors,
                                  "status": "approved", "rubric_revision": "QC-2", "skill": "speaker"}})
        total = batches.setdefault(batch, [0, 0, 0])
        total[0] += checks
        total[1] += errors
        total[2] += 1
    # 分批入库，单批不超过 MAX_RECORDS(2000)。
    for start in range(0, len(events), 1000):
        service.edit(PUBLISHER, "ingest", {"events": events[start:start + 1000]}, f"ingest-{start}")
    with service.store.transaction() as db:
        from app.releases import active
        from app.policies import get
        policy = get(db, active(db)["revision"])
    staged = service.edit(PUBLISHER, "stage", {"policy": {**policy, "bench": True}}, "stage-bench")
    generation = service.edit(PUBLISHER, "publish",
                              {"revision": staged["revision"], "expected_generation": generation},
                              "publish-bench")["generation"]
    reconcile_payload = {"batches": [
        {"id": bid, "checks": values[0], "errors": values[1], "tickets": values[2]}
        for bid, values in sorted(batches.items())]}
    return generation, reconcile_payload


def percentile(sorted_values, pct):
    index = min(len(sorted_values) - 1, int(round((pct / 100) * (len(sorted_values) - 1))))
    return sorted_values[index]


def main():
    with tempfile.TemporaryDirectory(prefix="bench-weekly-") as directory:
        service = CatalogService(Path(directory) / "bench.sqlite3")
        generation, reconcile_payload = seed_6000(service)
        assert service.reconcile_tickets(VIEWER, reconcile_payload)
        latencies = []

        def worker(_):
            local = []
            for learner in range(12):
                start = time.perf_counter()
                service.weekly_summary(VIEWER, {"learner": f"学员{learner}", "week": 7})
                local.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            service.weekly_roster(VIEWER, {"week": 7})
            local.append((time.perf_counter() - start) * 1000)
            return local

        begin = time.perf_counter()
        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            for local in pool.map(worker, range(REQUESTS_PER_WORKER)):
                latencies.extend(local)
        elapsed = time.perf_counter() - begin
        ordered = sorted(latencies)
        p95 = percentile(ordered, 95)
        peak_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        print(f"generation={generation} tickets={TICKETS} concurrency={CONCURRENCY}")
        print(f"requests={len(latencies)} elapsed={elapsed:.2f}s")
        print(f"p50={percentile(ordered, 50):.1f}ms p95={p95:.1f}ms max={ordered[-1]:.1f}ms")
        print(f"peak_memory={peak_bytes / 1024 / 1024:.1f}MiB (limit 256MiB)")
        assert p95 <= P95_LIMIT_MS, f"p95 {p95:.1f}ms exceeds {P95_LIMIT_MS}ms"
        assert peak_bytes <= MEMORY_LIMIT_BYTES, "peak memory exceeds 256MiB"
        print("PASS")


if __name__ == "__main__":
    main()
