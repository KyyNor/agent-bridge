"""桌面客户端读取个人工作台结算与重新授权定位会话。"""

import asyncio
import re

from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect
from starlette.requests import HTTPConnection
from fastapi.responses import JSONResponse

from agent_bridge.agent_workspace.completions import CompletionInbox, Receipt
from agent_bridge.agent_workspace.web_mode import is_isolated_client_user_agent
from agent_bridge.api.routes.workspace_terminal import require_same_origin
from agent_bridge.core.domain import AccessDenied, AgentBridgeError, NotFound


def create_completion_routes(service, identity_resolver, inbox: CompletionInbox) -> APIRouter:
    router = APIRouter(prefix="/api/v1/agent-workspace/client/completions")

    def actor(request: HTTPConnection) -> str:
        if not is_isolated_client_user_agent(request.headers.get("user-agent", "")):
            raise AccessDenied("完成提醒仅供隔离客户端使用")
        current = identity_resolver.resolve_base(request)
        if current.source != "web_sso" or identity_resolver.resolve(request).source != "web_sso":
            raise AccessDenied("请使用当前工作台的登录身份查看完成提醒")
        return current.user_id

    def current_runtime(receipt: Receipt) -> tuple[str, str | None] | None:
        try:
            runtime = service.workspace_runtime(receipt.agent)
            return runtime.authorize_personal_runtime_target(receipt.actor, receipt.target)
        except AgentBridgeError:
            return None

    def feed(user_id: str, cursor: str, pending: str) -> dict:
        next_cursor, receipts = inbox.since(user_id, cursor)
        checks = {}
        def authorized(receipt: Receipt) -> bool:
            key = (receipt.agent, receipt.target)
            if key not in checks:
                checks[key] = current_runtime(receipt)
            runtime = checks[key]
            return runtime is not None and runtime[0] == receipt.generation

        events = [receipt.payload() for receipt in receipts if authorized(receipt)]
        revoked = []
        for receipt_id in dict.fromkeys(pending.split(",")[:64]):
            if not re.fullmatch(r"[a-f0-9]{32}", receipt_id):
                continue
            receipt = inbox.get(user_id, receipt_id)
            if receipt is None or not authorized(receipt):
                revoked.append(receipt_id)
        return {"cursor": next_cursor, "events": events, "revoked": revoked}

    def destination(user_id: str, receipt_id: str) -> dict:
        receipt = inbox.get(user_id, receipt_id)
        runtime = current_runtime(receipt) if receipt else None
        if receipt is None or runtime is None or runtime[0] != receipt.generation:
            raise NotFound("此工作台会话暂不可访问")
        return {"agent": receipt.agent, "session": receipt.completion.session, "profile": runtime[1]}

    @router.get("")
    def completion_feed(
        request: Request, cursor: str = Query(default="", max_length=55), pending: str = Query(default="", max_length=2111),
    ) -> JSONResponse:
        require_same_origin(request)
        return JSONResponse(feed(actor(request), cursor, pending), headers={"Cache-Control": "no-store"})

    @router.get("/{receipt_id}")
    def completion_destination(request: Request, receipt_id: str) -> JSONResponse:
        require_same_origin(request)
        return JSONResponse(destination(actor(request), receipt_id), headers={"Cache-Control": "no-store"})

    async def reply(socket: WebSocket, operation, *values: str) -> None:
        host = socket.headers.get("host")
        scheme = "https" if socket.url.scheme == "wss" else "http"
        if (
            not host or socket.headers.get("origin") != f"{scheme}://{host}"
            or socket.headers.get("sec-fetch-site") == "cross-site"
            or not is_isolated_client_user_agent(socket.headers.get("user-agent", ""))
        ):
            await socket.close(code=1008)
            return
        try:
            data = await asyncio.to_thread(lambda: operation(actor(socket), *values))
            result = {"status": 200, "data": data}
        except AgentBridgeError as exc:
            result = {"status": exc.status_code}
        try:
            await socket.accept()
            await socket.send_json(result)
            await socket.close()
        except WebSocketDisconnect:
            return

    @router.websocket("")
    async def completion_feed_socket(
        socket: WebSocket, cursor: str = Query(default="", max_length=55), pending: str = Query(default="", max_length=2111),
    ) -> None:
        await reply(socket, feed, cursor, pending)

    @router.websocket("/{receipt_id}")
    async def completion_destination_socket(socket: WebSocket, receipt_id: str) -> None:
        await reply(socket, destination, receipt_id)

    return router
