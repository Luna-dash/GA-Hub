"""Direct Antigravity (agy) ACP conversations, independent of the GA session engine.

Project workspaces and artifact directories reuse GA's registered workspace
table, while all Agy ACP sessions, approvals, profiles, and quota tracking run
directly inside GA-Hub without an external AntiCLI daemon.
"""
import asyncio
from dataclasses import asdict
import json
import threading
import time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, ValidationError, model_validator

from ..origin_policy import is_allowed_ui_origin
from ..schemas import AttachmentRef
from ..services import agy_models, agy_profile, agy_usage, anti_engine, anti_profiles, thought_translate
from ..services.agy_runtime import AntiAuthState, AntiDaemonState, runtime as daemon
from ..services.anti_engine import DEFAULT_EFFORT, DEFAULT_MODEL, AntiError, AntiSessions
from ..services.agy_usage import AgyLedger

router = APIRouter(prefix="/api/anti", tags=["anti"])


AntiSessionTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class AntiDaemonStatus(BaseModel):
    state: AntiDaemonState
    detail: str | None = None
    agy_available: bool | None = None
    active_count: int | None = None
    auth_state: AntiAuthState | None = None
    managed: bool | None = None
    port: int | None = None
    version: str | None = None
    max_concurrency: int | None = None
    supports_steering: bool | None = None


class AntiSubagentItem(BaseModel):
    conversation_id: str
    role: str = ""
    type_name: str = ""
    state: Literal["working", "standby", "blocked"] = "standby"
    blocked_reason: str | None = None
    depth: int = 1
    parent_conversation_id: str | None = None
    latest_activity: str | None = None
    last_activity_at: float | None = None


class AntiWorkerItem(BaseModel):
    profile_id: str
    profile_name: str = ""
    session_id: str
    session_title: str = ""
    project: str = ""
    workspace: str
    pid: int | None = None
    alive: bool = False
    busy: bool = False
    state: Literal["running", "retiring", "idle", "stopped"] = "idle"
    active_run_id: str | None = None
    idle_seconds: int = 0
    idle_ttl: int = 0
    dirty: bool = False
    retired: bool = False
    exit_pending: bool = False
    subagent_state: Literal["none", "working", "standby", "blocked"] = "none"
    subagent_count: int = 0
    active_subagents: list[AntiSubagentItem] = Field(default_factory=list)
    pinned_reason: str | None = None
    background_watching: bool = False


class AntiWorkerList(BaseModel):
    items: list[AntiWorkerItem]


class AntiDaemonLogsResp(BaseModel):
    lines: list[str]
    log_path: str


class AgyAcpCandidate(BaseModel):
    path: str
    source: str
    exists: bool = True
    valid: bool = False
    version: str | None = None
    supports_steering: bool | None = None
    error: str | None = None


class AgyAcpRecordedMeta(BaseModel):
    version: str | None = None
    supports_steering: bool | None = None
    checked_at: str | None = None


class AgyAcpConfigResp(BaseModel):
    saved_path: str | None = None
    saved_exists: bool = True
    resolved_path: str | None = None
    resolved_source: str | None = None
    env_override: bool = False
    version: str | None = None
    supports_steering: bool | None = None
    recorded: AgyAcpRecordedMeta | None = None
    auto_compact_override: str | None = None
    effective_auto_compact_override: str | None = None
    auto_compact_env_override: bool = False
    compact_idle_minutes: int = 30
    compact_cold_minutes: int = 45
    compact_idle_model: str | None = None
    compact_idle_auto: bool = False
    compact_idle_min_tokens: str = "256K"


class AgyAcpDiscoverReq(BaseModel):
    auto_record: bool = False


class AgyAcpDiscoverResp(BaseModel):
    candidates: list[AgyAcpCandidate] = Field(default_factory=list)
    config: AgyAcpConfigResp


class AgyAcpConfigUpdateReq(BaseModel):
    agy_path: str | None = Field(default=None, max_length=4096)
    auto_compact_override: str | None = Field(default=None, max_length=64)
    compact_idle_minutes: int | None = Field(default=None, ge=1, le=1440)
    compact_cold_minutes: int | None = Field(default=None, ge=1, le=1440)
    compact_idle_model: str | None = Field(default=None, max_length=128)
    compact_idle_auto: bool | None = None
    compact_idle_min_tokens: str | None = Field(default=None, max_length=64)


