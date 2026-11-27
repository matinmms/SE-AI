"""Durable job store: the queue, the state machine, leases, retries, DLQ, counters, circuit-breaker state.

Why a database instead of a broker: the queue must survive crashes of every component, hold per-user fairness and
per-user/global concurrency rules that a plain FIFO broker cannot express, and keep status/result data next to the
queue entries. A table gives all of that with one transaction per decision (see README, "Technology choices").
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, fields
from typing import Callable

from . import states as S
from .config import Settings
from .db import Conn, Database


class AdmissionError(Exception):
    """Base for refusals decided at submit time."""

    code = "rejected"
    http_status = 503

    def __init__(self, message: str, retry_after: int = 30):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


class QueueFull(AdmissionError):
    code = "queue_full"
    http_status = 503


class UserLimitExceeded(AdmissionError):
    code = "too_many_active_tasks"
    http_status = 429


class RateLimited(AdmissionError):
    code = "rate_limited"
    http_status = 429


@dataclass
class Job:
    id: str
    user_id: str
    state: str
    filename: str
    ext: str
    size_bytes: int
    sha256: str
    duration_seconds: float | None
    title: str
    course_name: str
    professor_name: str
    make_pdf: int
    idempotency_key: str | None
    request_id: str
    attempts: int
    outage_requeues: int
    max_attempts: int
    created_at: float
    queued_at: float
    started_at: float | None
    finished_at: float | None
    next_attempt_at: float
    lease_owner: str | None
    lease_expires_at: float | None
    cancel_requested: int
    dead_letter: int
    error_stage: str
    error_message: str
    audio_path: str | None
    result_dir: str | None
    result_json: str | None
    files_purged: int

    @classmethod
    def from_row(cls, row: dict) -> "Job":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


@dataclass
class SubmitResult:
    job: Job
    deduplicated: bool


@dataclass
class FailureDecision:
    state: str
    next_attempt_at: float | None
    dead_letter: bool


class JobStore:
    def __init__(self, db: Database, settings: Settings, clock: Callable[[], float] = time.time,
                 rng: random.Random | None = None):
        self.db, self.settings, self.clock = db, settings, clock
        self._rng = rng or random.Random()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _event(c: Conn, job_id: str, ts: float, state: str, detail: str = "") -> None:
        c.execute("INSERT INTO job_events (job_id, ts, state, detail) VALUES (?,?,?,?)", (job_id, ts, state, detail[:500]))

    @staticmethod
    def _incr(c: Conn, name: str, amount: float = 1) -> None:
        c.execute("INSERT INTO counters (name, value) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = counters.value + excluded.value",
                  (name, amount))

    def incr(self, name: str, amount: float = 1) -> None:
        with self.db.tx() as c:
            self._incr(c, name, amount)

    def backoff_delay(self, attempts: int) -> float:
        base = self.settings.backoff_base_seconds * (2 ** max(0, attempts - 1))
        delay = min(self.settings.backoff_max_seconds, base)
        return delay * self._rng.uniform(0.8, 1.2) if delay else 0.0

    # ------------------------------------------------------------------ submit
    def admission_precheck(self, user_id: str) -> None:
        """Cheap early refusal (before any bytes are stored). The authoritative check is inside create_job."""
        now = self.clock()
        with self.db.read() as c:
            self._check_limits(c, user_id, now, incoming_bytes=0)

    def _check_limits(self, c: Conn, user_id: str, now: float, incoming_bytes: int) -> None:
        s = self.settings
        recent = c.one("SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM jobs WHERE user_id = ? AND created_at > ?", (user_id, now - 60))
        if recent["n"] >= s.submit_rate_per_minute:
            wait = max(1, int(60 - (now - recent["oldest"])) + 1)
            raise RateLimited(f"Upload rate limit of {s.submit_rate_per_minute}/minute reached", retry_after=wait)
        active = c.one("SELECT COUNT(*) AS n FROM jobs WHERE user_id = ? AND state IN ('RECEIVED','QUEUED','PROCESSING','RETRYING')", (user_id,))
        if active["n"] >= s.per_user_max_active:
            raise UserLimitExceeded(f"At most {s.per_user_max_active} tasks may be active per user", retry_after=60)
        depth = c.one("SELECT COUNT(*) AS n FROM jobs WHERE state IN ('RECEIVED','QUEUED','RETRYING')")
        if depth["n"] >= s.max_queue_depth:
            raise QueueFull("The processing queue is full; retry later", retry_after=60)
        spool = c.one("SELECT COALESCE(SUM(size_bytes),0) AS b FROM jobs WHERE audio_path IS NOT NULL")
        if spool["b"] + incoming_bytes > s.max_spool_bytes:
            raise QueueFull("Audio storage is at capacity; retry later", retry_after=120)

    def create_job(self, *, job_id: str, user_id: str, filename: str, ext: str, size_bytes: int, sha256: str,
                   duration_seconds: float | None, title: str, course_name: str, professor_name: str, make_pdf: bool,
                   idempotency_key: str | None, request_id: str, audio_path: str) -> SubmitResult:
        s = self.settings
        with self.db.tx(lock=True) as c:
            now = self.clock()
            if idempotency_key:
                row = c.one("SELECT * FROM jobs WHERE user_id = ? AND idempotency_key = ?", (user_id, idempotency_key))
                if row:
                    if row["sha256"] != sha256:
                        raise IdempotencyConflict("Idempotency-Key was already used with a different file")
                    return SubmitResult(Job.from_row(row), True)
            row = c.one(
                "SELECT * FROM jobs WHERE user_id = ? AND sha256 = ? AND title = ? AND course_name = ? AND professor_name = ? "
                "AND make_pdf = ? AND state IN ('RECEIVED','QUEUED','PROCESSING','RETRYING','COMPLETED') "
                "AND files_purged = 0 ORDER BY created_at DESC LIMIT 1",
                (user_id, sha256, title, course_name, professor_name, int(make_pdf)))
            if row:
                return SubmitResult(Job.from_row(row), True)
            self._check_limits(c, user_id, now, incoming_bytes=size_bytes)
            c.execute(
                "INSERT INTO jobs (id,user_id,state,filename,ext,size_bytes,sha256,duration_seconds,title,course_name,professor_name,"
                "make_pdf,idempotency_key,request_id,max_attempts,created_at,queued_at,next_attempt_at,audio_path) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, user_id, S.RECEIVED, filename, ext, size_bytes, sha256, duration_seconds, title, course_name, professor_name,
                 int(make_pdf), idempotency_key, request_id, s.max_attempts, now, now, now, audio_path))
            self._event(c, job_id, now, S.RECEIVED, "audio received")
            c.execute("UPDATE jobs SET state = ? WHERE id = ? AND state = ?", (S.QUEUED, job_id, S.RECEIVED))
            self._event(c, job_id, now, S.QUEUED, "placed in queue")
            self._incr(c, "tasks_submitted_total")
            return SubmitResult(Job.from_row(c.one("SELECT * FROM jobs WHERE id = ?", (job_id,))), False)

    # ------------------------------------------------------------------ reads
    def get(self, job_id: str) -> Job | None:
        with self.db.read() as c:
            row = c.one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return Job.from_row(row) if row else None

    def get_for_user(self, job_id: str, user_id: str) -> Job | None:
        job = self.get(job_id)
        return job if job and job.user_id == user_id else None

    def list_for_user(self, user_id: str, limit: int = 50, state: str | None = None) -> list[Job]:
        sql, params = "SELECT * FROM jobs WHERE user_id = ?", [user_id]
        if state:
            sql, params = sql + " AND state = ?", params + [state]
        with self.db.read() as c:
            rows = c.all(sql + " ORDER BY created_at DESC LIMIT ?", params + [limit])
        return [Job.from_row(r) for r in rows]

    def events(self, job_id: str) -> list[dict]:
        with self.db.read() as c:
            return c.all("SELECT ts, state, detail FROM job_events WHERE job_id = ? ORDER BY id", (job_id,))

    def queue_position(self, job: Job) -> int | None:
        """1-based position among waiting tasks by arrival (an estimate: dispatch is fair per user, not FIFO)."""
        if job.state not in S.WAITING_STATES:
            return None
        with self.db.read() as c:
            row = c.one("SELECT COUNT(*) AS n FROM jobs WHERE state IN ('QUEUED','RETRYING') AND (queued_at < ? OR (queued_at = ? AND id < ?))",
                        (job.queued_at, job.queued_at, job.id))
        return row["n"] + 1

    # ------------------------------------------------------------------ dispatch
    def claim_next(self, worker_id: str) -> Job | None:
        """Atomically hand one eligible job to ``worker_id``, honouring the global cap and per-user fairness."""
        s = self.settings
        with self.db.tx(lock=True) as c:
            now = self.clock()
            running = c.all("SELECT user_id, COUNT(*) AS n FROM jobs WHERE state = 'PROCESSING' AND lease_expires_at >= ? GROUP BY user_id", (now,))
            if sum(r["n"] for r in running) >= s.global_max_processing:
                return None
            per_user = {r["user_id"]: r["n"] for r in running}
            heads = c.all("SELECT user_id, MIN(queued_at) AS head FROM jobs WHERE state IN ('QUEUED','RETRYING') AND next_attempt_at <= ? "
                          "AND cancel_requested = 0 GROUP BY user_id", (now,))
            eligible = [h for h in heads if per_user.get(h["user_id"], 0) < s.per_user_max_running]
            if not eligible:
                return None
            # least-loaded user first; ties -> longest-waiting head-of-line job (round-robin behaviour).
            pick = min(eligible, key=lambda h: (per_user.get(h["user_id"], 0), h["head"]))
            row = c.one("SELECT * FROM jobs WHERE user_id = ? AND state IN ('QUEUED','RETRYING') AND next_attempt_at <= ? "
                        "AND cancel_requested = 0 ORDER BY queued_at, id LIMIT 1", (pick["user_id"], now))
            ready_at = max(row["queued_at"], row["next_attempt_at"])
            changed = c.execute(
                "UPDATE jobs SET state = 'PROCESSING', attempts = attempts + 1, lease_owner = ?, lease_expires_at = ?, started_at = ? "
                "WHERE id = ? AND state IN ('QUEUED','RETRYING')", (worker_id, now + s.lease_seconds, now, row["id"]))
            if changed != 1:
                return None
            self._event(c, row["id"], now, S.PROCESSING, f"claimed by {worker_id} (attempt {row['attempts'] + 1})")
            self._incr(c, "queue_wait_seconds_sum", max(0.0, now - ready_at))
            self._incr(c, "queue_wait_seconds_count")
            return Job.from_row(c.one("SELECT * FROM jobs WHERE id = ?", (row["id"],)))

    def heartbeat(self, job_id: str, worker_id: str) -> tuple[bool, bool]:
        """Renew the lease. Returns (still_owner, cancel_requested)."""
        with self.db.tx() as c:
            now = self.clock()
            n = c.execute("UPDATE jobs SET lease_expires_at = ? WHERE id = ? AND lease_owner = ? AND state = 'PROCESSING'",
                          (now + self.settings.lease_seconds, job_id, worker_id))
            if n != 1:
                return False, False
            row = c.one("SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,))
            return True, bool(row["cancel_requested"])

    def complete(self, job_id: str, worker_id: str, result_dir: str, result: dict) -> str | None:
        """Fenced: only the current lease holder may finish the job. Returns the final state, or None if fenced out."""
        with self.db.tx(lock=True) as c:
            now = self.clock()
            row = c.one("SELECT * FROM jobs WHERE id = ? AND lease_owner = ? AND state = 'PROCESSING'", (job_id, worker_id))
            if row is None:
                return None
            final = S.CANCELLED if row["cancel_requested"] else S.COMPLETED
            c.execute("UPDATE jobs SET state = ?, finished_at = ?, lease_owner = NULL, lease_expires_at = NULL, result_dir = ?, result_json = ?, "
                      "error_stage = '', error_message = '' WHERE id = ?",
                      (final, now, result_dir if final == S.COMPLETED else None, json.dumps(result), job_id))
            self._event(c, job_id, now, final, "transcription finished" if final == S.COMPLETED else "cancelled while processing")
            if final == S.COMPLETED:
                self._incr(c, "tasks_completed_total")
                self._incr(c, "processing_seconds_sum", max(0.0, now - (row["started_at"] or now)))
                self._incr(c, "processing_seconds_count")
            return final

    def fail_attempt(self, job_id: str, worker_id: str, stage: str, message: str, *, retryable: bool, outage: bool) -> FailureDecision | None:
        s = self.settings
        with self.db.tx(lock=True) as c:
            now = self.clock()
            row = c.one("SELECT * FROM jobs WHERE id = ? AND lease_owner = ? AND state = 'PROCESSING'", (job_id, worker_id))
            if row is None:
                return None
            self._incr(c, "processing_seconds_sum", max(0.0, now - (row["started_at"] or now)))
            self._incr(c, "processing_seconds_count")
            attempts, outage_requeues = row["attempts"], row["outage_requeues"]
            if row["cancel_requested"]:
                decision = FailureDecision(S.CANCELLED, None, False)
            elif not retryable:
                decision = FailureDecision(S.FAILED, None, False)
            elif outage and outage_requeues < s.outage_requeue_limit:
                attempts, outage_requeues = attempts - 1, outage_requeues + 1  # an outage must not burn the retry budget
                decision = FailureDecision(S.RETRYING, now + max(self.backoff_delay(1), s.breaker_cooldown_seconds), False)
            elif attempts < row["max_attempts"]:
                decision = FailureDecision(S.RETRYING, now + self.backoff_delay(attempts), False)
            else:
                decision = FailureDecision(S.FAILED, None, True)
            terminal = decision.state in S.TERMINAL_STATES
            c.execute(
                "UPDATE jobs SET state = ?, attempts = ?, outage_requeues = ?, lease_owner = NULL, lease_expires_at = NULL, "
                "next_attempt_at = ?, finished_at = ?, dead_letter = ?, error_stage = ?, error_message = ? WHERE id = ?",
                (decision.state, attempts, outage_requeues, decision.next_attempt_at or now, now if terminal else None,
                 int(decision.dead_letter), stage, message[:2000], job_id))
            self._event(c, job_id, now, decision.state, f"{stage}: {message}"[:300])
            if decision.state == S.RETRYING:
                self._incr(c, "task_retries_total")
            elif decision.state == S.FAILED:
                self._incr(c, "tasks_failed_total")
                if decision.dead_letter:
                    self._incr(c, "tasks_dead_lettered_total")
            return decision

    def reap_expired(self) -> list[str]:
        """Re-queue (or fail) jobs whose worker stopped renewing its lease, i.e. crashed or lost its host."""
        reaped: list[str] = []
        with self.db.tx(lock=True) as c:
            now = self.clock()
            for row in c.all("SELECT * FROM jobs WHERE state = 'PROCESSING' AND lease_expires_at < ?", (now,)):
                if row["cancel_requested"]:
                    state, dead = S.CANCELLED, 0
                elif row["attempts"] >= row["max_attempts"]:
                    state, dead = S.FAILED, 1
                else:
                    state, dead = S.RETRYING, 0
                c.execute("UPDATE jobs SET state = ?, lease_owner = NULL, lease_expires_at = NULL, next_attempt_at = ?, dead_letter = ?, "
                          "finished_at = ?, error_stage = 'WORKER_LOST', error_message = ? WHERE id = ?",
                          (state, now, dead, now if state in S.TERMINAL_STATES else None,
                           "The worker processing this task stopped responding", row["id"]))
                self._event(c, row["id"], now, state, f"lease expired (worker {row['lease_owner']} lost)")
                self._incr(c, "tasks_reaped_total")
                if state == S.FAILED:
                    self._incr(c, "tasks_failed_total")
                    self._incr(c, "tasks_dead_lettered_total")
                elif state == S.RETRYING:
                    self._incr(c, "task_retries_total")
                reaped.append(row["id"])
        return reaped

    # ------------------------------------------------------------------ user actions
    def request_cancel(self, job_id: str, user_id: str) -> tuple[Job | None, bool]:
        """Returns (job, pending). pending=True: the task is running and will be discarded when it ends."""
        with self.db.tx(lock=True) as c:
            now = self.clock()
            row = c.one("SELECT * FROM jobs WHERE id = ? AND user_id = ?", (job_id, user_id))
            if row is None:
                return None, False
            if row["state"] in (S.QUEUED, S.RETRYING, S.RECEIVED):
                c.execute("UPDATE jobs SET state = 'CANCELLED', finished_at = ?, cancel_requested = 1 WHERE id = ?", (now, job_id))
                self._event(c, job_id, now, S.CANCELLED, "cancelled by user")
                self._incr(c, "tasks_cancelled_total")
                pending = False
            elif row["state"] == S.PROCESSING:
                c.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
                self._event(c, job_id, now, S.PROCESSING, "cancel requested")
                pending = True
            else:
                pending = False
            return Job.from_row(c.one("SELECT * FROM jobs WHERE id = ?", (job_id,))), pending

    def requeue_dead_letter(self, job_id: str, user_id: str | None = None) -> Job | None:
        """Give a dead-lettered task a fresh retry budget. Needs its audio to still be on disk."""
        with self.db.tx(lock=True) as c:
            now = self.clock()
            sql, params = "SELECT * FROM jobs WHERE id = ? AND state = 'FAILED' AND dead_letter = 1 AND audio_path IS NOT NULL", [job_id]
            if user_id is not None:
                sql, params = sql + " AND user_id = ?", params + [user_id]
            row = c.one(sql, params)
            if row is None:
                return None
            c.execute("UPDATE jobs SET state = 'QUEUED', attempts = 0, outage_requeues = 0, dead_letter = 0, finished_at = NULL, "
                      "queued_at = ?, next_attempt_at = ?, error_stage = '', error_message = '' WHERE id = ?", (now, now, job_id))
            self._event(c, job_id, now, S.QUEUED, "re-queued from dead-letter queue")
            return Job.from_row(c.one("SELECT * FROM jobs WHERE id = ?", (job_id,)))

    def dead_letters(self, limit: int = 100) -> list[Job]:
        with self.db.read() as c:
            rows = c.all("SELECT * FROM jobs WHERE state = 'FAILED' AND dead_letter = 1 ORDER BY finished_at DESC LIMIT ?", (limit,))
        return [Job.from_row(r) for r in rows]

    def clear_audio(self, job_id: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE jobs SET audio_path = NULL WHERE id = ?", (job_id,))

    # ------------------------------------------------------------------ workers
    def register_worker(self, worker_id: str, host: str, pid: int) -> None:
        with self.db.tx() as c:
            now = self.clock()
            c.execute("INSERT INTO workers (worker_id, host, pid, started_at, heartbeat_at) VALUES (?,?,?,?,?) "
                      "ON CONFLICT (worker_id) DO UPDATE SET host = excluded.host, pid = excluded.pid, started_at = excluded.started_at, "
                      "heartbeat_at = excluded.heartbeat_at, current_job = NULL", (worker_id, host, pid, now, now))

    def worker_heartbeat(self, worker_id: str, current_job: str | None, rss_mb: float | None) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE workers SET heartbeat_at = ?, current_job = ?, rss_mb = ? WHERE worker_id = ?",
                      (self.clock(), current_job, rss_mb, worker_id))

    def remove_worker(self, worker_id: str) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM workers WHERE worker_id = ?", (worker_id,))

    # ------------------------------------------------------------------ circuit breaker (shared by all workers)
    def breaker_acquire(self) -> tuple[bool, bool]:
        """Returns (allowed, is_probe). Closed: allowed. Open and cooling down: refused. Cooldown over: ONE worker probes."""
        s = self.settings
        with self.db.tx(lock=True) as c:
            now = self.clock()
            b = c.one("SELECT * FROM breaker WHERE id = 1")
            if b["state"] == "closed":
                return True, False
            if b["state"] == "open" and now >= b["open_until"]:
                c.execute("UPDATE breaker SET state = 'half_open', probe_started_at = ? WHERE id = 1", (now,))
                return True, True
            if b["state"] == "half_open" and now - b["probe_started_at"] > max(s.lease_seconds, s.breaker_cooldown_seconds):
                c.execute("UPDATE breaker SET probe_started_at = ? WHERE id = 1", (now,))  # the probing worker vanished
                return True, True
            return False, False

    def breaker_release_probe(self) -> None:
        """A probe ended without proving anything (no job available, or a non-provider failure): allow the next one."""
        with self.db.tx(lock=True) as c:
            c.execute("UPDATE breaker SET state = 'open', open_until = ? WHERE id = 1 AND state = 'half_open'", (self.clock(),))

    def breaker_success(self) -> None:
        with self.db.tx(lock=True) as c:
            c.execute("UPDATE breaker SET state = 'closed', consecutive_failures = 0, open_until = 0 WHERE id = 1")

    def breaker_outage(self, message: str) -> bool:
        """Record a provider-outage failure. Returns True if this call tripped (or re-tripped) the breaker."""
        s = self.settings
        with self.db.tx(lock=True) as c:
            now = self.clock()
            b = c.one("SELECT * FROM breaker WHERE id = 1")
            failures = b["consecutive_failures"] + 1
            if b["state"] == "half_open" or failures >= s.breaker_failure_threshold:
                trips = b["trips"] + 1 if b["state"] != "open" else b["trips"]
                cooldown = min(s.breaker_max_cooldown_seconds, s.breaker_cooldown_seconds * (2 ** min(b["trips"], 6)))
                c.execute("UPDATE breaker SET state = 'open', consecutive_failures = ?, open_until = ?, trips = ?, last_error = ? WHERE id = 1",
                          (failures, now + cooldown, trips, message[:300]))
                self._incr(c, "breaker_trips_total")
                return True
            c.execute("UPDATE breaker SET consecutive_failures = ?, last_error = ? WHERE id = 1", (failures, message[:300]))
            return False

    def breaker_state(self) -> dict:
        with self.db.read() as c:
            return c.one("SELECT * FROM breaker WHERE id = 1")

    # ------------------------------------------------------------------ janitor
    def purgeable(self, older_than: float, limit: int = 500) -> list[Job]:
        with self.db.read() as c:
            rows = c.all("SELECT * FROM jobs WHERE state IN ('COMPLETED','FAILED','CANCELLED') AND finished_at < ? AND files_purged = 0 LIMIT ?",
                         (older_than, limit))
        return [Job.from_row(r) for r in rows]

    def mark_purged(self, job_id: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE jobs SET files_purged = 1, audio_path = NULL, result_dir = NULL WHERE id = ?", (job_id,))

    def delete_old_rows(self, older_than: float) -> int:
        with self.db.tx() as c:
            c.execute("DELETE FROM job_events WHERE job_id IN (SELECT id FROM jobs WHERE files_purged = 1 AND finished_at < ?)", (older_than,))
            return c.execute("DELETE FROM jobs WHERE files_purged = 1 AND finished_at < ?", (older_than,))

    def known_job_ids(self, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        with self.db.read() as c:
            marks = ",".join("?" * len(ids))
            return {r["id"] for r in c.all(f"SELECT id FROM jobs WHERE id IN ({marks})", ids)}

    # ------------------------------------------------------------------ monitoring
    def stats(self) -> dict:
        s = self.settings
        with self.db.read() as c:
            now = self.clock()
            by_state = {st: 0 for st in S.ALL_STATES}
            for r in c.all("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state"):
                by_state[r["state"]] = r["n"]
            oldest = c.one("SELECT MIN(queued_at) AS t FROM jobs WHERE state IN ('QUEUED','RETRYING')")["t"]
            dlq = c.one("SELECT COUNT(*) AS n FROM jobs WHERE state = 'FAILED' AND dead_letter = 1")["n"]
            spool = c.one("SELECT COALESCE(SUM(size_bytes),0) AS b FROM jobs WHERE audio_path IS NOT NULL")["b"]
            workers = c.all("SELECT worker_id, host, pid, heartbeat_at, current_job, rss_mb FROM workers")
            counters = {r["name"]: r["value"] for r in c.all("SELECT name, value FROM counters")}
            breaker = c.one("SELECT * FROM breaker WHERE id = 1")
        alive = [w for w in workers if now - w["heartbeat_at"] <= max(3 * s.heartbeat_seconds, 30)]

        def avg(sum_name: str, count_name: str) -> float | None:
            n = counters.get(count_name, 0)
            return round(counters.get(sum_name, 0) / n, 3) if n else None

        return {
            "queue_depth": by_state[S.QUEUED] + by_state[S.RETRYING],
            "tasks_by_state": by_state,
            "oldest_waiting_seconds": round(now - oldest, 3) if oldest is not None else 0.0,
            "dead_letter_count": dlq,
            "spool_bytes": spool,
            "workers_active": len(alive),
            "workers_busy": sum(1 for w in alive if w["current_job"]),
            "workers": [{"worker_id": w["worker_id"], "host": w["host"], "pid": w["pid"], "current_job": w["current_job"],
                         "rss_mb": w["rss_mb"], "heartbeat_age_seconds": round(now - w["heartbeat_at"], 1)} for w in alive],
            "avg_queue_wait_seconds": avg("queue_wait_seconds_sum", "queue_wait_seconds_count"),
            "avg_processing_seconds": avg("processing_seconds_sum", "processing_seconds_count"),
            "counters": counters,
            "limits": {"max_queue_depth": s.max_queue_depth, "global_max_processing": s.global_max_processing,
                       "per_user_max_running": s.per_user_max_running, "per_user_max_active": s.per_user_max_active},
            "circuit_breaker": {"state": breaker["state"], "consecutive_failures": breaker["consecutive_failures"],
                                "open_for_seconds": round(max(0.0, breaker["open_until"] - now), 1), "trips": breaker["trips"],
                                "last_error": breaker["last_error"]},
        }


class IdempotencyConflict(Exception):
    pass
