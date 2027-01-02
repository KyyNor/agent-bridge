"""隔离客户端一次性直达链接：签发接口与 UA 强校验的引导兑换端点。"""

from __future__ import annotations

import html
import logging
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from agent_bridge.access_control.identity import ActorIdentity, RequestIdentityResolver
from agent_bridge.agent_workspace.client_handoff import (
    CLIENT_HANDOFF_BOOTSTRAP_PATH,
    CLIENT_HANDOFF_SESSION_TTL_MINUTES,
    CLIENT_HANDOFF_TTL_SECONDS,
    build_client_handoff_next_path,
)
from agent_bridge.agent_workspace.scopes import (
    normalize_workspace_agent,
    normalize_workspace_scope,
)
from agent_bridge.agent_workspace.web_mode import (
    WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
    is_isolated_client_user_agent,
)
from agent_bridge.api.routes.workspace_terminal import require_same_origin
from agent_bridge.api.schemas import WorkspaceClientHandoffRequest
from agent_bridge.core.domain import AgentBridgeError, BackendUnavailable, NotFound
from agent_bridge.core.timeutil import utc_now

logger = logging.getLogger(__name__)

# 运维将 Windows x64 便携 EXE 放在此路径。
CLIENT_DOWNLOAD_FILENAME = "AgentBridgeClient-win32-x64.exe"
CLIENT_DOWNLOAD_RELPATH = Path("downloads") / CLIENT_DOWNLOAD_FILENAME


