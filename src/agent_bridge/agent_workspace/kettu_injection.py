"""Kettu 工作台的离线设置、能力平面注入与恢复。

Kettu v0.2.4 的 ``remote.direct.web`` 默认关闭且没有环境变量可开启，启动前必须
在 ``<KETTU_DAEMON_DATA>/settings.json`` 预置离线与回环直连配置。本模块：

- 以安全文件工具（拒绝软链、0600、归属目标用户）合并写入 ``settings.json``，
  保留用户已有键；用独立 0600 状态文件记录被托管键的原值，恢复时只回写仍等于
  托管值的键，保留用户运行期间的显式修改；
- 选择能力平面时，把 MetaMCP 端点与 capability 注入 Kettu 派生 Agent 的隔离
  配置（Pi ``mcp.json``、OpenCode ``opencode.json``、DSH ``cordis.patch.yml``），
  token 只经进程环境 ``AGENT_BRIDGE_KETTU_CAPABILITY`` 传递（DSH 协议限制需
  直写 0600 patch），不写入 Kettu 普通设置；
- 读取 ``remote/identity.json`` 中非敏感公钥，供根导航引导页判断是否已配对。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from agent_bridge.agent_workspace import safe_files
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.agent_workspace.orca_harness import (
    CAPABILITY_HEADER,
    MCP_TIMEOUT_SECONDS,
    PROFILE_HEADER,
    cleanup_dsh_shell,
    cleanup_pi_shell,
    prepare_dsh_files,
    prepare_opencode_files,
    prepare_pi_files,
)
from agent_bridge.agent_workspace.orca_profile_store import (
    assert_safe_managed_path,
    capability_dir,
    ensure_safe_managed_dir,
    managed_root,
    remove_capability_tree,
    remove_tree,
    tighten_file_nofollow,
)
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

__all__ = [
    "KETTU_CAPABILITY_ENV",
    "KETTU_OFFLINE_SETTINGS",
    "apply_kettu_capability_injection",
    "apply_kettu_offline_settings",
    "build_kettu_bootstrap_html",
    "read_kettu_identity_public_key",
    "restore_kettu_capability_injection",
    "restore_kettu_injections",
    "restore_kettu_offline_settings",
]

KETTU_CAPABILITY_ENV = "AGENT_BRIDGE_KETTU_CAPABILITY"
KETTU_SETTINGS_FILENAME = "settings.json"
_STATE_FILENAME = "kettu-managed-state.json"
_STATE_VERSION = 1
_MISSING = object()

# 离线与回环直连所需的托管设置（保留用户其它键）。
KETTU_OFFLINE_SETTINGS: dict[str, Any] = {
    "version": 1,
    "initialSetup": {"done": True},
    "onboarding": {"done": True, "step": "agents"},
    "cloud": {"enabled": False, "marketplaceCatalog": False},
    "updates": {
        "automatic": "off",
        "autoUpdateSafeExtensions": False,
        "checkAgents": False,
    },
    "remote": {
        "enabled": True,
        "direct": {"enabled": True, "web": True},
        "relay": False,
        "officialRelay": False,
        "communityRelay": False,
        "ownRelayEnabled": False,
        "discoverable": False,
        "webRemoteAdmin": False,
    },
}

_PUBLIC_KEY_FIELDS = (
    "hostKey",
    "hostPublicKey",
    "publicKeyB64",
    "publicKey",
    "key",
)


def _settings_path(config_dir: Path) -> Path:
    return config_dir / KETTU_SETTINGS_FILENAME


def _state_path(config_dir: Path) -> Path:
    return managed_root(config_dir) / _STATE_FILENAME


def _resolve_owner(config_dir: Path, uid: int | None, gid: int | None) -> tuple[int, int]:
    if uid is not None and gid is not None:
        return uid, gid
    try:
        info = config_dir.stat()
        return int(info.st_uid), int(info.st_gid)
    except OSError:
        return os.geteuid(), os.getegid()


def _path_key(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _path_from_key(key: str) -> tuple[str, ...]:
    return tuple(part for part in str(key).split(".") if part)


def _get_path(settings: dict[str, Any], path: tuple[str, ...], default: Any = _MISSING) -> Any:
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
            current[part] = copy.deepcopy(value)
            return
        child = current.get(part, _MISSING)
        if child is _MISSING or not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child


def _delete_path(settings: dict[str, Any], path: tuple[str, ...]) -> None:
    stack: list[tuple[dict[str, Any], str]] = []
    current: Any = settings
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return
        stack.append((current, part))
        current = current[part]
    if not stack:
        return
    parent, last = stack[-1]
    parent.pop(last, None)


def _flatten_leaves(payload: dict[str, Any], prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    leaves: dict[tuple[str, ...], Any] = {}
    for key, value in payload.items():
        path = prefix + (str(key),)
        if isinstance(value, dict):
            leaves.update(_flatten_leaves(value, path))
        else:
            leaves[path] = value
    return leaves


def _load_state(config_dir: Path) -> dict[str, Any]:
    state_path = _state_path(config_dir)
    try:
        if not state_path.exists() and not state_path.is_symlink():
            return {}
        assert_safe_managed_path(config_dir, state_path)
    except ValidationError:
        logger.warning("拒绝读取软链/越界形式的 Kettu 托管状态 path=%s", state_path)
        return {}
    payload = safe_files.read_managed_json(state_path, label="Kettu 托管状态")
    if not isinstance(payload, dict) or payload.get("version") != _STATE_VERSION:
        return {}
    return payload


def _save_state(
    config_dir: Path, state: dict[str, Any], *, uid: int, gid: int
) -> None:
    remaining = {key: value for key, value in state.items() if key != "version"}
    if not remaining:
        _remove_state(config_dir)
        return
    state_path = _state_path(config_dir)
    ensure_safe_managed_dir(
        config_dir, managed_root(config_dir), uid=uid, gid=gid, mode=0o700
    )
    assert_safe_managed_path(config_dir, state_path)
    payload = {"version": _STATE_VERSION, **state}
    safe_files.write_managed_json_atomic(
        state_path, payload, uid=uid, gid=gid, label="Kettu 托管状态"
    )
    tighten_file_nofollow(state_path, uid, gid)


def _remove_state(config_dir: Path) -> None:
    state_path = _state_path(config_dir)
    try:
        assert_safe_managed_path(config_dir, state_path)
    except ValidationError:
        logger.warning("拒绝清理软链/越界形式的 Kettu 托管状态 path=%s", state_path)
        return
    remove_tree(state_path)
    try:
        managed_root(config_dir).rmdir()
    except OSError:
        pass


def _read_settings(config_dir: Path) -> dict[str, Any]:
    settings_path = _settings_path(config_dir)
    if safe_files.is_symlink(settings_path):
        raise ValidationError(f"Kettu settings.json 不能是软链：{settings_path}")
    payload = safe_files.read_managed_json(settings_path, label="Kettu 设置")
    return payload if isinstance(payload, dict) else {}


def _write_settings(
    config_dir: Path, settings: dict[str, Any], *, uid: int, gid: int
) -> None:
    settings_path = _settings_path(config_dir)
    if safe_files.is_symlink(settings_path):
        raise ValidationError(f"Kettu settings.json 不能是软链：{settings_path}")
    safe_files.write_managed_json_atomic(
        settings_path, settings, uid=uid, gid=gid, label="Kettu 设置"
    )
    tighten_file_nofollow(settings_path, uid, gid)


def restore_kettu_offline_settings(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> bool:
    """恢复仍等于托管注入值的离线设置键；保留用户运行期间的显式修改。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return False
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    state = _load_state(config_dir)
    offline = state.get("offline")
    if not isinstance(offline, dict):
        return False
    injected = offline.get("injected")
    previous = offline.get("previous")
    if not isinstance(injected, dict) or not isinstance(previous, dict):
        logger.warning("Kettu 离线设置托管状态字段缺失 config_dir=%s", config_dir)
    else:
        try:
            current = _read_settings(config_dir)
        except ValidationError:
            current = None
        if current is not None:
            restored = copy.deepcopy(current)
            changed = False
            for key, value in injected.items():
                path = _path_from_key(key)
                if not path:
                    continue
                current_value = _get_path(current, path, _MISSING)
                if current_value != value:
                    logger.warning("Kettu 设置 %s 已被修改或缺失，保留当前值并跳过恢复", key)
                    continue
                entry = previous.get(key)
                if isinstance(entry, dict) and entry.get("present"):
                    _set_path(restored, path, entry.get("value"))
                else:
                    _delete_path(restored, path)
                changed = True
            parents = offline.get("parents")
            if changed and isinstance(parents, dict):
                for parent_key, existed in sorted(
                    parents.items(), key=lambda item: -len(item[0].split("."))
                ):
                    if existed:
                        continue
                    parent_path = _path_from_key(parent_key)
                    if _get_path(restored, parent_path, _MISSING) == {}:
                        _delete_path(restored, parent_path)
            if changed and restored != current:
                try:
                    _write_settings(
                        config_dir, restored, uid=resolved_uid, gid=resolved_gid
                    )
                except ValidationError as exc:
                    logger.warning("Kettu 离线设置恢复失败 config_dir=%s 原因=%s", config_dir, exc)
    state.pop("offline", None)
    try:
        _save_state(config_dir, state, uid=resolved_uid, gid=resolved_gid)
    except ValidationError:
        logger.warning("Kettu 托管状态更新失败 config_dir=%s", config_dir)
    return True


