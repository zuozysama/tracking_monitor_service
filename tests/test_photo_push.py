from threading import Event
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient

from api.photo_receiver import app
from clients import photo_push


JPEG = b"\xff\xd8\xff\xe0test\xff\xd9"


def test_push_waits_for_receipt_without_blocking_capture(tmp_path, monkeypatch):
    path = tmp_path / "task_photo_20261213100000.jpg"
    path.write_bytes(JPEG)
    remote = tmp_path / "remote"
    monkeypatch.setenv("PHOTO_PUSH_ENABLED", "true")
    monkeypatch.setenv("PHOTO_PUSH_HOST", "127.0.0.1")
    monkeypatch.setenv("PHOTO_PUSH_PORT", "8090")
    monkeypatch.setenv("PHOTO_PUSH_DIR", str(remote))
    started, release, done = Event(), Event(), Event()
    reports = []

    def upload(url, *, params, data, headers, timeout, allow_redirects):
        started.set()
        assert release.wait(3)
        assert url == f"http://127.0.0.1:8090/api/v1/photos/{path.name}"
        with TestClient(app) as receiver:
            return receiver.put(url, params=params, content=data.read(), headers=headers)

    def report(*args):
        reports.append(args)
        done.set()

    monkeypatch.setattr(photo_push.requests, "put", upload)
    monkeypatch.setattr(photo_push, "print_photo_result", report)
    result = {"saved_local": True, "file_path": str(path)}
    try:
        photo_push.report_photo_result("task", 4, result, local_capture=True)
        assert started.wait(2)
        assert reports == []
    finally:
        release.set()
    assert done.wait(3)
    assert reports == [("task", 4, "成功", "成功")]
    assert path.read_bytes() == (remote / path.name).read_bytes() == JPEG


def test_disabled_or_unsaved_photo_does_not_submit(monkeypatch):
    monkeypatch.delenv("PHOTO_PUSH_ENABLED", raising=False)
    submit, report = Mock(), Mock()
    monkeypatch.setattr(photo_push._workers, "submit", submit)
    monkeypatch.setattr(photo_push, "print_photo_result", report)
    photo_push.report_photo_result("a", 1, {"saved_local": True, "file_path": "a.jpg"}, local_capture=True)
    report.assert_called_once_with("a", 1, "成功", "未启用")
    monkeypatch.setenv("PHOTO_PUSH_ENABLED", "true")
    photo_push.report_photo_result("a", 2, {"saved_local": False}, local_capture=True)
    report.assert_called_with("a", 2, "失败", "已跳过")
    submit.assert_not_called()


@pytest.mark.parametrize("reply,expected", [
    (requests.Timeout(), "超时，结果未确认"),
    (requests.ConnectionError(), "失败"),
    (Mock(status_code=200, json=lambda: {"saved": False}), "失败"),
])
def test_failed_or_unconfirmed_push_preserves_photo(tmp_path, monkeypatch, reply, expected):
    path = tmp_path / "test.jpg"
    path.write_bytes(JPEG)
    monkeypatch.setenv("PHOTO_PUSH_ENABLED", "true")
    monkeypatch.setenv("PHOTO_PUSH_HOST", "127.0.0.1")
    monkeypatch.setattr(photo_push.requests, "put", Mock(side_effect=[reply]))
    finished = Event()
    report = Mock(side_effect=lambda *args: finished.set())
    monkeypatch.setattr(photo_push, "print_photo_result", report)
    photo_push.report_photo_result("t", 7, {"saved_local": True, "file_path": str(path)}, local_capture=True)
    assert finished.wait(3)
    report.assert_called_once_with("t", 7, "成功", expected)
    assert path.read_bytes() == JPEG


def test_receiver_rejects_unapproved_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOTO_PUSH_DIR", str(tmp_path / "storage"))
    with TestClient(app) as receiver:
        response = receiver.put("/api/v1/photos/a.jpg", params={"directory": ".."},
                                content=JPEG, headers={"Content-Type": "image/jpeg"})
    assert response.status_code == 403
    assert not (tmp_path / "a.jpg").exists()
