"""Integration tests with REAL worker processes (spawned), a real SQLite queue and real audio validation.
Only the speech/note provider is replaced (FakePipeline) -- no network, no cost."""
import os
import signal
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.helpers import make_stack, make_wav, submit_bytes, tmpdir, unique_wav, wait_until

from app import states as S
from app.store import QueueFull
from app.worker import WorkerPool


class PoolTestCase(unittest.TestCase):
    pools: list

    def setUp(self):
        self._tmp = tmpdir()
        self.addCleanup(self._tmp.cleanup)
        self.pools = []
        self._supervising = threading.Event()

    def start(self, workers: int = 2, **overrides):
        self.settings, self.store, self.svc = make_stack(self._tmp.name, **overrides)
        return self.add_pool(workers)

    def add_pool(self, workers: int) -> WorkerPool:
        pool = WorkerPool(self.settings, workers)
        pool.start()
        self.pools.append(pool)
        if not self._supervising.is_set():
            self._supervising.set()
            threading.Thread(target=self._supervise, daemon=True).start()
        return pool

    def _supervise(self):
        while self._supervising.is_set():
            for pool in list(self.pools):
                pool.supervise_once()
            time.sleep(0.2)

    def tearDown(self):
        self._supervising.clear()
        for pool in self.pools:
            pool.stop(grace=20)

    def state(self, task_id):
        return self.store.get(task_id).state

    def wait_all(self, ids, state=S.COMPLETED, timeout=60):
        wait_until(lambda: all(self.state(i) == state for i in ids), timeout, 0.1, f"all tasks {state}")

    def history(self, task_id):
        return [e["state"] for e in self.store.events(task_id)]


class FunctionalTests(PoolTestCase):
    def test_single_upload_to_result(self):
        self.start(workers=1)
        job = submit_bytes(self.svc, make_wav(), title="Lecture 1").job
        self.assertEqual(job.state, S.QUEUED)
        self.wait_all([job.id])
        result = self.svc.result(job.id, "u1")
        self.assertIn("transcript of audio.wav", result["transcript"])
        self.assertEqual(set(result["files"]), {"note.html", "note.json", "transcript.txt"})
        self.assertTrue(self.svc.result_file(job.id, "u1", "note.html").is_file())
        self.assertEqual(self.history(job.id), [S.RECEIVED, S.QUEUED, S.PROCESSING, S.COMPLETED])
        self.assertEqual(os.listdir(self.settings.spool_dir), [], "audio is deleted after processing")

    def test_status_reflects_processing_then_completed(self):
        self.start(workers=1, VQ_FAKE_SECONDS=1.5)
        job = submit_bytes(self.svc, make_wav()).job
        wait_until(lambda: self.state(job.id) == S.PROCESSING, 20, 0.05, "PROCESSING")
        self.assertIsNone(self.svc.get(job.id, "u1")["queue_position"])
        self.wait_all([job.id])

    def test_cancel_running_task_discards_result(self):
        self.start(workers=1, VQ_FAKE_SECONDS=1.5)
        job = submit_bytes(self.svc, make_wav()).job
        wait_until(lambda: self.state(job.id) == S.PROCESSING, 20, 0.05, "PROCESSING")
        self.assertTrue(self.svc.cancel(job.id, "u1")["cancellation_pending"])
        self.wait_all([job.id], S.CANCELLED)
        self.assertFalse((self.settings.results_dir / job.id / "attempt-1").exists())


