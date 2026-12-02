"""Pydantic request/response schemas for the web admin API."""
from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .services.conductor_vocabulary import REVIEW_NONE
from .services.session_runtime_status import STATUS_IDLE

if TYPE_CHECKING:  # SessionRuntimePayload.from_state annotation only
    from .services.session_coordinator import RuntimeState


class BtwReq(BaseModel):
    text: str = ""


class BtwResp(BaseModel):
    ok: bool
    content: str = ""
    error: str = ""


class AgentTitleReq(BaseModel):
    title: str = ""


class SetupCandidateResp(BaseModel):
    path: str
    valid: bool
    error: str | None = None


class SetupStatusResp(BaseModel):
    configured: bool
    ga_root: str | None
    python_path: str | None = None
    resolved_python: str | None = None
    resolved_python_source: str = ""
    admin_data: str
    candidates: list[SetupCandidateResp]


class LLMInfoResp(BaseModel):
    index: int
    key: str
    name: str
    current: bool
    preferred: bool = False
    kind: Literal["mixin", "single"] = "single"
    members: list[str] = Field(default_factory=list)
    active_member: str = ""
    in_mixin: bool = False
    model: str = ""
    api_base: str = ""
    api_key_masked: str = ""


class LLMListResp(BaseModel):
    llms: list[LLMInfoResp]


# ── application status ─────────────────────────────────────────────────────
class GlobalAgentStatus(BaseModel):
    is_running: bool
    llm_no: int
    llm_name: str
    llm_model: str
    last_reply_time: int
    queued_tasks: int
    history_lines: int
    current_title: str


class SchedulerRuntimeStatus(BaseModel):
    running: bool


class SchedulerDomainStatus(BaseModel):
    state: Literal["running", "stopped", "error"]
    schedule_count: int | None
    error: str | None


class IMAdapterStatus(BaseModel):
    """Status reported by a registered generic IM channel adapter."""

    id: str
    name: str
    running: bool = False
    state: str = "stopped"
    summary: str = ""
    error: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class IMStatusResp(BaseModel):
    """Read-only status of the generic IM adapter registry."""

    configured: bool = False
    adapters: list[IMAdapterStatus] = Field(default_factory=list)


class SchedulerDomainCount(BaseModel):
    schedule_count: int


class AppStatusResp(BaseModel):
    """Always-available application status contract.

    Optional fields are deliberately omitted rather than null in setup mode;
    use ``response_model_exclude_unset=True`` to preserve that compatibility.
    """

    model_config = {"extra": "forbid"}

    configured: bool
    ga_root: str | None
    python_path: str | None
    resolved_python: str | None
    resolved_python_source: str | None
    mode: Literal["setup"] | None = None
    agent: GlobalAgentStatus | None = None
    im: IMStatusResp | None = None
    autonomous: SchedulerDomainCount | None = None
    tasks: SchedulerDomainCount | None = None
    schedulers: dict[str, SchedulerRuntimeStatus | SchedulerDomainStatus] | None = None


# ── llm ──────────────────────────────────────────────────────────
class LLMSwitch(BaseModel):
    index: int


class ChatRetryConfigReq(BaseModel):
    enabled: bool = True
    max_attempts: int = Field(default=3, ge=0, le=5)
    scheduled_max_attempts: int = Field(default=6, ge=0, le=10)
    backoff_base_seconds: float = Field(default=2.0, ge=0.0, le=600.0)
    backoff_factor: float = Field(default=2.0, ge=1.0, le=10.0)
    backoff_max_seconds: float = Field(default=60.0, ge=0.0, le=600.0)
    scheduled_backoff_base_seconds: float = Field(default=5.0, ge=0.0, le=600.0)
    scheduled_backoff_max_seconds: float = Field(default=600.0, ge=0.0, le=600.0)


# ── rewind ───────────────────────────────────────────────────────
class RewindReq(BaseModel):
    """Rewind chat turns.

    Provide one of:
      - sid: stream_id of the turn to rewind back to (that turn + all later ones removed)
      - n:   number of most-recent turns to remove (1 = undo last turn)
    sid takes precedence if both provided.
    """
    sid: str | None = None
    n: int | None = Field(default=None, ge=1)


class RewindResp(BaseModel):
    removed_sids: list[str]
    kept: int
    history_lines: int
    removed_history_entries: int


# ── conversations ────────────────────────────────────────────────
class ConversationUpdate(BaseModel):
    title: str = Field(default="", max_length=200)

