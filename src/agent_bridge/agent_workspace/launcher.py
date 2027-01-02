"""工作台后端子进程启动器（DSH、Pi 等）。

以业务用户所属 group 映射出的 Linux 用户身份启动工作台进程：Agent Bridge
以 root 运行时通过 :meth:`subprocess.Popen` 的 ``user`` / ``group`` 参数（由
C 层 ``_posixsubprocess`` 执行 uid/gid 切换，避免多线程下使用 ``preexec_fn``）
降权；目标用户即当前用户时不切换，便于开发与测试环境复用同一生命周期语义。

配置目录一律落在目标 Linux 用户的 home 下（不进 Agent Bridge 数据目录），
由 :func:`ensure_user_config_dir` 统一创建并归属。
"""

from __future__ import annotations

import logging
import os
import selectors
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from agent_bridge.core.domain import AccessDenied, ValidationError

logger = logging.getLogger(__name__)

# 一次性命令单路输出（stdout / stderr 各自）读取上限：完整 stdout 足以支撑
# aiv space list 等结构化命令，同时避免异常子进程把整段输出读入内存。
MAX_RUN_ONCE_OUTPUT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class RunCommandResult:
    """一次性命令的完整结果；输出超过上限时显式标记截断，不静默切尾。"""

    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False

    @property
    def combined_output(self) -> str:
        """stdout 与 stderr 拼接，仅供日志/展示；结构化解析只消费 stdout。"""
        parts = [part for part in (self.stdout, self.stderr) if part]
        return "\n".join(parts)


@dataclass(frozen=True)
class LinuxIdentity:
    """group 映射出的 Linux 用户身份及其 home 目录。"""

    user: str
    uid: int
    gid: int
    home: Path


def ensure_user_config_dir(
    identity: LinuxIdentity, *segments: str, owner_name: str
) -> Path:
    """创建 ``<linux home>/<segments…>/<owner_name>/`` 并归属目标用户。

    ``segments`` 是中间目录（如 ``.config`` / ``dsh``），``owner_name`` 是隔离
    键（个人范围为业务用户、共享范围为 Linux 用户）。只对本次新建的目录段执行
    chown；已存在的用户目录保持原样。目录权限收紧到 0700。
    """
    if not segments:
        raise ValidationError("配置目录至少需要一个父级目录段")
    if not owner_name or owner_name in {".", ".."} or "/" in owner_name:
        raise ValidationError(f"配置目录隔离键不合法：{owner_name!r}")
    root = identity.home.joinpath(*segments)
    user_dir = root / owner_name
    created: list[Path] = []
    probe = root
    while not probe.exists():
        created.append(probe)
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    user_dir.mkdir(parents=True, exist_ok=True)
    if user_dir not in created:
        created.append(user_dir)
    running_uid = os.geteuid()
    if running_uid == 0 and identity.uid != running_uid:
        for path in created:
            try:
                os.chown(path, identity.uid, identity.gid)
            except OSError as exc:
                logger.warning(
                    "工作台配置目录 chown 失败 path=%s uid=%s 原因=%s",
                    path,
                    identity.uid,
                    exc,
                )
    try:
        user_dir.chmod(0o700)
    except OSError as exc:
        logger.warning("工作台配置目录 chmod 失败 path=%s 原因=%s", user_dir, exc)
    return user_dir


def resolve_linux_identity(linux_user: str, passwd_lookup=None) -> LinuxIdentity:
    """把 Linux 用户名解析为 uid/gid/home；用户不存在时明确报错。"""
    import pwd

    lookup = passwd_lookup or pwd.getpwnam
    try:
        entry = lookup(linux_user)
    except KeyError as exc:
        raise ValidationError(f"Linux 用户不存在：{linux_user}") from exc
    return LinuxIdentity(
        user=linux_user,
        uid=int(entry.pw_uid),
        gid=int(entry.pw_gid),
        home=Path(str(entry.pw_dir)),
    )


def demotion_kwargs(identity: LinuxIdentity) -> dict[str, object]:
    """需要切换身份时构造 Popen 降权参数；无 root 权限且目标不同则拒绝。"""
    current_uid = os.geteuid()
    if identity.uid == current_uid:
        return {}
    if current_uid != 0:
        raise AccessDenied(
            f"Agent Bridge 需以 root 运行才能以 {identity.user} 身份启动 DSH"
            f"（当前 euid={current_uid}）"
        )
    return {"user": identity.user, "group": identity.gid, "extra_groups": [identity.gid]}


