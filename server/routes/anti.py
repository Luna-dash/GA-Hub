"""Direct Antigravity (agy) ACP conversations, independent of the GA session engine.

Project workspaces and artifact directories reuse GA's registered workspace
table, while all Agy ACP sessions, approvals, profiles, and quota tracking run
directly inside GA-Hub without an external AntiCLI daemon.
"""
import asyncio
from collections.abc import Callable, Hashable
import contextvars
from dataclasses import asdict
import json
import threading
import time
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from ..origin_policy import is_allowed_ui_origin
from ..schemas_agy import (
    AgyAccountTier,
    AgyAcpCandidate,
    AgyAcpConfigResp,
    AgyAcpConfigUpdateReq,
    AgyAcpDiscoverReq,
    AgyAcpDiscoverResp,
    AgyAcpRecordedMeta,
    AgyCodeLoginState,
    AgyCodeLoginSubmit,
    AgyErrorResponse,
    AgyOrchestratorSettings,
    AgyOrchestratorUpdate,
    AgyProfile,
    AgyProfileCreate,
    AgyProfilePatch,
    AgyProfiles,
    AgyProfileUsageSnapshot,
    AntiAccountQuotaRow,
    AntiAccountUsage,
    AntiApprovalDecision,
    AntiApprovalPrompt,
    AntiApprovalQuestion,
    AntiArtifactContentResp,
    AntiArtifactItem,
    AntiBreakerResetReq,
    AntiCommandItem,
    AntiCommandList,
    AntiContextUpdate,
    AntiDaemonLogsResp,
    AntiDaemonStatus,
    AntiEvent,
    AntiFileReference,
    AntiMessageDelta,
    AntiModelItem,
    AntiModelList,
    AntiModelPricingOverride,
    AntiModelsConfigPatch,
    AntiModelsConfigResp,
    AntiOrchestratorPreset,
    AntiPermissionAllowlistResp,
    AntiProgressTranslateReq,
    AntiProgressTranslateResp,
    AntiQueueDispatchReq,
    AntiQueuedPromptItem,
    AntiQueueEnqueueReq,
    AntiQueueMoveReq,
    AntiQueuePromoteResp,
    AntiQueueStateResp,
    AntiQuestionOption,
    AntiQuotaPool,
    AntiQuotaRule,
    AntiRunActualModelUsage,
    AntiRunCreate,
    AntiRunModelUsage,
    AntiRunOutlineItem,
    AntiRunResp,
    AntiRunSteer,
    AntiRunsWindowResp,
    AntiRunUsage,
    AntiSessionApprovalDecision,
    AntiSessionCompactReq,
    AntiSessionCreate,
    AntiSessionPreferencesUpdate,
    AntiSessionRename,
    AntiSessionResp,
    AntiSessionTitle,
    AntiStep,
    AntiStepsUpdate,
    AntiStepUpdate,
    AntiSubagentItem,
    AntiTaskStep,
    AntiThoughtTranslateReq,
    AntiThoughtTranslateResp,
    AntiUsageModelBreakdown,
    AntiUsageStats,
    AntiWorkerItem,
    AntiWorkerList,
)
from ..services import agy_models, agy_profile, agy_usage, anti_engine, thought_translate
from ..services.agy_runtime import runtime as daemon
from ..services.agy_slow_lane import AgySlowLaneBusyError, AgySlowTaskLane
from ..services.anti_engine import AntiError, AntiSessions

_CURRENT_APP: contextvars.ContextVar[Any] = contextvars.ContextVar("anti_current_app", default=None)


async def _bind_request_app(request: Request) -> None:
    """Bind `request.app` to a contextvar on the event loop without altering OpenAPI schemas."""
    app = request.scope.get("app") if hasattr(request, "scope") else None
    _CURRENT_APP.set(app)


router = APIRouter(
    prefix="/api/anti",
    tags=["anti"],
    dependencies=[Depends(_bind_request_app)],
    responses={"default": {"model": AgyErrorResponse, "description": "Agy service error"}},
)
_T = TypeVar("_T")

_APP_SESSIONS_LOCK = threading.Lock()
_NO_APP_FALLBACK_SESSIONS: tuple[tuple[Any, Any], Any] | None = None
_FALLBACK_LANE_LOCK = threading.Lock()
_FALLBACK_LANE: AgySlowTaskLane | None = None


