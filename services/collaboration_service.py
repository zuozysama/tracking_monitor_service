import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import Optional, Union

from adapters.dds import get_dds_adapter
from algorithms.target_filter import target_priority_key
from clients.autonomy_client import autonomy_client
from clients.media_client import media_client
from clients.media_recording import DualVideoRecorder
from clients.media_routing import select_evidence_channel
from store.situation_store import situation_store
from clients.optical_linkage_client import optical_linkage_client
from clients.planning_client import planning_client
from clients.sonar_client import sonar_client
from domain.dds_contract import (
    ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC,
    FINISH_REASON_CODE_MAP,
    MANUAL_SELECTION_REQUEST_TOPIC,
    MANUAL_SWITCH_REQUEST_TOPIC,
    PHASE_CODE_MAP,
    PREPLAN_RESULT_TOPIC,
    RESULT_TYPE_CODE_MAP,
    STREAM_MEDIA_PARAM_TOPIC,
    TASK_STATUS_CODE_MAP,
    TASK_TYPE_CODE_MAP,
    TASK_UPDATE_TOPIC,
    UPDATE_TYPE_CODE_MAP,
)
from domain.enums import TaskStatus, FinishReason, TaskType
from domain.models import (
    AutonomyPatrolDispatch,
    AutonomyPatrolParams,
    AutonomyPatrolWaypoint,
    AutonomyTrackingDispatch,
    AutonomyTrackingParams,
    GeoPoint,
    ManualSelectionRequest,
    ManualSwitchRequest,
    OpticalLinkageCommand,
    OptronicStatus,
    OwnShipState,
    TargetInfo,
    TaskContext,
)
from store.collaboration_store import collaboration_store
from store.task_store import task_store
from utils.config_utils import (
    get_sonar_poll_interval_sec,
    get_tracking_arrival_stable_cycles,
    get_tracking_arrival_tolerance_m,
)
from utils.geo_utils import haversine_distance_m
from utils.terminal import (
    info, success, warning as log_warning, print_publish_dds, print_dispatch_to,
    print_dispatch_response, print_photo_request, print_photo_result, print_rule,
)
from utils.time_utils import utc_now
from services.completion_report_repeater import completion_report_repeater

dds_adapter = get_dds_adapter()
dual_video_recorder = DualVideoRecorder(media_client)
_dds_publish_lock = RLock()


def _seconds_since(last_time: Optional[datetime]) -> Optional[float]:
    if last_time is None:
        return None
    return (utc_now() - last_time).total_seconds()


def _heading_diff_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)

