"""Terminal task updates use the same DDS contract as running updates."""
import importlib
import unittest
import time
from datetime import timedelta
from unittest.mock import patch

from adapters.dds.topic_codec import decode_topic_payload
from config.settings import settings
from domain.dds_contract import ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC, TASK_UPDATE_TOPIC
from domain.models import CreateTaskRequest, OwnShipState, TargetState
from services.collaboration_service import collaboration_service
from services.task_service import task_service
from services.completion_report_repeater import completion_report_repeater
from store.collaboration_store import collaboration_store
from store.situation_store import situation_store
from store.task_store import task_store
from utils.time_utils import utc_now

task_module = importlib.import_module("services.task_service")
collaboration_module = importlib.import_module("services.collaboration_service")


class TaskCompletionReportingTestCase(unittest.TestCase):
    def setUp(self):
        completion_report_repeater.stop()
        self.interval_patch = patch.object(completion_report_repeater, "interval_sec", 0.02)
        self.interval_patch.start()
        completion_report_repeater.start()
        self.saved_settings = settings.model_copy(deep=True)
        for name in ("planning", "autonomy", "optronic", "media", "sonar"):
            getattr(settings.external_services, name).mode = "mock"
        task_store.reset()
        situation_store.reset()
        collaboration_store.reset()
        now = utc_now()
        situation_store.update_ownship(OwnShipState(
            platform_id=1001, longitude=121.5, latitude=31.22,
            heading_deg=0, speed_mps=0, timestamp=now,
        ))
        situation_store.update_targets([TargetState(
            target_batch_no=301, target_id="target-301", target_position_attr=3,
            target_longitude=121.5, target_latitude=31.23,
            target_absolute_heading_deg=0, target_absolute_speed_mps=0,
            timestamp=now, active=True,
        )])

    def tearDown(self):
        completion_report_repeater.stop()
        self.interval_patch.stop()
        for name in type(settings).model_fields:
            setattr(settings, name, getattr(self.saved_settings, name))
        task_store.reset()
        situation_store.reset()
        collaboration_store.reset()

    def create(self, task_id="terminal-report", optical=False):
        return task_service.create_task(CreateTaskRequest(
            task_id=task_id, task_type="escort", target_info={"target_batch_no": 301},
            end_condition={"duration_sec": 60, "out_of_region_finish": False},
            stream_media_param={"photo_enabled": False, "video_enabled": False},
            linkage_param={"enable_optical": optical, "enable_evidence": optical},
        ))

    def advance(self, task, seconds):
        with patch.object(task_module, "utc_now", return_value=task.start_time + timedelta(seconds=seconds)):
            task_service.tick_task(task.task_id)

    def updates(self, task_id):
        return [item for item in collaboration_store.get_dds_publish_logs()
                if item["topic"] == TASK_UPDATE_TOPIC and item["payload"]["task_id"] == task_id]

    def assert_terminal(self, task_id, status=3, reason=2):
        messages = [item for item in self.updates(task_id) if item["payload"]["task_status"] == status]
        if status == 3:
            self.assertGreaterEqual(len(messages), 1)
            self.assertLessEqual(len(messages), 5)
        else:
            self.assertEqual(len(messages), 1)
        payload = messages[0]["payload"]
        self.assertEqual(payload["execution_phase"], 8)
        self.assertEqual(payload["finish_reason"], reason)
        self.assertEqual(payload["update_type"], 1)
        decoded = decode_topic_payload(TASK_UPDATE_TOPIC, bytes.fromhex(messages[0]["raw_hex"]))
        self.assertEqual(decoded["task_status"], status)
        self.assertEqual(decoded["finish_reason"], reason)
        return messages[0]

    def wait_for_five(self, task_id):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            completed = [x for x in self.updates(task_id) if x["payload"]["task_status"] == 3]
            if len(completed) >= 5:
                self.assertEqual(len(completed), 5)
                self.assertTrue(all(x["payload"] == completed[0]["payload"] for x in completed))
                return
            time.sleep(.01)
        self.fail("Did not receive five completed reports")

    def test_timeout_reports_completed_five_times_without_optical(self):
        task = self.create()
        self.advance(task, 59)
        self.assertEqual(task_store.get_task(task.task_id).status, "running")
        self.assertFalse(any(x["payload"]["task_status"] == 3 for x in self.updates(task.task_id)))
        self.advance(task, 61)
        self.assertEqual(task_service.get_status(task.task_id).task_status, "completed")
        self.assert_terminal(task.task_id)
        self.wait_for_five(task.task_id)
        count = len(collaboration_store.get_dds_publish_logs())
        self.advance(task, 120)
        self.assertEqual(len(collaboration_store.get_dds_publish_logs()), count)

    def test_timeout_reports_completed_and_preserves_optical_close(self):
        task = self.create(optical=True)
        self.advance(task, 61)
        completed = self.assert_terminal(task.task_id)
        logs = collaboration_store.get_dds_publish_logs()
        close = [item for item in logs if item["topic"] == ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC
                 and item["payload"]["task_status"] == 2]
        self.assertEqual(len(close), 1)
        self.assertEqual(close[0]["payload"]["target_batch_no"], 301)
        self.assertLess(logs.index(completed), logs.index(close[0]))
        self.wait_for_five(task.task_id)
        self.assertEqual(len([item for item in logs if item["topic"] == ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC
                             and item["payload"]["task_status"] == 2]), 1)

    def test_waiting_for_target_also_reports_timeout(self):
        situation_store.reset()
        task = self.create()
        self.assertEqual(task.status, "waiting_target")
        self.advance(task, 61)
        self.assert_terminal(task.task_id)
        self.wait_for_five(task.task_id)

    def test_manual_termination_reports_terminated_not_completed(self):
        task = self.create()
        task_service.terminate_task(task.task_id, "test manual end")
        self.assert_terminal(task.task_id, status=4, reason=1)
        self.assertFalse(any(x["payload"]["task_status"] == 3 for x in self.updates(task.task_id)))

    def test_replacement_reports_old_task_termination(self):
        task = self.create("old-task")
        self.create("new-task")
        self.assert_terminal(task.task_id, status=4, reason=1)

    def test_repeated_finish_does_not_duplicate_terminal_update(self):
        task = self.create()
        self.advance(task, 61)
        collaboration_service.on_task_finished(task)
        collaboration_service.on_task_finished(task)
        self.assert_terminal(task.task_id)
        self.wait_for_five(task.task_id)

    def test_completed_report_precedes_recorder_cleanup(self):
        task = self.create()
        def cleanup(task_id):
            self.assert_terminal(task_id)
        with patch.object(collaboration_module.dual_video_recorder, "stop_task", side_effect=cleanup):
            self.advance(task, 61)

    def test_new_task_does_not_cancel_old_completed_report_batch(self):
        old = self.create("completed-old")
        self.advance(old, 61)
        self.create("running-new")
        old.current_target_batch_no = 999
        self.wait_for_five(old.task_id)
        completed = [x["payload"] for x in self.updates(old.task_id) if x["payload"]["task_status"] == 3]
        self.assertTrue(all(x["current_target_batch_no"] == 301 for x in completed))
        self.assertEqual(task_store.get_task("running-new").status, "running")

    def test_completion_retries_publish_without_further_task_ticks(self):
        task = self.create()
        self.advance(task, 61)
        # No scheduler tick or visual_all movement is needed after completion.
        self.wait_for_five(task.task_id)

    def test_all_collaboration_dds_publications_use_one_sdk_lock(self):
        from threading import Lock, Thread
        lock = Lock()
        active = 0
        peak = 0
        def publish(**kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(.01)
            with lock:
                active -= 1
        with patch.object(collaboration_module.dds_adapter, "publish", side_effect=publish):
            threads = [Thread(target=collaboration_service._publish_dds,
                              args=(TASK_UPDATE_TOPIC, {"task_id": str(i)})) for i in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
        self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