def _fallback_lane() -> AgySlowTaskLane:
    global _FALLBACK_LANE
    lane = _FALLBACK_LANE
    if lane is None:
        with _FALLBACK_LANE_LOCK:
            lane = _FALLBACK_LANE
            if lane is None:
                lane = _FALLBACK_LANE = AgySlowTaskLane()
    return lane


def _lane_for_request(request: Request | None) -> AgySlowTaskLane:
    if request is not None:
        app = request.scope.get("app") if hasattr(request, "scope") else None
        if app is not None:
            services = getattr(getattr(app, "state", None), "services", None)
            owned = getattr(services, "agy_slow_lane", None)
            if isinstance(owned, AgySlowTaskLane):
                return owned
    return _fallback_lane()


async def _optional_agy_lane(request: Request) -> AgySlowTaskLane:
    return _lane_for_request(request)


AgyLane = Annotated[AgySlowTaskLane | None, Depends(_optional_agy_lane)]


def _resolve_lane(lane_or_request: AgySlowTaskLane | Request | None) -> AgySlowTaskLane:
    if isinstance(lane_or_request, AgySlowTaskLane):
        return lane_or_request
    return _lane_for_request(lane_or_request)


async def _run_slow(
    lane_or_request: AgySlowTaskLane | Request | None,
    fn: Callable[..., _T],
    *args: Any,
    coalesce_key: Hashable | None = None,
    **kwargs: Any,
) -> _T:
    lane = _resolve_lane(lane_or_request)
    try:
        return await lane.run_slow(fn, *args, coalesce_key=coalesce_key, **kwargs)
    except AgySlowLaneBusyError as exc:
        raise HTTPException(503, exc.to_payload()) from exc
    except (AntiError, agy_profile.AgyProfileError) as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


async def _run_control(
    lane_or_request: AgySlowTaskLane | Request | None,
    fn: Callable[..., _T],
    *args: Any,
    **kwargs: Any,
) -> _T:
    lane = _resolve_lane(lane_or_request)
    try:
        return await lane.run_control(fn, *args, **kwargs)
    except AgySlowLaneBusyError as exc:
        raise HTTPException(503, exc.to_payload()) from exc
    except (AntiError, agy_profile.AgyProfileError) as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


def _get_sessions(request: Request | None = None) -> Any:
    """Resolve the `AppServices`-owned `AntiSessions` instance while preserving test monkeypatch seams."""
    global _NO_APP_FALLBACK_SESSIONS
    app = (
        request.scope.get("app")
        if request is not None and hasattr(request, "scope")
        else None
    ) or _CURRENT_APP.get()
    cache_key = (anti_engine._paths.ADMIN_DATA, anti_engine.default_runtime)

    if AntiSessions is not anti_engine.AntiSessions:
        if app is not None and hasattr(app, "state"):
            with _APP_SESSIONS_LOCK:
                cached = getattr(app.state, "_anti_patched_sessions", None)
                if cached is not None and cached[0] is AntiSessions and cached[1] == cache_key:
                    return cached[2]
                inst = AntiSessions()
                app.state._anti_patched_sessions = (AntiSessions, cache_key, inst)
                return inst
        return AntiSessions()

    if app is not None and hasattr(app, "state"):
        services = getattr(app.state, "services", None)
        if services is not None:
            owned = getattr(services, "agy_sessions", None)
            if isinstance(owned, anti_engine.AntiSessions) and (
                getattr(owned, "_explicit_db", False)
                or owned.db.resolve() == (anti_engine._paths.ADMIN_DATA / "anti_sessions.sqlite3").resolve()
            ):
                return owned
            get_or_create = getattr(services, "get_or_create_agy_sessions", None)
            if callable(get_or_create) and owned is None:
                return get_or_create(AntiSessions)
        with _APP_SESSIONS_LOCK:
            cached_app = getattr(app.state, "_anti_fallback_sessions", None)
            if cached_app is not None and cached_app[0] == cache_key:
                return cached_app[1]
            inst = AntiSessions()
            app.state._anti_fallback_sessions = (cache_key, inst)
            if services is not None and getattr(services, "agy_sessions", None) is None:
                services.agy_sessions = inst
            return inst

    with _APP_SESSIONS_LOCK:
        if _NO_APP_FALLBACK_SESSIONS is not None and _NO_APP_FALLBACK_SESSIONS[0] == cache_key:
            return _NO_APP_FALLBACK_SESSIONS[1]
        inst = AntiSessions()
        _NO_APP_FALLBACK_SESSIONS = (cache_key, inst)
        return inst


