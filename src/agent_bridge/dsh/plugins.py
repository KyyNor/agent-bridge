"""DSH 首次初始化后的插件安装。

名单内置于包内（``agent_bridge/dsh/dsh-plugins.txt``，随版本发布）：
每行一个插件 spec（如 ``@scope/name@latest`` 或裸包名），空行与 ``#``
注释忽略；调整名单即修改该文件并随版本部署。

安装进度记录在 ``<DSH_HOME>/agent-bridge-plugins.txt``（已成功安装的
spec 列表，0600、归属目标 Linux 用户）：web 进程启动前补装名单中尚未
记录的条目，全部就位后不再触盘——插件安装实际只发生在首次初始化，以及
版本名单新增条目时的一次补装；名单删除条目不会卸载已装插件。

在此之上维护一份依赖指纹 ``<DSH_HOME>/.agent-bridge-plugin-state.json``
（受管清单规范化后的 SHA-256）：依赖未变化且上次全部安装成功时，冷启动
直接跳过全部插件命令；任一插件安装失败/超时不写成功状态，下次启动重试。
状态文件按 DSH_HOME 隔离，个人与小组共享工作台互不影响。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

import yaml

from agent_bridge.dsh.merge_diagnostics import MergeTrace

logger = logging.getLogger(__name__)
_candidate_trace: ContextVar[MergeTrace | None] = ContextVar("dsh_candidate_plugin_trace", default=None)


@contextmanager
def candidate_install_diagnostics(trace: MergeTrace):
    token = _candidate_trace.set(trace)
    try:
        yield
    finally:
        _candidate_trace.reset(token)


def candidate_install_trace() -> MergeTrace | None:
    return _candidate_trace.get()


def log_install_detail(detail_logger, level, message, *args) -> None:
    """Legacy detail may include paths, package metadata or subprocess output."""
    if candidate_install_trace() is None:
        detail_logger.log(level, message, *args)


# 插件安装目标 profile：与 ``dsh web`` 前端一致。@kadaliao/dsh-bots 也需要
# 带 sessionController 的 web profile，因此 DSH Bots 工作台在自己的独立
# DSH_HOME 里同样使用 ``web`` profile。
PLUGIN_PROFILE = "web"
# 名单文件（包内、随版本发布）。
PLUGIN_LIST_FILENAME = "dsh-plugins.txt"
# DSH Bots 工作台专属插件名单（在通用 Web 插件名单之上追加）。
BOT_PLUGIN_LIST_FILENAME = "dshbot-plugins.txt"
# DSH Bots 工作台暂不安装的插件包（#55）：通用 DSH Web/TUI 名单中的条目
# 保持原样，dshbot 组合只排除它们。
DSHBOT_EXCLUDED_PACKAGES = ("@vectorize-io/hindsight-coding-agents",)
_SPEC_PACKAGE_RE = re.compile(r"^(@[^/\s]+/[^@\s]+|[^@\s]+)")
# 已安装 marker 文件（相对 DSH_HOME）。
PLUGIN_MARKER_FILENAME = "agent-bridge-plugins.txt"
# 依赖指纹状态文件（相对 DSH_HOME）；损坏或缺失视为需要重新校验/安装。
PLUGIN_STATE_FILENAME = ".agent-bridge-plugin-state.json"
# 指纹算法版本：影响安装结果的声明格式变化时递增，强制全量重装。
PLUGIN_STATE_FORMAT_VERSION = 1
# 显式声明「不构建」的原生依赖（随版本维护）：pnpm 10 默认拦截依赖的
# install/postinstall 脚本并给出 ``Ignored build scripts`` 待定告警，构建
# 与否悬而未决。node-pty 只随包附带 win32/darwin 预编译、Linux 必须走
# node-gyp 编译（需要工具链与 Node headers）；为了不让单个原生依赖的构建
# 阻塞整份插件名单，这里默认声明不构建（``allowBuilds`` map，pnpm 10.33
# 的正式键，等价于 ``ignoredBuiltDependencies``）：安装静默跳过构建、退出 0，
# 依赖 node-pty 的能力（如 dsh-better-sidebar 的终端）在运行期自行降级。
# 内网如需终端能力：移出本名单并预置 python3/make/g++ 与 Node headers。
BLOCKED_BUILDS = ("node-pty",)
# pnpm 11 默认启用 minimumReleaseAge=1440（分钟）；受管插件均钉住精确版本，但
# 老 profile 的旧锁文件条目会触发 pnpm 对全部条目做发布龄期校验，在内网 npm
# 源缺 metadata（如 @types/d3-* 404）时直接失败。受管 profile 显式关闭该检查，
# 避免升级被旧锁文件卡死；用户自有键仍保留。
MANAGED_PNPM_MINIMUM_RELEASE_AGE = 0
# 插件安装器在 DSH_HOME / profile 目录下留下的运行锁（相对目录与文件名）。
PLUGIN_MANAGER_DIRNAME = ".plugin-manager"
PLUGIN_MANAGER_RUN_FILENAME = "run.json"
# 升级失败后可安全重建的受管 profile 依赖产物（不含用户的 package.json 或配置）。
PROFILE_DEPENDENCY_ENTRIES = ("node_modules", "pnpm-lock.yaml")
# 可由受管 profile 清理恢复的 pnpm 失败类别（避免对网络/缺包等失败做破坏性清理）。
RECOVERABLE_PLUGIN_FAILURE_KINDS = frozenset({"eexist"})


@dataclass(frozen=True)
class PluginInstallFailure:
    """一次失败插件安装的结构化诊断，供日志与入口报错展示。"""

    spec: str
    exit_code: int
    output: str
    kind: str
    installed_version: str | None = None


@dataclass(frozen=True)
class CleanupOutcome:
    """受管 profile 清理结果：记录实际删除项与未完成项。"""

    removed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.failed


def plugin_list_path() -> Path:
    return Path(__file__).parent / PLUGIN_LIST_FILENAME


def bot_plugin_list_path() -> Path:
    return Path(__file__).parent / BOT_PLUGIN_LIST_FILENAME


def spec_package_name(spec: str) -> str:
    """从精确 `name@version` spec 提取包名（支持 npm scope）。"""
    match = _SPEC_PACKAGE_RE.match(spec.strip())
    return match.group(1) if match else spec.strip()


def profile_dir_for(dsh_home: Path, profile: str = PLUGIN_PROFILE) -> Path:
    return Path(dsh_home) / "profiles" / profile


def plugin_marker_path(dsh_home: Path) -> Path:
    return Path(dsh_home) / PLUGIN_MARKER_FILENAME


def build_profile_install_command(dsh_binary: str, *, profile: str = PLUGIN_PROFILE) -> list[str]:
    """构造 profile 初始化命令：``<dsh> plugin --profile web install``。"""
    return [dsh_binary, "plugin", "--profile", profile, "install"]


def _is_release_age_disabled(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def ensure_build_blocks(profile_dir: Path) -> bool:
    """在受管 profile 合并写入 pnpm 策略；需要变更时返回 True。

    - 显式声明不构建 BLOCKED_BUILDS：pnpm 10 对依赖的 install/postinstall
      脚本默认只警告不执行（``Ignored build scripts`` 待定），安装仍退出 0
      但原生模块没有编译产物；写入 ``allowBuilds.<pkg>: false`` 后跳过是确定
      行为、不再产生待定告警，避免单个原生依赖构建失败拖垮整份插件名单。
    - 写入 ``minimumReleaseAge: 0``（pnpm 11 默认 1440）：受管插件全部钉住
      精确版本，关闭发布龄期校验可避免老 profile 旧锁文件在缺 metadata 的
      内网 npm 源上触发全量校验失败。
    - 合并语义：保留 ``pnpm-workspace.yaml`` 其余键与用户已有条目，并从历史
      放行名单（``onlyBuiltDependencies``）移除 BLOCKED_BUILDS；profile 未
      初始化或内容未变化时返回 False 且不触盘。
    """
    path = profile_dir / "pnpm-workspace.yaml"
    if not path.exists():
        return False
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        log_install_detail(logger, logging.WARNING, "DSH profile pnpm-workspace.yaml 读取失败 path=%s 原因=%s", path, exc)
        return False
    payload = dict(loaded) if isinstance(loaded, dict) else {}
    allow_builds = payload.get("allowBuilds")
    allow_builds = dict(allow_builds) if isinstance(allow_builds, dict) else {}
    allowed = payload.get("onlyBuiltDependencies")
    allowed_list = [str(item) for item in allowed] if isinstance(allowed, list) else []
    kept_allowed = [item for item in allowed_list if item not in BLOCKED_BUILDS]
    needs_block = [dep for dep in BLOCKED_BUILDS if allow_builds.get(dep) is not False]
    list_changed = kept_allowed != allowed_list
    release_age_changed = not _is_release_age_disabled(payload.get("minimumReleaseAge"))
    if not needs_block and not list_changed and not release_age_changed:
        return False
    for dep in needs_block:
        allow_builds[dep] = False
    payload["allowBuilds"] = allow_builds
    if release_age_changed:
        payload["minimumReleaseAge"] = MANAGED_PNPM_MINIMUM_RELEASE_AGE
    if isinstance(allowed, list):
        if kept_allowed:
            payload["onlyBuiltDependencies"] = kept_allowed
        else:
            payload.pop("onlyBuiltDependencies", None)
    path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    log_install_detail(logger, logging.INFO,
        "DSH profile 已写入 pnpm 托管策略 path=%s dependencies=%s minimumReleaseAge=%s",
        path,
        ",".join(BLOCKED_BUILDS),
        MANAGED_PNPM_MINIMUM_RELEASE_AGE,
    )
    return True


def plugin_install_lock_paths(profile_dir: Path) -> tuple[Path, ...]:
    """插件安装器运行锁仅位于当前受管 profile 目录内，避免误删同 DSH_HOME 其他 profile 的锁。"""
    return (Path(profile_dir) / PLUGIN_MANAGER_DIRNAME / PLUGIN_MANAGER_RUN_FILENAME,)


def has_plugin_install_lock(profile_dir: Path) -> bool:
    """当前受管 profile 内是否存在遗留安装运行锁（需在启动 dsh 插件命令前清理）。"""
    return any(
        path.exists() or path.is_symlink()
        for path in plugin_install_lock_paths(profile_dir)
    )


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve(strict=False).is_relative_to(root.resolve(strict=False))
    except OSError:
        return False


def _remove_managed_entry(path: Path) -> tuple[bool, bool]:
    """删除受管目录内的文件/目录条目；返回 ``(已删除, 失败)``。

    不跟随符号链接删除外部目标：符号链接条目只 unlink 链接本身。
    """
    if not path.exists() and not path.is_symlink():
        return False, False
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        return True, False
    except OSError as exc:
        log_install_detail(logger, logging.WARNING, "DSH 插件恢复清理失败 path=%s 原因=%s", path, exc)
        return False, True


def clear_plugin_install_locks(profile_dir: Path) -> CleanupOutcome:
    """清理当前受管 profile 内遗留的 ``.plugin-manager/run.json`` 锁。"""
    root = Path(profile_dir)
    removed: list[str] = []
    failed: list[str] = []
    for path in plugin_install_lock_paths(profile_dir):
        if not path.exists() and not path.is_symlink():
            continue
        if not _is_within(path.parent, root):
            log_install_detail(logger, logging.WARNING,
                "DSH 插件安装锁位于受管 profile 外，跳过清理 path=%s profile=%s",
                path,
                root,
            )
            failed.append(str(path))
            continue
        if path.is_dir() and not path.is_symlink():
            log_install_detail(logger, logging.WARNING, "DSH 插件安装锁路径为目录，跳过清理 path=%s", path)
            failed.append(str(path))
            continue
        was_removed, remove_failed = _remove_managed_entry(path)
        if was_removed:
            removed.append(str(path))
        elif remove_failed:
            failed.append(str(path))
    return CleanupOutcome(tuple(removed), tuple(failed))


def remove_managed_profile_dependencies(config_dir: Path, profile_dir: Path) -> CleanupOutcome:
    """删除受管 profile 内可重建的依赖产物，返回实际清理结果。

    仅处理当前 profile 的 ``node_modules`` 与 ``pnpm-lock.yaml``；保留
    ``package.json``、profile 配置文件以及 DSH_HOME 下其他文件。调用方需先
    终止引用该 profile 的残留 pnpm 进程。
    """
    profile = Path(profile_dir)
    if not _is_within(profile, Path(config_dir)):
        log_install_detail(logger, logging.WARNING,
            "DSH 插件 profile 位于受管 DSH_HOME 外，跳过依赖清理 profile=%s config_dir=%s",
            profile_dir,
            config_dir,
        )
        return CleanupOutcome(failed=(f"profile_outside:{profile}",))
    removed: list[str] = []
    failed: list[str] = []
    for name in PROFILE_DEPENDENCY_ENTRIES:
        was_removed, remove_failed = _remove_managed_entry(profile / name)
        if was_removed:
            removed.append(name)
        elif remove_failed:
            failed.append(name)
    return CleanupOutcome(tuple(removed), tuple(failed))


_DSH_ENGINE_MARKERS = (
    "not compatible",
    "incompatible",
    "unsupported",
    "does not satisfy",
    "requires",
    "required",
    "mismatch",
)


def classify_plugin_failure(output: str) -> str:
    """把 pnpm/dsh 插件安装失败输出归为可操作诊断类别。"""
    text = output or ""
    upper = text.upper()
    # 仅认 pnpm 的显式错误码，或同时包含 rename/node_modules 上下文的 EEXIST；
    # 避免任意文件操作 EEXIST/ENOTEMPTY 触发受管 profile 破坏性清理。
    if "ERR_PNPM_EEXIST" in upper or "ERR_PNPM_ENOTEMPTY" in upper:
        return "eexist"
    if "EEXIST" in upper and "RENAME" in upper and "NODE_MODULES" in upper:
        return "eexist"
    lower = text.lower()
    if "skipping profile bundle" in lower:
        return "version_mismatch"
    references_dsh = "engines.dsh" in lower or "@deepseek-ai/dsh" in lower
    if references_dsh and any(marker in lower for marker in _DSH_ENGINE_MARKERS):
        return "version_mismatch"
    return "generic"


def is_recoverable_plugin_failure(kind: str) -> bool:
    return kind in RECOVERABLE_PLUGIN_FAILURE_KINDS


def plugin_failure_hint(kind: str) -> str:
    if kind == "eexist":
        return (
            "旧 profile 升级冲突（ERR_PNPM_EEXIST），需清理受管 profile 的"
            " node_modules/pnpm-lock.yaml/.plugin-manager/run.json 后重装"
        )
    if kind == "version_mismatch":
        return "插件版本与当前 DSH 运行时不兼容（可能报 skipping profile bundle），请升级受管插件"
    return "请检查工作台日志后重试"


def spec_version(spec: str) -> str | None:
    """提取精确版本号（如 ``@scope/pkg@0.21.3`` → ``0.21.3``）；非精确版本返回 None。"""
    package = spec_package_name(spec)
    rest = spec.strip()[len(package):]
    if not rest.startswith("@"):
        return None
    version = rest[1:].strip()
    if version and version[0].isdigit() and not any(ch in version for ch in "<>^~* "):
        return version
    return None


def installed_plugin_version(profile_dir: Path, spec: str) -> str | None:
    """读取受管 profile 中该插件的已安装版本（缺失或损坏返回 None）。"""
    package = spec_package_name(spec)
    package_json = Path(profile_dir) / "node_modules" / Path(*package.split("/")) / "package.json"
    try:
        payload = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    return version if isinstance(version, str) and version else None


def installed_version_mismatches(
    profile_dir: Path, specs: list[str]
) -> list[tuple[str, str | None, str]]:
    """返回精确版本插件的 ``(包名, 已安装版本或 None, 要求版本)`` 列表。

    已安装包缺失或 package.json 不可读时按 ``None`` 报告为不一致，避免
    marker 与磁盘脱节后仍被当作已安装。
    """
    mismatches: list[tuple[str, str | None, str]] = []
    for spec in specs:
        expected = spec_version(spec)
        if not expected:
            continue
        actual = installed_plugin_version(profile_dir, spec)
        if actual != expected:
            mismatches.append((spec_package_name(spec), actual, expected))
    return mismatches


def format_installed_mismatch(package: str, actual: str | None, expected: str) -> str:
    if actual is None:
        return f"{package} 未安装（要求 {expected}）"
    return (
        f"{package} 已安装 {actual}，要求 {expected}"
        "（旧版本与当前 DSH 运行时不兼容，可能报 skipping profile bundle）"
    )


def describe_tui_plugin_failure(
    *,
    profile_dir: Path,
    specs: list[str],
    failures: list[PluginInstallFailure] | None = None,
) -> str:
    """构造 TUI 插件安装失败的用户可见提示（保留既有前缀，补充修复步骤）。"""
    issues: dict[str, tuple[str | None, str]] = {}
    for failure in failures or []:
        package = spec_package_name(failure.spec)
        expected = spec_version(failure.spec)
        if expected is None:
            continue
        if failure.installed_version is not None and failure.installed_version != expected:
            issues.setdefault(package, (failure.installed_version, expected))
    mismatches = installed_version_mismatches(profile_dir, specs)
    for package, actual, expected in mismatches:
        existing = issues.get(package)
        if existing is None or (existing[0] is None and actual is not None):
            issues[package] = (actual, expected)
    details: list[str] = [
        format_installed_mismatch(package, actual, expected)
        for package, (actual, expected) in issues.items()
    ]
    kinds = {failure.kind for failure in failures or []}
    if "eexist" in kinds:
        details.append(
            "pnpm 替换旧包目录报 ERR_PNPM_EEXIST，已尝试清理受管 profile 的"
            " node_modules/pnpm-lock.yaml 并重试"
        )
    if "version_mismatch" in kinds and not issues:
        details.append("检测到插件版本与当前 DSH 运行时不兼容（skipping profile bundle）")
    if "lock_failed" in kinds:
        details.append("受管 profile 的残留 pnpm 进程或 .plugin-manager/run.json 锁未能清理")
    if details:
        details.append(
            "仍失败请清理该用户 profile 的 node_modules、pnpm-lock.yaml 与"
            " .plugin-manager/run.json 后重试"
        )
    base = "DSH TUI 插件未安装完成，请检查工作台日志后重试"
    if not details:
        return base
    return f"{base}（{'；'.join(details)}）"


def parse_plugin_list(text: str) -> list[str]:
    """解析名单文本：去空白、忽略 ``#`` 注释与空行，保序去重。"""
    specs: list[str] = []
    for raw_line in text.splitlines():
        spec = raw_line.split("#", 1)[0].strip()
        if spec and spec not in specs:
            specs.append(spec)
    return specs


