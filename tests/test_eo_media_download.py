import asyncio
import io
import os
import zipfile
from pathlib import Path
from threading import BoundedSemaphore, Event, Thread
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import task_api
from clients.media_client import MediaClient
from config.settings import load_settings
from services import eo_media_service as media


URL = "/api/v1/10001/eo-media/download"


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(task_api, "_download_slots", BoundedSemaphore(1))
    app = FastAPI()
    app.include_router(task_api.router, prefix="/api/v1")
    with TestClient(app) as client:
        yield client


def test_stored_zip_headers_and_relative_paths(tmp_path, server):
    folder = tmp_path / "10001"
    files = {"camera/照片.jpg": b"jpeg", "camera/back/clip.MP4": os.urandom(media.CHUNK_SIZE * 2 + 73)}
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for name in ("clip.mp4.tmp", "x.jpg.PART", ".writing.part.jpg", "empty.jpg", "config.yaml", "clip.tmp.mp4"):
        (folder / name).write_bytes(b"" if name == "empty.jpg" else b"incomplete")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "no.jpg").write_bytes(b"other")

    response = server.get(URL)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="10001_eo_media.zip"'
    assert response.headers["x-accel-buffering"] == "no"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert {x.filename: archive.read(x) for x in archive.infolist()} == files
        assert all(x.compress_type == zipfile.ZIP_STORED for x in archive.infolist())
    schema = server.get("/openapi.json").json()["paths"]["/api/v1/{task_id}/eo-media/download"]
    assert "application/zip" in schema["get"]["responses"]["200"]["content"]


@pytest.mark.parametrize("value", ["%2e%2e", "..%2fother", "a%5Cb", "a/b", "a..b", "a%0d%0aX", "C%3A"])
def test_reject_bad_id(server, value):
    assert server.get(URL.replace("10001", value)).status_code == 400
    assert server.get(URL).status_code == 404


def test_missing_empty_or_only_temporary(tmp_path, server):
    folder = tmp_path / "10001"
    assert server.get(URL).status_code == 404
    assert not folder.exists()
    folder.mkdir()
    for name in (None, "a.mp4.part", "b.tmp"):
        if name:
            (folder / name).write_bytes(b"partial")
        response = server.get(URL)
        assert response.status_code == 404
        assert "无可下载" in response.json()["detail"]


def test_skip_links_and_reject_linked_task(tmp_path, server):
    folder = tmp_path / "10001"
    folder.mkdir()
    other = tmp_path / "private"
    other.mkdir()
    (other / "x.jpg").write_bytes(b"private")
    try:
        (folder / "x.jpg").symlink_to(other / "x.jpg")
        (folder / "linked").symlink_to(other, target_is_directory=True)
        (tmp_path / "alias").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert server.get(URL).status_code == 404
    assert server.get(URL.replace("10001", "alias")).status_code == 400


def test_unicode_filename_and_zip64_chunks(tmp_path, server, monkeypatch):
    task = "任务_1"
    folder = tmp_path / task
    folder.mkdir()
    data = os.urandom(media.CHUNK_SIZE * 3 + 7)
    (folder / "a.mp4").write_bytes(data)
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 1024)
    chunks = list(media.zip_chunks(media.media_files(task)))
    assert len(chunks) >= 5
    assert max(map(len, chunks)) < media.CHUNK_SIZE + 1024
    assert b"PK\x06\x06" in chunks[-1]
    response = server.get(URL.replace("10001", quote(task)))
    assert "filename*=UTF-8''" + quote(task) in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read("a.mp4") == data


def test_busy_then_recover(tmp_path, server, monkeypatch):
    folder = tmp_path / "10001"
    folder.mkdir()
    (folder / "one.jpg").write_bytes(b"photo")
    entered, release = Event(), Event()
    results = []

    def wait_before_read(files):
        entered.set()
        assert release.wait(10)
        yield from media.zip_chunks(files)

    monkeypatch.setattr(task_api, "zip_chunks", wait_before_read)
    worker = Thread(target=lambda: results.append(server.get(URL).status_code))
    worker.start()
    try:
        assert entered.wait(10)
        assert server.get(URL).status_code == 429
    finally:
        release.set()
        worker.join(10)
    assert results == [200]
    assert server.get(URL).status_code == 200


@pytest.mark.parametrize("failure", ["disconnect", "send", "read"])
def test_client_or_stream_failure_releases_slot(tmp_path, server, failure):
    folder = tmp_path / "10001"
    folder.mkdir()
    path = folder / "test.jpg"
    path.write_bytes(b"jpeg")
    response = task_api.download_eo_media("10001")
    if failure == "read":
        path.unlink()

    async def receive():
        if failure != "disconnect":
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if failure == "send" and message["type"] == "http.response.body":
            raise OSError("connection lost")

    call = response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
    if failure == "disconnect":
        asyncio.run(call)
    else:
        with pytest.raises(Exception):
            asyncio.run(call)
    path.write_bytes(b"jpeg")
    assert server.get(URL).status_code == 200


@pytest.mark.parametrize("video", [True, False])
def test_only_publish_completed_files(tmp_path, server, monkeypatch, video):
    client = MediaClient()
    monkeypatch.setattr(client, "_resolve_stream_url", lambda: "rtsp://example/stream")
    monkeypatch.setattr(client, "_mode", lambda: "mock")
    complete = False

    def write(cmd, timeout_sec):
        pending = Path(cmd[-1])
        assert pending.suffix == (".mp4" if video else ".jpg")
        pending.write_bytes(b"pending")
        assert server.get(URL).status_code == 404
        if complete:
            pending.write_bytes(b"finished")
        return complete, ""

    monkeypatch.setattr(client, "_run_ffmpeg", write)
    capture = (lambda: client.record_video("10001", 1)) if video else (lambda: client.capture_photo("10001"))
    assert not capture()["saved_local"]
    assert not list((tmp_path / "10001").iterdir())
    complete = True
    result = capture()
    assert result["saved_local"]
    with zipfile.ZipFile(io.BytesIO(server.get(URL).content)) as archive:
        assert archive.read(Path(result["file_path"]).name) == b"finished"


def test_configured_limit(tmp_path, monkeypatch):
    config = tmp_path / "test.yaml"
    monkeypatch.delenv("EO_MEDIA_DOWNLOAD_MAX_CONCURRENT", raising=False)
    assert load_settings(str(config)).external_services.media.download_max_concurrent == 3
    config.write_text("external_services:\n  media:\n    download_max_concurrent: 2\n", encoding="utf8")
    assert load_settings(str(config)).external_services.media.download_max_concurrent == 2
    monkeypatch.setenv("EO_MEDIA_DOWNLOAD_MAX_CONCURRENT", "4")
    assert load_settings(str(config)).external_services.media.download_max_concurrent == 4
