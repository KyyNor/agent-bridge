"""Workspace Runtime 进程树枚举与存活判定。

工作台后端（DSH、Pi）都会把全部子进程放在各自的独立进程组/会话里：DSH 的
``dsh-subprocess-local`` 以 ``detached: true``（POSIX 上等价于 setsid）启动
bash 工具、终端、agent 会话，Pi 的内置终端经 node-pty 派生 pty 子进程。对主
进程组发的信号覆盖不到它们，主进程退出后也不会随之结束。回收一个 runtime
需要两路枚举互补：

1. **父进程树**：从主进程 pid 出发按 PPID 枚举全部后代，覆盖 detached 但父链
   仍在的子进程（收集必须在发信号之前完成，否则中间父进程先退出、后代被
   reparent 到 init 后就无法再从树上找到）；
2. **环境标记**：启动 runtime 时注入 ``<marker env>=<scope>:<runtime_key>``，
   后端会把它原样继承给全部子进程；扫描 ``/proc/<pid>/environ`` 即可定位已
   脱离父链的孤儿。

每种 Agent 使用独立的环境变量名（DSH 为 ``AGENT_BRIDGE_DSH_RUNTIME``，Pi 为
``AGENT_BRIDGE_PI_RUNTIME``，DSH Bots 为 ``AGENT_BRIDGE_DSHBOT_RUNTIME``），
否则回收一种 Agent 时会误杀另一种的进程。命名
约束：不得以后端自身的环境前缀开头（DSH 剥 ``DSH_``）、不得包含
KEY/PASSWORD/SECRET/TOKEN（大小写不敏感），否则会被后端的环境清洗剥掉。

``/proc`` 只在 Linux 存在：生产部署为 Linux，走 /proc 精确枚举；macOS 等开发
环境回退到 ``ps`` 父进程表，标记扫描不可用（返回空集），由父进程树兜底。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

# DSH runtime 进程标记的环境变量名。命名约束：不得以 ``DSH_`` 开头、不得包含
# KEY/PASSWORD/SECRET/TOKEN（大小写不敏感），否则会被 DSH 的
# scrubbedParentEnv 从子进程环境中剥掉。
RUNTIME_MARK_ENV = "AGENT_BRIDGE_DSH_RUNTIME"
# Pi runtime 进程标记的环境变量名。pi-coding-agent 不清洗继承环境，按
# ``PI_CODING_AGENT_DIR`` 隔离即可。
PI_RUNTIME_MARK_ENV = "AGENT_BRIDGE_PI_RUNTIME"
# DSH Bots runtime 进程标记的环境变量名。不能复用 DSH 的标记，否则停止
# DSH 会误杀同名用户的 dshbot 进程（反之亦然）；命名同样避开 DSH_ 前缀与
# KEY/PASSWORD/SECRET/TOKEN。
DSHBOT_RUNTIME_MARK_ENV = "AGENT_BRIDGE_DSHBOT_RUNTIME"
# Orca runtime 进程标记的环境变量名。Orca 的终端 daemon / agent 终端会脱离
# 父进程组，依赖该标记随环境继承才能被完整回收；命名避开 ORCA_ 前缀与
# KEY/PASSWORD/SECRET/TOKEN。
ORCA_RUNTIME_MARK_ENV = "AGENT_BRIDGE_ORCA_RUNTIME"
# Kettu runtime 进程标记的环境变量名。Kettu 的终端/Agent 子进程与一次性
# `kettu pair` 驻留进程都可能脱离主进程组，依赖该标记随环境继承被完整回收；
# 命名避开 KETTU_ 前缀与 KEY/PASSWORD/SECRET/TOKEN。
KETTU_PAIR_MARK_ENV = "AGENT_BRIDGE_KETTU_PAIR"
KETTU_RUNTIME_MARK_ENV = "AGENT_BRIDGE_KETTU_RUNTIME"

_PS_TIMEOUT_SECONDS = 10.0


def runtime_mark_value(scope: str, runtime_key: str) -> str:
    """构造 runtime 进程标记值；scope + runtime key 唯一确定一个 runtime。"""
    return f"{scope}:{runtime_key}"


def process_parent_map(proc_root: Path | None = None) -> dict[int, int]:
    """返回当前系统全部进程的 ``{pid: ppid}``（尽力而为，失败返回空表）。"""
    if proc_root is not None:
        return _parent_map_from_proc(proc_root)
    default_root = Path("/proc")
    if default_root.is_dir():
        return _parent_map_from_proc(default_root)
    return _parent_map_from_ps()


def _parent_map_from_proc(proc_root: Path) -> dict[int, int]:
    parents: dict[int, int] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return parents
    for entry in entries:
        if not entry.name.isdigit():
            continue
        ppid = _ppid_from_stat(entry / "stat")
        if ppid is not None:
            parents[int(entry.name)] = ppid
    return parents


def _ppid_from_stat(stat_path: Path) -> int | None:
    """解析 ``/proc/<pid>/stat`` 的 PPID；comm 字段可含空格与括号。"""
    try:
        text = stat_path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    tail = text.rpartition(")")[2].split()
    if len(tail) < 2:
        return None
    try:
        return int(tail[1])
    except ValueError:
        return None


def _parent_map_from_ps() -> dict[int, int]:
    """无 /proc 的平台（macOS 等）用 ``ps`` 构建父进程表。"""
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    parents: dict[int, int] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            parents[int(parts[0])] = int(parts[1])
        except ValueError:
            continue
    return parents


def descendants(root_pid: int, *, parent_map: dict[int, int] | None = None) -> set[int]:
    """枚举 ``root_pid`` 及其全部后代 pid（含 root 自身，不含脱离父链的孤儿）。

    root 不在进程表（已退出或快照竞态）时返回空集。
    """
    parents = process_parent_map() if parent_map is None else parent_map
    if root_pid not in parents:
        return set()
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    found = {root_pid}
    queue = [root_pid]
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in found:
                found.add(child)
                queue.append(child)
    return found


def marked_pids(
    mark: str,
    *,
    mark_env: str = RUNTIME_MARK_ENV,
    proc_root: Path | None = None,
) -> set[int]:
    """扫描 ``/proc/<pid>/environ`` 匹配 runtime 标记的进程集合。

    按完整 ``NAME=value\\0`` 条目匹配，避免 ``user1`` 误中 ``user12``；
    非 Linux（无 /proc）返回空集。读取失败（权限、进程退出竞态）的条目
    静默跳过——父进程树枚举仍在，缺一两个条目只降低覆盖率、不误杀。

    ``mark_env`` 必须由调用方传入该 runtime 所属后端的环境变量名：不同 Agent
    的标记值格式相同（``<scope>:<runtime_key>``），若统一按默认的 DSH 变量名
    扫描，停止 Pi 工作台会误杀同名用户的 DSH 进程，而 Pi 自己的 detached
    孤儿（node-pty 拉起的 shell 等）永远匹配不到。
    """
    root = proc_root if proc_root is not None else _default_proc_root()
    if root is None:
        return set()
    needle = f"{mark_env}={mark}".encode("utf-8") + b"\x00"
    matched: set[int] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        return matched
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        if needle in environ:
            matched.add(int(entry.name))
    return matched


def _is_pnpm_token(token: str) -> bool:
    """判断命令行 token 是否是可执行 pnpm（含 ``pnpm.cjs`` 等入口）。"""
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name == "pnpm" or name.startswith("pnpm.")


def _command_mentions_pnpm(parts: list[str]) -> bool:
    for part in parts:
        for token in part.split():
            if _is_pnpm_token(token):
                return True
    return False


def _command_references_path(text: str, needle: str) -> bool:
    """判断命令行文本是否引用了指定路径（按路径边界避免前缀误中）。"""
    if not needle or needle not in text:
        return False
    pattern = re.compile(
        rf"(?<![A-Za-z0-9_.-]){re.escape(needle)}(?![A-Za-z0-9_.-])"
    )
    return bool(pattern.search(text))


def pnpm_processes_for_path(
    path: Path | str,
    *,
    uid: int | None = None,
    proc_root: Path | None = None,
) -> set[int]:
    """定位命令行引用了指定 profile 路径的残留 pnpm 进程。

    只匹配命令行中出现 pnpm 标记（``pnpm`` / ``pnpm.cjs`` 等）且引用该
    profile 路径的进程；``uid`` 非空时只匹配该 Linux 用户拥有的进程，避免
    清理残留安装时误杀同机其他用户或其他工作台/其他 profile 的进程。
    Linux 读 ``/proc/<pid>/cmdline``；无 ``/proc`` 时回退 ``ps``。永不抛错。
    """
    needle = str(path).rstrip("/")
    if not needle:
        return set()
    own_pid = os.getpid()
    root = proc_root if proc_root is not None else _default_proc_root()
    matched: set[int] = set()
    if root is not None:
        try:
            entries = list(root.iterdir())
        except OSError:
            return matched
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid <= 1 or pid == own_pid:
                continue
            if uid is not None:
                try:
                    if entry.stat().st_uid != uid:
                        continue
                except OSError:
                    continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            argv = [
                part.decode("utf-8", errors="replace")
                for part in raw.split(b"\x00")
                if part
            ]
            if not argv:
                continue
            if not _command_mentions_pnpm(argv):
                continue
            if not any(_command_references_path(part, needle) for part in argv):
                continue
            matched.add(pid)
        return matched
    return _pnpm_processes_from_ps(needle, uid=uid)


def _pnpm_processes_from_ps(needle: str, *, uid: int | None) -> set[int]:
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,uid=,command="],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    own_pid = os.getpid()
    matched: set[int] = set()
    for line in completed.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            owner_uid = int(parts[1])
        except ValueError:
            continue
        if pid <= 1 or pid == own_pid:
            continue
        if uid is not None and owner_uid != uid:
            continue
        command = parts[2]
        if not _command_mentions_pnpm([command]):
            continue
        if not _command_references_path(command, needle):
            continue
        matched.add(pid)
    return matched


def _default_proc_root() -> Path | None:
    root = Path("/proc")
    return root if root.is_dir() else None


def process_is_zombie(pid: int, *, proc_root: Path | None = None) -> bool:
    """判断 pid 是否为僵尸（已终止、等待父进程收尸）。

    僵尸进程对 ``kill(pid, 0)`` 仍然可见，必须排除出“存活”判定，否则
    优雅退出等待会被永不消失的僵尸拖满整个宽限期。非 Linux 平台无法
    低成本判定，返回 False（本进程亲生子进程由句柄 wait() 收尸）。
    """
    root = proc_root if proc_root is not None else _default_proc_root()
    if root is None:
        return False
    try:
        text = (root / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    tail = text.rpartition(")")[2].split()
    return bool(tail) and tail[0] == "Z"


def discard_own_process(pids: set[int]) -> set[int]:
    """剔除 Agent Bridge 自身进程，防止极端场景下误杀自己。"""
    return {pid for pid in pids if pid != os.getpid()}