def apply_kettu_offline_settings(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
) -> dict[str, Any]:
    """合并写入离线/回环直连设置，并记录被托管键的原值（保留用户其它键）。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        raise ValidationError(f"Kettu 数据目录不存在：{config_dir}")
    restore_kettu_offline_settings(config_dir, uid=identity.uid, gid=identity.gid)
    original = _read_settings(config_dir)
    leaves = _flatten_leaves(KETTU_OFFLINE_SETTINGS)
    previous: dict[str, dict[str, Any]] = {}
    parents: dict[str, bool] = {}
    injected: dict[str, Any] = {}
    merged = copy.deepcopy(original)
    for path, value in leaves.items():
        key = _path_key(path)
        current = _get_path(original, path, _MISSING)
        previous[key] = {
            "present": current is not _MISSING,
            "value": None if current is _MISSING else copy.deepcopy(current),
        }
        injected[key] = copy.deepcopy(value)
        for index in range(1, len(path)):
            parent = path[:index]
            parent_key = _path_key(parent)
            if parent_key not in parents:
                existed = _get_path(original, parent, _MISSING)
                parents[parent_key] = isinstance(existed, dict)
        _set_path(merged, path, value)
    state = _load_state(config_dir)
    state["offline"] = {
        "injected": injected,
        "previous": previous,
        "parents": parents,
    }
    try:
        _save_state(config_dir, state, uid=identity.uid, gid=identity.gid)
        try:
            _write_settings(
                config_dir, merged, uid=identity.uid, gid=identity.gid
            )
        except Exception:
            state.pop("offline", None)
            try:
                _save_state(config_dir, state, uid=identity.uid, gid=identity.gid)
            except Exception:
                logger.warning("Kettu 托管状态回滚失败 config_dir=%s", config_dir, exc_info=True)
            raise
    except Exception:
        raise
    logger.info(
        "Kettu 离线设置已写入 config_dir=%s keys=%d", config_dir, len(injected)
    )
    return {"settings_path": str(_settings_path(config_dir)), "keys": sorted(injected)}


def restore_kettu_capability_injection(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """移除托管能力平面文件与 Ability shell 注入条目；保留 shell 空壳。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    state = _load_state(config_dir)
    has_capability = isinstance(state.get("capability"), dict)
    if capability_dir(config_dir).exists() or capability_dir(config_dir).is_symlink():
        remove_capability_tree(config_dir)
    cleanup_pi_shell(config_dir, uid=resolved_uid, gid=resolved_gid)
    cleanup_dsh_shell(config_dir, uid=resolved_uid, gid=resolved_gid)
    if has_capability:
        state.pop("capability", None)
        try:
            _save_state(config_dir, state, uid=resolved_uid, gid=resolved_gid)
        except ValidationError:
            logger.warning("Kettu 托管状态更新失败 config_dir=%s", config_dir)


