"""In-process load/stress harness for the queueing layer (real queue, real worker processes, real audio validation).

The provider is replaced by FakePipeline (each task "processes" for --job-seconds), so this measures the intake,
queue, dispatch, retry and recovery machinery -- NOT speech-to-text throughput. Use it to size queue limits and to
check CPU/RAM of the service itself. For HTTP-level load use loadtest/locustfile.py against a running stack.

Examples:
    python -m loadtest.harness --users 20 --uploads-per-user 5 --workers 4 --global-cap 4 --job-seconds 0.5
    python -m loadtest.harness --users 50 --uploads-per-user 4 --max-queue 60 --workers 2 --global-cap 2   # saturation
    python -m loadtest.harness --scenario outage --workers 4                                                # provider outage
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import states as S  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import open_database  # noqa: E402
from app.service import TaskService  # noqa: E402
from app.store import AdmissionError, JobStore  # noqa: E402
from app.worker import WorkerPool  # noqa: E402
from tests.helpers import unique_wav  # noqa: E402


def _cpu_seconds(pid: int) -> float:
    try:
        parts = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return 0.0


def _rss_mb(pid: int) -> float:
    try:
        return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576
    except (OSError, IndexError, ValueError):
        return 0.0


def run(args) -> dict:
    tmp = tempfile.mkdtemp(prefix="vq-load-")
    env = {"VQ_DATA_DIR": tmp, "VQ_AUTH_MODE": "none", "VQ_PIPELINE_BACKEND": "fake", "VQ_FAKE_SECONDS": str(args.job_seconds),
           "VQ_GLOBAL_MAX_PROCESSING": str(args.global_cap), "VQ_PER_USER_MAX_RUNNING": str(args.per_user_running),
           "VQ_MAX_QUEUE_DEPTH": str(args.max_queue), "VQ_PER_USER_MAX_ACTIVE": "100000", "VQ_SUBMIT_RATE_PER_MINUTE": "1000000",
           "VQ_MIN_FREE_DISK_GB": "0", "VQ_HEARTBEAT_SECONDS": "1", "VQ_LEASE_SECONDS": "5", "VQ_POLL_INTERVAL_SECONDS": "0.1",
           "VQ_MAINTENANCE_INTERVAL_SECONDS": "1", "VQ_BREAKER_COOLDOWN_SECONDS": "1", "VQ_BREAKER_FAILURE_THRESHOLD": "2",
           "VQ_BACKOFF_BASE_SECONDS": "0.2", "VQ_BACKOFF_MAX_SECONDS": "1"}
    os.environ["VQ_FAKE_SECONDS"] = str(args.job_seconds)
    settings = Settings.from_env(env)
    settings.ensure_dirs()
    store = JobStore(open_database(settings), settings)
    svc = TaskService(settings, store)
    outage = settings.data_dir / "fake_outage"
    title = "fake:outage" if args.scenario == "outage" else ""
    if args.scenario == "outage":
        outage.write_text("down")

    pool = WorkerPool(settings, args.workers)
    pool.start()
    cpu0 = {p: _cpu_seconds(p) for p in pool.pids()}
    me0 = time.process_time()

    samples = {"queue": 0, "processing": 0, "worker_rss": 0.0, "api_rss": 0.0, "spool_mb": 0.0}
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            st = store.stats()
            samples["queue"] = max(samples["queue"], st["queue_depth"])
            samples["processing"] = max(samples["processing"], st["tasks_by_state"][S.PROCESSING])
            samples["spool_mb"] = max(samples["spool_mb"], st["spool_bytes"] / 1048576)
            samples["worker_rss"] = max(samples["worker_rss"], sum(_rss_mb(p) for p in pool.pids()))
            samples["api_rss"] = max(samples["api_rss"], _rss_mb(os.getpid()))
            time.sleep(0.2)

    threading.Thread(target=sampler, daemon=True).start()
    # wait for workers to register so startup time is not counted as queue latency
    deadline = time.monotonic() + 30
    while store.stats()["workers_active"] < args.workers and time.monotonic() < deadline:
        time.sleep(0.1)

    accepted, rejected, upload_ms = {}, Counter(), []
    lock = threading.Lock()
    audio = {i: unique_wav(i) for i in range(args.users * args.uploads_per_user)}

    def upload(i: int):
        import io
        user = f"user{i % args.users}"
        t0 = time.monotonic()
        try:
            res = svc.submit(user_id=user, filename="voice.wav", read=io.BytesIO(audio[i]).read, title=title)
            with lock:
                accepted[res.job.id] = time.monotonic()
                upload_ms.append((time.monotonic() - t0) * 1000)
        except AdmissionError as exc:
            with lock:
                rejected[exc.code] += 1

    t_start = time.monotonic()
    with ThreadPoolExecutor(args.upload_threads) as ex:
        list(ex.map(upload, audio))
    t_uploaded = time.monotonic() - t_start

    if args.scenario == "outage":
        time.sleep(args.outage_seconds)
        down = store.stats()
        outage.unlink()
    else:
        down = None

    ids = list(accepted)
    done_at = {}
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline and len(done_at) < len(ids):
        for jid in ids:
            if jid not in done_at:
                job = store.get(jid)
                if job.state in S.TERMINAL_STATES:
                    done_at[jid] = time.monotonic()
        time.sleep(0.05)
    t_total = time.monotonic() - t_start
    stop.set()
    final = store.stats()
    cpu_workers = sum(_cpu_seconds(p) - cpu0.get(p, 0.0) for p in pool.pids())
    cpu_driver = time.process_time() - me0
    pool.stop(grace=20)

    lat = sorted(done_at[j] - accepted[j] for j in done_at)
    pct = lambda q: round(lat[min(len(lat) - 1, int(q * len(lat)))], 3) if lat else None  # noqa: E731
    states = Counter(store.get(j).state for j in ids)
    report = {
        "scenario": args.scenario,
        "config": {"users": args.users, "uploads_per_user": args.uploads_per_user, "workers": args.workers, "global_cap": args.global_cap,
                   "per_user_running": args.per_user_running, "max_queue": args.max_queue, "job_seconds": args.job_seconds},
        "submitted": len(audio), "accepted": len(ids), "rejected": dict(rejected),
        "final_states": dict(states), "lost_tasks": len(ids) - sum(states[s] for s in S.TERMINAL_STATES),
        "upload_phase_seconds": round(t_uploaded, 2), "accept_rate_per_second": round(len(ids) / t_uploaded, 1) if t_uploaded else None,
        "upload_latency_ms": {"p50": round(statistics.median(upload_ms), 1) if upload_ms else None,
                              "p95": round(sorted(upload_ms)[int(0.95 * (len(upload_ms) - 1))], 1) if upload_ms else None},
        "total_seconds": round(t_total, 2), "throughput_tasks_per_second": round(states[S.COMPLETED] / t_total, 2),
        "ideal_throughput_tasks_per_second": round(min(args.global_cap, args.workers) / args.job_seconds, 2),
        "end_to_end_latency_seconds": {"p50": pct(0.5), "p95": pct(0.95), "max": pct(1.0)},
        "avg_queue_wait_seconds": final["avg_queue_wait_seconds"], "avg_processing_seconds": final["avg_processing_seconds"],
        "peak_queue_depth": samples["queue"], "peak_processing": samples["processing"], "peak_spool_mb": round(samples["spool_mb"], 1),
        "peak_worker_rss_mb_total": round(samples["worker_rss"], 1), "peak_driver_rss_mb": round(samples["api_rss"], 1),
        "cpu_seconds_workers": round(cpu_workers, 2), "cpu_seconds_intake_driver": round(cpu_driver, 2),
        "retries": final["counters"].get("task_retries_total", 0), "breaker_trips": final["counters"].get("breaker_trips_total", 0),
        "spool_files_left": len(os.listdir(settings.spool_dir)),
    }
    if down is not None:
        report["during_outage"] = {"tasks_by_state": {k: v for k, v in down["tasks_by_state"].items() if v},
                                   "breaker": down["circuit_breaker"]["state"]}
    return report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scenario", choices=["steady", "outage"], default="steady")
    p.add_argument("--users", type=int, default=10)
    p.add_argument("--uploads-per-user", type=int, default=5)
    p.add_argument("--upload-threads", type=int, default=16)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--global-cap", type=int, default=4)
    p.add_argument("--per-user-running", type=int, default=4)
    p.add_argument("--max-queue", type=int, default=1000)
    p.add_argument("--job-seconds", type=float, default=0.5)
    p.add_argument("--outage-seconds", type=float, default=5.0)
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("--out", default="", help="also write the JSON report to this file (worker logs share stdout)")
    args = p.parse_args(argv)
    report = run(args)
    text = json.dumps(report, indent=2)
    if args.out:
        Path(args.out).write_text(text)
    print(text)
    return 0 if report["lost_tasks"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
