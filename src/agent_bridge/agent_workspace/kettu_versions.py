"""Kettu 工作台的锁定版本、启动命令模板校验与日志脱敏。

Kettu 官方提供 ``kettu-daemon-linux-<arch>.tar.gz`` 单包离线发行物，内含
daemon、Web 客户端（``web/``）、``viewers/`` 与内置 Node 运行时，无需修改
上游任何 JS/HTML。Agent Bridge 锁定已验证的 ``v0.2.4``，通过可配置的启动
命令模板拉起 ``kettu run``，并以环境变量指定隔离的数据目录与回环端口。

命令模板默认 ``kettu run``，可选使用 ``{port}`` 占位符（Kettu 的监听端口主要
经 ``KETTU_DIRECT_PORT`` 环境变量传入，模板中出现 ``{port}`` 时同样会被替换）。
配对 URL（``https://kettu.sh/pair#<payload>``）与 ``/pair#<payload>`` 片段是
一次性设备凭据，日志、错误摘要与接口响应都不得回显原始 payload。
"""

from __future__ import annotations

import base64
import ipaddress
import os
import re
import stat
from pathlib import Path
import shlex
import string

from agent_bridge.core.domain import ValidationError

KETTU_VERSION = "0.2.4"
KETTU_DAEMON_LINUX_X64_SHA256 = "58e64ac7b3e5f2fa973596a7d14176d9a83f7bbee25d43beb4d3d7e792566bdd"
KETTU_DAEMON_LINUX_ARM64_SHA256 = "45b7f49422572d5b142824bcd7f7bec14ba2308c8202405112826c92164e3b3e"
DEFAULT_KETTU_COMMAND = "kettu run"
# 命令模板支持的占位符：端口可选（主要是环境变量传入）。
COMMAND_PLACEHOLDERS = ("port",)
_VALIDATION_PORT = 49050

MIN_KETTU_PAIR_PAYLOAD_LENGTH = 65
MAX_KETTU_PAIR_PAYLOAD_LENGTH = 8192
_PAIR_PAYLOAD_RE = re.compile(r"(?<!\S)https://kettu\.sh/pair#([A-Za-z0-9_-]+)(?=\s|$)")
_PAIR_FRAGMENT_RE = re.compile(r"(/pair#)[^\s\"'<>]+")
_PAIR_URL_RE = re.compile(r"https?://[^\s\"'<>]*kettu\.sh/pair#[^\s\"'<>]*")


def redact_kettu_secrets(text: str) -> str:
    """脱敏 Kettu 配对 URL、``/pair#`` 片段与可能的独立 payload 输出。"""
    value = str(text or "")
    value = _PAIR_URL_RE.sub("https://kettu.sh/pair#***", value)
    value = _PAIR_FRAGMENT_RE.sub(r"\1***", value)
    return value


def _valid_direct_host(raw: bytes) -> bool:
    if not raw or not raw.isascii():
        return False
    host = raw.decode("ascii")
    if ":" in host or re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return "%" not in host
    return len(host) <= 253 and all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
        for label in host.removesuffix(".").split(".")
    )


def _valid_v1_direct(data: bytes) -> bool:
    # version、hostKey 和 secret 后无记录数，逐条读取到末尾。
    if len(data) < 65 or data[0] != 1:
        return False
    offset = 65
    for _ in range(16):
        if offset == len(data):
            return True
        end = offset + 1 + data[offset]
        if end + 2 > len(data) or not _valid_direct_host(data[offset + 1:end]):
            return False
        if int.from_bytes(data[end:end + 2], "big") == 0:
            return False
        offset = end + 2
    return offset == len(data)


def validate_kettu_pair_payload(value: str) -> str | None:
    """校验一次性配对 payload：v1 direct 允许 0 到 16 个完整的地址记录。"""
    payload = str(value or "").strip()
    if not payload or not (MIN_KETTU_PAIR_PAYLOAD_LENGTH <= len(payload) <= MAX_KETTU_PAIR_PAYLOAD_LENGTH):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", payload):
        return None
    try:
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    except ValueError:
        return None
    if not _valid_v1_direct(decoded):
        return None
    if base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != payload:
        return None
    return payload


