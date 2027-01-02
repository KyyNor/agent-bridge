"""隔离客户端一次性引导票据与白名单跳转路径。

普通浏览器在「Agent 工作台」选择页点击「复制隔离客户端链接」时，服务端签发一张
绑定当前业务用户、短时有效且只能消费一次的内存票据；隔离客户端打开
``/agent-client/bootstrap?ticket=...`` 后换取 HttpOnly SSO Cookie 并跳转到
``/agent-bridge/workspace/live?...&mode=web``。注册表只存票据 SHA-256 摘要，
不把明文票据写入持久文件。
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from agent_bridge.core.domain import ValidationError

CLIENT_HANDOFF_BOOTSTRAP_PATH = "/agent-client/bootstrap"
CLIENT_HANDOFF_LIVE_PATH = "/agent-bridge/workspace/live"
CLIENT_HANDOFF_TTL_SECONDS = 300.0
CLIENT_HANDOFF_SESSION_TTL_MINUTES = 720
CLIENT_HANDOFF_MAX_ENTRIES = 1024

_AGENT_RE = re.compile(r"^(?:dsh|pi|dshbot|orca|kettu)$")
_SCOPE_RE = re.compile(r"^(?:personal|shared)$")


def build_client_handoff_next_path(
    *, agent: str, scope: str, profile_key: str | None = None
) -> str:
    """构造白名单内的跳转目标：仅限 Web 直达页且强制 ``mode=web``。"""
    normalized_agent = str(agent or "").strip()
    normalized_scope = str(scope or "").strip()
    if not _AGENT_RE.fullmatch(normalized_agent):
        raise ValidationError(f"工作台 Agent 不合法：{agent!r}")
    if not _SCOPE_RE.fullmatch(normalized_scope):
        raise ValidationError(f"工作空间范围不合法：{scope!r}")
    params: dict[str, str] = {"agent": normalized_agent, "scope": normalized_scope}
    cleaned_profile = str(profile_key or "").strip()
    if cleaned_profile:
        params["profile"] = cleaned_profile
    params["mode"] = "web"
    return f"{CLIENT_HANDOFF_LIVE_PATH}?{urlencode(params)}"


def validate_client_handoff_next_path(value: str) -> str:
    """校验跳转目标严格属于隔离客户端 Web 直达页白名单。"""
    path = str(value or "").strip()
    if (
        not path.startswith("/")
        or path.startswith("//")
        or len(path) > 1024
        or any(ch in path for ch in "\r\n\t")
    ):
        raise ValidationError("隔离客户端跳转路径不合法")
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.path != CLIENT_HANDOFF_LIVE_PATH:
        raise ValidationError("隔离客户端只允许打开工作台直达页")
    query = parse_qs(parts.query, keep_blank_values=True)
    if query.get("mode") != ["web"]:
        raise ValidationError("隔离客户端直达链接必须使用 web 模式")
    return path


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ClientHandoffTicketRegistry:
    """进程内一次性引导票据：绑定业务用户与白名单目标，短时有效且只能消费一次。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = CLIENT_HANDOFF_TTL_SECONDS,
        max_entries: int = CLIENT_HANDOFF_MAX_ENTRIES,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._tickets: dict[str, dict[str, Any]] = {}

    def issue(
        self,
        *,
        user_id: str,
        user_name: str,
        next_path: str,
        web_sso: bool = False,
    ) -> str:
        normalized_path = validate_client_handoff_next_path(next_path)
        now = time.monotonic()
        token = secrets.token_urlsafe(32)
        digest = _token_digest(token)
        entry: dict[str, Any] = {
            "user_id": user_id,
            "user_name": user_name or user_id,
            "next_path": normalized_path,
            "web_sso": web_sso,
            "expires_at": now + self._ttl_seconds,
        }
        with self._lock:
            self._prune(now)
            # 同一用户只保留最新票据：重新复制链接时旧的未消费票据立即失效。
            for key, entry_item in list(self._tickets.items()):
                if entry_item.get("user_id") == user_id:
                    self._tickets.pop(key, None)
            self._tickets[digest] = entry
            if len(self._tickets) > self._max_entries:
                oldest = min(
                    self._tickets.items(), key=lambda item: item[1]["expires_at"]
                )[0]
                self._tickets.pop(oldest, None)
        return token

    def consume(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.monotonic()
        digest = _token_digest(token)
        with self._lock:
            self._prune(now)
            entry = self._tickets.pop(digest, None)
        return dict(entry) if entry is not None else None

    def revoke_for_user(self, user_id: str) -> None:
        with self._lock:
            for key, entry in list(self._tickets.items()):
                if entry.get("user_id") == user_id:
                    self._tickets.pop(key, None)

    def revoke_all(self) -> None:
        with self._lock:
            self._tickets.clear()

    def _prune(self, now: float) -> None:
        expired = [
            key for key, entry in self._tickets.items() if entry["expires_at"] <= now
        ]
        for key in expired:
            self._tickets.pop(key, None)
