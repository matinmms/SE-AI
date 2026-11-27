"""HTTP API (FastAPI). All business logic lives in app.service / app.store; this module only maps HTTP <-> service.

Run:  uvicorn app.api:create_app --factory --host 0.0.0.0 --port 8080 --workers 2
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, Header, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse

from . import __version__
from . import states as S
from .auth import AuthError, authenticate_admin, authenticate_user
from .config import Settings, load_dotenv
from .db import open_database
from .intake import InvalidUpload, ServiceMisconfigured
from .logging_setup import configure_logging, request_id_var
from .metrics import render_prometheus
from .service import Conflict, NotFound, TaskService
from .store import AdmissionError, IdempotencyConflict, JobStore

log = logging.getLogger("vq.api")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_UPLOAD_OVERHEAD = 64 * 1024  # multipart boundaries and the small text fields


def _ok(data, status: int = 200, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"data": data, "request_id": request_id_var.get()}, status_code=status, headers=headers)


def _err(status: int, code: str, message: str, details: dict | None = None, headers: dict | None = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details or {}}, "request_id": request_id_var.get()}
    return JSONResponse(body, status_code=status, headers=headers)


def create_app(settings: Settings | None = None) -> FastAPI:
    load_dotenv()
    settings = settings or Settings.from_env()
    configure_logging()
    settings.ensure_dirs()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        store = JobStore(open_database(settings), settings)
        _app.state.service = TaskService(settings, store)
        yield
        store.db.close()

    app = FastAPI(title="Voice Task Service", version=__version__, lifespan=lifespan,
                  description="Accepts voice uploads, queues them durably and exposes task status/results.")

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        supplied = request.headers.get("x-request-id", "")
        rid = supplied if _REQUEST_ID.match(supplied) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        started = time.monotonic()
        try:
            if request.method == "POST" and request.url.path == "/v1/tasks":
                length = request.headers.get("content-length")
                if length is None:
                    resp = _err(411, "length_required", "Content-Length is required for uploads")
                    resp.headers["X-Request-ID"] = rid
                    return resp
                if length.isdigit() and int(length) > settings.max_upload_bytes + _UPLOAD_OVERHEAD:
                    resp = _err(413, "file_too_large", f"File exceeds the {settings.max_upload_bytes // (1024 * 1024)} MB limit")
                    resp.headers["X-Request-ID"] = rid
                    return resp
            response = await call_next(request)
            response.headers["X-Request-ID"] = rid
            log.info("request", extra={"method": request.method, "path": request.url.path, "status": response.status_code,
                                       "duration_ms": round((time.monotonic() - started) * 1000, 1)})
            return response
        finally:
            request_id_var.reset(token)

    @app.exception_handler(AuthError)
    async def _auth(_r, exc: AuthError):
        return _err(401, "unauthorized", str(exc), headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(NotFound)
    async def _nf(_r, _exc):
        return _err(404, "not_found", "Task or file not found")

    @app.exception_handler(Conflict)
    async def _conflict(_r, exc: Conflict):
        return _err(409, exc.code, exc.message, exc.details)

    @app.exception_handler(InvalidUpload)
    async def _invalid(_r, exc: InvalidUpload):
        return _err(exc.http_status, exc.code, exc.message)

    @app.exception_handler(AdmissionError)
    async def _admission(_r, exc: AdmissionError):
        return _err(exc.http_status, exc.code, exc.message, headers={"Retry-After": str(exc.retry_after)})

    @app.exception_handler(IdempotencyConflict)
    async def _idem(_r, exc):
        return _err(422, "idempotency_key_reuse", str(exc))

    @app.exception_handler(ServiceMisconfigured)
    async def _misconf(_r, exc):
        log.error("service misconfigured: %s", exc)
        return _err(503, "service_unavailable", "The service is temporarily unable to accept uploads", headers={"Retry-After": "60"})

    def svc(request: Request) -> TaskService:
        return request.app.state.service

    # ------------------------------------------------------------------ health
    @app.get("/healthz", tags=["ops"])
    async def healthz():
        return _ok({"status": "alive", "version": __version__})

    @app.get("/readyz", tags=["ops"])
    async def readyz(request: Request):
        report = await run_in_threadpool(svc(request).readiness)
        stats = await run_in_threadpool(svc(request).store.stats) if report["ready"] else None
        if stats is not None:
            report["workers_active"] = stats["workers_active"]
            report["queue_depth"] = stats["queue_depth"]
        return _ok(report, 200 if report["ready"] else 503)

    # ------------------------------------------------------------------ tasks
    @app.post("/v1/tasks", status_code=202, tags=["tasks"], summary="Upload a voice recording")
    async def submit(request: Request, file: UploadFile = File(...), title: str = Form(""), course_name: str = Form(""),
                     professor_name: str = Form(""), make_pdf: bool = Form(False),
                     authorization: str | None = Header(None), idempotency_key: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        if idempotency_key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
            return _err(422, "invalid_idempotency_key", "Idempotency-Key must be 1-128 characters of [A-Za-z0-9._:-]")
        result = await run_in_threadpool(
            svc(request).submit, user_id=user, filename=file.filename or "audio", read=file.file.read, title=title,
            course_name=course_name, professor_name=professor_name, make_pdf=make_pdf, idempotency_key=idempotency_key,
            request_id=request_id_var.get())
        data = svc(request).view(result.job)
        data["deduplicated"] = result.deduplicated
        return _ok(data, 200 if result.deduplicated else 202, headers={"Location": f"/v1/tasks/{result.job.id}"})

    @app.get("/v1/tasks", tags=["tasks"], summary="List your recent tasks")
    async def list_tasks(request: Request, limit: int = 50, state: str | None = None, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        if state is not None and state not in S.ALL_STATES:
            return _err(422, "invalid_state", f"state must be one of {', '.join(S.ALL_STATES)}")
        return _ok(await run_in_threadpool(svc(request).list, user, max(1, min(limit, 200)), state))

    @app.get("/v1/tasks/{task_id}", tags=["tasks"], summary="Task status")
    async def task_status(request: Request, task_id: str, history: bool = False, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        return _ok(await run_in_threadpool(svc(request).get, task_id, user, history))

    @app.get("/v1/tasks/{task_id}/result", tags=["tasks"], summary="Transcription result")
    async def task_result(request: Request, task_id: str, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        return _ok(await run_in_threadpool(svc(request).result, task_id, user))

    @app.get("/v1/tasks/{task_id}/files/{name}", tags=["tasks"], summary="Download a result file")
    async def task_file(request: Request, task_id: str, name: str, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        path = await run_in_threadpool(svc(request).result_file, task_id, user, name)
        return FileResponse(path, filename=name)

    @app.post("/v1/tasks/{task_id}/cancel", tags=["tasks"], summary="Cancel a task")
    async def task_cancel(request: Request, task_id: str, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        return _ok(await run_in_threadpool(svc(request).cancel, task_id, user))

    @app.post("/v1/tasks/{task_id}/retry", tags=["tasks"], summary="Retry a dead-lettered task")
    async def task_retry(request: Request, task_id: str, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        return _ok(await run_in_threadpool(svc(request).retry, task_id, user), 202)

    @app.get("/v1/tasks/{task_id}/events", tags=["tasks"], summary="Server-Sent Events stream of status changes")
    async def task_events(request: Request, task_id: str, authorization: str | None = Header(None)):
        user = authenticate_user(settings, authorization)
        service = svc(request)
        await run_in_threadpool(service.get, task_id, user)  # 404 before the stream starts

        async def stream():
            last, idle, deadline = None, 0.0, time.monotonic() + 30 * 60
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    return
                try:
                    view = await run_in_threadpool(service.get, task_id, user)
                except NotFound:
                    return
                snapshot = (view["state"], view["attempt"], view["queue_position"])
                if snapshot != last:
                    last, idle = snapshot, 0.0
                    yield f"event: status\ndata: {json.dumps(view)}\n\n"
                    if view["state"] in S.TERMINAL_STATES:
                        return
                elif idle >= 15:
                    idle = 0.0
                    yield ": keep-alive\n\n"
                await asyncio.sleep(1.0)
                idle += 1.0

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ monitoring
    @app.get("/v1/stats", tags=["ops"], summary="Queue and worker statistics")
    async def stats(request: Request, authorization: str | None = Header(None)):
        authenticate_admin(settings, authorization)
        return _ok(await run_in_threadpool(svc(request).store.stats))

    @app.get("/metrics", tags=["ops"], summary="Prometheus metrics", response_class=PlainTextResponse)
    async def metrics(request: Request, authorization: str | None = Header(None)):
        authenticate_admin(settings, authorization)
        text = render_prometheus(await run_in_threadpool(svc(request).store.stats))
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    return app

