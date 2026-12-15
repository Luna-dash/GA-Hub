"""Local-only HTTP routes for the opt-in Nova connector."""
from __future__ import annotations

import asyncio
import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr

from ..origin_policy import TAURI_UI_ORIGINS
from ..services.nova_service import NovaService, NovaServiceError


class NovaAccountRequest(BaseModel):
    username: str = Field(min_length=3, max_length=100)
    password: SecretStr = Field(min_length=10, max_length=256)
    name: str = Field(default="Gyra", min_length=1, max_length=80)
    invite: SecretStr | None = None
    confirm: bool = False


class NovaDiagnosticEvent(BaseModel):
    ts: float
    level: str = "info"
    event: str
    detail: str = ""


class NovaDiagnosticsResp(BaseModel):
    protocol: int | None = None
    capabilities: list[str] = Field(default_factory=list)
    credential_backend: str | None = None
    active_http: int = 0
    active_ws: int = 0
    reconnect_count: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    events: list[NovaDiagnosticEvent] = Field(default_factory=list)


class NovaStatusResp(BaseModel):
    model_config = {"extra": "allow"}

    device: str | None = None
    device_name: str | None = None
    paired: bool | None = None
    running: bool = False
    connected: bool = False
    paused: bool = False
    rtt_ms: int | None = None
    last_connected_at: float | None = None
    error: str | None = None
    error_detail: str | None = None
    connector_version: str | None = None
    diagnostics: NovaDiagnosticsResp | None = None
    server: str | None = None
    local_token: str | None = None


def _guard(request: Request, nonce: str) -> None:
    if not request.client or request.client.host not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(403, "Local configuration only")
    if request.method != "GET":
        origin = request.headers.get("origin", "")
        if origin not in {str(request.base_url).rstrip("/"), *TAURI_UI_ORIGINS} or not secrets.compare_digest(
            request.headers.get("x-nova-local", ""),
            nonce,
        ):
            raise HTTPException(403, "Local Nova confirmation required")


async def _run(coro):
    try:
        return await coro
    except NovaServiceError as exc:
        raise HTTPException(exc.status, exc.detail) from exc


def build_nova_router(service: NovaService) -> APIRouter:
    router = APIRouter()

    @router.get("/nova/status")
    async def status(r: Request):
        _guard(r, service.nonce)
        return await asyncio.to_thread(service.snapshot)

    @router.get("/nova/settings", response_model=NovaStatusResp)
    async def settings(r: Request):
        _guard(r, service.nonce)
        return JSONResponse(
            {**(await asyncio.to_thread(service.snapshot)), "local_token": service.nonce},
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/nova/associate", response_model=NovaStatusResp)
    async def associate(r: Request, body: NovaAccountRequest):
        _guard(r, service.nonce)
        return await _run(
            service.account_action(
                username=body.username,
                password=body.password.get_secret_value(),
                name=body.name,
                invite=body.invite.get_secret_value() if body.invite else None,
                confirm=body.confirm,
            )
        )

    @router.post("/nova/revoke", response_model=NovaStatusResp)
    async def revoke(r: Request, body: NovaAccountRequest):
        _guard(r, service.nonce)
        return await _run(
            service.account_action(
                username=body.username,
                password=body.password.get_secret_value(),
                name=body.name,
                confirm=body.confirm,
                unlink=True,
            )
        )

    @router.post("/nova/reconnect", response_model=NovaStatusResp)
    async def reconnect(r: Request):
        _guard(r, service.nonce)
        return await _run(service.reconnect())

    @router.post("/nova/pause", response_model=NovaStatusResp)
    async def pause(r: Request):
        _guard(r, service.nonce)
        return await _run(service.pause())

    @router.post("/nova/resume", response_model=NovaStatusResp)
    async def resume(r: Request):
        _guard(r, service.nonce)
        return await _run(service.resume())

    return router