def _call(method, *args, **kwargs):
    try:
        return getattr(_get_sessions(), method)(*args, **kwargs)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


def _call_raw(method: str, *args: Any, **kwargs: Any) -> Any:
    return getattr(_get_sessions(), method)(*args, **kwargs)


def _require_action(request: Request, action: str, missing_detail: str) -> None:
    if not is_allowed_ui_origin(request.headers.get("origin"), request.headers.get("host")):
        raise HTTPException(403, "Untrusted UI origin")
    if request.headers.get("x-ga-hub-action") != action:
        raise HTTPException(403, missing_detail)


@router.get("/status", response_model=AntiDaemonStatus)
async def daemon_status(request: Request):
    verify = (
        request.headers.get("x-ga-hub-action") == "verify-anti-auth"
        and is_allowed_ui_origin(request.headers.get("origin"), request.headers.get("host"))
    )
    if verify:
        return await _run_slow(
            request,
            lambda: asdict(daemon.status(verify_auth=True)),
            coalesce_key=("daemon_status_verify",),
        )
    return await _run_control(request, lambda: asdict(daemon.status(verify_auth=False)))


@router.post("/start", response_model=AntiDaemonStatus)
async def start_daemon(request: Request):
    _require_action(request, "start-anti", "Missing Anti start action")
    return await _run_slow(request, lambda: asdict(daemon.start()), coalesce_key=("daemon_start",))


@router.post("/stop", response_model=AntiDaemonStatus)
async def stop_daemon(request: Request, force: bool = Query(default=False)):
    _require_action(request, "stop-anti", "Missing Anti stop action")

    def _stop() -> dict[str, Any]:
        if force:
            _get_sessions().force_cancel_all_active()
            return asdict(daemon.stop(force=True))
        return asdict(daemon.stop())

    return await _run_slow(request, _stop)


@router.post("/restart", response_model=AntiDaemonStatus)
async def restart_daemon(request: Request, force: bool = Query(default=False)):
    _require_action(request, "restart-anti", "Missing Anti restart action")
    if force:
        def _force_restart() -> dict[str, Any]:
            _get_sessions().force_cancel_all_active()
            return asdict(daemon.restart(force=True))

        return await _run_slow(request, _force_restart)
    return await _run_slow(request, lambda: asdict(daemon.restart()), coalesce_key=("daemon_restart",))


@router.get("/logs", response_model=AntiDaemonLogsResp)
async def daemon_logs(lines: int = Query(default=80, ge=1, le=500), lane: AgyLane = None):
    tail, log_path = await _run_control(lane, daemon.tail_logs, lines)
    return {"lines": tail, "log_path": log_path}


@router.get("/acp/config", response_model=AgyAcpConfigResp)
async def get_acp_config(lane: AgyLane = None):
    return await _run_slow(
        lane,
        lambda: agy_profile.get_agy_acp_config(probe=True),
        coalesce_key=("acp_config_probe",),
    )


@router.post("/acp/discover", response_model=AgyAcpDiscoverResp)
async def discover_acp_candidates(request: Request, body: AgyAcpDiscoverReq | None = None):
    _require_action(request, "manage-anti-gateway", "Missing Anti gateway action")
    auto_record = bool(body and body.auto_record)

    def _discover() -> dict[str, Any]:
        res = agy_profile.discover_and_record_agy_acp(auto_record=auto_record)
        if auto_record:
            daemon.invalidate_executable_cache()
            invalidate_cfg = getattr(daemon, "invalidate_runtime_config", None)
            if callable(invalidate_cfg):
                invalidate_cfg(recycle_idle=True)
        return res

    return await _run_slow(
        request,
        _discover,
        coalesce_key=None if auto_record else ("acp_discover_readonly",),
    )