def read_plugin_list() -> list[str]:
    """读取包内插件名单；文件缺失、为空或不可读时返回空列表（不安装）。"""
    return _read_plugin_list_file(plugin_list_path(), "DSH 插件名单")


def read_bot_plugin_list() -> list[str]:
    """读取 DSH Bots 专属插件名单；缺失或不可读时返回空列表。"""
    return _read_plugin_list_file(bot_plugin_list_path(), "DSH Bots 插件名单")


def read_bot_workspace_plugin_list() -> list[str]:
    """DSH Bots 工作台的完整插件集：通用 Web 插件（排除指定包）+ Bots 专属插件。"""
    specs = [
        spec
        for spec in read_plugin_list()
        if spec_package_name(spec) not in DSHBOT_EXCLUDED_PACKAGES
    ]
    for spec in read_bot_plugin_list():
        if spec not in specs:
            specs.append(spec)
    return specs


def _read_plugin_list_file(path: Path, label: str) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        log_install_detail(logger, logging.WARNING, "%s读取失败 path=%s 原因=%s", label, path, exc)
        return []
    return parse_plugin_list(text)


def read_installed_specs(dsh_home: Path) -> list[str]:
    """读取已成功安装的 spec 列表；marker 缺失视为空。"""
    path = plugin_marker_path(dsh_home)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return parse_plugin_list(text)


