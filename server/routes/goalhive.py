"""Goal/Hive WebSocket routes."""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..origin_policy import is_allowed_ui_origin
from ..services.goalhive_service import get_goalhive_service

log = logging.getLogger(__name__)
router = APIRouter()


@router.websocket("/ws/goalhive")
async def ws_goalhive(ws: WebSocket):
    """Independent Goal/Hive chat WebSocket.
    
    Protocol:
        IN:  {"type": "submit", "text": "...", "mode": "goal"|"hive", "llm_index": int|null}
             {"type": "abort"}
             {"type": "reset"}
        OUT: {"type": "snapshot", "messages": [...]}
             {"type": "update", "messages": [...]}
    """
    origin = ws.headers.get("origin")
    if not is_allowed_ui_origin(origin, ws.headers.get("host")):
        log.warning("goalhive_ws_rejected origin=%r", origin)
        await ws.close(code=1008, reason="Forbidden origin")
        return
    await ws.accept()
    service = get_goalhive_service()
    ws_app = getattr(ws, "app", None)
    services = getattr(getattr(ws_app, "state", None), "services", None)
    if services is not None and hasattr(services, "goalhive") and services.goalhive is None:
        services.goalhive = service
    
    # Send initial snapshot
    try:
        await ws.send_json({
            "type": "snapshot",
            "messages": service.get_messages(),
        })
    except Exception as e:
        log.warning("failed to send initial snapshot: %s", e)
        return
    
    # Spawn update broadcaster
    update_task = asyncio.create_task(_broadcast_updates(ws, service))
    
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            
            msg_type = msg.get("type")
            
            if msg_type == "submit":
                text = msg.get("text", "")
                mode = msg.get("mode", "goal")
                llm_index = msg.get("llm_index")
                subagent_llm_index = msg.get("subagent_llm_index")
                service.submit(
                    text,
                    mode=mode,
                    llm_index=llm_index,
                    subagent_llm_index=subagent_llm_index,
                )
            
            elif msg_type == "abort":
                service.abort()
            
            elif msg_type == "reset":
                service.reset()
                await ws.send_json({
                    "type": "snapshot",
                    "messages": service.get_messages(),
                })
    
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.exception("ws_goalhive error: %s", e)
    finally:
        update_task.cancel()
        try:
            await update_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


async def _broadcast_updates(ws: WebSocket, service):
    """Event-driven broadcaster: 0 Hz when idle, coalesced at ~100ms while streaming."""
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    unsub = service.subscribe_changes(loop, changed) if hasattr(service, "subscribe_changes") else None
    last_version = service.version() if hasattr(service, "version") else -1
    last_state = ""
    try:
        while True:
            if unsub is not None:
                await changed.wait()
                changed.clear()
                # Coalesce rapid token bursts without burning CPU on idle sockets.
                await asyncio.sleep(0.1)
                changed.clear()
                cur_version = service.version()
                if cur_version == last_version:
                    continue
                last_version = cur_version
                messages = service.get_messages()
                await ws.send_json({"type": "update", "messages": messages})
            else:
                await asyncio.sleep(0.2)
                messages = service.get_messages()
                state = json.dumps(messages, ensure_ascii=False)
                if state != last_state:
                    last_state = state
                    await ws.send_json({"type": "update", "messages": messages})
    except Exception:
        return
    finally:
        if unsub is not None:
            unsub()
