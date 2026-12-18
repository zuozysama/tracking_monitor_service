import unittest
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.task_api import router as task_router
from config.settings import settings
from domain.enums import FinishReason, TaskStatus, TaskType
from domain.models import (
    CreateTaskRequest,
    EndCondition,
    GeoPoint,
    OwnShipState,
    PatrolPlanOutput,
    PatrolWaypoint,
    TargetInfo,
    TaskArea,
    TaskContext,
    TrackingPlanOutput,
)
from services.collaboration_service import collaboration_service
from services.task_service import task_service
from store.collaboration_store import collaboration_store
from store.situation_store import situation_store
from store.task_store import task_store
from utils.time_utils import utc_now


def _base_task(task_id: str, task_type: TaskType) -> TaskContext:
    now = utc_now()
    return TaskContext(
        task_id=task_id,
        task_type=task_type,
        end_condition=EndCondition(),
        status=TaskStatus.RUNNING,
        create_time=now,
        start_time=now,
        update_time=now,
        execution_phase="planning",
    )


class AutonomyDispatchPolicyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        task_store.reset()

    def test_escort_prelock_patrol_dispatches_only_once(self):
        task = _base_task("escort-prelock-001", TaskType.ESCORT)
        task.status = TaskStatus.WAITING_TARGET
        task.patrol_plan_output = PatrolPlanOutput(
            task_id=task.task_id,
            waypoints=[
                PatrolWaypoint(longitude=121.50, latitude=31.22, expected_speed=6.0),
            ],
            update_time=utc_now(),
        )
        task_store.create_task(task)

        with patch(
            "services.collaboration_service.autonomy_client.post_patrol_plan",
            return_value={"accepted": True},
        ) as mock_post:
            collaboration_service.dispatch_autonomy_if_changed(task)

            # Force payload changes that used to trigger repeated patrol-mode dispatch.
            task.patrol_plan_output.waypoints[0].longitude = 121.55
            task.patrol_plan_output.update_time = utc_now()
            collaboration_service.dispatch_autonomy_if_changed(task)

            task.patrol_plan_output.waypoints[0].latitude = 31.25
            task.patrol_plan_output.update_time = utc_now()
            collaboration_service.dispatch_autonomy_if_changed(task)

        latest = task_store.get_task(task.task_id)
        self.assertEqual(mock_post.call_count, 1)
        self.assertTrue(latest.autonomy_patrol_dispatched_once)

    def test_underwater_search_prelock_patrol_dispatches_only_once(self):
        task = _base_task("underwater-prelock-001", TaskType.UNDERWATER_SEARCH)
        task.status = TaskStatus.WAITING_TARGET
        task.patrol_plan_output = PatrolPlanOutput(
            task_id=task.task_id,
            waypoints=[
                PatrolWaypoint(longitude=121.40, latitude=31.10, expected_speed=5.0),
            ],
            update_time=utc_now(),
        )
        task_store.create_task(task)

        with patch(
            "services.collaboration_service.autonomy_client.post_patrol_plan",
            return_value={"accepted": True},
        ) as mock_post:
            collaboration_service.dispatch_autonomy_if_changed(task)
            task.patrol_plan_output.waypoints[0].longitude = 121.45
            task.patrol_plan_output.update_time = utc_now()
            collaboration_service.dispatch_autonomy_if_changed(task)

        latest = task_store.get_task(task.task_id)
        self.assertEqual(mock_post.call_count, 1)
        self.assertTrue(latest.autonomy_patrol_dispatched_once)

    def test_autonomy_task_id_keeps_string_form(self):
        task = _base_task("00123", TaskType.PATROL)
        task.patrol_plan_output = PatrolPlanOutput(
            task_id=task.task_id,
            waypoints=[
                PatrolWaypoint(longitude=121.50, latitude=31.22, expected_speed=5.0),
            ],
            update_time=utc_now(),
        )
        task_store.create_task(task)

        with patch(
            "services.collaboration_service.autonomy_client.post_patrol_plan",
            return_value={"accepted": True},
        ) as mock_post:
            collaboration_service.dispatch_autonomy_if_changed(task)

        payload = mock_post.call_args[0][0]
        self.assertIsInstance(payload.task_id, str)
        self.assertEqual(payload.task_id, "00123")

    def test_autonomy_dispatch_failure_uses_backoff_retry(self):
        task = _base_task("escort-track-001", TaskType.ESCORT)
        task.tracking_plan_output = TrackingPlanOutput(
            task_id=task.task_id,
            target_id="target-1",
            target_batch_no=1,
            rel_range_m=800.0,
            relative_bearing_deg=35.0,
            expected_speed=6.0,
            update_time=utc_now(),
        )
        task_store.create_task(task)

        with patch(
            "services.collaboration_service.autonomy_client.post_tracking_plan",
            return_value={"accepted": False},
        ) as mock_post:
            collaboration_service.dispatch_autonomy_if_changed(task)
            self.assertEqual(mock_post.call_count, 1)

            first_retry_deadline = task.autonomy_retry_next_time
            self.assertIsNotNone(first_retry_deadline)
            self.assertEqual(task.autonomy_retry_attempts, 1)

            # Immediate retry should be throttled by backoff window.
            collaboration_service.dispatch_autonomy_if_changed(task)
            self.assertEqual(mock_post.call_count, 1)

            # Advance retry window and verify next retry can happen.
            task.autonomy_retry_next_time = utc_now() - timedelta(seconds=1)
            task_store.update_task(task)
            collaboration_service.dispatch_autonomy_if_changed(task)
            self.assertEqual(mock_post.call_count, 2)
            self.assertEqual(task.autonomy_retry_attempts, 2)
            self.assertEqual(
                (task.autonomy_retry_next_time - utc_now()) > timedelta(seconds=0),
                True,
            )

            # Keep failing until max attempts reached; then no more retries should be sent.
            for _ in range(3):
                task.autonomy_retry_next_time = utc_now() - timedelta(seconds=1)
                task_store.update_task(task)
                collaboration_service.dispatch_autonomy_if_changed(task)
            self.assertEqual(mock_post.call_count, 5)
            self.assertEqual(task.autonomy_retry_attempts, 5)

            task.autonomy_retry_next_time = utc_now() - timedelta(seconds=1)
            task_store.update_task(task)
            collaboration_service.dispatch_autonomy_if_changed(task)
            self.assertEqual(mock_post.call_count, 5)



