"""HTTP load test (Locust). NOT executed during development here (Locust and the API stack were unavailable offline).

    pip install locust
    export VQ_TOKENS="tokA:alice,tokB:bob"      # same value as the API's VQ_API_TOKENS (tokens only; users are inferred)
    locust -f loadtest/locustfile.py --host http://localhost:8080 --users 50 --spawn-rate 10 --run-time 5m --headless

Tunables (environment): LOAD_AUDIO_SECONDS (default 5), LOAD_AUDIO_VARIANTS (default 200), LOAD_POLL_SECONDS (default 2),
LOAD_USE_SSE (0/1). Each simulated user uploads one recording, then polls its status like a real client until it finishes.
"""
import array
import io
import itertools
import math
import os
import random
import time
import wave

from locust import HttpUser, between, task

TOKENS = [t.split(":", 1)[0] for t in os.environ.get("VQ_TOKENS", "devtoken:dev").split(",") if t]
SECONDS = float(os.environ.get("LOAD_AUDIO_SECONDS", "5"))
VARIANTS = int(os.environ.get("LOAD_AUDIO_VARIANTS", "200"))
POLL = float(os.environ.get("LOAD_POLL_SECONDS", "2"))


def _wav(freq: int) -> bytes:
    rate = 8000
    data = array.array("h", (int(6000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(SECONDS * rate))))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(data.tobytes())
    return buf.getvalue()


AUDIO = [_wav(200 + i) for i in range(VARIANTS)]  # distinct bytes, so content de-duplication does not hide the load
_counter = itertools.count()


class VoiceUser(HttpUser):
    wait_time = between(1, 3)

    def on_start(self):
        self.headers = {"Authorization": f"Bearer {random.choice(TOKENS)}"}

    @task
    def upload_and_wait(self):
        audio = AUDIO[next(_counter) % VARIANTS]
        with self.client.post("/v1/tasks", headers={**self.headers, "Idempotency-Key": f"locust-{random.random()}"},
                              files={"file": ("voice.wav", audio, "audio/wav")}, data={"title": "load test"},
                              name="POST /v1/tasks", catch_response=True) as resp:
            if resp.status_code in (429, 503):  # backpressure is expected behaviour under overload, not a failure
                resp.success()
                time.sleep(float(resp.headers.get("Retry-After", "5")))
                return
            if resp.status_code not in (200, 202):
                resp.failure(f"unexpected {resp.status_code}: {resp.text[:200]}")
                return
            task_id = resp.json()["data"]["task_id"]
        deadline = time.time() + 600
        while time.time() < deadline:
            time.sleep(POLL)
            with self.client.get(f"/v1/tasks/{task_id}", headers=self.headers, name="GET /v1/tasks/{id}", catch_response=True) as r:
                if r.status_code != 200:
                    r.failure(f"status poll {r.status_code}")
                    return
                state = r.json()["data"]["state"]
            if state == "COMPLETED":
                self.client.get(f"/v1/tasks/{task_id}/result", headers=self.headers, name="GET /v1/tasks/{id}/result")
                return
            if state in ("FAILED", "CANCELLED"):
                return
