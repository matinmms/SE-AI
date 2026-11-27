"""Worker supervisor and worker processes.

    python -m app.worker --concurrency 4

Each slot is a separate PROCESS that handles ONE job at a time (required by the pipeline, see docs/SCALING.md).
Total parallelism is additionally capped cluster-wide by VQ_GLOBAL_MAX_PROCESSING inside the claim transaction, so
starting more workers never sends more simultaneous work to the provider than configured.
"""
from __future__ import annotations

import argparse
import logging
import multiprocessing as mp
import os
import shutil
import signal
import socket
import sys
import threading
import time
from pathlib import Path

from .config import Settings, load_dotenv
from .db import open_database
from .errors import PipelineConfigError, PipelineInputError, classify
from .logging_setup import configure_logging, task_id_var, worker_id_var
from .maintenance import run_maintenance
from .pipeline import make_pipeline
from .store import Job, JobStore

log = logging.getLogger("vq.worker")


def _rss_mb() -> float | None:
    try:
        with open("/proc/self/statm") as fh:
            return round(int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 1)
    except (OSError, ValueError, IndexError):
        return None


class _Heartbeat(threading.Thread):
    """Renews the job lease and the worker's liveness record while the (blocking) pipeline call runs."""

    def __init__(self, store: JobStore, worker_id: str, job_id: str | None, interval: float):
        super().__init__(daemon=True, name="heartbeat")
        self.store, self.worker_id, self.job_id, self.interval = store, worker_id, job_id, interval
        self._halt = threading.Event()
        self.lost = False

    def run(self) -> None:
        while not self._halt.wait(self.interval):
            try:
                if self.job_id:
                    owner, _cancel = self.store.heartbeat(self.job_id, self.worker_id)
                    if not owner:
                        self.lost = True
                self.store.worker_heartbeat(self.worker_id, self.job_id, _rss_mb())
            except Exception:  # noqa: BLE001  (a DB blip must not kill the heartbeat; the lease has 2x margin)
                log.warning("heartbeat failed", exc_info=True)

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=5)


class Worker:
    def __init__(self, settings: Settings, slot: int, store: JobStore | None = None, pipeline=None):
        self.settings, self.slot = settings, slot
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{slot}"
        self.store = store or JobStore(open_database(settings), settings)
        self.pipeline = pipeline or make_pipeline(settings)
        self.stop_event = threading.Event()
        self._last_maintenance = 0.0

    # ---------------------------------------------------------------- lifecycle
    def run(self) -> None:
        s = self.settings
        worker_id_var.set(self.worker_id)
        self.store.register_worker(self.worker_id, socket.gethostname(), os.getpid())
        log.info("worker started")
        idle_hb = _Heartbeat(self.store, self.worker_id, None, s.heartbeat_seconds)
        idle_hb.start()
        try:
            while not self.stop_event.is_set():
                self._maybe_maintain()
                if not self.run_once():
                    self.stop_event.wait(s.poll_interval_seconds)
        finally:
            idle_hb.stop()
            self.store.remove_worker(self.worker_id)
            log.info("worker stopped")

    def _maybe_maintain(self) -> None:
        interval = self.settings.maintenance_interval_seconds
        if time.monotonic() - self._last_maintenance >= interval:
            self._last_maintenance = time.monotonic() + (hash(self.worker_id) % 5) * min(1.0, interval / 10)
            try:
                report = run_maintenance(self.store, self.settings)
                if any(report.values()):
                    log.info("maintenance", extra={"report": report})
            except Exception:  # noqa: BLE001
                log.warning("maintenance failed", exc_info=True)

    # ---------------------------------------------------------------- one job
    def run_once(self) -> bool:
        """Claim and process at most one job. Returns True if a job was handled."""
        try:
            allowed, probe = self.store.breaker_acquire()
            if not allowed:
                return False
            job = self.store.claim_next(self.worker_id)
        except Exception:  # noqa: BLE001  (database unreachable: wait and retry; queued work is untouched)
            log.error("queue unavailable", exc_info=True)
            self.stop_event.wait(min(10.0, self.settings.poll_interval_seconds * 5))
            return False
        if job is None:
            if probe:
                self.store.breaker_release_probe()
            return False
        self.execute(job, probe)
        return True

    def execute(self, job: Job, probe: bool = False) -> None:
        s = self.settings
        task_id_var.set(job.id)
        log.info("task started", extra={"attempt": job.attempts})
        out_dir = s.results_dir / job.id / f"attempt-{job.attempts}"
        shutil.rmtree(out_dir, ignore_errors=True)
        heartbeat = _Heartbeat(self.store, self.worker_id, job.id, s.heartbeat_seconds)
        heartbeat.start()
        stage = message = ""
        outcome = None
        try:
            if not job.audio_path or not Path(job.audio_path).is_file():
                raise PipelineInputError("The stored audio file is missing")
            outcome = self.pipeline.process(job, Path(job.audio_path), out_dir)
        except PipelineInputError as exc:
            stage, message = "AUDIO_INPUT", str(exc)
        except PipelineConfigError as exc:
            stage, message = "CONFIGURATION", str(exc)
        except Exception as exc:  # noqa: BLE001
            stage, message = "SERVICE", f"{type(exc).__name__}: {exc}"
            log.exception("pipeline crashed")
        finally:
            heartbeat.stop()
        try:
            if outcome is not None and outcome.status == "COMPLETED":
                self._finish_ok(job, outcome, out_dir)
            else:
                if outcome is not None:
                    stage, message = outcome.error_stage or "SERVICE", outcome.error or "The note was not produced"
                self._finish_failed(job, stage, message, out_dir, probe)
        finally:
            task_id_var.set("-")

    def _cleanup_inputs(self, job_id: str) -> None:
        shutil.rmtree(self.settings.spool_dir / job_id, ignore_errors=True)
        self.store.clear_audio(job_id)

    def _finish_ok(self, job: Job, outcome, out_dir: Path) -> None:
        meta = {"title": outcome.title, "duration_seconds": outcome.duration_seconds, "warnings": outcome.warnings}
        state = self.store.complete(job.id, self.worker_id, str(out_dir), meta)
        if state is None:
            shutil.rmtree(out_dir, ignore_errors=True)  # lease was lost and the task re-queued: our result is a stale duplicate
            log.warning("result discarded: lease lost")
            return
        self.store.breaker_success()
        self._cleanup_inputs(job.id)
        if state != "COMPLETED":
            shutil.rmtree(out_dir, ignore_errors=True)
        for sibling in out_dir.parent.glob("attempt-*"):  # leftovers of earlier attempts (e.g. a crashed worker)
            if sibling != out_dir:
                shutil.rmtree(sibling, ignore_errors=True)
        log.info("task finished", extra={"state": state})

    def _finish_failed(self, job: Job, stage: str, message: str, out_dir: Path, probe: bool) -> None:
        retryable, outage = classify(stage, message)
        shutil.rmtree(out_dir, ignore_errors=True)
        decision = self.store.fail_attempt(job.id, self.worker_id, stage, message, retryable=retryable, outage=outage)
        if decision is None:
            log.warning("failure ignored: lease lost")
            return
        if outage:
            if self.store.breaker_outage(f"{stage}: {message}"):
                log.error("circuit breaker opened: provider appears unavailable", extra={"stage": stage})
        elif probe:
            self.store.breaker_release_probe()
        if decision.state == "CANCELLED" or (decision.state == "FAILED" and not decision.dead_letter):
            self._cleanup_inputs(job.id)  # nothing will ever retry it; dead-lettered audio is kept for re-queueing
        log.warning("task attempt failed", extra={"state": decision.state, "stage": stage, "reason": message[:200]})