def write_installed_specs(dsh_home: Path, specs: list[str]) -> Path:
    """覆写已安装 marker（调用方负责归属与权限）。"""
    path = plugin_marker_path(dsh_home)
    path.write_text("\n".join(specs) + ("\n" if specs else ""), encoding="utf-8")
    return path


def build_install_command(dsh_binary: str, spec: str, *, profile: str = PLUGIN_PROFILE) -> list[str]:
    """构造单个插件的安装命令：``<dsh> plugin --profile web add <spec>``。"""
    return [dsh_binary, "plugin", "--profile", profile, "add", spec]


def plugin_state_path(dsh_home: Path) -> Path:
    return Path(dsh_home) / PLUGIN_STATE_FILENAME


def compute_plugin_fingerprint(specs: list[str]) -> str:
    """对规范化后的受管插件清单计算 SHA-256 指纹。

    指纹覆盖影响安装结果的全部声明（插件名/版本/tag/commit/来源都体现在
    spec 字符串中）与清单格式版本；解析入口 ``parse_plugin_list`` 已保证
    去空白、去注释、保序去重，同一份名单文本得到稳定指纹。
    """
    canonical = json.dumps(
        {"format_version": PLUGIN_STATE_FORMAT_VERSION, "specs": list(specs)},
        ensure_ascii=False,
        sort_keys=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def read_plugin_state(dsh_home: Path) -> dict | None:
    """读取依赖指纹状态；文件缺失或损坏时返回 None（触发重新校验/安装）。"""
    path = plugin_state_path(dsh_home)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        log_install_detail(logger, logging.WARNING, "DSH 插件依赖状态文件损坏，将重新校验安装 path=%s", path)
        return None
    if not isinstance(payload, dict) or not payload.get("fingerprint"):
        return None
    return payload


def write_plugin_state(dsh_home: Path, *, fingerprint: str, specs: list[str]) -> Path:
    """覆写依赖指纹状态（调用方负责归属与权限）；仅在全部插件安装成功后调用。"""
    from agent_bridge.core.timeutil import utc_iso

    path = plugin_state_path(dsh_home)
    path.write_text(
        json.dumps(
            {
                "fingerprint": fingerprint,
                "installed_at": utc_iso(),
                "format_version": PLUGIN_STATE_FORMAT_VERSION,
                "plugins": list(specs),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def ensure_marker_owner(path: Path, *, uid: int, gid: int) -> None:
    """root 下把 marker/状态文件归属目标 Linux 用户（非 root 或同用户时跳过）。"""
    if os.geteuid() != 0 or uid == os.geteuid():
        return
    try:
        os.chown(path, uid, gid)
    except OSError as exc:
        log_install_detail(logger, logging.WARNING, "DSH 插件 marker chown 失败 path=%s uid=%s 原因=%s", path, uid, exc)
