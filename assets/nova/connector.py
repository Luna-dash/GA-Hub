"""Cross-platform GA-Hub Nova connector."""
import argparse
import asyncio
import base64
from collections import deque
import contextlib
import hashlib
import json
import os
import random
import re
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import zlib

import aiohttp
from aiohttp import web, WSMsgType
try:
    import win32cred
    import win32timezone  # pywin32: CredRead implicitly converts LastWritten
except ImportError:
    win32cred = None
    win32timezone = None

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import gateway

STATE = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'GAHubNova'
CRED_PREFIX = 'GAHub.Nova.'
ARTIFACT_ROOTS = None  # Set by the desktop host; standalone keeps legacy roots.
CLOUD_PROXY_GETTER = None  # Optional callable returning proxy URL or None.


def _resolve_cloud_proxy():
    if callable(CLOUD_PROXY_GETTER):
        try:
            proxy = CLOUD_PROXY_GETTER()
            return proxy or None
        except Exception:
            return None
    return None

CONNECTOR_VERSION = '2.2.0'
PROTOCOL_VERSION = 2
FRAME_MAGIC = b'NV'
FRAME_REQ_CHUNK = 1
FRAME_RESP_CHUNK = 2
FLAG_GZIP = 1
CHUNKED_UPLOAD_SIZE = 512 * 1024
CHUNKED_UPLOAD_MAX_CHUNK = 1024 * 1024
CHUNKED_UPLOAD_TTL = 900
CAPABILITIES = (
    'binary',
    'credit_flow',
    'gzip',
    'extended_transfers',
    'image_previews',
    'agy_stream',
    'agy_acp_v2',
    'agy_acp_v3',
    'control_events',
    'token_rotate',
    'graceful_drain',
    'resumable_upload',
)


class ConnectorDiagnostics:
    """In-memory ring buffer and runtime counters for local Nova diagnostics."""

    def __init__(self, max_events: int = 50):
        self.protocol = None
        self.capabilities = []
        self.credential_backend = None
        self.active_http = 0
        self.active_ws = 0
        self.reconnect_count = 0
        self.bytes_in = 0
        self.bytes_out = 0
        self.events = deque(maxlen=max_events)

    def record(self, event: str, detail: str = '', level: str = 'info') -> None:
        self.events.append({
            'ts': round(time.time(), 2),
            'level': level,
            'event': event,
            'detail': str(detail)[:160],
        })

    def snapshot(self) -> dict:
        return {
            'protocol': self.protocol,
            'capabilities': list(self.capabilities),
            'credential_backend': self.credential_backend,
            'active_http': self.active_http,
            'active_ws': self.active_ws,
            'reconnect_count': self.reconnect_count,
            'bytes_in': self.bytes_in,
            'bytes_out': self.bytes_out,
            'events': list(self.events),
        }


class ConnectorAuthError(RuntimeError):
    pass


class ConnectorConflictError(RuntimeError):
    pass


def pack_frame(frame_type: int, rid_hex: str, payload: bytes, flags: int = 0) -> bytes:
    return FRAME_MAGIC + bytes((frame_type, flags)) + bytes.fromhex(rid_hex) + payload


def unpack_frame(raw: bytes) -> tuple[int, int, str, bytes]:
    if len(raw) < 20 or raw[:2] != FRAME_MAGIC:
        raise ValueError('Invalid binary relay frame')
    return raw[2], raw[3], raw[4:20].hex(), raw[20:]


def _is_hex_rid(value) -> bool:
    return isinstance(value, str) and len(value) == 32 and all(c in '0123456789abcdefABCDEF' for c in value)


def acquire_instance_lock(state_dir=None):
    root = Path(state_dir) if state_dir is not None else STATE
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / 'connector.lock'
    handle = lock_path.open('a+b')
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'1')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        with contextlib.suppress(Exception):
            handle.close()
        raise ConnectorConflictError('检测到另一个 Nova 连接器正在运行，请先关闭重复实例。') from exc


def release_instance_lock(handle):
    if handle is None:
        return
    try:
        if os.name == 'nt':
            import msvcrt
            with contextlib.suppress(OSError):
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(Exception):
            handle.close()


_STEP_KEYS = (
    'index', 'kind', 'state', 'tool', 'duration_seconds', 'text_delta', 'detail',
    'command', 'output', 'exit_code', 'diff', 'diff_omitted', 'wait_kind', 'wait_until',
    'thought_ticker', 'thought_summary',
)
_RUN_KEYS = (
    'id', 'status', 'operation', 'prompt', 'answer', 'error', 'error_detail',
    'model', 'effort', 'effective_model', 'fallback_notice', 'mode',
    'permission_mode', 'created_at', 'started_at', 'finished_at',
)
_USAGE_KEYS = (
    'input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens',
    'thinking_tokens', 'model_calls', 'generation_ms', 'avg_ttft_ms', 'ttft_samples',
    'tokens_per_sec', 'estimated_cost_usd', 'actual_model', 'actual_model_enum',
    'context_before_tokens', 'context_after_tokens',
)
_USAGE_MODEL_BREAKDOWN_KEYS = (
    'model', 'display_name', 'role', 'calls', 'input_tokens', 'output_tokens',
    'cache_read_tokens', 'cache_write_tokens', 'thinking_tokens',
    'estimated_cost_usd', 'pricing_source',
)
_USAGE_ACTUAL_MODEL_KEYS = (
    'model', 'model_enum', 'role', 'calls', 'input_tokens', 'output_tokens',
    'cache_read_tokens', 'cache_write_tokens', 'thinking_tokens', 'matches_requested',
)
_SESSION_KEYS = (
    'id', 'project', 'title', 'updated_at', 'active_run_id', 'completed_run_id',
    'last_outcome', 'acp_connected', 'has_conversation', 'profile_id',
    'model', 'effort', 'mode', 'permission_mode', 'grants', 'queued_count',
    'subagent_state', 'subagent_count', 'background_watching',
    'task_focus', 'context_used', 'context_size',
)
_APPROVAL_KEYS = (
    'id', 'title', 'details', 'diff', 'prompt_type', 'tool_kind', 'allow_always',
    'security_warning', 'command', 'question', 'source_subagent_id', 'source_subagent_label',
)
_QUOTA_KEYS = (
    'model_group', 'display_name', 'status', 'cooldown_remaining_seconds',
    'window_5h_pct', 'window_7d_pct', 'estimated_cost_7d_usd',
)
_TASK_STEP_KEYS = ('title', 'status')
_SUBAGENT_KEYS = (
    'conversation_id', 'role', 'type_name', 'state', 'blocked_reason',
    'depth', 'parent_conversation_id', 'latest_activity', 'last_activity_at',
)
_ARTIFACT_KEYS = ('name', 'size', 'updated_at')
_QUEUED_KEYS = (
    'id', 'session_id', 'position', 'prompt', 'model', 'effort', 'mode', 'permission_mode',
    'orchestrator_planner', 'orchestrator_executor', 'created_at',
)
_MODEL_KEYS = ('id', 'display_name', 'efforts', 'default_effort', 'is_default', 'is_orchestrator')
_DAEMON_KEYS = ('state', 'managed', 'active_count', 'auth_state', 'agy_available', 'version', 'supports_steering', 'max_concurrency')
_ACP_CONFIG_KEYS = (
    'supports_steering',
    'auto_compact_override',
    'effective_auto_compact_override',
    'auto_compact_env_override',
    'compact_idle_minutes',
    'compact_cold_minutes',
    'compact_idle_model',
    'compact_idle_auto',
    'compact_idle_min_tokens',
)
_AGY_MODES = ('plan', 'accept-edits')
_AGY_PERMISSION_MODES = ('approval-required', 'auto-accept-edits', 'full-access')
_AGY_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
_AGY_APPROVAL_DECISIONS = ('allow', 'allow_always', 'reject', 'cancel')
_AGY_PROMPT_MAX = 24000
_AGY_BUILTIN_CONTEXT_SIZE = 512_000


def _parse_auto_compact_threshold(raw, physical_size):
    fallback = _AGY_BUILTIN_CONTEXT_SIZE
    if not isinstance(raw, str):
        return fallback
    text = raw.strip()
    if not text:
        return fallback
    if text.isdigit():
        val = int(text)
        return val if val > 0 else fallback
    m_unit = re.fullmatch(r'(\d+(?:\.\d+)?)([kKmM])', text)
    if m_unit:
        factor = 1_000_000 if m_unit.group(2).lower() == 'm' else 1_000
        val = round(float(m_unit.group(1)) * factor)
        return val if val > 0 else fallback
    m_pct = re.fullmatch(r'(\d+(?:\.\d+)?)%', text)
    if m_pct and isinstance(physical_size, int) and physical_size > 0:
        pct = float(m_pct.group(1))
        if 0 < pct <= 100:
            return max(1, round((physical_size * pct) / 100))
    return fallback


def _normalize_agy_context_size(raw_size, override=None):
    if not isinstance(raw_size, int) or isinstance(raw_size, bool) or raw_size <= 0:
        return raw_size
    return min(raw_size, _parse_auto_compact_threshold(override, raw_size))


_SAFE_ANTI_DETAIL_PREFIXES = (
    '请输入', '所选文件', '项目外引用文件', '每条消息最多引用', '一次最多添加',
    '一次最多', '附件暂存目录', '上传附件路径无效', '无法读取所选文件', '只能引用本地文件',
    '不支持的', '当前', '该排队消息', '该审批请求', '找不到指定的 Agy 账号',
    '请先结束这条', '请选择已登记项目',
)
_SAFE_ANTI_DETAIL_MAP = {
    'Another Anti run is already active for this session': '当前会话已有任务正在运行，请等待完成或停止后再试',
    'Operation already exists with different parameters': '该请求编号已被用于不同内容，请重新发送',
    'Project directory is unavailable': '项目目录不可用，请检查本机项目路径',
    'Project artifact directory must not redirect': '项目产物目录不可重定向，请检查本机目录设置',
    'Registered project not found': '找不到已登记项目，请刷新列表重试',
}


def _safe_anti_error_detail(payload) -> str:
    raw = None
    if isinstance(payload, dict):
        detail = payload.get('detail')
        if isinstance(detail, str):
            raw = detail.strip()
        elif isinstance(detail, list):
            for item in detail:
                if isinstance(item, dict) and isinstance(item.get('msg'), str):
                    candidate = item['msg'].removeprefix('Value error, ').strip()
                    if candidate:
                        raw = candidate
                        break
    if not raw or len(raw) > 200 or any(c in raw for c in ('\\', '/', '\r', '\n')):
        return '本机 Agy 未接受此操作'
    if raw in _SAFE_ANTI_DETAIL_MAP:
        return _SAFE_ANTI_DETAIL_MAP[raw]
    if raw.startswith(_SAFE_ANTI_DETAIL_PREFIXES):
        return raw
    return '本机 Agy 未接受此操作'


