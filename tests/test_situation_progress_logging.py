from io import StringIO
from unittest.mock import Mock

from rich.console import Console

from domain.enums import TaskStatus, TaskType
from domain.models import EndCondition, LinkageParam, OwnShipState, RecommendedPoint, TaskContext
from services import collaboration_service as collab
from services import dds_ingress_service as ingress
from store.situation_store import SituationStore
from utils import terminal
from utils.time_utils import utc_now


def test_high_rate_situation_prints_only_on_fresh_input(monkeypatch):
    store = SituationStore()
    monkeypatch.setattr(store, "_target_stale_timeout_sec", 999)
    snapshot = Mock(wraps=store.get_situation_snapshot)
    monkeypatch.setattr(store, "get_situation_snapshot", snapshot)
    monkeypatch.setattr(ingress, "situation_store", store)
    monkeypatch.setattr(ingress, "get_dds_target_enemy_friend_attrs", lambda: None)
    monkeypatch.setattr(ingress, "_last_situation_log", {})
    monkeypatch.setattr(ingress, "monotonic", lambda: now)
    own, targets = [], []
    monkeypatch.setattr(ingress, "print_ownship_situation", lambda state: own.append((now, state.longitude)))
    monkeypatch.setattr(ingress, "print_targets_situation", lambda n, items: targets.append((now, n)))

    now = 0.0
    ingress._on_ownship_message({"platform_id": ingress._FOCUS_PLATFORM_ID + 1})
    ingress._on_target_perception_message({"targets": []})
    assert not own and not targets and not snapshot.called
    for i in range(2101):
        now = i / 100
        ingress._on_ownship_message({"platform_id": ingress._FOCUS_PLATFORM_ID, "longitude": i / 1000})
        assert store.get_ownship().longitude == i / 1000
        if i >= 100:
            item = {"target_batch_no": 1, "target_id": "demo", "target_distance_m": i}
            if i == 1100:
                ingress._on_target_perception_message({"revision": 1, "targets": [item]})
                assert snapshot.call_count == 1  # Stale input must not take the slot.
            ingress._on_target_perception_message({"targets": [item]})
            assert store.get_target_by_batch_no(1).target_distance_m == i
    assert own == [(0, 0), (10, 1), (20, 2)]
    assert targets == [(1, 1), (11, 1), (21, 1)]
    assert snapshot.call_count == len(targets)


def test_progress_per_task_and_dispatch_events(monkeypatch):
    out = StringIO()
    monkeypatch.setattr(terminal, "console", Console(file=out, width=300, color_system=None))
    service = collab.CollaborationService()
    for name in ("_try_auto_request_manual_selection", "_update_manual_selection_timeout",
                 "_try_auto_request_manual_switch", "_update_manual_switch_timeout",
                 "report_stage_if_changed", "report_plan_if_changed", "dispatch_autonomy_if_changed",
                 "_publish_dds", "_trigger_media_if_needed"):
        monkeypatch.setattr(service, name, Mock())
    monkeypatch.setattr(collab.media_client, "dual_stream_enabled", lambda: False)
    monkeypatch.setattr(collab.task_store, "update_task", Mock())
    monkeypatch.setattr(collab, "get_tracking_arrival_stable_cycles", lambda: 1)
    monkeypatch.setattr(collab, "get_tracking_arrival_tolerance_m", lambda: 1)
    post = Mock()
    monkeypatch.setattr(collab.optical_linkage_client, "post_command", post)
    monkeypatch.setattr(collab, "monotonic", lambda: now)
    stamp = utc_now()
    ship = OwnShipState(platform_id=1, longitude=0, latitude=0, heading_deg=0, speed_mps=0, timestamp=stamp)
    task = TaskContext(task_id="A", task_type=TaskType.ESCORT, end_condition=EndCondition(),
                       create_time=stamp, update_time=stamp, status=TaskStatus.RUNNING,
                       current_target_batch_no=1, linkage_param=LinkageParam(enable_optical=True))
    other = task.model_copy(deep=True)
    other.task_id = "B"
    other.linkage_param.enable_optical = False
    task.recommended_point = RecommendedPoint(longitude=0.001, latitude=0, ref_type="test", update_time=stamp)

    for now in (0, 0.5, 4.999, 5, 9.999, 10, 10.1, 10.2):
        if now == 0.5:
            service.handle_tracking_collaboration(other, ship)
        if now == 5:
            ship.longitude = 0.0005
        if now == 10:
            ship.longitude = 0.001
        if now == 10.1:
            task.current_target_batch_no = 2
        service.handle_tracking_collaboration(task, ship)

    lines = [line for line in out.getvalue().splitlines() if "[TrackingProgress]" in line]
    assert len(lines) == 4
    for line, values in zip(lines, [("A", "111.19", True, False), ("B", "N/A", False, False),
                                    ("A", "55.60", True, False), ("A", "0.00", True, True)]):
        for name, value in zip(("task_id", "distance_to_tracking_point_m", "optical_enabled",
                                "optical_open_requested"), values):
            assert f"{name}={value}" in line
    assert post.call_count == service._publish_dds.call_count == 2
    assert out.getvalue().count("[Dispatch]  下发光电模块") == 2
    assert service._trigger_media_if_needed.call_count == 3
    assert other.arrival_stable_cycles == 0
