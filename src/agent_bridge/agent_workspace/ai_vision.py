"""Pi / DSH 启动前的 AI Vision 接入准备。

AI Vision（https://antgroup.github.io/ai-vision/）提供 ``aiv connect pi|dsh``
自动接入：首次接入会从平台下载并校验采集插件，写入宿主原生登记
（Pi 的 ``settings.json`` 包条目与 ``observ-pi.json``；DSH 各 profile 的
``cordis.patch.yml`` 托管块与 ``observ-dsh.json``），并把上报凭据保存在对应
配置目录的 ``aivision/<agent>/`` 下。插件运行期会用保存的 Agent 凭据自动刷新
短期上报令牌，因此**不需要每次启动都执行 ``aiv connect``**：

- 管理员在全局运行配置中启用 AI Vision 并填写平台 URL、账号等；
- 未显式配置空间 ID 时，按当前工作台归属用户自动管理空间：以确定性名称在
  AI Vision 账号下查找已有空间（``aiv space list``），不存在才新建
  （``aiv space create``），再 ``aiv space use`` 并记入 0600 标记；
- 每次 Pi/DSH 启动（Web 工作台、终端、工作流 ACP）只做本地指纹与登记状态检查；
  指纹覆盖平台 URL、账号密码摘要、空间（含自动解析到的空间 ID）、采集模式、
  DSH profiles 与 ``aiv`` CLI 版本，配置变化或本地登记缺失时才重新执行登录与
  ``aiv connect``；
- 接入失败只记录告警，不阻塞 Pi/DSH 正常启动，下次启动自动重试；
- 清空 URL 或关闭启用时，下次启动按官方“停采/卸载”指引只移除 AI Vision 的
  托管登记（不删除宿主其他插件、用户配置或远端空间），停止继续采集。

凭据与配置隔离沿用工作台模型：``aiv`` 登录态保存在目标 Linux 用户的
``~/.aivision/config.json``（0600），接入产物写在各自的隔离配置目录
（DSH_HOME / PI_CODING_AGENT_DIR），不进入 Agent Bridge 数据目录。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent_bridge.agent_workspace import safe_files
from agent_bridge.agent_workspace.launcher import LinuxIdentity, RunCommandResult
from agent_bridge.core.timeutil import utc_iso

logger = logging.getLogger(__name__)

# ``aiv`` 账号 profile 名：固定名避免覆盖用户自己的 profile。
ACCOUNT_PROFILE = "agent-bridge"
# 可选指定 aiv 可执行文件的绝对路径（默认在目标用户 PATH 与 ~/.local/bin 中查找）。
AIV_BIN_ENV = "AGENT_BRIDGE_AIVISION_BIN"
# 每个配置目录的接入状态标记（0600，归属目标 Linux 用户）。
MARKER_PREFIX = ".agent-bridge-ai-vision-"
MARKER_SCHEMA_VERSION = 2
# 自动空间的确定性命名：前缀 + 归属用户（个人按业务用户，共享按 Linux 用户）。
SPACE_NAME_PREFIX = "Agent Bridge"
SPACE_NAME_MAX_LENGTH = 120
# 管理命令超时：登录/空间切换短，connect 包含插件下载与宿主包管理器安装。
AUTH_TIMEOUT_SECONDS = 60.0
CONNECT_TIMEOUT_SECONDS = 240.0
CLEANUP_TIMEOUT_SECONDS = 60.0
VERSION_TIMEOUT_SECONDS = 15.0
_SPACE_CREATED_RE = re.compile(r"^Created and selected space .* \(([^()\s]+)\)\s*$", re.MULTILINE)
_SPACE_LIST_ROW_RE = re.compile(r"^\s*(\*?)\s*(\S+)\s+(.*?)\s+(\d+)\s*$")

# DSH 的 observ-dsh 托管块标记（与 AI Vision 安装器一致）。
DSH_OBSERV_MARK_BEGIN = "# AIVISION-OBSERV-DSH-BEGIN"
DSH_OBSERV_MARK_END = "# AIVISION-OBSERV-DSH-END"
_DSH_PATCH_HEADER = (
    "# Your patch layer for this dsh profile, applied after every bundle layer:\n"
    "# a top-level YAML array of loader patch entries (id-targeted config\n"
    "# overrides, disables, and insert lists; `!!js` expressions allowed).\n"
)

_LOCKS_GUARD = threading.Lock()
_CONFIG_LOCKS: dict[tuple[str, str], threading.Lock] = {}
# aiv 的 selected space 保存在账号 profile 的共享配置里（每个 Linux HOME 一份），
# 因此“登录 → 选空间 → connect”必须按账号 profile 串行，避免不同工作台/用户
# 互相切换空间导致 connect 绑到错误空间。
_ACCOUNT_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_SECRET_PATTERN = re.compile(r"aiv-(?:agent|install)-[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class AiVisionSettings:
    """管理端保存的 AI Vision 接入配置（密码只在内存中用于登录）。"""

    enabled: bool = False
    url: str = ""
    email: str = ""
    password: str = ""
    space_id: str = ""
    collection_mode: str = "full"

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "AiVisionSettings":
        payload = raw if isinstance(raw, dict) else {}
        mode = str(payload.get("collection_mode") or "full").strip().lower()
        return cls(
            enabled=bool(payload.get("enabled")),
            url=str(payload.get("url") or "").strip().rstrip("/"),
            email=str(payload.get("email") or "").strip(),
            password=str(payload.get("password") or ""),
            space_id=str(payload.get("space_id") or "").strip(),
            collection_mode=mode if mode in {"full", "privacy"} else "full",
        )

    @property
    def active(self) -> bool:
        return bool(self.enabled and self.url and self.email and self.password)


def _config_lock(agent: str, config_dir: Path) -> threading.Lock:
    key = (agent, str(config_dir))
    with _LOCKS_GUARD:
        lock = _CONFIG_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CONFIG_LOCKS[key] = lock
        return lock


def _account_lock(home: Path, profile: str) -> threading.Lock:
    key = (str(home), profile)
    with _LOCKS_GUARD:
        lock = _ACCOUNT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ACCOUNT_LOCKS[key] = lock
        return lock


def _marker_path(config_dir: Path, agent: str, block_key: str) -> Path:
    return Path(config_dir) / f"{MARKER_PREFIX}{agent}-{block_key}.json"


def _normalize_space_owner(owner: str) -> str:
    cleaned = re.sub(r"[\s\x00-\x1f\x7f]+", " ", str(owner or "").strip()).strip()
    return cleaned or "default"


def auto_space_name(owner: str) -> str:
    """按归属用户生成确定性 AI Vision 空间名（用于查找复用与首次创建）。"""
    cleaned = _normalize_space_owner(owner)
    name = f"{SPACE_NAME_PREFIX} · {cleaned}"
    if len(name) > SPACE_NAME_MAX_LENGTH:
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
        prefix = f"{SPACE_NAME_PREFIX} · "
        budget = SPACE_NAME_MAX_LENGTH - len(prefix) - len(digest) - 2
        name = f"{prefix}{cleaned[:budget].rstrip()} #{digest}"
    return name


def auto_space_description(owner: str) -> str:
    """自动创建空间时写入的归属说明。"""
    return f"Agent Bridge 工作台自动管理空间（归属：{_normalize_space_owner(owner)}）"


def parse_space_list(output: str) -> list[dict[str, Any]] | None:
    """解析 ``aiv space list`` 的 tabwriter 文本输出。

    CLI 输出不是 JSON：首行为 ``CURRENT / SPACE_ID / NAME / TYPE`` 表头，之后每行
    以 ``*`` 标记当前空间，列之间为至少两个空格（tabwriter 展开）。缺少表头或
    任意一行无法解析时返回 ``None``，让调用方按失败处理而不是误判“无空间”去新建。
    """
    header_seen = False
    spaces: list[dict[str, Any]] = []
    for raw_line in str(output or "").splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if not header_seen:
            columns = line.split()
            if "SPACE_ID" in columns and "NAME" in columns:
                header_seen = True
                continue
            return None
        match = _SPACE_LIST_ROW_RE.match(line)
        if not match:
            return None
        current, space_id, name, space_type = match.groups()
        spaces.append(
            {
                "current": current == "*",
                "id": space_id,
                "name": name.strip(),
                "type": int(space_type),
            }
        )
    return spaces if header_seen else None


def _match_space(
    spaces: list[dict[str, Any]], name: str, *, preferred_id: str = ""
) -> dict[str, Any] | None:
    matches = [space for space in spaces if space.get("name") == name]
    if not matches:
        return None
    if preferred_id:
        for space in matches:
            if space.get("id") == preferred_id:
                return space
    # 并发或历史上出现同名空间时保持确定性选择，避免每次启动在不同空间间抖动。
    return sorted(matches, key=lambda space: str(space.get("id") or ""))[0]


def _safe_tail(text: str, limit: int = 500) -> str:
    """日志尾部：单行、截断并遮蔽形如上报/安装令牌的值。"""
    cleaned = _SECRET_PATTERN.sub("[redacted]", str(text or ""))
    cleaned = " | ".join(line.strip() for line in cleaned.splitlines() if line.strip())
    return cleaned[-limit:]


def _build_env(
    identity: LinuxIdentity, *, agent: str, config_dir: Path, binary_hint: str = ""
) -> dict[str, str]:
    """构造 ``aiv`` 一次性命令环境：目标用户身份、隔离配置目录与优先 PATH。"""
    env = os.environ.copy()
    env["HOME"] = str(identity.home)
    env["USER"] = identity.user
    env["LOGNAME"] = identity.user
    if agent == "dsh":
        env["DSH_HOME"] = str(config_dir)
    elif agent == "pi":
        env["PI_CODING_AGENT_DIR"] = str(config_dir)
    # aiv CLI 官方安装到 ~/.local/bin；宿主 dsh/pi 二进制所在目录也优先。
    path_entries = [str(identity.home / ".local" / "bin")]
    if binary_hint:
        parent = os.path.dirname(binary_hint)
        if parent and parent != ".":
            path_entries.append(parent)
    inherited = env.get("PATH") or os.defpath
    env["PATH"] = os.pathsep.join([*path_entries, inherited])
    return env


def _resolve_aiv_binary(env: dict[str, str], which: Callable[..., str | None]) -> str | None:
    """查找可执行的 aiv CLI；显式路径无效时继续查 PATH，全部缺失返回 None。"""
    configured = os.environ.get(AIV_BIN_ENV, "").strip()
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return configured
    return which("aiv", path=env.get("PATH"))


def _runner_supports_stdin(runner: Callable[..., Any]) -> bool:
    try:
        return "stdin_text" in inspect.signature(runner).parameters
    except (TypeError, ValueError):
        return False


def _run(
    runner: Callable[..., Any],
    *,
    command: list[str],
    env: dict[str, str],
    cwd: Path,
    identity: LinuxIdentity,
    timeout_seconds: float,
    stdin_text: str | None = None,
) -> tuple[RunCommandResult, float]:
    started = time.monotonic()
    if stdin_text is not None:
        if not _runner_supports_stdin(runner):
            raise RuntimeError("当前 launcher 不支持通过 stdin 传递秘密")
        result = runner(
            command=command,
            env=env,
            cwd=cwd,
            identity=identity,
            timeout_seconds=timeout_seconds,
            stdin_text=stdin_text,
        )
    else:
        result = runner(
            command=command,
            env=env,
            cwd=cwd,
            identity=identity,
            timeout_seconds=timeout_seconds,
        )
    return result, time.monotonic() - started


def _pi_package_path(package: Any, config_dir: Path) -> Path | None:
    """解析 Pi ``settings.json.packages`` 条目对应的本地路径（与安装器一致）。"""
    source = package.get("source") if isinstance(package, dict) else package
    if not isinstance(source, str) or not source:
        return None
    path = Path(source).expanduser()
    if not path.is_absolute() and re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", source):
        return None
    return (path if path.is_absolute() else config_dir / path).resolve()


def _telemetry_enabled(config: dict[str, Any], ingest_path: Path) -> bool:
    configured = config.get("ingestConfig")
    if config.get("enableTelemetry") is not True or not isinstance(configured, str):
        return False
    try:
        return Path(configured).expanduser().resolve() == ingest_path.resolve()
    except OSError:
        return False


def _installation_present(agent: str, config_dir: Path, profiles: tuple[str, ...]) -> bool:
    """本地核验 AI Vision 产物与宿主原生登记是否就位（不访问网络）。"""
    config_dir = Path(config_dir)
    managed = config_dir / "aivision" / agent
    installation = safe_files.read_managed_json(managed / "installation.json", label="AI Vision 安装记录")
    ingest = safe_files.read_managed_json(managed / "ingest.json", label="AI Vision 接入凭据")
    if not installation or not ingest:
        return False
    installed = installation.get("installed_path")
    if not isinstance(installed, str) or not installed or not Path(installed).is_dir():
        return False
    if agent == "pi":
        config = safe_files.read_managed_json(config_dir / "observ-pi.json", label="AI Vision Pi 配置")
        if not _telemetry_enabled(config, managed / "ingest.json"):
            return False
        settings = safe_files.read_managed_json(config_dir / "settings.json", label="Pi settings")
        packages = settings.get("packages")
        if not isinstance(packages, list):
            return False
        expected = Path(installed).resolve()
        return any(_pi_package_path(item, config_dir) == expected for item in packages)
    if agent == "dsh":
        config = safe_files.read_managed_json(managed / "observ-dsh.json", label="AI Vision DSH 配置")
        if not _telemetry_enabled(config, managed / "ingest.json"):
            return False
        for profile in profiles:
            text = safe_files.read_text_secure(
                config_dir / "profiles" / profile / "cordis.patch.yml",
                label="DSH profile patch",
            )
            if not text or "observ-dsh" not in text:
                return False
        return True
    return False


def _fingerprint(
    *,
    agent: str,
    block_key: str,
    settings: AiVisionSettings,
    space_id: str,
    profiles: tuple[str, ...],
    aiv_version: str,
    space_mode: str = "explicit",
    space_owner: str = "",
) -> str:
    payload = {
        "schema": MARKER_SCHEMA_VERSION,
        "agent": agent,
        "block": block_key,
        "url": settings.url,
        "email": settings.email,
        # 只用摘要参与指纹，不把密码写入标记文件。
        "password_sha256": hashlib.sha256(settings.password.encode("utf-8")).hexdigest(),
        "space_id": space_id,
        "space_mode": space_mode,
        "space_owner": space_owner,
        "collection_mode": settings.collection_mode,
        "profiles": list(profiles),
        "aiv_version": aiv_version,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _strip_dsh_managed_block(text: str) -> tuple[str, bool]:
    """移除 install-profile 写入的 observ-dsh 托管块；保留其余自定义补丁。"""
    begin = text.find(DSH_OBSERV_MARK_BEGIN)
    end = text.find(DSH_OBSERV_MARK_END)
    if begin < 0 or end < begin:
        return text, False
    updated = text[:begin] + text[end + len(DSH_OBSERV_MARK_END):]
    updated = re.sub(r"\n{3,}", "\n\n", updated)
    body = "\n".join(line for line in updated.splitlines() if not line.startswith("#")).strip()
    if body in {"", "[]"}:
        updated = _DSH_PATCH_HEADER + "\n[]\n"
    return updated, True


def _other_markers_exist(config_dir: Path, agent: str, current: Path) -> bool:
    pattern = f"{MARKER_PREFIX}{agent}-*.json"
    for candidate in config_dir.glob(pattern):
        if candidate != current and not candidate.is_symlink():
            return True
    return False


class AiVisionConnector:
    """按配置把目标配置目录接入 AI Vision（幂等、失败不抛出）。"""

    def __init__(self, *, launcher: Any, which: Callable[..., str | None] | None = None) -> None:
        self._launcher = launcher
        self._which = which

    def sync(
        self,
        settings: AiVisionSettings,
        *,
        agent: str,
        block_key: str,
        identity: LinuxIdentity,
        config_dir: Path,
        profiles: tuple[str, ...] = (),
        binary_hint: str = "",
        label: str = "",
    ) -> bool:
        """同步接入状态；任何失败只记录日志并返回 False，不阻塞宿主启动。"""
        try:
            return self._sync(
                settings,
                agent=agent,
                block_key=block_key,
                identity=identity,
                config_dir=Path(config_dir),
                profiles=tuple(profiles),
                binary_hint=binary_hint,
                label=label,
            )
        except Exception:
            logger.warning(
                "AI Vision 接入准备异常（不阻塞启动）agent=%s user=%s config_dir=%s",
                agent,
                label or identity.user,
                config_dir,
                exc_info=True,
            )
            return False

    def _sync(
        self,
        settings: AiVisionSettings,
        *,
        agent: str,
        block_key: str,
        identity: LinuxIdentity,
        config_dir: Path,
        profiles: tuple[str, ...],
        binary_hint: str,
        label: str,
    ) -> bool:
        if agent not in {"pi", "dsh"}:
            return False
        marker_path = _marker_path(config_dir, agent, block_key)
        with _config_lock(agent, config_dir):
            marker = safe_files.read_managed_json(marker_path, label="AI Vision 接入状态")
            if not settings.enabled or not settings.url:
                if marker:
                    self._cleanup(
                        agent=agent,
                        block_key=block_key,
                        identity=identity,
                        config_dir=config_dir,
                        profiles=profiles,
                        binary_hint=binary_hint,
                        label=label,
                        marker_path=marker_path,
                    )
                return False
            if not settings.email or not settings.password:
                logger.warning(
                    "AI Vision 已启用但缺少登录邮箱或密码，跳过接入 agent=%s user=%s config_dir=%s",
                    agent,
                    label or identity.user,
                    config_dir,
                )
                return False
            runner = getattr(self._launcher, "run_once", None)
            if runner is None:
                from agent_bridge.agent_workspace.launcher import PopenDshLauncher

                runner = PopenDshLauncher().run_once
            env = _build_env(identity, agent=agent, config_dir=config_dir, binary_hint=binary_hint)
            which = self._which or shutil.which
            aiv_bin = _resolve_aiv_binary(env, which)
            if not aiv_bin:
                logger.warning(
                    "未找到可执行的 aiv CLI（已检查 %s、PATH 与目标用户 ~/.local/bin），"
                    "跳过 AI Vision 接入 agent=%s user=%s config_dir=%s（不阻塞启动）",
                    AIV_BIN_ENV,
                    agent,
                    label or identity.user,
                    config_dir,
                )
                return False
            cwd = identity.home if identity.home.is_dir() else config_dir
            version_result, elapsed = _run(
                runner,
                command=[aiv_bin, "--version"],
                env=env,
                cwd=cwd,
                identity=identity,
                timeout_seconds=VERSION_TIMEOUT_SECONDS,
            )
            if version_result.returncode != 0 or version_result.stdout_truncated:
                logger.warning(
                    "aiv CLI 版本检查失败 agent=%s user=%s exit=%s truncated=%s 耗时=%.1fs 输出=%s",
                    agent,
                    label or identity.user,
                    version_result.returncode,
                    version_result.stdout_truncated,
                    elapsed,
                    _safe_tail(version_result.combined_output),
                )
                return False
            version = next(
                (line.strip() for line in version_result.stdout.splitlines() if line.strip()),
                "",
            )
            owner = label or identity.user
            space_mode = "explicit" if settings.space_id else "auto"
            if space_mode == "auto" and str(marker.get("space_mode") or "") == "auto":
                hinted_space_id = str(
                    marker.get("resolved_space_id") or marker.get("space_id") or ""
                )
            else:
                hinted_space_id = ""
            fingerprint = _fingerprint(
                agent=agent,
                block_key=block_key,
                settings=settings,
                space_id=settings.space_id if space_mode == "explicit" else hinted_space_id,
                space_mode=space_mode,
                space_owner=owner,
                profiles=profiles,
                aiv_version=version,
            )
            if marker.get("fingerprint") == fingerprint and _installation_present(agent, config_dir, profiles):
                logger.info(
                    "AI Vision 已接入且配置未变化，跳过 agent=%s user=%s config_dir=%s provider=%s",
                    agent,
                    owner,
                    config_dir,
                    block_key,
                )
                return True
            reason = "配置变化" if marker.get("fingerprint") and marker.get("fingerprint") != fingerprint else "首次接入或登记缺失"
            logger.info(
                "AI Vision 开始接入 agent=%s user=%s config_dir=%s endpoint=%s space=%s "
                "collection_mode=%s profiles=%s reason=%s",
                agent,
                owner,
                config_dir,
                settings.url,
                settings.space_id or f"auto:{auto_space_name(owner)}",
                settings.collection_mode,
                ",".join(profiles) or "-",
                reason,
            )
            # aiv 的 selected space 是账号 profile 级共享状态，登录→选空间→connect
            # 必须串行，避免同一 Linux 用户下不同工作台/用户相互串空间。
            with _account_lock(identity.home, ACCOUNT_PROFILE):
                login_result, login_elapsed = _run(
                    runner,
                    command=[
                        aiv_bin,
                        "auth",
                        "login",
                        "--endpoint",
                        settings.url,
                        "--email",
                        settings.email,
                        "--password-stdin",
                        "--profile",
                        ACCOUNT_PROFILE,
                    ],
                    env=env,
                    cwd=cwd,
                    identity=identity,
                    timeout_seconds=AUTH_TIMEOUT_SECONDS,
                    stdin_text=settings.password + "\n",
                )
                if login_result.returncode != 0:
                    logger.warning(
                        "AI Vision 登录失败 agent=%s user=%s endpoint=%s exit=%s 耗时=%.1fs 输出=%s（下次启动重试）",
                        agent,
                        owner,
                        settings.url,
                        login_result.returncode,
                        login_elapsed,
                        _safe_tail(login_result.combined_output),
                    )
                    return False
                if space_mode == "explicit":
                    space_id = settings.space_id
                    space_name = ""
                else:
                    preferred_id = (
                        str(marker.get("resolved_space_id") or marker.get("space_id") or "")
                        if str(marker.get("space_mode") or "") == "auto"
                        else ""
                    )
                    space_name = auto_space_name(owner)
                    resolved = self._ensure_auto_space(
                        runner,
                        aiv_bin=aiv_bin,
                        env=env,
                        cwd=cwd,
                        identity=identity,
                        agent=agent,
                        owner=owner,
                        label=owner,
                        preferred_id=preferred_id,
                    )
                    if not resolved:
                        return False
                    space_id = resolved
                space_result, space_elapsed = _run(
                    runner,
                    command=[
                        aiv_bin,
                        "space",
                        "use",
                        space_id,
                        "--profile",
                        ACCOUNT_PROFILE,
                    ],
                    env=env,
                    cwd=cwd,
                    identity=identity,
                    timeout_seconds=AUTH_TIMEOUT_SECONDS,
                )
                if space_result.returncode != 0:
                    logger.warning(
                        "AI Vision 选择空间失败 agent=%s user=%s space=%s exit=%s 耗时=%.1fs 输出=%s（下次启动重试）",
                        agent,
                        owner,
                        space_id,
                        space_result.returncode,
                        space_elapsed,
                        _safe_tail(space_result.combined_output),
                    )
                    return False
                connect_command = [
                    aiv_bin,
                    "connect",
                    agent,
                    "--profile",
                    ACCOUNT_PROFILE,
                    "--config-dir",
                    str(config_dir),
                    "--collection-mode",
                    settings.collection_mode,
                ]
                if agent == "dsh":
                    connect_command.extend(["--profiles", ",".join(profiles or ("web",))])
                connect_result, connect_elapsed = _run(
                    runner,
                    command=connect_command,
                    env=env,
                    cwd=cwd,
                    identity=identity,
                    timeout_seconds=CONNECT_TIMEOUT_SECONDS,
                )
                if connect_result.returncode != 0:
                    logger.warning(
                        "AI Vision 接入命令失败 agent=%s user=%s config_dir=%s exit=%s 耗时=%.1fs 输出=%s（下次启动重试）",
                        agent,
                        owner,
                        config_dir,
                        connect_result.returncode,
                        connect_elapsed,
                        _safe_tail(connect_result.combined_output),
                    )
                    return False
            if not _installation_present(agent, config_dir, profiles):
                logger.warning(
                    "AI Vision connect 返回成功但本地登记核验未通过 agent=%s user=%s config_dir=%s（下次启动重试）",
                    agent,
                    owner,
                    config_dir,
                )
                return False
            ingest = safe_files.read_managed_json(
                config_dir / "aivision" / agent / "ingest.json", label="AI Vision 接入凭据"
            )
            recorded_space_id = str(ingest.get("space_id") or space_id)
            if recorded_space_id != space_id:
                logger.warning(
                    "AI Vision 接入凭据空间与所选空间不一致 agent=%s user=%s selected=%s ingest=%s",
                    agent,
                    owner,
                    space_id,
                    recorded_space_id,
                )
            # 最终指纹使用实际选中的空间 ID（自动模式下解析/新建结果也必须入指纹）。
            fingerprint = _fingerprint(
                agent=agent,
                block_key=block_key,
                settings=settings,
                space_id=space_id,
                space_mode=space_mode,
                space_owner=owner,
                profiles=profiles,
                aiv_version=version,
            )
            marker_payload = {
                "schema": MARKER_SCHEMA_VERSION,
                "agent": agent,
                "block_key": block_key,
                "fingerprint": fingerprint,
                "profiles": list(profiles),
                "endpoint": settings.url,
                "space_mode": space_mode,
                "space_owner": owner,
                "space_name": space_name,
                "space_id": recorded_space_id,
                "resolved_space_id": space_id,
                "agent_uuid": str(ingest.get("agent_uuid") or ""),
                "collection_mode": settings.collection_mode,
                "aiv_version": version,
                "connected_at": utc_iso(),
            }
            safe_files.write_managed_json_atomic(
                marker_path,
                marker_payload,
                uid=identity.uid,
                gid=identity.gid,
                label="AI Vision 接入状态",
            )
            logger.info(
                "AI Vision 接入完成 agent=%s user=%s config_dir=%s endpoint=%s agent_uuid=%s "
                "space_id=%s space_mode=%s space_name=%s profiles=%s 耗时=%.1fs",
                agent,
                owner,
                config_dir,
                settings.url,
                marker_payload["agent_uuid"] or "-",
                marker_payload["space_id"] or "-",
                space_mode,
                space_name or "-",
                ",".join(profiles) or "-",
                connect_elapsed,
            )
            return True

    def _list_spaces(
        self,
        runner: Callable[..., Any],
        *,
        aiv_bin: str,
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
        agent: str,
        owner: str,
    ) -> list[dict[str, Any]] | None:
        """执行 ``aiv space list``；失败或输出无法解析时记录告警并返回 None。"""
        result, elapsed = _run(
            runner,
            command=[aiv_bin, "space", "list", "--profile", ACCOUNT_PROFILE],
            env=env,
            cwd=cwd,
            identity=identity,
            timeout_seconds=AUTH_TIMEOUT_SECONDS,
        )
        # 结构化解析只消费完整 stdout；截断输出按失败处理，不能把残缺表当作全量空间列表。
        spaces = (
            parse_space_list(result.stdout)
            if result.returncode == 0 and not result.stdout_truncated
            else None
        )
        if spaces is None:
            logger.warning(
                "AI Vision 空间列表读取或解析失败 agent=%s user=%s exit=%s truncated=%s 耗时=%.1fs 输出=%s（下次启动重试）",
                agent,
                owner,
                result.returncode,
                result.stdout_truncated,
                elapsed,
                _safe_tail(result.combined_output),
            )
        return spaces

    def _ensure_auto_space(
        self,
        runner: Callable[..., Any],
        *,
        aiv_bin: str,
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
        agent: str,
        owner: str,
        label: str,
        preferred_id: str = "",
    ) -> str | None:
        """按归属用户确定性空间名查找并复用；不存在时新建并返回 space id。"""
        name = auto_space_name(owner)
        spaces = self._list_spaces(
            runner, aiv_bin=aiv_bin, env=env, cwd=cwd, identity=identity, agent=agent, owner=label
        )
        if spaces is None:
            return None
        existing = _match_space(spaces, name, preferred_id=preferred_id)
        if existing is not None:
            logger.info(
                "AI Vision 复用已有自动空间 agent=%s user=%s space_id=%s space_name=%s",
                agent,
                label,
                existing["id"],
                name,
            )
            return str(existing["id"])
        description = auto_space_description(owner)
        create_result, create_elapsed = _run(
            runner,
            command=[
                aiv_bin,
                "space",
                "create",
                "--name",
                name,
                "--description",
                description,
                "--profile",
                ACCOUNT_PROFILE,
            ],
            env=env,
            cwd=cwd,
            identity=identity,
            timeout_seconds=AUTH_TIMEOUT_SECONDS,
        )
        if create_result.returncode == 0 and not create_result.stdout_truncated:
            matched = _SPACE_CREATED_RE.search(create_result.stdout)
            if matched:
                created_id = matched.group(1)
                logger.info(
                    "AI Vision 已自动新建空间 agent=%s user=%s space_id=%s space_name=%s 耗时=%.1fs",
                    agent,
                    label,
                    created_id,
                    name,
                    create_elapsed,
                )
                return created_id
            logger.warning(
                "AI Vision 自动新建空间输出无法解析，重新查询空间列表 agent=%s user=%s space_name=%s 输出=%s",
                agent,
                label,
                name,
                _safe_tail(create_result.combined_output),
            )
        else:
            logger.warning(
                "AI Vision 自动新建空间失败，重新查询是否已存在 agent=%s user=%s space_name=%s exit=%s truncated=%s 耗时=%.1fs 输出=%s",
                agent,
                label,
                name,
                create_result.returncode,
                create_result.stdout_truncated,
                create_elapsed,
                _safe_tail(create_result.combined_output),
            )
        spaces = self._list_spaces(
            runner, aiv_bin=aiv_bin, env=env, cwd=cwd, identity=identity, agent=agent, owner=label
        )
        if spaces is None:
            return None
        existing = _match_space(spaces, name, preferred_id=preferred_id)
        if existing is not None:
            logger.info(
                "AI Vision 自动空间已存在（创建失败或输出异常后核对成功）agent=%s user=%s space_id=%s space_name=%s",
                agent,
                label,
                existing["id"],
                name,
            )
            return str(existing["id"])
        logger.warning(
            "AI Vision 自动空间创建后仍未找到，下次启动重试 agent=%s user=%s space_name=%s",
            agent,
            label,
            name,
        )
        return None

    def _cleanup(
        self,
        *,
        agent: str,
        block_key: str,
        identity: LinuxIdentity,
        config_dir: Path,
        profiles: tuple[str, ...],
        binary_hint: str,
        label: str,
        marker_path: Path,
    ) -> None:
        """停用 AI Vision：只移除托管的原生登记与托管文件，保留用户其他配置。"""
        logger.info(
            "AI Vision 已停用，移除托管接入登记 agent=%s user=%s config_dir=%s",
            agent,
            label or identity.user,
            config_dir,
        )
        if agent == "pi":
            self._cleanup_pi(identity=identity, config_dir=config_dir)
        elif agent == "dsh":
            self._cleanup_dsh(
                identity=identity,
                config_dir=config_dir,
                profiles=profiles or (block_key,),
                binary_hint=binary_hint,
                label=label,
            )
        safe_files.unlink_if_exists(marker_path, label="AI Vision 接入状态")
        if not _other_markers_exist(config_dir, agent, marker_path):
            self._remove_managed_dir(config_dir, agent, label=label)

    def _cleanup_pi(self, *, identity: LinuxIdentity, config_dir: Path) -> None:
        settings_path = config_dir / "settings.json"
        if settings_path.exists() and not settings_path.is_symlink():
            payload = safe_files.read_managed_json(settings_path, label="Pi settings")
            packages = payload.get("packages")
            if isinstance(packages, list):
                versions_dir = (config_dir / "aivision" / "pi" / "versions").resolve()
                kept: list[Any] = []
                removed = 0
                for item in packages:
                    resolved = _pi_package_path(item, config_dir)
                    if resolved is not None and resolved.is_relative_to(versions_dir):
                        removed += 1
                        continue
                    kept.append(item)
                if removed:
                    payload["packages"] = kept
                    safe_files.write_managed_json_atomic(
                        settings_path,
                        payload,
                        uid=identity.uid,
                        gid=identity.gid,
                        label="Pi settings",
                    )
                    logger.info(
                        "AI Vision 已从 Pi settings.json 移除托管包条目 path=%s count=%d",
                        settings_path,
                        removed,
                    )
        safe_files.unlink_if_exists(config_dir / "observ-pi.json", label="AI Vision Pi 配置")

    def _cleanup_dsh(
        self,
        *,
        identity: LinuxIdentity,
        config_dir: Path,
        profiles: tuple[str, ...],
        binary_hint: str,
        label: str,
    ) -> None:
        env = _build_env(identity, agent="dsh", config_dir=config_dir, binary_hint=binary_hint)
        dsh_bin: str | None = binary_hint or None
        if dsh_bin and not os.path.isabs(dsh_bin):
            dsh_bin = (self._which or shutil.which)("dsh", path=env.get("PATH"))
        elif dsh_bin and not (os.path.isfile(dsh_bin) and os.access(dsh_bin, os.X_OK)):
            dsh_bin = None
        runner = getattr(self._launcher, "run_once", None)
        cwd = identity.home if identity.home.is_dir() else config_dir
        for profile in profiles:
            patch = config_dir / "profiles" / profile / "cordis.patch.yml"
            text = safe_files.read_text_secure(patch, label="DSH profile patch")
            if text is not None:
                updated, changed = _strip_dsh_managed_block(text)
                if changed:
                    safe_files.write_text_secure(
                        patch,
                        updated,
                        uid=identity.uid,
                        gid=identity.gid,
                        label="DSH profile patch",
                    )
                    logger.info("AI Vision 已移除 DSH profile 托管块 path=%s", patch)
            if runner is None or not dsh_bin:
                continue
            try:
                cleanup_result, elapsed = _run(
                    runner,
                    command=[dsh_bin, "plugin", "--profile", profile, "remove", "observ-dsh"],
                    env=env,
                    cwd=cwd,
                    identity=identity,
                    timeout_seconds=CLEANUP_TIMEOUT_SECONDS,
                )
                if cleanup_result.returncode != 0:
                    logger.warning(
                        "AI Vision 移除 DSH profile 插件失败（托管块已清理）user=%s profile=%s exit=%s 耗时=%.1fs 输出=%s",
                        label or identity.user,
                        profile,
                        cleanup_result.returncode,
                        elapsed,
                        _safe_tail(cleanup_result.combined_output),
                    )
            except Exception:
                logger.warning(
                    "AI Vision 移除 DSH profile 插件异常（托管块已清理）user=%s profile=%s",
                    label or identity.user,
                    profile,
                    exc_info=True,
                )

    @staticmethod
    def _remove_managed_dir(config_dir: Path, agent: str, *, label: str) -> None:
        """删除托管目录 ``aivision/<agent>``；拒绝跟随或删除软链路径。"""
        parent = config_dir / "aivision"
        managed = parent / agent
        if parent.is_symlink() or managed.is_symlink():
            logger.warning(
                "AI Vision 托管目录是软链，跳过清理 user=%s path=%s",
                label or "-",
                managed,
            )
            return
        try:
            if managed.is_dir():
                shutil.rmtree(managed)
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            logger.warning(
                "AI Vision 托管目录清理失败 user=%s path=%s", label or "-", managed, exc_info=True
            )


def ensure_ai_vision(
    settings: dict[str, Any] | AiVisionSettings | None,
    *,
    agent: str,
    block_key: str,
    identity: LinuxIdentity,
    config_dir: Path,
    profiles: tuple[str, ...] = (),
    launcher: Any = None,
    binary_hint: str = "",
    label: str = "",
) -> bool:
    """跨 Agent 的统一入口：按管理配置准备指定配置目录的 AI Vision 接入。"""
    resolved = settings if isinstance(settings, AiVisionSettings) else AiVisionSettings.from_dict(settings)
    return AiVisionConnector(launcher=launcher).sync(
        resolved,
        agent=agent,
        block_key=block_key,
        identity=identity,
        config_dir=config_dir,
        profiles=profiles,
        binary_hint=binary_hint,
        label=label,
    )


def ensure_for_configs(
    *,
    configs: Any,
    launcher: Any,
    agent: str,
    block_key: str,
    identity: LinuxIdentity,
    config_dir: Path,
    profiles: tuple[str, ...] = (),
    binary_hint: str = "",
    label: str = "",
) -> bool:
    """从配置服务读取 AI Vision 配置并执行准备；配置服务不支持时静默跳过。"""
    getter = getattr(configs, "ai_vision_config_for_runtime", None)
    if not callable(getter):
        return False
    raw = getter()
    if not isinstance(raw, dict):
        return False
    return ensure_ai_vision(
        raw,
        agent=agent,
        block_key=block_key,
        identity=identity,
        config_dir=config_dir,
        profiles=profiles,
        launcher=launcher,
        binary_hint=binary_hint,
        label=label,
    )
