"""Orca 工作台能力平面注入：通过 Orca 设置把 Profile MCP 下发给三个 harness。

Orca 把全局设置保存在 ``<ORCA_USER_DATA_PATH>/profiles/<active>/profile-state.db``
的 ``profile_state_documents``（``domain=settings``）文档里（旧版 Profile 为
``orca-data.json``）。本模块负责编排与状态恢复，具体路径/存储/harness 细节拆分在：

- :mod:`agent_bridge.agent_workspace.orca_profile_store`：Orca 设置库安全读写；
- :mod:`agent_bridge.agent_workspace.orca_harness`：Pi / OpenCode / DSH 隔离配置。

注入策略：

- **pi**：``agentDefaultEnv.pi.PI_CODING_AGENT_DIR`` 指向持久镜像目录
  ``<ORCA_DATA>/.agent-bridge/pi-agent``，镜像用户真实 Pi 配置并合并 ``mcp.json``；
- **opencode**：``OPENCODE_CONFIG`` 指向托管合并配置，同时把
  ``XDG_STATE_HOME`` 隔离到本次 runtime 的 capability 目录，避免 OpenCode 2.x
  复用同组共享 Linux HOME 下的常驻后台服务（导致注入失效或跨用户串话）；
- **dsh**：``agentDefaultEnv.dsh.DSH_HOME`` 指向持久镜像目录
  ``<ORCA_DATA>/.agent-bridge/dsh-home``，在 ``cordis.patch.yml`` 追加托管 MCP 行；
  DSH TUI 与 Orca DSH Native Chat（ACP）都读取 ``$DSH_HOME/cordis.patch.yml``，
  因此不再改写用户的 ``agentCmdOverrides.dsh``；
- capability token 只经 Orca 进程环境 ``AGENT_BRIDGE_ORCA_CAPABILITY`` 传入
  （DSH patch 因协议只能直写 0600 文件），不写进 Orca 设置库。

``state.json`` 记录注入时的 ``profile_id`` 与 ``store_kind``，恢复时按记录精确回写
对应 Profile 的 DB/JSON，不因运行期间切换 Orca active profile 而写错库。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from agent_bridge.agent_workspace import safe_files
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.agent_workspace.orca_harness import (
    CAPABILITY_HEADER,
    MCP_TIMEOUT_SECONDS,
    ORCA_CAPABILITY_ENV,
    PI_SERVER_KEY,
    PROFILE_HEADER,
    _DSH_HOME_SETTING_PATH,
    _OPENCODE_SETTING_PATH,
    _OPENCODE_STATE_SETTING_PATH,
    _PI_SETTING_PATH,
    cleanup_dsh_shell,
    cleanup_pi_shell,
    prepare_dsh_files,
    prepare_opencode_files,
    prepare_pi_files,
)
from agent_bridge.agent_workspace.orca_profile_store import (
    SettingsStore,
    assert_safe_managed_path,
    capability_dir,
    copy_settings,
    ensure_safe_managed_dir,
    managed_root,
    read_storage,
    remove_capability_tree,
    remove_tree,
    tighten_file_nofollow,
    write_storage,
)
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

__all__ = [
    "CAPABILITY_HEADER",
    "MCP_TIMEOUT_SECONDS",
    "ORCA_CAPABILITY_ENV",
    "ORCA_TUI_AGENTS",
    "ORCA_ENABLED_TUI_AGENTS",
    "ORCA_DISABLED_TUI_AGENTS",
    "ORCA_WEB_DEFAULTS_MARKER_KEY",
    "ORCA_WEB_SETTINGS_STORAGE_KEY",
    "PI_SERVER_KEY",
    "PROFILE_HEADER",
    "apply_orca_capability_injection",
    "apply_orca_workspace_defaults",
    "managed_orca_defaults",
    "restore_orca_capability_injection",
    "restore_orca_workspace_defaults",
    "restore_orca_workspace_injections",
]

_STATE_VERSION = 2
_STATE_FILENAME = "state.json"
_DEFAULTS_STATE_VERSION = 1
_DEFAULTS_STATE_FILENAME = "orca-defaults-state.json"
_MISSING = object()

# Orca v1.4.318 的全部 TuiAgent（见 ``TUI_AGENT_AUTO_PICK_ORDER`` / ``TUI_AGENT_CONFIG``）。
# 工作台默认只启用 dsh / pi / opencode2，其余都写入全局 ``disabledTuiAgents``。
ORCA_ENABLED_TUI_AGENTS: tuple[str, ...] = ("dsh", "pi", "opencode2")
ORCA_TUI_AGENTS: tuple[str, ...] = (
    "claude",
    "claude-agent-teams",
    "codebuddy",
    "openclaude",
    "codex",
    "autohand",
    "ante",
    "trae",
    "opencode",
    "opencode2",
    "mimo-code",
    "minimax-code",
    "pi",
    "omp",
    "prime-agent",
    "qoder",
    "qoder-cn",
    "gemini",
    "antigravity",
    "aider",
    "goose",
    "amp",
    "kilo",
    "kiro",
    "crush",
    "aug",
    "cline",
    "freebuff",
    "codebuff",
    "command-code",
    "continue",
    "cursor",
    "droid",
    "kimi",
    "mistral-vibe",
    "qwen-code",
    "rovo",
    "hermes",
    "openclaw",
    "copilot",
    "grok",
    "muse",
    "dsh",
    "zcode",
    "devin",
    "jcode",
    "reasonix",
)
ORCA_DISABLED_TUI_AGENTS: tuple[str, ...] = tuple(
    agent for agent in ORCA_TUI_AGENTS if agent not in ORCA_ENABLED_TUI_AGENTS
)
ORCA_DEFAULT_SURFACE = "chat"
# Orca Web 客户端把本机默认设置保存在浏览器 localStorage；服务端 bootstrap 页在
# 首次加载前合并这两个键。marker 用于区分托管注入值与用户在浏览器里的显式修改。
ORCA_WEB_SETTINGS_STORAGE_KEY = "orca.web.settings.v1"
ORCA_WEB_DEFAULTS_MARKER_KEY = "agent-bridge.orca.defaults.v1"


def managed_orca_defaults() -> dict[str, Any]:
    """Orca 工作台托管默认设置的规范化载荷。"""
    return {
        "agentDefaultSurface": ORCA_DEFAULT_SURFACE,
        "disabledTuiAgents": list(ORCA_DISABLED_TUI_AGENTS),
    }


def _state_path(config_dir: Path) -> Path:
    return capability_dir(config_dir) / _STATE_FILENAME


def _path_key(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _path_from_key(key: str) -> tuple[str, ...]:
    return tuple(part for part in str(key).split(".") if part)


def _get_path(
    settings: dict[str, Any], path: tuple[str, ...], default: Any = _MISSING
) -> Any:
    current: Any = settings
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return default
        current = current[part]
    return current


def _set_path(settings: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    current: Any = settings
    for index, part in enumerate(path):
        if index == len(path) - 1:
            current[part] = copy_settings({"value": value})["value"]
            return
        child = current.get(part, _MISSING)
        if child is _MISSING:
            child = {}
            current[part] = child
        if not isinstance(child, dict):
            raise ValidationError(
                f"Orca 设置结构异常：{_path_key(path[: index + 1])} 不是对象，拒绝覆盖"
            )
        current = child


def _delete_path(settings: dict[str, Any], path: tuple[str, ...]) -> None:
    stack: list[tuple[dict[str, Any], str]] = []
    current: Any = settings
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return
        stack.append((current, part))
        current = current[part]
    parent, last = stack[-1]
    parent.pop(last, None)


def _state_payload(
    *,
    original: dict[str, Any],
    desired: dict[tuple[str, ...], str],
    profile_id: str,
    store_kind: str,
) -> dict[str, Any]:
    previous: dict[str, dict[str, Any]] = {}
    parents: dict[str, bool] = {}
    injected: dict[str, str] = {}
    for path, value in desired.items():
        key = _path_key(path)
        current = _get_path(original, path, _MISSING)
        previous[key] = {
            "present": current is not _MISSING,
            "value": None if current is _MISSING else copy_settings({"v": current})["v"],
        }
        injected[key] = value
        for index in range(1, len(path)):
            parent = path[:index]
            parent_key = _path_key(parent)
            if parent_key not in parents:
                existed = _get_path(original, parent, _MISSING)
                parents[parent_key] = isinstance(existed, dict)
    return {
        "version": _STATE_VERSION,
        "profile_id": profile_id,
        "store_kind": store_kind,
        "injected": injected,
        "previous": previous,
        "parents": parents,
    }


def _load_injection_state(config_dir: Path) -> dict[str, Any] | None:
    state_path = _state_path(config_dir)
    try:
        if not state_path.exists() and not state_path.is_symlink():
            return None
        from agent_bridge.agent_workspace.orca_profile_store import (
            assert_safe_managed_path,
        )

        assert_safe_managed_path(config_dir, state_path)
    except ValidationError:
        logger.warning("拒绝读取软链/越界形式的 Orca 能力平面状态 path=%s", state_path)
        return None
    payload = safe_files.read_managed_json(state_path, label="Orca 能力平面状态")
    if not isinstance(payload, dict) or payload.get("version") not in {1, 2}:
        logger.warning("Orca 能力平面状态无效 path=%s", state_path)
        return None
    return payload


def _resolve_owner(
    config_dir: Path, uid: int | None, gid: int | None
) -> tuple[int, int]:
    if uid is not None and gid is not None:
        return uid, gid
    try:
        info = config_dir.stat()
        return int(info.st_uid), int(info.st_gid)
    except OSError:
        return os.geteuid(), os.getegid()


def _cleanup_shells(config_dir: Path, uid: int, gid: int) -> None:
    cleanup_pi_shell(config_dir, uid=uid, gid=gid)
    cleanup_dsh_shell(config_dir, uid=uid, gid=gid)


def restore_orca_capability_injection(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """恢复注入前设置并清理托管注入文件；无状态时只清残留文件与注入条目。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    state = _load_injection_state(config_dir)
    if not state:
        if capability_dir(config_dir).exists() or capability_dir(config_dir).is_symlink():
            remove_capability_tree(config_dir)
        _cleanup_shells(config_dir, resolved_uid, resolved_gid)
        return
    injected = state.get("injected")
    previous = state.get("previous")
    parents = state.get("parents")
    if not isinstance(injected, dict) or not isinstance(previous, dict):
        logger.warning("Orca 能力平面状态字段缺失 config_dir=%s", config_dir)
        remove_capability_tree(config_dir)
        _cleanup_shells(config_dir, resolved_uid, resolved_gid)
        return
    profile_id = state.get("profile_id")
    store_kind = state.get("store_kind")
    try:
        if isinstance(profile_id, str) and profile_id and isinstance(store_kind, str) and store_kind:
            store = read_storage(
                config_dir, profile_id=profile_id, store_kind=store_kind
            )
        else:
            # 兼容旧版 version=1 状态：没有记录 profile 时回退当前 active。
            store = read_storage(config_dir)
    except ValidationError as exc:
        logger.warning(
            "无法定位 Orca 注入记录的 Profile 存储，仅清理托管注入文件 "
            "config_dir=%s profile_id=%s store_kind=%s 原因=%s",
            config_dir,
            profile_id,
            store_kind,
            exc,
        )
        remove_capability_tree(config_dir)
        _cleanup_shells(config_dir, resolved_uid, resolved_gid)
        return
    current = copy_settings(store.settings)
    restored = copy_settings(current)
    changed = False
    for key, value in injected.items():
        path = _path_from_key(key)
        if not path:
            continue
        current_value = _get_path(current, path, _MISSING)
        if current_value != value:
            logger.warning(
                "Orca 设置 %s 已被修改或缺失，保留当前值并跳过恢复", key
            )
            continue
        entry = previous.get(key)
        if isinstance(entry, dict) and entry.get("present"):
            _set_path(restored, path, entry.get("value"))
        else:
            _delete_path(restored, path)
        changed = True
    if changed and isinstance(parents, dict):
        for parent_key, existed in sorted(
            parents.items(), key=lambda item: -len(item[0].split("."))
        ):
            if existed:
                continue
            parent_path = _path_from_key(parent_key)
            parent_value = _get_path(restored, parent_path, _MISSING)
            if parent_value == {}:
                _delete_path(restored, parent_path)
    if changed and restored != current:
        write_storage(
            config_dir, store, restored, uid=resolved_uid, gid=resolved_gid
        )
    remove_capability_tree(config_dir)
    _cleanup_shells(config_dir, resolved_uid, resolved_gid)
    logger.info(
        "Orca 能力平面注入已清理 config_dir=%s profile_id=%s store_kind=%s",
        config_dir,
        store.profile_id,
        store.kind,
    )