def apply_kettu_capability_injection(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
    profile_key: str,
    mcp_url: str,
    capability_token: str,
) -> dict[str, str]:
    """把能力平面写入 Kettu 派生 Pi/OpenCode/DSH 的隔离配置，返回要追加的环境变量。"""
    config_dir = Path(config_dir)
    profile_key = str(profile_key or "").strip()
    if not profile_key or not capability_token:
        raise ValidationError("Kettu 能力平面注入缺少 profile_key 或 capability")
    if not mcp_url:
        raise ValidationError("Kettu 能力平面注入缺少 MCP 地址")
    restore_kettu_capability_injection(config_dir, uid=identity.uid, gid=identity.gid)
    capability_dir_path = capability_dir(config_dir)
    ensure_safe_managed_dir(
        config_dir, capability_dir_path, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    try:
        pi_dir = prepare_pi_files(
            config_dir=config_dir,
            identity=identity,
            source_setting="",
            profile_key=profile_key,
            mcp_url=mcp_url,
            capability_env=KETTU_CAPABILITY_ENV,
        )
        opencode_file, opencode_state_dir = prepare_opencode_files(
            config_dir=config_dir,
            capability_dir=capability_dir_path,
            identity=identity,
            source_config="",
            profile_key=profile_key,
            mcp_url=mcp_url,
            capability_env=KETTU_CAPABILITY_ENV,
        )
        dsh_info = prepare_dsh_files(
            config_dir=config_dir,
            identity=identity,
            source_home_setting="",
            profile_key=profile_key,
            mcp_url=mcp_url,
            capability_token=capability_token,
        )
        env = {
            "PI_CODING_AGENT_DIR": str(pi_dir),
            "OPENCODE_CONFIG": str(opencode_file),
            "XDG_STATE_HOME": str(opencode_state_dir),
        }
        dsh_home = str(dsh_info["dsh_home"]) if dsh_info else ""
        if dsh_home:
            env["DSH_HOME"] = dsh_home
        state = _load_state(config_dir)
        state["capability"] = {
            "profile_key": profile_key,
            "pi_config_dir": str(pi_dir),
            "opencode_config": str(opencode_file),
            "opencode_state_dir": str(opencode_state_dir),
            "dsh_home": dsh_home,
            "dsh_patch": str(dsh_info["dsh_patch"]) if dsh_info else "",
        }
        _save_state(config_dir, state, uid=identity.uid, gid=identity.gid)
    except Exception:
        remove_capability_tree(config_dir)
        cleanup_pi_shell(config_dir, uid=identity.uid, gid=identity.gid)
        cleanup_dsh_shell(config_dir, uid=identity.uid, gid=identity.gid)
        raise
    logger.info(
        "Kettu 能力平面注入完成 config_dir=%s profile=%s pi=%s opencode=%s dsh=%s",
        config_dir,
        profile_key,
        pi_dir,
        opencode_file,
        dsh_home or "skipped",
    )
    return env


def restore_kettu_injections(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """统一恢复能力平面与离线设置；两项都尝试后再抛出首个错误。"""
    first_error: Exception | None = None
    for label, action in (
        ("能力平面注入", restore_kettu_capability_injection),
        ("离线设置", restore_kettu_offline_settings),
    ):
        try:
            action(config_dir, uid=uid, gid=gid)
        except Exception as exc:
            logger.warning(
                "恢复 Kettu %s 失败 config_dir=%s", label, config_dir, exc_info=True
            )
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def _collect_public_keys(payload: Any, found: list[str]) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in _PUBLIC_KEY_FIELDS and isinstance(value, str) and value.strip():
                candidate = value.strip()
                if candidate not in found:
                    found.append(candidate)
            elif isinstance(value, (dict, list)):
                _collect_public_keys(value, found)
    elif isinstance(payload, list):
        for item in payload:
            _collect_public_keys(item, found)


def read_kettu_identity_public_key(config_dir: Path) -> dict[str, str] | None:
    """读取 Kettu 实例公钥（非敏感）与 SHA-256 指纹；不下发私钥/secret。"""
    config_dir = Path(config_dir)
    identity_path = config_dir / "remote" / "identity.json"
    payload = safe_files.read_managed_json(identity_path, label="Kettu 实例身份")
    if not payload:
        return None
    found: list[str] = []
    _collect_public_keys(payload, found)
    if not found:
        return None
    host_key = found[0]
    fingerprint = (
        base64.urlsafe_b64encode(hashlib.sha256(host_key.encode("utf-8")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    return {
        "hostKey": host_key,
        "hostKeyFingerprint": fingerprint,
    }


_BOOTSTRAP_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta name="referrer" content="no-referrer" />
    <title>Kettu</title>
    <style>
      html, body { height: 100%; margin: 0; background: #0b0d12; color: #e5e7eb;
        font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
      body { display: flex; align-items: center; justify-content: center; }
    </style>
  </head>
  <body>
    <p id="kettu-bootstrap-status">正在连接 Kettu 工作台…</p>
    <script>
      (function () {
        var prefix = __PREFIX_JSON__;
        var hostKey = __HOST_KEY_JSON__;
        var statusNode = document.getElementById("kettu-bootstrap-status");
        function showError(message) {
          if (statusNode) statusNode.textContent = message;
        }
        function readPairedHostKey() {
          return new Promise(function (resolve) {
            try {
              if (!window.indexedDB) { resolve(""); return; }
              var request = indexedDB.open("kettu");
              request.onerror = function () { resolve(""); };
              request.onupgradeneeded = function () {
                try { request.transaction.abort(); } catch (error) {}
                resolve("");
              };
              request.onsuccess = function () {
                var db = request.result;
                try {
                  if (!db.objectStoreNames.contains("device")) { db.close(); resolve(""); return; }
                  var tx = db.transaction("device", "readonly");
                  var get = tx.objectStore("device").get("this");
                  get.onsuccess = function () {
                    var value = get.result;
                    db.close();
                    var key = value && value.host && typeof value.host.hostKey === "string"
                      ? value.host.hostKey : "";
                    resolve(key);
                  };
                  get.onerror = function () { db.close(); resolve(""); };
                } catch (error) {
                  try { db.close(); } catch (ignored) {}
                  resolve("");
                }
              };
            } catch (error) {
              resolve("");
            }
          });
        }
        (async function () {
          try {
            var pairedKey = await readPairedHostKey();
            if (hostKey && pairedKey && pairedKey === hostKey) {
              location.replace("/");
              return;
            }
            var response = await fetch(prefix + "/_ab/pair", {
              method: "POST",
              credentials: "same-origin",
              cache: "no-store",
              headers: { "Accept": "application/json" },
            });
            if (!response.ok) {
              var detail = "";
              try { detail = (await response.json()).detail || ""; } catch (error) {}
              showError(detail || "Kettu 配对失败，请稍后重试。");
              return;
            }
            var data = await response.json();
            var payload = data && typeof data.payload === "string" ? data.payload : "";
            if (!payload) {
              showError("Kettu 配对数据无效，请关闭页面后重新进入。");
              return;
            }
            location.replace("/pair#" + payload);
          } catch (error) {
            showError("无法连接 Kettu 工作台，请关闭页面后重新进入。");
          }
        })();
      })();
    </script>
  </body>
</html>
"""


def build_kettu_bootstrap_html(*, host_key: str, prefix: str) -> str:
    """根导航引导页：已配对直接复连，否则请求一次性配对 payload 并跳转 /pair。"""
    import json

    normalized_prefix = "/" + str(prefix or "").strip("/")
    if normalized_prefix == "/":
        raise ValidationError("Kettu 代理前缀不能为空")
    host_json = json.dumps(str(host_key or ""), ensure_ascii=False).replace("</", "<\\/")
    return (
        _BOOTSTRAP_TEMPLATE.replace("__PREFIX_JSON__", json.dumps(normalized_prefix))
        .replace("__HOST_KEY_JSON__", host_json)
    )