@router.put("/acp/config", response_model=AgyAcpConfigResp)
def update_acp_config(body: AgyAcpConfigUpdateReq, request: Request):
    _require_action(request, "manage-anti-gateway", "Missing Anti gateway action")
    try:
        fields = body.model_fields_set
        kwargs: dict[str, Any] = {}
        if "agy_path" in fields:
            kwargs["agy_path"] = body.agy_path or ""
        if "auto_compact_override" in fields:
            kwargs["auto_compact_override"] = body.auto_compact_override or ""
        if "compact_idle_minutes" in fields:
            kwargs["compact_idle_minutes"] = body.compact_idle_minutes
        if "compact_cold_minutes" in fields:
            kwargs["compact_cold_minutes"] = body.compact_cold_minutes
        if "compact_idle_model" in fields:
            kwargs["compact_idle_model"] = body.compact_idle_model or ""
        if "compact_idle_auto" in fields:
            kwargs["compact_idle_auto"] = body.compact_idle_auto
        if "compact_idle_min_tokens" in fields:
            kwargs["compact_idle_min_tokens"] = body.compact_idle_min_tokens or ""
        res = agy_profile.save_agy_acp_config(**kwargs)
        if "agy_path" in fields:
            daemon.invalidate_executable_cache()
        invalidate_cfg = getattr(daemon, "invalidate_runtime_config", None)
        if callable(invalidate_cfg) and ("agy_path" in fields or "auto_compact_override" in fields):
            invalidate_cfg(recycle_idle=True)
        return res
    except (AntiError, agy_profile.AgyProfileError) as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.get("/workers", response_model=AntiWorkerList)
def daemon_workers():
    return {"items": _call("workers")}


def _resolve_target_profile(profile_id: str | None) -> str:
    active_id, profiles = agy_profile.snapshot()
    if isinstance(profile_id, str) and profile_id.strip():
        target = profile_id.strip()
        if not any(p.id == target for p in profiles):
            raise HTTPException(404, "找不到指定的 Agy 账号")
        return target
    return active_id


def _profile_action(request: Request) -> None:
    _require_action(request, "manage-agy-profiles", "Missing Agy profile action")


@router.get("/profiles", response_model=AgyProfiles, response_model_exclude_none=True)
def agy_profiles():
    try:
        active, profiles = agy_profile.snapshot_details()
        cooldowns = _get_sessions().ledger.active_cooldown_by_profile()
        for item in profiles:
            rem = cooldowns.get(item["id"])
            if rem:
                item["cooldown_seconds"] = rem
        return {
            "active": active,
            "profiles": profiles,
            "login_profile": daemon.active_login_profile(),
        }
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/profiles", response_model=AgyProfile, response_model_exclude_none=True)
def create_agy_profile(body: AgyProfileCreate, request: Request):
    _profile_action(request)
    try:
        return asdict(daemon.add_profile(body.name))
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/profiles/capture", response_model=AgyProfile, response_model_exclude_none=True)
def capture_agy_profile(body: AgyProfileCreate, request: Request):
    _profile_action(request)
    try:
        return asdict(daemon.capture_profile(body.name))
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/profiles/{profile_id}/switch", response_model=AgyProfiles, response_model_exclude_none=True)
def switch_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        daemon.switch_profile(profile_id)
        return agy_profiles()
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.patch("/profiles/{profile_id}", response_model=AgyProfile, response_model_exclude_none=True)
def rename_agy_profile(profile_id: str, body: AgyProfilePatch, request: Request):
    _profile_action(request)
    try:
        if body.name is None and "account_tier" not in body.model_fields_set:
            raise HTTPException(422, "请提供要修改的账号备注或档位")
        result: dict | None = None
        if body.name is not None:
            result = asdict(daemon.rename_profile(profile_id, body.name))
        if "account_tier" in body.model_fields_set:
            tier_val = body.account_tier.strip() if isinstance(body.account_tier, str) else None
            result = daemon.set_profile_tier(profile_id, tier_val or None)
        if result is None:
            raise HTTPException(404, "找不到 Agy 账号")
        return result
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.delete("/profiles/{profile_id}", status_code=204)
def delete_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        daemon.delete_profile(profile_id)
        sessions_svc = _get_sessions()
        sessions_svc.delete_profile_conversations(profile_id)
        sessions_svc.ledger.clear_quota_state(profile_id)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.get("/profiles/{profile_id}/orchestrator", response_model=AgyOrchestratorSettings)
def get_profile_orchestrator(profile_id: str):
    try:
        return agy_profile.get_orchestrator_settings(profile_id)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.patch("/profiles/{profile_id}/orchestrator", response_model=AgyOrchestratorSettings)
def update_profile_orchestrator(profile_id: str, body: AgyOrchestratorUpdate, request: Request):
    _profile_action(request)
    try:
        return daemon.set_profile_orchestrator(profile_id, planner=body.planner, executor=body.executor)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/profiles/{profile_id}/login", status_code=204)
