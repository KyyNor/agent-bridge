"""桌面客户端读取个人工作台结算与重新授权定位会话。"""

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from agent_bridge.agent_workspace.completions import CompletionInbox, Receipt
from agent_bridge.agent_workspace.web_mode import is_isolated_client_user_agent
from agent_bridge.api.routes.workspace_terminal import require_same_origin
from agent_bridge.core.domain import AccessDenied, AgentBridgeError, NotFound


def create_completion_routes(service, identity_resolver, inbox: CompletionInbox) -> APIRouter:
    router = APIRouter(prefix="/api/v1/agent-workspace/client/completions")

    def actor(request: Request) -> str:
        require_same_origin(request)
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

    @router.get("")
    def completion_feed(request: Request, cursor: str = Query(default="", max_length=55)) -> JSONResponse:
        next_cursor, receipts = inbox.since(actor(request), cursor)
        checks = {}
        events = []
        for receipt in receipts:
            key = (receipt.agent, receipt.target)
            if key not in checks:
                checks[key] = current_runtime(receipt)
            if checks[key] and checks[key][0] == receipt.generation:
                events.append(receipt.payload())
        return JSONResponse({"cursor": next_cursor, "events": events}, headers={"Cache-Control": "no-store"})

    @router.get("/{receipt_id}")
    def completion_destination(request: Request, receipt_id: str) -> JSONResponse:
        receipt = inbox.get(actor(request), receipt_id)
        runtime = current_runtime(receipt) if receipt else None
        if receipt is None or runtime is None or runtime[0] != receipt.generation:
            raise NotFound("此工作台会话暂不可访问")
        return JSONResponse(
            {"agent": receipt.agent, "session": receipt.completion.session, "profile": runtime[1]},
            headers={"Cache-Control": "no-store"},
        )

    return router
