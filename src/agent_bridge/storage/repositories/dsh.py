"""DSH Web Runtime 的组级与全局运行配置持久化。"""

from __future__ import annotations

import json
import logging
from typing import Any

from agent_bridge.agent_workspace.models import WorkspaceModel
from agent_bridge.core.domain import ValidationError
from agent_bridge.core.timeutil import utc_iso

logger = logging.getLogger(__name__)


def _decode_models(raw: str | None) -> list[str]:
    try:
        payload = json.loads(raw or "[]")
    except Exception:
        return []
    if not isinstance(payload, list):
        return []
    return [str(item) for item in payload]


def _decode_model_vision(raw: str) -> dict[str, bool]:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict) and all(isinstance(value, bool) for value in payload.values()):
        return payload
    logger.warning("工作台图片输入配置读取失败，沿用上游模型能力 config=global")
    return {}


class DshConfigRepository:
    def __init__(self, db_path, connect) -> None:
        self._db_path = db_path
        self._connect = connect

    # -- 组级配置（Linux 用户 / 默认模型 / API Key） --

    def get_group_config(self, group_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT group_key, linux_user, default_model, api_key, updated_by, updated_at
                FROM dsh_group_configs WHERE group_key = ?
                """,
                (group_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_group_configs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT group_key, linux_user, default_model, api_key, updated_by, updated_at
                FROM dsh_group_configs ORDER BY group_key
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def save_group_config(
        self,
        *,
        group_key: str,
        linux_user: str,
        default_model: str,
        api_key: str | None,
        clear_api_key: bool,
        updated_by: str,
    ) -> dict[str, Any]:
        existing = self.get_group_config(group_key) or {}
        resolved_key = "" if clear_api_key else (api_key if api_key else str(existing.get("api_key") or ""))
        updated_at = utc_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dsh_group_configs (
                  group_key, linux_user, default_model, api_key, updated_by, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_key) DO UPDATE SET
                  linux_user = excluded.linux_user,
                  default_model = excluded.default_model,
                  api_key = excluded.api_key,
                  updated_by = excluded.updated_by,
                  updated_at = excluded.updated_at
                """,
                (group_key, linux_user, default_model, resolved_key, updated_by, updated_at),
            )
        return self.get_group_config(group_key) or {}

    def delete_group_config(self, group_key: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM dsh_group_configs WHERE group_key = ?", (group_key,))
            return cursor.rowcount > 0

    # -- 远程浏览器用户级偏好（分辨率与运行位置） --

    def get_browser_preferences_row(self, user_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT resolution, runtime_location FROM browser_user_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_browser_resolution(self, user_id: str) -> str | None:
        row = self.get_browser_preferences_row(user_id)
        return str(row["resolution"]) if row is not None else None

    def get_browser_runtime_location(self, user_id: str) -> str | None:
        row = self.get_browser_preferences_row(user_id)
        return str(row.get("runtime_location") or "") if row is not None else None

    def save_browser_preferences(
        self,
        user_id: str,
        *,
        resolution: str | None = None,
        runtime_location: str | None = None,
    ) -> dict[str, Any]:
        existing = self.get_browser_preferences_row(user_id) or {}
        resolved_resolution = (
            resolution if resolution is not None else str(existing.get("resolution") or "1600x900")
        )
        resolved_location = (
            runtime_location
            if runtime_location is not None
            else str(existing.get("runtime_location") or "local")
        )
        updated_at = utc_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO browser_user_preferences (user_id, resolution, runtime_location, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                  resolution = excluded.resolution,
                  runtime_location = excluded.runtime_location,
                  updated_at = excluded.updated_at
                """,
                (user_id, resolved_resolution, resolved_location, updated_at),
            )
        return {
            "user_id": user_id,
            "resolution": resolved_resolution,
            "runtime_location": resolved_location,
            "updated_at": updated_at,
        }

    def save_browser_resolution(self, user_id: str, resolution: str) -> dict[str, Any]:
        return self.save_browser_preferences(user_id, resolution=resolution)

    def save_browser_runtime_location(self, user_id: str, runtime_location: str) -> dict[str, Any]:
        return self.save_browser_preferences(user_id, runtime_location=runtime_location)

    # -- 全局运行配置（启动命令 / 空闲阈值 / 公共模型接入） --

    def get_runtime_config(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT web_command, pi_web_command, orca_command, idle_timeout_minutes, base_url,
                       available_models_json, model_vision_json, context_window, max_tokens,
                       model_configs_json, default_model, ai_vision_enabled, ai_vision_url,
                       ai_vision_email, ai_vision_password, ai_vision_space_id,
                       ai_vision_collection_mode, browser_enabled, browser_image,
                       browser_idle_timeout_minutes, browser_max_containers,
                       browser_memory_mb, browser_cpus, browser_internal_base_url,
                       browser_gpu_mode, browser_gpu_device, browser_gpu_method,
                       browser_remote_ssh_target, browser_remote_ssh_port,
                       browser_remote_ssh_key_path, browser_remote_proxy_host,
                       browser_remote_data_root,
                       browser_remote_home_root, browser_remote_port_pool,
                       browser_remote_cpus, browser_remote_memory_mb,
                       browser_remote_internal_base_url,
                       model_sync_enabled, model_sync_interval_minutes, model_sync_api_key,
                       model_sync_last_run_at, model_sync_last_success_at,
                       model_sync_last_error, model_sync_last_summary_json,
                       updated_at
                FROM dsh_runtime_config WHERE id = 1
                """
            ).fetchone()
        if row is None:
            return {
                "web_command": "",
                "pi_web_command": "",
                "orca_command": "",
                "idle_timeout_minutes": 0,
                "base_url": "",
                "available_models": [],
                "model_vision": {},
                "context_window": 0,
                "max_tokens": 0,
                "model_configs": None,
                "default_model": "",
                "ai_vision_enabled": 0,
                "ai_vision_url": "",
                "ai_vision_email": "",
                "ai_vision_password": "",
                "ai_vision_space_id": "",
                "ai_vision_collection_mode": "full",
                "browser_enabled": 1,
                "browser_image": "",
                "browser_idle_timeout_minutes": 30,
                "browser_max_containers": 10,
                "browser_memory_mb": 2048,
                "browser_cpus": 2,
                "browser_internal_base_url": "",
                "browser_gpu_mode": "auto",
                "browser_gpu_device": "",
                "browser_gpu_method": "auto",
                "browser_remote_ssh_target": "",
                "browser_remote_ssh_port": 22,
                "browser_remote_ssh_key_path": "",
                "browser_remote_proxy_host": "",
                "browser_remote_data_root": "/var/lib/agent-bridge/browser",
                "browser_remote_home_root": "",
                "browser_remote_port_pool": "58900-58949",
                "browser_remote_cpus": 4,
                "browser_remote_memory_mb": 8192,
                "browser_remote_internal_base_url": "",
                "model_sync_enabled": 0,
                "model_sync_interval_minutes": 10,
                "model_sync_api_key": "",
                "model_sync_last_run_at": "",
                "model_sync_last_success_at": "",
                "model_sync_last_error": "",
                "model_sync_last_summary": {},
                "updated_at": None,
            }
        config = dict(row)
        config["available_models"] = _decode_models(config.pop("available_models_json", None))
        config["model_vision"] = _decode_model_vision(config.pop("model_vision_json"))
        raw_models = config.pop("model_configs_json")
        try:
            config["model_configs"] = json.loads(raw_models) if raw_models is not None else None
        except ValueError as exc:
            raise ValidationError("无法读取已保存的工作台模型配置") from exc
        if raw_models is not None and not isinstance(config["model_configs"], list):
            raise ValidationError("已保存的工作台模型配置不是列表")
        raw_summary = config.pop("model_sync_last_summary_json", None)
        try:
            summary = json.loads(raw_summary) if raw_summary else {}
        except (TypeError, ValueError):
            logger.warning("工作台模型同步摘要读取失败，按空摘要处理 config=global")
            summary = {}
        config["model_sync_last_summary"] = summary if isinstance(summary, dict) else {}
        return config

    def save_runtime_config(
        self,
        *,
        web_command: str,
        idle_timeout_minutes: int,
        base_url: str,
        available_models: list[str],
        model_vision: dict[str, bool],
        pi_web_command: str | None = None,
        orca_command: str | None = None,
        context_window: int = 0,
        max_tokens: int = 0,
        model_configs: list[WorkspaceModel] | None = None,
        default_model: str = "",
        ai_vision_enabled: bool = False,
        ai_vision_url: str = "",
        ai_vision_email: str = "",
        ai_vision_password: str = "",
        ai_vision_space_id: str = "",
        ai_vision_collection_mode: str = "full",
        browser_enabled: bool = True,
        browser_image: str = "",
        browser_idle_timeout_minutes: int = 30,
        browser_max_containers: int = 10,
        browser_memory_mb: int = 2048,
        browser_cpus: int = 2,
        browser_internal_base_url: str = "",
        browser_gpu_mode: str = "auto",
        browser_gpu_device: str = "",
        browser_gpu_method: str = "auto",
        browser_remote_ssh_target: str = "",
        browser_remote_ssh_port: int = 22,
        browser_remote_ssh_key_path: str = "",
        browser_remote_proxy_host: str = "",
        browser_remote_data_root: str = "/var/lib/agent-bridge/browser",
        browser_remote_home_root: str = "",
        browser_remote_port_pool: str = "58900-58949",
        browser_remote_cpus: int = 4,
        browser_remote_memory_mb: int = 8192,
        browser_remote_internal_base_url: str = "",
        model_sync_enabled: bool = False,
        model_sync_interval_minutes: int = 10,
        model_sync_api_key: str = "",
    ) -> dict[str, Any]:
        updated_at = utc_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dsh_runtime_config (
                  id, web_command, pi_web_command, orca_command, idle_timeout_minutes, base_url,
                  available_models_json, model_vision_json, context_window, max_tokens,
                  model_configs_json, default_model, ai_vision_enabled, ai_vision_url,
                  ai_vision_email, ai_vision_password, ai_vision_space_id,
                  ai_vision_collection_mode, browser_enabled, browser_image,
                  browser_idle_timeout_minutes, browser_max_containers,
                  browser_memory_mb, browser_cpus, browser_internal_base_url,
                  browser_gpu_mode, browser_gpu_device, browser_gpu_method,
                  browser_remote_ssh_target, browser_remote_ssh_port,
                  browser_remote_ssh_key_path, browser_remote_proxy_host,
                  browser_remote_data_root,
                  browser_remote_home_root, browser_remote_port_pool,
                  browser_remote_cpus, browser_remote_memory_mb,
                  browser_remote_internal_base_url,
                  model_sync_enabled, model_sync_interval_minutes, model_sync_api_key,
                  updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  web_command = excluded.web_command,
                  pi_web_command = excluded.pi_web_command,
                  orca_command = excluded.orca_command,
                  idle_timeout_minutes = excluded.idle_timeout_minutes,
                  base_url = excluded.base_url,
                  available_models_json = excluded.available_models_json,
                  model_vision_json = excluded.model_vision_json,
                  context_window = excluded.context_window,
                  max_tokens = excluded.max_tokens,
                  model_configs_json = excluded.model_configs_json,
                  default_model = excluded.default_model,
                  ai_vision_enabled = excluded.ai_vision_enabled,
                  ai_vision_url = excluded.ai_vision_url,
                  ai_vision_email = excluded.ai_vision_email,
                  ai_vision_password = excluded.ai_vision_password,
                  ai_vision_space_id = excluded.ai_vision_space_id,
                  ai_vision_collection_mode = excluded.ai_vision_collection_mode,
                  browser_enabled = excluded.browser_enabled,
                  browser_image = excluded.browser_image,
                  browser_idle_timeout_minutes = excluded.browser_idle_timeout_minutes,
                  browser_max_containers = excluded.browser_max_containers,
                  browser_memory_mb = excluded.browser_memory_mb,
                  browser_cpus = excluded.browser_cpus,
                  browser_internal_base_url = excluded.browser_internal_base_url,
                  browser_gpu_mode = excluded.browser_gpu_mode,
                  browser_gpu_device = excluded.browser_gpu_device,
                  browser_gpu_method = excluded.browser_gpu_method,
                  browser_remote_ssh_target = excluded.browser_remote_ssh_target,
                  browser_remote_ssh_port = excluded.browser_remote_ssh_port,
                  browser_remote_ssh_key_path = excluded.browser_remote_ssh_key_path,
                  browser_remote_proxy_host = excluded.browser_remote_proxy_host,
                  browser_remote_data_root = excluded.browser_remote_data_root,
                  browser_remote_home_root = excluded.browser_remote_home_root,
                  browser_remote_port_pool = excluded.browser_remote_port_pool,
                  browser_remote_cpus = excluded.browser_remote_cpus,
                  browser_remote_memory_mb = excluded.browser_remote_memory_mb,
                  browser_remote_internal_base_url = excluded.browser_remote_internal_base_url,
                  model_sync_enabled = excluded.model_sync_enabled,
                  model_sync_interval_minutes = excluded.model_sync_interval_minutes,
                  model_sync_api_key = excluded.model_sync_api_key,
                  updated_at = excluded.updated_at
                """,
                (
                    web_command,
                    pi_web_command or "",
                    orca_command or "",
                    idle_timeout_minutes,
                    base_url,
                    json.dumps(available_models, ensure_ascii=False),
                    json.dumps(model_vision, ensure_ascii=False, sort_keys=True),
                    context_window,
                    max_tokens,
                    json.dumps(model_configs, ensure_ascii=False) if model_configs is not None else None,
                    default_model,
                    1 if ai_vision_enabled else 0,
                    ai_vision_url,
                    ai_vision_email,
                    ai_vision_password,
                    ai_vision_space_id,
                    ai_vision_collection_mode,
                    1 if browser_enabled else 0,
                    browser_image,
                    browser_idle_timeout_minutes,
                    browser_max_containers,
                    browser_memory_mb,
                    browser_cpus,
                    browser_internal_base_url,
                    browser_gpu_mode,
                    browser_gpu_device,
                    browser_gpu_method,
                    browser_remote_ssh_target,
                    browser_remote_ssh_port,
                    browser_remote_ssh_key_path,
                    browser_remote_proxy_host,
                    browser_remote_data_root,
                    browser_remote_home_root,
                    browser_remote_port_pool,
                    browser_remote_cpus,
                    browser_remote_memory_mb,
                    browser_remote_internal_base_url,
                    1 if model_sync_enabled else 0,
                    model_sync_interval_minutes,
                    model_sync_api_key,
                    updated_at,
                ),
            )
        return self.get_runtime_config()

    # -- 模型目录同步：专用内部入口（绕过公开保存校验） --

    def save_model_catalog(
        self,
        *,
        available_models: list[str],
        model_vision: dict[str, bool],
        context_window: int,
        max_tokens: int,
        model_configs: list[WorkspaceModel],
        default_model: str,
    ) -> None:
        """仅更新模型目录与全局默认模型，保留同步配置与最近状态字段。"""
        updated_at = utc_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO dsh_runtime_config (id) VALUES (1) ON CONFLICT(id) DO NOTHING"
            )
            conn.execute(
                """
                UPDATE dsh_runtime_config
                SET available_models_json = ?, model_vision_json = ?, context_window = ?,
                    max_tokens = ?, model_configs_json = ?, default_model = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    json.dumps(available_models, ensure_ascii=False),
                    json.dumps(model_vision, ensure_ascii=False, sort_keys=True),
                    context_window,
                    max_tokens,
                    json.dumps(model_configs, ensure_ascii=False),
                    default_model,
                    updated_at,
                ),
            )

    def clear_group_default_models(self, group_keys: list[str]) -> int:
        """清空给定小组的默认模型，不动其他字段与 update 时间戳之外的值。"""
        if not group_keys:
            return 0
        updated_at = utc_iso()
        with self._connect() as conn:
            cursor = conn.executemany(
                "UPDATE dsh_group_configs SET default_model = '', updated_at = ? WHERE group_key = ?",
                [(updated_at, group_key) for group_key in group_keys],
            )
            return max(cursor.rowcount or 0, 0)

    def update_model_sync_status(
        self,
        *,
        last_run_at: str | None = None,
        last_success_at: str | None = None,
        last_error: str | None = None,
        last_summary: dict[str, Any] | None = None,
    ) -> None:
        """只更新同步执行状态，不触碰配置内容与 ``updated_at``。"""
        assignments: list[str] = []
        params: list[Any] = []
        if last_run_at is not None:
            assignments.append("model_sync_last_run_at = ?")
            params.append(last_run_at)
        if last_success_at is not None:
            assignments.append("model_sync_last_success_at = ?")
            params.append(last_success_at)
        if last_error is not None:
            assignments.append("model_sync_last_error = ?")
            params.append(last_error)
        if last_summary is not None:
            assignments.append("model_sync_last_summary_json = ?")
            params.append(json.dumps(last_summary, ensure_ascii=False, sort_keys=True))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO dsh_runtime_config (id) VALUES (1) ON CONFLICT(id) DO NOTHING"
            )
            if assignments:
                conn.execute(
                    f"UPDATE dsh_runtime_config SET {', '.join(assignments)} WHERE id = 1",
                    params,
                )
