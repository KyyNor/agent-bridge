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

from agent_bridge.core.domain import ValidationError

# 默认启动命令模板：``{port}`` 由 runtime 服务替换为动态分配的 127.0.0.1 端口。
# 使用 AppImage 时可在管理端改为 ``/path/orca-linux.AppImage serve --port {port} ...``
# （AppImage 的 AppRun 会把 ``serve`` 路由到内置的 ``orca-ide``）。
DEFAULT_ORCA_SERVE_COMMAND = "orca-ide serve --port {port} --bind 127.0.0.1 --json"
# 命令模板支持的全部占位符。
COMMAND_PLACEHOLDERS = ("port",)


def normalize_orca_command(value: str) -> str:
    """校验并归一化 Orca 启动命令模板；只支持 ``{port}`` 占位符。

    模板会被 ``shlex`` 拆分后直接执行，因此拒绝换行与未知占位符（未知占位符
    在渲染时会抛 KeyError，此处提前给出可读报错）。
    """
    command = str(value or "").strip() or DEFAULT_ORCA_SERVE_COMMAND
    if not command or "\n" in command or "\r" in command:
        raise ValidationError("Orca 启动命令不能为空，且不能包含换行")
    if "{" in command:
        unknown = [
            name
            for name in re.findall(r"\{([^{}]*)\}", command)
            if name not in COMMAND_PLACEHOLDERS
        ]
        if unknown:
            raise ValidationError(
                f"Orca 启动命令模板只支持 {{port}} 占位符，"
                f"检测到：{'、'.join(sorted(set(unknown)))}"
            )
    return command
