"""Kettu 的 Pi / DSH 持久镜像和 OpenCode 临时配置。只复用 Orca 的纯格式转换。"""
from __future__ import annotations

import os
from pathlib import Path
import stat

from agent_bridge.agent_workspace import kettu_paths as files
from agent_bridge.agent_workspace import orca_harness as formats
from agent_bridge.core.domain import ValidationError

_ROOT = (".agent-bridge",)
_CAP = (*_ROOT, "capability")
_PI = (*_ROOT, "pi-agent", "mcp.json")
_DSH = (*_ROOT, "dsh-home", "cordis.patch.yml")
_OPENCODE = (*_CAP, "opencode", "opencode.json")


def _mirror(root, identity, relative, source, persistent):
    """仅在镜像目录内创建引用。特权读写不会沿这些引用访问用户数据。"""
    owner = dict(uid=identity.uid, gid=identity.gid)
    dest = files.ensure_dir_chain(root, relative[:-1], **owner)
    home = identity.home.joinpath(*source)
    with files.open_managed_dir(dest, uid=identity.uid) as target:
        try:
            with files.open_managed_dir(home, uid=identity.uid) as src:
                for name in os.listdir(src):
                    if name == relative[-1]:
                        continue
                    info = os.stat(name, dir_fd=src, follow_symlinks=False)
                    if info.st_uid != identity.uid or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        continue
                    try:
                        os.symlink(str(home / name), name, dir_fd=target)
                    except FileExistsError:
                        pass
        except FileNotFoundError:
            pass
        for name in persistent:
            try:
                os.stat(name, dir_fd=target, follow_symlinks=False)
            except FileNotFoundError:
                files.ensure_dir_chain(root, (*relative[:-1], name), **owner)
    return dest


def prepare(root: Path, identity, profile, url, token, env_name):
    uid = identity.uid
    owner = dict(uid=uid, gid=identity.gid)
    pi = _mirror(root, identity, _PI, (".pi", "agent"), formats._PI_PERSISTENT_DIRS)
    dsh = _mirror(root, identity, _DSH, (".dsh",), formats._DSH_PERSISTENT_DIRS)
    state = files.ensure_dir_chain(root, (*_OPENCODE[:-1], "state"), **owner)
    settings = files.read_json_file(root, _PI, uid=uid, label="Kettu Pi")
    if settings is None:
        settings = files.read_json_file(identity.home, (".pi", "agent", "mcp.json"), uid=uid, label="Pi 源配置") or {}
    servers = settings.setdefault("mcpServers", {})
    if not isinstance(servers, dict) or formats.PI_SERVER_KEY in servers:
        raise ValidationError("Kettu Pi MCP 配置不兼容或已存在同名服务")
    servers[formats.PI_SERVER_KEY] = {
        "url": url, "timeout": formats.MCP_TIMEOUT_SECONDS, "exposure": "direct",
        "headers": {formats.PROFILE_HEADER: profile, formats.CAPABILITY_HEADER: "${" + env_name + "}"},
    }
    files.write_json_file(root, _PI, settings, **owner, label="Kettu Pi")
    server = {
        "url": url, "type": "remote", "enabled": True,
        "headers": {formats.PROFILE_HEADER: profile, formats.CAPABILITY_HEADER: "{env:" + env_name + "}"},
    }
    files.write_json_file(root, _OPENCODE, {"mcp": {"agent-bridge": server}}, **owner, label="Kettu OpenCode")
    base = files.read_text_file(root, _DSH, uid=uid, label="Kettu DSH")
    if base is None:
        base = files.read_text_file(identity.home, (".dsh", "cordis.patch.yml"), uid=uid, label="DSH 源配置") or ""
    overlay = formats._build_dsh_overlay(profile_key=profile, mcp_url=url, capability_token=token)
    merged = formats._apply_managed_block(
        base, [formats._DSH_PATCH_START, *overlay.splitlines(), formats._DSH_PATCH_END]
    )
    env = {"PI_CODING_AGENT_DIR": str(pi), "OPENCODE_CONFIG": str(root.joinpath(*_OPENCODE)),
           "XDG_STATE_HOME": str(state)}
    if merged is not None:
        files.write_text_file(root, _DSH, merged, **owner, label="Kettu DSH")
        env["DSH_HOME"] = str(dsh)
    return env


def cleanup(root: Path, *, uid: int, gid: int, env_name: str):
    """固定目标路径，不信任 marker 提供的文件名。失败时由上层保留 marker。"""
    owner = dict(uid=uid, gid=gid)
    patch = files.read_text_file(root, _DSH, uid=uid, label="Kettu DSH")
    if patch is not None:
        cleaned, changed = formats.remove_managed_dsh_block(patch)
        if formats._DSH_PATCH_START in cleaned or formats._DSH_PATCH_END in cleaned:
            raise ValidationError("Kettu DSH 托管块不完整")
        if changed:
            files.write_text_file(root, _DSH, cleaned, **owner, label="Kettu DSH")
    settings = files.read_json_file(root, _PI, uid=uid, label="Kettu Pi")
    if settings is not None:
        servers = settings.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValidationError("Kettu Pi MCP 配置损坏")
        server = servers.get(formats.PI_SERVER_KEY)
        if isinstance(server, dict):
            headers = server.get("headers")
            if isinstance(headers, dict) and headers.get(formats.CAPABILITY_HEADER) == "${" + env_name + "}":
                del servers[formats.PI_SERVER_KEY]
                files.write_json_file(root, _PI, settings, **owner, label="Kettu Pi")
    files.remove_tree(root, _CAP, uid=uid)