async def login_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    await _run_slow(request, daemon.login_profile, profile_id)


@router.post("/profiles/{profile_id}/login/start", response_model=AgyCodeLoginState)
async def start_code_login(profile_id: str, request: Request):
    _profile_action(request)
    return await _run_slow(request, daemon.start_code_login, profile_id)


@router.get("/profiles/login/status/{flow_id}", response_model=AgyCodeLoginState)
async def code_login_status(flow_id: str, lane: AgyLane = None):
    return await _run_control(lane, daemon.code_login_status, flow_id)


@router.post("/profiles/login/submit/{flow_id}", response_model=AgyCodeLoginState)
async def submit_code_login(flow_id: str, body: AgyCodeLoginSubmit, request: Request):
    _profile_action(request)
    return await _run_slow(request, daemon.submit_code_login, flow_id, body.code)


@router.post("/profiles/login/cancel/{flow_id}", response_model=AgyCodeLoginState)
async def cancel_code_login(flow_id: str, request: Request):
    _profile_action(request)
    return await _run_control(request, daemon.cancel_code_login, flow_id)


@router.post("/profiles/{profile_id}/logout", response_model=AgyProfile, response_model_exclude_none=True)
def logout_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        res = daemon.clear_profile_credentials(profile_id)
        _get_sessions().ledger.clear_quota_state(profile_id)
        return res
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/account-usage", response_model=AntiAccountUsage, response_model_exclude_none=True)
async def check_account_usage(request: Request, profile_id: str | None = Query(default=None)):
    _require_action(request, "check-anti-usage", "Missing Anti usage action")
    target_id = await _run_control(request, _resolve_target_profile, profile_id)

    def _probe_and_record() -> AntiAccountUsage:
        report = agy_usage.probe_account_usage(target_id)
        parsed = AntiAccountUsage.model_validate(report)
        if parsed.rows:
            agy_profile.record_usage(
                target_id,
                parsed.state,
                [json.loads(row.model_dump_json()) for row in parsed.rows],
                account_tier=parsed.account_tier,
                account_tier_name=parsed.account_tier_name,
            )
        else:
            agy_profile.record_auth_state(target_id, parsed.state)
        return parsed

    try:
        return await _run_slow(
            request,
            _probe_and_record,
            coalesce_key=("account_usage", target_id),
        )
    except ValidationError as exc:
        raise HTTPException(502, "返回了无法识别的额度报告。") from exc


@router.get("/quota", response_model=list[AntiQuotaPool])
def gateway_quota(profile_id: str | None = Query(default=None)):
    try:
        target_id = _resolve_target_profile(profile_id)
        data = _get_sessions().ledger.quota_pools(profile_id=target_id)
        return [AntiQuotaPool.model_validate(item) for item in data]
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc
    except ValidationError as exc:
        raise HTTPException(502, "返回了无法识别的配额状态。") from exc


@router.post("/breaker/reset", status_code=204)
def reset_gateway_breaker(
    body: AntiBreakerResetReq,
    request: Request,
    profile_id: str | None = Query(default=None),
):
    _require_action(request, "manage-anti-gateway", "Missing Anti gateway action")
    try:
        target_id = _resolve_target_profile(profile_id or body.profile_id)
        _get_sessions().ledger.reset_breaker(body.model_group, profile_id=target_id)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.get("/stats", response_model=AntiUsageStats)
def gateway_stats(
    window_hours: int = Query(default=24, ge=0, le=8760),
    profile_id: str | None = Query(default=None),
    today: bool = Query(default=False),
    all_profiles: bool = Query(default=False),
):
    try:
        target_id = agy_profile.DEFAULT if all_profiles else _resolve_target_profile(profile_id)
        data = _get_sessions().ledger.stats(
            window_hours,
            profile_id=target_id,
            today=today,
            all_profiles=all_profiles,
        )
        return AntiUsageStats.model_validate(data)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc
    except ValidationError as exc:
        raise HTTPException(502, "返回了无法识别的统计信息。") from exc


@router.get("/models", response_model=AntiModelList, response_model_exclude_none=True)
async def models(profile_id: str | None = Query(default=None), lane: AgyLane = None):
    call_kwargs = {"profile_id": profile_id} if profile_id else {}
    return await _run_slow(
        lane,
        lambda: _call_raw("models", **call_kwargs),
        coalesce_key=("models", (profile_id or "").strip()),
    )