class AntiAccountQuotaRow(BaseModel):
    model: str = Field(min_length=1, max_length=128)
    limit: str = Field(min_length=1, max_length=128)
    remaining_pct: float = Field(ge=0, le=100)
    resets_at: AwareDatetime | None = None


AgyAccountTier = Literal["ultra", "pro", "plus", "enterprise", "free"]


class AntiAccountUsage(BaseModel):
    state: Literal["authenticated", "login_required", "unverified"]
    rows: list[AntiAccountQuotaRow]
    detail: str | None = None
    account_tier: AgyAccountTier | None = None
    account_tier_name: str | None = None


class AntiModelItem(BaseModel):
    id: str
    display_name: str
    efforts: list[str] | None = None
    default_effort: str | None = None
    is_default: bool | None = None
    is_orchestrator: bool | None = None


class AntiModelList(BaseModel):
    items: list[AntiModelItem]
    synced_at: str | None = None
    next_sync_at: str | None = None
    stale: bool | None = None
    source: str | None = None
    filtered_legacy_count: int | None = None
    default_model: str | None = None
    default_effort: str | None = None


class AntiQuotaRule(BaseModel):
    pattern: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    group: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class AntiOrchestratorPreset(BaseModel):
    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    planner: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None
    executor: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None


class AntiModelPricingOverride(BaseModel):
    model_config = {"extra": "allow"}

    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] | None = None
    input: float | None = Field(default=None, ge=0.0)
    cache_read: float | None = Field(default=None, ge=0.0)
    cache_write: float | None = Field(default=None, ge=0.0)
    output: float | None = Field(default=None, ge=0.0)
    long_context_threshold: int | None = Field(default=None, ge=0)
    long_context_input: float | None = Field(default=None, ge=0.0)
    long_context_cache_read: float | None = Field(default=None, ge=0.0)
    long_context_cache_write: float | None = Field(default=None, ge=0.0)
    long_context_output: float | None = Field(default=None, ge=0.0)


class AntiModelsConfigResp(BaseModel):
    config_path: str
    auto_sync: bool = True
    schedule_hours: list[int] = Field(default_factory=lambda: [0, 6, 12, 18])
    hide_legacy_models: bool = True
    last_synced_at: str | None = None
    next_sync_at: str | None = None
    last_error: str | None = None
    default_model: str = DEFAULT_MODEL
    default_effort: str = DEFAULT_EFFORT
    allow_auto_fallback: bool = True
    aliases: dict[str, str] = Field(default_factory=dict)
    quota_rules: list[AntiQuotaRule] = Field(default_factory=list)
    orchestrator_presets: list[AntiOrchestratorPreset] = Field(
        default_factory=lambda: [AntiOrchestratorPreset(**p) for p in agy_models.DEFAULT_ORCHESTRATOR_PRESETS]
    )
    hidden_models: list[str] = Field(default_factory=list)
    pricing_overrides: dict[str, AntiModelPricingOverride] = Field(default_factory=dict)


class AntiModelsConfigPatch(BaseModel):
    auto_sync: bool | None = None
    schedule_hours: list[int] | None = None
    hide_legacy_models: bool | None = None
    default_model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] | None = None
    default_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    allow_auto_fallback: bool | None = None
    aliases: dict[str, str] | None = None
    quota_rules: list[AntiQuotaRule] | None = None
    orchestrator_presets: list[AntiOrchestratorPreset] | None = None
    hidden_models: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]] | None = None
    pricing_overrides: dict[str, AntiModelPricingOverride] | None = None


class AgyOrchestratorSettings(BaseModel):
    profile_id: str
    planner: str | None = None
    executor: str | None = None


class AgyOrchestratorUpdate(BaseModel):
    planner: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None
    executor: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None


class AntiCommandItem(BaseModel):
    name: str
    description: str | None = None
    hint: str | None = None


class AntiCommandList(BaseModel):
    items: list[AntiCommandItem]


class AntiQuestionOption(BaseModel):
    id: str
    label: str
    description: str | None = None


class AntiApprovalQuestion(BaseModel):
    question: str
    options: list[AntiQuestionOption] = Field(default_factory=list)


