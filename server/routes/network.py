"""Unified proxy governance routes across Gyra's outbound channels."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..desktop_auth import require_desktop_instance
from ..services import agy_profile, network_proxy

router = APIRouter(prefix="/api/network", tags=["network"])


class AgyProxyProbeResp(BaseModel):
    ok: bool
    reason: str | None = None
    source: str | None = None
    message: str = ""
    mode: str | None = None
    display: str = ""


class NetworkChannelStatus(BaseModel):
    id: str
    label: str
    requirement: Literal["mandatory", "optional", "always_direct", "direct_default", "per_model"]
    effective_mode: str
    effective_proxy: str = ""
    detail: str = ""


class NetworkGovernanceResp(BaseModel):
    system_proxy: str = ""
    system_proxy_source: str | None = None
    system_pac_detected: bool = False
    download_proxy: str = ""
    effective_download_proxy: str = ""
    download_env_override: bool = False
    agy_mode: Literal["system", "custom"] = "system"
    agy_proxy: str = ""
    effective_agy_proxy: str = ""
    agy_env_override: bool = False
    agy_probe: AgyProxyProbeResp
    mykey_sync_mode: Literal["direct", "system", "updates_proxy"] = "direct"
    nova_mode: Literal["direct", "system", "updates_proxy"] = "direct"
    channels: list[NetworkChannelStatus] = Field(default_factory=list)


class NetworkGovernancePatchReq(BaseModel):
    download_proxy: str | None = Field(default=None, max_length=512)
    agy_mode: Literal["system", "custom"] | None = None
    agy_proxy: str | None = Field(default=None, max_length=512)
    mykey_sync_mode: Literal["direct", "system", "updates_proxy"] | None = None
    nova_mode: Literal["direct", "system", "updates_proxy"] | None = None


@router.get("/proxy", response_model=NetworkGovernanceResp, dependencies=[Depends(require_desktop_instance)])
def get_network_proxy() -> dict:
    """Return system proxy detection, Agy proxy probe, and channel policies."""
    return network_proxy.get_network_governance_config(check_agy_tcp=True)


@router.put("/proxy", response_model=NetworkGovernanceResp, dependencies=[Depends(require_desktop_instance)])
def save_network_proxy(body: NetworkGovernancePatchReq) -> dict:
    """Persist proxy governance configuration across local config and OS store."""
    try:
        return network_proxy.save_network_governance_config(
            download_proxy=body.download_proxy,
            agy_mode=body.agy_mode,
            agy_proxy=body.agy_proxy,
            mykey_sync_mode=body.mykey_sync_mode,
            nova_mode=body.nova_mode,
            check_agy_tcp=True,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/probe-agy", response_model=AgyProxyProbeResp, dependencies=[Depends(require_desktop_instance)])
def probe_agy_proxy() -> dict:
    """Actively probe whether Agy's mandatory proxy resolves and accepts TCP."""
    state = agy_profile.agy_proxy_status(check_reachable=True)
    return {
        "ok": bool(state.get("ok")),
        "reason": state.get("reason"),
        "source": state.get("source"),
        "message": state.get("message") or "",
        "mode": state.get("mode"),
        "display": state.get("display") or "",
    }