class ConversationSummaryResp(BaseModel):
    id: str
    title: str
    # Legacy native round count retained for existing clients.
    message_count: int
    dialogue_count: int | None = Field(description="Human inputs, excluding tools and automatic injections")
    turn_count: int | None = Field(description="Completed native Prompt/Response pairs, including tools and retries")
    last_user_preview: str
    original_user_preview: str
    # Archive file mtime (epoch seconds) — the listing's last-activity stamp.
    mtime: int
    # Hub session already owning this archive (None ⇒ importable). Drives the
    # listing's "open that session" vs "import as a new session" action.
    bound_session_id: str | None = None
    # Where this archive came from — the listing's source badge and filter.
    # Archives record no frontend identity, so "im" is the finest grain the
    # files support (see routes/conversations._conversation_source).
    source: Literal["session", "im", "local"]

class ConversationListResp(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[ConversationSummaryResp]

class ArchiveTurnsMixin(BaseModel):
    # Absent/null metadata leaves content as the sole legacy source.
    turn_segs: list[str] | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_archive_turns(cls, value: Any) -> Any:
        from .services.archive_turn_segments import valid_turn_segments
        if isinstance(value, dict):
            return {**value, "turn_segs": valid_turn_segments(value.get("turn_segs"), value.get("content", ""), value.get("role", "assistant"))}
        return value


class ConversationMessageResp(ArchiveTurnsMixin):
    role: Literal["user", "assistant"]
    content: str

class TranscriptOutlineItem(BaseModel):
    index: int
    ordinal: int
    label: str
    timestamp: str | None = None


class MessageProcessTurnResp(BaseModel):
    turn: int
    summary: str = ""
    content: str = ""
    rawContent: str | None = None


class MessageProcessResp(BaseModel):
    ordinal: int
    turns: list[MessageProcessTurnResp] = Field(default_factory=list)
    final_turn_index: int | None = None


class ConversationSummaryDetailResp(BaseModel):
    id: str
    title: str
    bound_session_id: str | None = None
    source: Literal["session", "im", "local"]
    revision: str | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0
    has_more: bool = False
    next_before: int | None = None
    next_after: int | None = None
    outline: list[TranscriptOutlineItem] | None = None


class ConversationDetailResp(BaseModel):
    id: str
    title: str
    messages: list[ConversationMessageResp]
    bound_session_id: str | None = None
    source: Literal["session", "im", "local"]

class ConversationMutationResp(BaseModel):
    ok: bool
    id: str

class ConversationUpdateResp(ConversationMutationResp):
    title: str

class ConversationRestoreReq(BaseModel):
    session_id: str = Field(min_length=1)

class ConversationRestoreResp(ConversationMutationResp):
    title: str
    restored_lines: int
    full: bool = True

class ConversationImportResp(BaseModel):
    """The session created for an imported archive copy."""

    ok: bool
    session_id: str
    title: str
    imported_lines: int

class ArchiveZipResp(BaseModel):
    name: str
    size: int
    mtime: int

class ArchiveZipListResp(BaseModel):
    zips: list[ArchiveZipResp]

class ArchiveZipEntryResp(BaseModel):
    name: str
    size: int
    date: tuple[int, int, int, int, int, int]

class ArchiveZipEntryListResp(BaseModel):
    entries: list[ArchiveZipEntryResp]


# ── memory ───────────────────────────────────────────────────────
class MemoryWriteReq(BaseModel):
    content: str
    # Decimal strings avoid losing nanosecond precision in JavaScript.
    # Both nullable fields are required so callers must acknowledge whether
    # the file existed when their editable snapshot was loaded.
    expected_mtime_ns: str | None = Field(pattern=r"^\d+$")
    expected_sha256: str | None = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_snapshot_pair(self) -> "MemoryWriteReq":
        if (self.expected_mtime_ns is None) != (self.expected_sha256 is None):
            raise ValueError("expected_mtime_ns and expected_sha256 must both be null or both be set")
        return self


class MemoryTextResp(BaseModel):
    content: str
    mtime_ns: str | None
    sha256: str | None


class MemoryWriteResp(BaseModel):
    ok: bool
    size: int
    mtime_ns: str
    sha256: str


class SOPItem(BaseModel):
    name: str
    size: int
    mtime: int


class SOPListResp(BaseModel):
    sops: list[SOPItem]


class SOPDetailResp(BaseModel):
    name: str
    content: str
    mtime_ns: str
    sha256: str


class SkillItem(BaseModel):
    path: str
    name: str
    size: int
    mtime: int


class SkillListResp(BaseModel):
    skills: list[SkillItem]
    count: int


class SkillDetailResp(BaseModel):
    path: str
    content: str


class SkillSearchMatch(BaseModel):
    line: int
    text: str


class SkillSearchHit(BaseModel):
    path: str
    matches: list[SkillSearchMatch]


class SkillSearchResp(BaseModel):
    hits: list[SkillSearchHit]
    scanned: int
    truncated: bool
    query: str


# ── autonomous ───────────────────────────────────────────────────
class ScheduleUpsert(BaseModel):
    id: str | None = None
    type: Literal["idle", "cron", "interval"]
    name: str = ""
    enabled: bool = True
    prompt: str | None = None
    idle_minutes: int | None = None
    cron: str | None = None
    interval_minutes: int | None = None


class AutonomousScheduleResp(BaseModel):
    id: str
    type: str
    enabled: bool
    prompt: str
    idle_minutes: int
    cron: str
    interval_minutes: int
    last_fired_at: int
    fire_count: int
    name: str


class AutonomousScheduleListResp(BaseModel):
    schedules: list[AutonomousScheduleResp]


class AutonomousMutationResp(BaseModel):
    ok: bool


class AutonomousTriggerResp(BaseModel):
    run_id: str
    stream_id: str


class AutonomousRunResp(BaseModel):
    id: str
    schedule_id: str
    fired_at: int
    prompt_preview: str
    report_paths: list[str] = Field(default_factory=list)
    note: str = ""


class AutonomousRunListResp(BaseModel):
    runs: list[AutonomousRunResp]


class AutonomousReportItem(BaseModel):
    name: str
    size: int
    mtime: int


class AutonomousReportListResp(BaseModel):
    reports: list[AutonomousReportItem]


class AutonomousReportDetailResp(BaseModel):
    name: str
    content: str


# ── sessions / projects / scheduled chats / runtimes ────────────

class SessionCreate(BaseModel):
    title: str = Field(default="", max_length=200)
    llm_key: str | None = Field(default=None, min_length=1, max_length=200)
    llm_index: int | None = Field(default=None, ge=0)

class ThemeTaskConfig(BaseModel):
    instruction: str = Field(min_length=1, max_length=20000)
    description: str = Field(default="", max_length=1000)


class ThemeRunResp(BaseModel):
    model_config = {"extra": "allow"}

    session_id: str
    run_id: str
    started_at: float
    finished_at: float | None = None
    turns: int = 0
    model_key: str | None = None
    model_name: str | None = None
    outcome: str | None = None
    report: str = ""
    interrupted: bool | None = None


class ThemeRunEnvelopeResp(BaseModel):
    run: ThemeRunResp | None = None


class TokenTotalsResp(BaseModel):
    requests: int = 0
    input: int = 0
    output: int = 0
    cache_create: int = 0
    cache_read: int = 0
    total: int = 0
    cache_hit_rate: float = 0.0


class TokenThreadStatsResp(TokenTotalsResp):
    thread: str
    title: str
    elapsed_seconds: float = 0.0
    updated_at: int = 0
    engine: Literal["ga", "anti"] | None = None


class TokenEngineBreakdownResp(BaseModel):
    ga: TokenTotalsResp = Field(default_factory=TokenTotalsResp)
    anti: TokenTotalsResp = Field(default_factory=TokenTotalsResp)


class TokenWeekStatsResp(TokenTotalsResp):
    week_start: str
    week_end: str


class TokenDayStatsResp(TokenTotalsResp):
    date: str


class TokenChannelStatsResp(BaseModel):
    available: bool = False
    all_time: TokenTotalsResp = Field(default_factory=TokenTotalsResp)
    current_week: TokenWeekStatsResp
    weeks: list[TokenWeekStatsResp] = Field(default_factory=list)
    days: list[TokenDayStatsResp] = Field(default_factory=list)


class TokenChannelsResp(BaseModel):
    ga: TokenChannelStatsResp
    anti: TokenChannelStatsResp


class TokenStatsResp(BaseModel):
    available: bool
    threads: list[TokenThreadStatsResp]
    totals: TokenTotalsResp
    timestamp: int
    all_time: TokenTotalsResp
    current_week: TokenWeekStatsResp
    weeks: list[TokenWeekStatsResp]
    days: list[TokenDayStatsResp]
    by_engine: TokenEngineBreakdownResp | None = None
    channels: TokenChannelsResp | None = None


class SessionUpdate(BaseModel):
    theme_task: ThemeTaskConfig | None = None
    title: str | None = Field(default=None, max_length=200)
    llm_key: str | None = Field(default=None, min_length=1, max_length=200)
    llm_index: int | None = Field(default=None, ge=0)

class SessionModelUpdate(BaseModel):
    llm_key: str | None = Field(default=None, min_length=1, max_length=200)
    llm_index: int | None = Field(default=None, ge=0)

class HubSession(BaseModel):
    theme_task: ThemeTaskConfig | None = None
    previous_theme_task: ThemeTaskConfig | None = None
    id: str
    title: str
    kind: str = "user"
    llm_key: str | None = None
    llm_index: int | None
    archive_path: str | None
    status: str = STATUS_IDLE
    project_name: str | None = None
    project_path: str | None = None
    created_at: str
    updated_at: str

class SessionListResp(BaseModel):
    total: int
    items: list[HubSession]

class ProjectItem(BaseModel):
    display_name: str | None = None
    name: str
    path: str
    last_used: int = 0
    mem_lines: int = 0
    memory_path: str | None = None
    source: str | None = None
    dangling: bool = False

class ProjectListResp(BaseModel):
    total: int
    items: list[ProjectItem]

class ProjectCreate(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    display_name: str | None = Field(default=None, max_length=100)

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("项目名称不能为空或包含控制字符")
        return value

class SessionProjectUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1, max_length=1000)

class AttachmentRef(BaseModel):
    path: str = Field(min_length=1, max_length=32768)
    name: str = Field(default="", max_length=1024)
    source: Literal["local_ref", "managed_upload"] = "managed_upload"
    size: int | None = Field(default=None, ge=0)

class RunSubmit(BaseModel):
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=256)
    text: str = Field(min_length=1)
    images: list[str] = Field(default_factory=list)
    source: str = Field(default="webui", min_length=1, max_length=50)