def worker_main(settings: Settings, slot: int) -> None:
    """Entry point of one worker process (spawned, so it starts with a clean interpreter)."""
    configure_logging(os.environ.get("VQ_LOG_LEVEL", "INFO"))
    worker = Worker(settings, slot)

    def _stop(signum, _frame):
        log.info("shutdown requested; finishing the current task", extra={"signal": signum})
        worker.stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    worker.run()


class WorkerPool:
    """Supervises N worker processes: restarts crashed ones, forwards SIGTERM, enforces a shutdown grace period."""

    def __init__(self, settings: Settings, concurrency: int):
        self.settings, self.concurrency = settings, concurrency
        self._ctx = mp.get_context("spawn")
        self._procs: dict[int, mp.Process] = {}
        self._restart_at: dict[int, float] = {}
        self._failures: dict[int, int] = {}

    def _spawn(self, slot: int) -> None:
        proc = self._ctx.Process(target=worker_main, args=(self.settings, slot), name=f"vq-worker-{slot}")
        proc.start()
        self._procs[slot] = proc

    def start(self) -> None:
        for slot in range(self.concurrency):
            self._spawn(slot)

    def pids(self) -> list[int]:
        return [p.pid for p in self._procs.values() if p.is_alive()]

    def supervise_once(self) -> None:
        now = time.monotonic()
        for slot, proc in list(self._procs.items()):
            if proc.is_alive():
                continue
            if slot not in self._restart_at:
                self._failures[slot] = self._failures.get(slot, 0) + 1
                self._restart_at[slot] = now + min(30.0, 0.5 * 2 ** min(self._failures[slot], 6))
                log.error("worker process exited; restarting", extra={"slot": slot, "exitcode": proc.exitcode})
            if now >= self._restart_at[slot]:
                del self._restart_at[slot]
                self._spawn(slot)

    def stop(self, grace: float | None = None) -> None:
        grace = self.settings.shutdown_grace_seconds if grace is None else grace
        for proc in self._procs.values():
            if proc.is_alive():
                os.kill(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        for proc in self._procs.values():
            proc.join(max(0.0, deadline - time.monotonic()))
        for proc in self._procs.values():
            if proc.is_alive():  # grace exhausted: the lease expires and the task is re-queued by the reaper
                log.error("worker did not stop in time; killing", extra={"pid": proc.pid})
                proc.kill()
                proc.join(5)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(prog="app.worker", description="Voice task workers")
    parser.add_argument("--concurrency", type=int, default=None, help="worker processes (default VQ_WORKER_CONCURRENCY)")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    settings.ensure_dirs()
    configure_logging(os.environ.get("VQ_LOG_LEVEL", "INFO"))
    open_database(settings).close()  # create schema once, before slots start
    concurrency = args.concurrency or settings.worker_concurrency
    if concurrency > settings.global_max_processing:
        log.warning("more worker processes than VQ_GLOBAL_MAX_PROCESSING: the extra ones will idle",
                    extra={"concurrency": concurrency, "global_max_processing": settings.global_max_processing})
    pool = WorkerPool(settings, concurrency)
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    pool.start()
    log.info("worker pool started", extra={"concurrency": concurrency, "backend": settings.pipeline_backend})
    while not stopping.wait(1.0):
        pool.supervise_once()
    log.info("stopping worker pool")
    pool.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
