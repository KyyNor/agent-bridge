"""Orca 工作台的默认启动命令与模板校验。

Orca 官方只提供桌面 AppImage / 安装包，没有单独的“Web 工作台”发行物；其
``serve`` 模式会在同一端口上提供 WebSocket RPC 与打包在 AppImage 内的静态
Web 客户端（``web-index.html`` + ``assets/``）。Agent Bridge 通过可配置的
启动命令模板拉起 ``orca-ide serve``（或 ``/path/orca-linux.AppImage serve``），
并用 ``{port}`` 占位符注入动态分配的回环端口。

默认命令带 ``--json``：Orca 就绪后会向 stdout 打印一行
``{"type":"orca_server_ready", ...}``，其中包含 Web 客户端配对入口，供
runtime 服务捕获并转换为经站内代理的 WebSocket 地址。命令模板只支持
``{port}`` 占位符；``--json`` 与 ``--bind`` 等参数由管理员按部署方式调整。
"""

from __future__ import annotations

import re
import shlex
import string

from agent_bridge.core.domain import ValidationError

# 默认启动命令模板：``{port}`` 由 runtime 服务替换为动态分配的 127.0.0.1 端口。
# 使用 AppImage 时可在管理端改为 ``/path/orca-linux.AppImage serve --port {port} ...``
# （AppImage 的 AppRun 会把 ``serve`` 路由到内置的 ``orca-ide``）。
DEFAULT_ORCA_SERVE_COMMAND = "orca-ide serve --port {port} --bind 127.0.0.1 --json"
# 命令模板支持的全部占位符。
COMMAND_PLACEHOLDERS = ("port",)
# 校验模板时使用的示例端口（与 ORCA_PORT_BASE 一致，避免模板里写死格式约束）。
_VALIDATION_PORT = 49000

# 日志脱敏：配对 URL 的 code、Web 客户端 URL 的 #pairing 片段与明文
# deviceToken 都属于设备凭据，不得出现在错误响应或聚合日志中。
_ORCA_PAIR_URL_RE = re.compile(r"orca://pair\?[^\s\"']*")
_DEVICE_TOKEN_RE = re.compile(r"(deviceToken[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+")
_PAIRING_FRAGMENT_RE = re.compile(r"(#pairing=)[^\s\"']+")


def redact_orca_secrets(text: str) -> str:
    """脱敏 Orca 日志中的配对 URL、deviceToken 与 #pairing 片段。"""
    value = str(text or "")
    value = _ORCA_PAIR_URL_RE.sub("orca://pair?code=***", value)
    value = _DEVICE_TOKEN_RE.sub(r"\1***", value)
    value = _PAIRING_FRAGMENT_RE.sub(r"\1***", value)
    return value


def normalize_orca_command(value: str) -> str:
    """校验并归一化 Orca 启动命令模板；只支持 ``{port}`` 占位符。

    模板会被 ``shlex`` 拆分后直接执行，因此拒绝换行、未闭合花括号/引号、
    未知或带格式说明的占位符，并要求模板中至少出现一次 ``{port}``（否则动态
    分配的回环端口无法传给 Orca）。写路径与启动路径使用该严格校验；读取已存
    配置时保持宽松，避免历史脏值阻断全局配置与空闲回收。
    """
    command = str(value or "").strip() or DEFAULT_ORCA_SERVE_COMMAND
    if not command or "\n" in command or "\r" in command:
        raise ValidationError("Orca 启动命令不能为空，且不能包含换行")
    try:
        parsed = list(string.Formatter().parse(command))
    except ValueError as exc:
        raise ValidationError(
            f"Orca 启动命令模板花括号不匹配：{command!r}"
        ) from exc
    fields: list[str] = []
    for _, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if field_name not in COMMAND_PLACEHOLDERS:
            raise ValidationError(
                f"Orca 启动命令模板只支持 {{port}} 占位符，"
                f"检测到：{field_name or '{}'}"
            )
        if format_spec or conversion:
            raise ValidationError(
                f"Orca 启动命令模板只能使用字面 {{port}} 占位符：{command!r}"
            )
        fields.append(field_name)
    if "port" not in fields:
        raise ValidationError("Orca 启动命令模板必须包含 {port} 占位符")
    try:
        rendered = command.format(port=_VALIDATION_PORT)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValidationError(
            f"Orca 启动命令模板不合法：{command!r}（仅支持 {{port}} 占位符）"
        ) from exc
    try:
        parts = shlex.split(rendered)
    except ValueError as exc:
        raise ValidationError(
            f"Orca 启动命令模板引号不匹配：{command!r}"
        ) from exc
    if not parts or not parts[0]:
        raise ValidationError(f"Orca 启动命令模板不合法：{command!r}")
    return command