def extract_kettu_pair_payload(text: str) -> str | None:
    """从完整输出行中提取一次性配对 payload（base64url，v1 direct）。"""
    for match in _PAIR_PAYLOAD_RE.finditer(str(text or "")):
        payload = validate_kettu_pair_payload(match.group(1))
        if payload:
            return payload
    return None


def normalize_kettu_command(value: str) -> str:
    """校验并归一化 Kettu 启动命令模板；``{port}`` 为可选占位符。

    写路径与启动路径使用严格校验：拒绝换行、未闭合花括号/引号、未知或带格式
    说明的占位符。读取已存配置时由调用方保持宽松，避免历史脏值阻断全局配置
    读取或空闲回收。
    """
    command = str(value or "").strip() or DEFAULT_KETTU_COMMAND
    if "\n" in command or "\r" in command:
        raise ValidationError("Kettu 启动命令不能为空，且不能包含换行")
    try:
        parsed = list(string.Formatter().parse(command))
    except ValueError as exc:
        raise ValidationError(f"Kettu 启动命令模板花括号不匹配：{command!r}") from exc
    for _, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if field_name not in COMMAND_PLACEHOLDERS:
            raise ValidationError(f"Kettu 启动命令模板只支持 {{port}} 占位符，检测到：{field_name or '{}'}")
        if format_spec or conversion:
            raise ValidationError(f"Kettu 启动命令模板只能使用字面 {{port}} 占位符：{command!r}")
    try:
        rendered = command.format(port=_VALIDATION_PORT)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValidationError(f"Kettu 启动命令模板不合法：{command!r}（仅支持 {{port}} 占位符）") from exc
    try:
        parts = shlex.split(rendered)
    except ValueError as exc:
        raise ValidationError(f"Kettu 启动命令模板引号不匹配：{command!r}") from exc
    if not parts or not parts[0]:
        raise ValidationError(f"Kettu 启动命令模板不合法：{command!r}")
    return command


def render_kettu_command(template: str, port: int) -> list[str]:
    """把命令模板渲染为 argv；未含 ``{port}`` 时原样拆分。"""
    command = normalize_kettu_command(template)
    try:
        rendered = command.format(port=port)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValidationError(f"Kettu 启动命令模板不合法：{template!r}（仅支持 {{port}} 占位符）") from exc
    try:
        parts = shlex.split(rendered)
    except ValueError as exc:
        raise ValidationError(f"Kettu 启动命令模板引号不匹配：{template!r}") from exc
    if not parts or not parts[0]:
        raise ValidationError(f"Kettu 启动命令模板不合法：{template!r}")
    return parts


def kettu_binary_from_command(template: str) -> str:
    """取模板首个 token 作为 ``kettu`` 可执行文件（``pair`` 子命令复用）。"""
    parts = render_kettu_command(template, _VALIDATION_PORT)
    return parts[0]


def trusted_kettu_executable(path: Path) -> bool:
    """按顺序检查每级父目录、每跳软链及最终文件。禁止从可写目录替换探测命令。"""
    if not path.is_absolute():
        return False
    owners = {0, os.geteuid()}
    pending = list(path.parts[1:])
    current = Path("/")
    links = 0
    try:
        while pending:
            part = pending.pop(0)
            if part == "..":
                current = current.parent
                continue
            candidate = current / part
            info = candidate.lstat()
            if info.st_uid not in owners:
                return False
            if stat.S_ISLNK(info.st_mode):
                links += 1
                if links > 40:
                    return False
                target = candidate.readlink()
                if target.is_absolute():
                    current = Path("/")
                    pending[:0] = target.parts[1:]
                else:
                    pending[:0] = target.parts
                continue
            if not pending:
                return stat.S_ISREG(info.st_mode) and not info.st_mode & 0o022 and os.access(candidate, os.X_OK)
            if not stat.S_ISDIR(info.st_mode):
                return False
            # /tmp 等粘滞目录下，每个已存在的子项仍需归属可信用户。
            if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                return False
            current = candidate
    except OSError:
        return False
    return False
