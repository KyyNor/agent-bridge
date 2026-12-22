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
                "browser_cpus": 2.0,
                "browser_internal_base_url": "",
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
        browser_cpus: float = 2.0,
        browser_internal_base_url: str = "",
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
                  browser_memory_mb, browser_cpus, browser_internal_base_url, updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    updated_at,
                ),
            )
        return self.get_runtime_config()