class ConcurrencyTests(PoolTestCase):
    def test_burst_from_many_users_never_exceeds_cap_and_loses_nothing(self):
        """Two worker 'containers' (3 + 3 slots) share one queue whose cluster-wide cap is 3."""
        self.start(workers=3, VQ_GLOBAL_MAX_PROCESSING=3, VQ_PER_USER_MAX_RUNNING=2, VQ_FAKE_SECONDS=0.3)
        self.add_pool(3)
        total = 60
        ids, lock = [], threading.Lock()

        def upload(i):
            res = submit_bytes(self.svc, unique_wav(i), user=f"user{i % 6}", title=f"t{i}")
            with lock:
                ids.append(res.job.id)

        peak = {"processing": 0, "per_user": 0}
        stop = threading.Event()

        def sampler():
            while not stop.is_set():
                with self.store.db.read() as c:
                    peak["processing"] = max(peak["processing"], c.one("SELECT COUNT(*) AS n FROM jobs WHERE state='PROCESSING'")["n"])
                    row = c.one("SELECT MAX(n) AS m FROM (SELECT COUNT(*) AS n FROM jobs WHERE state='PROCESSING' GROUP BY user_id)")
                    peak["per_user"] = max(peak["per_user"], row["m"] or 0)
                time.sleep(0.02)

        t = threading.Thread(target=sampler, daemon=True)
        t.start()
        started = time.monotonic()
        with ThreadPoolExecutor(12) as pool:
            list(pool.map(upload, range(total)))
        accept_time = time.monotonic() - started
        self.wait_all(ids, timeout=90)
        stop.set()
        t.join()
        self.assertEqual(len(set(ids)), total)
        self.assertLessEqual(peak["processing"], 3, peak)
        self.assertGreaterEqual(peak["processing"], 2, "workers should actually run in parallel")
        self.assertLessEqual(peak["per_user"], 2, peak)
        self.assertLess(accept_time, 20, "the API path must not block on processing")
        for i in ids:
            self.assertEqual(self.store.get(i).attempts, 1)
            self.assertEqual(self.history(i).count(S.COMPLETED), 1)
        self.assertEqual(self.store.stats()["counters"]["tasks_completed_total"], total)

    def test_queue_saturation_rejects_excess_but_loses_nothing_accepted(self):
        self.start(workers=1, VQ_GLOBAL_MAX_PROCESSING=1, VQ_MAX_QUEUE_DEPTH=8, VQ_FAKE_SECONDS=0.6)
        accepted, rejected = [], []
        for i in range(30):
            try:
                accepted.append(submit_bytes(self.svc, unique_wav(i), user=f"u{i}").job.id)
            except QueueFull as exc:
                rejected.append(exc)
        self.assertGreater(len(rejected), 0)
        self.assertLessEqual(len(accepted), 8 + 3, "accepted work is bounded by queue capacity")
        self.assertEqual(len(accepted) + len(rejected), 30)
        self.assertTrue(all(e.retry_after > 0 for e in rejected))
        self.wait_all(accepted, timeout=90)
        # after draining, capacity is available again (recovery)
        again = submit_bytes(self.svc, unique_wav(999), user="late").job
        self.wait_all([again.id])

    def test_concurrent_identical_submissions_create_one_task(self):
        self.settings, self.store, self.svc = make_stack(self._tmp.name)
        data = make_wav(1.3)
        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(lambda _: submit_bytes(self.svc, data, idempotency_key="same-key"), range(16)))
        self.assertEqual(len({r.job.id for r in results}), 1)
        self.assertEqual(sum(1 for r in results if not r.deduplicated), 1)
        self.assertEqual(len(os.listdir(self.settings.spool_dir)), 1)
        with ThreadPoolExecutor(16) as pool:  # same content, no key
            results = list(pool.map(lambda _: submit_bytes(self.svc, make_wav(1.7), user="v"), range(16)))
        self.assertEqual(len({r.job.id for r in results}), 1)