def _public_dict(raw, keys):
    return {k: raw[k] for k in keys if k in raw} if isinstance(raw, dict) else None


def _public_list(raw, keys):
    if not isinstance(raw, list):
        return []
    return [_public_dict(item, keys) for item in raw if isinstance(item, dict)]


def _public_usage(raw):
    usage = _public_dict(raw, _USAGE_KEYS)
    if not isinstance(raw, dict):
        return None
    out = dict(usage) if usage else {}
    if isinstance(raw.get('model_breakdown'), list):
        breakdown = _public_list(raw['model_breakdown'], _USAGE_MODEL_BREAKDOWN_KEYS)
        if breakdown:
            out['model_breakdown'] = breakdown
    if isinstance(raw.get('actual_models'), list):
        actuals = _public_list(raw['actual_models'], _USAGE_ACTUAL_MODEL_KEYS)
        if actuals:
            out['actual_models'] = actuals
    return out or None


def _public_agy_event(row, *, compact_override=None):
    if not isinstance(row, dict):
        return None
    out = {k: row[k] for k in ('seq', 'type', 'text', 'status', 'error', 'focus', 'used', 'size') if k in row}
    if 'size' in out:
        out['size'] = _normalize_agy_context_size(out['size'], compact_override)
    usage = _public_usage(row.get('usage'))
    if usage:
        out['usage'] = usage
    step = _public_dict(row.get('step'), _STEP_KEYS)
    if step:
        if 'thought_ticker' in step:
            raw_ticker = step.get('thought_ticker')
            if isinstance(raw_ticker, list):
                cleaned_ticker = [t.strip() for t in raw_ticker if isinstance(t, str) and t.strip()]
                if cleaned_ticker:
                    step['thought_ticker'] = cleaned_ticker
                else:
                    step.pop('thought_ticker', None)
            else:
                step.pop('thought_ticker', None)
        if 'thought_summary' in step and (not isinstance(step['thought_summary'], str) or not step['thought_summary'].strip()):
            step.pop('thought_summary', None)
        out['step'] = step
    approval = _public_dict(row.get('approval'), _APPROVAL_KEYS)
    if approval:
        out['approval'] = approval
    if isinstance(row.get('approvals'), list):
        out['approvals'] = _public_list(row['approvals'], _APPROVAL_KEYS)
    if isinstance(row.get('steps'), list):
        out['steps'] = _public_list(row['steps'], _TASK_STEP_KEYS)
    return out


def _public_session(row, *, compact_override=None):
    out = {k: row.get(k) for k in _SESSION_KEYS if k in row or k in ('id', 'project', 'title', 'updated_at', 'active_run_id')}
    if 'context_size' in out:
        out['context_size'] = _normalize_agy_context_size(out['context_size'], compact_override)
    if isinstance(row.get('grants'), list):
        out['grants'] = [g for g in row['grants'] if isinstance(g, str) and 1 <= len(g) <= 64]
    if isinstance(row.get('pending_approvals'), list):
        out['pending_approvals'] = _public_list(row['pending_approvals'], _APPROVAL_KEYS)
    if isinstance(row.get('task_steps'), list):
        out['task_steps'] = _public_list(row['task_steps'], _TASK_STEP_KEYS)
    if isinstance(row.get('active_subagents'), list):
        out['active_subagents'] = _public_list(row['active_subagents'], _SUBAGENT_KEYS)
    if isinstance(row.get('artifacts'), list):
        out['artifacts'] = _public_list(row['artifacts'], _ARTIFACT_KEYS)
    return out


def _public_attachments(row):
    """Return privacy-safe attachment summaries (`name` + optional `size`) for a run or queued item."""
    if not isinstance(row, dict):
        return []
    out = []
    seen = set()
    for att in row.get('attachments') or ():
        if not isinstance(att, dict):
            continue
        raw_name = str(att.get('name') or '').strip()
        if not raw_name and isinstance(att.get('path'), str):
            raw_name = Path(att['path'].replace('\\', '/')).name
        if not raw_name:
            continue
        entry = {'name': raw_name[:240]}
        size = att.get('size')
        if isinstance(size, int) and size >= 0:
            entry['size'] = size
        key = (entry['name'], entry.get('size'))
        if key not in seen:
            seen.add(key)
            out.append(entry)
    for ref in row.get('references') or ():
        if not isinstance(ref, dict):
            continue
        raw_path = str(ref.get('path') or '').strip()
        raw_name = Path(raw_path.replace('\\', '/')).name if raw_path else ''
        if not raw_name:
            continue
        entry = {'name': raw_name[:240]}
        key = (entry['name'], None)
        if key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def _public_run(row, *, include_approval=False):
    if not isinstance(row, dict):
        return {}
    out = {k: row[k] for k in _RUN_KEYS if k in row}
    atts = _public_attachments(row)
    if atts:
        out['attachments'] = atts
    if isinstance(row.get('progress_messages'), list):
        msgs = [m for m in row['progress_messages'] if isinstance(m, str) and m.strip()]
        if msgs:
            out['progress_messages'] = msgs
    usage = _public_usage(row.get('usage'))
    if usage:
        out['usage'] = usage
    if isinstance(row.get('artifacts'), list):
        arts = _public_list(row['artifacts'], _ARTIFACT_KEYS)
        if arts:
            out['artifacts'] = arts
    if include_approval and isinstance(row.get('approval'), dict):
        out['approval'] = _public_dict(row['approval'], _APPROVAL_KEYS)
    return out


def _public_queue(row):
    if not isinstance(row, dict):
        return {'items': [], 'paused': False, 'pause_reason': None}
    reason = row.get('pause_reason')
    items = []
    for raw_item in row.get('items') or ():
        if not isinstance(raw_item, dict):
            continue
        pub = {k: raw_item[k] for k in _QUEUED_KEYS if k in raw_item}
        atts = _public_attachments(raw_item)
        if atts:
            pub['attachments'] = atts
        items.append(pub)
    return {
        'items': items,
        'paused': bool(row.get('paused')),
        'pause_reason': reason if isinstance(reason, str) else None,
    }


def _public_profile(row):
    usage = row.get('usage') if isinstance(row.get('usage'), dict) else {}
    out = {
        'id': row.get('id'),
        'name': row.get('name'),
        'has_credentials': bool(row.get('has_credentials')),
        'auth_state': row.get('auth_state'),
    }
    if isinstance(row.get('account_tier'), str) and row['account_tier']:
        out['account_tier'] = row['account_tier']
    if isinstance(row.get('account_tier_name'), str) and row['account_tier_name']:
        out['account_tier_name'] = row['account_tier_name']
    if isinstance(row.get('cooldown_seconds'), int) and row['cooldown_seconds'] > 0:
        out['cooldown_seconds'] = row['cooldown_seconds']
    if isinstance(usage.get('checked_at'), str) and usage['checked_at']:
        out['checked_at'] = usage['checked_at']
    if isinstance(usage.get('min_remaining_pct'), (int, float)):
        out['min_remaining_pct'] = usage['min_remaining_pct']
    if isinstance(usage.get('rows'), list):
        out['usage_rows'] = _public_list(usage['rows'], ('model', 'limit', 'remaining_pct', 'resets_at'))
    return out


