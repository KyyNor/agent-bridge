from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from agent_bridge.api.dashboard_proxy import DashboardProxyMiddleware, MemoryDashboardProxyMiddleware
from agent_bridge.api.shutdown import ShutdownStep, run_shutdown_steps
from agent_bridge.api.workspace_proxy import AgentWorkspaceProxyMiddleware
from agent_bridge.access_control.identity import RequestIdentityResolver
from agent_bridge.agent_workspace.completions import CompletionInbox
from agent_bridge.access_control.admin_access import AdminAccessService
from agent_bridge.api.schemas import AdminLoginRequest, ChangeAdminPasswordRequest
from agent_bridge.capability_hub.sources.mcp.sync_errors import McpToolSyncError
from agent_bridge.core.config import (
    AgentBridgePaths,
    load_identity_config,
    load_logging_config,
    load_server_admins,
    load_server_config,
)
from agent_bridge.core.logging import setup_logging
from agent_bridge.core.domain import AgentBridgeError
from agent_bridge.automation.workflows.validation import WorkflowDefinitionValidationError
from agent_bridge.app.service import AgentBridgeService
from agent_bridge.web.pages import capability_admin_page
from agent_bridge.server_runtime.server_process import LIFESPAN_SHUTDOWN_BUDGET_SECONDS

logger = logging.getLogger(__name__)