class ReliabilityTests(PoolTestCase):
    def test_provider_outage_pauses_dispatch_without_losing_tasks(self):
        self.start(workers=3, VQ_BREAKER_FAILURE_THRESHOLD=2, VQ_BREAKER_COOLDOWN_SECONDS=1, VQ_FAKE_SECONDS=0.1)
        outage = self.settings.data_dir / "fake_outage"
        outage.write_text("down")
        ids = [submit_bytes(self.svc, unique_wav(i), title="fake:outage").job.id for i in range(8)]
        wait_until(lambda: self.store.stats()["counters"].get("breaker_trips_total", 0) >= 1, 30, 0.1, "breaker to open")
        time.sleep(3)  # stay down for a while
        states = {self.state(i) for i in ids}
        self.assertTrue(states <= {S.QUEUED, S.RETRYING, S.PROCESSING}, f"tasks must stay recoverable, got {states}")
        stats = self.store.stats()
        self.assertEqual(stats["tasks_by_state"][S.FAILED], 0)
        self.assertGreaterEqual(stats["circuit_breaker"]["trips"], 1)
        # dispatch is throttled: far fewer attempts than a retry storm would produce
        attempts_while_down = stats["counters"].get("task_retries_total", 0)
        self.assertLess(attempts_while_down, 8 * 6, attempts_while_down)
        outage.unlink()  # provider comes back
        self.wait_all(ids, timeout=60)
        self.assertEqual(self.store.stats()["tasks_by_state"][S.FAILED], 0)
        self.assertTrue(all(self.store.get(i).attempts == 1 for i in ids), "outage must not consume retry budget")

    def test_worker_crash_midjob_is_recovered_exactly_once(self):
        self.start(workers=2, VQ_FAKE_SECONDS=0.4)
        ids = [submit_bytes(self.svc, unique_wav(i), title="fake:crash").job.id for i in range(3)]
        self.wait_all(ids, timeout=90)
        for i in ids:
            job = self.store.get(i)
            self.assertEqual(job.attempts, 2, "crashed once, then recovered")
            hist = self.history(i)
            self.assertEqual(hist.count(S.COMPLETED), 1)
            self.assertEqual(hist.count(S.PROCESSING), 2)
            attempts = sorted(p.name for p in (self.settings.results_dir / i).iterdir())
            self.assertEqual(attempts, ["attempt-2"], "partial output of the crashed attempt is removed")
        self.assertGreaterEqual(self.store.stats()["counters"]["tasks_reaped_total"], 3)

    def test_sigkill_of_a_busy_worker_requeues_its_task(self):
        self.start(workers=2, VQ_FAKE_SECONDS=0.1)
        job = submit_bytes(self.svc, unique_wav(1), title="fake:sleep=4").job
        wait_until(lambda: self.state(job.id) == S.PROCESSING, 20, 0.05, "PROCESSING")
        victim = wait_until(lambda: next((w for w in self.store.stats()["workers"] if w["current_job"] == job.id), None), 10, 0.1, "busy worker")
        os.kill(victim["pid"], signal.SIGKILL)
        self.wait_all([job.id], timeout=60)
        self.assertEqual(self.store.get(job.id).attempts, 2)
        self.assertEqual(self.history(job.id).count(S.COMPLETED), 1)

    def test_transient_failures_are_retried_with_backoff(self):
        self.start(workers=1, VQ_MAX_ATTEMPTS=4)
        job = submit_bytes(self.svc, unique_wav(1), title="fake:flaky=2").job
        self.wait_all([job.id])
        self.assertEqual(self.store.get(job.id).attempts, 3)
        self.assertEqual(self.history(job.id), [S.RECEIVED, S.QUEUED, S.PROCESSING, S.RETRYING, S.PROCESSING, S.RETRYING, S.PROCESSING, S.COMPLETED])

    def test_permanent_failure_is_not_retried_and_cleans_up(self):
        self.start(workers=1)
        job = submit_bytes(self.svc, unique_wav(1), title="fake:fail=permanent").job
        self.wait_all([job.id], S.FAILED)
        j = self.store.get(job.id)
        self.assertEqual((j.attempts, j.error_stage, j.dead_letter), (1, "AUDIO_INPUT", 0))
        self.assertIn("unreadable", self.svc.get(job.id, "u1")["error"]["message"])
        self.assertEqual(os.listdir(self.settings.spool_dir), [])

    def test_exhausted_retries_go_to_dead_letter_queue_and_can_be_requeued(self):
        self.start(workers=1, VQ_MAX_ATTEMPTS=2, VQ_BACKOFF_BASE_SECONDS=0.1)
        job = submit_bytes(self.svc, unique_wav(1), title="fake:flaky=99").job
        self.wait_all([job.id], S.FAILED)
        j = self.store.get(job.id)
        self.assertEqual((j.attempts, j.dead_letter), (2, 1))
        self.assertTrue(Path(j.audio_path).is_file(), "audio is kept so the task can be re-queued")
        self.assertEqual([d.id for d in self.store.dead_letters()], [job.id])
        self.assertEqual(self.svc.retry(job.id, "u1")["state"], S.QUEUED)

    def test_graceful_shutdown_finishes_current_task(self):
        pool = self.start(workers=1, VQ_FAKE_SECONDS=2.0)
        job = submit_bytes(self.svc, unique_wav(1)).job
        wait_until(lambda: self.state(job.id) == S.PROCESSING, 20, 0.05, "PROCESSING")
        self._supervising.clear()
        pool.stop(grace=30)  # SIGTERM
        self.assertEqual(self.state(job.id), S.COMPLETED, "in-flight task finished before the worker exited")
        self.assertEqual(self.store.get(job.id).attempts, 1)
        self.assertEqual(self.store.stats()["workers_active"], 0, "worker deregistered itself")
        self.pools.clear()

    def test_queued_tasks_survive_total_worker_loss_and_resume(self):
        """No workers at all: uploads are still accepted and stay queued; a new worker picks them up."""
        self.settings, self.store, self.svc = make_stack(self._tmp.name)
        ids = [submit_bytes(self.svc, unique_wav(i)).job.id for i in range(6)]
        time.sleep(1)
        self.assertTrue(all(self.state(i) == S.QUEUED for i in ids))
        self.add_pool(2)
        self.wait_all(ids)


if __name__ == "__main__":
    unittest.main()
