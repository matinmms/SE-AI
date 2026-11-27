import io
import json
import logging
import os
import tracemalloc
import unittest

from tests.helpers import make_stack, make_wav, submit_bytes, tmpdir, unique_wav

from app import states as S
from app.auth import AuthError, authenticate_admin, authenticate_user
from app.config import Settings
from app.intake import InvalidUpload, check_magic, sanitize_filename, sniff_kind, stream_to_disk
from app.logging_setup import JsonFormatter
from app.metrics import render_prometheus
from app.service import Conflict, NotFound
from app.store import QueueFull, RateLimited


class IntakeTests(unittest.TestCase):
    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename("../../etc/passwd.wav"), "passwd.wav")
        self.assertEqual(sanitize_filename("C:\\x\\voice\u0000.mp3"), "voice.mp3")
        self.assertEqual(sanitize_filename(""), "audio")
        self.assertLessEqual(len(sanitize_filename("a" * 500 + ".wav")), 120)

    def test_magic_bytes(self):
        self.assertEqual(sniff_kind(make_wav()[:64]), "wav")
        self.assertEqual(sniff_kind(b"ID3\x04" + b"\0" * 60), "mpeg")
        self.assertEqual(sniff_kind(b"OggS" + b"\0" * 60), "ogg")
        self.assertEqual(sniff_kind(b"#!AMR\n"), "amr")
        self.assertIsNone(sniff_kind(b"MZ\x90\x00" + b"\0" * 60))
        check_magic(".wav", make_wav()[:64])
        with self.assertRaises(InvalidUpload):
            check_magic(".mp3", make_wav()[:64])  # right audio, wrong extension
        with self.assertRaises(InvalidUpload):
            check_magic(".wav", b"#!/bin/sh\nrm -rf /\n")

    def test_stream_size_cap_and_cleanup(self):
        with tmpdir() as tmp:
            from pathlib import Path
            dest = Path(tmp) / "audio.wav"
            with self.assertRaises(InvalidUpload) as ctx:
                stream_to_disk(io.BytesIO(b"x" * 5000).read, dest, max_bytes=1000)
            self.assertEqual(ctx.exception.http_status, 413)
            self.assertEqual(os.listdir(tmp), [])  # no .part left behind
            with self.assertRaises(InvalidUpload):
                stream_to_disk(io.BytesIO(b"").read, dest, max_bytes=1000)

    def test_incomplete_upload_leaves_nothing(self):
        with tmpdir() as tmp:
            from pathlib import Path

            def broken_read(_n, state={"n": 0}):
                state["n"] += 1
                if state["n"] > 1:
                    raise ConnectionResetError("client vanished")
                return b"x" * 100

            with self.assertRaises(ConnectionResetError):
                stream_to_disk(broken_read, Path(tmp) / "audio.wav", max_bytes=10_000)
            self.assertEqual(os.listdir(tmp), [])

    def test_upload_memory_is_constant(self):
        """A 60 MB upload must not be buffered in RAM: peak traced allocation stays far below the file size."""
        with tmpdir() as tmp:
            from pathlib import Path

            class Endless:
                def __init__(self, total):
                    self.left = total

                def read(self, n):
                    n = min(n, self.left)
                    self.left -= n
                    return b"\x01" * n

            tracemalloc.start()
            size, _ = stream_to_disk(Endless(60 * 1024 * 1024).read, Path(tmp) / "a.wav", max_bytes=100 * 1024 * 1024)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertEqual(size, 60 * 1024 * 1024)
            self.assertLess(peak, 8 * 1024 * 1024, f"peak {peak} bytes")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tmpdir()
        self.addCleanup(self._tmp.cleanup)

    def stack(self, **kw):
        return make_stack(self._tmp.name, **kw)

    def test_valid_upload_is_queued_with_task_id(self):
        _, store, svc = self.stack()
        res = submit_bytes(svc, make_wav(), title="Lecture 1", course_name="Genetics")
        self.assertFalse(res.deduplicated)
        view = svc.get(res.job.id, "u1", include_history=True)
        self.assertEqual(view["state"], S.QUEUED)
        self.assertEqual(view["queue_position"], 1)
        self.assertAlmostEqual(res.job.duration_seconds, 1.0, delta=0.1)
        self.assertEqual([h["state"] for h in view["history"]], [S.RECEIVED, S.QUEUED])

    def test_invalid_uploads_rejected_and_nothing_stored(self):
        settings, store, svc = self.stack()
        cases = [("a.txt", b"hello", 415), ("a.wav", b"", 422), ("a.wav", b"#!/bin/sh\n" + b"x" * 100, 415),
                 ("a.wav", make_wav()[:44] + b"\0" * 5 + make_wav()[44:60], None)]
        for name, data, status in cases:
            with self.assertRaises(InvalidUpload) as ctx:
                submit_bytes(svc, data, filename=name)
            if status:
                self.assertEqual(ctx.exception.http_status, status)
        self.assertEqual(os.listdir(settings.spool_dir), [])
        self.assertEqual(store.stats()["tasks_by_state"][S.QUEUED], 0)
        self.assertGreaterEqual(store.stats()["counters"]["uploads_rejected_total:unsupported_media_type"], 1)

    def test_truncated_audio_is_rejected_by_probe(self):
        _, _, svc = self.stack()
        header_only = make_wav()[:44]  # valid RIFF/WAVE header, no samples
        with self.assertRaises(InvalidUpload):
            submit_bytes(svc, header_only)

    def test_duration_limit(self):
        _, _, svc = self.stack(VQ_MAX_DURATION_SECONDS=2)
        with self.assertRaises(InvalidUpload) as ctx:
            submit_bytes(svc, make_wav(seconds=5))
        self.assertEqual(ctx.exception.code, "audio_too_long")

    def test_size_limit(self):
        _, _, svc = self.stack(VQ_MAX_UPLOAD_MB=1)
        with self.assertRaises(InvalidUpload) as ctx:
            submit_bytes(svc, make_wav(seconds=100, rate=8000))  # ~1.6 MB
        self.assertEqual(ctx.exception.http_status, 413)

    def test_backpressure_rejects_before_storing_bytes(self):
        settings, store, svc = self.stack(VQ_MAX_QUEUE_DEPTH=2)
        submit_bytes(svc, unique_wav(1), user="a")
        submit_bytes(svc, unique_wav(2), user="b")
        with self.assertRaises(QueueFull):
            submit_bytes(svc, unique_wav(3), user="c")
        self.assertEqual(len(os.listdir(settings.spool_dir)), 2)  # the rejected upload left no files

    def test_rate_limit(self):
        _, _, svc = self.stack(VQ_SUBMIT_RATE_PER_MINUTE=2)
        submit_bytes(svc, unique_wav(1)), submit_bytes(svc, unique_wav(2))
        with self.assertRaises(RateLimited):
            submit_bytes(svc, unique_wav(3))

    def test_duplicate_upload_returns_same_task_and_frees_space(self):
        settings, _, svc = self.stack()
        a = submit_bytes(svc, make_wav(), title="x")
        b = submit_bytes(svc, make_wav(), title="x")
        self.assertTrue(b.deduplicated)
        self.assertEqual(a.job.id, b.job.id)
        self.assertEqual(len(os.listdir(settings.spool_dir)), 1)

    def test_ownership_is_enforced(self):
        _, _, svc = self.stack()
        job = submit_bytes(svc, make_wav(), user="alice").job
        for call in (lambda: svc.get(job.id, "mallory"), lambda: svc.result(job.id, "mallory"),
                     lambda: svc.cancel(job.id, "mallory"), lambda: svc.result_file(job.id, "mallory", "note.html")):
            with self.assertRaises(NotFound):
                call()
        self.assertEqual(svc.list("mallory"), [])
        self.assertEqual(len(svc.list("alice")), 1)

    def test_result_not_ready_and_file_whitelist(self):
        _, _, svc = self.stack()
        job = submit_bytes(svc, make_wav()).job
        with self.assertRaises(Conflict) as ctx:
            svc.result(job.id, "u1")
        self.assertEqual(ctx.exception.code, "task_not_completed")
        for evil in ("../../etc/passwd", "audio.wav", "note.html/../../x"):
            with self.assertRaises((NotFound, Conflict)):
                svc.result_file(job.id, "u1", evil)

    def test_cancel_removes_audio(self):
        settings, store, svc = self.stack()
        job = submit_bytes(svc, make_wav()).job
        view = svc.cancel(job.id, "u1")
        self.assertEqual(view["state"], S.CANCELLED)
        self.assertEqual(os.listdir(settings.spool_dir), [])
        self.assertIsNone(store.get(job.id).audio_path)

    def test_readiness(self):
        _, _, svc = self.stack()
        report = svc.readiness()
        self.assertTrue(report["ready"], report)


