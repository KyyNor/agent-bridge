"""Kettu 工作台的离线设置、能力平面注入与恢复。

Kettu v0.2.4 的 ``remote.direct.web`` 默认关闭且没有环境变量可开启，启动前必须
在 ``<KETTU_DAEMON_DATA>/settings.json`` 预置离线与回环直连配置。本模块：

- 经 :mod:`agent_bridge.agent_workspace.kettu_paths` 的目录 fd + ``O_NOFOLLOW``
  安全读写 ``settings.json``（保留用户已有键）和 0600 托管状态；已有文件损坏或
  不可读时明确失败，绝不当作空配置覆盖；
- 用独立 0600 状态文件记录被托管键的原值，恢复时只回写仍等于托管值的键，保留
  用户运行期间的显式修改；恢复失败保留 marker 等待下次重试；
- 选择能力平面时，把 MetaMCP 端点与 capability 注入 Kettu 派生 Agent 的隔离
  配置（Pi ``mcp.json``、OpenCode ``opencode.json``、DSH ``cordis.patch.yml``），
  token 只经进程环境 ``AGENT_BRIDGE_KETTU_CAPABILITY`` 传递（DSH 协议限制需
  直写 0600 patch），不写入 Kettu 普通设置；
- 读取真实 Kettu v0.2.4 ``remote/identity.json``（X25519 32 字节私钥），在服务端
  派生原始公钥的规范 Base64 供引导页比对；绝不向浏览器泄漏私钥。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from agent_bridge.agent_workspace import kettu_paths
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.agent_workspace.orca_harness import (
    cleanup_dsh_shell,
    cleanup_pi_shell,
    prepare_dsh_files,
    prepare_opencode_files,
    prepare_pi_files,
)
from agent_bridge.agent_workspace.orca_profile_store import (
    capability_dir,
    ensure_safe_managed_dir,
    remove_capability_tree,
)
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

__all__ = [
    "KETTU_CAPABILITY_ENV",
    "KETTU_OFFLINE_SETTINGS",
    "apply_kettu_capability_injection",
    "apply_kettu_offline_settings",
    "build_kettu_bootstrap_html",
    "derive_kettu_public_key",
    "read_kettu_identity_public_key",
    "restore_kettu_capability_injection",
    "restore_kettu_injections",
    "restore_kettu_offline_settings",
]

KETTU_CAPABILITY_ENV = "AGENT_BRIDGE_KETTU_CAPABILITY"
KETTU_SETTINGS_FILENAME = "settings.json"
_SETTINGS_REL = (KETTU_SETTINGS_FILENAME,)
_STATE_REL = (".agent-bridge", "kettu-managed-state.json")
_IDENTITY_REL = ("remote", "identity.json")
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
        "ownRelays": [],
        "discoverable": False,
        "webRemoteAdmin": False,
    },
}


def _resolve_owner(config_dir: Path, uid: int | None, gid: int | None) -> tuple[int, int]:
    if uid is not None and gid is not None:
        return uid, gid
    try:
        info = os.lstat(config_dir)
    except OSError:
        return (
            os.geteuid() if uid is None else uid,
            os.getegid() if gid is None else gid,
        )
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValidationError(f"Kettu 数据目录不是真实目录：{config_dir}")
    return (
        int(info.st_uid) if uid is None else uid,
        int(info.st_gid) if gid is None else gid,
    )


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


def _load_state(config_dir: Path, *, uid: int | None = None) -> dict[str, Any]:
    """读取托管状态；文件不存在返回空，损坏/不可读明确报错保留 marker。"""
    config_dir = Path(config_dir)
    owner = uid if uid is not None else _resolve_owner(config_dir, None, None)[0]
    if not config_dir.exists():
        return {}
    payload = kettu_paths.read_json_file(config_dir, _STATE_REL, uid=owner, label="Kettu 托管状态")
    if payload is None:
        return {}
    if type(payload.get("version")) is not int or payload["version"] != _STATE_VERSION:
        raise ValidationError("Kettu 托管状态版本不兼容或损坏")
    return payload


def _save_state(config_dir: Path, state: dict[str, Any], *, uid: int, gid: int) -> None:
    remaining = {key: value for key, value in state.items() if key != "version"}
    if not remaining:
        kettu_paths.remove_relative_file(config_dir, _STATE_REL, uid=uid, label="Kettu 托管状态")
        return
    payload = {"version": _STATE_VERSION, **remaining}
    kettu_paths.write_json_file(
        config_dir,
        _STATE_REL,
        payload,
        uid=uid,
        gid=gid,
        label="Kettu 托管状态",
        create_parents=True,
    )


def _assert_safe_config_dir(config_dir: Path, *, uid: int | None) -> None:
    """逐段拒绝软链验证配置目录本身（只读打开，不创建/不改权限）。"""
    try:
        with kettu_paths.open_managed_dir(config_dir, uid=uid, label="Kettu 配置"):
            return
    except FileNotFoundError as exc:
        raise ValidationError(f"Kettu 数据目录不存在：{config_dir}") from exc


def _read_settings(config_dir: Path, *, uid: int) -> dict[str, Any] | None:
    return kettu_paths.read_json_file(config_dir, _SETTINGS_REL, uid=uid, label="Kettu 设置")


def _write_settings(config_dir: Path, settings: dict[str, Any], *, uid: int, gid: int) -> None:
    kettu_paths.write_json_file(
        config_dir,
        _SETTINGS_REL,
        settings,
        uid=uid,
        gid=gid,
        label="Kettu 设置",
        create_parents=False,
    )


def restore_kettu_offline_settings(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> bool:
    """恢复仍等于托管注入值的离线设置键；读取/写回失败保留 marker 并抛出。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return False
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    _assert_safe_config_dir(config_dir, uid=resolved_uid)
    state = _load_state(config_dir, uid=resolved_uid)
    if "offline" not in state:
        return False
    offline = state.get("offline")
    if not isinstance(offline, dict):
        raise ValidationError("Kettu 离线设置托管状态字段损坏")
    injected = offline.get("injected")
    previous = offline.get("previous")
    if not isinstance(injected, dict) or not isinstance(previous, dict):
        raise ValidationError("Kettu 离线设置托管状态字段缺失")
    managed_keys = {_path_key(path) for path in _flatten_leaves(KETTU_OFFLINE_SETTINGS)}
    if (
        not injected
        or not injected.keys() <= managed_keys
        or injected.keys() != previous.keys()
        or any(
            not isinstance(entry, dict)
            or type(entry.get("present")) is not bool
            or (entry["present"] and "value" not in entry)
            for entry in previous.values()
        )
    ):
        raise ValidationError("Kettu 离线设置托管原值损坏")
    # 读取失败（含损坏 JSON）必须保留完整 marker 并抛出，禁止当作空配置完成恢复。
    current = _read_settings(config_dir, uid=resolved_uid)
    if current is None:
        current = {}
    restored = copy.deepcopy(current)
    changed = False
    for key, value in injected.items():
        path = _path_from_key(key)
        if not path:
            continue
        current_value = _get_path(current, path, _MISSING)
        if type(current_value) is not type(value) or current_value != value:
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
        for parent_key, existed in sorted(parents.items(), key=lambda item: -len(item[0].split("."))):
            if existed:
                continue
            parent_path = _path_from_key(parent_key)
            if _get_path(restored, parent_path, _MISSING) == {}:
                _delete_path(restored, parent_path)
    if changed and restored != current:
        try:
            _write_settings(config_dir, restored, uid=resolved_uid, gid=resolved_gid)
        except Exception:
            logger.error(
                "Kettu 离线设置写回失败，保留恢复 marker 等待重试 config_dir=%s",
                config_dir,
                exc_info=True,
            )
            raise
    state.pop("offline", None)
    _save_state(config_dir, state, uid=resolved_uid, gid=resolved_gid)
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
    _assert_safe_config_dir(config_dir, uid=identity.uid)
    restore_kettu_offline_settings(config_dir, uid=identity.uid, gid=identity.gid)
    # 已有 settings.json 损坏或不可读时 _read_settings 直接抛错，禁止以空字典覆盖。
    original = _read_settings(config_dir, uid=identity.uid)
    if original is None:
        original = {}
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
                if existed is not _MISSING and not isinstance(existed, dict):
                    raise ValidationError(f"Kettu 设置 {parent_key} 必须是对象")
                parents[parent_key] = isinstance(existed, dict)
        _set_path(merged, path, value)
    state = _load_state(config_dir, uid=identity.uid)
    state["offline"] = {
        "injected": injected,
        "previous": previous,
        "parents": parents,
    }
    _save_state(config_dir, state, uid=identity.uid, gid=identity.gid)
    try:
        _write_settings(config_dir, merged, uid=identity.uid, gid=identity.gid)
    except Exception:
        state.pop("offline", None)
        try:
            _save_state(config_dir, state, uid=identity.uid, gid=identity.gid)
        except Exception:
            logger.warning("Kettu 托管状态回滚失败 config_dir=%s", config_dir, exc_info=True)
        raise
    logger.info("Kettu 离线设置已写入 config_dir=%s keys=%d", config_dir, len(injected))
    return {"settings_path": str(config_dir / KETTU_SETTINGS_FILENAME), "keys": sorted(injected)}


