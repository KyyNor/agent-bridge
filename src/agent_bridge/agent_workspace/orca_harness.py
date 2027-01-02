"""Orca 三款 harness（Pi / OpenCode / DSH）的隔离配置生成器。

Agent Bridge 以 root 身份准备这些文件，而 Orca 的用户设置与 ``$HOME`` 下的
源配置对目标 Linux 用户可写，因此本模块严格遵守两条边界：

- 来自用户配置/用户目录的源路径（``PI_CODING_AGENT_DIR``、``OPENCODE_CONFIG``、
  DSH 源 ``DSH_HOME`` 等）必须逐段无软链、位于 ``identity.home`` 之内且归属
  ``identity.uid``；只读取与建立指向它的软链，绝不对源目录及其上级做任何
  root ``mkdir`` / ``chmod`` / ``chown``；
- 所有写入都落在 Agent Bridge 拥有的 ``<ORG_CONFIG_DIR>/.agent-bridge/`` 之内。

Pi 与 DSH 使用持久化的镜像目录（位于 capability 目录之外）：Orca 会把
``PI_CODING_AGENT_DIR`` / ``DSH_HOME`` 固化进 Native Chat 的会话记录，清空能力
平面时只移除注入条目而保留镜像空壳，避免旧 Chat 恢复时指向已删除目录。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

import yaml

from agent_bridge.agent_workspace import safe_files
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.agent_workspace.orca_profile_store import (
    assert_safe_managed_path,
    ensure_safe_managed_dir,
    managed_root,
    tighten_file_nofollow,
)
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

ORCA_CAPABILITY_ENV = "AGENT_BRIDGE_ORCA_CAPABILITY"
PROFILE_HEADER = "X-Agent-Bridge-MetaMCP-Profile"
CAPABILITY_HEADER = "X-Agent-Bridge-DSH-Capability"

PI_SERVER_KEY = "agent-bridge"
MCP_TIMEOUT_SECONDS = 300

_PI_SETTING_PATH = ("agentDefaultEnv", "pi", "PI_CODING_AGENT_DIR")
_OPENCODE_SETTING_PATH = ("agentDefaultEnv", "opencode", "OPENCODE_CONFIG")
_OPENCODE_STATE_SETTING_PATH = ("agentDefaultEnv", "opencode", "XDG_STATE_HOME")
_DSH_HOME_SETTING_PATH = ("agentDefaultEnv", "dsh", "DSH_HOME")

_PI_SHELL_DIR = "pi-agent"
_DSH_SHELL_DIR = "dsh-home"
_PI_PERSISTENT_DIRS = (
    "sessions",
    "extensions",
    "skills",
    "prompts",
    "tools",
    "bin",
)
_DSH_PERSISTENT_DIRS = (
    "profiles",
    "sessions",
    "storages",
    "change-ledger",
    "task-board",
)
_MAX_USER_CONFIG_BYTES = 2 * 1024 * 1024

_DSH_PATCH_START = (
    "# >>> agent-bridge-managed-dsh-mcp (managed by Agent Bridge; do not edit) >>>"
)
_DSH_PATCH_END = "# <<< agent-bridge-managed-dsh-mcp <<<"

# -- 用户源路径边界校验 --

def resolve_user_source_path(
    identity: LinuxIdentity, raw_path: str, *, allow_missing: bool = False
) -> Path | None:
    """把用户配置里的源路径解析为安全的绝对路径；越界/软链/归属不符返回 None。"""
    text = str(raw_path or "").strip()
    if not text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        return None
    home = Path(os.path.normpath(str(identity.home)))
    if not home.is_absolute():
        return None
    try:
        home_info = home.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(home_info.st_mode)
        or not stat.S_ISDIR(home_info.st_mode)
        or home_info.st_uid != identity.uid
    ):
        return None
    normalized = Path(os.path.normpath(text))
    try:
        relative = normalized.relative_to(home)
    except ValueError:
        return None
    if not relative.parts:
        return None
    current = home
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return current if allow_missing else None
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        if info.st_uid != identity.uid:
            return None
    return current

def _read_user_text(
    identity: LinuxIdentity, path: Path, *, label: str
) -> str | None:
    validated = resolve_user_source_path(identity, str(path))
    if validated is None:
        logger.warning("拒绝读取越界/软链/归属不符的%s path=%s", label, path)
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("%s读取失败 path=%s 原因=%s", label, path, exc)
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != identity.uid:
            logger.warning("拒绝读取非普通或归属不符的%s path=%s", label, path)
            return None
        if info.st_size > _MAX_USER_CONFIG_BYTES:
            logger.warning("%s超过大小上限 path=%s size=%s", label, path, info.st_size)
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            return handle.read(_MAX_USER_CONFIG_BYTES + 1)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("%s读取失败 path=%s 原因=%s", label, path, exc)
        return None
    finally:
        if fd >= 0:
            os.close(fd)

def _read_user_json_object(
    identity: LinuxIdentity, path: Path, *, label: str
) -> dict[str, Any] | None:
    text = _read_user_text(identity, path, label=label)
    if text is None:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        logger.warning("%s不是合法 JSON，跳过合并 path=%s", label, path)
        return None
    if not isinstance(parsed, dict):
        logger.warning("%s不是 JSON 对象，跳过合并 path=%s", label, path)
        return None
    return parsed

# -- JSONC 解析（OpenCode 支持注释与尾逗号） --

def strip_jsonc(text: str) -> str:
    """移除 JSONC 的注释与尾逗号，保留字符串字面量内容。"""
    source = text.lstrip("\ufeff")
    without_comments: list[str] = []
    index = 0
    length = len(source)
    in_string = False
    escaped = False
    while index < length:
        char = source[index]
        if in_string:
            without_comments.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            without_comments.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < length:
            nxt = source[index + 1]
            if nxt == "/":
                index += 2
                while index < length and source[index] not in "\r\n":
                    index += 1
                continue
            if nxt == "*":
                index += 2
                closed = False
                while index + 1 < length:
                    if source[index] == "*" and source[index + 1] == "/":
                        index += 2
                        closed = True
                        break
                    index += 1
                if not closed:
                    raise ValueError("块注释未闭合")
                continue
        without_comments.append(char)
        index += 1
    if in_string:
        raise ValueError("字符串未闭合")

    cleaned = "".join(without_comments)
    output: list[str] = []
    index = 0
    length = len(cleaned)
    in_string = False
    escaped = False
    while index < length:
        char = cleaned[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < length and cleaned[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < length and cleaned[lookahead] in "}]":
                index += 1
                continue
        output.append(char)
        index += 1
    return "".join(output)

def parse_jsonc_object(text: str, *, path: Path, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(strip_jsonc(text))
    except ValueError as exc:
        raise ValidationError(f"{label}不是合法的 JSON/JSONC：{path}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError(f"{label}必须是 JSON 对象：{path}")
    return parsed

# -- Pi --

def pi_shell_dir(config_dir: Path) -> Path:
    return managed_root(config_dir) / _PI_SHELL_DIR

def dsh_shell_dir(config_dir: Path) -> Path:
    return managed_root(config_dir) / _DSH_SHELL_DIR

def _symlink_existing_entries(
    source: Path,
    target: Path,
    *,
    skip: set[str],
    label: str,
) -> None:
    try:
        entries = sorted(source.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        logger.warning("%s源目录读取失败 path=%s 原因=%s", label, source, exc)
        return
    for entry in entries:
        if entry.name in skip:
            continue
        destination = target / entry.name
        if destination.exists() or destination.is_symlink():
            continue
        try:
            os.symlink(str(entry), str(destination))
        except OSError:
            logger.warning(
                "%s配置镜像失败 source=%s target=%s",
                label,
                entry,
                destination,
                exc_info=True,
            )

def _ensure_persistent_dirs(
    config_dir: Path,
    shell: Path,
    names: tuple[str, ...],
    *,
    identity: LinuxIdentity,
    label: str,
) -> None:
    for name in names:
        destination = shell / name
        if destination.exists() or destination.is_symlink():
            continue
        try:
            ensure_safe_managed_dir(
                config_dir, destination, uid=identity.uid, gid=identity.gid, mode=0o700
            )
        except OSError:
            logger.warning("%s持久目录创建失败 path=%s", label, destination, exc_info=True)

def _prepare_pi_source(
    identity: LinuxIdentity, source_setting: str
) -> Path | None:
    raw_source = source_setting.strip() or str(identity.home / ".pi" / "agent")
    maybe = resolve_user_source_path(identity, raw_source, allow_missing=True)
    if maybe is None:
        logger.warning(
            "Orca Pi 源配置路径不在用户 home 内、含软链或归属不符，跳过镜像 path=%s",
            raw_source,
        )
        return None
    try:
        info = maybe.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        logger.warning("Orca Pi 源配置路径不是目录，跳过镜像 path=%s", maybe)
        return None
    return maybe

def prepare_pi_files(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
    source_setting: str,
    profile_key: str,
    mcp_url: str,
    capability_env: str = ORCA_CAPABILITY_ENV,
) -> Path:
    shell = pi_shell_dir(config_dir)
    ensure_safe_managed_dir(
        config_dir, shell, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    source = _prepare_pi_source(identity, source_setting)
    if source is not None:
        _symlink_existing_entries(source, shell, skip={"mcp.json"}, label="Orca Pi ")
    _ensure_persistent_dirs(
        config_dir,
        shell,
        _PI_PERSISTENT_DIRS,
        identity=identity,
        label="Orca Pi ",
    )
    target = shell / "mcp.json"
    if target.is_symlink():
        raise ValidationError(f"Orca Pi 托管 mcp.json 不能是软链：{target}")

    base: dict[str, Any] = {}
    source_mcp = source / "mcp.json" if source is not None else None
    if source_mcp is not None and (source_mcp.exists() or source_mcp.is_symlink()):
        parsed = _read_user_json_object(
            identity, source_mcp, label="Orca Pi mcp 配置"
        )
        if parsed is not None:
            base = parsed
        elif target.exists():
            base = safe_files.read_managed_json(target, label="Orca Pi mcp 配置")
    elif target.exists():
        base = safe_files.read_managed_json(target, label="Orca Pi mcp 配置")

    servers_value = base.get("mcpServers")
    servers = dict(servers_value) if isinstance(servers_value, dict) else {}
    servers.pop(PI_SERVER_KEY, None)
    servers[PI_SERVER_KEY] = {
        "url": mcp_url,
        "headers": {
            PROFILE_HEADER: profile_key,
            CAPABILITY_HEADER: "${" + capability_env + "}",
        },
        "timeout": MCP_TIMEOUT_SECONDS,
        "exposure": "direct",
    }
    payload = dict(base)
    payload["mcpServers"] = servers
    safe_files.write_managed_json_atomic(
        target,
        payload,
        uid=identity.uid,
        gid=identity.gid,
        label="Orca Pi mcp 配置",
    )
    if target.is_symlink():
        raise ValidationError(f"Orca Pi 托管 mcp.json 不能是软链：{target}")
    tighten_file_nofollow(target, identity.uid, identity.gid)
    return shell

def cleanup_pi_shell(config_dir: Path, *, uid: int, gid: int) -> None:
    """清空能力平面时保留 Pi 镜像空壳，仅移除 mcp.json 中的 agent-bridge 条目。"""
    shell = pi_shell_dir(config_dir)
    try:
        assert_safe_managed_path(config_dir, shell)
    except ValidationError:
        logger.warning("拒绝清理越界/软链的 Orca Pi 托管目录 path=%s", shell)
        return
    if shell.is_symlink() or not shell.is_dir():
        return
    target = shell / "mcp.json"
    if target.is_symlink():
        logger.warning("拒绝清理软链形式的 Orca Pi 托管 mcp.json path=%s", target)
        return
    if not target.exists():
        return
    payload = safe_files.read_managed_json(target, label="Orca Pi mcp 配置")
    servers = payload.get("mcpServers")
    if not isinstance(servers, dict) or PI_SERVER_KEY not in servers:
        return
    updated = copy.deepcopy(payload)
    updated_servers = dict(servers)
    updated_servers.pop(PI_SERVER_KEY, None)
    updated["mcpServers"] = updated_servers
    safe_files.write_managed_json_atomic(
        target,
        updated,
        uid=uid,
        gid=gid,
        label="Orca Pi mcp 配置",
    )
    tighten_file_nofollow(target, uid, gid)

# -- OpenCode --

def prepare_opencode_files(
    *,
    config_dir: Path,
    capability_dir: Path,
    identity: LinuxIdentity,
    source_config: str,
    profile_key: str,
    mcp_url: str,
    capability_env: str = ORCA_CAPABILITY_ENV,
) -> tuple[Path, Path]:
    target_dir = capability_dir / "opencode"
    ensure_safe_managed_dir(
        config_dir, target_dir, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    state_dir = target_dir / "state"
    ensure_safe_managed_dir(
        config_dir, state_dir, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    base: dict[str, Any] = {}
    raw_source = source_config.strip()
    if raw_source:
        maybe = resolve_user_source_path(identity, raw_source, allow_missing=True)
        if maybe is None:
            logger.warning(
                "Orca OpenCode 源配置路径不在用户 home 内、含软链或归属不符，"
                "已跳过合并 path=%s",
                raw_source,
            )
        elif maybe.exists() or maybe.is_symlink():
            safe_source = resolve_user_source_path(identity, raw_source)
            if safe_source is None:
                logger.warning(
                    "Orca OpenCode 源配置路径含软链或归属不符，已跳过合并 path=%s",
                    raw_source,
                )
            else:
                text = _read_user_text(
                    identity, safe_source, label="Orca OpenCode 配置"
                )
                if text is not None:
                    base = parse_jsonc_object(
                        text, path=safe_source, label="Orca OpenCode 配置"
                    )

    payload = copy.deepcopy(base)
    mcp = payload.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
    nested = mcp.get("servers")
    servers = nested if isinstance(nested, dict) else mcp
    servers["agent-bridge"] = {
        "type": "remote",
        "url": mcp_url,
        "headers": {
            PROFILE_HEADER: profile_key,
            CAPABILITY_HEADER: "{env:" + capability_env + "}",
        },
        "enabled": True,
    }
    payload["mcp"] = mcp
    target = target_dir / "opencode.json"
    if target.is_symlink():
        raise ValidationError(f"Orca OpenCode 托管配置不能是软链：{target}")
    safe_files.write_managed_json_atomic(
        target,
        payload,
        uid=identity.uid,
        gid=identity.gid,
        label="Orca OpenCode 配置",
    )
    tighten_file_nofollow(target, identity.uid, identity.gid)
    return target, state_dir

# -- DSH（隔离 DSH_HOME + cordis.patch.yml，同时覆盖 TUI 与 Native Chat / ACP） --

def _split_lines(text: str) -> list[str]:
    return text.split("\n")

def _find_managed_region(lines: list[str]) -> tuple[int, int] | None:
    start = -1
    for index, line in enumerate(lines):
        trimmed = line.strip()
        if trimmed == _DSH_PATCH_START:
            start = index
        elif trimmed == _DSH_PATCH_END and start != -1:
            return start, index
    return None

def _without_trailing_comment(line: str) -> str:
    hash_index = line.find("#")
    return (line if hash_index == -1 else line[:hash_index]).strip()

def _document_body(lines: list[str]) -> list[str]:
    return [
        line
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    ]

def _is_empty_flow_document(lines: list[str]) -> bool:
    body = _document_body(lines)
    return len(body) == 1 and _without_trailing_comment(body[0]) == "[]"

def _is_unappendable(lines: list[str]) -> bool:
    body = _document_body(lines)
    return (
        bool(body)
        and body[0].lstrip().startswith("[")
        and not _is_empty_flow_document(lines)
    )

def _join_preserving_newline(lines: list[str]) -> str:
    text = "\n".join(lines)
    if not text:
        return text
    return text if text.endswith("\n") else text + "\n"

def _apply_managed_block(text: str, block_lines: list[str]) -> str | None:
    lines = _split_lines(text)
    region = _find_managed_region(lines)
    if region is not None:
        start, end = region
        return _join_preserving_newline(
            lines[:start] + block_lines + lines[end + 1 :]
        )
    if _is_unappendable(lines):
        return None
    kept = lines
    if _is_empty_flow_document(lines):
        striped: list[str] = []
        for line in lines:
            if _without_trailing_comment(line) == "[]":
                index = line.find("[]")
                striped.append(line[:index] + line[index + 2 :])
            else:
                striped.append(line)
        kept = striped
    trimmed = list(kept)
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()
    return _join_preserving_newline(trimmed + block_lines)

def remove_managed_dsh_block(text: str) -> tuple[str, bool]:
    lines = _split_lines(text)
    region = _find_managed_region(lines)
    if region is None:
        return text, False
    start, end = region
    kept = lines[:start] + lines[end + 1 :]
    while kept and not kept[-1].strip():
        kept.pop()
    if not _document_body(kept):
        # 注释-only 或空文件不是合法 patch 列表；补回空序列。
        kept.append("[]")
    return _join_preserving_newline(kept), True

def _build_dsh_overlay(
    *, profile_key: str, mcp_url: str, capability_token: str
) -> str:
    overlay = [
        {
            "insert": [
                {
                    "id": "agent-bridge-mcp",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "transport": "streamable-http",
                        "serverName": "agent-bridge",
                        "url": mcp_url,
                        "headers": {
                            PROFILE_HEADER: profile_key,
                            CAPABILITY_HEADER: capability_token,
                        },
                        "toolCallTimeoutMs": MCP_TIMEOUT_SECONDS * 1000,
                        "failOnStartupError": False,
                    },
                }
            ]
        }
    ]
    return yaml.safe_dump(overlay, allow_unicode=True, sort_keys=False)

def _prepare_dsh_source(
    identity: LinuxIdentity, source_setting: str
) -> Path | None:
    raw_source = source_setting.strip() or str(identity.home / ".dsh")
    maybe = resolve_user_source_path(identity, raw_source, allow_missing=True)
    if maybe is None:
        logger.warning(
            "Orca DSH 源目录不在用户 home 内、含软链或归属不符，跳过镜像 path=%s",
            raw_source,
        )
        return None
    try:
        info = maybe.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        logger.warning("Orca DSH 源路径不是目录，跳过镜像 path=%s", maybe)
        return None
    return maybe

def prepare_dsh_files(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
    source_home_setting: str,
    profile_key: str,
    mcp_url: str,
    capability_token: str,
) -> dict[str, str] | None:
    shell = dsh_shell_dir(config_dir)
    ensure_safe_managed_dir(
        config_dir, shell, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    source = _prepare_dsh_source(identity, source_home_setting)
    if source is not None:
        _symlink_existing_entries(
            source, shell, skip={"cordis.patch.yml"}, label="Orca DSH "
        )
    _ensure_persistent_dirs(
        config_dir,
        shell,
        _DSH_PERSISTENT_DIRS,
        identity=identity,
        label="Orca DSH ",
    )
    base_text = ""
    if source is not None:
        source_patch = source / "cordis.patch.yml"
        if source_patch.exists() or source_patch.is_symlink():
            safe_patch = resolve_user_source_path(identity, str(source_patch))
            if safe_patch is None:
                logger.warning(
                    "Orca DSH 源 cordis.patch.yml 是软链或越界，跳过复制 path=%s",
                    source_patch,
                )
            else:
                read_text = _read_user_text(
                    identity, safe_patch, label="Orca DSH home patch"
                )
                if read_text is not None:
                    base_text = read_text
    block_lines = (
        [_DSH_PATCH_START]
        + _build_dsh_overlay(
            profile_key=profile_key,
            mcp_url=mcp_url,
            capability_token=capability_token,
        ).splitlines()
        + [_DSH_PATCH_END]
    )
    merged = _apply_managed_block(base_text, block_lines)
    if merged is None:
        logger.warning(
            "Orca DSH 源 cordis.patch.yml 为非空 flow 风格，无法安全追加托管 MCP 行，"
            "跳过 DSH 能力平面注入 path=%s",
            source / "cordis.patch.yml",
        )
        return None
    target = shell / "cordis.patch.yml"
    assert_safe_managed_path(config_dir, target)
    if target.is_symlink():
        raise ValidationError(f"Orca DSH 托管 patch 不能是软链：{target}")
    if not safe_files.write_text_secure(
        target,
        merged,
        uid=identity.uid,
        gid=identity.gid,
        label="Orca DSH home patch",
    ):
        raise ValidationError(f"Orca DSH 托管 patch 写入失败：{target}")
    tighten_file_nofollow(target, identity.uid, identity.gid)
    return {"dsh_home": str(shell), "dsh_patch": str(target)}

def cleanup_dsh_shell(config_dir: Path, *, uid: int, gid: int) -> None:
    """清空能力平面时保留 DSH 镜像空壳，仅移除 cordis.patch.yml 的托管块。"""
    shell = dsh_shell_dir(config_dir)
    try:
        assert_safe_managed_path(config_dir, shell)
    except ValidationError:
        logger.warning("拒绝清理越界/软链的 Orca DSH 托管目录 path=%s", shell)
        return
    if shell.is_symlink() or not shell.is_dir():
        return
    target = shell / "cordis.patch.yml"
    if target.is_symlink():
        logger.warning("拒绝清理软链形式的 Orca DSH 托管 patch path=%s", target)
        return
    if not target.exists():
        return
    text = safe_files.read_text_secure(target, label="Orca DSH home patch")
    if text is None:
        return
    updated, changed = remove_managed_dsh_block(text)
    if not changed:
        return
    if safe_files.write_text_secure(
        target,
        updated,
        uid=uid,
        gid=gid,
        label="Orca DSH home patch",
    ):
        tighten_file_nofollow(target, uid, gid)

# 供 orca_injection 与测试使用：设置键与公开符号。
__all__ = [
    "CAPABILITY_HEADER",
    "MCP_TIMEOUT_SECONDS",
    "ORCA_CAPABILITY_ENV",
    "PI_SERVER_KEY",
    "PROFILE_HEADER",
    "_DSH_HOME_SETTING_PATH",
    "_OPENCODE_SETTING_PATH",
    "_OPENCODE_STATE_SETTING_PATH",
    "_PI_SETTING_PATH",
    "cleanup_dsh_shell",
    "cleanup_pi_shell",
    "dsh_shell_dir",
    "parse_jsonc_object",
    "pi_shell_dir",
    "prepare_dsh_files",
    "prepare_opencode_files",
    "prepare_pi_files",
    "remove_managed_dsh_block",
    "resolve_user_source_path",
    "strip_jsonc",
]
