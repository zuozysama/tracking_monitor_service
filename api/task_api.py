import logging
from threading import BoundedSemaphore
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import StreamingResponse

from config.settings import settings
from domain.models import (
    CreateTaskRequest,
    FeasibilityCallbackRequest,
    GeoPoint,
    TaskContext,
    TerminateTaskRequest,
)
from domain.response import ok
from services.eo_media_service import media_files, zip_chunks
from services.task_service import TaskConflictError, task_service
from utils.geo_utils import haversine_distance_m
from utils.terminal import print_received_task

router = APIRouter()
logger = logging.getLogger(__name__)


def _build_preplan_result(task: TaskContext) -> Optional[dict]:
    if task.preplan_output is None:
        return None

    planned_route = task.preplan_output.planned_route or []
    route_items: list[dict] = []
    accumulated_eta_sec = 0.0

    for idx, waypoint in enumerate(planned_route):
        point_type = "normal"
        if idx == 0:
            point_type = "start"
        elif idx == len(planned_route) - 1:
            point_type = "end"

        item = {
            "longitude": waypoint.longitude,
            "latitude": waypoint.latitude,
            "expected_speed": waypoint.expected_speed,
            "point_type": point_type,
        }

        if idx == 0:
            item["eta_sec"] = 0
        else:
            previous = planned_route[idx - 1]
            speed_mps = waypoint.expected_speed or previous.expected_speed or task.expected_speed or 0.0
            if speed_mps > 0:
                segment_distance_m = haversine_distance_m(
                    GeoPoint(longitude=previous.longitude, latitude=previous.latitude),
                    GeoPoint(longitude=waypoint.longitude, latitude=waypoint.latitude),
                )
                accumulated_eta_sec += segment_distance_m / speed_mps
                item["eta_sec"] = int(round(accumulated_eta_sec))

        route_items.append(item)

    return {
        "plan_type": "preplan",
        "waypoint_count": len(route_items),
        "planned_route": route_items,
    }


@router.post("/tasks")
def create_task(req: CreateTaskRequest, request: Request):
    try:
        print_received_task(req.model_dump(mode="json"))
        task = task_service.create_task(req)
        payload = {
            "task_id": task.task_id,
            "task_type": task.task_type,
            "task_name": task.task_name,
            "patrol_pattern": task.patrol_pattern,
            "create_time": task.create_time,
            "start_time": task.start_time,
            "update_time": task.update_time,
        }
        preplan_result = _build_preplan_result(task)
        if preplan_result is not None:
            payload["preplan_result"] = preplan_result
        return ok(payload)
    except ValueError as e:
        logger.warning(
            "task.create.rejected path=%s client=%s status=400 detail=%s payload=%s",
            request.url.path,
            request.client.host if request.client else "-",
            str(e),
            req.model_dump(mode="json"),
        )
        raise HTTPException(status_code=400, detail=str(e))
    except TaskConflictError as e:
        logger.warning(
            "task.create.rejected path=%s client=%s status=409 detail=%s payload=%s",
            request.url.path,
            request.client.host if request.client else "-",
            str(e),
            req.model_dump(mode="json"),
        )
        raise HTTPException(status_code=409, detail=str(e))


@router.get("/tasks")
def list_tasks():
    tasks = task_service.list_tasks()
    items = [
        {
            "task_id": task.task_id,
            "task_type": task.task_type,
            "task_status": task.status,
            "update_time": task.update_time,
        }
        for task in tasks
    ]
    return ok({"items": items})


_download_slots = BoundedSemaphore(settings.external_services.media.download_max_concurrent)


class _MediaDownload(StreamingResponse):
    media_type = "application/zip"

    def __init__(self, task_id: str, files, slots):
        name = f"{task_id}_eo_media.zip"
        disposition = (f'attachment; filename="{name}"' if name.isascii()
                       else f"attachment; filename=\"eo_media.zip\"; filename*=UTF-8''{quote(name)}")
        self._slots = slots
        self._chunks = zip_chunks(files)
        super().__init__(self._chunks, headers={
            "Content-Disposition": disposition,
            "X-Accel-Buffering": "no",
        })

    async def __call__(self, scope, receive, send):
        # Also release when the client disconnects before the first chunk is read.
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                self._chunks.close()
            finally:
                self._slots.release()


# Catch decoded separators as invalid IDs instead of treating them as subdirectories.
@router.get("/{task_id:path}/eo-media/download", include_in_schema=False)
@router.get("/{task_id}/eo-media/download", response_class=StreamingResponse,
            responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}},
                       400: {"description": "任务编号无效"}, 404: {"description": "没有可下载的媒体"},
                       429: {"description": "同时下载数已达上限"}})
def download_eo_media(task_id: str):
    """下载任务目录中已完成的照片与录像。"""
    slots = _download_slots
    if not slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="同时下载数已达上限，请稍后重试")
    try:
        try:
            files = media_files(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _MediaDownload(task_id, files, slots)
    except BaseException:
        slots.release()
        raise


@router.get("/{task_id}/status")
def get_task_status(task_id: str):
    try:
        result = task_service.get_status(task_id)
        return ok(result.model_dump())
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{task_id}/manual_selection/status")
def get_manual_selection_status(task_id: str):
    try:
        result = task_service.get_manual_selection_status(task_id)
        return ok(result)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{task_id}/manual_switch/status")
def get_manual_switch_status(task_id: str):
    try:
        result = task_service.get_manual_switch_status(task_id)
        return ok(result)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{task_id}/result")
def get_task_result(task_id: str):
    try:
        result = task_service.get_result(task_id)
        return ok(result.model_dump())
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{task_id}/output")
def get_task_output(task_id: str):
    try:
        result = task_service.get_output(task_id)
        return ok(result.model_dump())
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/tasks/{task_id}/debug/candidates")
def get_task_debug_candidates(task_id: str):
    try:
        result = task_service.get_debug_candidates(task_id)
        return ok(result)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/tasks/terminate")
def terminate_task(
    req: TerminateTaskRequest = Body(openapi_examples={
        "current_task": {
            "summary": "终止当前任务",
            "value": {"task_id": "", "reason": ""},
        },
    }),
):
    try:
        task = task_service.terminate_current_task(task_id=req.task_id, reason=req.reason)
        return ok(
            {
                "task_id": task.task_id,
                "task_status": task.status,
                "execution_phase": task.execution_phase,
                "finish_reason": task.finish_reason,
                "end_time": task.end_time,
                "update_time": task.update_time,
            }
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except TaskConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/callbacks/planning/feasibility")
def planning_feasibility_callback(req: FeasibilityCallbackRequest):
    try:
        task = task_service.apply_planning_callback(req)
        return ok(
            {
                "task_id": task.task_id,
                "callback_received": True,
            }
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
