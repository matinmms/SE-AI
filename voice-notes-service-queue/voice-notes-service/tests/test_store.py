import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from tests.helpers import FakeClock, make_stack, raw_job, tmpdir

from app import states as S
from app.store import IdempotencyConflict, QueueFull, RateLimited, UserLimitExceeded


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tmpdir()
        self.addCleanup(self._tmp.cleanup)
        self.clock = FakeClock()

    def stack(self, **kw):
        settings, store, _ = make_stack(self._tmp.name, clock=self.clock, **kw)
        return settings, store

    # ---- lifecycle -------------------------------------------------
    def test_new_job_is_queued_and_history_records_received(self):
        _, store = self.stack()
        job = raw_job(store)
        self.assertEqual(job.state, S.QUEUED)
        self.assertEqual([e["state"] for e in store.events(job.id)], [S.RECEIVED, S.QUEUED])

    def test_claim_complete_happy_path(self):
        _, store = self.stack()
        job = raw_job(store)
        claimed = store.claim_next("w1")
        self.assertEqual((claimed.id, claimed.state, claimed.attempts), (job.id, S.PROCESSING, 1))
        self.assertIsNone(store.claim_next("w2"))  # nothing else to hand out
        self.assertEqual(store.complete(job.id, "w1", "/r", {"title": "t"}), S.COMPLETED)
        self.assertEqual(store.get(job.id).state, S.COMPLETED)

    def test_complete_is_fenced_to_the_lease_holder(self):
        _, store = self.stack()
        job = raw_job(store)
        store.claim_next("w1")
        self.assertIsNone(store.complete(job.id, "intruder", "/r", {}))
        self.assertEqual(store.get(job.id).state, S.PROCESSING)

    def test_claim_is_atomic_under_contention(self):
        _, store = self.stack(VQ_GLOBAL_MAX_PROCESSING=100, VQ_PER_USER_MAX_RUNNING=100)
        ids = {raw_job(store, user=f"u{i}").id for i in range(30)}
        got, lock = [], threading.Lock()

        def grab(n):
            while True:
                job = store.claim_next(f"w{n}")
                if job is None:
                    return
                with lock:
                    got.append(job.id)

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(grab, range(8)))
        self.assertEqual(len(got), 30)
        self.assertEqual(set(got), ids)  # every job handed out exactly once

    # ---- concurrency rules ----------------------------------------
    def test_global_cap(self):
        _, store = self.stack(VQ_GLOBAL_MAX_PROCESSING=2)
        for i in range(5):
            raw_job(store, user=f"u{i}")
        self.assertIsNotNone(store.claim_next("a"))
        self.assertIsNotNone(store.claim_next("b"))
        self.assertIsNone(store.claim_next("c"))

    def test_per_user_running_cap(self):
        _, store = self.stack(VQ_PER_USER_MAX_RUNNING=2, VQ_GLOBAL_MAX_PROCESSING=10)
        for _ in range(5):
            raw_job(store, user="greedy")
        raw_job(store, user="other")
        first = [store.claim_next(f"w{i}") for i in range(3)]
        self.assertEqual(sorted(j.user_id for j in first if j), ["greedy", "greedy", "other"])
        self.assertIsNone(store.claim_next("w9"))

    def test_fair_round_robin_between_users(self):
        _, store = self.stack(VQ_PER_USER_MAX_RUNNING=10, VQ_GLOBAL_MAX_PROCESSING=10)
        for _ in range(20):
            raw_job(store, user="big")
            self.clock.advance(0.01)
        small = raw_job(store, user="small")
        order = []
        for i in range(4):
            order.append(store.claim_next(f"w{i}").user_id)
        self.assertIn("small", order[:2], "a user with one task must not wait behind another user's 20 tasks")
        self.assertEqual(store.get(small.id).state, S.PROCESSING)

    # ---- admission -------------------------------------------------
    def test_queue_full_rejected(self):
        _, store = self.stack(VQ_MAX_QUEUE_DEPTH=3)
        for i in range(3):
            raw_job(store, user=f"u{i}")
        with self.assertRaises(QueueFull):
            raw_job(store, user="late")

    def test_user_active_limit(self):
        _, store = self.stack(VQ_PER_USER_MAX_ACTIVE=2)
        raw_job(store), raw_job(store)
        with self.assertRaises(UserLimitExceeded):
            raw_job(store)
        raw_job(store, user="someone-else")  # other users unaffected

    def test_rate_limit_and_recovery(self):
        _, store = self.stack(VQ_SUBMIT_RATE_PER_MINUTE=3)
        for _ in range(3):
            raw_job(store)
        with self.assertRaises(RateLimited) as ctx:
            raw_job(store)
        self.assertGreaterEqual(ctx.exception.retry_after, 1)
        self.clock.advance(61)
        raw_job(store)

    def test_spool_capacity(self):
        _, store = self.stack(VQ_MAX_SPOOL_GB=0.001)  # ~1 MiB
        raw_job(store, size_bytes=900_000)
        with self.assertRaises(QueueFull):
            raw_job(store, size_bytes=500_000)

    def test_idempotency_key(self):
        _, store = self.stack()
        a = store.create_job(job_id="j1", user_id="u", filename="f", ext=".wav", size_bytes=1, sha256="s1", duration_seconds=1, title="",
                             course_name="", professor_name="", make_pdf=False, idempotency_key="k1", request_id="r", audio_path="/a")
        b = store.create_job(job_id="j2", user_id="u", filename="f", ext=".wav", size_bytes=1, sha256="s1", duration_seconds=1, title="",
                             course_name="", professor_name="", make_pdf=False, idempotency_key="k1", request_id="r", audio_path="/b")
        self.assertTrue(b.deduplicated)
        self.assertEqual(b.job.id, a.job.id)
        with self.assertRaises(IdempotencyConflict):
            store.create_job(job_id="j3", user_id="u", filename="f", ext=".wav", size_bytes=1, sha256="DIFFERENT", duration_seconds=1,
                             title="", course_name="", professor_name="", make_pdf=False, idempotency_key="k1", request_id="r", audio_path="/c")
        other = store.create_job(job_id="j4", user_id="v", filename="f", ext=".wav", size_bytes=1, sha256="s1", duration_seconds=1, title="x",
                                 course_name="", professor_name="", make_pdf=False, idempotency_key="k1", request_id="r", audio_path="/d")
        self.assertFalse(other.deduplicated)  # keys are scoped per user

    def test_content_hash_dedupe(self):
        _, store = self.stack()
        first = raw_job(store, sha256="same")
        again = store.create_job(job_id="zz", user_id="u1", filename="a.wav", ext=".wav", size_bytes=10, sha256="same", duration_seconds=1,
                                 title="", course_name="", professor_name="", make_pdf=False, idempotency_key=None, request_id="r",
                                 audio_path="/q")
        self.assertTrue(again.deduplicated)
        self.assertEqual(again.job.id, first.id)

    # ---- failure handling ------------------------------------------
    def test_retry_with_exponential_backoff_then_dead_letter(self):
        _, store = self.stack(VQ_MAX_ATTEMPTS=3, VQ_BACKOFF_BASE_SECONDS=10, VQ_BACKOFF_MAX_SECONDS=1000)
        job = raw_job(store)
        delays = []
        for attempt in range(1, 4):
            self.clock.advance(5000)
            claimed = store.claim_next("w")
            self.assertEqual(claimed.attempts, attempt)
            d = store.fail_attempt(job.id, "w", "NOTE_GENERATION", "boom", retryable=True, outage=False)
            if d.state == S.RETRYING:
                delays.append(d.next_attempt_at - self.clock())
        self.assertEqual(d.state, S.FAILED)
        self.assertTrue(d.dead_letter)
        self.assertEqual(len(delays), 2)
        self.assertTrue(8 <= delays[0] <= 12 and 16 <= delays[1] <= 24, delays)  # 10s then 20s, +/-20% jitter
        self.assertEqual(store.stats()["dead_letter_count"], 1)

    def test_retrying_task_is_not_claimed_before_its_time(self):
        _, store = self.stack(VQ_BACKOFF_BASE_SECONDS=100)
        job = raw_job(store)
        store.claim_next("w")
        store.fail_attempt(job.id, "w", "SERVICE", "x", retryable=True, outage=False)
        self.assertEqual(store.get(job.id).state, S.RETRYING)
        self.assertIsNone(store.claim_next("w"))
        self.clock.advance(200)
        self.assertEqual(store.claim_next("w").id, job.id)

    def test_non_retryable_failure_is_final_and_not_dead_lettered(self):
        _, store = self.stack()
        job = raw_job(store)
        store.claim_next("w")
        d = store.fail_attempt(job.id, "w", "AUDIO_INPUT", "bad", retryable=False, outage=False)
        self.assertEqual((d.state, d.dead_letter), (S.FAILED, False))

    def test_outage_failure_refunds_attempt(self):
        _, store = self.stack(VQ_MAX_ATTEMPTS=2)
        job = raw_job(store)
        for _ in range(10):
            self.clock.advance(1000)
            store.claim_next("w")
            d = store.fail_attempt(job.id, "w", "NOTE_MODEL_PRECHECK", "down", retryable=True, outage=True)
            self.assertEqual(d.state, S.RETRYING)
        self.assertEqual(store.get(job.id).attempts, 0)

    def test_reaper_requeues_expired_lease_and_fences_zombie(self):
        _, store = self.stack(VQ_LEASE_SECONDS=10, VQ_HEARTBEAT_SECONDS=1)
        job = raw_job(store)
        store.claim_next("dead-worker")
        self.assertEqual(store.reap_expired(), [])  # lease still valid
        self.clock.advance(11)
        self.assertEqual(store.reap_expired(), [job.id])
        self.assertEqual(store.get(job.id).state, S.RETRYING)
        self.assertEqual(store.claim_next("w2").id, job.id)
        # the old worker comes back from the dead and tries to finish: refused
        self.assertIsNone(store.complete(job.id, "dead-worker", "/stale", {}))
        self.assertEqual(store.complete(job.id, "w2", "/fresh", {}), S.COMPLETED)

    def test_reaper_dead_letters_after_max_attempts(self):
        _, store = self.stack(VQ_LEASE_SECONDS=10, VQ_HEARTBEAT_SECONDS=1, VQ_MAX_ATTEMPTS=1)
        job = raw_job(store)
        store.claim_next("w")
        self.clock.advance(11)
        store.reap_expired()
        j = store.get(job.id)
        self.assertEqual((j.state, j.dead_letter, j.error_stage), (S.FAILED, 1, "WORKER_LOST"))

    def test_heartbeat_extends_lease(self):
        _, store = self.stack(VQ_LEASE_SECONDS=10, VQ_HEARTBEAT_SECONDS=1)
        job = raw_job(store)
        store.claim_next("w")
        for _ in range(5):
            self.clock.advance(8)
            self.assertEqual(store.heartbeat(job.id, "w"), (True, False))
            self.assertEqual(store.reap_expired(), [])

    # ---- cancel / dlq ----------------------------------------------
    def test_cancel_waiting_and_running(self):
        _, store = self.stack()
        a, b = raw_job(store), raw_job(store)
        job, pending = store.request_cancel(a.id, "u1")
        self.assertEqual((job.state, pending), (S.CANCELLED, False))
        claimed = store.claim_next("w")
        self.assertEqual(claimed.id, b.id)
        job, pending = store.request_cancel(b.id, "u1")
        self.assertEqual((job.state, pending), (S.PROCESSING, True))
        self.assertEqual(store.complete(b.id, "w", "/r", {}), S.CANCELLED)
        self.assertIsNone(store.request_cancel(a.id, "not-the-owner")[0])

    def test_requeue_dead_letter(self):
        _, store = self.stack(VQ_MAX_ATTEMPTS=1)
        job = raw_job(store)
        store.claim_next("w")
        store.fail_attempt(job.id, "w", "NOTE_GENERATION", "x", retryable=True, outage=False)
        self.assertIsNone(store.requeue_dead_letter(job.id, "someone-else"))
        revived = store.requeue_dead_letter(job.id, "u1")
        self.assertEqual((revived.state, revived.attempts), (S.QUEUED, 0))

    # ---- circuit breaker --------------------------------------------
    def test_breaker_opens_probes_and_closes(self):
        _, store = self.stack(VQ_BREAKER_FAILURE_THRESHOLD=2, VQ_BREAKER_COOLDOWN_SECONDS=30)
        self.assertEqual(store.breaker_acquire(), (True, False))
        self.assertFalse(store.breaker_outage("e1"))
        self.assertTrue(store.breaker_outage("e2"))  # threshold reached
        self.assertEqual(store.breaker_acquire(), (False, False))
        self.clock.advance(31)
        self.assertEqual(store.breaker_acquire(), (True, True))   # exactly one probe...
        self.assertEqual(store.breaker_acquire(), (False, False))  # ...everyone else keeps waiting
        store.breaker_success()
        self.assertEqual(store.breaker_acquire(), (True, False))

    def test_failed_probe_reopens_with_longer_cooldown(self):
        _, store = self.stack(VQ_BREAKER_FAILURE_THRESHOLD=1, VQ_BREAKER_COOLDOWN_SECONDS=10, VQ_BREAKER_MAX_COOLDOWN_SECONDS=1000)
        store.breaker_outage("e")
        first = store.breaker_state()["open_until"] - self.clock()
        self.clock.advance(11)
        store.breaker_acquire()
        store.breaker_outage("still down")
        second = store.breaker_state()["open_until"] - self.clock()
        self.assertGreater(second, first)

    # ---- stats -------------------------------------------------------
    def test_stats_shape(self):
        _, store = self.stack()
        raw_job(store)
        s = store.stats()
        self.assertEqual(s["queue_depth"], 1)
        self.assertEqual(s["tasks_by_state"][S.QUEUED], 1)
        self.assertEqual(s["circuit_breaker"]["state"], "closed")


if __name__ == "__main__":
    unittest.main()