def create_app(paths: AgentBridgePaths | None = None, admins: set[str] | None = None) -> FastAPI:
    resolved_paths = paths or AgentBridgePaths.from_root()
    # 尽早初始化日志（早于 Service 装配，使构造期日志也被捕获）；
    # 参数来自 server.toml 的 [logging] 段（缺失则用默认值）
    setup_logging(resolved_paths, config=load_logging_config(resolved_paths))
    resolved_admins = admins if admins is not None else load_server_config(resolved_paths).admins
    service = AgentBridgeService.create(resolved_paths, resolved_admins)
    admin_access = AdminAccessService(service.store.access_control, service.access.admins)

    def password_admin_actor() -> str | None:
        return sorted(service.access.admins)[0] if service.access.admins else None

    identity_resolver = RequestIdentityResolver(
        load_identity_config(resolved_paths),
        admin_access=admin_access,
        admin_actor_provider=password_admin_actor,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """应用生命周期：对齐后端、后台刷新托管插件、启动调度器，停止时逆序收尾。"""
        logger.info("Agent Bridge 服务启动 root=%s", resolved_paths.root)

        # 数据生命周期 v1 首次升级迁移（历史清理 + 一次性 VACUUM，marker 幂等）
        # 在应用就绪前**阻塞执行**：大库 VACUUM 会与业务 SQLite 请求争锁，宁可
        # 让启动窗口内服务不可用，也不与正常请求并发；期间 /health 不就绪。
        # 迁移内部使用阻塞清理路径，只有真实完成清理才落 marker，失败记录后
        # 留待下次启动重试（不阻塞后续启动流程）。
        try:
            await asyncio.to_thread(service.data_retention.run_first_upgrade)
        except Exception:
            logger.error("数据生命周期首次升级迁移失败，将在下次启动重试", exc_info=True)
        service.data_retention_scheduler.start()
        try:
            service.align_backends()
        except Exception:
            # 后端对齐失败不阻断启动：个别检索后端不可用时仍允许 /health 就绪
            logger.warning("align_backends 后端对齐失败，跳过", exc_info=True)

        # Managed plugin refresh (git pull on understand-anything / claude-mem)
        # does blocking network I/O, so run it in the background instead of
        # gating /health readiness — otherwise startup blocks ~3-4s (or up to
        # ~60s per repo on a slow/unreachable git host).
        async def _refresh_managed_plugins() -> None:
            try:
                results = await asyncio.to_thread(service.ensure_managed_plugins)
                logger.info("托管插件后台刷新完成 result=%s", results)
            except Exception:
                logger.warning("启动后台刷新托管插件失败", exc_info=True)

        plugin_task = asyncio.create_task(_refresh_managed_plugins())

        # 后台检查各文档知识 adapter 声明的托管资源，不阻塞就绪。
        async def _ensure_backend_resources() -> None:
            try:
                await asyncio.to_thread(service.ensure_backend_resources)
            except Exception:
                logger.warning("启动时文档知识后端托管资源自愈失败", exc_info=True)

        asyncio.create_task(_ensure_backend_resources())

        service.codegraph_scheduler.start()
        service.understand_scheduler.start()
        service.plugin_update_scheduler.start()
        service.model_sync_scheduler.start()
        interrupted_uploads = service.store.recover_interrupted_document_uploads()
        if interrupted_uploads:
            logger.info("恢复待核对的文档上传任务 count=%s", interrupted_uploads)
        service.doc_sync_scheduler.start()
        service.workflow_scheduler.start()
        # data_retention_scheduler 已在首次升级迁移完成后启动（见上）。
        for _slug, _runtime in service.workspace_runtimes.items():
            _runtime.start()
        asyncio.create_task(service.business_ledgers.load_all_async())
        logger.info(
            "调度器已启动 codegraph/understand/plugin_update/doc_sync/workflow/工作台"
            "（data_retention 随首次迁移完成已启动）"
        )
        yield
        logger.info("Agent Bridge 服务停止 root=%s", resolved_paths.root)
        if not plugin_task.done():
            plugin_task.cancel()

        def _stop_workspace_runtime(runtime) -> Callable[[], None]:
            def _stop() -> None:
                try:
                    runtime.stop_all()
                finally:
                    runtime.stop()

            return _stop

        shutdown_steps = [
            ShutdownStep("codegraph_dashboards", service.codegraph.ua_client.stop_all_dashboards),
            ShutdownStep("claude_mem_workers", service.memory.worker_service.stop_all_workers),
            ShutdownStep("model_evaluations", service.model_evaluations.stop_all),
            *(
                ShutdownStep(f"workspace_{slug}", _stop_workspace_runtime(runtime))
                for slug, runtime in service.workspace_runtimes.items()
            ),
            ShutdownStep("codegraph_scheduler", service.codegraph_scheduler.stop),
            ShutdownStep("understand_scheduler", service.understand_scheduler.stop),
            ShutdownStep("plugin_update_scheduler", service.plugin_update_scheduler.stop),
            ShutdownStep("model_sync_scheduler", service.model_sync_scheduler.stop),
            ShutdownStep("doc_sync_scheduler", service.doc_sync_scheduler.stop),
            ShutdownStep("workflow_scheduler", service.workflow_scheduler.stop),
            ShutdownStep("data_retention_scheduler", service.data_retention_scheduler.stop),
        ]
        unfinished = await run_shutdown_steps(
            shutdown_steps, budget_seconds=LIFESPAN_SHUTDOWN_BUDGET_SECONDS
        )
        if unfinished:
            logger.error("Agent Bridge 服务收尾未全部完成 unfinished=%s", unfinished)
        logger.info("Agent Bridge 服务已停止")

    app = FastAPI(title="Agent Bridge", docs_url=None, openapi_url=None, redoc_url=None, lifespan=lifespan)
    app.state.agent_bridge_service = service

    def require_dashboard_repository(scope, repo_key: str) -> None:
        request = Request(scope)
        current_actor = identity_resolver.resolve(request).user_id
        service.codegraph.get_repository(current_actor, repo_key)

    def require_memory_dashboard(scope, block_key: str) -> None:
        request = Request(scope)
        current_actor = identity_resolver.resolve(request).user_id
        service.memory.get_block(current_actor, block_key)

    app.add_middleware(
        DashboardProxyMiddleware,
        target_resolver=service.codegraph.dashboard_proxy_target,
        token_resolver=service.codegraph.dashboard_repo_by_token,
        access_checker=require_dashboard_repository,
    )
    app.add_middleware(
        MemoryDashboardProxyMiddleware,
        target_resolver=service.memory.dashboard_proxy_target,
        access_checker=require_memory_dashboard,
    )
    completions = CompletionInbox()
    app.add_middleware(
        AgentWorkspaceProxyMiddleware,
        service=service,
        identity_resolver=identity_resolver,
        completions=completions,
    )
    static_dir = Path(__file__).parent.parent / "static" / "capabilities"
    app.mount("/static/capabilities", StaticFiles(directory=static_dir, check_dir=False), name="capabilities-static")

    @app.get("/")
    def root() -> RedirectResponse:
        return RedirectResponse(url="/agent-bridge/", status_code=307)

    def identity(request: Request):
        return identity_resolver.resolve(request)

    def actor(current_identity=Depends(identity)) -> str:
        return current_identity.user_id

    def personal_actor(request: Request) -> str:
        # 个人凭据只能绑定基础登录主体，不能把临时维护身份固化成长期 Key。
        return identity_resolver.resolve_base(request).user_id

    @app.get("/api/v1/auth/admin/status")
    def admin_status(request: Request) -> dict[str, Any]:
        token = request.cookies.get(admin_access.cookie_name, "").strip()
        return admin_access.status(token)

    @app.post("/api/v1/auth/admin/session")
    def create_admin_session(request: Request, payload: AdminLoginRequest) -> JSONResponse:
        try:
            subject_user_id = identity_resolver.resolve_base(request).user_id
        except AgentBridgeError:
            subject_user_id = "anonymous"
        result = admin_access.login(
            password=payload.password,
            subject_user_id=subject_user_id,
        )
        token = str(result.pop("session_token"))
        response = JSONResponse(content=result)
        response.set_cookie(
            admin_access.cookie_name,
            token,
            max_age=12 * 60 * 60,
            httponly=True,
            secure=identity_resolver.config.cookie_secure,
            samesite="lax",
            path="/",
        )
        return response

    def revoke_admin_workspace_capabilities(request: Request) -> None:
        # 管理员 Cookie 的 sub 是提权前的用户，工作台授权绑定的是维护管理员。
        token = request.cookies.get(admin_access.cookie_name, "").strip()
        admin_actor = password_admin_actor()
        if admin_actor and admin_access.decode_session(token):
            service.sync_personal_workspace_capabilities_expiry(admin_actor, expires_at=None)

    @app.delete("/api/v1/auth/admin/session")
    def delete_admin_session(request: Request) -> JSONResponse:
        revoke_admin_workspace_capabilities(request)
        response = JSONResponse(content={"active": False})
        response.delete_cookie(admin_access.cookie_name, path="/")
        return response

    @app.put("/api/v1/auth/admin/password")
    def change_admin_password(
        payload: ChangeAdminPasswordRequest,
        current_actor: str = Depends(actor),
    ) -> dict[str, bool]:
        return admin_access.change_password(
            actor=current_actor,
            current_password=payload.current_password,
            new_password=payload.new_password,
        )

    @app.get("/api/v1/auth/sso/callback")
    def sso_callback(
        token: str = Query(min_length=1),
        next_path: str = Query(default="/agent-bridge/", alias="next"),
    ) -> RedirectResponse:
        identity_resolver.decode_sso_token(token)
        if not next_path.startswith("/") or next_path.startswith("//"):
            next_path = "/agent-bridge/"
        response = RedirectResponse(url=next_path, status_code=303)
        response.set_cookie(
            identity_resolver.config.cookie_name,
            token,
            httponly=True,
            secure=identity_resolver.config.cookie_secure,
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/api/v1/auth/logout")
    def logout(request: Request) -> RedirectResponse:
        revoke_admin_workspace_capabilities(request)
        user_id = identity_resolver.revoke_session(request)
        if user_id:
            service.workspace_client_handoff.revoke_for_user(user_id)
            service.sync_personal_workspace_capabilities_expiry(user_id, expires_at=None)
        response = RedirectResponse(url="/agent-bridge/", status_code=303)
        response.delete_cookie(identity_resolver.config.cookie_name, path="/")
        response.delete_cookie(admin_access.cookie_name, path="/")
        return response

    @app.exception_handler(AgentBridgeError)
    async def _handle_agent_bridge_error(request: Request, exc: AgentBridgeError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @app.exception_handler(McpToolSyncError)
    async def _handle_mcp_sync_error(request: Request, exc: McpToolSyncError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.message, "code": exc.code, "upstream_status": exc.upstream_status},
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        if getattr(request.scope.get("route"), "name", None) == "register_mcp_service":
            # 默认 422 会包含原始 input，缺字段时可能回显整份含凭据的配置。
            return JSONResponse(status_code=422, content={"detail": "MCP 服务配置格式无效，请检查表单字段"})
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(WorkflowDefinitionValidationError)
    async def _handle_workflow_validation_error(request: Request, exc: WorkflowDefinitionValidationError) -> JSONResponse:
        from dataclasses import asdict

        return JSONResponse(
            status_code=400,
            content={"detail": exc.message, "errors": [asdict(issue) for issue in exc.issues]},
        )

    if admins is None:
        @app.middleware("http")
        async def _reload_admins_if_dynamic(request: Request, call_next):
            reloaded = load_server_admins(resolved_paths)
            if reloaded != service.access.admins:
                service.access.admins = reloaded
                service.access.bootstrap_admin_memberships()
            admin_access.admins = reloaded
            service.admins = reloaded
            service.capabilities.admins = reloaded
            service.governance.admins = reloaded
            service.codegraph.admins = reloaded
            service.workflows.admins = reloaded
            service.skills.admins = reloaded
            service.scripts.admins = reloaded
            service.model_evaluations._admins = reloaded
            service.memory.admins = reloaded
            service.business_ledgers.admins = reloaded
            service.plugin_update_scheduler._admins = reloaded
            service.dsh.admins = reloaded
            service.dsh_configs.admins = reloaded
            return await call_next(request)

    def save_upload(file: UploadFile, *, max_bytes: int | None = None) -> Path:
        resolved_paths.run_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(upload_filename(file)).suffix
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, dir=resolved_paths.run_dir, suffix=suffix) as output:
                tmp_path = Path(output.name)
                copied = 0
                while chunk := file.file.read(1024 * 1024):
                    copied += len(chunk)
                    if max_bytes is not None and copied > max_bytes:
                        raise HTTPException(status_code=413, detail="文件超过上传大小限制")
                    output.write(chunk)
            return tmp_path
        except Exception:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    def upload_filename(file: UploadFile) -> str:
        return Path((file.filename or "upload").replace("\\", "/")).name or "upload"

    def catalog_sources(current_actor: str, profile_key: str | None, query: str | None) -> list[dict[str, Any]]:
        mcp_items = service.capabilities.list_service_summaries(current_actor)
        source_keys = [item["service_key"] for item in mcp_items]
        allowed_keys = set(
            service.governance.filter_source_keys(
                actor=current_actor, profile_key=profile_key, source_type="mcp_service", source_keys=source_keys,
            )
        )
        sources = []
        for item in mcp_items:
            if item["service_key"] not in allowed_keys:
                continue
            tags = item.get("tags", [])
            text = f"{item['service_key']} {item['name']} {item.get('description', '')} {' '.join(tags)}".lower()
            if query and query.lower() not in text:
                continue
            sources.append({"source_type": "mcp_service", "source_key": item["service_key"], "name": item["name"], "description": item["description"], "status": item["status"], "tags": tags})
        openapi_items = service.capabilities.list_openapi_service_summaries(current_actor)
        openapi_source_keys = [item["service_key"] for item in openapi_items]
        allowed_openapi_keys = set(
            service.governance.filter_source_keys(
                actor=current_actor,
                profile_key=profile_key,
                source_type="openapi_service",
                source_keys=openapi_source_keys,
            )
        )
        for item in openapi_items:
            if item["service_key"] not in allowed_openapi_keys:
                continue
            tags = item.get("tags", [])
            text = f"{item['service_key']} {item['name']} {item.get('description', '')} {' '.join(tags)}".lower()
            if query and query.lower() not in text:
                continue
            sources.append({"source_type": "openapi_service", "source_key": item["service_key"], "name": item["name"], "description": item["description"], "status": item["status"], "tags": tags})
        return sources

    # Register route modules
    from agent_bridge.api.routes.health import router as health_router
    app.include_router(health_router)

    from agent_bridge.api.routes.access_control import create_access_control_routes
    app.include_router(create_access_control_routes(service, actor, identity), prefix="/api/v1")

    from agent_bridge.api.routes.knowledge import create_knowledge_routes
    app.include_router(create_knowledge_routes(service, actor, save_upload, upload_filename), prefix="/api/v1")

    from agent_bridge.api.routes.capabilities import create_capability_routes
    app.include_router(create_capability_routes(service, actor, catalog_sources), prefix="/api/v1")

    from agent_bridge.api.routes.governance import create_governance_routes
    app.include_router(create_governance_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.agent_runs import create_agent_runs_routes
    app.include_router(create_agent_runs_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.builtins import create_builtin_routes
    app.include_router(create_builtin_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.workflows import create_workflow_routes
    app.include_router(create_workflow_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.script_runtime import create_script_runtime_routes
    app.include_router(create_script_runtime_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.memory import create_memory_routes
    app.include_router(create_memory_routes(service, actor), prefix="/api/v1")
    from agent_bridge.api.routes.memory_backend import create_memory_backend_routes
    app.include_router(create_memory_backend_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.business_ledgers import create_business_ledger_routes
    app.include_router(create_business_ledger_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.dashboard import create_dashboard_routes
    app.include_router(create_dashboard_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.retrieval_probe import create_retrieval_probe_routes
    app.include_router(create_retrieval_probe_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.model_evaluations import create_model_evaluation_routes
    app.include_router(create_model_evaluation_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.onboarding import create_onboarding_routes
    app.include_router(create_onboarding_routes(service, actor), prefix="/api/v1")

    from agent_bridge.api.routes.agent_workspace import (
        create_agent_workspace_routes,
        create_dsh_routes,
    )

    app.include_router(
        create_agent_workspace_routes(service, actor, personal_actor, identity_resolver=identity_resolver), prefix="/api/v1"
    )
    # 旧路径保留至少一个版本，语义等价于 agent=dsh。
    app.include_router(create_dsh_routes(service, actor, identity_resolver=identity_resolver), prefix="/api/v1")

    from agent_bridge.api.routes.knowledge_public import create_knowledge_public_routes
    app.include_router(create_knowledge_public_routes(service, actor, personal_actor, save_upload, upload_filename), prefix="/api/v1")

    # MCP streamable HTTP endpoint
    from agent_bridge.capability_hub.gateway.metamcp import setup_mcp_route
    from agent_bridge.api.routes.workspace_terminal import create_terminal_routes
    app.include_router(create_terminal_routes(service, identity_resolver), prefix="/api/v1")
    from agent_bridge.api.routes.workspace_client import create_client_routes
    from agent_bridge.api.routes.workspace_completion import create_completion_routes
    app.include_router(create_client_routes(service, identity_resolver))
    app.include_router(create_completion_routes(service, identity_resolver, completions))
    setup_mcp_route(app, service, identity_resolver)

    @app.get("/agent-browser", include_in_schema=False)
    @app.get("/agent-browser/{retired_path:path}", include_in_schema=False)
    def retired_browser_link() -> HTMLResponse:
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>远程浏览器已下线</title><h1>远程浏览器已下线</h1>'
            '<p>请使用专用隔离客户端打开 Web 工作台，或进入支持的个人网页终端。</p>'
            '<p><a href="/agent-bridge/workspace">返回 Agent 工作台</a></p></html>',
            status_code=410,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.get("/agent-bridge/{route_path:path}", response_class=HTMLResponse)
    def capability_admin_history_route(route_path: str) -> HTMLResponse:
        """为 Vue Router 的 History 路由提供深链接刷新入口。"""
        return HTMLResponse(content=capability_admin_page(), media_type="text/html")

    return app
