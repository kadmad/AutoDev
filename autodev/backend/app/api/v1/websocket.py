import json
import asyncio
import redis.asyncio as aioredis
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from sqlalchemy import select
from uuid import UUID
from jose import JWTError, jwt

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.user import User
from app.models.project import Project
from app.models.pipeline_run import PipelineRun
from app.services.redis_service import get_log_buffer

router = APIRouter()


async def _user_id_from_token(token: str | None) -> str | None:
    """Validate a JWT passed as a query parameter (browsers can't set WS headers)."""
    if not token:
        return None
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        sub = payload.get("sub")
        if not sub:
            return None
        async with AsyncSessionLocal() as db:
            user = (await db.execute(select(User).where(User.id == UUID(sub)))).scalar_one_or_none()
            return str(user.id) if user else None
    except Exception:
        return None


@router.websocket("/ws/pipeline/{run_id}")
async def pipeline_websocket(websocket: WebSocket, run_id: str, token: str | None = Query(None)):
    # Authenticate + authorise BEFORE streaming anything: logs can contain source code and paths.
    user_id = await _user_id_from_token(token)
    await websocket.accept()
    if not user_id:
        await websocket.close(code=4001)
        return
    try:
        owns = False
        async with AsyncSessionLocal() as db:
            owns = (await db.execute(
                select(PipelineRun.id)
                .join(Project, Project.id == PipelineRun.project_id)
                .where(PipelineRun.id == UUID(run_id), Project.user_id == UUID(user_id))
            )).scalar_one_or_none() is not None
    except Exception:
        owns = False
    if not owns:
        await websocket.close(code=4003)
        return

    # 1. Replay buffered logs so late-connecting clients see everything
    buffered = get_log_buffer(run_id)
    for msg in buffered:
        try:
            await websocket.send_text(msg)
        except Exception:
            return

    # 2. Subscribe to live pub/sub for new messages going forward
    r = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = r.pubsub()
    channels = [
        f"pipeline:logs:{run_id}",
        f"pipeline:status:{run_id}",
    ]
    await pubsub.subscribe(*channels)

    try:
        async for message in pubsub.listen():
            if message["type"] == "message":
                await websocket.send_text(message["data"])
    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": str(e)}))
        except Exception:
            pass
    finally:
        await pubsub.unsubscribe(*channels)
        await pubsub.close()
        await r.aclose()


@router.websocket("/ws/pipelines")
async def user_pipelines_ws(websocket: WebSocket, token: str = Query(...)):
    """User-level WebSocket: pushes pipeline_update events for all pipelines owned by user."""
    user_id = await _user_id_from_token(token)

    await websocket.accept()

    if not user_id:
        await websocket.close(code=4001)
        return

    r = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = r.pubsub()
    channel = f"user:pipelines:{user_id}"
    await pubsub.subscribe(channel)

    try:
        async for message in pubsub.listen():
            if message["type"] == "message":
                await websocket.send_text(message["data"])
    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": str(e)}))
        except Exception:
            pass
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.close()
        await r.aclose()
