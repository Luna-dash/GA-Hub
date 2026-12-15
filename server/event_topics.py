"""Hub-wide event-bus topic registry.

One home for every ``bus.publish`` topic so publishers cannot drift apart
silently ("chat:reset" was carried as an inline string in three separate
places). ``tests/test_event_topics.py`` statically scans ``server/`` and
fails on any publish-site topic literal that is not registered here, and on
registry entries nobody publishes (modeled on ``test_env_registry``).

Subscribe-side prefix filters (e.g. ``"chat:"``) and the frontend's own
topic lists are wire contracts, not registry members.
"""
from __future__ import annotations

# ── agent run lifecycle ─────────────────────────────────────────
AGENT_SUBMIT = "agent:submit"
AGENT_TURN = "agent:turn"
AGENT_DONE = "agent:done"
AGENT_TITLE = "agent:title"
AGENT_ABORT = "agent:abort"

# ── chat turn stream ────────────────────────────────────────────
CHAT_STARTED = "chat:started"
CHAT_HEARTBEAT = "chat:heartbeat"
CHAT_NEXT = "chat:next"
CHAT_DONE = "chat:done"
CHAT_ERROR = "chat:error"
CHAT_ABORTED = "chat:aborted"
CHAT_RESET = "chat:reset"
CHAT_RETRY = "chat:retry"
CHAT_RETRY_SCHEDULED = "chat:retry_scheduled"
CHAT_RETRY_EXHAUSTED = "chat:retry_exhausted"
CHAT_REWOUND = "chat:rewound"

# ── session runtime status ──────────────────────────────────────
SESSION_RUNTIME = "session:runtime"

# ── anti (agy) runtime status ───────────────────────────────────
ANTI_RUNTIME = "anti:runtime"

# ── IM adapter channel (generic extension point) ────────────────
IM_STARTED = "im:started"
IM_STOPPED = "im:stopped"
IM_MESSAGE = "im:message"
IM_STATUS = "im:status"

# ── scheduled task domain ───────────────────────────────────────
TASK_FIRED = "task:fired"
TASK_UPSERT = "task:upsert"
TASK_DELETE = "task:delete"
TASK_DONE = "task:done"
TASK_ERROR = "task:error"

# ── autonomous domain ───────────────────────────────────────────
AUTONOMOUS_FIRED = "autonomous:fired"
AUTONOMOUS_UPSERT = "autonomous:upsert"
AUTONOMOUS_DELETE = "autonomous:delete"
AUTONOMOUS_REPORT_SAVED = "autonomous:report_saved"

# ── dynamic sub-topic families ──────────────────────────────────
# Registered prefix families for f-string topics resolved at publish time.
# Currently empty; the scan test accepts any f-string topic under a listed prefix.
DYNAMIC_FAMILIES: tuple[str, ...] = ()