class ScheduledChatCreate(BaseModel):
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=256)
    text: str = Field(min_length=1)
    images: list[str] = Field(default_factory=list)
    scheduled_for: float

class ScheduledChatResp(BaseModel):
    attachments: list[AttachmentRef] = Field(default_factory=list)
    id: str
    session_id: str
    text: str
    images: list[str]
    scheduled_for: float
    created_at: float
    status: Literal["pending", "dispatching", "sent", "cancelled"]
    sent_at: float | None
    cancelled_at: float | None
    last_error: str | None
    retry_at: float | None

class ScheduledChatListResp(BaseModel):
    total: int
    items: list[ScheduledChatResp]

class SessionRuntimeResp(BaseModel):
    session_id: str
    status: str
    run_id: str | None
    stream_id: str | None
    completed_run_id: str | None = None
    outcome: Literal["completed", "cancelled", "failed"] | None = None
    error: str | None = None
    ok: bool | None = None

class SessionRuntimePayload(SessionRuntimeResp):
    @classmethod
    def from_state(
        cls, state: RuntimeState, *, ok: bool | None = None
    ) -> "SessionRuntimePayload":
        fields = {
            "session_id": state.session_id,
            "status": state.status,
            "run_id": state.run_id,
            "stream_id": state.stream_id,
            "completed_run_id": state.completed_run_id,
            "outcome": state.outcome,
        }
        if state.error is not None:
            fields["error"] = state.error
        if ok is not None:
            fields["ok"] = ok
        return cls(**fields)