class AntiApprovalPrompt(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    title: str
    details: str
    prompt_type: Literal["approval", "question"] = "approval"
    tool_kind: str = "other"
    allow_always: bool = False
    security_warning: str | None = None
    command: str | None = None
    diff: str | None = None
    question: AntiApprovalQuestion | None = None
    source_subagent_id: str | None = None
    source_subagent_label: str | None = None
    persistable_rule: str | None = None


class AntiTaskStep(BaseModel):
    title: str
    status: Literal["pending", "in_progress", "done", "skipped", "failed"] = "pending"


class AntiArtifactItem(BaseModel):
    name: str
    path: str
    size: int = 0
    updated_at: str | None = None


class AntiArtifactContentResp(BaseModel):
    name: str
    path: str
    content: str
    truncated: bool = False
    updated_at: str | None = None


class AntiSessionResp(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    project: str
    title: str
    workspace: str
    updated_at: str | None = None
    active_run_id: str | None = None
    completed_run_id: str | None = None
    last_outcome: Literal["completed", "cancelled", "failed"] | None = None
    last_error: str | None = None
    has_conversation: bool | None = None
    acp_connected: bool | None = None
    profile_id: str | None = None
    model: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    mode: Literal["plan", "accept-edits"] | None = None
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] | None = None
    grants: list[str] = Field(default_factory=list)
    queued_count: int | None = None
    subagent_state: Literal["none", "working", "standby", "blocked"] | None = None
    subagent_count: int | None = None
    active_subagents: list[AntiSubagentItem] = Field(default_factory=list)
    background_watching: bool | None = None
    pending_approvals: list[AntiApprovalPrompt] = Field(default_factory=list)
    task_steps: list[AntiTaskStep] = Field(default_factory=list)
    task_focus: str | None = None
    context_used: int | None = None
    context_size: int | None = None
    artifacts: list[AntiArtifactItem] = Field(default_factory=list)
    engine: Literal["anti"] = "anti"


class AntiRunModelUsage(BaseModel):
    model_config = {"extra": "allow"}

    model: str
    display_name: str
    role: str = "model"
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    thinking_tokens: int = 0
    estimated_cost_usd: float = 0.0
    pricing_source: str = "catalog"


class AntiRunActualModelUsage(BaseModel):
    model_config = {"extra": "allow"}

    model: str
    model_enum: str | None = None
    role: str = "model"
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    thinking_tokens: int = 0
    matches_requested: bool | None = None


class AntiRunUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    thinking_tokens: int = 0
    model_calls: int | None = None
    generation_ms: int | None = None
    tokens_per_sec: float | None = None
    avg_ttft_ms: int | None = None
    ttft_samples: int | None = None
    estimated_cost_usd: float | None = None
    model_breakdown: list[AntiRunModelUsage] | None = None
    actual_model: str | None = None
    actual_model_enum: str | None = None
    actual_models: list[AntiRunActualModelUsage] | None = None
    context_before_tokens: int | None = None
    context_after_tokens: int | None = None


class AntiFileReference(BaseModel):
    id: Annotated[int, Field(gt=0, le=9007199254740991)]
    path: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class AntiRunResp(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    status: str
    operation: str
    prompt: str
    answer: str | None = None
    error: str | None = None
    error_detail: str | None = None
    model: str | None = None
    effort: str | None = None
    effective_model: str | None = None
    fallback_notice: str | None = None
    mode: Literal["plan", "accept-edits"] = "accept-edits"
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] = "full-access"
    approval: AntiApprovalPrompt | None = None
    usage: AntiRunUsage | None = None
    references: list[AntiFileReference] = Field(default_factory=list)
    attachments: list[AttachmentRef] = Field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None
    progress_messages: list[str] = Field(default_factory=list)
    artifacts: list[AntiArtifactItem] = Field(default_factory=list)


class AntiRunOutlineItem(BaseModel):
    index: int
    id: str
    prompt_snippet: str = ""
    status: str
    started_at: str | None = None


class AntiRunsWindowResp(BaseModel):
    total: int
    start: int
    end: int
    has_more_before: bool = False
    has_more_after: bool = False
    runs: list[AntiRunResp] = Field(default_factory=list)
    outline: list[AntiRunOutlineItem] | None = None


class AntiSessionCreate(BaseModel):
    project: Annotated[str, StringConstraints(min_length=1, max_length=160)]
    title: AntiSessionTitle | None = None
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]*$")] | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    mode: Literal["plan", "accept-edits"] = "accept-edits"
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] | None = None


