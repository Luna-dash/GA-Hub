"""Pydantic request/response schemas for the Agy (`/api/anti`) routes."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator

from .schemas import AttachmentRef
from .services import agy_models, thought_translate
from .services.agy_runtime import AntiAuthState, AntiDaemonState
from .services.anti_engine import DEFAULT_EFFORT, DEFAULT_MODEL


AntiSessionTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class AgyErrorDetail(BaseModel):
    """Machine-readable errors may carry additional operation-specific context."""

    model_config = {"extra": "allow"}
    code: str = Field(examples=["agy_service_busy", "agy_rate_limited", "agy_quota_exhausted"])
    detail: str
    retryable: bool | None = None
    retry_after: int | None = None


class AgyErrorResponse(BaseModel):
    detail: AgyErrorDetail | str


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
    default_orchestrator_presets: list[AntiOrchestratorPreset] = Field(
        default_factory=lambda: [AntiOrchestratorPreset(**p) for p in agy_models.DEFAULT_ORCHESTRATOR_PRESETS]
    )
    orchestrator_planner_families: list[str] = Field(default_factory=list)
    orchestrator_executor_families: list[str] = Field(default_factory=list)
    orchestrator_planner_model_map: dict[str, str] = Field(default_factory=dict)
    orchestrator_model_inferences: dict[str, str] = Field(default_factory=dict)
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


class AntiThoughtTranslateReq(BaseModel):
    model_config = {"extra": "forbid"}
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48000)]
    mode: thought_translate.ThoughtTranslateMode = "summary"


class AntiThoughtTranslateResp(BaseModel):
    mode: thought_translate.ThoughtTranslateMode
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
