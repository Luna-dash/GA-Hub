"""Generic scheduled task routes."""
from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..schemas import (
    TaskActionListResp,
    TaskMutationResp,
    TaskRunListResp,
    TaskRunResultResp,
    TaskScheduleListResp,
    TaskScheduleResp,
    TaskScheduleUpsert,
    TaskTriggerResp,
)
from ..services.task_scheduler import TaskScheduler

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


async def _task_service(request: Request) -> TaskScheduler:
    host = request.app.state.services.scheduler_host
    service = host.service_of("tasks") if host is not None else None
    if service is None:
        raise HTTPException(503, "task scheduler unavailable")
    return service


TaskService = Annotated[TaskScheduler, Depends(_task_service)]


@router.get("/actions", response_model=TaskActionListResp)
async def list_actions(service: TaskService):
    try:
        return {"actions": await asyncio.to_thread(lambda: service.actions.public())}
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/schedules", response_model=TaskScheduleListResp)
async def list_schedules(service: TaskService):
    return {"schedules": await asyncio.to_thread(lambda: service.list())}


@router.post("/schedules", response_model=TaskScheduleResp)
async def upsert_schedule(service: TaskService, req: TaskScheduleUpsert):
    payload = req.model_dump(exclude_unset=True)
    try:
        s = await asyncio.to_thread(lambda: service.upsert(payload))
    except ValueError as exc:
        # Invalid cron expressions are rejected before persistence (they
        # used to answer 200 and then never fire).
        raise HTTPException(422, str(exc)) from exc
    return s.to_dict()


@router.delete("/schedules/{sid}", response_model=TaskMutationResp)
async def delete_schedule(service: TaskService, sid: str):
    deleted = await asyncio.to_thread(lambda: service.delete(sid))
    if not deleted:
        raise HTTPException(404, "task schedule not found")
    return {"ok": True}


@router.post("/schedules/{sid}/trigger", response_model=TaskTriggerResp)
async def trigger_schedule(service: TaskService, sid: str):
    try:
        result = await asyncio.to_thread(service.trigger_now, sid)
    except KeyError:
        raise HTTPException(404, "task schedule not found")
    if error := result.get("error"):
        status = {"not_found": 404, "core_unavailable": 503, "shutting_down": 503}.get(error, 409)
        raise HTTPException(status, error)
    return result


@router.get("/runs", response_model=TaskRunListResp)
async def list_runs(
    service: TaskService, limit: int = Query(default=100, ge=1, le=1000),
    task_id: str | None = Query(default=None, min_length=1),
):
    runs = await asyncio.to_thread(service.list_runs, limit, task_id)
    return {"runs": runs}


@router.post("/runs/{run_id}/cancel", response_model=TaskMutationResp, status_code=202)
async def cancel_run(service: TaskService, run_id: str):
    if not await asyncio.to_thread(service.cancel_action, run_id):
        raise HTTPException(409, "action_not_running")
    return {"ok": True}


@router.get("/runs/{run_id}/result", response_model=TaskRunResultResp)
async def get_run_result(service: TaskService, run_id: str):
    result = await asyncio.to_thread(lambda: service.get_run_result(run_id))
    if result is None:
        raise HTTPException(404, "task run result not found")
    return {"result_text": result}