class AutonomyStopTestCase(unittest.TestCase):
    def setUp(self) -> None:
        for store in (task_store, situation_store, collaboration_store):
            store.reset()
            self.addCleanup(store.reset)
        self.autonomy = settings.external_services.autonomy
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(self.autonomy, "mode", "mock"))
        patches.enter_context(patch.object(collaboration_service, "on_task_finished"))
        self.refresh = patches.enter_context(patch.object(task_service, "_refresh_task_result"))

    def _set_ownship(self, longitude=121.5, heading=123.456, *, age_sec=0, available=True):
        situation_store.update_ownship(OwnShipState(
            platform_id=1001,
            longitude=longitude,
            latitude=31.22,
            heading_deg=heading,
            heading_available=available,
            speed_mps=4,
            timestamp=utc_now() - timedelta(seconds=age_sec),
        ))

    def _expired_task(self, task_id="00123"):
        task = _base_task(task_id, TaskType.ESCORT)
        task.end_condition.duration_sec = 1
        task.start_time -= timedelta(seconds=2)
        task_store.create_task(task)
        return task

    def test_timeout_dispatches_zero_speed_once_before_any_route_update(self):
        self._set_ownship()
        task = self._expired_task()
        task_service.tick_task(task.task_id)
        task_service.tick_task(task.task_id)

        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(task.finish_reason, FinishReason.TIMEOUT)
        self.refresh.assert_not_called()
        self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [{
            "task_id": "00123",
            "task_status": 1,
            "task_mode": 7,
            "params": {"heading": 123.46, "speed": 0},
        }])

    def test_out_of_region_dispatches_only_after_ownship_enters_and_leaves(self):
        task = _base_task("region-001", TaskType.ESCORT)
        task.task_area = TaskArea(
            area_type="circle",
            center=GeoPoint(longitude=121.5, latitude=31.22),
            radius_m=500,
        )
        task_store.create_task(task)
        self._set_ownship(longitude=121.52)
        task_service.tick_task(task.task_id)
        self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [])

        self._set_ownship()
        task_service.tick_task(task.task_id)
        self.assertTrue(task.has_entered_task_area)
        self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [])

        self._set_ownship(longitude=121.52, heading=47.896)
        task.end_condition.out_of_region_finish = False
        task_service.tick_task(task.task_id)
        self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [])

        task.end_condition.out_of_region_finish = True
        task_service.tick_task(task.task_id)
        task_service.tick_task(task.task_id)
        self.assertEqual(task.finish_reason, FinishReason.OUT_OF_REGION)
        self.assertEqual(len(collaboration_store.get_autonomy_tracking_logs()), 1)
        self.assertEqual(
            collaboration_store.get_autonomy_tracking_logs()[0]["params"],
            {"heading": 47.90, "speed": 0},
        )

    def test_replacement_does_not_dispatch_zero_speed(self):
        self._set_ownship()
        replaced = self._expired_task()
        active = task_service.create_task(CreateTaskRequest(
            task_id="follow-up",
            task_type=TaskType.ESCORT,
            target_info=TargetInfo(target_batch_no=1),
        ))
        task_service.tick_task(replaced.task_id)
        self.assertEqual(replaced.status, TaskStatus.TERMINATED)
        self.assertEqual(active.status, TaskStatus.RUNNING)
        self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [])

    def test_manual_termination_api_dispatches_zero_speed_once(self):
        self._set_ownship()
        task = _base_task("manual-stop", TaskType.ESCORT)
        task_store.create_task(task)
        app = FastAPI()
        app.include_router(task_router, prefix="/api/v1")

        with (
            TestClient(app) as client,
            patch.object(self.autonomy, "mode", "http"),
            patch.object(self.autonomy, "base_url", "http://autonomy.invalid"),
            patch("clients.autonomy_client.requests.post") as post,
        ):
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"code": 200}
            response = client.post("/api/v1/tasks/terminate", json={"task_id": task.task_id})
            retry = client.post("/api/v1/tasks/terminate", json={"task_id": task.task_id})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["finish_reason"], "manual_terminated")
        self.assertEqual(retry.status_code, 404)
        post.assert_called_once_with(
            "http://autonomy.invalid/api/v1/set_plan",
            json={
                "task_id": task.task_id,
                "task_status": 1,
                "task_mode": 7,
                "params": {"heading": 123.46, "speed": 0},
            },
            timeout=self.autonomy.timeout_sec,
        )

    def test_manual_termination_with_stale_heading_finishes_without_stop(self):
        self._set_ownship(age_sec=30)
        task = _base_task("stale-heading", TaskType.ESCORT)
        task_store.create_task(task)

        task_service.terminate_current_task(task.task_id)

        self.assertEqual(task.status, TaskStatus.TERMINATED)
        self.assertEqual(task.finish_reason, FinishReason.MANUAL_TERMINATED)
        self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [])

    def test_missing_or_stale_heading_keeps_task_completed_without_dispatch(self):
        for source in ("missing_nav", "missing_heading", "stale"):
            with self.subTest(source=source):
                if source != "missing_nav":
                    self._set_ownship(age_sec=30 if source == "stale" else 0,
                                      available=source != "missing_heading")
                task = self._expired_task(source)
                task_service.tick_task(task.task_id)
                self.assertEqual(task.status, TaskStatus.COMPLETED)
                self.assertEqual(collaboration_store.get_autonomy_tracking_logs(), [])

    def test_autonomy_rejection_is_logged_without_resending_on_next_tick(self):
        self._set_ownship(heading=359.999)
        task = self._expired_task()
        with (
            patch.object(self.autonomy, "mode", "http"),
            patch.object(self.autonomy, "base_url", "http://autonomy.invalid"),
            patch("clients.autonomy_client.requests.post") as post,
        ):
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"code": 400, "message": "rejected"}
            task_service.tick_task(task.task_id)
            task_service.tick_task(task.task_id)

        post.assert_called_once_with(
            "http://autonomy.invalid/api/v1/set_plan",
            json={
                "task_id": task.task_id,
                "task_status": 1,
                "task_mode": 7,
                "params": {"heading": 0.0, "speed": 0},
            },
            timeout=self.autonomy.timeout_sec,
        )
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        log = collaboration_store.get_autonomy_http_dispatch_logs()[0]
        self.assertEqual(log["dispatch_kind"], "stop")
        self.assertEqual(log["payload_summary"]["speed"], 0)
        self.assertFalse(log["accepted"])


if __name__ == "__main__":
    unittest.main()
