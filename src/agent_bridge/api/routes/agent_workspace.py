"""Agent 工作台的用户态与管理态路由。

用户态接口按 ``agent`` 参数（``dsh`` / ``pi`` / ``dshbot``）泛化到统一的
``/api/v1/agent-workspace/*``；``/api/v1/dsh/*`` 作为 DSH 别名保留至少一个
版本，语义等价于 ``agent=dsh``。

两份路由**共用同一批处理器**（:func:`create_agent_workspace_handlers` 返回的
命名空间），别名只是把 ``agent`` 固定为 ``dsh``，避免定义重复后各自漂移。

管理接口（组级/全局配置）沿用 DSH 的分层结构：组级 ``linux_user`` /
``default_model`` / ``api_key`` 与公共 Base URL、可用模型由三种 Agent 共享，
避免重复配置。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from agent_bridge.access_control.identity import ActorIdentity
from agent_bridge.api.routes.workspace_terminal import require_same_origin
from agent_bridge.core.domain import AuthenticationRequired
from agent_bridge.agent_workspace.adapters import ADAPTERS
from agent_bridge.agent_workspace.pi_versions import (
    DEFAULT_PI_WEB_COMMAND,
    read_version_manifest,
)
from agent_bridge.agent_workspace.web_mode import require_web_workspace_enabled
from agent_bridge.api.schemas import (
    DshGroupConfigUpdateRequest,
    DshRuntimeConfigUpdateRequest,
    DshWorkspaceAuthorizeRequest,
    WorkspaceModelFetchRequest,
)


class DshMergeConfirmation(BaseModel):
    confirm: Literal[True]


def create_agent_workspace_handlers(service, actor, identity_resolver=None) -> SimpleNamespace:
    """构造工作台路由处理器；泛化路由与 DSH 别名共用同一批。"""

    def list_agents(current_actor: str = Depends(actor)) -> dict[str, Any]:
        """可选的 Coding Agent 目录，供进入页渲染选择卡片。

        必须登录：与其他工作台用户态接口一致，未识别调用者返回 401。
        """
        terminals = getattr(service, "workspace_terminals", None)
        aliases = service.dsh_workspace_merge.status(current_actor)["state"] in {"merged", "unified"}
        return {
            "agents": [
                {
                    "agent": runtime.adapter.slug,
                    **({"personal_agent": "dsh"} if aliases and runtime.adapter.slug == "dshbot" else {}),
                    "display_name": runtime.adapter.display_name,
                    "workspace_url": runtime.workspace_url("personal"),
                    "shared_workspace_url": runtime.workspace_url("shared"),
                    "supports_shared": runtime.adapter.supports_scope("shared"),
                    "supports_terminal": (
                        True if terminals is None else runtime.adapter.slug in terminals
                    ),
                }
                for runtime in service.workspace_agents.values()
            ],
        }

    if identity_resolver is not None:
        def runtime_identity(request: Request, agent: str = "dsh") -> ActorIdentity:
            if getattr(ADAPTERS.get(agent.strip()), "requires_web_sso", False):
                return identity_resolver.resolve_web_sso(request)
            return identity_resolver.resolve(request)
    else:
        def runtime_identity(agent: str = "dsh", fallback: str = Depends(actor)) -> ActorIdentity:
            if getattr(ADAPTERS.get(agent.strip()), "requires_web_sso", False):
                raise AuthenticationRequired("工作台需要统一登录")
            return ActorIdentity(user_id=fallback, user_name=fallback, source="system")

    def runtime_actor(identity: ActorIdentity = Depends(runtime_identity)) -> str:
        return identity.user_id

    def get_runtime(
        agent: str = "dsh",
        scope: str = "personal",
        mode: str = "web",
        current_actor: str = Depends(runtime_actor),
    ) -> dict[str, Any]:
        return service.workspace_runtime_for_user(agent, current_actor, mode=mode, scope=scope).runtime_status(current_actor, scope=scope)

    def authorize_workspace(
        payload: DshWorkspaceAuthorizeRequest,
        request: Request,
        agent: str = "dsh",
        mode: str = "web",
        identity: ActorIdentity = Depends(runtime_identity),
    ) -> dict[str, Any]:
        require_web_workspace_enabled(
            mode, user_agent=request.headers.get("user-agent")
        )
        runtime = service.workspace_runtime_for_user(agent, identity.user_id, mode=mode, scope=payload.scope)
        return runtime.authorize_workspace(
            identity.user_id, profile_key=payload.profile_key, scope=payload.scope,
            session_expires_at=identity.expires_at,
        )

    def ensure_runtime(
        request: Request,
        agent: str = "dsh",
        scope: str = "personal",
        mode: str = "web",
        current_actor: str = Depends(runtime_actor),
    ) -> dict[str, Any]:
        require_web_workspace_enabled(
            mode, user_agent=request.headers.get("user-agent")
        )
        return service.workspace_runtime_for_user(agent, current_actor, mode=mode, scope=scope).ensure_running(current_actor, scope=scope)

    def stop_runtime(
        agent: str = "dsh",
        scope: str = "personal",
        mode: str = "web",
        current_actor: str = Depends(runtime_actor),
    ) -> dict[str, Any]:
        return service.workspace_runtime_for_user(agent, current_actor, mode=mode, scope=scope).stop_runtime(current_actor, scope=scope)

    def list_runtimes(agent: str = "", current_actor: str = Depends(actor)) -> dict[str, Any]:
        """管理端实例列表；``agent`` 为空时返回全部 Agent。"""
        if agent:
            return {"runtimes": service.workspace_runtime(agent).list_runtimes(current_actor)}
        runtimes: list[dict[str, Any]] = []
        for runtime in service.workspace_runtimes.values():
            runtimes.extend(runtime.list_runtimes(current_actor))
        return {"runtimes": runtimes}

    # -- 管理态：配置（两种 Agent 共享同一套组级/全局配置）--

    def list_group_configs(current_actor: str = Depends(actor)) -> dict[str, Any]:
        return {"configs": service.dsh_configs.list_group_configs(current_actor)}

    def save_group_config(
        group_key: str,
        payload: DshGroupConfigUpdateRequest,
        current_actor: str = Depends(actor),
    ) -> dict[str, Any]:
        return service.dsh_configs.save_group_config(
            current_actor,
            group_key=group_key,
            linux_user=payload.linux_user,
            default_model=payload.default_model,
            api_key=payload.api_key,
            clear_api_key=payload.clear_api_key,
            expected_edit_token=payload.expected_edit_token,
        )

    def get_runtime_config(current_actor: str = Depends(actor)) -> dict[str, Any]:
        return service.dsh_configs.get_runtime_config(current_actor)

    def save_runtime_config(
        payload: DshRuntimeConfigUpdateRequest,
        current_actor: str = Depends(actor),
    ) -> dict[str, Any]:
        saved = service.dsh_configs.save_runtime_config(
            current_actor,
            web_command=payload.web_command,
            pi_web_command=payload.pi_web_command,
            orca_command=payload.orca_command,
            kettu_command=payload.kettu_command,
            kettu_enabled=payload.kettu_enabled,
            idle_timeout_minutes=payload.idle_timeout_minutes,
            client_session_ttl_minutes=payload.client_session_ttl_minutes,
            base_url=payload.base_url,
            model_configs=(
                [model.model_dump(exclude_unset=True) for model in payload.model_configs]
                if payload.model_configs is not None else None
            ),
            default_model=payload.default_model,
            available_models=payload.available_models,
            model_vision=payload.model_vision,
            context_window=payload.context_window,
            max_tokens=payload.max_tokens,
            ai_vision_enabled=payload.ai_vision_enabled,
            ai_vision_url=payload.ai_vision_url,
            ai_vision_email=payload.ai_vision_email,
            ai_vision_password=payload.ai_vision_password,
            clear_ai_vision_password=payload.clear_ai_vision_password,
            ai_vision_space_id=payload.ai_vision_space_id,
            ai_vision_collection_mode=payload.ai_vision_collection_mode,
            model_sync_enabled=payload.model_sync_enabled,
            model_sync_interval_minutes=payload.model_sync_interval_minutes,
            model_sync_api_key=payload.model_sync_api_key,
            clear_model_sync_api_key=payload.clear_model_sync_api_key,
            expected_edit_token=payload.expected_edit_token,
        )
        scheduler = getattr(service, "model_sync_scheduler", None)
        if scheduler is not None:
            scheduler.refresh()
        return saved

    def fetch_runtime_models(
        payload: WorkspaceModelFetchRequest,
        current_actor: str = Depends(actor),
    ) -> dict[str, Any]:
        return service.dsh_configs.fetch_models(
            current_actor,
            base_url=payload.base_url,
            api_key=payload.api_key,
        )

    def sync_runtime_models(current_actor: str = Depends(actor)) -> dict[str, Any]:
        result = service.dsh_configs.sync_models_now(current_actor)
        return {
            **result,
            "config": service.dsh_configs.get_runtime_config(current_actor),
        }

    def get_pi_versions(current_actor: str = Depends(actor)) -> dict[str, Any]:
        """托管的 Pi 依赖版本清单（钉死精确版本，随 Agent Bridge 发布）。"""
        return {
            "packages": read_version_manifest(),
            "default_web_command": DEFAULT_PI_WEB_COMMAND,
            "node_engine": ">=22.19.0",
        }

    return SimpleNamespace(
        list_agents=list_agents,
        get_runtime=get_runtime,
        authorize_workspace=authorize_workspace,
        ensure_runtime=ensure_runtime,
        stop_runtime=stop_runtime,
        list_runtimes=list_runtimes,
        list_group_configs=list_group_configs,
        save_group_config=save_group_config,
        get_runtime_config=get_runtime_config,
        save_runtime_config=save_runtime_config,
        fetch_runtime_models=fetch_runtime_models,
        sync_runtime_models=sync_runtime_models,
        get_pi_versions=get_pi_versions,
    )


def _dsh_only(handler, *, agent: str = "dsh"):
    """把泛化处理器绑定到固定的 agent（供别名路由复用）。"""
    if agent != "dsh":  # pragma: no cover - 别名只固定 dsh
        return handler

    def bound(*args, **kwargs):
        kwargs.setdefault("agent", agent)
        return handler(*args, **kwargs)

    # 保留签名供 FastAPI 解析依赖
    import inspect

    bound.__signature__ = inspect.signature(handler)  # type: ignore[attr-defined]
    bound.__annotations__ = dict(handler.__annotations__)
    bound.__defaults__ = handler.__defaults__
    return bound


def create_agent_workspace_routes(
    service, actor, personal_actor=None, identity_resolver=None
) -> APIRouter:
    """统一路由 ``/api/v1/agent-workspace/*``（带 ``agent`` 参数）。"""
    handlers = create_agent_workspace_handlers(service, actor, identity_resolver=identity_resolver)
    router = APIRouter(prefix="/agent-workspace", tags=["agent-workspace"])

    def strict_web_sso_actor(request: Request) -> str:
        if identity_resolver is None:
            raise AuthenticationRequired("Agent Bridge 尚未配置统一登录")
        return identity_resolver.resolve_web_sso(request).user_id

    @router.get("/kettu/identity")
    def kettu_identity(request: Request, response: Response, user: str = Depends(strict_web_sso_actor)):
        require_web_workspace_enabled("web", user_agent=request.headers.get("user-agent"))
        response.headers["Cache-Control"] = "no-store"
        return {"user_id": user}

    @router.post("/orca/refresh-access", status_code=204)
    def check_orca_refresh_access(
        request: Request,
        scope: Literal["personal", "shared"],
        current_actor: str = Depends(actor),
    ) -> Response:
        require_same_origin(request)
        require_web_workspace_enabled("web", user_agent=request.headers.get("user-agent"))
        target = service.orca.require_runtime_target(current_actor, scope=scope, touch=False)
        return Response(status_code=204 if target is not None else 409, headers={"Cache-Control": "no-store"})

    @router.post("/kettu/refresh-access", status_code=204)
    def check_kettu_refresh_access(
        request: Request,
        scope: Literal["personal", "shared"],
        current_actor: str = Depends(strict_web_sso_actor),
    ) -> Response:
        require_same_origin(request)
        require_web_workspace_enabled("web", user_agent=request.headers.get("user-agent"))
        target = service.kettu.require_runtime_target(current_actor, scope=scope, touch=False)
        return Response(status_code=204 if target is not None else 409, headers={"Cache-Control": "no-store"})

    @router.get("/kettu/version")
    def get_kettu_version(current_actor: str = Depends(actor)) -> dict[str, Any]:
        return service.kettu.version_status(current_actor)

    router.add_api_route("/agents", handlers.list_agents, methods=["GET"])
    router.add_api_route("/runtime", handlers.get_runtime, methods=["GET"])
    router.add_api_route("/workspace/authorize", handlers.authorize_workspace, methods=["POST"])
    router.add_api_route("/authorize", handlers.authorize_workspace, methods=["POST"])
    router.add_api_route("/runtime/ensure", handlers.ensure_runtime, methods=["POST"])
    router.add_api_route("/runtime/stop", handlers.stop_runtime, methods=["POST"])
    router.add_api_route("/runtimes", handlers.list_runtimes, methods=["GET"])
    router.add_api_route("/group-configs", handlers.list_group_configs, methods=["GET"])
    router.add_api_route(
        "/group-configs/{group_key}", handlers.save_group_config, methods=["PUT"]
    )
    router.add_api_route("/runtime-config", handlers.get_runtime_config, methods=["GET"])
    router.add_api_route("/runtime-config", handlers.save_runtime_config, methods=["PUT"])
    router.add_api_route(
        "/runtime-config/models", handlers.fetch_runtime_models, methods=["POST"]
    )
    router.add_api_route(
        "/runtime-config/models/sync", handlers.sync_runtime_models, methods=["POST"]
    )
    router.add_api_route("/pi-versions", handlers.get_pi_versions, methods=["GET"])
    migration_actor = personal_actor or actor

    @router.get("/dsh-merge")
    def get_dsh_merge(current_actor: str = Depends(migration_actor)):
        return service.dsh_workspace_merge.status(current_actor)

    @router.post("/dsh-merge")
    def confirm_dsh_merge(
        request: Request, payload: DshMergeConfirmation, current_actor: str = Depends(migration_actor),
    ):
        require_same_origin(request)
        return service.dsh_workspace_merge.confirm(current_actor)

    return router


def create_dsh_routes(service, actor, identity_resolver=None) -> APIRouter:
    """``/api/v1/dsh/*``：DSH 专属别名，语义等价于 ``agent=dsh``。

    保留以便既有书签、前端缓存与外部脚本在泛化路由上至少一个版本内继续可用。
    处理器与 :func:`create_agent_workspace_routes` 完全共用。
    """
    handlers = create_agent_workspace_handlers(service, actor, identity_resolver=identity_resolver)
    router = APIRouter(prefix="/dsh", tags=["dsh"])
    router.add_api_route("/runtime", _dsh_only(handlers.get_runtime), methods=["GET"])
    router.add_api_route(
        "/workspace/authorize", handlers.authorize_workspace, methods=["POST"]
    )
    router.add_api_route("/runtime/ensure", _dsh_only(handlers.ensure_runtime), methods=["POST"])
    router.add_api_route("/runtime/stop", _dsh_only(handlers.stop_runtime), methods=["POST"])
    router.add_api_route("/runtimes", _dsh_only(handlers.list_runtimes), methods=["GET"])
    router.add_api_route("/group-configs", handlers.list_group_configs, methods=["GET"])
    router.add_api_route(
        "/group-configs/{group_key}", handlers.save_group_config, methods=["PUT"]
    )
    router.add_api_route("/runtime-config", handlers.get_runtime_config, methods=["GET"])
    router.add_api_route("/runtime-config", handlers.save_runtime_config, methods=["PUT"])
    router.add_api_route(
        "/runtime-config/models", handlers.fetch_runtime_models, methods=["POST"]
    )
    router.add_api_route(
        "/runtime-config/models/sync", handlers.sync_runtime_models, methods=["POST"]
    )
    return router