class AntiSessionRename(BaseModel):
    title: AntiSessionTitle


class AntiSessionPreferencesUpdate(BaseModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]*$")] | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    mode: Literal["plan", "accept-edits"] | None = None
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] | None = None

    @model_validator(mode="after")
    def _require_any(self) -> "AntiSessionPreferencesUpdate":
        if self.model is None and self.effort is None and self.mode is None and self.permission_mode is None:
            raise ValueError("至少需要更新一项会话偏好")
        return self


class AntiRunCreate(BaseModel):
    operation: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
    prompt: Annotated[str, StringConstraints(max_length=24000)] = ""
    model: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]*$")] | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    references: list[AntiFileReference] = Field(default_factory=list, max_length=8)
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=256)
    mode: Literal["plan", "accept-edits"] | None = None
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] | None = None
    orchestrator_planner: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None
    orchestrator_executor: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None

    @model_validator(mode="after")
    def _require_input(self) -> "AntiRunCreate":
        if not (self.prompt.strip() or self.references or self.attachments):
            raise ValueError("请输入内容或添加附件")
        return self


class AntiSessionCompactReq(BaseModel):
    model: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]*$")] | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    mode: Literal["plan", "accept-edits"] | None = None
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] | None = None


class AntiRunSteer(BaseModel):
    prompt: Annotated[str, StringConstraints(max_length=24000)] = ""
    references: list[AntiFileReference] = Field(default_factory=list, max_length=8)
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def _require_input(self) -> "AntiRunSteer":
        if not (self.prompt.strip() or self.references or self.attachments):
            raise ValueError("请输入内容或添加附件")
        return self


class AntiQueuedPromptItem(BaseModel):
    id: str
    session_id: str
    position: int
    prompt: str
    model: str | None = None
    effort: str | None = None
    references: list[AntiFileReference] = Field(default_factory=list)
    attachments: list[AttachmentRef] = Field(default_factory=list)
    mode: Literal["plan", "accept-edits"] = "accept-edits"
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] = "full-access"
    orchestrator_planner: str | None = None
    orchestrator_executor: str | None = None
    created_at: str


class AntiQueueStateResp(BaseModel):
    items: list[AntiQueuedPromptItem] = Field(default_factory=list)
    paused: bool = False
    pause_reason: str | None = None


class AntiQueueEnqueueReq(BaseModel):
    prompt: Annotated[str, StringConstraints(max_length=24000)] = ""
    model: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]*$")] | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    references: list[AntiFileReference] = Field(default_factory=list, max_length=8)
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=256)
    mode: Literal["plan", "accept-edits"] | None = None
    permission_mode: Literal["approval-required", "auto-accept-edits", "full-access"] | None = None
    orchestrator_planner: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None
    orchestrator_executor: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] | None = None

    @model_validator(mode="after")
    def _require_input(self) -> "AntiQueueEnqueueReq":
        if not (self.prompt.strip() or self.references or self.attachments):
            raise ValueError("请输入内容或添加附件")
        return self


class AntiQueueMoveReq(BaseModel):
    direction: Literal["up", "down", "top"]


class AntiQueueDispatchReq(BaseModel):
    item_id: str | None = None


class AntiQueuePromoteResp(BaseModel):
    run: AntiRunResp
    queue: AntiQueueStateResp


class AntiStep(BaseModel):
    index: int
    kind: str
    state: str | None = None
    tool: str | None = None
    duration_seconds: float | None = None
    text_delta: str | None = None
    detail: str | None = None
    command: str | None = None
    cwd: str | None = None
    output: str | None = None
    exit_code: int | None = None
    diff: str | None = None
    diff_omitted: bool | None = None
    image_path: str | None = None
    wait_kind: str | None = None
    wait_until: float | None = None
    thought_ticker: list[str] | None = None
    thought_summary: str | None = None


class AntiMessageDelta(BaseModel):
    seq: int
    type: Literal["message.delta"]
    text: str
    step: AntiStep | None = None


