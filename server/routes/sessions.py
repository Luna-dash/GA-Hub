"""Session metadata API (message-free GA-Hub sidecar)."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
import time
import uuid
from typing import Annotated

from server.services.message_presentation import presentation_of

from fastapi.responses import JSONResponse, Response
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status

# _paths must be imported before `frontends`: its module-level bootstrap
# puts the GA checkout on sys.path, and a fresh process importing this
# route directly (e.g. test_sessions_api alone) otherwise fails here.
from .. import _paths as _ga_paths_bootstrap  # noqa: F401  (bootstrap order)
if _ga_paths_bootstrap.GA_ROOT is not None:
    from frontends.gahub.bridge import workspace as workspace_bridge
else:
    class _UnavailableWorkspaceBridge:
        def __getattr__(self, name: str):
            def _missing(*_args, **_kwargs):
                raise RuntimeError(f"GA_ROOT is not configured ({name})")

            return _missing

    workspace_bridge = _UnavailableWorkspaceBridge()  # type: ignore[assignment]

from ..origin_policy import is_allowed_ui_origin
from ..schemas import (
    BtwReq,
    BtwResp,
    RewindReq,
    RewindResp,
    SessionCreate,
    SessionUpdate,
    SessionModelUpdate,
    HubSession,
    SessionListResp,
    ProjectItem,
    ProjectListResp,
    ProjectCreate,
    SessionProjectUpdate,
    ThemeRunEnvelopeResp,
    RunSubmit,
    ScheduledChatCreate,
    ScheduledChatResp,
    ScheduledChatListResp,
    SessionRuntimeResp,
    SessionRuntimePayload,
    SessionMessagesResp,
    MessageProcessResp,
)
from ..services.attachment_refs import validate_attachments
from ..services.archive_messages import (
    HistoryUnavailableError,
    read_archive_message_process,
    read_archive_messages,
)
from ..services.event_bus import Event, bus
from ..services.event_cursor import parse_event_cursor, subscribe_with_cursor
from ..services.llm_registry import (
    LlmRegistryError,
    LlmUnavailableError,
)
from ..services.session_coordinator import (
    RuntimeState,
    SessionControlBusyError,
)
from ..services.session_lifecycle import SessionLifecycle, session_lifecycle_of
from ..services.session_metadata import SessionNotFoundError
from ..services.project_runtime import activate_project, deactivate_project
from ..services.ui_preferences_store import UiPreferencesStore
from .. import _paths
from ..services.session_runtime_factory import RuntimeRestoreError

# Display metadata belongs to GA-Hub; the native workspace key stays immutable.
_project_names = UiPreferencesStore(_paths.ADMIN_DATA / "project_names.json")


def _with_project_display_name(item: dict, names: dict) -> dict:
    saved = names.get(item["name"])
    if isinstance(saved, dict) and saved.get("path") == item["path"]:
        return {**item, "display_name": saved["display_name"]}
    return item

router = APIRouter()
log = logging.getLogger(__name__)


async def _request_lifecycle(request: Request) -> SessionLifecycle:
    return session_lifecycle_of(request.app)


# Route handlers take the process-owned session domain as an injected
# dependency; server.main binds it to the app. The domain used to live in this
# module as process globals, which made an HTTP module the composition root.
SessionDomain = Annotated[SessionLifecycle, Depends(_request_lifecycle)]


def _state_payload(state: RuntimeState, *, ok: bool | None = None) -> dict:
    """WS/REST frames share one assembly: SessionRuntimePayload.from_state.

    The bus frame published by ``services.session_lifecycle._publish_runtime_state``
    deliberately differs (error key always present) — that shape is locked by
    test_session_websocket.py.
    """
    return SessionRuntimePayload.from_state(state, ok=ok).model_dump(exclude_unset=True)


def _session(lifecycle: SessionLifecycle, session_id: str) -> dict:
    try:
        return lifecycle.store.get(session_id)
    except SessionNotFoundError:
        raise _not_found()


def _api_error(status_code: int, code: str, detail: str, **context) -> HTTPException:
    """Build a backwards-compatible FastAPI error with a stable machine code."""
    return HTTPException(status_code, {
        "code": code,
        "detail": detail,
        **context,
    })


def _not_found(detail: str = "session not found") -> HTTPException:
    return HTTPException(404, detail)


@router.get("/api/projects", response_model_exclude_unset=True)
async def list_projects() -> ProjectListResp:
    # Native listing opens workspaces.json plus one memory file per entry.
    items = await asyncio.to_thread(workspace_bridge.list_workspaces)
    names = await asyncio.to_thread(_project_names.read)
    return ProjectListResp(total=len(items), items=[_with_project_display_name(item, names) for item in items])


@router.post(
    "/api/projects",
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_unset=True,
)
async def create_project(req: ProjectCreate) -> ProjectItem:
    # Native preparation may shell out to `cmd /c mklink` and create
    # directories, so the subprocess wait stays off the event loop.
    result = await asyncio.to_thread(workspace_bridge.prepare_workspace, req.path.strip())
    if not result.get("ok"):
        raise _api_error(400, "project_prepare_failed", result.get("error") or "项目创建失败。")
    item = ProjectItem(
        name=result["name"],
        path=result.get("path") or result.get("target") or req.path.strip(),
        memory_path=result.get("memory_path") or "",
        dangling=False,
    )
    if req.display_name is not None:
        await asyncio.to_thread(_project_names.update, {
            item.name: {"path": item.path, "display_name": req.display_name},
        })
    names = await asyncio.to_thread(_project_names.read)
    return ProjectItem(**_with_project_display_name(item.model_dump(exclude_unset=True), names))


@router.delete("/api/projects/{project_name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(lifecycle: SessionDomain, project_name: str):
    project = await asyncio.to_thread(workspace_bridge.get_workspace, project_name)
    if project is None:
        raise _api_error(404, "project_not_found", "项目索引不存在")
    bound_sessions = [
        row for row in await asyncio.to_thread(lifecycle.store.list)
        if row.get("project_name") == project_name
    ]
    if bound_sessions:
        raise _api_error(
            409,
            "project_still_bound",
            "仍有其他会话绑定此项目，请先在这些会话中取消绑定。",
            session_ids=[row["id"] for row in bound_sessions],
        )
    result = await asyncio.to_thread(workspace_bridge.remove_workspace, project_name)
    if not result.get("ok"):
        raise _api_error(
            500,
            "project_remove_failed",
            result.get("error") or "项目目录映射移除失败，请稍后重试。",
        )


@router.put("/api/sessions/{session_id}/project")
async def bind_session_project(
    lifecycle: SessionDomain, session_id: str, req: SessionProjectUpdate
) -> HubSession:
    await asyncio.to_thread(_session, lifecycle, session_id)
    project = await asyncio.to_thread(
        workspace_bridge.get_workspace, req.name, req.path
    )
    if project is None or project.get("dangling"):
        raise HTTPException(404, "project not found")

    def configure(runtime):
        if runtime is not None:
            activate_project(runtime.agent, req.name)
        return lifecycle.store.update(session_id, {
            "project_name": req.name,
            "project_path": req.path,
        })

    # configure_if_idle runs the callback on the caller's thread; hand the
    # whole thing (runtime activation + sidecar write) to a worker.
    # AgentBusyError propagates to the app-level mapper (409
    # session_active/agent_busy).
    return await asyncio.to_thread(
        lifecycle.coordinator().configure_if_idle, session_id, configure
    )


@router.delete("/api/sessions/{session_id}/project")
async def unbind_session_project(lifecycle: SessionDomain, session_id: str) -> HubSession:
    await asyncio.to_thread(_session, lifecycle, session_id)

    def configure(runtime):
        if runtime is not None:
            deactivate_project(runtime.agent)
        return lifecycle.store.update(session_id, {
            "project_name": None,
            "project_path": None,
        })

    return await asyncio.to_thread(
        lifecycle.coordinator().configure_if_idle, session_id, configure
    )


@router.get("/api/sessions")
async def list_sessions(
    lifecycle: SessionDomain, include_system: bool = False
) -> SessionListResp:
    # Full-file JSON read of the sidecar — keep it off the loop, like every
    # other blocking call in this file.
    rows = await asyncio.to_thread(lifecycle.store.list)
    if not include_system:
        # System channels (autonomous / scheduled tasks) are hub
        # plumbing, not user chats: hide them unless explicitly asked for.
        rows = [row for row in rows if row.get("kind") != "system"]
    return SessionListResp(total=len(rows), items=rows)


def _normalize_theme_task(raw: dict | None) -> dict | None:
    if raw is None:
        return None
    from ..services.theme_scheduler import validate_theme_schedule
    data = dict(raw)
    schedule = data.get("schedule")
    if schedule is None:
        data.pop("schedule", None)
    else:
        try:
            validate_theme_schedule(schedule)
        except ValueError as exc:
            raise _api_error(422, "invalid_theme_schedule", str(exc)) from exc
    return data


def _sync_theme_schedule(request: Request, session_id: str, row: dict | None) -> None:
    services = getattr(request.app.state, "services", None)
    host = getattr(services, "scheduler_host", None)
    svc = host.service_of("theme_tasks") if host is not None else None
    if svc is None:
        return
    if row is None:
        svc.remove_session(session_id)
    else:
        svc.sync_session(session_id, row)


@router.post("/api/sessions", status_code=status.HTTP_201_CREATED)
async def create_session(request: Request, lifecycle: SessionDomain, req: SessionCreate) -> HubSession:
    theme_task = _normalize_theme_task(
        req.theme_task.model_dump(exclude_none=True) if req.theme_task is not None else None
    )
    row = await asyncio.to_thread(
        lifecycle.store.create,
        title=req.title,
        llm_key=req.llm_key,
        llm_index=req.llm_index,
        theme_task=theme_task,
    )
    if theme_task is not None:
        await asyncio.to_thread(_sync_theme_schedule, request, row["id"], row)
    return row


@router.get("/api/sessions/{session_id}")
async def get_session(lifecycle: SessionDomain, session_id: str) -> HubSession:
    try:
        return await asyncio.to_thread(lifecycle.store.get, session_id)
    except SessionNotFoundError:
        raise _not_found()


_HISTORY_VALIDATOR_EPOCH = uuid.uuid4().hex


def _compact_history_etag(session_id: str, archive_path: str | None, page_key: tuple) -> str | None:
    """Version the archive and its run-identity sidecar without reading either body."""
    def signature(path: Path) -> tuple:
        info = path.stat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    version: tuple = ()
    if archive_path:
        path = Path(archive_path).resolve()
        try:
            archive = signature(path)
        except OSError:
            return None  # Never validate an unavailable archive.
        try:
            identity = signature(path.with_name(path.name + ".hub-identity.json"))
        except FileNotFoundError:
            identity = ()
        except OSError:
            return None
        version = (str(path), archive, identity)
    token = hashlib.sha256(repr((_HISTORY_VALIDATOR_EPOCH, session_id, page_key, version)).encode()).hexdigest()
    return f'W/"hub-history-{token}"'


@router.get("/api/sessions/{session_id}/messages")
async def get_session_messages(
    lifecycle: SessionDomain,
    session_id: str,
    request: Request,
    view: str = Query(default="full", pattern="^(full|compact|desktop|summary)$"),
    before: int | None = Query(default=None, ge=0),
    start: int | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1, le=200),
    max_chars: int | None = Query(default=None, ge=10_000, le=8_000_000),
    turns: int | None = Query(default=None, ge=1, le=500),
    include_outline: bool = Query(default=False),
) -> SessionMessagesResp:
    row = await asyncio.to_thread(_session, lifecycle, session_id)
    archive_path = row.get("archive_path")
    validator_args = (session_id, archive_path, (view, before, start, limit, max_chars, turns, include_outline))
    etag = None
    if view in ("compact", "summary"):
        etag = await asyncio.to_thread(_compact_history_etag, *validator_args)
        if etag is not None and request.headers.get("If-None-Match") == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-cache"})
    try:
        projection = await asyncio.to_thread(
            read_archive_messages,
            row.get("archive_path"),
            before=before,
            start=start,
            limit=limit,
            max_chars=max_chars,
            turns=turns,
            include_outline=include_outline,
            **(
                {"summary": True}
                if view == "summary"
                else ({"desktop": True} if view == "desktop" else {})
            ),
        )
    except HistoryUnavailableError:
        log.warning(
            "session_history_unavailable session_id=%s code=history_unavailable",
            session_id,
        )
        raise _api_error(
            409,
            "history_unavailable",
            "历史消息暂时不可用，请稍后重试。",
        )
    page = SessionMessagesResp(session_id=session_id, **projection)
    data = page.model_dump(mode="json")
    if page.next_after is None:
        data.pop("next_after", None)
    if page.outline is None:
        data.pop("outline", None)
    if view != "summary":
        for item in data["items"]:
            for key in ("summary_mode", "final_ask_user", "stopped", "process_turns", "process_turn_count"):
                item.pop(key, None)
    if view == "compact":
        for item in data["items"]:
            item["session_id"] = session_id
        result = await presentation_of(request.app).page(data)
        headers = {"Cache-Control": "private, no-cache"}
        if etag is not None and etag == await asyncio.to_thread(_compact_history_etag, *validator_args):
            headers["ETag"] = etag
        return JSONResponse(result, headers=headers)
    if view == "summary":
        headers = {"Cache-Control": "private, no-cache"}
        if etag is not None and etag == await asyncio.to_thread(_compact_history_etag, *validator_args):
            headers["ETag"] = etag
        return JSONResponse(data, headers=headers)
    return JSONResponse(data)


@router.get("/api/sessions/{session_id}/messages/{ordinal}/process", response_model=MessageProcessResp)
async def get_session_message_process(
    lifecycle: SessionDomain,
    session_id: str,
    ordinal: int,
) -> MessageProcessResp:
    row = await asyncio.to_thread(_session, lifecycle, session_id)
    archive_path = row.get("archive_path")
    try:
        detail = await asyncio.to_thread(read_archive_message_process, archive_path, ordinal)
    except HistoryUnavailableError:
        raise _api_error(409, "history_unavailable", "历史消息暂时不可用，请稍后重试。")
    if detail is None:
        raise _not_found("未找到该消息的执行过程记录。")
    return MessageProcessResp(**detail)


@router.patch("/api/sessions/{session_id}")
async def update_session(
    request: Request, lifecycle: SessionDomain, session_id: str, req: SessionUpdate
) -> HubSession:
    changes = req.model_dump(exclude_unset=True)
    if changes.get("title") is None:
        changes.pop("title", None)
    if "theme_task" in changes:
        changes["theme_task"] = _normalize_theme_task(changes["theme_task"])
    try:
        row = await asyncio.to_thread(lifecycle.store.update, session_id, changes)
        if "theme_task" in changes:
            if changes["theme_task"] is None:
                from ..services import theme_task_runs
                await asyncio.to_thread(theme_task_runs.discard, session_id)
            await asyncio.to_thread(_sync_theme_schedule, request, session_id, row)
        return row
    except SessionNotFoundError:
        raise _not_found()


@router.put("/api/sessions/{session_id}/model")
async def update_session_model(
    lifecycle: SessionDomain, session_id: str, req: SessionModelUpdate
) -> HubSession:
    if req.llm_key is None and req.llm_index is None:
        return await _clear_session_llm_binding(lifecycle, session_id)
    if req.llm_key is not None and req.llm_index is not None:
        raise _api_error(400, "llm_conflict", "llm_key 与 llm_index 不能同时提交。")
    if req.llm_key is not None:
        key, index = req.llm_key, None
    else:
        try:
            from ..services.agent_service import get_agent_service
            from ..services.llm_registry import LlmRegistry
            # reload_and_snapshot re-execs mykey.py and rebuilds clients.
            entries = await asyncio.to_thread(
                LlmRegistry.reload_and_snapshot, get_agent_service().agent
            )
            key = dict((index, assignment) for assignment, index in entries).get(req.llm_index)
            if not key:
                raise LlmUnavailableError(f"llm index has no assignment: {req.llm_index}")
        except (LlmUnavailableError, LlmRegistryError) as exc:
            raise _api_error(409, "llm_unavailable", f"当前模型不可用，请重新选择。{exc}")
        index = req.llm_index
    try:
        return await asyncio.to_thread(
            lifecycle.store.update, session_id, {"llm_key": key, "llm_index": index}
        )
    except SessionNotFoundError:
        raise _not_found()


async def _clear_session_llm_binding(
    lifecycle: SessionLifecycle, session_id: str
) -> HubSession:
    try:
        return await asyncio.to_thread(
            lifecycle.store.update, session_id, {"llm_key": None, "llm_index": None}
        )
    except SessionNotFoundError:
        raise _not_found()


@router.post(
    "/api/sessions/{session_id}/runs",
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_unset=True,
)
async def submit_run(
    lifecycle: SessionDomain, session_id: str, req: RunSubmit
) -> SessionRuntimeResp:
    row = await asyncio.to_thread(_session, lifecycle, session_id)
    try:
        await asyncio.to_thread(validate_attachments, [a.model_dump() for a in req.attachments])
    except ValueError as exc:
        raise _api_error(422, "attachment_unavailable", str(exc))
    # LlmUnconfirmedError/AgentBusyError/SessionControlBusyError/
    # RuntimeRestoreError/LlmUnavailableError/LlmRegistryError all carry the
    # same-session serial-guard semantics and propagate to the app-level
    # mapper (409 with their stable codes).
    llm_key = lifecycle.effective_llm_key(row)
    # submit_stream may cold-start the runtime (birth lock + GA restore)
    # inside its admission critical section — worker thread, like every
    # other runtime touch in this file.
    state = await asyncio.to_thread(
        lifecycle.coordinator().submit,
        req.text,
        session_id=session_id,
        source=req.source,
        images=req.images,
        llm_key=llm_key,
    )
    await asyncio.to_thread(lifecycle.store.touch, session_id)
    return SessionRuntimePayload.from_state(state)


@router.post("/api/sessions/{session_id}/btw", response_model=BtwResp)
async def session_btw(lifecycle: SessionDomain, session_id: str, req: BtwReq):
    """Run a side question against the selected session runtime."""
    await asyncio.to_thread(_session, lifecycle, session_id)
    question = (req.text or "").strip()
    if not question:
        raise _api_error(400, "invalid_btw", "BTW 问题不能为空。")
    try:
        content = await asyncio.to_thread(
            lifecycle.coordinator().side_question, session_id, question
        )
        await asyncio.to_thread(lifecycle.store.touch, session_id)
        return BtwResp(ok=True, content=content)
    except (SessionControlBusyError, RuntimeRestoreError):
        # Explicit: the blanket catch below must not swallow these into
        # ok=False — they are 409 refusals (app-level mapper shapes).
        raise
    except Exception as exc:
        log.exception("session BTW failed for %s: %s", session_id, exc)
        return BtwResp(ok=False, error=str(exc))


@router.post("/api/sessions/{session_id}/rewind", response_model=RewindResp)
async def session_rewind(lifecycle: SessionDomain, session_id: str, req: RewindReq):
    """Exclusively rewind one session and its GA-native archive."""
    await asyncio.to_thread(_session, lifecycle, session_id)
    if not req.sid and req.n is None:
        raise _api_error(400, "invalid_rewind", "必须提供 sid 或 n。")
    try:
        result = await asyncio.to_thread(
            lifecycle.coordinator().rewind,
            session_id,
            sid=req.sid,
            n=req.n,
        )
    except ValueError as exc:
        raise _api_error(400, "invalid_rewind", str(exc))
    except RuntimeError as exc:
        raise _api_error(409, "rewind_unavailable", str(exc))
    await asyncio.to_thread(lifecycle.store.touch, session_id)
    return result


@router.get("/api/sessions/{session_id}/scheduled-chats")
async def list_scheduled_chats(
    lifecycle: SessionDomain, session_id: str
) -> ScheduledChatListResp:
    await asyncio.to_thread(_session, lifecycle, session_id)
    items = await asyncio.to_thread(lifecycle.scheduled_chats().list, session_id)
    return {"total": len(items), "items": items}


@router.post(
    "/api/sessions/{session_id}/scheduled-chats",
    status_code=status.HTTP_201_CREATED,
)
async def create_scheduled_chat(
    lifecycle: SessionDomain, session_id: str, req: ScheduledChatCreate
) -> ScheduledChatResp:
    await asyncio.to_thread(_session, lifecycle, session_id)
    now = time.time()
    if req.scheduled_for <= now:
        raise _api_error(422, "invalid_schedule", "定时时间必须晚于当前时间。")
    if req.scheduled_for > now + 48 * 60 * 60:
        raise _api_error(422, "invalid_schedule", "定时时间不能超过未来48小时。")
    try:
        return await asyncio.to_thread(
            lifecycle.scheduled_chats().create,
            session_id=session_id,
            text=req.text,
            images=req.images,
            attachments=[a.model_dump() for a in req.attachments],
            scheduled_for=req.scheduled_for,
        )
    except ValueError as exc:
        # Service-side guard; the route's own 422 checks above run first.
        raise _api_error(422, "invalid_schedule", str(exc))


@router.delete(
    "/api/sessions/{session_id}/scheduled-chats/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def cancel_scheduled_chat(
    lifecycle: SessionDomain, session_id: str, task_id: str
):
    await asyncio.to_thread(_session, lifecycle, session_id)
    try:
        # The service signals by exception (missing id -> KeyError, non-
        # pending -> ValueError); it never returns a falsy value.
        await asyncio.to_thread(lifecycle.scheduled_chats().cancel, session_id, task_id)
    except KeyError:
        raise _api_error(404, "scheduled_chat_not_found", "定时消息不存在。")
    except ValueError:
        raise _api_error(409, "not_cancellable", "定时消息不存在或已无法取消。")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/api/session-runtimes", response_model_exclude_unset=True)
async def list_session_runtimes(
    lifecycle: SessionDomain,
) -> dict[str, SessionRuntimeResp]:
    coordinator = lifecycle.coordinator()
    return {
        row["id"]: SessionRuntimePayload.from_state(
            coordinator.runtime_state(row["id"])
        )
        for row in await asyncio.to_thread(lifecycle.store.list)
    }


@router.get(
    "/api/sessions/{session_id}/runtime",
    response_model_exclude_unset=True,
)
async def get_runtime(lifecycle: SessionDomain, session_id: str) -> SessionRuntimeResp:
    await asyncio.to_thread(_session, lifecycle, session_id)
    return SessionRuntimePayload.from_state(
        lifecycle.coordinator().runtime_state(session_id)
    )


@router.post(
    "/api/sessions/{session_id}/abort",
    response_model_exclude_unset=True,
)
async def abort_run(lifecycle: SessionDomain, session_id: str) -> SessionRuntimeResp:
    await asyncio.to_thread(_session, lifecycle, session_id)
    coordinator = lifecycle.coordinator()
    current = coordinator.abort_if_current(session_id=session_id)
    log.info(
        "session_abort_requested session_id=%s status=%s run_id=%s stream_id=%s",
        session_id,
        current.status,
        current.run_id,
        current.stream_id,
    )
    return SessionRuntimePayload.from_state(current, ok=True)


def _session_event_frame(session_id: str, event: Event) -> dict | None:
    """Map only fully identified chat events owned by this session."""
    if not event.topic.startswith("chat:"):
        return None
    payload = event.payload
    if payload.get("session_id") != session_id:
        return None
    event_type = event.topic.split(":", 1)[1]
    # Rewind is a session-level archive mutation, not a run/stream event.  It
    # still carries an explicit session identity so other tabs can rehydrate
    # the same durable archive without weakening ordinary event isolation.
    if event_type != "rewound" and (
        not payload.get("run_id") or not payload.get("stream_id")
    ):
        return None
    return {
        **payload,
        "type": event_type,
        "event_id": event.event_id,
        "epoch": bus.epoch,
    }


@router.websocket("/ws/sessions/{session_id}")
async def session_events(ws: WebSocket, session_id: str):
    origin = ws.headers.get("origin")
    if not is_allowed_ui_origin(origin, ws.headers.get("host")):
        log.warning(
            "Rejected session WebSocket session_id=%s from origin %r",
            session_id,
            origin,
        )
        await ws.close(code=1008, reason="Forbidden origin")
        return
    # WebSocket routes get no HTTP dependency; the domain still comes from the
    # app that mounted this router. Resolved after the origin guard so an
    # untrusted socket is refused before any app state is read.
    lifecycle = session_lifecycle_of(ws.app)
    try:
        await asyncio.to_thread(_session, lifecycle, session_id)
    except HTTPException:
        await ws.close(code=4404, reason="session not found")
        return

    await ws.accept()

    raw_after = ws.query_params.get("after_event_id")
    client_epoch = ws.query_params.get("epoch")
    after_event_id, _ = parse_event_cursor(raw_after)

    connection_id = uuid.uuid4().hex
    subscription = await subscribe_with_cursor(bus, raw_after, prefix="chat:", epoch=client_epoch)
    log.info(
        "session_ws_connected session_id=%s ws_connection_id=%s "
        "resume_after=%s replay_count=%s boundary_event_id=%s",
        session_id, connection_id, after_event_id,
        len(subscription.replay), subscription.boundary_id,
    )

    compact = ws.query_params.get("view") == "compact"
    use_delta = not compact and ws.query_params.get("delta") == "1"
    delta_baselines: dict[str, str] = {}
    delta_turn_segs: dict[str, list[str]] = {}

    def _utf16_len(text: str) -> int:
        # Match JavaScript string.length (UTF-16 code units) so astral characters
        # such as tool-call markers ("🛠️") or emoji never cause base_len drift.
        return len(text.encode("utf-16-le")) // 2

    def _seed_delta_baselines(snapshot: dict[str, Any]) -> None:
        if not use_delta:
            return
        delta_baselines.clear()
        delta_turn_segs.clear()
        for item in snapshot.get("streams") or ():
            if not isinstance(item, dict):
                continue
            stream_id = item.get("stream_id")
            content = item.get("content")
            if isinstance(stream_id, str) and isinstance(content, str) and not item.get("done"):
                delta_baselines[stream_id] = content
                turn_segs = item.get("turn_segs")
                if isinstance(turn_segs, list):
                    delta_turn_segs[stream_id] = list(turn_segs)
        active = snapshot.get("active_message")
        if isinstance(active, dict):
            stream_id = active.get("stream_id")
            content = active.get("content")
            if (
                isinstance(stream_id, str)
                and isinstance(content, str)
                and not active.get("done")
                and stream_id not in delta_baselines
            ):
                delta_baselines[stream_id] = content
                turn_segs = active.get("turn_segs")
                if isinstance(turn_segs, list):
                    delta_turn_segs[stream_id] = list(turn_segs)

    def _encode_delta_frame(frame: dict[str, Any]) -> dict[str, Any]:
        if not use_delta:
            return frame
        ftype = frame.get("type")
        if ftype == "next":
            stream_id = frame.get("stream_id")
            content = frame.get("content")
            if isinstance(stream_id, str) and isinstance(content, str):
                prev = delta_baselines.get(stream_id)
                out = dict(frame)
                if prev is not None and content.startswith(prev):
                    out.pop("content", None)
                    out["delta"] = content[len(prev):]
                    out["base_len"] = _utf16_len(prev)
                    turn_segs = out.get("turn_segs")
                    if isinstance(turn_segs, list):
                        if delta_turn_segs.get(stream_id) == turn_segs:
                            out.pop("turn_segs", None)
                        else:
                            delta_turn_segs[stream_id] = list(turn_segs)
                else:
                    turn_segs = out.get("turn_segs")
                    if isinstance(turn_segs, list):
                        delta_turn_segs[stream_id] = list(turn_segs)
                delta_baselines[stream_id] = content
                return out
        elif ftype in ("done", "aborted"):
            stream_id = frame.get("stream_id")
            if isinstance(stream_id, str):
                delta_baselines.pop(stream_id, None)
                delta_turn_segs.pop(stream_id, None)
        elif ftype in ("reset", "resync_required"):
            delta_baselines.clear()
            delta_turn_segs.clear()
        return frame

    async def build_snapshot() -> dict[str, Any]:
        state, active_message = lifecycle.coordinator().session_snapshot(session_id)
        runtime_payload = _state_payload(state)
        snapshot = {
            "type": "snapshot",
            **runtime_payload,
            "runtime": runtime_payload,
            "streams": active_message.get("streams", []) if active_message else [],
            "active_message": ({k: v for k, v in active_message.items() if k != "streams"}
                               if active_message else None),
            "epoch": bus.epoch,
        }
        if compact:
            snapshot = await presentation_of(ws.app).progress(snapshot, session_id)
        return snapshot

    async def send_snapshot() -> None:
        snapshot = await build_snapshot()
        _seed_delta_baselines(snapshot)
        await ws.send_json(snapshot)

    try:
        if subscription.resync_reason is not None:
            log.warning(
                "session_ws_resync session_id=%s ws_connection_id=%s "
                "resume_after=%s resync_reason=%s",
                session_id, connection_id, after_event_id,
                subscription.resync_reason,
            )
            await ws.send_json({
                "type": "resync_required",
                "session_id": session_id,
                "reason": subscription.resync_reason,
                "epoch": bus.epoch,
            })

        # Replay first; a fresh baseline is required even for a valid cursor:
        # a transport cursor says nothing about whether the UI retained its view.
        if not compact and after_event_id is not None and subscription.resync_reason is None:
            for event in subscription.replay:
                frame = _session_event_frame(session_id, event)
                if frame is not None:
                    await ws.send_json(frame)
        await send_snapshot()

        await ws.send_json({
            "type": "replay_done",
            "session_id": session_id,
            "event_id": subscription.boundary_id,
            "epoch": bus.epoch,
        })
        log.info(
            "session_ws_replay session_id=%s ws_connection_id=%s "
            "resume_after=%s replay_count=%s boundary_event_id=%s source=%s",
            session_id, connection_id, after_event_id,
            len(subscription.replay), subscription.boundary_id,
            "snapshot" if after_event_id is None or subscription.resync_reason else "replay",
        )

        async def forward_events() -> None:
            compact_flush_task: asyncio.Task[None] | None = None
            compact_dirty = False
            compact_sending = False

            async def _flush_compact_later() -> None:
                nonlocal compact_flush_task, compact_dirty, compact_sending
                try:
                    while True:
                        await asyncio.sleep(0.06)
                        # Clear right before capturing so chat:next events that
                        # arrived during the debounce sleep fold into this frame,
                        # while any arriving during off-loop compact projection
                        # schedule one more coalesced pass instead of dropping.
                        compact_dirty = False
                        snapshot = await build_snapshot()
                        compact_sending = True
                        try:
                            await ws.send_json(snapshot)
                        finally:
                            compact_sending = False
                        if not compact_dirty:
                            break
                finally:
                    compact_flush_task = None

            try:
                async for event in subscription.live():
                    frame = _session_event_frame(session_id, event)
                    if frame is not None:
                        if compact:
                            if event.topic == "chat:next":
                                compact_dirty = True
                                if compact_flush_task is None:
                                    compact_flush_task = asyncio.create_task(_flush_compact_later())
                            else:
                                compact_dirty = False
                                if compact_flush_task is not None:
                                    if not compact_sending:
                                        compact_flush_task.cancel()
                                    try:
                                        await compact_flush_task
                                    except asyncio.CancelledError:
                                        pass
                                    compact_flush_task = None
                                await send_snapshot()
                        else:
                            await ws.send_json(_encode_delta_frame(frame))
            finally:
                if compact_flush_task is not None:
                    compact_flush_task.cancel()
                    try:
                        await compact_flush_task
                    except asyncio.CancelledError:
                        pass
            if subscription.live_resync_reason is not None:
                log.warning(
                    "session_ws_resync session_id=%s ws_connection_id=%s "
                    "resume_after=%s resync_reason=%s",
                    session_id, connection_id, subscription.boundary_id,
                    subscription.live_resync_reason,
                )
                await ws.send_json({
                    "type": "resync_required",
                    "session_id": session_id,
                    "reason": subscription.live_resync_reason,
                    "epoch": bus.epoch,
                })
                await ws.close(code=1013, reason="resync required")

        forward_task = asyncio.create_task(forward_events())
        try:
            while True:
                message = await ws.receive_json()
                if message.get("type") == "ping":
                    await ws.send_json({"type": "pong", "session_id": session_id})
        except WebSocketDisconnect:
            pass
        finally:
            forward_task.cancel()
            try:
                await forward_task
            except asyncio.CancelledError:
                pass
    finally:
        await subscription.close()
        log.info(
            "session_ws_disconnected session_id=%s ws_connection_id=%s",
            session_id, connection_id,
        )


@router.delete("/api/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(request: Request, lifecycle: SessionDomain, session_id: str):
    # Existence check only: get() raises SessionNotFoundError -> 404.
    try:
        await asyncio.to_thread(lifecycle.store.get, session_id)
    except SessionNotFoundError:
        raise _not_found()

    def _delete() -> None:
        lifecycle.store.delete(session_id)
        lifecycle.scheduled_chats().cancel_for_session(session_id)
        from ..services import theme_task_runs
        theme_task_runs.discard(session_id)
        _sync_theme_schedule(request, session_id, None)

    if lifecycle.peek_coordinator() is None:
        await asyncio.to_thread(_delete)
    else:
        # Go through the accessor so the shutdown admission gate applies
        # to delete like every other runtime-touching endpoint.  The mapper
        # turns AgentBusyError/SessionControlBusyError into 409s.
        # runtime.shutdown() joins worker threads — keep it off the loop.
        await asyncio.to_thread(
            lifecycle.coordinator().release_runtime,
            session_id,
            shutdown=lambda runtime: runtime.shutdown(),
            operation="delete",
            after_release=_delete,
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/api/sessions/{session_id}/theme-run", response_model=ThemeRunEnvelopeResp)
async def theme_run(lifecycle: SessionDomain, session_id: str) -> dict:
    await asyncio.to_thread(_session, lifecycle, session_id)
    from ..services import theme_task_runs
    coordinator = lifecycle.peek_coordinator()
    state = coordinator.runtime_state(session_id) if coordinator else None
    active_id = state.run_id if state and state.status in {"starting", "running", "aborting", "recovering"} else None
    return {"run": await asyncio.to_thread(theme_task_runs.get, session_id, active_id)}


@router.post("/api/sessions/{session_id}/theme-run", status_code=status.HTTP_202_ACCEPTED)
async def start_theme_run(lifecycle: SessionDomain, session_id: str, req: RunSubmit) -> SessionRuntimeResp:
    row = await asyncio.to_thread(_session, lifecycle, session_id)
    if not row.get("theme_task"):
        raise _api_error(409, "not_theme_task", "该会话不是主题任务。")
    key = str(row.get("llm_key") or "").strip()
    if not key:
        raise _api_error(409, "llm_unconfirmed", "请先在任务设置中选择执行模型。")
    return await submit_run(lifecycle, session_id, req)
