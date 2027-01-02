from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
from typing import Any, Literal

import hashlib
import threading
import time

import jwt
from fastapi import Request

from agent_bridge.core.domain import AuthenticationRequired, ValidationError


IdentitySource = Literal["web_sso", "linux_cli", "password_admin", "system"]


@dataclass(frozen=True)
class ActorIdentity:
    """一次请求中已经确认的调用身份。"""

    user_id: str
    user_name: str
    source: IdentitySource
    expires_at: float | None = None


@dataclass(frozen=True)
class IdentityConfig:
    """内部身份接入配置；未配置 SSO 时保留可信 CLI Header 兼容入口。"""

    sso_secret: str = ""
    sso_algorithm: str = "HS256"
    user_id_claim: str = "user_id"
    user_name_claim: str = "user_name"
    cookie_name: str = "agent_bridge_sso"
    cookie_secure: bool = False
    allow_cli_header: bool = True


class RequestIdentityResolver:
    """把 Web SSO Cookie 或内部 CLI Header 统一解析为调用身份。"""

    cli_header = "X-Agent-Bridge-User"

    def __init__(
        self,
        config: IdentityConfig,
        *,
        admin_access=None,
        admin_actor_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self.config = config
        self._revoked: dict[bytes, int] = {}
        self._revocation_lock = threading.Lock()
        self.admin_access = admin_access
        self.admin_actor_provider = admin_actor_provider

    def resolve(self, request: Request) -> ActorIdentity:
        if self.admin_access is not None:
            admin_token = request.cookies.get(self.admin_access.cookie_name, "").strip()
            session = self.admin_access.decode_session_details(admin_token)
            if session:
                admin_actor = self.admin_actor_provider() if self.admin_actor_provider else None
                if not admin_actor:
                    raise AuthenticationRequired("Agent Bridge 尚未配置维护管理员")
                return ActorIdentity(
                    user_id=admin_actor,
                    user_name=f"{session.subject_user_id}（管理员）",
                    source="password_admin",
                    expires_at=session.expires_at,
                )
        return self.resolve_base(request)

    def resolve_web_sso(self, request: Request) -> ActorIdentity:
        """严格 Web SSO：只接受有效 SSO Cookie，拒绝 CLI Header 与维护管理员 Cookie。

        工作台代理、配对与刷新接口面向隔离客户端内的浏览器页面，不能借用内部
        CLI 身份头或管理员旁路 Cookie 冒充业务用户。
        """
        token = request.cookies.get(self.config.cookie_name, "").strip()
        if not token:
            raise AuthenticationRequired("未识别到有效的统一登录会话")
        return self.decode_sso_token(token, strict_web=True)

    def resolve_base(self, request: Request) -> ActorIdentity:
        token = request.cookies.get(self.config.cookie_name, "").strip()
        if token:
            return self.decode_sso_token(token)

        if self.config.allow_cli_header:
            linux_user = request.headers.get(self.cli_header, "").strip()
            if linux_user:
                return ActorIdentity(user_id=linux_user, user_name=linux_user, source="linux_cli")

        raise AuthenticationRequired("未识别到 Agent Bridge 调用者")

    def revoke_session(self, request: Request) -> str | None:
        """按已验证的 Cookie 摘要撤销本会话，兼容没有 jti 的外部 SSO。"""
        token = request.cookies.get(self.config.cookie_name, "").strip()
        if not token:
            return None
        try:
            payload = self._verified_payload(token)
        except AuthenticationRequired:
            return None
        with self._revocation_lock:
            now = time.time()
            self._revoked = {key: exp for key, exp in self._revoked.items() if exp > now}
            self._revoked[hashlib.sha256(token.encode()).digest()] = int(payload["exp"])
        return str(payload[self.config.user_id_claim]).strip()

    def _verified_payload(self, token: str) -> dict[str, Any]:
        if not self.config.sso_secret:
            raise AuthenticationRequired("Agent Bridge 尚未配置统一登录密钥")
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                self.config.sso_secret,
                algorithms=[self.config.sso_algorithm],
                options={"require": ["exp", self.config.user_id_claim]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthenticationRequired("统一登录凭证已过期") from exc
        except jwt.InvalidTokenError as exc:
            raise AuthenticationRequired("统一登录凭证无效") from exc

        with self._revocation_lock:
            if hashlib.sha256(token.encode()).digest() in self._revoked:
                raise AuthenticationRequired("统一登录会话已退出")
        return payload

    def decode_sso_token(self, token: str, *, strict_web: bool = False) -> ActorIdentity:
        payload = self._verified_payload(token)
        # origin/main 的旧票据无来源标记，签发字段固定、有效期恰好 12 小时。
        # 外部 SSO 若与之完全同形，需增加 iss 等独立声明。
        legacy = (
            set(payload) == {self.config.user_id_claim, self.config.user_name_claim, "iat", "exp"}
            and isinstance(payload["iat"], int)
            and isinstance(payload["exp"], int)
            and payload["exp"] - payload["iat"] == 12 * 3600
        )
        handoff = legacy or "ab_client_handoff" in payload or "ab_handoff_web_sso" in payload
        if strict_web and handoff and payload.get("ab_handoff_web_sso") is not True:
            raise AuthenticationRequired("请使用统一登录身份重新签发直达链接")
        user_id = str(payload.get(self.config.user_id_claim) or "").strip()
        if not user_id:
            raise ValidationError("统一登录凭证缺少用户 ID")
        user_name = str(payload.get(self.config.user_name_claim) or user_id).strip() or user_id
        return ActorIdentity(
            user_id=user_id, user_name=user_name, source="web_sso", expires_at=float(payload["exp"])
        )
