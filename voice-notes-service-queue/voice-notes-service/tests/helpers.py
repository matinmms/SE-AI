import array
import io
import math
import os
import struct
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.db import open_database  # noqa: E402
from app.service import TaskService  # noqa: E402
from app.store import JobStore  # noqa: E402


def make_wav(seconds: float = 1.0, freq: int = 440, rate: int = 8000) -> bytes:
    """Valid mono 16-bit WAV. Different (seconds, freq) -> different bytes -> different sha256."""
    n = int(seconds * rate)
    samples = array.array("h", (int(6000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def unique_wav(i: int) -> bytes:
    return make_wav(seconds=0.6 + (i % 7) * 0.05, freq=200 + i)


def make_settings(tmp: str, **overrides) -> Settings:
    env = {"VQ_DATA_DIR": tmp, "VQ_AUTH_MODE": "none", "VQ_PIPELINE_BACKEND": "fake", "VQ_FAKE_SECONDS": "0.2",
           "VQ_HEARTBEAT_SECONDS": "0.5", "VQ_LEASE_SECONDS": "2", "VQ_POLL_INTERVAL_SECONDS": "0.1",
           "VQ_BACKOFF_BASE_SECONDS": "0.2", "VQ_BACKOFF_MAX_SECONDS": "1", "VQ_BREAKER_COOLDOWN_SECONDS": "1",
           "VQ_BREAKER_MAX_COOLDOWN_SECONDS": "2", "VQ_SUBMIT_RATE_PER_MINUTE": "100000", "VQ_PER_USER_MAX_ACTIVE": "100000",
           "VQ_MAX_QUEUE_DEPTH": "100000", "VQ_MAINTENANCE_INTERVAL_SECONDS": "0.5", "VQ_MIN_FREE_DISK_GB": "0", "VQ_GLOBAL_MAX_PROCESSING": "4", "VQ_PER_USER_MAX_RUNNING": "4"}
    env.update({k: str(v) for k, v in overrides.items()})
    return Settings.from_env(env)


class FakeClock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_stack(tmp: str, clock=None, **overrides):
    settings = make_settings(tmp, **overrides)
    settings.ensure_dirs()
    store = JobStore(open_database(settings), settings, clock=clock or time.time)
    return settings, store, TaskService(settings, store)


def raw_job(store: JobStore, user: str = "u1", **kw):
    """Insert a job row directly (bypasses file handling) for store-level tests."""
    job_id = uuid.uuid4().hex
    args = dict(job_id=job_id, user_id=user, filename="a.wav", ext=".wav", size_bytes=10, sha256=uuid.uuid4().hex, duration_seconds=1.0,
                title="", course_name="", professor_name="", make_pdf=False, idempotency_key=None, request_id="r", audio_path=f"/x/{job_id}")
    args.update(kw)
    return store.create_job(**args).job


def submit_bytes(service: TaskService, data: bytes, user: str = "u1", filename: str = "a.wav", **kw):
    buf = io.BytesIO(data)
    return service.submit(user_id=user, filename=filename, read=buf.read, **kw)


def wait_until(predicate, timeout: float = 30.0, interval: float = 0.1, message: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {message}")


def tmpdir() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="vq-test-")
