"""mykey HTTP 适配层 — 业务全部在 services/mykey_service.py。

路由只做三件事：请求模型、线程投递（文件 IO / 网络都不占事件循环）、
把服务层的 :class:`MykeyHttpError` 一对一翻译成 HTTPException。
"""
from __future__ import annotations

import asyncio
import functools
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ..desktop_auth import require_desktop_instance

from ..schemas import (
    MyKeyAutoSyncSettings,
    MyKeyAutoSyncStatus,
    MyKeyBackupListResp,
    MyKeyDataResp,
    MyKeyMutationReq,
    MyKeyOnboardingExportResp,
    MyKeyOnboardingImportReq,
    MyKeyOnboardingImportResp,
    MyKeyOpenResp,
    MyKeySessionTestResp,
    MyKeySyncConfigReq,
    MyKeySyncConfigResp,
    MyKeySyncKeyReq,
    MyKeySyncKeyResp,
    MyKeySyncResultResp,
    MyKeySyncStatusResp,
    MyKeySyncTestResp,
    MyKeySyncUploadReq,
    MyKeySyncWriteKeyReq,
    MyKeyWriteResp,
    RawWriteReq,
)
from ..services import mykey_service

router = APIRouter(prefix="/api/mykey", tags=["mykey"], dependencies=[Depends(require_desktop_instance)])


def _translated(fn):
    """Re-raise the service's MykeyHttpError as an equivalent HTTPException."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except mykey_service.MykeyHttpError as e:
            raise HTTPException(e.status_code, e.detail) from e
    return wrapper


@router.get("")
@_translated
async def get_mykey() -> MyKeyDataResp:
    return await asyncio.to_thread(mykey_service.read_mykey)


@router.put("/raw")
@_translated
async def put_raw(req: RawWriteReq) -> MyKeyWriteResp:
    return await asyncio.to_thread(mykey_service.write_raw, req.raw)


@router.post("/mutation")
@_translated
async def mutate_mykey(req: MyKeyMutationReq) -> MyKeyWriteResp:
    return await asyncio.to_thread(
        mykey_service.mutate_mykey,
        req.action,
        req.var,
        req.new_var,
        req.fields,
        req.type,
        req.expected_raw,
    )


@router.post("/sessions/{var}/test")
@_translated
async def test_session(var: str) -> MyKeySessionTestResp:
    """Ping a single mykey session by variable name."""
    return await asyncio.to_thread(mykey_service.test_session_sync, var)


@router.get("/backups")
@_translated
async def list_backups() -> MyKeyBackupListResp:
    return await asyncio.to_thread(mykey_service.list_backups)


@router.post("/backups/{name}/restore")
@_translated
async def restore_backup(name: str) -> MyKeyWriteResp:
    return await asyncio.to_thread(mykey_service.restore_backup, name)


@router.get("/sync/status", response_model=MyKeySyncStatusResp)
@_translated
async def get_mykey_sync_status() -> MyKeySyncStatusResp:
    """Inspect remote vs local sync state and masked structured diff."""
    return await asyncio.to_thread(mykey_service.sync_status)


@router.post("/sync/test", response_model=MyKeySyncTestResp)
@_translated
async def test_mykey_sync_connection() -> MyKeySyncTestResp:
    """Run read-only connection, TLS, decryption, and permission diagnostics."""
    return await asyncio.to_thread(mykey_service.test_sync_connection)


@router.post("/sync/upload")
@_translated
async def sync_upload_mykey(
    req: Annotated[MyKeySyncUploadReq | None, Body()] = None,
) -> MyKeySyncResultResp:
    """Encrypt and upload current GA_ROOT/mykey.py to the configured sync server."""
    payload = req or MyKeySyncUploadReq()
    return await asyncio.to_thread(
        mykey_service.sync_upload,
        expected_etag=payload.expected_etag,
        force=payload.force,
    )


@router.post("/sync/fetch")
@_translated
async def sync_fetch_mykey() -> MyKeySyncResultResp:
    """Fetch remote config in one round-trip and apply only if changed."""
    from ..services.mykey_auto_sync import checked_fetch
    return await asyncio.to_thread(checked_fetch)


@router.post("/open")
@_translated
async def open_mykey_file() -> MyKeyOpenResp:
    """Open mykey.py in system default editor."""
    return await asyncio.to_thread(mykey_service.open_mykey_file)


def _auto_sync(request: Request):
    services = getattr(request.app.state, "services", None)
    service = getattr(services, "mykey_sync", None)
    if service is None:
        raise HTTPException(503, "自动同步服务尚未启动")
    return service


@router.get("/sync/config", response_model=MyKeySyncConfigResp)
@_translated
async def get_mykey_sync_config() -> MyKeySyncConfigResp:
    """Read the locally configured mykey sync server URL."""
    return await asyncio.to_thread(mykey_service.get_sync_config)


@router.put("/sync/config", response_model=MyKeySyncConfigResp)
@_translated
async def save_mykey_sync_config(req: MyKeySyncConfigReq) -> MyKeySyncConfigResp:
    """Persist the mykey sync server URL to local config.json."""
    return await asyncio.to_thread(mykey_service.save_sync_config, req.sync_url)


@router.get("/sync/key", response_model=MyKeySyncKeyResp)
@_translated
async def get_mykey_sync_key() -> MyKeySyncKeyResp:
    """Return non-secret status of read key & upload token."""
    return await asyncio.to_thread(mykey_service.get_sync_key_status)


@router.put("/sync/key", response_model=MyKeySyncKeyResp)
@_translated
async def save_mykey_sync_key(req: MyKeySyncKeyReq) -> MyKeySyncKeyResp:
    """Persist or clear the read-only sync passphrase in OS credential storage."""
    return await asyncio.to_thread(mykey_service.save_sync_key, req.sync_key, clear=req.clear)


@router.put("/sync/write-key", response_model=MyKeySyncKeyResp)
@_translated
async def save_mykey_write_key(req: MyKeySyncWriteKeyReq) -> MyKeySyncKeyResp:
    """Persist or clear the independent upload token in OS credential storage."""
    return await asyncio.to_thread(mykey_service.save_write_token, req.write_token, clear=req.clear)


@router.post("/sync/onboarding/export", response_model=MyKeyOnboardingExportResp)
@_translated
async def export_mykey_onboarding() -> MyKeyOnboardingExportResp:
    """Export a single read-only onboarding code (URL + read key only)."""
    return await asyncio.to_thread(mykey_service.export_onboarding_code)


@router.post("/sync/onboarding/import", response_model=MyKeyOnboardingImportResp)
@_translated
async def import_mykey_onboarding(req: MyKeyOnboardingImportReq) -> MyKeyOnboardingImportResp:
    """Import a read-only onboarding code into config + OS credential storage."""
    return await asyncio.to_thread(mykey_service.import_onboarding_code, req.code)


@router.get("/sync/auto", response_model=MyKeyAutoSyncStatus)
async def auto_sync_status(request: Request) -> MyKeyAutoSyncStatus:
    return _auto_sync(request).status()


@router.put("/sync/auto", response_model=MyKeyAutoSyncStatus)
async def auto_sync_settings(request: Request, body: MyKeyAutoSyncSettings) -> MyKeyAutoSyncStatus:
    return await asyncio.to_thread(_auto_sync(request).configure, body.enabled, body.mode)