def _defaults_state_path(config_dir: Path) -> Path:
    return managed_root(config_dir) / _DEFAULTS_STATE_FILENAME


def _defaults_desired() -> dict[str, Any]:
    return managed_orca_defaults()


def _defaults_state_payload(
    *,
    original: dict[str, Any],
    desired: dict[str, Any],
    profile_id: str,
    store_kind: str,
) -> dict[str, Any]:
    previous: dict[str, dict[str, Any]] = {}
    for key in desired:
        current = _get_path(original, (key,), _MISSING)
        previous[key] = {
            "present": current is not _MISSING,
            "value": None if current is _MISSING else copy_settings({"v": current})["v"],
        }
    return {
        "version": _DEFAULTS_STATE_VERSION,
        "profile_id": profile_id,
        "store_kind": store_kind,
        "injected": copy_settings(desired),
        "previous": previous,
    }


def _load_defaults_state(config_dir: Path) -> dict[str, Any] | None:
    state_path = _defaults_state_path(config_dir)
    try:
        if not state_path.exists() and not state_path.is_symlink():
            return None
        assert_safe_managed_path(config_dir, state_path)
    except ValidationError:
        logger.warning("拒绝读取软链/越界形式的 Orca 工作台默认设置状态 path=%s", state_path)
        return None
    payload = safe_files.read_managed_json(state_path, label="Orca 工作台默认设置状态")
    if not isinstance(payload, dict) or payload.get("version") != _DEFAULTS_STATE_VERSION:
        logger.warning("Orca 工作台默认设置状态无效 path=%s", state_path)
        return None
    if not isinstance(payload.get("injected"), dict) or not isinstance(
        payload.get("previous"), dict
    ):
        logger.warning("Orca 工作台默认设置状态字段缺失 path=%s", state_path)
        return None
    return payload


