"""工作台 WebSocket 双向转发、活动保活和授权复核。"""

import asyncio
import logging
import time
from contextlib import suppress

from agent_bridge.core.domain import AccessDenied, AgentBridgeError

logger = logging.getLogger(__name__)


async def pump_workspace_websocket(
    upstream,
    receive,
    send,
    observer=None,
    *,
    validate_ws,
    touch_ws,
    touch_interval: float,
    revalidate_interval: float,
) -> None:
    """消息触发节流保活，空闲期间只复核权限。任一任务结束都关闭连接。"""
    last_touch = None
    close = {"type": "websocket.close", "code": 1000}

    async def touch_activity():
        nonlocal last_touch
        now = time.monotonic()
        if touch_ws is None or (last_touch is not None and now - last_touch < touch_interval):
            return
        last_touch = now
        await asyncio.to_thread(touch_ws)

    async def watch_access():
        while True:
            await asyncio.sleep(revalidate_interval)
            if not await asyncio.to_thread(validate_ws):
                raise AccessDenied("工作台授权或实例已变更")

    async def upstream_to_client():
        async for message in upstream:
            await touch_activity()
            if observer is not None and isinstance(message, str):
                observer.server_frame(message)
            field = "text" if isinstance(message, str) else "bytes"
            await send({"type": "websocket.send", field: message})

    async def client_to_upstream():
        while True:
            message = await receive()
            if message["type"] == "websocket.disconnect":
                close["code"] = int(message.get("code") or 1000)
                return
            if message["type"] != "websocket.receive":
                continue
            await touch_activity()
            data = message.get("bytes")
            if data is None:
                data = str(message.get("text") or "")
                if observer is not None:
                    observer.client_frame(data)
            await upstream.send(data)

    tasks = [asyncio.create_task(upstream_to_client()), asyncio.create_task(client_to_upstream())]
    if validate_ws is not None:
        tasks.append(asyncio.create_task(watch_access()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except AgentBridgeError:
        close.update(code=1008, reason="工作台访问权限已失效")
    except Exception:
        logger.info("工作台 WebSocket 连接结束", exc_info=True)
        close.update(code=1011, reason="工作台连接中断")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(Exception):
            await send(close)