class SessionMessageProjection(ArchiveTurnsMixin):
    id: str
    role: Literal["user", "assistant"]
    content: str
    ordinal: int
    timestamp: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    logical_id: str | None = None
    stream_id: str | None = None
    archive_generation: str | None = None
    outcome: Literal["completed", "cancelled", "failed"] | None = None
    summary_mode: bool = False
    final_ask_user: dict[str, Any] | None = None
    stopped: bool | None = None
    process_turns: list[dict[str, Any]] | None = None
    process_turn_count: int = 0

class SessionMessagesResp(BaseModel):
    session_id: str
    archive_bound: bool
    revision: str | None
    items: list[SessionMessageProjection]
    total: int = 0
    has_more: bool = False
    next_before: int | None = None
    next_after: int | None = None
    outline: list[TranscriptOutlineItem] | None = None

# ── scheduled tasks ──────────────────────────────────────────────
class TaskAgentExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["agent"] = "agent"
    llm_key: str | None = Field(default=None, max_length=256)


class TaskActionExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["action"] = "action"
    action_id: str = Field(min_length=1, max_length=64)
    args: dict[str, str] = Field(default_factory=dict, max_length=32)


TaskExecution = Annotated[TaskAgentExecution | TaskActionExecution, Field(discriminator="kind")]


class TaskActionParameterResp(BaseModel):
    label: str
    kind: Literal["text", "integer", "choice"]
    choices: list[str]


class TaskActionResp(BaseModel):
    id: str
    label: str
    parameters: dict[str, TaskActionParameterResp]
    timeout_seconds: int


class TaskActionListResp(BaseModel):
    actions: list[TaskActionResp]