class AuthMetricsLoggingTests(unittest.TestCase):
    def _settings(self, **extra):
        env = {"VQ_DATA_DIR": "/tmp/vq-auth", "VQ_API_TOKENS": "tokA:alice,tokB:bob", "VQ_ADMIN_TOKEN": "adm", **extra}
        return Settings.from_env(env)

    def test_user_tokens(self):
        s = self._settings()
        self.assertEqual(authenticate_user(s, "Bearer tokA"), "alice")
        self.assertEqual(authenticate_user(s, "bearer tokB"), "bob")
        for bad in (None, "", "Bearer nope", "Basic tokA", "Bearer "):
            with self.assertRaises(AuthError):
                authenticate_user(s, bad)

    def test_admin_token(self):
        s = self._settings()
        authenticate_admin(s, "Bearer adm")
        with self.assertRaises(AuthError):
            authenticate_admin(s, "Bearer tokA")  # a user token is not an admin token
        with self.assertRaises(AuthError):
            authenticate_admin(self._settings(VQ_ADMIN_TOKEN=""), "Bearer anything")

    def test_production_guards(self):
        with self.assertRaises(ValueError):
            self._settings(VQ_ENV="production", VQ_PIPELINE_BACKEND="fake")
        with self.assertRaises(ValueError):
            Settings.from_env({"VQ_AUTH_MODE": "tokens"})  # tokens mode without tokens

    def test_prometheus_output(self):
        with tmpdir() as tmp:
            _, store, svc = make_stack(tmp)
            submit_bytes(svc, make_wav())
            text = render_prometheus(store.stats())
        self.assertIn("vq_queue_depth 1", text)
        self.assertIn('vq_tasks{state="QUEUED"} 1', text)
        self.assertIn("# TYPE vq_tasks_completed_total counter", text)
        self.assertIn("vq_circuit_breaker_open 0", text)

    def test_logs_are_json_and_redact_secrets(self):
        fmt = JsonFormatter()
        rec = logging.LogRecord("t", logging.INFO, "f", 1, "auth header Bearer SECRETVALUE123 seen", (), None)
        rec.api_token = "SECRETVALUE123"
        rec.nested = {"authorization": "Bearer SECRETVALUE123", "ok": 1}
        line = fmt.format(rec)
        self.assertNotIn("SECRETVALUE123", line)
        payload = json.loads(line)
        self.assertEqual(payload["nested"]["ok"], 1)
        self.assertIn("request_id", payload)
        self.assertIn("task_id", payload)


if __name__ == "__main__":
    unittest.main()