def _client_error_html(message: str, *, status_code: int = 400) -> HTMLResponse:
    body = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"referrer\" content=\"no-referrer\">"
        "<title>隔离客户端</title></head><body style=\"font-family: sans-serif; padding: 2rem;\">"
        f"<h1>无法打开隔离客户端链接</h1><p>{html.escape(message)}</p></body></html>"
    )
    return HTMLResponse(
        content=body,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _sign_client_session(
    identity_resolver: RequestIdentityResolver, entry: dict, *, ttl_minutes: int = CLIENT_HANDOFF_SESSION_TTL_MINUTES
) -> str:
    config = identity_resolver.config
    if not config.sso_secret:
        raise BackendUnavailable("Agent Bridge 未配置 SSO 密钥，无法为隔离客户端写入登录态")
    now = utc_now()
    payload = {
        config.user_id_claim: entry["user_id"],
        config.user_name_claim: entry["user_name"],
        "iat": now,
        "ab_client_handoff": True,
        "jti": uuid.uuid4().hex,
        "ab_handoff_web_sso": entry["web_sso"],
        "exp": now + timedelta(minutes=ttl_minutes),
    }
    return jwt.encode(payload, config.sso_secret, algorithm=config.sso_algorithm)


def create_client_routes(service, identity_resolver: RequestIdentityResolver) -> APIRouter:
    router = APIRouter()

    def identity(request: Request):
        return identity_resolver.resolve(request)

    @router.post("/api/v1/agent-workspace/client/handoff")
    def issue_client_handoff(
        payload: WorkspaceClientHandoffRequest,
        request: Request,
    ) -> dict:
        require_same_origin(request)
        agent = normalize_workspace_agent(payload.agent)
        scope = normalize_workspace_scope(payload.scope)
        runtime = service.workspace_runtime(agent, mode="web")
        # 兼容旧工作台的 CLI 票据，但不得跨入口把它升级成严格 Web SSO 会话。
        strict = getattr(runtime.adapter, "requires_web_sso", False)
        if strict:
            current_identity = identity_resolver.resolve_web_sso(request)
            runtime.require_access_enabled()
        else:
            current_identity = identity_resolver.resolve(request)
        if not identity_resolver.config.sso_secret:
            raise BackendUnavailable("Agent Bridge 未配置 SSO 密钥，无法签发隔离客户端登录态")
        web_sso = current_identity.source == "web_sso"
        if web_sso and not strict:
            try:
                identity_resolver.resolve_web_sso(request)
            except AgentBridgeError:
                web_sso = False
        profile_key = runtime.validate_workspace_selection(
            current_identity.user_id,
            profile_key=payload.profile_key,
            scope=scope,
        )
        next_path = build_client_handoff_next_path(
            agent=agent, scope=scope, profile_key=profile_key
        )
        ticket = service.workspace_client_handoff.issue(
            user_id=current_identity.user_id,
            user_name=current_identity.user_name,
            next_path=next_path,
            web_sso=web_sso,
        )
        handoff_path = f"{CLIENT_HANDOFF_BOOTSTRAP_PATH}?{urlencode({'ticket': ticket})}"
        handoff_url = f"{request.url.scheme}://{request.url.netloc}{handoff_path}"
        logger.info(
            "隔离客户端直达链接已签发 user=%s agent=%s scope=%s profile=%s",
            current_identity.user_id,
            agent,
            scope,
            profile_key or "-",
        )
        return {
            "handoff_path": handoff_path,
            "handoff_url": handoff_url,
            "expires_in_seconds": int(CLIENT_HANDOFF_TTL_SECONDS),
        }

    @router.get(CLIENT_HANDOFF_BOOTSTRAP_PATH)
    def client_bootstrap(
        request: Request,
        ticket: str = Query(min_length=1, max_length=512),
    ) -> Response:
        # UA 强校验必须在消费票据之前：普通浏览器误粘贴链接时不浪费一次性票据。
        if not is_isolated_client_user_agent(request.headers.get("user-agent")):
            logger.warning("拒绝非隔离客户端打开引导链接（未携带合法隔离客户端 UA）")
            return _client_error_html(
                f"{WEB_WORKSPACE_CLIENT_REQUIRED_REASON}。", status_code=403
            )
        # 先校验签发前提再消费一次性票据：配置缺失时不让票据白白作废。
        if not identity_resolver.config.sso_secret:
            return _client_error_html(
                "Agent Bridge 未配置 SSO 密钥，无法为隔离客户端写入登录态。",
                status_code=503,
            )
        entry = service.workspace_client_handoff.consume(ticket)
        if entry is None:
            return _client_error_html(
                "直达链接无效或已过期，请返回 Agent Bridge 重新复制。", status_code=403
            )
        try:
            ttl_minutes = service.dsh_configs.runtime_config_for_runtime()["client_session_ttl_minutes"]
            token = _sign_client_session(identity_resolver, entry, ttl_minutes=ttl_minutes)
            session = identity_resolver.decode_sso_token(token)
        except AgentBridgeError as exc:
            return _client_error_html(exc.message, status_code=exc.status_code)
        config = identity_resolver.config
        response = RedirectResponse(url=str(entry["next_path"]), status_code=303)
        response.set_cookie(
            config.cookie_name,
            token,
            max_age=ttl_minutes * 60,
            httponly=True,
            secure=config.cookie_secure,
            samesite="lax",
            path="/",
        )
        service.sync_personal_workspace_capabilities_expiry(
            session.user_id, expires_at=session.expires_at, web_sso=entry["web_sso"]
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        logger.info(
            "隔离客户端 SSO 引导完成 user=%s next=%s",
            entry.get("user_id"),
            entry.get("next_path"),
        )
        return response

    @router.get("/api/v1/agent-workspace/client/download")
    def download_client(current_identity: ActorIdentity = Depends(identity)) -> FileResponse:
        """下载隔离客户端 Windows x64 便携 EXE。"""
        path = service.paths.root / CLIENT_DOWNLOAD_RELPATH
        if not path.is_file():
            logger.warning(
                "隔离客户端便携 EXE 不存在 path=%s user=%s", path, current_identity.user_id
            )
            raise NotFound(
                f"隔离客户端便携 EXE 尚未上传，请将文件放到 {CLIENT_DOWNLOAD_RELPATH.as_posix()}"
            )
        logger.info(
            "隔离客户端便携 EXE 下载 user=%s size=%s",
            current_identity.user_id,
            path.stat().st_size,
        )
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename=CLIENT_DOWNLOAD_FILENAME,
        )

    return router