class CollaborationService:
    _AUTONOMY_RETRY_INTERVAL_SEC = 2
    _AUTONOMY_RETRY_MAX_ATTEMPTS = 5
    _AUTONOMY_STOP_MAX_HEADING_AGE_SEC = 5.0

    def __init__(self) -> None:
        self._progress_log_lock = RLock()
        self._last_progress_log: dict[str, float] = {}

    @staticmethod
    def _is_tracking_task_type(task_type: TaskType) -> bool:
        return task_type in {TaskType.ESCORT, TaskType.INTERCEPT, TaskType.EXPEL}

    @staticmethod
    def _stream_media_task_type_code(task_type: TaskType) -> int:
        if task_type == TaskType.PATROL:
            return 1
        if task_type in {TaskType.ESCORT, TaskType.INTERCEPT, TaskType.EXPEL}:
            return 2
        if task_type == TaskType.FIXED_TRACKING:
            return 3
        if task_type == TaskType.UNDERWATER_SEARCH:
            return 4
        if task_type == TaskType.PREPLAN:
            return 5
        return 0

    def _build_stream_media_payload(
        self,
        task: TaskContext,
        media,
        media_result: dict,
        media_event_type: int,
        media_type: int,
    ) -> dict:
        file_path = str(media_result.get("file_path") or "")
        file_name = ""
        file_format = ""
        file_size_kb = 0

        if file_path:
            file_obj = Path(file_path)
            file_name = file_obj.name
            file_format = file_obj.suffix.lstrip(".")
            try:
                if file_obj.exists() and file_obj.is_file():
                    file_size_kb = max(0, (file_obj.stat().st_size + 1023) // 1024)
            except Exception:
                file_size_kb = 0

        capture_time = utc_now()
        capture_time_sec = int(capture_time.timestamp())
        capture_time_msec = int(capture_time.microsecond / 1000)

        evidence_id = str(media_result.get("evidence_id") or "").strip()
        if not evidence_id:
            suffix = "photo" if media_type == 1 else "video"
            evidence_id = f"{task.task_id}-{suffix}-{capture_time_sec}{capture_time_msec:03d}"

        snapshot_url = str(media_result.get("snapshot_url") or "")
        if not snapshot_url and media_type == 1:
            snapshot_url = file_path

        return {
            "task_id": task.task_id,
            "task_type": self._stream_media_task_type_code(task.task_type),
            "media_event_type": media_event_type,
            "media_type": media_type,
            "media_status": 3 if media_result.get("success") else 4,
            "channel_id": str(media_result.get("channel_id") or ""),
            "stream_type": 1,
            "evidence_id": evidence_id,
            "file_name": file_name,
            "file_format": file_format,
            "file_size_kb": file_size_kb,
            "capture_time_sec": capture_time_sec,
            "capture_time_msec": capture_time_msec,
            "target_batch_no": task.current_target_batch_no or 0,
            "photo_interval_sec": int(media.photo_interval_sec or 0) if media_type == 1 else 0,
            "video_interval_sec": int(media.video_interval_sec or 0) if media_type == 2 else 0,
            "video_duration_sec": int(media.video_duration_sec or 0) if media_type == 2 else 0,
            "enable_evidence": 1 if (task.linkage_param and task.linkage_param.enable_evidence) else 0,
            "reserved0": 0,
            "media_access_path": file_path,
            "snapshot_url": snapshot_url,
        }

    def _publish_dds(self, topic: str, payload: dict) -> None:
        # Media callbacks and completion retries share one SDK publication path.
        with _dds_publish_lock:
            dds_adapter.publish(topic=topic, payload=payload)
        # Short topic label for terminal display
        _label_map = {
            TASK_UPDATE_TOPIC: "任务更新",
            PREPLAN_RESULT_TOPIC: "预规划结果",
            MANUAL_SELECTION_REQUEST_TOPIC: "人工选择",
            MANUAL_SWITCH_REQUEST_TOPIC: "人工切换",
            ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC: "光电链路",
            STREAM_MEDIA_PARAM_TOPIC: "媒体参数",
        }
        label = _label_map.get(topic, topic.split(".")[-1] if "." in topic else topic)
        print_publish_dds(label, payload)

    def _resolve_result_type(self, task: TaskContext) -> Optional[str]:
        if task.patrol_plan_output is not None:
            return "patrol"
        if task.tracking_plan_output is not None:
            return "tracking"
        if task.fixed_tracking_output is not None:
            return "fixed_tracking"
        if task.underwater_search_output is not None:
            return "underwater_search"
        if task.preplan_output is not None:
            return "preplan"
        return None

    def _publish_task_update_dds(self, task: TaskContext, update_type_key: str) -> None:
        if task.task_type == TaskType.PREPLAN:
            return

        result_type = self._resolve_result_type(task)
        payload = {
            "task_id": task.task_id,
            "task_type": TASK_TYPE_CODE_MAP.get(task.task_type, 0),
            "task_status": TASK_STATUS_CODE_MAP.get(task.status, 0),
            "execution_phase": PHASE_CODE_MAP.get(task.execution_phase, 0),
            "update_type": UPDATE_TYPE_CODE_MAP.get(update_type_key, 0),
            "result_type": RESULT_TYPE_CODE_MAP.get(result_type, 0),
            "current_target_batch_no": task.current_target_batch_no or 0,
            "finish_reason": FINISH_REASON_CODE_MAP.get(task.finish_reason, 0),
        }
        if task.tracking_plan_output is not None:
            payload["rel_range_m"] = task.tracking_plan_output.rel_range_m or 0
            payload["relative_bearing_deg"] = task.tracking_plan_output.relative_bearing_deg or 0
            payload["expected_speed"] = task.tracking_plan_output.expected_speed or 0
        if task.status == TaskStatus.COMPLETED:
            execution_time = task.start_time or task.create_time
            task_id = task.task_id
            key = (str(task_id), execution_time)

            def is_current_execution():
                current = task_store.get_task(task_id)
                return (current is not None and current.status == TaskStatus.COMPLETED
                        and (current.start_time or current.create_time) == execution_time)

            completion_report_repeater.submit(
                key, TASK_UPDATE_TOPIC, payload, self._publish_dds, is_current_execution,
            )
        else:
            self._publish_dds(TASK_UPDATE_TOPIC, payload)

    @staticmethod
    def _safe_float(value, default: float = 0.0) -> float:
        try:
            if value is None:
                return default
            return float(value)
        except Exception:
            return default

    def _candidate_rank_key(self, item: dict) -> tuple[int, float, float]:
        threat_level = int(self._safe_float(item.get("rank_threat_level", item.get("threat_level")), 0.0))
        value_score = self._safe_float(item.get("rank_value_score", item.get("value_score")), 0.0)
        target_length_m = self._safe_float(item.get("rank_target_length_m", item.get("target_length_m")), 0.0)
        return target_priority_key(threat_level, value_score, target_length_m)

    @staticmethod
    def _is_type_or_threat_only_manual_selection_mode(task: TaskContext) -> bool:
        info = task.target_info
        if info is None:
            return False
        if info.target_batch_no is not None:
            return False
        if info.target_name not in {None, ""}:
            return False
        if info.target_id not in {None, ""}:
            return False
        if info.target_type_code is None and info.threat_level is None:
            return False
        if (
            info.enemy_friend_attr is not None
            or info.target_position_attr is not None
            or info.target_length_m is not None
        ):
            return False
        return True

    @staticmethod
    def _manual_selection_non_rank_key(item: dict) -> tuple[float, str]:
        batch_no = item.get("target_batch_no")
        if batch_no is None:
            batch_key = float("inf")
        else:
            try:
                batch_key = float(int(batch_no))
            except Exception:
                batch_key = float("inf")
        target_id = str(item.get("target_id") or "")
        return batch_key, target_id

    def _build_manual_selection_candidates(self, task: TaskContext) -> list[TargetInfo]:
        candidates = task.candidate_targets or []
        top_candidates = candidates[:4]
        if self._is_type_or_threat_only_manual_selection_mode(task):
            info = task.target_info
            filtered = []
            for item in candidates:
                if info.target_type_code is not None and item.get("target_type_code") != info.target_type_code:
                    continue
                if info.threat_level is not None and item.get("threat_level") != info.threat_level:
                    continue
                filtered.append(item)
            filtered.sort(key=self._manual_selection_non_rank_key)
            top_candidates = filtered[:4]

        result: list[TargetInfo] = []
        for item in top_candidates:
            result.append(
                TargetInfo(
                    target_id=item.get("target_id"),
                    target_batch_no=item.get("target_batch_no"),
                    target_type_code=item.get("target_type_code"),
                    target_position_attr=item.get("target_position_attr"),
                    target_length_m=item.get("target_length_m"),
                    threat_level=item.get("threat_level"),
                    target_name=item.get("target_name") or item.get("target_id"),
                    enemy_friend_attr=item.get("enemy_friend_attr"),
                    military_civil_attr=item.get("military_civil_attr"),
                )
            )
        return result

    def _try_auto_request_manual_selection(self, task: TaskContext) -> None:
        if task.manual_selection_request_sent:
            return
        if not self._is_tracking_task_type(task.task_type):
            return
        if task.target_constraint is not None and (
            task.target_constraint.target_id or task.target_constraint.target_batch_no is not None
        ):
            return

        candidates = task.candidate_targets or []
        if len(candidates) <= 1:
            return

        payload = ManualSelectionRequest(
            task_id=task.task_id,
            request_type="manual_selection",
            timeout_sec=task.manual_selection_timeout_sec,
            candidate_targets=self._build_manual_selection_candidates(task),
        )
        collaboration_store.append_manual_selection_request(payload.model_dump(mode="json"))
        self._publish_dds(
            MANUAL_SELECTION_REQUEST_TOPIC,
            payload.model_dump(mode="json"),
        )

        now = utc_now()
        task.manual_selection_request_sent = True
        task.manual_selection_pending = True
        task.manual_selection_feedback_received = False
        task.manual_selection_selected_target_id = None
        task.manual_selection_requested_at = now
        task.manual_selection_deadline = now + timedelta(seconds=payload.timeout_sec)
        task.manual_selection_candidate_count = len(payload.candidate_targets)
        task.manual_selection_last_countdown_sec = None
        info("ManualSelection", f"task={task.task_id} request_sent", candidates=task.manual_selection_candidate_count, timeout_sec=payload.timeout_sec)
        task_store.update_task(task)

    def _update_manual_selection_timeout(self, task: TaskContext) -> None:
        if not task.manual_selection_pending:
            return
        if task.manual_selection_deadline is None:
            return
        now = utc_now()
        if now < task.manual_selection_deadline:
            remaining_sec = max(0, int((task.manual_selection_deadline - now).total_seconds()))
            if task.manual_selection_last_countdown_sec != remaining_sec:
                info("ManualSelection", f"task={task.task_id} countdown", remaining_sec=f"{remaining_sec}s")
                task.manual_selection_last_countdown_sec = remaining_sec
                task_store.update_task(task)
            return

        task.manual_selection_pending = False
        task.manual_selection_last_countdown_sec = None
        task.update_time = now
        log_warning("ManualSelection", f"task={task.task_id} timeout reached, keep highest-rank target")
        task_store.update_task(task)

    def _build_manual_switch_candidates(self, task: TaskContext) -> list[TargetInfo]:
        candidates = task.candidate_targets or []
        if not candidates or (task.current_target_batch_no is None and not task.current_target_id):
            return []

        current_key = None
        for item in candidates:
            item_batch_no = item.get("target_batch_no")
            if task.current_target_batch_no is not None and item_batch_no == task.current_target_batch_no:
                current_key = self._candidate_rank_key(item)
                break
            if task.current_target_batch_no is None and item.get("target_id") == task.current_target_id:
                current_key = self._candidate_rank_key(item)
                break
        if current_key is None:
            return []

        higher: list[TargetInfo] = []
        for item in candidates:
            item_batch_no = item.get("target_batch_no")
            target_id = item.get("target_id")
            if task.current_target_batch_no is not None and item_batch_no == task.current_target_batch_no:
                continue
            if task.current_target_batch_no is None and target_id == task.current_target_id:
                continue
            candidate_key = self._candidate_rank_key(item)
            if candidate_key >= current_key:
                continue
            higher.append(
                TargetInfo(
                    target_id=target_id or (f"target-{item_batch_no}" if item_batch_no is not None else None),
                    target_batch_no=item_batch_no,
                    target_type_code=item.get("target_type_code"),
                    target_position_attr=item.get("target_position_attr"),
                    target_length_m=item.get("target_length_m"),
                    threat_level=item.get("threat_level"),
                    target_name=item.get("target_name") or target_id,
                    enemy_friend_attr=item.get("enemy_friend_attr"),
                    military_civil_attr=item.get("military_civil_attr"),
                )
            )
            if len(higher) >= 2:
                break
        return higher

    def _try_auto_request_manual_switch(self, task: TaskContext) -> None:
        if task.manual_switch_request_sent:
            return
        if not self._is_tracking_task_type(task.task_type):
            return
        if task.current_target_batch_no is None and not task.current_target_id:
            return
        if task.target_constraint is None or (
            not task.target_constraint.target_id and task.target_constraint.target_batch_no is None
        ):
            # Switch scenario requires explicit designated target.
            return

        higher_candidates = self._build_manual_switch_candidates(task)
        if not higher_candidates:
            return
        current_target_id = task.current_target_id
        if current_target_id in {None, ""} and task.current_target_batch_no is not None:
            current_target_id = f"target-{task.current_target_batch_no}"
        if current_target_id in {None, ""}:
            return

        payload = ManualSwitchRequest(
            task_id=task.task_id,
            request_type="manual_switch",
            timeout_sec=task.manual_switch_timeout_sec,
            current_target_id=current_target_id,
            current_target_batch_no=task.current_target_batch_no,
            new_candidate_targets=higher_candidates,
        )
        collaboration_store.append_manual_switch_request(payload.model_dump(mode="json"))
        self._publish_dds(
            MANUAL_SWITCH_REQUEST_TOPIC,
            payload.model_dump(mode="json"),
        )

        now = utc_now()
        task.manual_switch_request_sent = True
        task.manual_switch_pending = True
        task.manual_switch_feedback_received = False
        task.manual_switch_selected_target_id = None
        task.manual_switch_requested_at = now
        task.manual_switch_deadline = now + timedelta(seconds=payload.timeout_sec)
        task.manual_switch_candidate_count = len(payload.new_candidate_targets)
        task.manual_switch_last_countdown_sec = None
        info("ManualSwitch", f"task={task.task_id} request_sent", current=payload.current_target_id, candidates=task.manual_switch_candidate_count, timeout_sec=payload.timeout_sec)
        task_store.update_task(task)

    def _update_manual_switch_timeout(self, task: TaskContext) -> None:
        if not task.manual_switch_pending:
            return
        if task.manual_switch_deadline is None:
            return

        now = utc_now()
        if now < task.manual_switch_deadline:
            remaining_sec = max(0, int((task.manual_switch_deadline - now).total_seconds()))
            if task.manual_switch_last_countdown_sec != remaining_sec:
                info("ManualSwitch", f"task={task.task_id} countdown", remaining_sec=f"{remaining_sec}s")
                task.manual_switch_last_countdown_sec = remaining_sec
                task_store.update_task(task)
            return

        task.manual_switch_pending = False
        task.manual_switch_last_countdown_sec = None
        task.update_time = now
        log_warning("ManualSwitch", f"task={task.task_id} timeout reached, keep current target")
        task_store.update_task(task)

    def _build_plan_signature_payload(self, task: TaskContext) -> tuple[Optional[str], Optional[dict]]:
        if task.tracking_plan_output is not None:
            return (
                "tracking",
                {
                    "task_id": task.tracking_plan_output.task_id,
                    "target_id": task.tracking_plan_output.target_id,
                    "target_batch_no": task.tracking_plan_output.target_batch_no,
                    "rel_range_m": task.tracking_plan_output.rel_range_m,
                    "relative_bearing_deg": task.tracking_plan_output.relative_bearing_deg,
                    "expected_speed": task.tracking_plan_output.expected_speed,
                },
            )

        if task.patrol_plan_output is not None:
            return (
                "patrol",
                {
                    "task_id": task.patrol_plan_output.task_id,
                    "waypoints": [
                        {
                            "longitude": waypoint.longitude,
                            "latitude": waypoint.latitude,
                            "expected_speed": waypoint.expected_speed,
                        }
                        for waypoint in task.patrol_plan_output.waypoints
                    ],
                },
            )

        if task.underwater_search_output is not None:
            return (
                "underwater_search",
                {
                    "task_id": task.underwater_search_output.task_id,
                    "target_id": task.underwater_search_output.target_id,
                    "target_batch_no": task.underwater_search_output.target_batch_no,
                    "target_type_code": task.underwater_search_output.target_type_code,
                    "hit_longitude": task.underwater_search_output.hit_longitude,
                    "hit_latitude": task.underwater_search_output.hit_latitude,
                    "expected_speed": task.underwater_search_output.expected_speed,
                    "matched": task.underwater_search_output.matched,
                    "confidence": task.underwater_search_output.confidence,
                },
            )

        if task.fixed_tracking_output is not None:
            return (
                "fixed_tracking",
                {
                    "task_id": task.fixed_tracking_output.task_id,
                    "anchor_longitude": task.fixed_tracking_output.anchor_longitude,
                    "anchor_latitude": task.fixed_tracking_output.anchor_latitude,
                    "expected_speed": task.fixed_tracking_output.expected_speed,
                },
            )

        if task.preplan_output is not None:
            return (
                "preplan",
                {
                    "task_id": task.preplan_output.task_id,
                    "planned_route": [
                        {
                            "longitude": waypoint.longitude,
                            "latitude": waypoint.latitude,
                            "expected_speed": waypoint.expected_speed,
                        }
                        for waypoint in task.preplan_output.planned_route
                    ],
                    "feasible": task.preplan_output.feasible,
                    "reason": task.preplan_output.reason,
                },
            )

        return None, None

    def _build_autonomy_signature_payload(self, payload_obj) -> Optional[dict]:
        if isinstance(payload_obj, AutonomyPatrolDispatch):
            payload = payload_obj.model_dump(mode="json")
            # end_time is an execution horizon and may drift across planning ticks.
            # Do not use it as a dedupe key to avoid redundant redispatch.
            params = payload.get("params")
            if isinstance(params, dict):
                params.pop("end_time", None)
            return payload

        if isinstance(payload_obj, AutonomyTrackingDispatch):
            return payload_obj.model_dump(mode="json")

        return None

    @staticmethod
    def _is_autonomy_dispatch_success(result: Optional[dict]) -> bool:
        if not isinstance(result, dict):
            return False
        if isinstance(result.get("accepted"), bool):
            return bool(result.get("accepted"))
        data = result.get("data")
        if isinstance(data, dict) and isinstance(data.get("accepted"), bool):
            return bool(data.get("accepted"))
        accepted = result.get("accepted")
        if isinstance(accepted, int):
            return accepted == 1
        return False

    @staticmethod
    def _resolve_exp_speed(task: TaskContext, fallback_speed: Optional[float] = None) -> float:
        if task.expected_speed is not None:
            return float(task.expected_speed)
        if fallback_speed is not None:
            return float(fallback_speed)
        return 0.0

    @staticmethod
    def _resolve_patrol_end_time(task: TaskContext, fallback_time: datetime) -> datetime:
        if task.end_time is not None:
            return task.end_time
        duration_sec = task.end_condition.duration_sec if task.end_condition is not None else None
        if duration_sec is not None and task.start_time is not None:
            return task.start_time + timedelta(seconds=duration_sec)
        return fallback_time

    def report_stage_if_changed(self, task: TaskContext) -> None:
        stage = task.execution_phase
        if stage == task.last_reported_stage:
            return

        planning_client.report_stage(task.task_id, stage)
        self._publish_task_update_dds(task, update_type_key="phase_only")
        task.last_reported_stage = stage
        task_store.update_task(task)

    def report_plan_if_changed(self, task: TaskContext) -> None:
        plan_type, signature_payload = self._build_plan_signature_payload(task)
        payload = None

        if plan_type == "tracking":
            payload = task.tracking_plan_output.model_dump(mode="json")
        elif plan_type == "patrol":
            payload = task.patrol_plan_output.model_dump(mode="json")
        elif plan_type == "underwater_search":
            payload = task.underwater_search_output.model_dump(mode="json")
        elif plan_type == "fixed_tracking":
            payload = task.fixed_tracking_output.model_dump(mode="json")
        elif plan_type == "preplan":
            payload = task.preplan_output.model_dump(mode="json")

        if plan_type is None or payload is None or signature_payload is None:
            return

        signature = json.dumps(
            {
                "plan_type": plan_type,
                "payload": signature_payload,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )

        if signature == task.last_reported_plan_signature:
            return

        planning_client.report_plan(task.task_id, plan_type, payload)
        self._publish_task_update_dds(task, update_type_key="result_only")
        if plan_type == "preplan":
            self._publish_dds(
                PREPLAN_RESULT_TOPIC,
                {
                    "task_id": task.task_id,
                    "task_type": TASK_TYPE_CODE_MAP.get(TaskType.PREPLAN, 7),
                    "waypoint_count": len(task.preplan_output.planned_route) if task.preplan_output else 0,
                    "planned_route": payload.get("planned_route", []),
                },
            )
        task.last_reported_plan_signature = signature
        task_store.update_task(task)

    def dispatch_autonomy_if_changed(self, task: TaskContext) -> None:
        payload_obj = None

        if task.patrol_plan_output is not None:
            exp_speed = self._resolve_exp_speed(task)
            waypoints = [
                AutonomyPatrolWaypoint(
                    longitude=waypoint.longitude,
                    latitude=waypoint.latitude,
                    speed=exp_speed,
                )
                for waypoint in task.patrol_plan_output.waypoints
            ]
            payload_obj = AutonomyPatrolDispatch(
                task_id=task.task_id,
                task_status=1,
                task_mode=1,
                patrol_pattern=task.patrol_pattern,
                params=AutonomyPatrolParams(
                    total_number_of_points=len(waypoints),
                    waypoints=waypoints,
                    max_speed=exp_speed,
                    end_time=self._resolve_patrol_end_time(task, task.patrol_plan_output.update_time),
                ),
            )

        elif task.tracking_plan_output is not None:
            exp_speed = self._resolve_exp_speed(task, task.tracking_plan_output.expected_speed)
            payload_obj = AutonomyTrackingDispatch(
                task_id=task.task_id,
                task_status=1,
                task_mode=3,
                params=AutonomyTrackingParams(
                    target_id=task.tracking_plan_output.target_id,
                    target_batch_no=task.tracking_plan_output.target_batch_no,
                    rel_range_m=task.tracking_plan_output.rel_range_m,
                    relative_bearing_deg=task.tracking_plan_output.relative_bearing_deg,
                    max_speed=exp_speed,
                ),
            )

        elif task.underwater_search_output is not None and task.recommended_point is not None:
            exp_speed = self._resolve_exp_speed(task, task.underwater_search_output.expected_speed)
            payload_obj = AutonomyTrackingDispatch(
                task_id=task.task_id,
                task_status=1,
                task_mode=3,
                params=AutonomyTrackingParams(
                    target_id=task.underwater_search_output.target_id,
                    target_batch_no=task.underwater_search_output.target_batch_no,
                    rel_range_m=task.recommended_point.rel_range_m,
                    relative_bearing_deg=task.recommended_point.rel_bearing_deg,
                    max_speed=exp_speed,
                ),
            )

        elif task.fixed_tracking_output is not None:
            exp_speed = self._resolve_exp_speed(task, task.fixed_tracking_output.expected_speed)
            payload_obj = AutonomyTrackingDispatch(
                task_id=task.task_id,
                task_status=1,
                task_mode=3,
                params=AutonomyTrackingParams(
                    target_id=None,
                    target_batch_no=None,
                    rel_range_m=0.0,
                    relative_bearing_deg=0.0,
                    max_speed=exp_speed,
                ),
            )

        if payload_obj is None:
            return

        is_patrol_dispatch = isinstance(payload_obj, AutonomyPatrolDispatch)
        if is_patrol_dispatch and task.autonomy_patrol_dispatched_once:
            # Any patrol-mode dispatch (including pre-lock tracking tasks) should be one-shot per task.
            return

        signature_payload = self._build_autonomy_signature_payload(payload_obj)
        if signature_payload is None:
            return

        signature = json.dumps(
            signature_payload,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )

        if signature == task.last_autonomy_dispatch_signature:
            return

        now = utc_now()
        if (
            task.autonomy_retry_signature == signature
            and task.autonomy_retry_next_time is not None
            and now < task.autonomy_retry_next_time
        ):
            return
        if (
            task.autonomy_retry_signature == signature
            and task.autonomy_retry_attempts >= self._AUTONOMY_RETRY_MAX_ATTEMPTS
        ):
            return

        dispatch_result = (
            autonomy_client.post_patrol_plan(payload_obj)
            if isinstance(payload_obj, AutonomyPatrolDispatch)
            else autonomy_client.post_tracking_plan(payload_obj)
        )

        # Print the HTTP response status from autonomy module
        module_name = "自主模块(巡逻)" if isinstance(payload_obj, AutonomyPatrolDispatch) else "自主模块(跟踪)"
        print_dispatch_response(module_name, dispatch_result)

        if self._is_autonomy_dispatch_success(dispatch_result):
            # Print dispatch success summary
            if isinstance(payload_obj, AutonomyPatrolDispatch):
                wpt_count = len(payload_obj.params.waypoints) if payload_obj.params and hasattr(payload_obj.params, "waypoints") and payload_obj.params.waypoints else 0
                print_dispatch_to("自主模块(巡逻)", {
                    "task_id": payload_obj.task_id,
                    "waypoint_count": wpt_count,
                    "patrol_pattern": payload_obj.patrol_pattern or "-",
                    "expected_speed": payload_obj.params.max_speed if payload_obj.params else "?",
                })
            else:
                params = payload_obj.params if hasattr(payload_obj, "params") else None
                print_dispatch_to("自主模块(跟踪)", {
                    "task_id": payload_obj.task_id,
                    "target_batch_no": getattr(params, "target_batch_no", None) if params else None,
                    "rel_range_m": getattr(params, "rel_range_m", None) if params else None,
                    "relative_bearing_deg": getattr(params, "relative_bearing_deg", None) if params else None,
                    "expected_speed": getattr(params, "max_speed", None) if params else None,
                })

            task.last_autonomy_dispatch_signature = signature
            task.autonomy_retry_signature = None
            task.autonomy_retry_attempts = 0
            task.autonomy_retry_next_time = None
            if is_patrol_dispatch:
                task.autonomy_patrol_dispatched_once = True
            task_store.update_task(task)
            return

        if task.autonomy_retry_signature == signature:
            task.autonomy_retry_attempts += 1
        else:
            task.autonomy_retry_signature = signature
            task.autonomy_retry_attempts = 1

        task.autonomy_retry_next_time = now + timedelta(seconds=self._AUTONOMY_RETRY_INTERVAL_SEC)
        task_store.update_task(task)

    def _dispatch_optical_linkage_if_changed(self, task: TaskContext, task_status: int) -> None:
        target_batch_no = task.current_target_batch_no
        if not target_batch_no:
            return

        payload = OpticalLinkageCommand(
            task_status=task_status,
            target_batch_no=target_batch_no,
        )
        signature = json.dumps(
            payload.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        if signature == task.last_optical_dispatch_signature:
            return

        optical_linkage_client.post_command(task.task_id, payload)
        print_dispatch_to("光电模块", {
            "task_id": task.task_id,
            "task_status": task_status,
            "target_batch_no": target_batch_no,
        })
        self._publish_dds(
            ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC,
            payload.model_dump(mode="json"),
        )
        task.last_optical_dispatch_signature = signature
        task.optronic_status = OptronicStatus(
            is_power_on=(task_status == 1),
            last_horizontal_angle_deg=None,
            update_time=utc_now(),
        )
        task.optronic_open_confirmed = task_status == 1
        task_store.update_task(task)

    def _check_arrival(self, task: TaskContext, ownship: OwnShipState) -> bool:
        if task.recommended_point is None:
            task.arrival_stable_cycles = 0
            task_store.update_task(task)
            return False

        ownship_point = GeoPoint(
            longitude=ownship.longitude,
            latitude=ownship.latitude,
        )
        recommended_point = GeoPoint(
            longitude=task.recommended_point.longitude,
            latitude=task.recommended_point.latitude,
        )

        distance_m = haversine_distance_m(ownship_point, recommended_point)
        distance_ok = distance_m < get_tracking_arrival_tolerance_m()

        if distance_ok:
            task.arrival_stable_cycles += 1
        else:
            task.arrival_stable_cycles = 0

        task_store.update_task(task)
        return task.arrival_stable_cycles >= get_tracking_arrival_stable_cycles()

    def _select_evidence_channel(self, task: TaskContext, ownship=None):
        target = situation_store.get_target_by_batch_no(task.current_target_batch_no)
        return select_evidence_channel(ownship or situation_store.get_ownship(), target)

    def _trigger_media_if_needed(self, task: TaskContext, ownship=None) -> None:
        if not task.optronic_open_confirmed:
            return

        if task.stream_media_param is None:
            return

        media = task.stream_media_param
        channel_id = None
        if media_client.dual_stream_enabled():
            channel_id = self._select_evidence_channel(task, ownship)
            dual_video_recorder.reconcile(task.task_id, channel_id, task.current_target_batch_no or 0)
            if channel_id is None:
                return

        if media.photo_enabled:
            # Monotonic timestamps are process-local. Restored tasks only have UTC.
            last_start = task._last_photo_start_monotonic
            elapsed = _seconds_since(task.last_photo_time) if last_start is None else monotonic() - last_start
            if elapsed is None or elapsed >= media.photo_interval_sec:
                photo_task = task.model_copy(deep=True) if channel_id else task
                task._last_photo_start_monotonic = monotonic()
                task.last_photo_time = utc_now()
                task._media_photo_count += 1
                count = task._media_photo_count
                print_photo_request(task.task_id, count, media.photo_interval_sec, task.last_photo_time)
                photo_result = {}
                try:
                    if channel_id:
                        photo_result = media_client.capture_photo(task.task_id, channel_id=channel_id)
                    else:
                        photo_result = media_client.capture_photo(task.task_id)
                finally:
                    local_status = "未确认"
                    if channel_id is not None:
                        local_status = "成功" if photo_result.get("saved_local") else "失败"
                    print_photo_result(task.task_id, count, local_status)
                photo_payload = self._build_stream_media_payload(
                    task=photo_task,
                    media=media,
                    media_result=photo_result,
                    media_event_type=1,
                    media_type=1,
                )
                self._publish_dds(STREAM_MEDIA_PARAM_TOPIC, photo_payload)

        if media.video_enabled and channel_id:
            # The callback publishes using the task/target associated with this segment.
            snapshot = task.model_copy(deep=True)

            def publish_segment(result):
                payload = self._build_stream_media_payload(
                    snapshot, media, result, media_event_type=2, media_type=2,
                )
                self._publish_dds(STREAM_MEDIA_PARAM_TOPIC, payload)
                # Update only the original context; do not overwrite a replaced task.
                task.last_video_time = utc_now()

            dual_video_recorder.start_if_due(
                task.task_id, channel_id, task.current_target_batch_no or 0,
                media.video_duration_sec, media.video_interval_sec, task.last_video_time,
                publish_segment,
            )

        if media.video_enabled and not channel_id:
            elapsed = _seconds_since(task.last_video_time)
            if elapsed is None or elapsed >= media.video_interval_sec:
                video_result = media_client.record_video(task.task_id, media.video_duration_sec)
                task.last_video_time = utc_now()
                video_payload = self._build_stream_media_payload(
                    task=task,
                    media=media,
                    media_result=video_result,
                    media_event_type=2,
                    media_type=2,
                )
                self._publish_dds(STREAM_MEDIA_PARAM_TOPIC, video_payload)
                _video_count = getattr(task, "_media_video_count", 0) + 1
                task._media_video_count = _video_count
                if _video_count <= 2:
                    info("Media", f"task={task.task_id} 录像完成",
                         file=video_payload.get("file_name", "-"),
                         duration_sec=video_payload.get("video_duration_sec", 0))
                elif _video_count % 10 == 0:
                    info("Media", f"task={task.task_id} 录像第{_video_count}次",
                         interval="10s")

        task_store.update_task(task)

    def _log_tracking_progress(self, task: TaskContext, ownship: OwnShipState) -> None:
        with self._progress_log_lock:
            now = monotonic()
            last = self._last_progress_log.get(task.task_id)
            if last is not None and now - last < 5.0:
                return
            self._last_progress_log[task.task_id] = now

        # Display only. Never run the stateful arrival check just to print a distance.
        try:
            point = task.recommended_point
            distance = "N/A" if point is None else f"{haversine_distance_m(ownship, point):.2f}"
            enabled = task.linkage_param is not None and task.linkage_param.enable_optical
            info("TrackingProgress",
                 f"task_id={task.task_id} distance_to_tracking_point_m={distance} "
                 f"optical_enabled={enabled} optical_open_requested={task.optronic_open_confirmed}")
        except (OSError, ValueError):
            # Terminal or formatting failures must not interrupt media handling.
            return

    def handle_tracking_collaboration(self, task: TaskContext, ownship: OwnShipState) -> None:
        self._try_auto_request_manual_selection(task)
        self._update_manual_selection_timeout(task)
        self._try_auto_request_manual_switch(task)
        self._update_manual_switch_timeout(task)
        self.report_stage_if_changed(task)
        self.report_plan_if_changed(task)
        self.dispatch_autonomy_if_changed(task)

        # Close an existing segment when the target crosses a hemisphere,
        # even if the original arrival gate currently prevents starting another.
        if media_client.dual_stream_enabled():
            dual_video_recorder.reconcile(
                task.task_id, self._select_evidence_channel(task, ownship),
                task.current_target_batch_no or 0,
            )

        if task.status != TaskStatus.RUNNING:
            return

        if task.linkage_param is None or not task.linkage_param.enable_optical:
            self._log_tracking_progress(task, ownship)
            return

        arrived = self._check_arrival(task, ownship)
        if not arrived:
            self._log_tracking_progress(task, ownship)
            return

        self._dispatch_optical_linkage_if_changed(task, task_status=1)
        self._log_tracking_progress(task, ownship)
        self._trigger_media_if_needed(task, ownship)

    def handle_patrol_collaboration(self, task: TaskContext) -> None:
        self.report_stage_if_changed(task)
        self.report_plan_if_changed(task)
        self.dispatch_autonomy_if_changed(task)

    def handle_fixed_tracking_collaboration(self, task: TaskContext) -> None:
        self.report_stage_if_changed(task)
        self.dispatch_autonomy_if_changed(task)

    def handle_underwater_search_collaboration(self, task: TaskContext) -> None:
        self.report_stage_if_changed(task)
        self.dispatch_autonomy_if_changed(task)

        if task.status != TaskStatus.RUNNING:
            return

        if task.task_type != TaskType.UNDERWATER_SEARCH:
            return

        elapsed = _seconds_since(task.last_sonar_poll_time)
        if elapsed is not None and elapsed < get_sonar_poll_interval_sec():
            return

        sonar_status = sonar_client.get_match_status(task.task_id)
        task.last_sonar_poll_time = utc_now()

        if task.underwater_search_output is not None:
            task.underwater_search_output.matched = sonar_status.matched
            task.underwater_search_output.confidence = sonar_status.confidence
            task.underwater_search_output.update_time = utc_now()

        if not sonar_status.matched:
            task.status = TaskStatus.COMPLETED
            task.finish_reason = FinishReason.SONAR_UNMATCHED
            task.end_time = utc_now()
            task.update_time = task.end_time
            task.execution_phase = "completed"

        task_store.update_task(task)

    def dispatch_autonomy_stop(self, task: TaskContext) -> None:
        ownship = situation_store.get_ownship()
        reason = task.finish_reason.value
        if ownship is None or not ownship.heading_available:
            log_warning("NavStop", "缺少本船航向，未下发零航速",
                        task_id=task.task_id, finish_reason=reason)
            return

        measured_at = ownship.timestamp
        if measured_at.tzinfo is None:
            measured_at = measured_at.replace(tzinfo=timezone.utc)
        age_sec = (utc_now() - measured_at).total_seconds()
        if abs(age_sec) > self._AUTONOMY_STOP_MAX_HEADING_AGE_SEC:
            log_warning("NavStop", "本船航向时间不在有效范围内，未下发零航速",
                        task_id=task.task_id, finish_reason=reason, heading_age_sec=age_sec)
            return

        heading = round(ownship.heading_deg, 2) % 360.0
        info("NavStop", "开始请求零航速",
             task_id=task.task_id, finish_reason=reason, task_mode=7, heading=heading, speed=0)
        result = autonomy_client.post_stop(task.task_id, heading)
        accepted = self._is_autonomy_dispatch_success(result)
        log = info if accepted else log_warning
        log("NavStop", "零航速指令已接受" if accepted else "零航速指令下发失败",
            task_id=task.task_id, finish_reason=reason, task_mode=7, heading=heading, speed=0)
        print_dispatch_response("自主模块(零航速)", result)

    def on_task_finished(self, task: TaskContext) -> None:
        with self._progress_log_lock:
            self._last_progress_log.pop(task.task_id, None)
        # Publish the terminal status before cleanup, using the existing phase guard.
        self.report_stage_if_changed(task)
        dual_video_recorder.stop_task(task.task_id)
        finish_reason = getattr(task, "finish_reason", None)
        reason_str = finish_reason.value if hasattr(finish_reason, "value") else str(finish_reason or "-")
        print_rule(style="green")
        info("TaskEnd", f"task={task.task_id} 结束", reason=reason_str,
             phase=getattr(task, "execution_phase", "-"))
        if task.linkage_param is not None and task.linkage_param.enable_optical:
            self._dispatch_optical_linkage_if_changed(task, task_status=2)

    def apply_planning_callback(self, task: TaskContext, callback) -> None:
        task.planning_callback = callback
        task_store.update_task(task)

    def handle_preplan_collaboration(self, task: TaskContext) -> None:
        self.report_stage_if_changed(task)
        self.report_plan_if_changed(task)


collaboration_service = CollaborationService()