def restore_kettu_capability_injection(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """移除托管能力平面文件与 shell 注入条目；保留 shell 空壳。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    _assert_safe_config_dir(config_dir, uid=resolved_uid)
    state = _load_state(config_dir, uid=resolved_uid)
    capability_state = state.get("capability")
    if capability_state is not None and not isinstance(capability_state, dict):
        raise ValidationError("Kettu 能力平面托管状态字段损坏")
    if capability_dir(config_dir).exists() or capability_dir(config_dir).is_symlink():
        remove_capability_tree(config_dir)
    cleanup_pi_shell(config_dir, uid=resolved_uid, gid=resolved_gid)
    cleanup_dsh_shell(config_dir, uid=resolved_uid, gid=resolved_gid)
    if capability_state is not None:
        state.pop("capability", None)
        _save_state(config_dir, state, uid=resolved_uid, gid=resolved_gid)


def apply_kettu_capability_injection(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
    profile_key: str,
    mcp_url: str,
    capability_token: str,
) -> dict[str, str]:
    """把能力平面写入 Kettu 派生 Pi/OpenCode/DSH 的隔离配置，返回追加环境变量。"""
    config_dir = Path(config_dir)
    profile_key = str(profile_key or "").strip()
    if not profile_key or not capability_token:
        raise ValidationError("Kettu 能力平面注入缺少 profile_key 或 capability")
    if not mcp_url:
        raise ValidationError("Kettu 能力平面注入缺少 MCP 地址")
    _assert_safe_config_dir(config_dir, uid=identity.uid)
    restore_kettu_capability_injection(config_dir, uid=identity.uid, gid=identity.gid)
    capability_dir_path = capability_dir(config_dir)
    ensure_safe_managed_dir(config_dir, capability_dir_path, uid=identity.uid, gid=identity.gid, mode=0o700)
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
        state = _load_state(config_dir, uid=identity.uid)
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
    """统一恢复能力平面与离线设置；部分失败保留对应 marker 并抛出首个错误。"""
    first_error: Exception | None = None
    for label, action in (
        ("能力平面注入", restore_kettu_capability_injection),
        ("离线设置", restore_kettu_offline_settings),
    ):
        try:
            action(config_dir, uid=uid, gid=gid)
        except Exception as exc:
            logger.warning("恢复 Kettu %s 失败 config_dir=%s", label, config_dir, exc_info=True)
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def derive_kettu_public_key(private_key_text: str) -> str | None:
    """把 Kettu identity.json 的 32 字节 X25519 私钥（Base64）派生为公钥 Base64。"""
    if not isinstance(private_key_text, str) or not private_key_text.strip():
        return None
    try:
        raw = base64.b64decode(private_key_text.strip(), validate=True)
    except Exception:
        return None
    if len(raw) != 32:
        return None
    try:
        private_key = X25519PrivateKey.from_private_bytes(raw)
        public_bytes = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    except Exception:
        return None
    if len(public_bytes) != 32:
        return None
    return base64.b64encode(public_bytes).decode("ascii")


def read_kettu_identity_public_key(config_dir: Path) -> dict[str, str] | None:
    """读取真实 Kettu identity.json 并在服务端派生 X25519 公钥；失败视为需重新配对。"""
    config_dir = Path(config_dir)
    try:
        owner = _resolve_owner(config_dir, None, None)[0]
        payload = kettu_paths.read_json_file(config_dir, _IDENTITY_REL, uid=owner, label="Kettu 实例身份")
    except ValidationError as exc:
        logger.warning("Kettu 实例身份读取失败，按需重新配对处理 config_dir=%s 原因=%s", config_dir, exc)
        return None
    if payload is None:
        return None
    version = payload.get("version")
    if (
        type(version) is not int
        or version != 1
        or payload.get("encrypted") is not False
        or payload.get("plainText") is not True
    ):
        logger.warning(
            "Kettu identity.json 格式不受支持（加密或字段不符），按需重新配对处理 config_dir=%s",
            config_dir,
        )
        return None
    public_key_b64 = derive_kettu_public_key(payload.get("privateKey"))
    if not public_key_b64:
        logger.warning("Kettu identity.json 私钥无法解析为 32 字节 X25519，视为需重新配对 config_dir=%s", config_dir)
        return None
    fingerprint = (
        base64.urlsafe_b64encode(hashlib.sha256(base64.b64decode(public_key_b64)).digest()).decode("ascii").rstrip("=")
    )
    return {
        "hostKey": public_key_b64,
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
        function bytesToBase64(value) {
          if (!(value instanceof Uint8Array) || value.length !== 32) return "";
          var bytes = value;
          var binary = "";
          for (var index = 0; index < bytes.length; index += 1) {
            binary += String.fromCharCode(bytes[index]);
          }
          return btoa(binary);
        }
        function keyToBase64(value) {
          if (!value || typeof value !== "object") return "";
          return bytesToBase64(value);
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
                    var host = value && value.host;
                    var key = host && host.hostKey;
                    // 32 字节 Uint8Array 才是可用的已配对 hostKey；加密封装对象降级为重新配对。
                    resolve(keyToBase64(key));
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
    """根导航引导页：32 字节 Uint8Array 公钥比对匹配后复连，否则请求配对 payload。"""
    normalized_prefix = "/" + str(prefix or "").strip("/")
    if normalized_prefix == "/":
        raise ValidationError("Kettu 代理前缀不能为空")
    host_json = json.dumps(str(host_key or ""), ensure_ascii=False).replace("</", "<\\/")
    return _BOOTSTRAP_TEMPLATE.replace("__PREFIX_JSON__", json.dumps(normalized_prefix)).replace(
        "__HOST_KEY_JSON__", host_json
    )