@runtime_checkable
class DshProcessHandle(Protocol):
    """DSH Web 子进程句柄：可查询 pid 与退出码。"""

    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...


@runtime_checkable
class DshProcessLauncher(Protocol):
    def start(
        self,
        *,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        log_path: Path,
        identity: LinuxIdentity,
    ) -> DshProcessHandle: ...


@runtime_checkable
class DshCommandRunner(Protocol):
    """以目标 Linux 用户身份同步执行一次性 DSH 命令（如插件安装）。"""

    def run_once(
        self,
        *,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
        timeout_seconds: float,
        stdin_text: str | None = None,
        isolated_process_group: bool = False,
    ) -> RunCommandResult: ...


class PopenDshLauncher:
    """用 ``subprocess.Popen`` 启动 DSH Web，并在 root 下切换 uid/gid。"""

    def start(
        self,
        *,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        log_path: Path,
        identity: LinuxIdentity,
    ) -> DshProcessHandle:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        demotion = self._demotion_kwargs(identity)
        # 运行日志可能包含后端打印的配对令牌/启动 secret：创建与重开都收紧到 0600。
        log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(log_fd, 0o600)
            log_file = os.fdopen(log_fd, "ab")
        except Exception:
            os.close(log_fd)
            raise
        try:
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                **demotion,
            )
        except FileNotFoundError as exc:
            executable = command[0] if command else ""
            raise ValidationError(
                f"可执行文件不存在：{executable}；请检查启动命令配置或先安装对应程序"
            ) from exc
        except PermissionError as exc:
            executable = command[0] if command else ""
            raise ValidationError(f"可执行文件无执行权限：{executable}") from exc
        except OSError as exc:
            executable = command[0] if command else ""
            raise ValidationError(
                f"无法启动可执行文件：{executable}（{exc.strerror or exc}）"
            ) from exc
        finally:
            log_file.close()
        logger.info(
            "DSH Web 子进程已启动 pid=%s user=%s uid=%s command=%s",
            process.pid,
            identity.user,
            demotion.get("user") or os.geteuid(),
            command,
        )
        return process

    def start_capture(
        self,
        *,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
    ) -> subprocess.Popen:
        """以目标身份启动子进程并将 stdout/stderr 合并为管道（不写日志文件）。"""
        demotion = self._demotion_kwargs(identity)
        try:
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                bufsize=0,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                **demotion,
            )
        except FileNotFoundError as exc:
            executable = command[0] if command else ""
            raise ValidationError(
                f"可执行文件不存在：{executable}；请检查启动命令配置或先安装对应程序"
            ) from exc
        except PermissionError as exc:
            executable = command[0] if command else ""
            raise ValidationError(f"可执行文件无执行权限：{executable}") from exc
        except OSError as exc:
            executable = command[0] if command else ""
            raise ValidationError(
                f"无法启动可执行文件：{executable}（{exc.strerror or exc}）"
            ) from exc
        logger.info(
            "受管捕获子进程已启动 pid=%s user=%s command=%s",
            process.pid,
            identity.user,
            command,
        )
        return process

    def run_once(
        self,
        *,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
        timeout_seconds: float,
        stdin_text: str | None = None,
        isolated_process_group: bool = False,
    ) -> RunCommandResult:
        """同步执行一次性命令并等待结束，返回完整 stdout/stderr 与退出码。

        超时按退出码 124 返回（与 ``timeout(1)`` 约定一致），并保留已读到的
        部分输出。stdout 与 stderr 分开返回，结构化解析只消费 stdout；每路
        输出独立限制为 :data:`MAX_RUN_ONCE_OUTPUT_BYTES`，超限时显式标记
        ``*_truncated`` 并继续排空管道，绝不再静默截掉表头后当作完整数据。
        ``stdin_text`` 非空时经 stdin 传入（例如 ``aiv auth login --password-stdin``），
        不经命令行参数或环境变量，避免密码出现在进程列表或日志中。
        无 stdin 的受管任务可启用独立进程组，使子进程与输出排空共用截止时间。
        """
        if isolated_process_group and stdin_text is not None:
            raise ValueError("isolated commands do not accept stdin")
        demotion = self._demotion_kwargs(identity)
        stdin_target = subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL
        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdin=stdin_target,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=isolated_process_group,
            **demotion,
        )
        if isolated_process_group:
            return _collect_isolated_command(process, timeout_seconds)
        stdout_box: list[tuple[bytes, bool]] = []
        stderr_box: list[tuple[bytes, bool]] = []
        stdout_thread = threading.Thread(
            target=lambda: stdout_box.append(
                _read_bounded(process.stdout, MAX_RUN_ONCE_OUTPUT_BYTES)
            ),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=lambda: stderr_box.append(
                _read_bounded(process.stderr, MAX_RUN_ONCE_OUTPUT_BYTES)
            ),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        timed_out = False
        try:
            if stdin_text is not None and process.stdin is not None:
                try:
                    process.stdin.write(stdin_text.encode("utf-8", errors="replace"))
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
            try:
                returncode = int(process.wait(timeout=timeout_seconds))
            except subprocess.TimeoutExpired:
                timed_out = True
                returncode = 124
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait()
        finally:
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait()
        stdout_thread.join()
        stderr_thread.join()
        stdout_bytes, stdout_truncated = stdout_box[0] if stdout_box else (b"", False)
        stderr_bytes, stderr_truncated = stderr_box[0] if stderr_box else (b"", False)
        if stdout_truncated or stderr_truncated:
            logger.warning(
                "一次性命令输出超过上限 limit=%d stdout_truncated=%s stderr_truncated=%s",
                MAX_RUN_ONCE_OUTPUT_BYTES,
                stdout_truncated,
                stderr_truncated,
            )
        return RunCommandResult(
            returncode=returncode,
            stdout=stdout_bytes.decode("utf-8", errors="replace"),
            stderr=stderr_bytes.decode("utf-8", errors="replace"),
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            timed_out=timed_out,
        )

    @staticmethod
    def _demotion_kwargs(identity: LinuxIdentity) -> dict[str, object]:
        return demotion_kwargs(identity)



def _collect_isolated_command(process, timeout_seconds: float) -> RunCommandResult:
    """Drain a private process group's output within one wall-clock deadline."""
    deadline = time.monotonic() + timeout_seconds
    output = {process.stdout: bytearray(), process.stderr: bytearray()}
    truncated = {stream: False for stream in output}
    timed_out = False
    try:
        with selectors.DefaultSelector() as selector:
            for stream in output:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(process.args, timeout_seconds)
                for key, _ in selector.select(remaining):
                    stream = key.fileobj
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(stream)
                        continue
                    room = MAX_RUN_ONCE_OUTPUT_BYTES - len(output[stream])
                    output[stream].extend(chunk[:room])
                    truncated[stream] |= len(chunk) > room
        returncode = process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
        returncode = 124
    finally:
        # Until wait() has reaped the leader, its PID and group ID cannot be
        # recycled. Signal only the private group created by start_new_session.
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        for stream in output:
            stream.close()
    return RunCommandResult(
        returncode=returncode,
        stdout=output[process.stdout].decode("utf-8", errors="replace"),
        stderr=output[process.stderr].decode("utf-8", errors="replace"),
        stdout_truncated=truncated[process.stdout],
        stderr_truncated=truncated[process.stderr],
        timed_out=timed_out,
    )


def _read_bounded(stream, limit_bytes: int) -> tuple[bytes, bool]:
    """逐块读取子进程管道，最多保留 ``limit_bytes`` 字节并标记是否截断。

    超限后继续排空管道但不累积内容，避免子进程因管道写满而阻塞到超时。
    """
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    total = 0
    truncated = False
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            remaining = limit_bytes - total
            if len(chunk) > remaining:
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                    total += remaining
                truncated = True
                while stream.read(65536):
                    pass
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        try:
            stream.close()
        except OSError:
            pass
    return b"".join(chunks), truncated


def run_identity_command(*, command: list[str], identity: LinuxIdentity, data: bytes = b'') -> subprocess.CompletedProcess:
    """目标身份的一次性二进制 helper；不继承平台密钥环境，不使用 preexec_fn。"""
    try:
        return subprocess.run(
            command, input=data, capture_output=True, timeout=30,
            cwd=str(identity.home),
            env={'PATH': os.defpath, 'HOME': str(identity.home), 'LANG': 'C.UTF-8',
                 **({'PYTHONPATH': os.environ['PYTHONPATH']} if 'PYTHONPATH' in os.environ else {})},
            **demotion_kwargs(identity),
        )
    except subprocess.TimeoutExpired as exc:
        logger.warning('工作台文件操作超时 user=%s 阶段=helper timeout=30s', identity.user)
        raise ValidationError('文件操作超时，请重试') from exc
