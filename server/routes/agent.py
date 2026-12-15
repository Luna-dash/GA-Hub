"""LLM list, global fallback switch, and chat-retry configuration routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from ..schemas import (
    ChatRetryConfigReq,
    LLMListResp,
    LLMSwitch,
)
from ..services.agent_service import AgentService
from ..services.chat_retry import load_chat_retry_config, save_chat_retry_config

router = APIRouter()


def svc() -> AgentService:
    return AgentService.instance()


@router.get("/api/agent/chat-retry-config", response_model=ChatRetryConfigReq)
async def get_chat_retry_config():
    return await asyncio.to_thread(lambda: load_chat_retry_config().to_dict())


@router.put("/api/agent/chat-retry-config", response_model=ChatRetryConfigReq)
async def put_chat_retry_config(req: ChatRetryConfigReq):
    return await asyncio.to_thread(lambda: save_chat_retry_config(req.model_dump()).to_dict())


# ── LLMs ─────────────────────────────────────────────────────────
@router.get("/api/llms", response_model=LLMListResp)
async def list_llms():
    # list_llms reloads mykey.py and rebuilds LLM clients — worker thread.
    return {"llms": await asyncio.to_thread(svc().list_llms)}


@router.post("/api/llms/switch")
async def switch_llm(req: LLMSwitch):
    try:
        return await asyncio.to_thread(svc().switch_llm, req.index)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