class AntiStepUpdate(BaseModel):
    seq: int
    type: Literal["step.update"]
    step: AntiStep


class AntiStepsUpdate(BaseModel):
    seq: int
    type: Literal["steps.update"]
    steps: list[AntiTaskStep] = Field(default_factory=list)
    focus: str | None = None


class AntiContextUpdate(BaseModel):
    seq: int
    type: Literal["context.update"]
    used: int
    size: int


AntiEvent = Annotated[AntiMessageDelta | AntiStepUpdate | AntiStepsUpdate | AntiContextUpdate, Field(discriminator="type")]


_SESSIONS_SINGLETON_LOCK = threading.Lock()
_SESSIONS_SINGLETON: tuple[tuple[Any, Any], Any] | None = None


def _get_sessions() -> Any:
    """Reuse a process-wide AntiSessions instance in production while respecting test monkeypatches."""
    global _SESSIONS_SINGLETON
    if AntiSessions is not anti_engine.AntiSessions:
        return AntiSessions()
    cache_key = (anti_engine._paths.ADMIN_DATA, anti_engine.default_runtime)
    with _SESSIONS_SINGLETON_LOCK:
        if _SESSIONS_SINGLETON is not None and _SESSIONS_SINGLETON[0] == cache_key:
            return _SESSIONS_SINGLETON[1]
        inst = AntiSessions()
        _SESSIONS_SINGLETON = (cache_key, inst)
        return inst


def _call(method, *args, **kwargs):
    try:
        return getattr(_get_sessions(), method)(*args, **kwargs)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def _require_action(request: Request, action: str, missing_detail: str) -> None:
    if not is_allowed_ui_origin(request.headers.get("origin"), request.headers.get("host")):
        raise HTTPException(403, "Untrusted UI origin")
    if request.headers.get("x-ga-hub-action") != action:
        raise HTTPException(403, missing_detail)


@router.get("/status", response_model=AntiDaemonStatus)
def daemon_status(request: Request):
    verify = (
        request.headers.get("x-ga-hub-action") == "verify-anti-auth"
        and is_allowed_ui_origin(request.headers.get("origin"), request.headers.get("host"))
    )
    try:
        return asdict(daemon.status(verify_auth=verify))
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/start", response_model=AntiDaemonStatus)
def start_daemon(request: Request):
    _require_action(request, "start-anti", "Missing Anti start action")
    try:
        return asdict(daemon.start())
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/stop", response_model=AntiDaemonStatus)
def stop_daemon(request: Request, force: bool = Query(default=False)):
    _require_action(request, "stop-anti", "Missing Anti stop action")
    try:
        if force:
            _get_sessions().force_cancel_all_active()
            return asdict(daemon.stop(force=True))
        return asdict(daemon.stop())
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/restart", response_model=AntiDaemonStatus)
def restart_daemon(request: Request, force: bool = Query(default=False)):
    _require_action(request, "restart-anti", "Missing Anti restart action")
    try:
        if force:
            _get_sessions().force_cancel_all_active()
            return asdict(daemon.restart(force=True))
        return asdict(daemon.restart())
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/logs", response_model=AntiDaemonLogsResp)
def daemon_logs(lines: int = Query(default=80, ge=1, le=500)):
    tail, log_path = daemon.tail_logs(lines)
    return {"lines": tail, "log_path": log_path}


@router.get("/acp/config", response_model=AgyAcpConfigResp)
def get_acp_config():
    try:
        return agy_profile.get_agy_acp_config(probe=True)
    except (AntiError, agy_profile.AgyProfileError) as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/acp/discover", response_model=AgyAcpDiscoverResp)
def discover_acp_candidates(request: Request, body: AgyAcpDiscoverReq | None = None):
    _require_action(request, "manage-anti-gateway", "Missing Anti gateway action")
    try:
        res = agy_profile.discover_and_record_agy_acp(auto_record=bool(body and body.auto_record))
        if body and body.auto_record:
            daemon.invalidate_executable_cache()
            invalidate_cfg = getattr(daemon, "invalidate_runtime_config", None)
            if callable(invalidate_cfg):
                invalidate_cfg(recycle_idle=True)
        return res
    except (AntiError, agy_profile.AgyProfileError) as exc:
        raise HTTPException(exc.status, str(exc)) from exc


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
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/workers", response_model=AntiWorkerList)
def daemon_workers():
    return {"items": _call("workers")}