@router.post("/models/sync", response_model=AntiModelList, response_model_exclude_none=True)
async def sync_models(profile_id: str | None = Query(default=None), lane: AgyLane = None):
    call_kwargs = {"profile_id": profile_id} if profile_id else {}
    return await _run_slow(
        lane,
        lambda: _call_raw("sync_models", **call_kwargs),
        coalesce_key=("sync_models", (profile_id or "").strip()),
    )


@router.get("/models/config", response_model=AntiModelsConfigResp)
def models_config():
    return agy_models.public_config_view()


@router.patch("/models/config", response_model=AntiModelsConfigResp)
def update_models_config(body: AntiModelsConfigPatch, request: Request):
    _require_action(request, "manage-anti-gateway", "Missing Anti gateway action")
    agy_models.patch_user_config(
        auto_sync=body.auto_sync,
        schedule_hours=body.schedule_hours,
        hide_legacy_models=body.hide_legacy_models,
        default_model=body.default_model,
        default_effort=body.default_effort,
        allow_auto_fallback=body.allow_auto_fallback,
        aliases=body.aliases,
        quota_rules=[r.model_dump() for r in body.quota_rules] if body.quota_rules is not None else None,
        orchestrator_presets=[p.model_dump() for p in body.orchestrator_presets] if body.orchestrator_presets is not None else None,
        hidden_models=body.hidden_models,
        pricing_overrides=(
            {k: v.model_dump(exclude_none=True) for k, v in body.pricing_overrides.items()}
            if body.pricing_overrides is not None
            else None
        ),
    )
    return agy_models.public_config_view()


@router.get("/commands", response_model=AntiCommandList)
async def commands(profile_id: str | None = Query(default=None), lane: AgyLane = None):
    call_kwargs = {"profile_id": profile_id} if profile_id else {}
    return await _run_slow(
        lane,
        lambda: _call_raw("commands", **call_kwargs),
        coalesce_key=("commands", (profile_id or "").strip()),
    )


@router.get("/sessions", response_model=list[AntiSessionResp])
def sessions():
    return _call("list")


@router.post("/sessions", response_model=AntiSessionResp)
def create_session(body: AntiSessionCreate):
    return _call(
        "create",
        body.project,
        body.title,
        model=body.model,
        effort=body.effort,
        mode=body.mode,
        permission_mode=body.permission_mode,
    )


@router.patch("/sessions/{sid}", response_model=AntiSessionResp)
def rename_session(sid: str, body: AntiSessionRename):
    return _call("rename", sid, body.title)


@router.patch("/sessions/{sid}/preferences", response_model=AntiSessionResp)
def update_session_preferences(sid: str, body: AntiSessionPreferencesUpdate):
    return _call(
        "update_preferences",
        sid,
        model=body.model,
        effort=body.effort,
        mode=body.mode,
        permission_mode=body.permission_mode,
    )


@router.post("/sessions/{sid}/reset", response_model=AntiSessionResp)
async def reset_session(sid: str, force: bool = Query(default=False), lane: AgyLane = None):
    return await _run_control(
        lane,
        lambda: _call_raw("reset_runtime", sid, force=True) if force else _call_raw("reset_runtime", sid),
    )


@router.delete("/sessions/{sid}", status_code=204)
def delete_session(sid: str):
    _call("delete", sid)


@router.get("/sessions/{sid}/runs", response_model=list[AntiRunResp])
def runs(sid: str):
    return _call("history", sid)


@router.get("/sessions/{sid}/runs/window", response_model=AntiRunsWindowResp)
def runs_window(
    sid: str,
    before: int | None = Query(default=None, ge=0),
    start: int | None = Query(default=None, ge=0),
    limit: int = Query(default=80, ge=1, le=500),
    include_outline: bool = Query(default=True),
):
    return _call(
        "history_window",
        sid,
        before_index=before,
        start_index=start,
        limit=limit,
        include_outline=include_outline,
    )


@router.get("/sessions/{sid}/artifacts/{filename}", response_model=AntiArtifactContentResp)
def read_session_artifact(sid: str, filename: str):
    return _call("read_artifact", sid, filename)


@router.delete("/sessions/{sid}/grants", response_model=AntiSessionResp)
def clear_session_grants(sid: str, kind: str | None = Query(default=None)):
    return _call("clear_session_grants", sid, kind)


