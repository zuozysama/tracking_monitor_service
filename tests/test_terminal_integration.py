import io
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rich.console import Console

from adapters.dds.mock_adapter import MockDdsAdapter
from api import mock_dds_api
from services.collaboration_service import CollaborationService
from store.collaboration_store import collaboration_store
from store.situation_store import situation_store
from utils import terminal
from utils.time_utils import utc_now


@pytest.fixture
def output(monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr(
        terminal, "console", Console(file=stream, width=2000, color_system=None)
    )
    return stream


@pytest.fixture
def client(monkeypatch):
    situation_store.reset()
    collaboration_store.reset()
    monkeypatch.setattr(situation_store, "_target_stale_timeout_sec", 999.0)
    monkeypatch.setattr(mock_dds_api, "dds_adapter", MockDdsAdapter())
    monkeypatch.setattr(mock_dds_api, "_mock_nav_counter", 0)
    monkeypatch.setattr(mock_dds_api, "_mock_target_counter", 0)
    app = FastAPI()
    app.include_router(mock_dds_api.router, prefix="/mock/dds")
    with TestClient(app) as test_client:
        yield test_client
    situation_store.reset()
    collaboration_store.reset()


@pytest.mark.parametrize("route", ["ownship", "navigation"])
def test_mock_navigation_logs_and_updates_state(client, output, route):
    response = client.post(
        f"/mock/dds/{route}",
        json={
            "platform_id": 1001,
            "longitude": 121.5,
            "latitude": 31.2,
            "heading_deg": 90,
            "speed_mps": 6.2,
            "timestamp": utc_now().isoformat(),
        },
    )
    assert response.status_code == 200
    assert output.getvalue().count("[Situation]") == 1
    assert "heading_deg=90.0" in output.getvalue()
    assert situation_store.get_situation_snapshot()["ownship"].platform_id == 1001


@pytest.mark.parametrize("route", ["targets", "perception"])
def test_mock_targets_log_only_accepted_updates(client, output, route):
    payload = {
        "revision": 2,
        "target_count": 1,
        "targets": [{"target_batch_no": 42, "timestamp": utc_now().isoformat()}],
    }
    response = client.post(f"/mock/dds/{route}", json=payload)
    assert response.status_code == 200
    assert response.json()["data"]["accepted"] is True
    assert output.getvalue().count("[Situation]") == 1
    assert "target_batch_no=42" in output.getvalue()
    assert situation_store.get_situation_snapshot()["targets"][0].target_batch_no == 42

    payload["revision"] = 1
    response = client.post(f"/mock/dds/{route}", json=payload)
    assert response.status_code == 200
    assert response.json()["data"]["accepted"] is False
    assert output.getvalue().count("[Situation]") == 1


@pytest.mark.parametrize(
    ("kind", "label"), [("manual_selection", "ManualSelection"), ("manual_switch", "ManualSwitch")]
)
def test_manual_timeout_logs_warning_and_persists_state(monkeypatch, output, kind, label):
    task = SimpleNamespace(
        task_id="terminal-timeout",
        **{
            f"{kind}_pending": True,
            f"{kind}_deadline": utc_now() - timedelta(seconds=1),
            f"{kind}_last_countdown_sec": 1,
        },
    )
    update = Mock()
    monkeypatch.setattr("services.collaboration_service.task_store.update_task", update)
    getattr(CollaborationService(), f"_update_{kind}_timeout")(task)
    assert getattr(task, f"{kind}_pending") is False
    assert getattr(task, f"{kind}_last_countdown_sec") is None
    update.assert_called_once_with(task)
    assert f"[{label}]" in output.getvalue()
    assert "timeout reached" in output.getvalue()


def test_dds_listener_prints_json_with_project_rich_version(monkeypatch, output):
    # The standalone codec is an optional local tool, absent in some checkouts.
    new_interface_codec = pytest.importorskip("adapters.dds.new_interface_codec")
    monkeypatch.setattr(new_interface_codec, "console", terminal.console)
    listener = new_interface_codec.NewInterfaceDdsListener(print_messages=True)
    # Exercise decoding and printing together, without a vendor DDS runtime.
    payload = new_interface_codec.encode_new_interface_payload({"control_word": {}})
    listener._handle_adapter_message(payload)
    assert listener.last_message is not None
    assert listener.last_message.decoded.get("decode_error") is None
    assert output.getvalue().strip().startswith("{")


def test_received_task_prints_nested_details_and_full_name(output):
    name = "detail-" + "x" * 100
    terminal.print_received_task(
        {
            "task_id": "terminal-task",
            "task_name": name,
            "target_info": {"target_batch_no": 42},
            "task_area": {"points": [{"longitude": 121.5}]},
            "end_condition": {"duration_sec": 600},
        }
    )
    text = output.getvalue()
    assert name in text
    assert "\n  target_info: {target_batch_no=42}" in text
    assert "\n  task_area: {points=[{longitude=121.5000}]}" in text
    assert "\n  end_condition: {duration_sec=600}" in text
    assert "..." not in text