class AgyProfileUsageSnapshot(BaseModel):
    checked_at: str
    min_remaining_pct: float | None = None
    rows: list[AntiAccountQuotaRow] = Field(default_factory=list)


class AgyProfile(BaseModel):
    id: str
    name: str
    has_credentials: bool | None = None
    auth_state: str | None = None
    account_tier: AgyAccountTier | None = None
    account_tier_name: str | None = None
    usage: AgyProfileUsageSnapshot | None = None
    cooldown_seconds: int | None = None


class AgyProfiles(BaseModel):
    active: str
    profiles: list[AgyProfile]
    login_profile: str | None = None


class AgyProfileCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class AgyProfilePatch(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None = None
    account_tier: AgyAccountTier | Literal[""] | None = None


class AgyCodeLoginState(BaseModel):
    flow_id: str
    profile_id: str
    phase: str
    authorization_url: str | None = None
    error: str | None = None


class AgyCodeLoginSubmit(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16384)]


class AntiUsageModelBreakdown(BaseModel):
    model: str
    display_name: str
    runs: int = 0
    calls: int = 0
    roles: list[str] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    thinking_tokens: int = 0
    estimated_cost_usd: float = 0.0


class AntiUsageStats(BaseModel):
    window_hours: int
    total_runs: int = 0
    success_runs: int = 0
    active_runs: int = 0
    failed_runs: int = 0
    rate_limited_runs: int = 0
    total_tokens: int = 0
    model_calls: int = 0
    tokens_per_sec: float = 0.0
    cache_hit_ratio: float = 0.0
    estimated_cost_usd: float = 0.0
    by_model: list[AntiUsageModelBreakdown] = Field(default_factory=list)