@router.post("/sessions/{sid}/compact", response_model=AntiRunResp)
def compact_session(sid: str, body: AntiSessionCompactReq | None = None):
    req = body or AntiSessionCompactReq()
    try:
        with daemon.submission() as profile_id:
            return _call(
                "compact",
                sid,
                profile_id=profile_id,
                model=req.model,
                effort=req.effort,
                mode=req.mode,
                permission_mode=req.permission_mode,
            )
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/sessions/{sid}/runs", response_model=AntiRunResp)
def submit_run(sid: str, body: AntiRunCreate):
    extra_orch = {
        k: v
        for k, v in (
            ("orchestrator_planner", body.orchestrator_planner),
            ("orchestrator_executor", body.orchestrator_executor),
        )
        if v is not None
    }
    try:
        with daemon.submission() as profile_id:
            return _call(
                "submit",
                sid,
                body.operation,
                body.prompt,
                body.model,
                body.effort,
                [(ref.id, ref.path) for ref in body.references],
                profile_id,
                [att.model_dump() for att in body.attachments],
                body.mode,
                body.permission_mode,
                **extra_orch,
            )
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.get("/sessions/{sid}/runs/{rid}", response_model=AntiRunResp)
def run(sid: str, rid: str):
    return _call("refresh", sid, rid)


@router.get("/sessions/{sid}/runs/{rid}/events", response_model_exclude_none=True)
def events(sid: str, rid: str, after: int = Query(default=0, ge=0)) -> list[AntiEvent]:
    return _call("events", sid, rid, after)


_SSE_WAIT_SLICE = 0.6
_SSE_KEEPALIVE_INTERVAL = 15.0


@router.get("/sessions/{sid}/runs/{rid}/events/stream")
async def events_stream(sid: str, rid: str, request: Request, after: int = Query(default=0, ge=0)):
    sessions_svc = _get_sessions()
    key = (sessions_svc._db_key, rid)
    initial_ver = anti_engine._EVENT_BUS.version(key)
    try:
        cursor, eph_cursor, initial_chunks, done = await asyncio.to_thread(
            sessions_svc.poll_stream_step, sid, rid, after, 0, skip_initial_ephemeral=(after > 0)
        )
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc

    async def iter_sse():
        cur, eph_cur, ver = cursor, eph_cursor, initial_ver
        last_emit = time.monotonic()
        for chunk in initial_chunks:
            yield chunk
            last_emit = time.monotonic()
        if done:
            yield "event: done\ndata: {}\n\n"
            return
        while not await request.is_disconnected():
            await anti_engine._EVENT_BUS.wait_async(
                key,
                _SSE_WAIT_SLICE,
                after_eph_seq=eph_cur,
                after_version=ver,
            )
            if await request.is_disconnected():
                return
            ver = anti_engine._EVENT_BUS.version(key)
            try:
                fast_step = sessions_svc.try_poll_stream_step_fast(sid, rid, cur, eph_cur)
                if fast_step is not None:
                    cur, eph_cur, chunks, finished = fast_step
                else:
                    cur, eph_cur, chunks, finished = await asyncio.to_thread(
                        sessions_svc.poll_stream_step, sid, rid, cur, eph_cur
                    )
            except AntiError:
                return
            if chunks:
                for chunk in chunks:
                    yield chunk
                last_emit = time.monotonic()
            elif not finished and (time.monotonic() - last_emit) >= _SSE_KEEPALIVE_INTERVAL:
                yield ": keepalive\n\n"
                last_emit = time.monotonic()
            if finished:
                yield "event: done\ndata: {}\n\n"
                return

    return StreamingResponse(iter_sse(), media_type="text/event-stream")


@router.post("/sessions/{sid}/runs/{rid}/cancel", response_model=AntiRunResp)
async def cancel(sid: str, rid: str, force: bool = Query(default=False), lane: AgyLane = None):
    return await _run_control(
        lane,
        lambda: _call_raw("cancel", sid, rid, force=True) if force else _call_raw("cancel", sid, rid),
    )


@router.post("/sessions/{sid}/runs/{rid}/steer", response_model=AntiRunResp)
def steer_run(sid: str, rid: str, body: AntiRunSteer):
    return _call(
        "steer",
        sid,
        rid,
        body.prompt,
        [(ref.id, ref.path) for ref in body.references],
        [att.model_dump() for att in body.attachments],
    )


