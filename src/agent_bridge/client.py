"""HTTP client for Agent Bridge."""

from __future__ import annotations

import getpass
import ssl
from pathlib import Path
from typing import Any

import httpx


class AgentBridgeClient:
    def __init__(
        self,
        base_url: str,
        linux_user: str,
        *,
        verify: bool | ssl.SSLContext = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.linux_user = linux_user
        self.verify = verify

    @classmethod
    def local(cls, *, linux_user: str | None = None) -> "AgentBridgeClient":
        """构造访问本机服务的客户端，按 ``server.toml`` 模式使用 http 或 https。"""
        from agent_bridge.core.config import local_server_target

        try:
            base_url, verify = local_server_target()
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"读取 server.toml 配置失败: {exc}") from exc
        return cls(
            base_url=base_url,
            linux_user=linux_user or getpass.getuser(),
            verify=verify if verify is not None else True,
        )

    @classmethod
    def from_config(cls) -> "AgentBridgeClient":
        return cls.local()

    def _headers(self) -> dict[str, str]:
        return {"X-Agent-Bridge-User": self.linux_user}

    def _raise(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        try:
            payload = response.json()
        except ValueError:
            detail = response.text
        else:
            detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
        raise RuntimeError(str(detail))

    def _request(self, method: str, path: str, *, timeout: float = 10.0, **kwargs: Any) -> httpx.Response:
        request_kwargs: dict[str, Any] = {
            "headers": self._headers(),
            "timeout": timeout,
            **kwargs,
        }
        if self.verify is not True:
            request_kwargs["verify"] = self.verify
        response = getattr(httpx, method.lower())(f"{self.base_url}{path}", **request_kwargs)
        self._raise(response)
        return response

    def init_system(self) -> None:
        self._request("POST", "/api/v1/admin/init")

    def list_kbs(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/kbs").json()

    def create_kb(self, slug: str, name: str, description: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/kbs", json={"slug": slug, "name": name, "description": description},
        ).json()

    def grant_member(self, kb_slug: str, linux_user: str, role: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/kbs/{kb_slug}/members", json={"linux_user": linux_user, "role": role},
        ).json()

    def add_document(self, source: Path, kb_slugs: list[str], later: bool) -> dict[str, Any]:
        data = [("kb", kb) for kb in kb_slugs] + [("later", str(later).lower())]
        try:
            with source.open("rb") as handle:
                return self._request(
                    "POST", "/api/v1/docs", data=data, files={"file": (source.name, handle)}, timeout=60.0,
                ).json()
        except OSError as exc:
            raise RuntimeError(f"cannot read source file: {exc}") from exc

    def update_document(self, doc_slug: str, source: Path, later: bool) -> dict[str, Any]:
        data = [("later", str(later).lower())]
        try:
            with source.open("rb") as handle:
                return self._request(
                    "POST", f"/api/v1/docs/{doc_slug}/versions", data=data, files={"file": (source.name, handle)}, timeout=60.0,
                ).json()
        except OSError as exc:
            raise RuntimeError(f"cannot read source file: {exc}") from exc

    def list_backends(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/backends").json()

    def list_docs(self, kb_slug: str, backend: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, str] = {"kb": kb_slug}
        if backend:
            params["backend"] = backend
        return self._request("GET", "/api/v1/docs", params=params).json()

    def get_doc(self, doc_slug: str, backend: str | None = None) -> dict[str, Any]:
        params: dict[str, str] = {}
        if backend:
            params["backend"] = backend
        return self._request("GET", f"/api/v1/docs/{doc_slug}", params=params).json()

    def delete_document(self, doc_slug: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/docs/{doc_slug}/delete").json()

    def purge_document(self, doc_slug: str, confirm: bool) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/docs/{doc_slug}/purge", json={"confirm": confirm}).json()

    def status(self, backend: str | None = None) -> dict[str, Any]:
        params: dict[str, str] = {}
        if backend:
            params["backend"] = backend
        return self._request("GET", "/api/v1/status", params=params).json()

    def sync(self, all_users: bool = False, backend: str | None = None) -> dict[str, Any]:
        params: dict[str, str] = {}
        if backend:
            params["backend"] = backend
        return self._request("POST", "/api/v1/sync", json={"all_users": all_users}, params=params, timeout=60.0).json()

    def search(self, kb_slug: str, question: str, backend: str | None = None, top_k: int = 6) -> dict[str, Any]:
        params: dict[str, str] = {"kb": kb_slug, "q": question, "top_k": str(top_k)}
        if backend:
            params["backend"] = backend
        return self._request("GET", "/api/v1/search", params=params, timeout=30.0).json()

    def probe_retrieval(
        self,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/retrieval/probe",
            json=payload,
            timeout=timeout,
        ).json()

    def post_retrieval_probe_hook(
        self,
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/retrieval/hooks/claude-code/full-probe",
            json=payload,
            timeout=timeout,
        ).json()

    def ask(self, kb_slug: str, question: str, backend: str | None = None, session_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"kb": kb_slug, "question": question}
        if backend:
            payload["backend"] = backend
        if session_id:
            payload["session_id"] = session_id
        return self._request("POST", "/api/v1/ask", json=payload, timeout=60.0).json()

    def upsert_profile(self, profile_key: str, name: str, description: str, status: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/capability-profiles",
            json={"profile_key": profile_key, "name": name, "description": description, "status": status},
        ).json()

    def list_profiles(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/capability-profiles").json()

    def get_profile(self, profile_key: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/capability-profiles/{profile_key}").json()

    def render_profile_doc(self, profile_key: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/capability-profiles/{profile_key}/doc/render").json()

    def refresh_profile_doc_context_file(self, profile_key: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/capability-profiles/{profile_key}/doc/context-file").json()

    def list_memory_blocks(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/memory/blocks").json()

    def create_memory_block(self, block_key: str, name: str, description: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/memory/blocks",
            json={"block_key": block_key, "name": name, "description": description},
        ).json()

    def get_profile_memory(self, profile_key: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/capability-profiles/{profile_key}/memory").json()

    def set_profile_memory(self, profile_key: str, block_key: str | None, enabled: bool = True) -> dict[str, Any]:
        return self._request(
            "PUT",
            f"/api/v1/capability-profiles/{profile_key}/memory",
            json={"block_key": block_key, "enabled": enabled},
        ).json()

    def post_memory_hook(self, action: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/memory/hooks/claude-code/{action}", json=payload, timeout=timeout).json()

    def refresh_profile_pin_cache(self, profile_key: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/capability-profiles/{profile_key}/pins/refresh").json()

    def replace_profile_rules(self, profile_key: str, rules: list[dict[str, str]]) -> dict[str, Any]:
        return self._request("PUT", f"/api/v1/capability-profiles/{profile_key}/rules", json={"rules": rules}).json()