def _remove_defaults_state(config_dir: Path) -> None:
    state_path = _defaults_state_path(config_dir)
    try:
        assert_safe_managed_path(config_dir, state_path)
    except ValidationError:
        logger.warning("拒绝清理软链/越界形式的 Orca 默认设置状态 path=%s", state_path)
        return
    remove_tree(state_path)
    try:
        managed_root(config_dir).rmdir()
    except OSError:
        pass


def restore_orca_workspace_defaults(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """恢复 Orca 默认交互面与 Agent 启用状态；保留运行期间被用户改过的键。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    state = _load_defaults_state(config_dir)
    if not state:
        return
    profile_id = state.get("profile_id")
    store_kind = state.get("store_kind")
    try:
        if isinstance(profile_id, str) and profile_id and isinstance(store_kind, str) and store_kind:
            store = read_storage(config_dir, profile_id=profile_id, store_kind=store_kind)
        else:
            store = read_storage(config_dir)
    except ValidationError as exc:
        logger.warning(
            "无法定位 Orca 默认设置记录的 Profile 存储，清理托管状态 "
            "config_dir=%s profile_id=%s store_kind=%s 原因=%s",
            config_dir,
            profile_id,
            store_kind,
            exc,
        )
        _remove_defaults_state(config_dir)
        return
    injected = state["injected"]
    previous = state["previous"]
    current = copy_settings(store.settings)
    restored = copy_settings(current)
    changed = False
    for key, value in injected.items():
        path = _path_from_key(key)
        if len(path) != 1:
            continue
        current_value = _get_path(current, path, _MISSING)
        if current_value != value:
            logger.warning("Orca 默认设置 %s 已被修改，保留当前值并跳过恢复", key)
            continue
        entry = previous.get(key)
        if isinstance(entry, dict) and entry.get("present"):
            _set_path(restored, path, entry.get("value"))
        else:
            _delete_path(restored, path)
        changed = True
    if changed and restored != current:
        write_storage(config_dir, store, restored, uid=resolved_uid, gid=resolved_gid)
    _remove_defaults_state(config_dir)
    logger.info(
        "Orca 默认设置注入已清理 config_dir=%s profile_id=%s store_kind=%s",
        config_dir,
        store.profile_id,
        store.kind,
    )


def apply_orca_workspace_defaults(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
) -> dict[str, Any]:
    """把 Orca 托管默认（Chat 模式、仅启用 dsh/pi/opencode2）写入当前 Profile。

    无论是否选择能力平面都必须执行；先撤销上一次托管状态，再记录当前原值。
    """
    config_dir = Path(config_dir)
    restore_orca_workspace_defaults(
        config_dir, uid=identity.uid, gid=identity.gid
    )
    store = read_storage(config_dir)
    original = copy_settings(store.settings)
    desired = _defaults_desired()
    new_settings = copy_settings(original)
    for key, value in desired.items():
        new_settings[key] = copy_settings({"v": value})["v"]
    state = _defaults_state_payload(
        original=original,
        desired=desired,
        profile_id=store.profile_id,
        store_kind="json" if store.kind == "json" else "db",
    )
    state_path = _defaults_state_path(config_dir)
    try:
        ensure_safe_managed_dir(
            config_dir,
            managed_root(config_dir),
            uid=identity.uid,
            gid=identity.gid,
            mode=0o700,
        )
        assert_safe_managed_path(config_dir, state_path)
        safe_files.write_managed_json_atomic(
            state_path,
            state,
            uid=identity.uid,
            gid=identity.gid,
            label="Orca 工作台默认设置状态",
        )
        tighten_file_nofollow(state_path, identity.uid, identity.gid)
        write_storage(
            config_dir,
            store,
            new_settings,
            uid=identity.uid,
            gid=identity.gid,
        )
    except Exception:
        _remove_defaults_state(config_dir)
        raise
    logger.info(
        "Orca 工作台默认设置已注入 config_dir=%s profile_id=%s surface=%s disabled=%s",
        config_dir,
        store.profile_id,
        ORCA_DEFAULT_SURFACE,
        len(ORCA_DISABLED_TUI_AGENTS),
    )
    return {
        "profile_id": store.profile_id,
        "store_kind": "json" if store.kind == "json" else "db",
        "agent_default_surface": ORCA_DEFAULT_SURFACE,
        "disabled_tui_agents": list(ORCA_DISABLED_TUI_AGENTS),
    }


def restore_orca_workspace_injections(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """统一恢复能力平面注入与工作台默认设置；两项都尝试后再抛出首个错误。"""
    first_error: Exception | None = None
    for label, action in (
        ("能力平面注入", restore_orca_capability_injection),
        ("工作台默认设置", restore_orca_workspace_defaults),
    ):
        try:
            action(config_dir, uid=uid, gid=gid)
        except Exception as exc:
            logger.warning(
                "恢复 Orca %s 失败 config_dir=%s", label, config_dir, exc_info=True
            )
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def apply_orca_capability_injection(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
    profile_key: str,
    mcp_url: str,
    capability_token: str,
) -> dict[str, str]:
    """把能力平面写入 Orca 对 pi/dsh/opencode 的启动配置；返回注入的配置路径。"""
    config_dir = Path(config_dir)
    profile_key = str(profile_key or "").strip()
    if not profile_key or not capability_token:
        raise ValidationError("Orca 能力平面注入缺少 profile_key 或 capability")
    if not mcp_url:
        raise ValidationError("Orca 能力平面注入缺少 MCP 地址")
    # 先撤销上一次注入，确保切换 Profile/重启时用户设置与文件从干净状态重建。
    restore_orca_capability_injection(
        config_dir, uid=identity.uid, gid=identity.gid
    )
    capability_dir_path = capability_dir(config_dir)
    ensure_safe_managed_dir(
        config_dir,
        capability_dir_path,
        uid=identity.uid,
        gid=identity.gid,
        mode=0o700,
    )
    try:
        store = read_storage(config_dir)
        original = copy_settings(store.settings)

        pi_source = _get_path(original, _PI_SETTING_PATH, _MISSING)
        pi_dir = prepare_pi_files(
            config_dir=config_dir,
            identity=identity,
            source_setting=pi_source if isinstance(pi_source, str) else "",
            profile_key=profile_key,
            mcp_url=mcp_url,
        )

        opencode_source = _get_path(original, _OPENCODE_SETTING_PATH, _MISSING)
        opencode_file, opencode_state_dir = prepare_opencode_files(
            config_dir=config_dir,
            capability_dir=capability_dir_path,
            identity=identity,
            source_config=opencode_source if isinstance(opencode_source, str) else "",
            profile_key=profile_key,
            mcp_url=mcp_url,
        )

        dsh_source = _get_path(original, _DSH_HOME_SETTING_PATH, _MISSING)
        dsh_info = prepare_dsh_files(
            config_dir=config_dir,
            identity=identity,
            source_home_setting=dsh_source if isinstance(dsh_source, str) else "",
            profile_key=profile_key,
            mcp_url=mcp_url,
            capability_token=capability_token,
        )

        desired: dict[tuple[str, ...], str] = {
            _PI_SETTING_PATH: str(pi_dir),
            _OPENCODE_SETTING_PATH: str(opencode_file),
            _OPENCODE_STATE_SETTING_PATH: str(opencode_state_dir),
        }
        if dsh_info is not None:
            desired[_DSH_HOME_SETTING_PATH] = dsh_info["dsh_home"]
        state = _state_payload(
            original=original,
            desired=desired,
            profile_id=store.profile_id,
            store_kind="json" if store.kind == "json" else "db",
        )
        new_settings = copy_settings(original)
        for path, value in desired.items():
            _set_path(new_settings, path, value)
        state_path = _state_path(config_dir)
        safe_files.write_managed_json_atomic(
            state_path,
            state,
            uid=identity.uid,
            gid=identity.gid,
            label="Orca 能力平面状态",
        )
        tighten_file_nofollow(state_path, identity.uid, identity.gid)
        try:
            write_storage(
                config_dir,
                store,
                new_settings,
                uid=identity.uid,
                gid=identity.gid,
            )
        except Exception:
            # 配置库事务未提交时不会留下半成品；移除状态与配置文件，保留原设置。
            remove_capability_tree(config_dir)
            _cleanup_shells(config_dir, identity.uid, identity.gid)
            raise
    except Exception:
        remove_capability_tree(config_dir)
        _cleanup_shells(config_dir, identity.uid, identity.gid)
        raise
    logger.info(
        "Orca 能力平面注入完成 config_dir=%s profile_id=%s profile=%s pi=%s "
        "opencode=%s opencode_state=%s dsh=%s",
        config_dir,
        store.profile_id,
        profile_key,
        pi_dir,
        opencode_file,
        opencode_state_dir,
        dsh_info["dsh_home"] if dsh_info else "skipped",
    )
    return {
        "pi_config_dir": str(pi_dir),
        "opencode_config": str(opencode_file),
        "opencode_state_dir": str(opencode_state_dir),
        "dsh_home": dsh_info["dsh_home"] if dsh_info else "",
        "dsh_patch": dsh_info["dsh_patch"] if dsh_info else "",
    }