class LocalGateway(gateway.Gateway):
    def __init__(self):
        # Intentionally bypass Gateway.__init__ and reuse only its
        # allowlisted API implementation, attachments and compact rendering.
        self.signing = secrets.token_bytes(32)
        self.failures = gateway.defaultdict(gateway.deque)
        self.target = None
        self.checked = 0
        self.http = None
        self.submissions = {}
        self.agy_creations = {}
        self.uploads = {}
        self.chunked_uploads = {}
        self.artifacts = gateway.ArtifactStore(ARTIFACT_ROOTS)
        self.upload_slots = asyncio.Semaphore(2)
        self.progress_hub = gateway.ProgressHub(self)
        self.local_secret = secrets.token_urlsafe(32)
        self._agy_compact_override = None
        self._agy_compact_override_at = 0.0

    async def _refresh_agy_compact_override(self, *, force=False):
        now = time.monotonic()
        if not force and self._agy_compact_override_at > 0 and now - self._agy_compact_override_at < 30.0:
            return self._agy_compact_override
        self._agy_compact_override_at = now
        with contextlib.suppress(web.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError):
            cfg = await self.anti_json('GET', '/acp/config')
            if isinstance(cfg, dict):
                val = cfg.get('effective_auto_compact_override')
                self._agy_compact_override = val.strip() if isinstance(val, str) and val.strip() else None
        return self._agy_compact_override

    async def close(self):
        for entry in list(self.chunked_uploads.values()):
            with contextlib.suppress(OSError):
                Path(entry['temp_path']).unlink(missing_ok=True)
        self.chunked_uploads.clear()
        await super().close()

    def _prune_chunked_uploads(self):
        now = time.monotonic()
        expired = [k for k, v in self.chunked_uploads.items() if now - v['updated_at'] >= CHUNKED_UPLOAD_TTL]
        for key in expired:
            entry = self.chunked_uploads.pop(key, None)
            if entry:
                with contextlib.suppress(OSError):
                    Path(entry['temp_path']).unlink(missing_ok=True)

    async def handle_chunked_upload(self, request, tail: str, *, scope=None):
        if not self.origin_ok(request):
            raise web.HTTPForbidden(text='Origin required')
        self._prune_chunked_uploads()
        owner = request.cookies.get(gateway.COOKIE)
        if not owner:
            raise web.HTTPForbidden()
        method = request.method
        if method == 'POST' and tail == '/init':
            if request.query_string:
                raise web.HTTPBadRequest(text='Query not allowed')
            try:
                body = await request.json()
            except ValueError:
                raise web.HTTPBadRequest(text='Invalid JSON')
            if not isinstance(body, dict) or set(body) != {'filename', 'size'}:
                raise web.HTTPBadRequest(text='Invalid upload metadata')
            raw_name = body.get('filename')
            total_size = body.get('size')
            if not isinstance(raw_name, str) or not isinstance(total_size, int) or isinstance(total_size, bool):
                raise web.HTTPBadRequest(text='Invalid upload metadata')
            name = raw_name.replace('\\', '/').rsplit('/', 1)[-1][:255]
            reason = gateway.upload_rejection_reason(name)
            if not name or reason:
                raise web.HTTPUnsupportedMediaType(text=reason or 'File type not allowed')
            if total_size <= 0 or total_size > gateway.MAX_FILE:
                raise web.HTTPRequestEntityTooLarge(max_size=gateway.MAX_FILE, actual_size=max(0, total_size))
            if len(self.chunked_uploads) >= 16:
                raise web.HTTPTooManyRequests(text='Too many concurrent chunked uploads')
            uid = secrets.token_urlsafe(24)

            def _make_temp():
                f = tempfile.NamedTemporaryFile(prefix='nova-up-', delete=False)
                path = f.name
                f.close()
                return path

            temp_path = await asyncio.to_thread(_make_temp)
            now = time.monotonic()
            self.chunked_uploads[(scope, uid)] = {
                'owner': owner,
                'name': name,
                'size': total_size,
                'offset': 0,
                'temp_path': temp_path,
                'created_at': now,
                'updated_at': now,
            }
            return web.json_response({
                'upload_id': uid,
                'chunk_size': CHUNKED_UPLOAD_SIZE,
                'offset': 0,
                'size': total_size,
            })

        m = re.fullmatch(r'/([A-Za-z0-9_-]{16,64})(/complete)?', tail)
        if not m:
            raise web.HTTPNotFound()
        uid, complete = m.groups()
        key = (scope, uid)
        entry = self.chunked_uploads.get(key)
        if not entry or not secrets.compare_digest(entry['owner'], owner):
            raise web.HTTPNotFound(text='Upload session not found')

        if method == 'GET' and not complete:
            return web.json_response({
                'upload_id': uid,
                'offset': entry['offset'],
                'size': entry['size'],
                'name': entry['name'],
            })

        if method == 'DELETE' and not complete:
            self.chunked_uploads.pop(key, None)
            with contextlib.suppress(OSError):
                Path(entry['temp_path']).unlink(missing_ok=True)
            return web.Response(status=204)

        if method == 'PUT' and not complete:
            qm = re.fullmatch(r'offset=([0-9]{1,10})', request.query_string)
            if not qm:
                raise web.HTTPBadRequest(text='Missing offset query')
            req_offset = int(qm.group(1))
            if req_offset != entry['offset']:
                return web.json_response({'detail': 'Offset mismatch', 'offset': entry['offset']}, status=409)
            chunk = await request.read()
            if not chunk or len(chunk) > CHUNKED_UPLOAD_MAX_CHUNK:
                raise web.HTTPBadRequest(text='Invalid chunk size')
            if entry['offset'] + len(chunk) > entry['size'] or entry['offset'] + len(chunk) > gateway.MAX_FILE:
                raise web.HTTPRequestEntityTooLarge(max_size=entry['size'], actual_size=entry['offset'] + len(chunk))

            def _append(path, data):
                with open(path, 'ab') as fp:
                    fp.write(data)

            await asyncio.to_thread(_append, entry['temp_path'], chunk)
            entry['offset'] += len(chunk)
            entry['updated_at'] = time.monotonic()
            return web.json_response({
                'upload_id': uid,
                'offset': entry['offset'],
                'size': entry['size'],
            })

        if method == 'POST' and complete == '/complete':
            if entry['offset'] != entry['size']:
                raise web.HTTPConflict(text='Upload incomplete')
            now = time.monotonic()
            self.uploads = {k: v for k, v in self.uploads.items() if now - v[0] < gateway.TTL}
            if len(self.uploads) >= 256:
                raise web.HTTPTooManyRequests(text='Upload cache full')
            self.chunked_uploads.pop(key, None)
            try:
                async with self.upload_slots:
                    base = await self.backend()
                    with open(entry['temp_path'], 'rb') as fp:
                        form = aiohttp.FormData()
                        form.add_field('file', fp, filename=entry['name'], content_type='application/octet-stream')
                        async with self.http.post(
                            base + '/api/upload',
                            data=form,
                            headers={'Origin': base},
                            allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=120),
                        ) as up:
                            if up.status != 200:
                                return web.Response(status=up.status, text='Upload rejected by GA-Hub')
                            data = await up.json()
                ref = {'path': data['path'], 'name': data['name'], 'size': data['size'], 'source': 'managed_upload'}
                final_uid = secrets.token_urlsafe(24)
                self.uploads[(scope, final_uid) if scope is not None else final_uid] = (time.monotonic(), owner, ref)
                return web.json_response({
                    'upload_id': final_uid,
                    'name': ref['name'],
                    'size': ref['size'],
                    'expires_at': int(time.time() + gateway.TTL),
                })
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise web.HTTPBadGateway(text='Upload failed; retry before sending')
            finally:
                with contextlib.suppress(OSError):
                    Path(entry['temp_path']).unlink(missing_ok=True)

        raise web.HTTPForbidden()

    def authenticated(self, request):
        return secrets.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + self.local_secret)

    async def backend(self):
        if getattr(self, "fixed_backend", None): return self.fixed_backend
        return await super().backend()

    async def handle(self, request):
        if not request.path.startswith('/api/') or not self.authenticated(request):
            raise web.HTTPForbidden()
        if request.path.startswith('/api/upload/chunked/'):
            return await self.handle_chunked_upload(request, request.path.removeprefix('/api/upload/chunked'))
        if request.path.startswith('/api/agy/'):
            if not self.origin_ok(request):
                raise web.HTTPForbidden()
            return await self.handle_agy(request)
        return await super().handle(request)

    async def anti_json(self, method, path, payload=None, *, action=None):
        base = await self.backend()
        headers = {'Origin': base}
        if action:
            headers['X-GA-Hub-Action'] = action
        try:
            async with self.http.request(method, base + '/api/anti' + path, json=payload,
                                         headers=headers, allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=65)) as response:
                if response.status == 204:
                    return None
                failure = {400:web.HTTPBadRequest, 404:web.HTTPNotFound, 409:web.HTTPConflict,
                           422:web.HTTPBadRequest, 429:web.HTTPTooManyRequests}.get(response.status)
                if failure:
                    err_payload = None
                    with contextlib.suppress(ValueError, aiohttp.ContentTypeError):
                        err_payload = await response.json(content_type=None)
                    raise failure(text=_safe_anti_error_detail(err_payload))
                if not 200 <= response.status < 300:
                    raise web.HTTPBadGateway(text='本机 Agy 请求未完成')
                return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise web.HTTPBadGateway(text='本机 Agy 请求未确认')

    @staticmethod
    def _validate_agy_prefs(body):
        out = {}
        if 'mode' in body and body['mode'] is not None:
            if body['mode'] not in _AGY_MODES:
                raise web.HTTPBadRequest(text='Agy 模式无效')
            out['mode'] = body['mode']
        if 'permission_mode' in body and body['permission_mode'] is not None:
            if body['permission_mode'] not in _AGY_PERMISSION_MODES:
                raise web.HTTPBadRequest(text='Agy 权限策略无效')
            out['permission_mode'] = body['permission_mode']
        if 'model' in body and body['model'] is not None:
            model = body['model']
            if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,127}', model):
                raise web.HTTPBadRequest(text='模型无效')
            out['model'] = model
        if 'effort' in body and body['effort'] is not None:
            effort = body['effort']
            if effort not in _AGY_EFFORTS:
                raise web.HTTPBadRequest(text='推理强度无效')
            out['effort'] = effort
        return out

    @staticmethod
    def _validate_agy_orch_fields(body):
        out = {}
        for key in ('orchestrator_planner', 'orchestrator_executor'):
            if key not in body or body[key] is None or body[key] == '':
                continue
            val = body[key]
            if not isinstance(val, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,127}', val.strip()):
                raise web.HTTPBadRequest(text='Orchestrator 角色模型参数无效')
            out[key] = val.strip()
        return out

    def _resolve_agy_uploads(self, request, sid, ids):
        if not isinstance(ids, list) or len(ids) > 8 or any(not isinstance(x, str) for x in ids) or len(set(ids)) != len(ids):
            raise web.HTTPBadRequest(text='附件列表无效')
        if not ids:
            return []
        now, owner = time.monotonic(), request.cookies.get(gateway.COOKIE)
        refs = []
        for uid in ids:
            entry = self.uploads.get((('agy', sid), uid))
            if not owner or not entry or now - entry[0] >= gateway.TTL or entry[1] != owner:
                raise web.HTTPBadRequest(text='附件已过期或不属于此会话，请重新上传')
            refs.append(entry[2])
        return refs

    @staticmethod
    def _parse_force_query(request):
        if not request.query_string:
            return ''
        if request.query_string in ('force=true', 'force=1'):
            return '?force=true'
        if request.query_string in ('force=false', 'force=0'):
            return ''
        raise web.HTTPForbidden()

    async def handle_agy(self, request):
        path = request.path.removeprefix('/api/agy')
        method = request.method
        if request.headers.get('Upgrade'):
            raise web.HTTPForbidden()
        agy_chunked = re.fullmatch(r'/sessions/([A-Za-z0-9_-]{1,128})/upload/chunked(/.*)', path)
        if agy_chunked:
            return await self.handle_chunked_upload(request, agy_chunked.group(2), scope=('agy', agy_chunked.group(1)))

        if (method, path) in {('GET', '/daemon'), ('POST', '/daemon/start'), ('POST', '/daemon/stop'), ('POST', '/daemon/restart')}:
            if request.can_read_body:
                raise web.HTTPBadRequest(text='Agy 启停接口不接受请求正文')
            force_qs = self._parse_force_query(request) if path in ('/daemon/stop', '/daemon/restart') else (
                '' if not request.query_string else None
            )
            if force_qs is None:
                raise web.HTTPForbidden()
            target, action = {
                '/daemon': ('/status', None),
                '/daemon/start': ('/start', 'start-anti'),
                '/daemon/stop': ('/stop' + force_qs, 'stop-anti'),
                '/daemon/restart': ('/restart' + force_qs, 'restart-anti'),
            }[path]
            result = await self.anti_json(method, target, action=action)
            return web.json_response({key: result.get(key) for key in _DAEMON_KEYS if key in result or key in ('state', 'managed', 'active_count')})

        if method == 'GET' and path == '/models':
            if request.query_string:
                raise web.HTTPForbidden()
            result = await self.anti_json('GET', path)
            out = {
                'items': [_public_dict(row, _MODEL_KEYS) for row in result.get('items', []) if isinstance(row, dict) and 'id' in row],
            }
            for k in ('default_model', 'default_effort'):
                if isinstance(result.get(k), str) and result[k]:
                    out[k] = result[k]
            try:
                cfg = await self.anti_json('GET', '/models/config')
                if isinstance(cfg, dict):
                    if isinstance(cfg.get('hidden_models'), list):
                        hidden = [m for m in cfg['hidden_models'] if isinstance(m, str) and m.strip()]
                        if hidden:
                            out['hidden_models'] = hidden
                    if isinstance(cfg.get('orchestrator_presets'), list):
                        presets = []
                        for p in cfg['orchestrator_presets'][:16]:
                            if not isinstance(p, dict):
                                continue
                            pid = p.get('id')
                            pname = p.get('name')
                            if not (isinstance(pid, str) and 1 <= len(pid.strip()) <= 32 and isinstance(pname, str) and 1 <= len(pname.strip()) <= 32):
                                continue
                            entry = {'id': pid.strip(), 'name': pname.strip()}
                            for rk in ('planner', 'executor'):
                                rv = p.get(rk)
                                if isinstance(rv, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,127}', rv.strip()):
                                    entry[rk] = rv.strip()
                                else:
                                    entry[rk] = None
                            presets.append(entry)
                        if presets:
                            out['orchestrator_presets'] = presets
            except (web.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                pass
            return web.json_response(out)

        if method == 'GET' and path == '/commands':
            if request.query_string:
                raise web.HTTPForbidden()
            result = await self.anti_json('GET', '/commands')
            items = _public_list(result.get('items') if isinstance(result, dict) else [], ('name', 'description', 'hint'))
            return web.json_response({'items': items})

        if method == 'GET' and path == '/profiles':
            if request.query_string:
                raise web.HTTPForbidden()
            result = await self.anti_json('GET', '/profiles')
            return web.json_response({
                'active': result.get('active'),
                'profiles': [_public_profile(row) for row in result.get('profiles', []) if isinstance(row, dict)],
            })

        if method == 'GET' and path == '/quota':
            if request.query_string:
                raise web.HTTPForbidden()
            rows = await self.anti_json('GET', '/quota')
            return web.json_response([_public_dict(row, _QUOTA_KEYS) for row in rows if isinstance(row, dict)])

        if method == 'POST' and path == '/account-usage':
            if request.can_read_body:
                raise web.HTTPBadRequest(text='额度刷新接口不接受请求正文')
            if not set(request.query.keys()) <= {'profile_id'}:
                raise web.HTTPForbidden()
            qs = ''
            if 'profile_id' in request.query:
                pid = request.query['profile_id'].strip()
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', pid):
                    raise web.HTTPBadRequest(text='账号参数无效')
                qs = f'?profile_id={pid}'
            res = await self.anti_json('POST', '/account-usage' + qs, action='check-anti-usage')
            if not isinstance(res, dict):
                return web.json_response({'state': 'unverified', 'rows': []})
            out = {
                'state': res.get('state') if isinstance(res.get('state'), str) else 'unverified',
                'rows': _public_list(res.get('rows'), ('model', 'limit', 'remaining_pct', 'resets_at')),
            }
            for k in ('account_tier', 'account_tier_name'):
                if isinstance(res.get(k), str) and res[k].strip():
                    out[k] = res[k].strip()[:64]
            detail = res.get('detail')
            if isinstance(detail, str) and 1 <= len(detail.strip()) <= 240 and not any(c in detail for c in ('\\', '/')):
                out['detail'] = detail.strip()
            return web.json_response(out)

        if method == 'GET' and path == '/stats':
            if not set(request.query.keys()) <= {'today', 'window_hours', 'profile_id'}:
                raise web.HTTPForbidden()
            params = []
            if 'today' in request.query:
                raw_t = request.query['today'].lower()
                if raw_t not in ('true', 'false', '1', '0'):
                    raise web.HTTPBadRequest(text='统计参数无效')
                params.append('today=' + ('true' if raw_t in ('true', '1') else 'false'))
            if 'window_hours' in request.query:
                raw_w = request.query['window_hours']
                if not re.fullmatch(r'[0-9]{1,4}', raw_w) or not 1 <= int(raw_w) <= 720:
                    raise web.HTTPBadRequest(text='统计窗口参数无效')
                params.append(f'window_hours={int(raw_w)}')
            if 'profile_id' in request.query:
                pid = request.query['profile_id'].strip()
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', pid):
                    raise web.HTTPBadRequest(text='账号参数无效')
                params.append(f'profile_id={pid}')
            qs = ('?' + '&'.join(params)) if params else ''
            res = await self.anti_json('GET', '/stats' + qs)
            stat_keys = (
                'window_hours', 'total_runs', 'success_runs', 'active_runs',
                'failed_runs', 'rate_limited_runs', 'total_tokens', 'model_calls',
                'tokens_per_sec', 'cache_hit_ratio', 'estimated_cost_usd',
            )
            by_model_keys = (
                'model', 'display_name', 'runs', 'calls', 'roles',
                'input_tokens', 'output_tokens', 'cache_read_tokens',
                'cache_write_tokens', 'thinking_tokens', 'estimated_cost_usd',
            )
            out = _public_dict(res, stat_keys) or {}
            if isinstance(res, dict) and isinstance(res.get('by_model'), list):
                out['by_model'] = _public_list(res['by_model'], by_model_keys)
            return web.json_response(out)

        switch_match = re.fullmatch(r'/profiles/([A-Za-z0-9_-]{1,64})/switch', path)
        if switch_match and method == 'POST':
            if request.query_string:
                raise web.HTTPForbidden()
            if request.can_read_body:
                raise web.HTTPBadRequest(text='切换账号接口不接受请求正文')
            result = await self.anti_json('POST', path, action='manage-agy-profiles')
            if not isinstance(result, dict):
                return web.json_response({'active': None, 'profiles': []})
            return web.json_response({
                'active': result.get('active'),
                'profiles': [_public_profile(row) for row in result.get('profiles', []) if isinstance(row, dict)],
            })

        if method == 'POST' and path == '/breaker/reset':
            if request.query_string:
                raise web.HTTPForbidden()
            body = await self.agy_body(request, set(), {'model_group', 'profile_id'}, allow_empty=True)
            payload = {}
            if 'model_group' in body and body['model_group'] is not None and body['model_group'] != '':
                mg = body['model_group']
                if not isinstance(mg, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:+-]{0,63}', mg.strip()) or '..' in mg:
                    raise web.HTTPBadRequest(text='模型分组参数无效')
                payload['model_group'] = mg.strip()
            if 'profile_id' in body and body['profile_id'] is not None and body['profile_id'] != '':
                pid = body['profile_id']
                if not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', pid.strip()):
                    raise web.HTTPBadRequest(text='账号参数无效')
                payload['profile_id'] = pid.strip()
            await self.anti_json('POST', '/breaker/reset', payload, action='manage-anti-gateway')
            return web.Response(status=204)

        if method == 'GET' and path == '/acp/config':
            if request.query_string:
                raise web.HTTPForbidden()
            cfg = await self.anti_json('GET', '/acp/config')
            if isinstance(cfg, dict):
                val = cfg.get('effective_auto_compact_override')
                self._agy_compact_override = val.strip() if isinstance(val, str) and val.strip() else None
                self._agy_compact_override_at = time.monotonic()
            return web.json_response(_public_dict(cfg, _ACP_CONFIG_KEYS) or {})

        if method == 'POST' and path == '/thoughts/translate':
            if request.query_string:
                raise web.HTTPForbidden()
            body = await self.agy_body(request, {'text'}, {'mode'})
            text = body.get('text')
            mode = body.get('mode', 'summary')
            if not isinstance(text, str) or not text.strip() or len(text) > 48000:
                raise web.HTTPBadRequest(text='思考内容无效或过长')
            if mode not in ('summary', 'ticker', 'progress'):
                raise web.HTTPBadRequest(text='不支持的思考翻译模式')
            result = await self.anti_json('POST', '/thoughts/translate', {'text': text, 'mode': mode})
            return web.json_response(_public_dict(result, ('mode', 'translation', 'cached')))

        if method == 'POST' and path == '/progress/translate':
            if request.query_string:
                raise web.HTTPForbidden()
            body = await self.agy_body(request, {'texts'})
            raw_texts = body.get('texts')
            if not isinstance(raw_texts, list) or not 1 <= len(raw_texts) <= 40:
                raise web.HTTPBadRequest(text='任务进度翻译列表无效')
            cleaned_texts = []
            for item in raw_texts:
                if not isinstance(item, str) or not 1 <= len(item.strip()) <= 500:
                    raise web.HTTPBadRequest(text='任务进度文本无效或过长')
                cleaned_texts.append(item.strip())
            result = await self.anti_json('POST', '/progress/translate', {'texts': cleaned_texts})
            raw_map = result.get('translations') if isinstance(result, dict) else {}
            clean_map = {
                k: v.strip()
                for k, v in (raw_map.items() if isinstance(raw_map, dict) else ())
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
            return web.json_response({'translations': clean_map})

        if method == 'GET' and path == '/projects':
            if request.query_string:
                raise web.HTTPForbidden()
            try:
                catalog = await self.project_catalog()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                raise web.HTTPBadGateway(text='项目列表读取失败')
            return web.json_response({'items': [{'id': k, 'name': v['label']} for k, v in catalog.items()]})

        if path == '/sessions' and method == 'GET':
            if request.query_string:
                raise web.HTTPForbidden()
            override = await self._refresh_agy_compact_override()
            rows = await self.anti_json('GET', path)
            return web.json_response([_public_session(row, compact_override=override) for row in rows])

        if method == 'POST' and path == '/sessions':
            if request.query_string:
                raise web.HTTPForbidden()
            body = await self.agy_body(request, {'project_id', 'request_id'}, {'model', 'effort', 'mode', 'permission_mode'})
            catalog = await self.project_catalog()
            project = catalog.get(body['project_id']) if isinstance(body['project_id'], str) else None
            if not project:
                raise web.HTTPBadRequest(text='请选择已登记项目')
            create_payload = {'project': project['name'], **self._validate_agy_prefs(body)}
            # Coalesce an uncertain response within the lifetime of this connector
            # without sharing Gateway.submissions' 3-tuple chat submission schema.
            now = time.monotonic()
            self.agy_creations = {
                k: v for k, v in self.agy_creations.items()
                if not v[2].done() or now - v[0] < gateway.TTL
            }
            key = (request.cookies.get(gateway.COOKIE), body['request_id'])
            if key not in self.agy_creations:
                if len(self.agy_creations) >= 512:
                    self.agy_creations.pop(next(iter(self.agy_creations)))
                task = asyncio.create_task(self.anti_json('POST', path, create_payload))
                self.agy_creations[key] = (now, body['project_id'], task)
            _, project_id, task = self.agy_creations[key]
            if project_id != body['project_id']:
                raise web.HTTPConflict(text='创建请求与原项目不一致')
            try:
                row = await asyncio.shield(task)
            except BaseException:
                if task.done() and self.agy_creations.get(key, (None, None, None))[2] is task:
                    self.agy_creations.pop(key, None)
                raise
            return web.json_response({'id': row['id']})

        session = re.fullmatch(r'/sessions/([A-Za-z0-9_-]{1,128})(/upload|/reset|/preferences|/compact|/grants|/approvals(?:/([a-f0-9]{32}))?|/queue(?:/dispatch|/([A-Za-z0-9_-]{1,128})(?:/(move|steer))?)?|/artifacts/([A-Za-z0-9][A-Za-z0-9._-]{0,199}))?', path)
        if session:
            sid, suffix, approval_id, queue_id, queue_act, artifact_name = session.groups()
            if suffix == '/grants' and method == 'DELETE':
                if not set(request.query.keys()) <= {'kind'}:
                    raise web.HTTPForbidden()
                qs = ''
                if 'kind' in request.query:
                    kind = request.query['kind'].strip()
                    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', kind):
                        raise web.HTTPBadRequest(text='授权类型无效')
                    qs = f'?kind={kind}'
                override = await self._refresh_agy_compact_override()
                row = await self.anti_json('DELETE', path + qs)
                return web.json_response(_public_session(row, compact_override=override))
            if suffix == '/upload' and method == 'POST':
                if request.query_string:
                    raise web.HTTPForbidden()
                return await self.upload(request, scope=('agy', sid))
            if suffix == '/reset' and method == 'POST':
                if request.can_read_body:
                    raise web.HTTPBadRequest(text='Agy 重连接口不接受请求正文')
                force_qs = self._parse_force_query(request)
                override = await self._refresh_agy_compact_override()
                row = await self.anti_json('POST', path + force_qs)
                return web.json_response(_public_session(row, compact_override=override))
            if request.query_string:
                raise web.HTTPForbidden()
            if suffix == '/preferences' and method == 'PATCH':
                body = await self.agy_body(request, set(), {'model', 'effort', 'mode', 'permission_mode'})
                prefs = self._validate_agy_prefs(body)
                if not prefs:
                    raise web.HTTPBadRequest(text='至少需要更新一项会话偏好')
                override = await self._refresh_agy_compact_override()
                row = await self.anti_json('PATCH', path, prefs)
                return web.json_response(_public_session(row, compact_override=override))
            if suffix == '/compact' and method == 'POST':
                body = await self.agy_body(request, set(), {'model', 'effort', 'mode', 'permission_mode'}, allow_empty=True)
                prefs = self._validate_agy_prefs(body)
                row = await self.anti_json('POST', path, prefs or {})
                return web.json_response(_public_run(row, include_approval=True))
            if suffix == '/approvals' and method == 'GET':
                rows = await self.anti_json('GET', path)
                return web.json_response(_public_list(rows, _APPROVAL_KEYS))
            if approval_id and method == 'POST':
                body = await self.agy_body(request, {'decision'}, {'option_id'})
                if body['decision'] not in _AGY_APPROVAL_DECISIONS:
                    raise web.HTTPBadRequest(text='审批参数无效')
                ap_payload = {'decision': body['decision']}
                if 'option_id' in body:
                    opt = body['option_id']
                    if not isinstance(opt, str) or not 1 <= len(opt) <= 256 or any(ord(c) < 32 for c in opt):
                        raise web.HTTPBadRequest(text='审批选项无效')
                    ap_payload['option_id'] = opt
                rows = await self.anti_json('POST', path, ap_payload, action='approve-agy')
                return web.json_response(_public_list(rows, _APPROVAL_KEYS))
            if suffix == '/queue':
                if method == 'GET':
                    return web.json_response(_public_queue(await self.anti_json('GET', path)))
                if method == 'POST':
                    body = await self.agy_body(request, {'text'}, {'upload_ids', 'model', 'effort', 'mode', 'permission_mode', 'orchestrator_planner', 'orchestrator_executor'})
                    text, ids = body['text'], body.get('upload_ids', [])
                    refs = self._resolve_agy_uploads(request, sid, ids)
                    if not isinstance(text, str) or len(text) > _AGY_PROMPT_MAX or not (text.strip() or refs):
                        raise web.HTTPBadRequest(text=f'请输入指令（最多 {_AGY_PROMPT_MAX} 字）或添加附件')
                    q_payload = {'prompt': text, **self._validate_agy_prefs(body), **self._validate_agy_orch_fields(body)}
                    if refs:
                        q_payload['attachments'] = refs
                    return web.json_response(_public_queue(await self.anti_json('POST', path, q_payload)))
                if method == 'DELETE':
                    return web.json_response(_public_queue(await self.anti_json('DELETE', path)))
            if suffix == '/queue/dispatch' and method == 'POST':
                body = await self.agy_body(request, set(), {'item_id'}, allow_empty=True)
                d_payload = {}
                if 'item_id' in body and body['item_id'] is not None:
                    item_id = body['item_id']
                    if not isinstance(item_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', item_id):
                        raise web.HTTPBadRequest(text='排队项无效')
                    d_payload['item_id'] = item_id
                res = await self.anti_json('POST', path, d_payload)
                return web.json_response({'run': _public_run(res.get('run'), include_approval=True), 'queue': _public_queue(res.get('queue'))})
            if queue_id:
                if not queue_act and method == 'DELETE':
                    return web.json_response(_public_queue(await self.anti_json('DELETE', path)))
                if queue_act == 'move' and method == 'POST':
                    body = await self.agy_body(request, {'direction'})
                    if body['direction'] not in ('up', 'down', 'top'):
                        raise web.HTTPBadRequest(text='移动方向无效')
                    return web.json_response(_public_queue(await self.anti_json('POST', path, {'direction': body['direction']})))
                if queue_act == 'steer' and method == 'POST':
                    if request.can_read_body:
                        raise web.HTTPBadRequest(text='插队指令不接受请求正文')
                    res = await self.anti_json('POST', path)
                    return web.json_response({'run': _public_run(res.get('run'), include_approval=True), 'queue': _public_queue(res.get('queue'))})
            if artifact_name and method == 'GET':
                if '..' in artifact_name:
                    raise web.HTTPForbidden()
                res = await self.anti_json('GET', path)
                return web.json_response({k: res.get(k) for k in ('name', 'content', 'truncated', 'updated_at') if k in res})
            if not suffix and method == 'PATCH':
                body = await self.agy_body(request, {'title'})
                title = body['title']
                if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160:
                    raise web.HTTPBadRequest(text='请输入 1–160 字的会话名称')
                await self.anti_json('PATCH', path, {'title': title.strip()})
                return web.json_response({'title': title.strip()})
            if not suffix and method == 'DELETE':
                await self.anti_json('DELETE', path)
                return web.Response(status=204)
            raise web.HTTPForbidden()

        win_match = re.fullmatch(r'/sessions/([A-Za-z0-9_-]{1,128})/runs/window', path)
        if win_match and method == 'GET':
            params = []
            allowed_keys = {'before', 'start', 'limit', 'include_outline'}
            if not set(request.query.keys()) <= allowed_keys:
                raise web.HTTPForbidden()
            for int_key, lo, hi in (('before', 0, 1_000_000), ('start', 0, 1_000_000), ('limit', 1, 200)):
                if int_key in request.query:
                    raw_v = request.query[int_key]
                    if not re.fullmatch(r'[0-9]{1,7}', raw_v) or not lo <= int(raw_v) <= hi:
                        raise web.HTTPBadRequest(text='分页参数无效')
                    params.append(f'{int_key}={int(raw_v)}')
            if 'include_outline' in request.query:
                raw_o = request.query['include_outline'].lower()
                if raw_o not in ('true', 'false', '1', '0'):
                    raise web.HTTPBadRequest(text='分页参数无效')
                params.append('include_outline=' + ('true' if raw_o in ('true', '1') else 'false'))
            qs = ('?' + '&'.join(params)) if params else ''
            res = await self.anti_json('GET', path + qs)
            out = {
                'total': res.get('total', 0),
                'start': res.get('start', 0),
                'end': res.get('end', 0),
                'has_more_before': bool(res.get('has_more_before')),
                'has_more_after': bool(res.get('has_more_after')),
                'runs': [_public_run(row, include_approval=True) for row in res.get('runs', []) if isinstance(row, dict)],
            }
            if isinstance(res.get('outline'), list):
                out['outline'] = _public_list(res['outline'], ('index', 'id', 'prompt_snippet', 'status', 'started_at'))
            return web.json_response(out)

        event_query = (method == 'GET' and re.fullmatch(r'/sessions/[A-Za-z0-9_-]{1,128}/runs/[A-Za-z0-9_-]{1,128}/events', path)
                       and re.fullmatch(r'after=[0-9]{1,15}', request.query_string))
        compact = (method == 'GET' and request.query_string == 'view=compact&limit=40'
                   and re.fullmatch(r'/sessions/[A-Za-z0-9_-]{1,128}/runs', path))
        match = re.fullmatch(r'/sessions/([A-Za-z0-9_-]{1,128})/runs(?:/([A-Za-z0-9_-]{1,128})(/events|/cancel|/approval|/steer)?)?', path)
        if not match:
            raise web.HTTPForbidden()
        sid, rid, action = match.groups()
        force_qs = ''
        if method == 'POST' and action == '/cancel':
            force_qs = self._parse_force_query(request)
        elif request.query_string and not (event_query or compact):
            raise web.HTTPForbidden()
        payload = None
        if method == 'POST' and not rid:
            body = await self.agy_body(request, {'text', 'request_id'}, {'upload_ids', 'model', 'effort', 'mode', 'permission_mode', 'orchestrator_planner', 'orchestrator_executor'})
            text, ids = body['text'], body.get('upload_ids', [])
            refs = self._resolve_agy_uploads(request, sid, ids)
            if not isinstance(text, str) or len(text) > _AGY_PROMPT_MAX or not (text.strip() or refs):
                raise web.HTTPBadRequest(text=f'请输入指令（最多 {_AGY_PROMPT_MAX} 字）或添加附件')
            payload = {'prompt': text, 'operation': body['request_id'], **self._validate_agy_prefs(body), **self._validate_agy_orch_fields(body)}
            if refs:
                payload['attachments'] = refs
        elif method == 'POST' and action == '/steer':
            body = await self.agy_body(request, {'text'}, {'upload_ids'})
            text, ids = body['text'], body.get('upload_ids', [])
            refs = self._resolve_agy_uploads(request, sid, ids)
            if not isinstance(text, str) or len(text) > _AGY_PROMPT_MAX or not (text.strip() or refs):
                raise web.HTTPBadRequest(text=f'请输入插话内容（最多 {_AGY_PROMPT_MAX} 字）或添加附件')
            payload = {'prompt': text}
            if refs:
                payload['attachments'] = refs
        elif method == 'POST' and action == '/approval':
            body = await self.agy_body(request, {'approval_id', 'decision'}, {'option_id'})
            if (not isinstance(body['approval_id'], str) or not re.fullmatch(r'[a-f0-9]{32}', body['approval_id'])
                    or body['decision'] not in _AGY_APPROVAL_DECISIONS):
                raise web.HTTPBadRequest(text='审批参数无效')
            payload = {'approval_id': body['approval_id'], 'decision': body['decision']}
            if 'option_id' in body:
                opt = body['option_id']
                if not isinstance(opt, str) or not 1 <= len(opt) <= 256 or any(ord(c) < 32 for c in opt):
                    raise web.HTTPBadRequest(text='审批选项无效')
                payload['option_id'] = opt
        elif not (method == 'GET' and action not in ('/cancel', '/approval', '/steer') or method == 'POST' and action == '/cancel'):
            raise web.HTTPForbidden()
        upstream = (path + '?' + request.query_string) if event_query else (path + force_qs)
        override = await self._refresh_agy_compact_override() if action == '/events' else None
        data = await self.anti_json(method, upstream, payload, **({"action": "approve-agy"} if action == "/approval" else {}))

        public = (lambda row: _public_agy_event(row, compact_override=override)) if action == '/events' else (lambda row: _public_run(row, include_approval=bool(rid)))
        if compact:
            offset = max(0, len(data) - 40)
            return web.json_response({'items': [public(row) for row in data[offset:]], 'offset': offset})
        return web.json_response([public(row) for row in data] if isinstance(data, list) else public(data))

    @staticmethod
    async def agy_body(request, keys, optional=frozenset(), *, allow_empty=False):
        try:
            length = request.content_length or 0
            if allow_empty and length == 0 and not request.can_read_body:
                return {}
            raw = await request.content.readexactly(length) if 0 < length <= 131072 else b''
            if allow_empty and not raw:
                return {}
            data = json.loads(raw)
            if request.content_type != 'application/json' or not isinstance(data, dict) or not keys <= data.keys() <= keys | optional:
                raise ValueError()
            if 'request_id' in keys and (not isinstance(data['request_id'], str) or not re.fullmatch(r'[a-f0-9-]{36}', data['request_id'])):
                raise ValueError()
            return data
        except (ValueError, asyncio.IncompleteReadError):
            raise web.HTTPBadRequest(text='Invalid Agy request')


def credential_target(server):
    return CRED_PREFIX + hashlib.sha256(server.encode()).hexdigest()[:20]


def identity():
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / 'identity.json'
    try:
        value = json.loads(path.read_text(encoding='utf-8'))['device']
    except FileNotFoundError:
        config = STATE / 'device.json'
        value = json.loads(config.read_text(encoding='utf-8'))['device'] if config.exists() else secrets.token_hex(12)
        # Exclusive creation prevents two first-start processes choosing different IDs.
        try:
            with path.open('x', encoding='utf-8') as f: json.dump({'device': value}, f)
        except FileExistsError:
            value = json.loads(path.read_text(encoding='utf-8'))['device']
    if len(value) != 24 or any(c not in '0123456789abcdef' for c in value):
        raise ValueError('Invalid local device identity')
    return value


class WindowsCredentialBackend:
    name = 'windows_credman'

    def write(self, target: str, username: str, secret: str) -> None:
        win32cred.CredWrite({'Type': 1, 'TargetName': target, 'UserName': username, 'CredentialBlob': secret, 'Persist': 2}, 0)

    def read(self, target: str) -> str:
        blob = win32cred.CredRead(target, 1)['CredentialBlob']
        return blob.decode('utf-16-le')

    def delete(self, target: str) -> None:
        win32cred.CredDelete(target, 1)


class MacOSKeychainBackend:
    name = 'macos_keychain'

    def write(self, target: str, username: str, secret: str) -> None:
        subprocess.run(
            ['/usr/bin/security', 'add-generic-password', '-U', '-s', target, '-a', username, '-w', secret],
            check=True,
            capture_output=True,
            text=True,
        )

    def read(self, target: str) -> str:
        proc = subprocess.run(
            ['/usr/bin/security', 'find-generic-password', '-s', target, '-w'],
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.rstrip('\r\n')

    def delete(self, target: str) -> None:
        subprocess.run(
            ['/usr/bin/security', 'delete-generic-password', '-s', target],
            check=False,
            capture_output=True,
            text=True,
        )


class FileCredentialBackend:
    """0600-protected JSON credential store for Linux and headless hosts."""
    name = 'file_0600'

    def __init__(self, state_dir=None):
        self.state_dir = Path(state_dir) if state_dir is not None else STATE
        self.path = self.state_dir / 'credentials.json'

    def _load_all(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_all(self, data: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        staged = self.path.with_suffix('.new')
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(str(staged), flags, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.chmod(staged, 0o600)
        staged.replace(self.path)
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)

    def write(self, target: str, username: str, secret: str) -> None:
        data = self._load_all()
        data[target] = {'username': username, 'secret': secret}
        self._save_all(data)

    def read(self, target: str) -> str:
        entry = self._load_all().get(target)
        if not isinstance(entry, dict) or not isinstance(entry.get('secret'), str):
            raise FileNotFoundError(f'Credential not found: {target}')
        return entry['secret']

    def delete(self, target: str) -> None:
        data = self._load_all()
        if target in data:
            del data[target]
            self._save_all(data)


def get_credential_backend(state_dir=None):
    if sys.platform == 'win32' and win32cred is not None:
        return WindowsCredentialBackend()
    if sys.platform == 'darwin':
        return MacOSKeychainBackend()
    return FileCredentialBackend(state_dir)


def credential_backend_name(state_dir=None) -> str:
    return get_credential_backend(state_dir).name


def save_credential(server, device, token, *, state_dir=None):
    get_credential_backend(state_dir).write(credential_target(server), device, token)


def load_credential(server, *, state_dir=None) -> str:
    return get_credential_backend(state_dir).read(credential_target(server))


def delete_credential(server, *, state_dir=None) -> None:
    get_credential_backend(state_dir).delete(credential_target(server))


def save_pair(server, device, name, token, *, state_dir=None):
    root = Path(state_dir) if state_dir is not None else STATE
    root.mkdir(parents=True, exist_ok=True)
    save_credential(server, device, token, state_dir=root)
    path = root / 'device.json'
    staged = path.with_suffix('.new')
    staged.write_text(json.dumps({'server': server, 'device': device, 'name': name}, ensure_ascii=False, indent=2), encoding='utf-8')
    staged.replace(path)


def _sanitize_control_event(msg, *, agy_compact_override=None):
    """Allowlist Hub EventBus frames into minimal safe cloud control-plane events."""
    if not isinstance(msg, dict):
        return None
    topic = msg.get('topic')
    payload = msg.get('payload')
    if not isinstance(topic, str) or not isinstance(payload, dict):
        return None
    if topic == 'session:runtime':
        event_name = 'session.runtime'
    elif topic == 'anti:runtime':
        event_name = 'agy.runtime'
    elif topic in ('agent:title', 'session:changed'):
        event_name = 'session.changed'
    else:
        return None
    clean = {}
    for key, limit in (
        ('session_id', 128),
        ('status', 32),
        ('run_id', 128),
        ('completed_run_id', 128),
        ('outcome', 32),
        ('event_kind', 32),
        ('mode', 32),
        ('permission_mode', 32),
        ('subagent_state', 32),
        ('task_focus', 200),
        ('title', 160),
    ):
        val = payload.get(key)
        if isinstance(val, str) and 1 <= len(val) <= limit and not any(ord(c) < 32 for c in val):
            clean[key] = val
    for int_key in ('queued_count', 'context_used', 'context_size', 'subagent_count'):
        val = payload.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            clean[int_key] = val
    if event_name == 'agy.runtime' and 'context_size' in clean:
        clean['context_size'] = _normalize_agy_context_size(clean['context_size'], agy_compact_override)
    if isinstance(payload.get('background_watching'), bool):
        clean['background_watching'] = payload['background_watching']
    raw_steps = payload.get('task_steps')
    if isinstance(raw_steps, list):
        steps = []
        for item in raw_steps[:16]:
            if isinstance(item, dict):
                st_title = item.get('title')
                st_status = item.get('status')
                if (isinstance(st_title, str) and 1 <= len(st_title) <= 160 and not any(ord(c) < 32 for c in st_title)
                        and st_status in ('pending', 'in_progress', 'done', 'skipped', 'failed')):
                    steps.append({'title': st_title, 'status': st_status})
        clean['task_steps'] = steps
    prompt_type = payload.get('prompt_type')
    if prompt_type in ('question', 'approval'):
        clean['prompt_type'] = prompt_type
    if event_name in ('session.runtime', 'agy.runtime') and 'session_id' not in clean:
        return None
    return event_name, clean


async def pair(server, name, confirm=False):
    proxy = _resolve_cloud_proxy()
    proxy_kw = {'proxy': proxy} if proxy else {}
    async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=30)) as http:
        async with http.post(server + '/v1/agent/pair/start', json={'name': name}, **proxy_kw) as r:
            r.raise_for_status(); data = await r.json()
        print('请在浏览器登录 ' + data['confirm_url'], flush=True)
        print('配对码：' + data['code'] + '（10分钟有效）', flush=True)
        for _ in range(200):
            await asyncio.sleep(3)
            async with http.post(server + '/v1/agent/pair/poll', json={'code': data['code'], 'secret': data['secret']}, **proxy_kw) as r:
                r.raise_for_status(); status = await r.json()
            if status['status'] != 'approved': continue
            if not confirm and input('浏览器已批准配对。允许该账号远程操作这台电脑上的 GA-Hub？输入 YES 确认：').strip() != 'YES':
                raise RuntimeError('Pairing cancelled locally')
            token = secrets.token_urlsafe(48)
            async with http.post(server + '/v1/agent/pair/finish', json={'code': data['code'], 'secret': data['secret'], 'token': token, 'device_id': identity()}, **proxy_kw) as r:
                r.raise_for_status(); done = await r.json()
            save_pair(server, done['device'], name, token)
            print('已绑定：' + name + '。凭证已保存到 Windows 凭据管理器。', flush=True)
            return
        raise RuntimeError('Pair expired')


class LocalGatewayRuntime:
    """Persistent local gateway and loopback HTTP pool shared across WS reconnects."""

    def __init__(self, backend=None):
        self.backend = backend
        self.local = LocalGateway()
        self.local.fixed_backend = backend
        self.local.http = None
        self.local_http = None
        self.runner = None
        self.site = None
        self.port = None

    async def start(self):
        if self.port is not None:
            return
        self.local.http = aiohttp.ClientSession(
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=120),
        )
        self.local_http = aiohttp.ClientSession(
            trust_env=False,
            read_bufsize=1024 * 1024,
            connector=aiohttp.TCPConnector(limit=64),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
        )
        app = web.Application(client_max_size=26 * 1024 * 1024)
        app.router.add_route('*', '/{tail:.*}', self.local.handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await self.site.start()
        self.port = self.site._server.sockets[0].getsockname()[1]

    async def close(self):
        if self.local_http is not None:
            await self.local_http.close()
            self.local_http = None
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
            self.port = None
        if self.local.http is not None:
            await self.local.close()
            self.local.http = None
        else:
            await self.local.progress_hub.close()


async def connect_once(
    server,
    device,
    token,
    backend=None,
    *,
    on_connection=None,
    local_runtime=None,
    on_heartbeat=None,
    on_token_rotated=None,
    diagnostics=None,
):
    owns_runtime = local_runtime is None
    runtime = LocalGatewayRuntime(backend) if owns_runtime else local_runtime
    await runtime.start()
    local = runtime.local
    local_http = runtime.local_http
    port = runtime.port
    http_tasks = {}
    ws_tasks = {}
    open_streams = set()
    req_queues = {}
    out_credits = {}
    negotiated = 1
    health_supported = True
    ping_sent_at = None
    last_ready = False
    drain_delay = None

    async def probe_ready():
        nonlocal health_supported
        try:
            base = await local.backend()
            if health_supported:
                async with local_http.get(
                    base + '/api/health',
                    headers={'Origin': base, 'X-Hub-Liveness': '1'},
                    timeout=aiohttp.ClientTimeout(total=4),
                ) as check:
                    if check.status == 200:
                        info = await check.json()
                        return info.get('status') != 'unavailable'
                    if check.status == 404:
                        health_supported = False
            async with local_http.get(
                base + '/api/sessions',
                headers={'Origin': base},
                timeout=aiohttp.ClientTimeout(total=4),
            ) as check:
                return check.status == 200
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, web.HTTPException):
            return False

    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30),
        ) as cloud_http:
            async def process(ws, data, req_queue=None):
                rid = data['id']
                is_ws = data.get('kind') == 'ws_open'
                try:
                    path = str(data['path'])
                    if not path.startswith('/api/') or path.startswith('//') or '\\' in path or '#' in path or '\r' in path or '\n' in path:
                        raise ValueError('Invalid path')
                    # Never accept an origin, destination, local port or Authorization from cloud.
                    headers = {'Authorization': 'Bearer ' + local.local_secret, 'Origin': 'https://' + gateway.PUBLIC}
                    source = data.get('headers', {})
                    if source.get('Content-Type'): headers['Content-Type'] = source['Content-Type']
                    if source.get('Range'): headers['Range'] = source['Range']
                    if data.get('method') == 'GET' and source.get('If-None-Match'):
                        headers['If-None-Match'] = source['If-None-Match']
                    # Stable, opaque per-browser owner; don't forward cloud session credential.
                    owner = str(source.get('X-Nova-Owner', ''))
                    if len(owner) != 64 or any(c not in '0123456789abcdef' for c in owner): raise ValueError('Invalid owner')
                    headers['Cookie'] = gateway.COOKIE + '=' + owner

                    if is_ws:
                        chat_live = re.fullmatch(r'/api/sessions/([A-Za-z0-9_-]+)/live', path)
                        agy_live = re.fullmatch(
                            r'/api/agy/sessions/([A-Za-z0-9_-]{1,128})/runs/([A-Za-z0-9_-]{1,128})/live(?:\?after=([0-9]{1,15}))?',
                            path,
                        )
                        if chat_live:
                            import copy
                            sid = chat_live.group(1)
                            base = await local.backend()
                            channel = await local.progress_hub.get(base, sid)
                            queue = asyncio.Queue(maxsize=1)
                            channel.listeners.add(queue)
                            open_streams.add(rid)
                            try:
                                await ws.send_json({'kind': 'ws_opened', 'id': rid})

                                async def push_snapshot(frame):
                                    payload = copy.deepcopy(frame)
                                    local.artifacts.decorate(payload, sid, owner)
                                    await ws.send_json({'kind': 'ws_text', 'id': rid, 'data': json.dumps(payload)})

                                await push_snapshot(channel.latest)
                                while True:
                                    update = await queue.get()
                                    if update is None:
                                        break
                                    await push_snapshot(update)
                            finally:
                                open_streams.discard(rid)
                                channel.listeners.discard(queue)
                                channel.last_used = time.monotonic()
                            with contextlib.suppress(Exception):
                                await ws.send_json({'kind': 'ws_closed', 'id': rid})
                            return

                        if agy_live:
                            sid, run_id, after = agy_live.groups()
                            base = await local.backend()
                            compact_override = await local._refresh_agy_compact_override()
                            stream_url = f'{base}/api/anti/sessions/{sid}/runs/{run_id}/events/stream'
                            if after and int(after) > 0:
                                stream_url += f'?after={int(after)}'
                            async with local_http.get(stream_url, headers={'Origin': base}) as sse_resp:
                                if sse_resp.status != 200:
                                    raise ValueError(f'SSE status {sse_resp.status}')
                                open_streams.add(rid)
                                try:
                                    await ws.send_json({'kind': 'ws_opened', 'id': rid})
                                    data_lines = []
                                    async for raw_line in sse_resp.content:
                                        line = raw_line.decode('utf-8', errors='replace').rstrip('\r\n')
                                        if not line:
                                            if data_lines:
                                                raw_json = '\n'.join(data_lines)
                                                data_lines.clear()
                                                try:
                                                    evt = _public_agy_event(json.loads(raw_json), compact_override=compact_override)
                                                except ValueError:
                                                    evt = None
                                                if evt:
                                                    await ws.send_json({'kind': 'ws_text', 'id': rid, 'data': json.dumps(evt)})
                                        elif line.startswith('data:'):
                                            data_lines.append(line[5:].lstrip(' '))
                                    if data_lines:
                                        try:
                                            evt = _public_agy_event(json.loads('\n'.join(data_lines)), compact_override=compact_override)
                                        except ValueError:
                                            evt = None
                                        if evt:
                                            await ws.send_json({'kind': 'ws_text', 'id': rid, 'data': json.dumps(evt)})
                                finally:
                                    open_streams.discard(rid)
                            with contextlib.suppress(Exception):
                                await ws.send_json({'kind': 'ws_closed', 'id': rid})
                            return

                        raise ValueError('Invalid live path')

                    use_binary = negotiated >= 2 and _is_hex_rid(rid)
                    credit_state = None
                    if use_binary:
                        init_credits = max(1, int(data.get('credits', 8)))
                        ev = asyncio.Event()
                        ev.set()
                        credit_state = {'count': init_credits, 'event': ev}
                        out_credits[rid] = credit_state

                    async def send_resp_chunk(chunk_bytes: bytes, flags: int = 0):
                        if diagnostics is not None:
                            diagnostics.bytes_out += len(chunk_bytes)
                        if not use_binary:
                            await ws.send_json({'kind': 'chunk', 'id': rid, 'data': base64.b64encode(chunk_bytes).decode()})
                            return
                        offset = 0
                        total = len(chunk_bytes)
                        while offset < total:
                            piece = chunk_bytes[offset:offset + 65536]
                            offset += len(piece)
                            while credit_state['count'] <= 0:
                                credit_state['event'].clear()
                                if credit_state['count'] <= 0:
                                    await credit_state['event'].wait()
                            credit_state['count'] -= 1
                            if credit_state['count'] <= 0:
                                credit_state['event'].clear()
                            await ws.send_bytes(pack_frame(FRAME_RESP_CHUNK, rid, piece, flags))

                    if req_queue is not None:
                        async def body_stream():
                            total = 0
                            acked = 0
                            while True:
                                item = await req_queue.get()
                                if item is None:
                                    break
                                total += len(item)
                                if total > 26 * 1024 * 1024:
                                    raise ValueError('Body too large')
                                yield item
                                acked += 1
                                if acked >= 4:
                                    acked = 0
                                    with contextlib.suppress(Exception):
                                        await ws.send_json({'kind': 'window_ack', 'id': rid, 'credits': 4})

                        req_data = body_stream()
                    else:
                        body = base64.b64decode(data.get('body', ''), validate=True)
                        if len(body) > 26 * 1024 * 1024:
                            raise ValueError('Body too large')
                        req_data = body

                    async with local_http.request(
                        data['method'],
                        f'http://127.0.0.1:{port}' + path,
                        data=req_data,
                        headers=headers,
                        allow_redirects=False,
                    ) as response:
                        await ws.send_json({
                            'kind': 'headers',
                            'id': rid,
                            'status': response.status,
                            'headers': {
                                k: v for k, v in response.headers.items()
                                if k.lower() in {'content-type', 'content-disposition', 'content-range', 'accept-ranges', 'etag', 'content-length'}
                            },
                        })
                        is_file_resp = path.startswith('/api/sessions/') and '/artifacts/' in path
                        ctype = response.headers.get('Content-Type', '').lower()
                        cenc = response.headers.get('Content-Encoding', '').lower()
                        want_gzip = (
                            use_binary
                            and bool(data.get('accept_gzip'))
                            and not is_file_resp
                            and 'gzip' not in cenc
                            and ctype.startswith(('application/json', 'text/'))
                        )
                        if not want_gzip:
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                await send_resp_chunk(chunk, 0)
                        else:
                            first = None
                            comp = None
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                if first is None:
                                    first = chunk
                                    continue
                                if comp is None:
                                    comp = zlib.compressobj(level=4, wbits=16 + zlib.MAX_WBITS)
                                    compressed = comp.compress(first)
                                    if compressed:
                                        await send_resp_chunk(compressed, FLAG_GZIP)
                                compressed = comp.compress(chunk)
                                if compressed:
                                    await send_resp_chunk(compressed, FLAG_GZIP)
                            if first is not None:
                                if comp is None and len(first) <= 1024:
                                    await send_resp_chunk(first, 0)
                                else:
                                    if comp is None:
                                        comp = zlib.compressobj(level=4, wbits=16 + zlib.MAX_WBITS)
                                        compressed = comp.compress(first)
                                    else:
                                        compressed = b''
                                    tail = compressed + comp.flush()
                                    if tail:
                                        await send_resp_chunk(tail, FLAG_GZIP)
                        await ws.send_json({'kind': 'end', 'id': rid})
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    with contextlib.suppress(Exception):
                        await ws.send_json({'kind': 'error', 'id': rid, 'error': 'Local request failed: ' + type(e).__name__})
                finally:
                    req_queues.pop(rid, None)
                    out_credits.pop(rid, None)
                    open_streams.discard(rid)
                    if is_ws:
                        ws_tasks.pop(rid, None)
                    else:
                        http_tasks.pop(rid, None)

            async def heartbeat(ws):
                nonlocal ping_sent_at, last_ready
                while True:
                    ready = await probe_ready()
                    last_ready = ready
                    ping_sent_at = time.monotonic()
                    await ws.send_json({'kind': 'ping', 'ready': ready})
                    await asyncio.sleep(5)

            async def event_bridge(ws):
                backoff = 3.0
                bucket_tokens = 20.0
                bucket_ts = time.monotonic()
                while not ws.closed:
                    try:
                        base = await local.backend()
                        ws_base = base.replace('http://', 'ws://', 1).replace('https://', 'wss://', 1)
                        url = ws_base + '/ws/events?prefix=session:&prefix=anti:&prefix=agent:title'
                        async with local_http.ws_connect(url, headers={'Origin': base}, heartbeat=25) as local_ws:
                            backoff = 3.0
                            async for evt_msg in local_ws:
                                if ws.closed:
                                    return
                                if evt_msg.type != WSMsgType.TEXT:
                                    continue
                                with contextlib.suppress(ValueError, TypeError):
                                    raw_evt = json.loads(evt_msg.data)
                                    if isinstance(raw_evt, dict) and raw_evt.get('topic') == 'anti:runtime':
                                        payload_obj = raw_evt.get('payload')
                                        if isinstance(payload_obj, dict) and 'context_size' in payload_obj:
                                            await local._refresh_agy_compact_override()
                                    parsed = _sanitize_control_event(raw_evt, agy_compact_override=local._agy_compact_override)
                                    if parsed is None:
                                        continue
                                    evt_name, evt_data = parsed
                                    is_terminal = (
                                        evt_data.get('status') in ('idle', 'error', 'waiting_input')
                                        or bool(evt_data.get('completed_run_id'))
                                    )
                                    now_ts = time.monotonic()
                                    bucket_tokens = min(20.0, bucket_tokens + (now_ts - bucket_ts) * 20.0)
                                    bucket_ts = now_ts
                                    if not is_terminal:
                                        if bucket_tokens < 1.0:
                                            continue
                                        bucket_tokens -= 1.0
                                    await ws.send_json({'kind': 'device_event', 'event': evt_name, 'data': evt_data})
                    except asyncio.CancelledError:
                        raise
                    except aiohttp.WSServerHandshakeError as exc:
                        if exc.status in (403, 404, 405):
                            await asyncio.sleep(60)
                        else:
                            await asyncio.sleep(backoff)
                            backoff = min(15.0, backoff * 2)
                    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
                        await asyncio.sleep(backoff)
                        backoff = min(15.0, backoff * 2)

            pulse = None
            bridge = None
            cloud_proxy = _resolve_cloud_proxy()
            ws_kwargs = {'proxy': cloud_proxy} if cloud_proxy else {}
            try:
                async with cloud_http.ws_connect(
                    server + '/v1/agent/connect',
                    headers={
                        'Authorization': 'Bearer ' + token,
                        'X-Nova-Device': device,
                        'X-Nova-Protocol': str(PROTOCOL_VERSION),
                    },
                    heartbeat=25,
                    max_msg_size=55 * 1024 * 1024,
                    compress=0,
                    **ws_kwargs,
                ) as ws:
                    if on_connection is not None:
                        on_connection(True)
                    if diagnostics is not None:
                        diagnostics.credential_backend = credential_backend_name()
                        diagnostics.record('connected', f'device={device[:8]}…')
                    pulse = asyncio.create_task(heartbeat(ws))
                    print('Nova 已连接，设备：' + device, flush=True)
                    async for msg in ws:
                        if msg.type == WSMsgType.BINARY:
                            if diagnostics is not None:
                                diagnostics.bytes_in += len(msg.data)
                            try:
                                ftype, _flags, rid_hex, payload = unpack_frame(msg.data)
                            except ValueError:
                                continue
                            if ftype == FRAME_REQ_CHUNK:
                                q = req_queues.get(rid_hex)
                                if q is not None:
                                    try:
                                        q.put_nowait(payload)
                                    except asyncio.QueueFull:
                                        task = http_tasks.get(rid_hex)
                                        if task:
                                            task.cancel()
                            continue
                        if msg.type != WSMsgType.TEXT:
                            break
                        if diagnostics is not None:
                            diagnostics.bytes_in += len(msg.data.encode('utf-8'))
                            diagnostics.active_http = len(http_tasks)
                            diagnostics.active_ws = len(ws_tasks)
                        data = json.loads(msg.data)
                        kind = data.get('kind')
                        if kind == 'hello':
                            negotiated = min(PROTOCOL_VERSION, int(data.get('protocol', 1)))
                            if diagnostics is not None:
                                diagnostics.protocol = negotiated
                                diagnostics.capabilities = list(CAPABILITIES) if negotiated >= 2 else []
                                diagnostics.record('hello', f'protocol=v{negotiated}')
                            if negotiated >= 2:
                                initial_ready = await probe_ready()
                                last_ready = initial_ready
                                await ws.send_json({
                                    'kind': 'hello_ack',
                                    'protocol': negotiated,
                                    'connector_version': CONNECTOR_VERSION,
                                    'platform': sys.platform,
                                    'ready': initial_ready,
                                    'capabilities': list(CAPABILITIES),
                                })
                                if bridge is None:
                                    bridge = asyncio.create_task(event_bridge(ws))
                        elif kind == 'pong':
                            if ping_sent_at is not None and on_heartbeat is not None:
                                rtt_ms = max(0, int((time.monotonic() - ping_sent_at) * 1000))
                                on_heartbeat(ready=last_ready, rtt_ms=rtt_ms)
                                ping_sent_at = None
                        elif kind == 'draining':
                            try:
                                ms = int(data.get('reconnect_after_ms', 1500))
                            except (TypeError, ValueError):
                                ms = 1500
                            drain_delay = max(0.2, min(30.0, ms / 1000.0))
                            if diagnostics is not None:
                                diagnostics.record('draining', f'reconnect_after={ms}ms')
                        elif kind == 'token_rotate':
                            rot_id = data.get('id')
                            new_token = data.get('token')
                            if (
                                not isinstance(rot_id, str)
                                or not isinstance(new_token, str)
                                or not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', new_token)
                            ):
                                await ws.send_json({'kind': 'token_rotate_ack', 'id': rot_id, 'ok': False, 'error': 'Invalid rotation payload'})
                            elif on_token_rotated is None:
                                await ws.send_json({'kind': 'token_rotate_ack', 'id': rot_id, 'ok': False, 'error': 'Token rotation unsupported'})
                            else:
                                try:
                                    await asyncio.to_thread(on_token_rotated, new_token)
                                    await ws.send_json({'kind': 'token_rotate_ack', 'id': rot_id, 'ok': True})
                                    if diagnostics is not None:
                                        diagnostics.record('token_rotated', 'credential updated')
                                except Exception as exc:
                                    await ws.send_json({'kind': 'token_rotate_ack', 'id': rot_id, 'ok': False, 'error': type(exc).__name__})
                                    if diagnostics is not None:
                                        diagnostics.record('token_rotate_failed', type(exc).__name__, level='error')
                        elif kind == 'window_ack':
                            state = out_credits.get(data.get('id'))
                            if state is not None:
                                state['count'] += int(data.get('credits', 0))
                                if state['count'] > 0:
                                    state['event'].set()
                        elif kind == 'ws_open':
                            if len(ws_tasks) >= 16:
                                await ws.send_json({'kind': 'error', 'id': data['id'], 'error': 'Device busy'})
                            else:
                                ws_tasks[data['id']] = asyncio.create_task(process(ws, data))
                        elif kind in ('request', 'request_start'):
                            if len(http_tasks) >= 24:
                                await ws.send_json({'kind': 'error', 'id': data['id'], 'error': 'Device busy'})
                            else:
                                rq = None
                                if kind == 'request_start':
                                    rq = asyncio.Queue(maxsize=16)
                                    req_queues[data['id']] = rq
                                http_tasks[data['id']] = asyncio.create_task(process(ws, data, req_queue=rq))
                        elif kind == 'request_end':
                            q = req_queues.get(data.get('id'))
                            if q is not None:
                                with contextlib.suppress(asyncio.QueueFull):
                                    q.put_nowait(None)
                        elif kind == 'ws_text':
                            rid = data.get('id')
                            if rid in open_streams:
                                with contextlib.suppress(ValueError, TypeError):
                                    if json.loads(data.get('data', '{}')) == {'type': 'ping'}:
                                        await ws.send_json({'kind': 'ws_text', 'id': rid, 'data': '{"type":"pong"}'})
                        elif kind == 'cancel':
                            rid = data.get('id')
                            task = http_tasks.get(rid) or ws_tasks.get(rid)
                            if task:
                                task.cancel()
            finally:
                if on_connection is not None:
                    on_connection(False)
                if diagnostics is not None:
                    diagnostics.active_http = 0
                    diagnostics.active_ws = 0
                    diagnostics.record('disconnected', 'draining' if drain_delay is not None else 'closed')
                active = list(http_tasks.values()) + list(ws_tasks.values()) + [t for t in (pulse, bridge) if t is not None]
                for task in active:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
    finally:
        if owns_runtime:
            await runtime.close()
    return drain_delay


async def run(backend=None, *, on_connection=None, on_heartbeat=None, state_dir=None, diagnostics=None):
    base_state = Path(state_dir) if state_dir is not None else STATE
    lock_handle = acquire_instance_lock(base_state)
    runtime = LocalGatewayRuntime(backend)
    try:
        config = json.loads((base_state / 'device.json').read_text(encoding='utf-8'))
        server = config['server']
        token = load_credential(server, state_dir=base_state)
        if diagnostics is not None:
            diagnostics.credential_backend = credential_backend_name(base_state)

        def handle_token_rotated(new_token: str):
            nonlocal token
            save_credential(server, config['device'], new_token, state_dir=base_state)
            token = new_token

        delay = 2
        attempts = 0
        while True:
            connected_at = None
            drain_delay = None
            if attempts > 0 and diagnostics is not None:
                diagnostics.reconnect_count += 1
            attempts += 1

            def handle_conn(state: bool):
                nonlocal connected_at
                if state:
                    connected_at = time.monotonic()
                if on_connection is not None:
                    on_connection(state)

            try:
                drain_delay = await connect_once(
                    server,
                    config['device'],
                    token,
                    backend,
                    on_connection=handle_conn,
                    local_runtime=runtime,
                    on_heartbeat=on_heartbeat,
                    on_token_rotated=handle_token_rotated,
                    diagnostics=diagnostics,
                )
            except aiohttp.WSServerHandshakeError as e:
                if e.status in (401, 403):
                    if diagnostics is not None:
                        diagnostics.record('auth_error', f'HTTP {e.status}', level='error')
                    raise ConnectorAuthError('设备已撤销或凭证无效，请重新配对。') from e
                if diagnostics is not None:
                    diagnostics.record('handshake_error', f'HTTP {e.status}', level='warn')
                print('连接暂不可用：' + type(e).__name__, flush=True)
            except (asyncio.CancelledError, ConnectorAuthError, ConnectorConflictError):
                raise
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                if diagnostics is not None:
                    diagnostics.record('connect_error', type(e).__name__, level='warn')
                print('连接中断：' + type(e).__name__, flush=True)
            except Exception as e:
                if diagnostics is not None:
                    diagnostics.record('unexpected_error', type(e).__name__, level='error')
                print('连接异常，稍后重试：' + type(e).__name__, flush=True)

            if drain_delay is not None:
                delay = 2
                await asyncio.sleep(random.uniform(drain_delay, drain_delay + 0.5))
                continue

            if connected_at is not None and time.monotonic() - connected_at >= 10.0:
                delay = 2
            await asyncio.sleep(random.uniform(delay * 0.5, delay))
            delay = min(60, delay * 2)
    finally:
        await runtime.close()
        release_instance_lock(lock_handle)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Nova GA-Hub 远程连接器')
    parser.add_argument('command', choices=['pair', 'run'])
    parser.add_argument('--server', default='https://nova.lunadash.me')
    parser.add_argument('--name', default=os.environ.get('COMPUTERNAME', 'GA-Hub'))
    parser.add_argument('--confirm-local', action='store_true', help='explicit local administrator confirmation for unattended setup')
    args = parser.parse_args()
    if urlsplit(args.server).scheme != 'https': parser.error('HTTPS required')
    try:
        asyncio.run(pair(args.server.rstrip('/'), args.name, args.confirm_local) if args.command == 'pair' else run())
    except (KeyboardInterrupt, EOFError): pass
