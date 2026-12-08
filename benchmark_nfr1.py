import json
import os
import platform
import statistics
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from sqlalchemy import text

from database import engine, SessionLocal, Physician, Slot

BASE_URL = os.getenv("BENCHMARK_BASE_URL", "http://localhost:8000")
CONCURRENCY = 20
TOTAL_REQUESTS = 200


def get_environment_metadata():
    # 1. Machine specs
    cpu_count = os.cpu_count()
    machine_info = f"{platform.system()} {platform.release()} ({platform.machine()}), {cpu_count} vCPU"

    # 2. PostgreSQL version
    pg_version = "Unknown"
    with engine.connect() as conn:
        pg_version = conn.execute(text("SHOW server_version;")).scalar()

    # 3. SQLAlchemy connection pool size
    pool = engine.pool
    pool_info = (
        f"{type(pool).__name__} (pool_size={pool.size()}, "
        f"max_overflow={pool._max_overflow}, total_max={pool.size() + pool._max_overflow})"
    )

    # 4. Load generator host placement
    in_docker = os.path.exists("/.dockerenv")
    is_local = "localhost" in BASE_URL or "127.0.0.1" in BASE_URL
    if in_docker and is_local:
        host_placement = "Same host (executed inside API container targeting localhost)"
    elif is_local:
        host_placement = "Same host (executed on local host OS targeting localhost Docker port)"
    else:
        host_placement = f"Remote host (target={BASE_URL})"

    return {
        "machine": machine_info,
        "postgres_version": f"PostgreSQL {pg_version}",
        "connection_pool": pool_info,
        "load_generator_host": host_placement,
    }


def prepare_benchmark_slots(count):
    """Creates dedicated future slots so benchmark runs cleanly without exhausting seeded slots."""
    db = SessionLocal()
    slot_ids = []
    try:
        phys = db.query(Physician).first()
        base_time = datetime.utcnow() + timedelta(days=10)
        for i in range(count):
            s = Slot(
                physician_id=phys.id,
                start_time=base_time + timedelta(minutes=30 * i),
                end_time=base_time + timedelta(minutes=30 * i + 30),
                status="AVAILABLE",
                version=1,
            )
            db.add(s)
            db.flush()
            slot_ids.append(str(s.id))
        db.commit()
    finally:
        db.close()
    return slot_ids


def send_request(idx, slot_ids):
    """Mixes realistic read (GET /slots) and write (POST /book) traffic across 200 requests."""
    start = time.perf_counter()
    if idx % 2 == 0:
        url = f"{BASE_URL}/api/v1/slots?clinic_code=CLN-CARDIOLOGY"
        req = urllib.request.Request(url, method="GET")
    else:
        slot_id = slot_ids[idx // 2]
        payload = json.dumps({
            "slot_id": slot_id,
            "patient_code": f"PAT-{800000 + idx}",
            "patient_name": f"Bench User {idx}",
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{BASE_URL}/api/v1/book",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
            status_code = resp.status
    except urllib.error.HTTPError as e:
        e.read()
        status_code = e.code
    except Exception:
        status_code = 599

    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return status_code, elapsed_ms


def percentile(sorted_values, p):
    if not sorted_values:
        return 0.0
    k = (len(sorted_values) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_values) - 1)
    return sorted_values[f] + (sorted_values[c] - sorted_values[f]) * (k - f)


def main():
    env = get_environment_metadata()
    write_count = TOTAL_REQUESTS // 2
    slot_ids = prepare_benchmark_slots(write_count)

    # Warm-up request
    send_request(0, slot_ids)

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as executor:
        futures = [executor.submit(send_request, i, slot_ids) for i in range(TOTAL_REQUESTS)]
        results = [f.result() for f in futures]
    wall_elapsed = time.perf_counter() - wall_start

    statuses = [r[0] for r in results]
    latencies = sorted(r[1] for r in results)

    p50 = percentile(latencies, 50)
    p95 = percentile(latencies, 95)
    p99 = percentile(latencies, 99)
    mean_ms = statistics.mean(latencies)
    max_ms = max(latencies)
    count_5xx = sum(1 for s in statuses if s >= 500)
    throughput = TOTAL_REQUESTS / wall_elapsed

    status_summary = {}
    for s in sorted(set(statuses)):
        status_summary[s] = statuses.count(s)

    print("=" * 64)
    print("NFR-1 EMPIRICAL LATENCY BASELINE & ENVIRONMENT REPORT")
    print("=" * 64)
    print(f"Timestamp (UTC)       : {datetime.utcnow().isoformat()}Z")
    print(f"Machine               : {env['machine']}")
    print(f"PostgreSQL Version    : {env['postgres_version']}")
    print(f"Connection Pool Size  : {env['connection_pool']}")
    print(f"Load Generator Host   : {env['load_generator_host']}")
    print("-" * 64)
    print(f"Workload              : {CONCURRENCY} concurrent workers, {TOTAL_REQUESTS} total requests")
    print(f"HTTP Status Breakdown : {status_summary}")
    print(f"HTTP 5xx Errors       : {count_5xx}")
    print(f"Throughput            : {throughput:.2f} req/s")
    print(f"Mean Latency          : {mean_ms:.2f} ms")
    print(f"p50 Latency (Median)  : {p50:.2f} ms")
    print(f"p95 Latency           : {p95:.2f} ms")
    print(f"p99 / Max Latency     : {p99:.2f} ms / {max_ms:.2f} ms")
    print("=" * 64)

    assert count_5xx == 0, f"FAILED: {count_5xx} HTTP 5xx errors occurred!"


if __name__ == "__main__":
    main()