@router.get("/permissions/allowlist", response_model=AntiPermissionAllowlistResp)
def get_permission_allowlist():
    try:
        return agy_profile.list_workspace_permission_allows()
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.delete("/permissions/allowlist", response_model=AntiPermissionAllowlistResp)
def delete_permission_allowlist(request: Request, rule: str | None = Query(default=None)):
    _require_action(request, "approve-agy", "Approval action header required")
    try:
        return agy_profile.remove_workspace_permission_allow(rule)
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.get("/sessions/{sid}/approvals", response_model=list[AntiApprovalPrompt])
async def list_session_approvals(sid: str, lane: AgyLane = None):
    return await _run_control(lane, _call_raw, "pending_approvals", sid)


@router.post("/sessions/{sid}/approvals/{approval_id}", response_model=list[AntiApprovalPrompt])
async def decide_session_approval(sid: str, approval_id: str, body: AntiSessionApprovalDecision, request: Request):
    _require_action(request, "approve-agy", "Approval action header required")
    return await _run_control(
        request,
        lambda: _call_raw("approve_session", sid, approval_id, body.decision, body.option_id, persist=body.persist),
    )


@router.post("/sessions/{sid}/runs/{rid}/approval", response_model=AntiRunResp)
async def approve(sid: str, rid: str, body: AntiApprovalDecision, request: Request):
    _require_action(request, "approve-agy", "Approval action header required")
    return await _run_control(
        request,
        lambda: _call_raw("approve", sid, rid, body.approval_id, body.decision, body.option_id, persist=body.persist),
    )


@router.get("/sessions/{sid}/queue", response_model=AntiQueueStateResp)
def get_queue(sid: str):
    return _call("queue_state", sid)


@router.post("/sessions/{sid}/queue", response_model=AntiQueueStateResp)
def enqueue_prompt(sid: str, body: AntiQueueEnqueueReq):
    return _call(
        "enqueue",
        sid,
        body.prompt,
        body.model,
        body.effort,
        [(ref.id, ref.path) for ref in body.references],
        [att.model_dump() for att in body.attachments],
        body.mode,
        body.permission_mode,
        body.orchestrator_planner,
        body.orchestrator_executor,
    )


@router.delete("/sessions/{sid}/queue", response_model=AntiQueueStateResp)
def clear_queue(sid: str):
    return _call("clear_queue", sid)


@router.delete("/sessions/{sid}/queue/{qid}", response_model=AntiQueueStateResp)
def remove_queued_prompt(sid: str, qid: str):
    return _call("remove_queued", sid, qid)


@router.post("/sessions/{sid}/queue/{qid}/move", response_model=AntiQueueStateResp)
def move_queued_prompt(sid: str, qid: str, body: AntiQueueMoveReq):
    return _call("move_queued", sid, qid, body.direction)


@router.post("/sessions/{sid}/queue/{qid}/steer", response_model=AntiQueuePromoteResp)
def steer_queued_prompt(sid: str, qid: str):
    return _call("steer_queued", sid, qid)


@router.post("/sessions/{sid}/queue/dispatch", response_model=AntiQueuePromoteResp)
def dispatch_queued_prompt(sid: str, body: AntiQueueDispatchReq | None = None):
    try:
        with daemon.submission() as profile_id:
            return _call(
                "dispatch_queued",
                sid,
                body.item_id if body else None,
                profile_id=profile_id,
            )
    except AntiError as exc:
        raise HTTPException(exc.status, exc.to_http_detail()) from exc


@router.post("/progress/translate", response_model=AntiProgressTranslateResp)
async def translate_progress(body: AntiProgressTranslateReq):
    translator = thought_translate.get_thought_translator()
    translations = await translator.translate_progress_batch(body.texts)
    return AntiProgressTranslateResp(translations=translations)


@router.post("/thoughts/translate", response_model=AntiThoughtTranslateResp)
async def translate_thought(body: AntiThoughtTranslateReq):
    translator = thought_translate.get_thought_translator()
    try:
        translation, cached = await translator.translate_text(body.text, body.mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc) or "思考翻译请求失败") from exc
    return AntiThoughtTranslateResp(mode=body.mode, translation=translation, cached=cached)


@router.post("/thoughts/translate/stream")
async def translate_thought_stream(body: AntiThoughtTranslateReq):
    translator = thought_translate.get_thought_translator()
    return StreamingResponse(
        translator.stream_sse(body.text, body.mode),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
