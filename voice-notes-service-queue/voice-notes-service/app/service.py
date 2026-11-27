"""Framework-independent application service: everything the HTTP layer needs, so it can be tested without a web server."""
from __future__ import annotations

import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Callable

from . import states as S
from .config import Settings
from .intake import InvalidUpload, Prober, ServiceMisconfigured, check_magic, extension_of, sanitize_filename, stream_to_disk
from .pipeline import RESULT_FILES
from .store import AdmissionError, Job, JobStore, SubmitResult

log = logging.getLogger("vq.service")


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}


def _clean_text(value: str, limit: int = 200) -> str:
    return "".join(ch for ch in (value or "") if ch.isprintable()).strip()[:limit]


class TaskService:
    def __init__(self, settings: Settings, store: JobStore):
        self.settings, self.store = settings, store
        self.prober = Prober(settings.probe_concurrency, settings.require_probe, settings.max_duration_seconds, settings.min_duration_seconds)
        settings.ensure_dirs()

    # ------------------------------------------------------------------ submit
    def spool_path(self, job_id: str) -> Path:
        return self.settings.spool_dir / job_id

    def remove_spool(self, job_id: str) -> None:
        shutil.rmtree(self.spool_path(job_id), ignore_errors=True)

    def _reject(self, reason: str) -> None:
        try:
            self.store.incr(f"uploads_rejected_total:{reason}")
        except Exception:  # noqa: BLE001  (metrics must never break the request path)
            log.warning("could not record rejection", extra={"reason": reason})

    def submit(self, *, user_id: str, filename: str, read: Callable[[int], bytes], title: str = "", course_name: str = "",
               professor_name: str = "", make_pdf: bool = False, idempotency_key: str | None = None,
               request_id: str = "") -> SubmitResult:
        s = self.settings
        job_id = uuid.uuid4().hex
        try:
            ext = extension_of(filename)
            self.store.admission_precheck(user_id)  # refuse before storing a single byte
            free = shutil.disk_usage(s.data_dir).free
            if free < s.min_free_disk_bytes + 1:
                from .store import QueueFull
                raise QueueFull("The server is low on disk space; retry later", retry_after=120)
            directory = self.spool_path(job_id)
            directory.mkdir(parents=True, exist_ok=False)
            dest = directory / f"audio{ext}"
            size, digest = stream_to_disk(read, dest, s.max_upload_bytes)
            with open(dest, "rb") as fh:
                check_magic(ext, fh.read(64))
            duration = self.prober.probe(dest)
            result = self.store.create_job(
                job_id=job_id, user_id=user_id, filename=sanitize_filename(filename), ext=ext, size_bytes=size, sha256=digest,
                duration_seconds=duration, title=_clean_text(title), course_name=_clean_text(course_name),
                professor_name=_clean_text(professor_name), make_pdf=make_pdf, idempotency_key=(idempotency_key or None),
                request_id=request_id, audio_path=str(dest))
            if result.deduplicated:
                self.remove_spool(job_id)
                self.store.incr("uploads_deduplicated_total")
            return result
        except InvalidUpload as exc:
            self.remove_spool(job_id)
            self._reject(exc.code)
            raise
        except AdmissionError as exc:
            self.remove_spool(job_id)
            self._reject(exc.code)
            raise
        except ServiceMisconfigured:
            self.remove_spool(job_id)
            raise
        except BaseException:
            self.remove_spool(job_id)
            raise

    # ------------------------------------------------------------------ views
    def _owned(self, task_id: str, user_id: str) -> Job:
        job = self.store.get_for_user(task_id, user_id)
        if job is None:
            raise NotFound(task_id)  # same answer for "missing" and "someone else's": no existence leak
        return job

    def view(self, job: Job, *, include_history: bool = False) -> dict:
        base = f"/v1/tasks/{job.id}"
        now = self.store.clock()
        data = {
            "task_id": job.id,
            "state": job.state,
            "filename": job.filename,
            "title": job.title,
            "attempt": job.attempts,
            "max_attempts": job.max_attempts,
            "queue_position": self.store.queue_position(job),
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "elapsed_seconds": round((job.finished_at or now) - job.created_at, 3),
            "next_retry_at": job.next_attempt_at if job.state == S.RETRYING else None,
            "cancel_requested": bool(job.cancel_requested),
            "duration_seconds": job.duration_seconds,
            "error": ({"stage": job.error_stage, "message": job.error_message, "dead_letter": bool(job.dead_letter)}
                      if job.error_message or job.state == S.FAILED else None),
            "links": {"self": base, "events": f"{base}/events", "result": f"{base}/result", "cancel": f"{base}/cancel"},
        }
        if include_history:
            data["history"] = self.store.events(job.id)
        return data

    def get(self, task_id: str, user_id: str, include_history: bool = False) -> dict:
        return self.view(self._owned(task_id, user_id), include_history=include_history)

    def list(self, user_id: str, limit: int = 50, state: str | None = None) -> list[dict]:
        return [self.view(j) for j in self.store.list_for_user(user_id, limit=limit, state=state)]

    def result(self, task_id: str, user_id: str) -> dict:
        job = self._owned(task_id, user_id)
        if job.state != S.COMPLETED:
            raise Conflict("task_not_completed", f"Task is {job.state}", self.view(job))
        if job.files_purged or not job.result_dir:
            raise Conflict("result_expired", "The result files were deleted after the retention period")
        meta = json.loads(job.result_json or "{}")
        available = [n for n in RESULT_FILES if (Path(job.result_dir) / n).is_file()]
        transcript = ""
        tpath = Path(job.result_dir) / "transcript.txt"
        if tpath.is_file():
            transcript = tpath.read_text(encoding="utf-8")
        return {"task_id": job.id, "state": job.state, "title": meta.get("title") or job.title or job.filename,
                "transcript": transcript, "duration_seconds": meta.get("duration_seconds"), "warnings": meta.get("warnings", []),
                "files": {n: f"/v1/tasks/{job.id}/files/{n}" for n in available}}

    def result_file(self, task_id: str, user_id: str, name: str) -> Path:
        job = self._owned(task_id, user_id)
        if name not in RESULT_FILES:  # whitelist: no path traversal possible
            raise NotFound(name)
        if job.state != S.COMPLETED or not job.result_dir or job.files_purged:
            raise Conflict("task_not_completed", f"Task is {job.state}")
        path = Path(job.result_dir) / name
        if not path.is_file():
            raise NotFound(name)
        return path

    def cancel(self, task_id: str, user_id: str) -> dict:
        job, pending = self.store.request_cancel(task_id, user_id)
        if job is None:
            raise NotFound(task_id)
        if job.state == S.CANCELLED:
            self.remove_spool(job.id)
            self.store.clear_audio(job.id)
        view = self.view(job)
        view["cancellation_pending"] = pending
        return view

    def retry(self, task_id: str, user_id: str) -> dict:
        job = self._owned(task_id, user_id)
        revived = self.store.requeue_dead_letter(task_id, user_id)
        if revived is None:
            raise Conflict("not_retryable", "Only failed tasks whose audio is still stored can be retried", self.view(job))
        return self.view(revived)

    # ------------------------------------------------------------------ health
    def readiness(self) -> dict:
        checks, ok = {}, True
        try:
            self.store.db.ping()
            checks["database"] = "ok"
        except Exception as exc:  # noqa: BLE001
            checks["database"], ok = f"error: {type(exc).__name__}", False
        try:
            probe = self.settings.spool_dir / ".ready"
            probe.write_text("1")
            probe.unlink()
            free = shutil.disk_usage(self.settings.data_dir).free
            checks["spool_dir"] = "ok" if free >= self.settings.min_free_disk_bytes else "low_disk_space"
            ok = ok and checks["spool_dir"] == "ok"
        except Exception as exc:  # noqa: BLE001
            checks["spool_dir"], ok = f"error: {type(exc).__name__}", False
        if self.settings.require_probe and shutil.which("ffprobe") is None:
            checks["ffprobe"], ok = "missing", False
        else:
            checks["ffprobe"] = "ok"
        return {"ready": ok, "checks": checks}
