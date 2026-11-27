"""HTTP-layer tests. They need fastapi + httpx + python-multipart (requirements-dev.txt) and are SKIPPED when those are missing
(they were skipped in the offline build sandbox, so this file has never been executed by the author)."""
import importlib.util
import unittest

from tests.helpers import make_wav, tmpdir, unique_wav

HAVE = all(importlib.util.find_spec(m) for m in ("fastapi", "httpx", "multipart"))


@unittest.skipUnless(HAVE, "fastapi/httpx/python-multipart not installed")
class ApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from app.api import create_app
        from tests.helpers import make_settings

        self._tmp = tmpdir()
        self.addCleanup(self._tmp.cleanup)
        settings = make_settings(self._tmp.name, VQ_AUTH_MODE="tokens", VQ_API_TOKENS="ta:alice,tb:bob", VQ_ADMIN_TOKEN="adm")
        self._cm = TestClient(create_app(settings))
        self.client = self._cm.__enter__()
        self.addCleanup(self._cm.__exit__, None, None, None)
        self.a = {"Authorization": "Bearer ta"}
        self.b = {"Authorization": "Bearer tb"}

    def upload(self, data=None, headers=None, name="v.wav"):
        return self.client.post("/v1/tasks", headers=headers or self.a, files={"file": (name, data or make_wav(), "audio/wav")})

    def test_health_ready(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/readyz").status_code, 200)

    def test_auth_required(self):
        self.assertEqual(self.upload(headers={}).status_code, 401)
        self.assertEqual(self.client.get("/v1/stats", headers=self.a).status_code, 401)
        self.assertEqual(self.client.get("/v1/stats", headers={"Authorization": "Bearer adm"}).status_code, 200)

    def test_upload_status_and_ownership(self):
        r = self.upload()
        self.assertEqual(r.status_code, 202, r.text)
        task = r.json()["data"]
        self.assertEqual(task["state"], "QUEUED")
        self.assertIn("X-Request-ID", r.headers)
        self.assertEqual(self.client.get(f"/v1/tasks/{task['task_id']}", headers=self.a).status_code, 200)
        self.assertEqual(self.client.get(f"/v1/tasks/{task['task_id']}", headers=self.b).status_code, 404)
        res = self.client.get(f"/v1/tasks/{task['task_id']}/result", headers=self.a)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "task_not_completed"))

    def test_invalid_uploads(self):
        self.assertEqual(self.upload(b"not audio", name="x.txt").status_code, 415)
        self.assertEqual(self.upload(b"#!/bin/sh\n" + b"x" * 100).status_code, 415)

    def test_cancel_and_metrics(self):
        tid = self.upload(unique_wav(5)).json()["data"]["task_id"]
        self.assertEqual(self.client.post(f"/v1/tasks/{tid}/cancel", headers=self.a).json()["data"]["state"], "CANCELLED")
        text = self.client.get("/metrics", headers={"Authorization": "Bearer adm"}).text
        self.assertIn("vq_queue_depth", text)


if __name__ == "__main__":
    unittest.main()
