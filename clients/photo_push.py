"""Deliver a second copy of a locally saved photo without blocking capture."""
import os
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import quote

import requests

from clients.media_client import MediaClient
from utils.terminal import print_photo_result


_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="photo-push")
# Bound running and queued transfers together when the receiver is slow.
_slots = BoundedSemaphore(8)


def _upload(path: Path) -> bool:
    host = ip_address(os.getenv("PHOTO_PUSH_HOST", "").strip())
    port = int(os.getenv("PHOTO_PUSH_PORT", "8080"))
    directory = os.getenv("PHOTO_PUSH_DIR", "/data/photos").strip()
    if not directory or not 1 <= port <= 65535:
        return False
    address = f"[{host}]" if host.version == 6 else str(host)
    url = f"http://{address}:{port}/api/v1/photos/{quote(path.name, safe='')}"
    with path.open("rb") as photo:
        response = requests.put(
            url, params={"directory": directory}, data=photo,
            headers={"Content-Type": "image/jpeg"}, timeout=(2, 5), allow_redirects=False,
        )
    if response.status_code != 200:
        return False
    receipt = response.json()
    return isinstance(receipt, dict) and receipt.get("saved") is True and receipt.get("filename") == path.name


def _push_and_report(task_id: str, count: int, path: Path) -> None:
    try:
        status = "成功" if _upload(path) else "失败"
    except requests.Timeout:
        status = "超时，结果未确认"
    except (OSError, ValueError, requests.RequestException):
        status = "失败"
    finally:
        _slots.release()
    print_photo_result(task_id, count, "成功", status)


def report_photo_result(task_id: str, count: int, result: dict, *, local_capture: bool) -> None:
    # Paths returned by an external media service belong to that service.
    if not local_capture:
        print_photo_result(task_id, count, "未确认", "已跳过")
        return
    if not result.get("saved_local") or not result.get("file_path"):
        print_photo_result(task_id, count, "失败", "已跳过")
        return
    if not MediaClient._get_env_bool("PHOTO_PUSH_ENABLED", default=False):
        print_photo_result(task_id, count, "成功", "未启用")
        return
    if not _slots.acquire(blocking=False):
        print_photo_result(task_id, count, "成功", "失败（队列已满）")
        return
    try:
        _workers.submit(_push_and_report, task_id, count, Path(result["file_path"]))
    except RuntimeError:
        _slots.release()
        print_photo_result(task_id, count, "成功", "失败")