class TaskScheduleUpsert(BaseModel):
    id: str | None = None
    type: Literal["cron", "interval"] = "cron"
    name: str = ""
    enabled: bool = True
    prompt: str = ""
    cron: str | None = None
    interval_minutes: int | None = None
    execution: TaskExecution = Field(default_factory=TaskAgentExecution)


class TaskScheduleResp(BaseModel):
    id: str
    type: str
    enabled: bool
    prompt: str
    cron: str
    interval_minutes: int
    last_fired_at: int
    execution: TaskExecution = Field(default_factory=TaskAgentExecution)
    fire_count: int
    name: str


class TaskScheduleListResp(BaseModel):
    schedules: list[TaskScheduleResp]


class TaskMutationResp(BaseModel):
    ok: bool


class TaskTriggerResp(BaseModel):
    run_id: str
    stream_id: str | None


class TaskRunResp(BaseModel):
    id: str
    task_id: str
    task_name: str
    fired_at: int
    stream_id: str
    finished_at: int
    status: str
    prompt_preview: str
    result_preview: str
    note: str
    has_result: bool = False
    execution_kind: Literal["agent", "action"] = "agent"
    llm_key: str | None = None
    exit_code: int | None = None


class TaskRunResultResp(BaseModel):
    result_text: str


class TaskRunListResp(BaseModel):
    runs: list[TaskRunResp]


# ── conductor ──────────────────────────────────────────────────────────────────
class ConductorChatIn(BaseModel):
    anti_project: str | None = Field(default=None, min_length=1, max_length=160)
    msg: str
    role: Literal["conductor", "system", "user"] = "conductor"
    # Supervisor messages keep the originating workflow explicit across HTTP
    # calls. ``final`` is only valid for the accepted delivery report.
    request_id: str | None = None
    final: bool = False
    # P0 idempotency: one id per logical admission; the engine replays the
    # first terminal response for a retried id. The hub mints one when absent.
    operation_id: str | None = Field(default=None, max_length=128)
    # Page-scoped override. None means fallback to persisted/global preference.
    llm_index: int | None = Field(default=None, ge=0)
    subagent_llm_index: int | None = Field(default=None, ge=0)
    subagent_model_policy: Literal["follow_main", "default", "locked"] | None = None


class ConductorDeliverable(BaseModel):
    """One declared output artifact (mirrors the engine's Contract B shape)."""

    path: str
    desc: str = ""


class ConductorManifestCheck(BaseModel):
    """One deterministic acceptance probe evaluated by the engine itself.

    Read-only probes plus fixed-template run checks (no arbitrary commands,
    no shell — mirrors the engine's ManifestCheck contract).
    """

    kind: Literal["path_exists", "file_contains", "python_compile",
                  "json_parse", "file_line_count", "file_hash"]
    path: str = ""
    contains: str = ""
    paths: list[str] = Field(default_factory=list, max_length=10)
    min_lines: int | None = Field(default=None, ge=0)
    max_lines: int | None = Field(default=None, ge=0)
    algorithm: Literal["sha256", "sha1"] | None = None
    expected: str = Field(default="", max_length=128)
    severity: Literal["blocking", "advisory"] = "blocking"
    timeout_seconds: int = Field(default=30, ge=1, le=120)


class ConductorStartSubagent(BaseModel):
    prompt: str
    request_id: str | None = None
    # P0 idempotency: a retried dispatch with the same id replays the first
    # answer instead of spawning a second worker. Hub mints one when absent.
    operation_id: str | None = Field(default=None, max_length=128)
    # Explicit per-dispatch request from the Conductor supervisor.
    llm_index: int | None = Field(default=None, ge=0)
    # Optional page configuration; omitted fields preserve service state.
    conductor_llm_index: int | None = Field(default=None, ge=0)
    subagent_llm_index: int | None = Field(default=None, ge=0)
    subagent_model_policy: Literal["follow_main", "default", "locked"] | None = None
    # Dispatch manifest (Contract B). The engine rejects dispatches without
    # goal/deliverables with 422; carrying the fields here lets the public
    # hub endpoint satisfy the real engine contract instead of failing it.
    goal: str | None = Field(default=None, max_length=5000)
    boundaries: list[str] = Field(default_factory=list, max_length=50)
    deliverables: list[ConductorDeliverable] = Field(default_factory=list, max_length=50)
    done_when: str | None = Field(default=None, max_length=5000)
    checks: list[ConductorManifestCheck] = Field(default_factory=list, max_length=50)


class ConductorStartReq(BaseModel):
    # Page-scoped selections. Omitted policy preserves the current service state.
    llm_index: int | None = Field(default=None, ge=0)
    subagent_llm_index: int | None = Field(default=None, ge=0)
    subagent_model_policy: Literal["follow_main", "default", "locked"] | None = None