class AntiQuotaPool(BaseModel):
    model_config = {"extra": "allow"}

    model_group: str
    display_name: str
    status: str
    cooldown_remaining_seconds: int = 0
    window_5h_pct: float | None = None
    window_7d_pct: float | None = None
    calibrated_remaining_pct: float | None = None
    estimated_cost_7d_usd: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_pool(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "model_group" not in normalized and "group" in normalized:
            normalized["model_group"] = normalized["group"]
        if "cooldown_remaining_seconds" not in normalized and "cooldown_remaining_sec" in normalized:
            normalized["cooldown_remaining_seconds"] = normalized["cooldown_remaining_sec"]
        raw_status = normalized.get("status")
        if raw_status == "COOLDOWN":
            normalized["status"] = "cooling_down"
        elif raw_status == "OK":
            normalized["status"] = "normal"
        return normalized


class AntiBreakerResetReq(BaseModel):
    model_group: str | None = Field(default=None, max_length=64)
    profile_id: str | None = Field(default=None, max_length=64)


class AntiQuotaCalibrateReq(BaseModel):
    model_group: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    remaining_pct: float = Field(ge=0, le=100)
    note: str | None = Field(default=None, max_length=200)
    profile_id: str | None = Field(default=None, max_length=64)


def _resolve_target_profile(profile_id: str | None) -> str:
    active_id, profiles = anti_profiles.snapshot()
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
        active, profiles = anti_profiles.snapshot_details()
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
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles", response_model=AgyProfile, response_model_exclude_none=True)
def create_agy_profile(body: AgyProfileCreate, request: Request):
    _profile_action(request)
    try:
        return asdict(daemon.add_profile(body.name))
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/capture", response_model=AgyProfile, response_model_exclude_none=True)
def capture_agy_profile(body: AgyProfileCreate, request: Request):
    _profile_action(request)
    try:
        return asdict(daemon.capture_profile(body.name))
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/{profile_id}/switch", response_model=AgyProfiles, response_model_exclude_none=True)
def switch_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        daemon.switch_profile(profile_id)
        return agy_profiles()
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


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
        raise HTTPException(exc.status, str(exc)) from exc


@router.delete("/profiles/{profile_id}", status_code=204)
def delete_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        daemon.delete_profile(profile_id)
        sessions_svc = _get_sessions()
        sessions_svc.delete_profile_conversations(profile_id)
        sessions_svc.ledger.delete_profile(profile_id)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/profiles/{profile_id}/orchestrator", response_model=AgyOrchestratorSettings)
def get_profile_orchestrator(profile_id: str):
    try:
        return agy_profile.get_orchestrator_settings(profile_id)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.patch("/profiles/{profile_id}/orchestrator", response_model=AgyOrchestratorSettings)
def update_profile_orchestrator(profile_id: str, body: AgyOrchestratorUpdate, request: Request):
    _profile_action(request)
    try:
        return daemon.set_profile_orchestrator(profile_id, planner=body.planner, executor=body.executor)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/{profile_id}/login", status_code=204)
def login_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        daemon.login_profile(profile_id)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/{profile_id}/login/start", response_model=AgyCodeLoginState)
def start_code_login(profile_id: str, request: Request):
    _profile_action(request)
    try:
        return daemon.start_code_login(profile_id)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/profiles/login/status/{flow_id}", response_model=AgyCodeLoginState)
def code_login_status(flow_id: str):
    try:
        return daemon.code_login_status(flow_id)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/login/submit/{flow_id}", response_model=AgyCodeLoginState)
def submit_code_login(flow_id: str, body: AgyCodeLoginSubmit, request: Request):
    _profile_action(request)
    try:
        return daemon.submit_code_login(flow_id, body.code)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/login/cancel/{flow_id}", response_model=AgyCodeLoginState)
def cancel_code_login(flow_id: str, request: Request):
    _profile_action(request)
    try:
        return daemon.cancel_code_login(flow_id)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/profiles/{profile_id}/logout", response_model=AgyProfile, response_model_exclude_none=True)
def logout_agy_profile(profile_id: str, request: Request):
    _profile_action(request)
    try:
        res = daemon.clear_profile_credentials(profile_id)
        _get_sessions().ledger.clear_quota_state(profile_id)
        return res
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/account-usage", response_model=AntiAccountUsage, response_model_exclude_none=True)
def check_account_usage(request: Request, profile_id: str | None = Query(default=None)):
    _require_action(request, "check-anti-usage", "Missing Anti usage action")
    try:
        target_id = _resolve_target_profile(profile_id)
        report = agy_usage.probe_account_usage(target_id)
        parsed = AntiAccountUsage.model_validate(report)
        if parsed.rows:
            anti_profiles.record_usage(
                target_id,
                parsed.state,
                [json.loads(row.model_dump_json()) for row in parsed.rows],
                account_tier=parsed.account_tier,
                account_tier_name=parsed.account_tier_name,
            )
        else:
            anti_profiles.record_auth_state(target_id, parsed.state)
        return parsed
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(502, "返回了无法识别的额度报告。") from exc


@router.get("/quota", response_model=list[AntiQuotaPool])
def gateway_quota(profile_id: str | None = Query(default=None)):
    try:
        target_id = _resolve_target_profile(profile_id)
        data = _get_sessions().ledger.quota_pools(profile_id=target_id)
        return [AntiQuotaPool.model_validate(item) for item in data]
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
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
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/quota/calibrate", response_model=AntiQuotaPool)
def calibrate_gateway_quota(
    body: AntiQuotaCalibrateReq,
    request: Request,
    profile_id: str | None = Query(default=None),
):
    _require_action(request, "manage-anti-gateway", "Missing Anti gateway action")
    try:
        target_id = _resolve_target_profile(profile_id or body.profile_id)
        data = _get_sessions().ledger.calibrate_quota(body.model_group, body.remaining_pct, body.note, profile_id=target_id)
        return AntiQuotaPool.model_validate(data)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(502, "返回了无法识别的校准结果。") from exc


@router.get("/stats", response_model=AntiUsageStats)
def gateway_stats(
    window_hours: int = Query(default=24, ge=0, le=8760),
    profile_id: str | None = Query(default=None),
    today: bool = Query(default=False),
):
    try:
        target_id = _resolve_target_profile(profile_id)
        data = _get_sessions().ledger.stats(window_hours, profile_id=target_id, today=today)
        return AntiUsageStats.model_validate(data)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(502, "返回了无法识别的统计信息。") from exc


@router.get("/models", response_model=AntiModelList, response_model_exclude_none=True)
def models(profile_id: str | None = Query(default=None)):
    return _call("models", profile_id=profile_id) if profile_id else _call("models")


@router.post("/models/sync", response_model=AntiModelList, response_model_exclude_none=True)
def sync_models(profile_id: str | None = Query(default=None)):
    return _call("sync_models", profile_id=profile_id) if profile_id else _call("sync_models")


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
def commands(profile_id: str | None = Query(default=None)):
    return _call("commands", profile_id=profile_id) if profile_id else _call("commands")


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
def reset_session(sid: str, force: bool = Query(default=False)):
    return _call("reset_runtime", sid, force=True) if force else _call("reset_runtime", sid)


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
        raise HTTPException(exc.status, str(exc)) from exc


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
        raise HTTPException(exc.status, str(exc)) from exc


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
        raise HTTPException(exc.status, str(exc)) from exc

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
def cancel(sid: str, rid: str, force: bool = Query(default=False)):
    return _call("cancel", sid, rid, force=True) if force else _call("cancel", sid, rid)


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


class AntiApprovalDecision(BaseModel):
    model_config = {"extra": "forbid"}
    approval_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    decision: Literal["allow", "allow_always", "reject", "cancel"]
    option_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    persist: bool = False


class AntiSessionApprovalDecision(BaseModel):
    model_config = {"extra": "forbid"}
    decision: Literal["allow", "allow_always", "reject", "cancel"]
    option_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    persist: bool = False


class AntiPermissionAllowlistResp(BaseModel):
    rules: list[str] = Field(default_factory=list)
    settings_path: str | None = None


@router.get("/permissions/allowlist", response_model=AntiPermissionAllowlistResp)
def get_permission_allowlist():
    try:
        return agy_profile.list_workspace_permission_allows()
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.delete("/permissions/allowlist", response_model=AntiPermissionAllowlistResp)
def delete_permission_allowlist(request: Request, rule: str | None = Query(default=None)):
    _require_action(request, "approve-agy", "Approval action header required")
    try:
        return agy_profile.remove_workspace_permission_allow(rule)
    except AntiError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/sessions/{sid}/approvals", response_model=list[AntiApprovalPrompt])
def list_session_approvals(sid: str):
    return _call("pending_approvals", sid)


@router.post("/sessions/{sid}/approvals/{approval_id}", response_model=list[AntiApprovalPrompt])
def decide_session_approval(sid: str, approval_id: str, body: AntiSessionApprovalDecision, request: Request):
    _require_action(request, "approve-agy", "Approval action header required")
    return _call("approve_session", sid, approval_id, body.decision, body.option_id, persist=body.persist)


@router.post("/sessions/{sid}/runs/{rid}/approval", response_model=AntiRunResp)
def approve(sid: str, rid: str, body: AntiApprovalDecision, request: Request):
    _require_action(request, "approve-agy", "Approval action header required")
    return _call("approve", sid, rid, body.approval_id, body.decision, body.option_id, persist=body.persist)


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
        raise HTTPException(exc.status, str(exc)) from exc


class AntiThoughtTranslateReq(BaseModel):
    model_config = {"extra": "forbid"}
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48000)]
    mode: thought_translate.ThoughtTranslateMode = "summary"


class AntiThoughtTranslateJsonReq(BaseModel):
    model_config = {"extra": "forbid"}
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48000)]
    mode: Literal["summary", "ticker", "progress"] = "summary"


class AntiThoughtTranslateResp(BaseModel):
    mode: Literal["summary", "ticker", "progress"]
    translation: str
    cached: bool = False


class AntiProgressTranslateReq(BaseModel):
    model_config = {"extra": "forbid"}
    texts: Annotated[
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]],
        Field(min_length=1, max_length=40),
    ]


class AntiProgressTranslateResp(BaseModel):
    translations: dict[str, str] = Field(default_factory=dict)


@router.post("/progress/translate", response_model=AntiProgressTranslateResp)
async def translate_progress(body: AntiProgressTranslateReq):
    translator = thought_translate.get_thought_translator()
    translations = await translator.translate_progress_batch(body.texts)
    return AntiProgressTranslateResp(translations=translations)


@router.post("/thoughts/translate", response_model=AntiThoughtTranslateResp)
async def translate_thought(body: AntiThoughtTranslateJsonReq):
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
