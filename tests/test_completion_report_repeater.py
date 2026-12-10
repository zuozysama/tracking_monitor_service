"""Bounded delivery attempts, immutable snapshots and independent scheduling."""
import threading
import time
import unittest

from services.completion_report_repeater import CompletionReportRepeater


class CompletionReportRepeaterTestCase(unittest.TestCase):
    def setUp(self):
        self.repeater = CompletionReportRepeater(interval_sec=.03)

    def tearDown(self):
        self.repeater.stop()

    def wait(self, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail("Timed out waiting for bounded report attempts")

    def test_five_attempts_with_spacing_and_frozen_payload(self):
        calls = []
        payload = {"task_id": "a", "task_status": 3, "nested": {"value": 301}}
        def publish(topic, body):
            calls.append((time.monotonic(), body["nested"]["value"]))
            body["nested"]["value"] = 999
        self.repeater.submit(("a", 1), "topic", payload, publish)
        self.assertEqual(len(calls), 1)
        payload["nested"]["value"] = 777
        self.wait(lambda: len(calls) == 5)
        time.sleep(.05)
        self.assertEqual(len(calls), 5)
        self.assertEqual([x[1] for x in calls], [301] * 5)
        self.assertTrue(all(b[0] - a[0] >= .025 for a,b in zip(calls,calls[1:])))

    def test_duplicate_submit_cannot_start_another_batch(self):
        calls = []
        publish = lambda topic, body: calls.append(body)
        args = (("a", 1), "topic", {"task_status": 3}, publish)
        self.assertTrue(self.repeater.submit(*args))
        self.assertFalse(self.repeater.submit(*args))
        self.wait(lambda: len(calls) == 5)
        self.assertFalse(self.repeater.submit(*args))
        time.sleep(.05)
        self.assertEqual(len(calls), 5)

    def test_exceptions_are_bounded_attempts_not_receiver_acknowledgements(self):
        calls = []
        def publish(topic, body):
            calls.append(body)
            raise RuntimeError("DDS unavailable")
        self.repeater.submit(("a", 1), "topic", {"task_status": 3}, publish)
        self.wait(lambda: len(calls) == 5)
        time.sleep(.05)
        self.assertEqual(len(calls), 5)

    def test_new_execution_cancels_obsolete_same_id_but_gets_own_batch(self):
        generation = [1]
        calls = []
        publish = lambda topic, body: calls.append(body["generation"])
        self.repeater.submit(("a", 1), "topic", {"generation": 1}, publish, lambda: generation[0] == 1)
        generation[0] = 2
        self.repeater.submit(("a", 2), "topic", {"generation": 2}, publish, lambda: generation[0] == 2)
        self.wait(lambda: calls.count(2) == 5)
        self.assertEqual(calls.count(1), 1)

    def test_different_tasks_keep_independent_batches(self):
        calls = []
        publish = lambda topic, body: calls.append(body["task_id"])
        for tid in ("a", "b"):
            self.repeater.submit((tid, 1), "topic", {"task_id": tid}, publish)
        self.wait(lambda: len(calls) == 10)
        self.assertEqual(calls.count("a"), 5)
        self.assertEqual(calls.count("b"), 5)

    def test_stop_cancels_pending_and_start_reopens_lifecycle(self):
        calls = []
        publish = lambda topic, body: calls.append(body)
        args = (("a", 1), "topic", {}, publish)
        self.repeater.submit(*args)
        self.repeater.stop()
        time.sleep(.05)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.repeater.submit(*args))
        self.repeater.start()
        self.assertTrue(self.repeater.submit(*args))
        self.wait(lambda: len(calls) == 6)

    def test_concurrent_finish_submissions_still_only_send_five(self):
        calls = []
        publish = lambda topic, body: calls.append(body)
        def submit():
            self.repeater.submit(("a", 1), "topic", {}, publish)
        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.wait(lambda: len(calls) == 5)
        time.sleep(.05)
        self.assertEqual(len(calls), 5)

    def test_inflight_first_attempt_cannot_requeue_into_restarted_lifecycle(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []
        def old_publish(topic, body):
            calls.append("old")
            entered.set()
            release.wait(2)
        thread = threading.Thread(target=self.repeater.submit,
            args=(("a", 1), "topic", {}, old_publish))
        thread.start()
        self.assertTrue(entered.wait(1))
        self.repeater.stop()
        self.repeater.start()
        release.set()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.repeater.submit(("a", 1), "topic", {}, lambda topic,body: calls.append("new"))
        self.wait(lambda: calls.count("new") == 5)
        time.sleep(.05)
        self.assertEqual(calls.count("old"), 1)