class ConductorSubagentAction(BaseModel):
    action: Literal[
        "keyinfo", "input", "reply", "append", "message", "msg",
        "accept", "rework", "abort", "stop",
    ]
    msg: str = ""
    request_id: str | None = None
    # Accept escape hatch: the engine refuses plain accept while its
    # deterministic verification verdict is not clean; force is audited.
    force: bool = False
    expected_boot_id: str | None = Field(default=None, max_length=128)
    expected_generation: int | None = Field(default=None, ge=0)
    expected_command_revision: int | None = Field(default=None, ge=0)
    # P0 idempotency for actions that re-open or advance a worker (the
    # engine's own operation cache only covers chat/dispatch): the hub
    # replays the recorded response for a retried id instead of waking the
    # worker twice.
    operation_id: str | None = Field(default=None, max_length=128)
    # Used when input/reply resumes a stopped subagent.
    llm_index: int | None = Field(default=None, ge=0)
    conductor_llm_index: int | None = Field(default=None, ge=0)
    subagent_llm_index: int | None = Field(default=None, ge=0)
    subagent_model_policy: Literal["follow_main", "default", "locked"] | None = None


class ConductorTextResp(BaseModel):
    content: str


class ConductorChatMessage(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    role: str
    msg: str
    ts: int
    request_id: str | None = None
    kind: Literal["final", "error"] | None = None
    # Engine-authoritative final marker (D4); mirrors the gahub_app chat
    # item so hydrated history and live events share one shape.
    final: bool | None = None


class ConductorChatListResp(BaseModel):
    items: list[ConductorChatMessage]


class ConductorActivityEvent(BaseModel):
    """One durable row of the Conductor 动态 timeline.

    ``id`` is derived from the engine journal (epoch + seq), so a replay of the
    same event upserts rather than duplicating. The page keys live SSE rows and
    hydrated rows off this same value.
    """

    id: str
    request_id: str
    kind: str
    at: float
    atMs: int
    text: str
    worker_id: str | None = None


class ConductorActivityListResp(BaseModel):
    items: list[ConductorActivityEvent]
    # True when an older window exists before items[0].atMs.
    has_more: bool = False
    # False in legacy no-store mode, where the page must rely on live SSE.
    durable: bool = True


class ConductorSubagent(BaseModel):
    model_config = {"extra": "allow"}
    # extra=allow is deliberate: the hub list snapshot mirrors engine-only
    # fields (manifest, quality_checks, done_marker, ...) that the worker
    # dossier renders. Declared fields below are the required core.

    id: str
    prompt: str = ""
    reply: str
    status: str
    created_at: int = 0
    updated_at: int = 0
    review_status: str = REVIEW_NONE
    review_note: str = ""
    attempt: int = 1
    completed_at: int | None = None
    accepted_at: int | None = None
    generation: int = 0
    active_generation: int = 0
    command_revision: int = 0
    boot_id: str | None = None
    # Requested worker model index (engine-resolved; llm_fallback on the
    # dispatch response covers the degraded case). None for legacy snapshots.
    llm_index: int | None = None
    request_id: str | None = None
    # Hub-decided UI stage (conductor_vocabulary.subagent_stage); the page
    # maps it to label/tone instead of re-deriving tracker semantics.
    stage: str | None = None
    # Hub archive marker: the worker is no longer in the engine pool and its
    # detail comes from the persisted snapshot (read-only for the page).
    archived: bool = False
    # Mid-run progress anchors (2026-09-05): engine-evaluated checkpoints
    # {id, desc, check, status, reached_at, missed_at}. None = pre-milestone
    # engine snapshot.
    plan_milestones: list[dict] | None = None


class ConductorSubagentListResp(BaseModel):
    items: list[ConductorSubagent]
    boot_id: str | None = None
    snapshot_revision: int = -1


class ConductorWorkflowWorker(BaseModel):
    generation: int = 0
    state: Literal[
        "running", "pending", "accepted", "rejected", "timeout",
        "failed", "cancelled", "killed",
    ]


class ConductorWorkflow(BaseModel):
    request_id: str
    title: str | None = None
    admission_state: str = "admitted"
    boot_id: str | None = None
    status: Literal[
        "admitted", "supervising", "reworking", "awaiting_review",
        "completed", "failed", "cancelled", "killed",
    ]
    # None while the workflow can still recover; names the terminal
    # transition ("workflow_completed" / "workflow_failed") once closed.
    terminal_event: str | None = None
    # Hub-decided UI stage (conductor_workflow.workflow_stage): renders the
    # tracker's own judgement (aggregating / recoverable_failure / ...) so
    # the page never re-derives state-machine rules.
    stage: str | None = None
    subagents: dict[str, ConductorWorkflowWorker]
    created_at: float
    completed_at: float | None = None
    item: ConductorChatMessage | None = None
    phase: str | None = None
    error: str | None = None
    failed_agent_id: str | None = None


class ConductorWorkflowListResp(BaseModel):
    items: list[ConductorWorkflow]


class ConductorSubagentInstructionResp(BaseModel):
    model_config = {"extra": "allow"}

    id: str | None = None
    instruction: str | None = None


class ConductorSubagentActionResp(BaseModel):
    model_config = {"extra": "allow"}

    id: str | None = None
    status: str | None = None
    error: str | None = None


class ConductorLogItem(BaseModel):
    id: str
    ts: int
    event: str
    turn: int | None
    text: str


class ConductorLogResp(BaseModel):
    log: list[ConductorLogItem]


class ConductorSubagentCounts(BaseModel):
    running: int
    stopped: int


class ConductorStatusResp(BaseModel):
    started: bool
    stopping: bool
    admission_open: bool
    loop_alive: bool
    agent_alive: bool
    subagents: ConductorSubagentCounts
    chat_count: int
    # Automation-first review policy: clean deliveries skip human review.
    auto_accept: bool = True
    boot_id: str | None = None
    protocol_version: int | None = None
    capabilities: list[str] = Field(default_factory=list)
    path_policy: dict | None = None
    recovery: dict | None = None


class ConductorOperationResp(BaseModel):
    operation_id: str
    known: bool
    state: str | None = None
    result: dict | None = None
    request_id: str | None = None
    updated_at: float | None = None


class ConductorSettingsReq(BaseModel):
    auto_accept: bool


class ConductorLifecycleResp(ConductorStatusResp):
    ok: bool


# ── mykey ───────────────────────────────────────────────────────
class MyKeySession(BaseModel):
    model_config = {"extra": "allow"}

    var: str
    type: Literal["native_claude", "native_oai", "claude", "oai", "mixin"]
    fields: dict[str, Any]
    lineno: int | None = None
    end_lineno: int | None = None


class MyKeyStructured(BaseModel):
    model_config = {"extra": "allow"}

    sessions: list[MyKeySession]
    mixins: list[MyKeySession]
    globals: dict[str, Any]


class MyKeyDataResp(BaseModel):
    path: str
    exists: bool
    raw: str
    structured: MyKeyStructured
    mtime: int


class MyKeyWriteResp(BaseModel):
    ok: bool
    backup: str | None = None
    removed_mixin_references: int = 0
    llms: list[dict[str, Any]] = []
    warnings: list[str] = []
    structured: MyKeyStructured | None = None


class MyKeySessionTestResp(BaseModel):
    ok: bool
    error: str | None = None
    latency_ms: int | None = None
    preview: str | None = None
    model: str | None = None
    name: str | None = None


class MyKeyBackup(BaseModel):
    name: str
    mtime: int
    size: int


class MyKeyBackupListResp(BaseModel):
    backups: list[MyKeyBackup]


class MyKeyAutoSyncSettings(BaseModel):
    enabled: bool
    mode: Literal["auto", "notify"] | None = None


class MyKeySyncConfigReq(BaseModel):
    sync_url: str = ""


class MyKeySyncConfigResp(BaseModel):
    sync_url: str = ""
    effective_url: str = ""
    env_override: bool = False


class MyKeySyncKeyReq(BaseModel):
    sync_key: str = ""
    clear: bool = False


class MyKeySyncWriteKeyReq(BaseModel):
    write_token: str = ""
    clear: bool = False


class MyKeySyncKeyResp(BaseModel):
    key_configured: bool = False
    key_source: str = "none"
    key_preview: str = ""
    has_custom_key: bool = False
    has_builtin_key: bool = False
    write_key_configured: bool = False
    write_key_source: str = "none"
    write_key_preview: str = ""
    has_custom_write_key: bool = False
    can_upload: bool = False


class MyKeyOnboardingExportResp(BaseModel):
    code: str


class MyKeyOnboardingImportReq(BaseModel):
    code: str


class MyKeyOnboardingImportResp(BaseModel):
    config: MyKeySyncConfigResp
    key: MyKeySyncKeyResp


class MyKeySyncDiffItem(BaseModel):
    var: str
    type: str
    name: str
    model: str | None = None
    changed_fields: list[str] = Field(default_factory=list)


class MyKeySyncDiffSummary(BaseModel):
    added: list[MyKeySyncDiffItem] = Field(default_factory=list)
    removed: list[MyKeySyncDiffItem] = Field(default_factory=list)
    modified: list[MyKeySyncDiffItem] = Field(default_factory=list)
    unchanged_count: int = 0
    proxy_changed: bool = False


class MyKeySyncRemoteMeta(BaseModel):
    version: int
    ts: str | None = None
    size: int | None = None
    device: str | None = None
    client: str | None = None
    sha256_short: str | None = None
    etag: str | None = None


class MyKeySyncStatusResp(BaseModel):
    state: str
    in_sync: bool
    local_exists: bool
    local_sha256_short: str | None = None
    remote_exists: bool
    remote_meta: MyKeySyncRemoteMeta | None = None
    can_upload: bool = False
    latency_ms: int = 0
    origin: str | None = None
    request_id: str | None = None
    fetch_diff: MyKeySyncDiffSummary | None = None
    upload_diff: MyKeySyncDiffSummary | None = None


class MyKeySyncTestStep(BaseModel):
    id: str
    label: str
    ok: bool
    detail: str
    latency_ms: int | None = None
    origin: str | None = None
    request_id: str | None = None


class MyKeySyncTestResp(BaseModel):
    ok: bool
    remote_exists: bool | None = None
    remote_meta: MyKeySyncRemoteMeta | None = None
    can_upload: bool = False
    latency_ms: int | None = None
    origin: str | None = None
    request_id: str | None = None
    steps: list[MyKeySyncTestStep] = Field(default_factory=list)


class MyKeySyncUploadReq(BaseModel):
    expected_etag: str | None = None
    force: bool = False


class MyKeyAutoSyncStatus(BaseModel):
    enabled: bool
    mode: str = "auto"
    running: bool
    schedule: str
    next_check: str | None = None
    last_attempt_day: str | None = None
    last_checked: str | None = None
    last_updated: str | None = None
    result: str = "never"
    message: str = "尚未检查"


class MyKeySyncResultResp(BaseModel):
    ok: bool
    changed: bool | None = None
    action: str
    path: str
    returncode: int
    stdout: str
    stderr: str
    llms: list[dict[str, Any]] = []
    warnings: list[str] = []
    structured: MyKeyStructured | None = None


class MyKeyOpenResp(BaseModel):
    ok: bool
    path: str


# ── events / service panel / file reveal & upload ────────────────
class LogLinesResp(BaseModel):
    lines: list[str]
    file: str | None = None


class EventBusEnvelope(BaseModel):
    topic: str
    payload: dict[str, Any]
    ts: float


class EventRecentResp(BaseModel):
    events: list[EventBusEnvelope]


class ServicePanelItem(BaseModel):
    id: str
    name: str
    state: Literal["running", "ready", "stopped", "error"]
    summary: str
    href: str
    metrics: dict[str, Any]
    error: str | None
    activity: Literal["active", "standby", "inactive"]
    health: Literal["healthy", "attention", "unknown"]
    expected_running: bool


class ServicePanelResp(BaseModel):
    services: list[ServicePanelItem]
    timestamp: int


# Upload / local files
class RevealFileReq(BaseModel):
    path: str
    session_id: str | None = None
    engine: Literal["chat", "anti"] = "chat"
    mode: Literal["open", "folder", "parent"] = "open"


class ResolveFileReq(BaseModel):
    path: str
    session_id: str | None = None
    engine: Literal["chat", "anti"] = "chat"


class ResolveFileResp(BaseModel):
    raw: str
    resolved: str | None
    exists: bool
    is_dir: bool
    ambiguous: bool
    candidates: list[str] = Field(default_factory=list)
    incomplete: bool = False
    scope: str = ""


class UploadResp(BaseModel):
    file_id: str
    name: str
    path: str
    url: str
    mime: str
    size: int


class RevealFileResp(BaseModel):
    ok: bool
    path: str


# ── mykey raw editor ─────────────────────────────────────────────
class RawWriteReq(BaseModel):
    raw: str

class MyKeyMutationReq(BaseModel):
    action: Literal["create", "update", "rename", "duplicate", "delete", "proxy"]
    var: str | None = None
    new_var: str | None = None
    type: str | None = None
    fields: dict[str, Any] | None = None
    expected_raw: str | None = None

# ── preferences / setup ─────────────────────────────────

class NavPreference(BaseModel):
    id: str
    visible: bool

class NavPreferencesReq(BaseModel):
    preferences: list[NavPreference]

class NavPreferencesResp(BaseModel):
    configured: bool
    preferences: list[NavPreference]

class UiSettingsReq(BaseModel):
    settings: dict[str, str | None] = Field(default_factory=dict)

class UiSettingsResp(BaseModel):
    configured: bool
    settings: dict[str, str] = Field(default_factory=dict)

class SetupReq(BaseModel):
    ga_root: str
    python_path: str | None = None
