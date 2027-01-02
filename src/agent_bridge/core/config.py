from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import ssl
import stat
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path


logger = logging.getLogger(__name__)

DEFAULT_ROOT = Path("/root/agent-bridge")
ROOT_ENV_VAR = "AGENT_BRIDGE_ROOT"
USER_ENV_VAR = "AGENT_BRIDGE_USER"


def default_root() -> Path:
    raw = os.environ.get(ROOT_ENV_VAR)
    return Path(raw).expanduser() if raw else DEFAULT_ROOT


def default_user(fallback: str = "root") -> str:
    return os.environ.get(USER_ENV_VAR, fallback)


@dataclass(frozen=True)
class AgentBridgePaths:
    root: Path
    config_dir: Path
    data_dir: Path
    logs_dir: Path
    run_dir: Path
    db_path: Path
    log_db_path: Path
    ledger_db_path: Path
    archive_dir: Path
    mock_backend_dir: Path
    server_config_path: Path
    server_log_path: Path
    server_pid_path: Path
    retrieval_probe_session_cache_dir: Path
    artifact_search_cache_dir: Path
    dashboard_overview_cache_dir: Path

    @classmethod
    def from_root(cls, root: Path | None = None) -> "AgentBridgePaths":
        root = root or default_root()
        return cls(
            root=root,
            config_dir=root / "config",
            data_dir=root / "data",
            logs_dir=root / "logs",
            run_dir=root / "run",
            db_path=root / "data" / "agent-bridge.db",
            log_db_path=root / "data" / "agent-bridge-logs.db",
            ledger_db_path=root / "data" / "agent-bridge-ledgers.db",
            archive_dir=root / "data" / "archive",
            mock_backend_dir=root / "data" / "backend" / "mock",
            server_config_path=root / "config" / "server.toml",
            server_log_path=root / "logs" / "server.log",
            server_pid_path=root / "run" / "server.pid",
            retrieval_probe_session_cache_dir=root / "data" / "retrieval-probe-sessions",
            artifact_search_cache_dir=root / "data" / "artifact-search-cache",
            dashboard_overview_cache_dir=root / "data" / "dashboard-overview-cache",
        )

    @property
    def repos_dir(self) -> Path:
        return self.root / "repos"

    @property
    def plugins_dir(self) -> Path:
        return self.root / "plugins"

    @property
    def profiles_dir(self) -> Path:
        return self.root / "profiles"


DEFAULT_SERVER_HOST = "127.0.0.1"
DEFAULT_SERVER_PORT = 8765
DEFAULT_LOCAL_SERVER_URL = f"http://{DEFAULT_SERVER_HOST}:{DEFAULT_SERVER_PORT}"
_WILDCARD_SERVER_HOSTS = {"", "0.0.0.0", "::", "[::]"}


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int
    admins: set[str]
    default_backend: str | None = None
    #: 监听模式：``http``（默认，纯 HTTP）或 ``https``（同端口直接 TLS）。
    #: 两种模式互斥，一次只监听一个端口，不做双端口或自动跳转。
    mode: str = "http"
    #: https 模式必填的 PEM 证书链与私钥路径；加载时已解析为绝对路径。
    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None

    @property
    def is_https(self) -> bool:
        return self.mode == "https"

    @property
    def scheme(self) -> str:
        return "https" if self.is_https else "http"

    def base_url(self, *, host: str | None = None) -> str:
        target = self.host if host is None else host
        if ":" in target and not target.startswith("["):
            target = f"[{target}]"
        return f"{self.scheme}://{target}:{self.port}"


def load_identity_config(paths: AgentBridgePaths):
    """读取内部 SSO 与 CLI 身份入口配置。"""
    from agent_bridge.access_control.identity import IdentityConfig

    ensure_directories(paths)
    if not paths.server_config_path.exists():
        load_server_config(paths)
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    identity = raw.get("identity", {})
    return IdentityConfig(
        sso_secret=str(identity.get("sso_secret", "")),
        sso_algorithm=str(identity.get("sso_algorithm", "HS256")),
        user_id_claim=str(identity.get("user_id_claim", "user_id")),
        user_name_claim=str(identity.get("user_name_claim", "user_name")),
        cookie_name=str(identity.get("cookie_name", "agent_bridge_sso")),
        cookie_secure=bool(identity.get("cookie_secure", False)),
        allow_cli_header=bool(identity.get("allow_cli_header", True)),
    )


@dataclass(frozen=True)
class LoggingConfig:
    """日志配置（server.toml 的 ``[logging]`` 段），所有字段都有默认值。

    由 :func:`load_logging_config` 在启动期读取一次；修改后需重启服务生效
    （日志 sink 不做每请求热重载，避免 sink 频繁重建）。
    """

    level: str = "INFO"  # DEBUG / INFO / WARNING / ERROR
    console: bool = True  # 同时输出到 stderr（服务子进程下进 server.log）
    rotation_size_mb: int = 100  # 单个分卷大小上限，超过即轮转
    retention_days: int = 90  # 分卷保留天数
    retention_max_bytes: int = 5 * 1024 ** 3  # 5 GiB；分卷累计容量上限
    compression: str = "zip"  # 旧分卷压缩格式
    # uvicorn 访问日志：all（每条请求）/ errors_only（仅 4xx5xx，默认）/ off（全关）
    access_log: str = "errors_only"
    # httpx 每请求转发日志级别；默认 WARNING 以屏蔽 dashboard 代理等「纯转发 200」噪音，
    # 仍保留超时 / 连接失败等告警
    httpx_log_level: str = "WARNING"

    @property
    def rotation(self) -> str:
        """loguru ``rotation`` 字符串。"""
        return f"{self.rotation_size_mb} MB"


@dataclass(frozen=True)
class BackendConfig:
    slug: str
    backend_type: str
    base_url: str | None = None
    api_key: str | None = None
    timeout: int = 120
    embedding_model_id: str | None = None
    summary_model_id: str | None = None
    rerank_model_id: str | None = None


@dataclass(frozen=True)
class AgentBackendConfig:
    slug: str
    agent_type: str
    model: str | None = None
    command: str | None = None
    # 思考力度按后端透传给具体 Coding Agent（opencode variant /
    # codex model_reasoning_effort / pi --thinking）；留空表示完全使用各 CLI 默认。
    # dsh 的托管供应商路由当前不暴露 reasoning effort，配置该字段会被拒绝。
    effort: str | None = None


@dataclass(frozen=True)
class AgentRuntimeConfig:
    default_backend: str = "dsh"
    backends: tuple[AgentBackendConfig, ...] = ()
    migration_warnings: tuple[str, ...] = ()
    retired_backends: tuple[str, ...] = ()


def ensure_directories(paths: AgentBridgePaths) -> None:
    for directory in (
        paths.config_dir,
        paths.data_dir,
        paths.archive_dir,
        paths.retrieval_probe_session_cache_dir,
        paths.artifact_search_cache_dir,
        paths.dashboard_overview_cache_dir,
        paths.mock_backend_dir,
        paths.repos_dir,
        paths.plugins_dir,
        paths.profiles_dir,
        paths.logs_dir,
        paths.run_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)


def migrate_legacy_database_filename(paths: AgentBridgePaths) -> bool:
    """把历史 ``wiki.db`` 安全复制为新的主库文件名。

    SQLite backup 会包含仍处于 WAL 中的已提交内容，不能用普通文件移动替代。
    保留旧文件作为升级回退副本；服务只使用新的 ``agent-bridge.db``。
    """
    legacy_path = paths.data_dir / "wiki.db"
    if paths.db_path.exists() or not legacy_path.exists():
        return False
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    temporary_path = paths.db_path.with_suffix(".db.migrating")
    temporary_path.unlink(missing_ok=True)
    source = sqlite3.connect(legacy_path)
    target = sqlite3.connect(temporary_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    temporary_path.replace(paths.db_path)
    return True


def load_server_config(paths: AgentBridgePaths) -> ServerConfig:
    ensure_directories(paths)
    if not paths.server_config_path.exists():
        admin = default_user()
        paths.server_config_path.write_text(
            f"host = \"127.0.0.1\"\n"
            f"port = 8765\n"
            f"admins = [{json.dumps(admin)}]\n"
            f"\n"
            f"# mode = \"http\"                   # 监听模式：\"http\"（默认）或 \"https\"；一次只监听一个端口\n"
            f"# ssl_certfile = \"\"               # https 模式必填：PEM 证书（可含中间证书链）\n"
            f"# ssl_keyfile = \"\"                # https 模式必填：PEM 私钥（建议权限 0600）\n"
            f"\n"
            f"# [identity]  # 内部统一登录与 CLI 身份入口\n"
            f"# sso_secret = \"\"                # SSO JWT 校验密钥；Web 登录启用时必填\n"
            f"# sso_algorithm = \"HS256\"        # 与总账户系统签发算法一致\n"
            f"# user_id_claim = \"user_id\"       # 稳定用户 ID 字段\n"
            f"# user_name_claim = \"user_name\"   # 展示名称字段\n"
            f"# cookie_name = \"agent_bridge_sso\"\n"
            f"# cookie_secure = false             # HTTPS 部署时设为 true\n"
            f"# allow_cli_header = true           # 允许内部 CLI 传 Linux 用户名\n"
            f"\n"
            f"# [logging]  # 日志配置（取消注释并按需修改；改后需重启服务生效）\n"
            f"# level = \"INFO\"                   # DEBUG/INFO/WARNING/ERROR\n"
            f"# console = true                   # 同时输出到 stderr（进 server.log）\n"
            f"# rotation_size_mb = 100           # 单分卷大小上限，超过即轮转\n"
            f"# retention_days = 90              # 分卷保留天数\n"
            f"# retention_max_bytes = \"5 GiB\"    # 分卷累计容量上限（KB/MB/GB/KiB/MiB/GiB）\n"
            f"# compression = \"zip\"              # 旧分卷压缩格式\n"
            f"# access_log = \"errors_only\"       # uvicorn 访问日志：all/errors_only(仅4xx5xx)/off\n"
            f"# httpx_log_level = \"WARNING\"      # httpx 转发日志级别（WARNING 屏蔽纯转发 200 噪音）\n",
            encoding="utf-8",
        )
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    admins = {str(item) for item in raw.get("admins", ["root"])}
    mode = _parse_server_mode(raw)
    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None
    if mode == "https":
        config_dir = paths.server_config_path.parent
        raw_certfile = raw.get("ssl_certfile")
        raw_keyfile = raw.get("ssl_keyfile")
        # 先校验两个字段都已配置，避免只缺一个时先报另一个文件不存在。
        _ensure_tls_field_configured(raw_certfile, field="ssl_certfile")
        _ensure_tls_field_configured(raw_keyfile, field="ssl_keyfile")
        ssl_certfile, cert_sig = _resolve_tls_file(
            raw_certfile, field="ssl_certfile", config_dir=config_dir
        )
        ssl_keyfile, key_sig = _resolve_tls_file(
            raw_keyfile, field="ssl_keyfile", config_dir=config_dir
        )
        _validate_tls_cert_pair(ssl_certfile, cert_sig, ssl_keyfile, key_sig)
    return ServerConfig(
        host=str(raw.get("host", DEFAULT_SERVER_HOST)),
        port=int(raw.get("port", DEFAULT_SERVER_PORT)),
        admins=admins,
        default_backend=raw.get("default_backend"),
        mode=mode,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )


def load_server_admins(paths: AgentBridgePaths) -> set[str]:
    """仅读取 ``admins`` 列表（供每请求动态刷新使用，不重复校验 TLS 文件）。"""
    if not paths.server_config_path.exists():
        return load_server_config(paths).admins
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    return {str(item) for item in raw.get("admins", ["root"])}


def _parse_server_mode(raw: dict) -> str:
    raw_mode = raw.get("mode", "http")
    if not isinstance(raw_mode, str):
        raise ValueError('server.toml 的 mode 必须是字符串 "http" 或 "https"')
    mode = raw_mode.strip().lower()
    if mode not in {"http", "https"}:
        raise ValueError(f'server.toml 的 mode 必须是 "http" 或 "https"（当前: {raw_mode!r}）')
    return mode


def _ensure_tls_field_configured(raw: object, *, field: str) -> None:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            f'server.toml 的 mode = "https" 时必须配置 {field}（PEM 文件路径）'
        )


def _resolve_tls_file(raw: object, *, field: str, config_dir: Path) -> tuple[str, tuple[int, int]]:
    _ensure_tls_field_configured(raw, field=field)
    assert isinstance(raw, str)
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = config_dir / candidate
    try:
        resolved = candidate.resolve(strict=False)
        info = resolved.stat()
    except FileNotFoundError as exc:
        raise ValueError(f"https 模式 {field} 文件不存在: {candidate}") from exc
    except OSError as exc:
        raise ValueError(f"https 模式 {field} 文件不可读: {candidate}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"https 模式 {field} 不是普通文件: {resolved}")
    if stat.S_IMODE(info.st_mode) & 0o444 == 0:
        raise ValueError(f"https 模式 {field} 文件不可读（无读取权限）: {resolved}")
    try:
        with resolved.open("rb") as handle:
            handle.read(1)
    except OSError as exc:
        raise ValueError(f"https 模式 {field} 文件不可读: {resolved}: {exc}") from exc
    return str(resolved), (info.st_mtime_ns, info.st_size)


_VALIDATED_TLS_PAIRS: dict[tuple[str, int, int, str, int, int], None] = {}


def _validate_tls_cert_pair(
    certfile: str,
    cert_sig: tuple[int, int],
    keyfile: str,
    key_sig: tuple[int, int],
) -> None:
    """用 OpenSSL 实际加载证书链与私钥，提前发现格式错误或不匹配。"""
    cache_key = (certfile, cert_sig[0], cert_sig[1], keyfile, key_sig[0], key_sig[1])
    if cache_key in _VALIDATED_TLS_PAIRS:
        return
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    except (ssl.SSLError, OSError, ValueError) as exc:
        raise ValueError(
            "https 模式证书或私钥格式非法（或证书与私钥不匹配）: "
            f"cert={certfile} key={keyfile}: {exc}"
        ) from exc
    if len(_VALIDATED_TLS_PAIRS) >= 32:
        _VALIDATED_TLS_PAIRS.clear()
    _VALIDATED_TLS_PAIRS[cache_key] = None


def _server_config_path_exists(path: Path) -> bool:
    """判断 ``server.toml`` 是否存在；无法访问的父目录按「未配置」处理。

    非 root 用户运行 CLI 时默认根目录 ``/root/agent-bridge`` 的父目录通常不可访问，
    ``Path.is_file()`` 会抛出 ``PermissionError``；这里只把路径探测的访问错误视为
    缺省配置，让 CLI 回落到默认本机地址。已存在但内容非法的配置仍由
    :func:`load_server_config` 抛出，不得被吞掉。
    """
    try:
        return path.is_file()
    except OSError:
        return False


def load_optional_server_config(paths: AgentBridgePaths | None = None) -> ServerConfig | None:
    resolved = paths or AgentBridgePaths.from_root()
    if not _server_config_path_exists(resolved.server_config_path):
        return None
    return load_server_config(resolved)


def local_server_ssl_context(config: ServerConfig) -> ssl.SSLContext | None:
    """HTTPS 模式下本机自访问使用的校验上下文。

    仅用于 CLI/Hook 经 server.toml 推导出的本机自访问地址：信任该 server.toml 配置的
    ``ssl_certfile``，并关闭主机名校验以兼容 ``127.0.0.1`` 访问部署在域名证书下的场景；
    HTTP 模式返回 ``None``（保持 httpx 默认校验）。外部请求与显式 ``--url`` 不受影响。
    """
    if not config.is_https:
        return None
    if not config.ssl_certfile:
        raise ValueError("https 模式缺少 ssl_certfile")
    context = ssl.create_default_context()
    if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cafile=config.ssl_certfile)
    context.check_hostname = False
    return context


def local_server_target(paths: AgentBridgePaths | None = None) -> tuple[str, ssl.SSLContext | None]:
    """本机自访问目标（base URL + 可选 TLS 校验上下文），按 server.toml 模式和端口解析。"""
    config = load_optional_server_config(paths)
    if config is None:
        return DEFAULT_LOCAL_SERVER_URL, None
    host = "127.0.0.1" if config.host in _WILDCARD_SERVER_HOSTS else config.host
    return config.base_url(host=host), local_server_ssl_context(config)


def local_server_base_url(paths: AgentBridgePaths | None = None) -> str:
    base_url, _verify = local_server_target(paths)
    return base_url


def local_mcp_url(paths: AgentBridgePaths | None = None) -> str:
    return f"{local_server_base_url(paths)}/mcp"


#: HTTPS 直连模式下为受管子进程注入的证书信任环境变量。
#:
#: - ``NODE_EXTRA_CA_CERTS``：Node/DSH/Pi MCP 客户端使用，**追加**信任到内置根库；
#: - ``SSL_CERT_FILE``：Python/OpenSSL、curl、Codex 等读取，**替代**默认 CA 包；
#: - ``REQUESTS_CA_BUNDLE``：requests 库读取，**替代**默认 CA 包。
#:
#: 三项都指向 Agent Bridge 写入的受管合并 CA 包（系统/公共根 CA + ``ssl_certfile``），
#: 既让本机服务器证书生效，也保留公共/常规 HTTPS 的系统根信任。绝不设置
#: ``NODE_TLS_REJECT_UNAUTHORIZED=0`` 等关闭校验的开关。
MANAGED_SUBPROCESS_CA_ENV_VARS = (
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)
MANAGED_CA_BUNDLE_FILENAME = ".agent-bridge-ca-bundle.pem"

_SYSTEM_CA_BUNDLE_CACHE: dict[tuple[str, int, int], tuple[str, ...]] = {}
_SYSTEM_CA_DIRECTORY_CACHE: dict[tuple[str, int], tuple[str, ...]] = {}
_PEM_CERTIFICATE_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL
)
# capath / SSL_CERT_DIR 目录枚举上限：避免误指向巨型目录时拖慢启动或占用过多内存。
_MAX_CA_DIRECTORY_ENTRIES = 512
_MAX_CA_DIRECTORY_FILE_BYTES = 1024 * 1024
_MAX_CA_DIRECTORY_TOTAL_BYTES = 4 * 1024 * 1024


def _pem_certificate_blocks(text: str) -> tuple[str, ...]:
    return tuple(
        block.strip() for block in _PEM_CERTIFICATE_RE.findall(text) if block.strip()
    )


def _read_ca_file_certificates(
    candidate: Path, *, max_bytes: int | None = None
) -> tuple[str, ...] | None:
    try:
        info = candidate.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        if max_bytes is not None and info.st_size > max_bytes:
            return None
        cache_key = (str(candidate), info.st_mtime_ns, info.st_size)
        cached = _SYSTEM_CA_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached
        text = candidate.read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    blocks = _pem_certificate_blocks(text)
    if not blocks:
        return None
    if len(_SYSTEM_CA_BUNDLE_CACHE) >= 16:
        _SYSTEM_CA_BUNDLE_CACHE.clear()
    _SYSTEM_CA_BUNDLE_CACHE[cache_key] = blocks
    return blocks


def _read_ca_directory_certificates(directory: Path) -> tuple[str, ...]:
    """枚举 capath / SSL_CERT_DIR 目录中的 PEM 证书（限制条目数、单文件与总大小）。"""
    try:
        dir_info = directory.stat()
    except OSError:
        return ()
    if not stat.S_ISDIR(dir_info.st_mode):
        return ()
    dir_cache_key = (str(directory), dir_info.st_mtime_ns)
    cached = _SYSTEM_CA_DIRECTORY_CACHE.get(dir_cache_key)
    if cached is not None:
        return cached
    blocks: list[str] = []
    seen: set[str] = set()
    entries_seen = 0
    total_bytes = 0
    truncated = False
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if entries_seen >= _MAX_CA_DIRECTORY_ENTRIES:
                    truncated = True
                    break
                entries_seen += 1
                try:
                    if not entry.is_file(follow_symlinks=True):
                        continue
                    size = entry.stat(follow_symlinks=True).st_size
                except OSError:
                    continue
                if size > _MAX_CA_DIRECTORY_FILE_BYTES:
                    truncated = True
                    continue
                if total_bytes + size > _MAX_CA_DIRECTORY_TOTAL_BYTES:
                    truncated = True
                    break
                total_bytes += size
                certs = _read_ca_file_certificates(
                    Path(entry.path), max_bytes=_MAX_CA_DIRECTORY_FILE_BYTES
                )
                if not certs:
                    continue
                for block in certs:
                    if block not in seen:
                        seen.add(block)
                        blocks.append(block)
    except OSError as exc:
        logger.warning(
            "系统 CA capath 目录不可读，已跳过 path=%s 原因=%s", directory, exc
        )
        return ()
    if entries_seen and not blocks:
        logger.warning(
            "系统 CA capath 目录非空但未读取到有效 PEM 证书，可能被忽略 path=%s entries=%d",
            directory,
            entries_seen,
        )
    if truncated:
        logger.warning(
            "系统 CA capath 目录枚举达到限制已截断，部分根证书可能未纳入合并包 path=%s "
            "limit_entries=%s limit_file_bytes=%s limit_total_bytes=%s",
            directory,
            _MAX_CA_DIRECTORY_ENTRIES,
            _MAX_CA_DIRECTORY_FILE_BYTES,
            _MAX_CA_DIRECTORY_TOTAL_BYTES,
        )
    result = tuple(blocks)
    if len(_SYSTEM_CA_DIRECTORY_CACHE) >= 16:
        _SYSTEM_CA_DIRECTORY_CACHE.clear()
    _SYSTEM_CA_DIRECTORY_CACHE[dir_cache_key] = result
    return result


def _append_unique_path(candidates: list[Path], raw: object) -> None:
    text = str(raw or "").strip()
    if not text:
        return
    candidate = Path(text).expanduser()
    if candidate not in candidates:
        candidates.append(candidate)


def system_ca_bundle_pem(env: Mapping[str, str] | None = None) -> str:
    """读取系统/公共根 CA PEM（CA 文件、capath/SSL_CERT_DIR 目录 + certifi，按证书去重）。"""
    caller_env = os.environ if env is None else env
    verify = ssl.get_default_verify_paths()
    file_candidates: list[Path] = []
    for raw in (verify.cafile, verify.openssl_cafile):
        _append_unique_path(file_candidates, raw)
    for raw in str(caller_env.get("SSL_CERT_FILE") or "").split(os.pathsep):
        _append_unique_path(file_candidates, raw)
    dir_candidates: list[Path] = []
    for raw in (verify.capath, verify.openssl_capath):
        _append_unique_path(dir_candidates, raw)
    for raw in str(caller_env.get("SSL_CERT_DIR") or "").split(os.pathsep):
        _append_unique_path(dir_candidates, raw)
    try:
        import certifi  # type: ignore[import-not-found]

        _append_unique_path(file_candidates, certifi.where())
    except Exception:
        pass
    unique_blocks: list[str] = []
    seen: set[str] = set()
    for candidate in file_candidates:
        blocks = _read_ca_file_certificates(candidate)
        if not blocks:
            continue
        for block in blocks:
            if block not in seen:
                seen.add(block)
                unique_blocks.append(block)
    for directory in dir_candidates:
        blocks = _read_ca_directory_certificates(directory)
        for block in blocks:
            if block not in seen:
                seen.add(block)
                unique_blocks.append(block)
    if not unique_blocks:
        logger.warning(
            "未能读取系统/公共根 CA（cafile=%s capath=%s），外部 HTTPS 替代信任不可用",
            verify.cafile or "-",
            verify.capath or "-",
        )
        return ""
    return "\n".join(unique_blocks) + "\n"


def _build_managed_ca_bundle_text(
    certfile: str, *, env: Mapping[str, str] | None = None
) -> tuple[str, bool]:
    """生成合并 PEM（只提取 CERTIFICATE 块，系统/公共根 + 服务器证书，去重）。

    返回 ``(text, has_system_roots)``；证书文件里的私钥/注释等非证书内容不会
    被复制到目标用户可读的合并包中。
    """
    raw_cert = Path(certfile).read_text(encoding="utf-8", errors="replace")
    server_blocks = _pem_certificate_blocks(raw_cert)
    if not server_blocks:
        raise ValueError(f"ssl_certfile 未包含 PEM CERTIFICATE 块: {certfile}")
    system_blocks = _pem_certificate_blocks(system_ca_bundle_pem(env))
    unique_blocks: list[str] = []
    seen: set[str] = set()
    for block in (*system_blocks, *server_blocks):
        if block not in seen:
            seen.add(block)
            unique_blocks.append(block)
    return "\n".join(unique_blocks) + "\n", bool(system_blocks)


def _mode_allows(info: os.stat_result, *, uid: int, gid: int, mask: int) -> bool:
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid == uid:
        bits = (mode >> 6) & 0o7
    elif info.st_gid == gid:
        bits = (mode >> 3) & 0o7
    else:
        bits = mode & 0o7
    return (bits & mask) == mask


def _path_readable_by(path: Path, *, uid: int, gid: int) -> bool:
    """按 POSIX 主/组/其他权限判断目标 uid/gid 能否读取普通文件。

    仅用于构造子进程环境时检查受管 CA 包可读性；不查询补充组，按最保守的
    uid/gid 判定。root 可读取任意普通文件。
    """
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    if uid == 0:
        return True
    if not _mode_allows(info, uid=uid, gid=gid, mask=0o4):
        return False
    current = path.parent
    while True:
        try:
            # 祖先目录允许经由软链（如 macOS 的 /var -> private/var）解析；
            # 逐段检查真实目标目录的执行权限。
            parent = current.stat()
        except OSError:
            return False
        if not stat.S_ISDIR(parent.st_mode):
            return False
        if not _mode_allows(parent, uid=uid, gid=gid, mask=0o1):
            return False
        if current == current.parent:
            return True
        current = current.parent


def _write_managed_ca_bundle(path: Path, text: str, *, uid: int, gid: int) -> bool:
    """以安全原子写入方式生成受管 CA 包（0600，归属目标用户/当前用户）。

    内容与权限未变化时跳过重写，避免每次启动/运行重复写约数百 KB 并 fsync。
    """
    from agent_bridge.agent_workspace import safe_files

    try:
        info = path.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == uid
            and stat.S_IMODE(info.st_mode) == 0o600
        ):
            existing = safe_files.read_text_secure(path, label="受管合并 CA 包")
            if existing == text:
                return True
    except OSError:
        pass
    return safe_files.write_text_secure(
        path,
        text,
        uid=uid,
        gid=gid,
        label="受管合并 CA 包",
    )


def managed_subprocess_trust_env(
    paths: AgentBridgePaths | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    bundle_dir: Path | None = None,
    target_uid: int | None = None,
    target_gid: int | None = None,
    bundle_writer: Callable[..., None] | None = None,
) -> dict[str, str]:
    """HTTPS 直连模式下受管子进程默认继承的证书信任环境变量。

    - ``http`` 模式或未配置 ``server.toml`` 时返回空字典；``https`` 模式缺少/
      非法证书会在 :func:`load_server_config` 明确抛错，不会静默跳过。
    - 生成「系统/公共根 CA + ``ssl_certfile``」合并 CA 包到受管路径（默认
      ``paths.run_dir/.agent-bridge-ca-bundle.pem``；工作台/ACP 传入目标配置
      目录以获得目标用户可读路径），供变量共同指向；只提取证书块，不复制
      私钥或注释等非证书内容。
    - 系统/公共根 CA 来源包括系统 CA 文件、capath/``SSL_CERT_DIR`` 目录（受限
      枚举）与 certifi；若全部不可读则不注入替代语义变量
      ``SSL_CERT_FILE``/``REQUESTS_CA_BUNDLE``，仅按需注入追加语义
      ``NODE_EXTRA_CA_CERTS`` 并记录 warning。
    - 仅注入调用方未显式设置的变量（已有非空值一律保留）；显式设置的值可能
      使用「替代」语义，调用方需自行保证同时包含系统根与服务器证书信任锚。
    - 返回的 ``ssl_certfile`` 内容必须包含信任锚（自签叶子证书本身或根 CA）；
      仅叶子+中间证书且根 CA 不在系统信任库时客户端仍会校验失败。
    - 合并包读取/写入失败、异常或对目标 uid/gid 不可读时记录明确 warning
      并跳过注入，不让工作台启动或 Agent/脚本运行失败。
    """
    config = load_optional_server_config(paths)
    if config is None or not config.is_https:
        return {}
    caller_env = os.environ if base_env is None else base_env
    missing = [
        name
        for name in MANAGED_SUBPROCESS_CA_ENV_VARS
        if not str(caller_env.get(name) or "").strip()
    ]
    if not missing:
        return {}
    if not config.ssl_certfile:
        raise ValueError("https 模式缺少 ssl_certfile")
    certfile = config.ssl_certfile
    try:
        bundle_text, has_system_roots = _build_managed_ca_bundle_text(
            certfile, env=caller_env
        )
    except (OSError, ValueError) as exc:
        logger.warning(
            "读取 ssl_certfile 生成受管合并 CA 包失败，跳过证书信任注入 cert=%s 原因=%s",
            certfile,
            exc,
        )
        return {}
    if not has_system_roots:
        replacement_missing = [
            name for name in missing if name != "NODE_EXTRA_CA_CERTS"
        ]
        if replacement_missing:
            logger.warning(
                "未能读取系统/公共根 CA，跳过替代语义变量注入 variables=%s cert=%s；"
                "仅按需注入追加语义 NODE_EXTRA_CA_CERTS",
                ",".join(replacement_missing),
                certfile,
            )
        missing = [name for name in missing if name == "NODE_EXTRA_CA_CERTS"]
        if not missing:
            return {}
    resolved_paths = paths or AgentBridgePaths.from_root()
    target_dir = Path(bundle_dir) if bundle_dir is not None else resolved_paths.run_dir
    bundle_path = target_dir / MANAGED_CA_BUNDLE_FILENAME
    uid = os.geteuid() if target_uid is None else int(target_uid)
    gid = os.getegid() if target_gid is None else int(target_gid)
    if bundle_writer is not None:
        # 专用工作台通过受管目录 fd 发布并校验，异常由调用方处理，禁止回退到路径写入。
        bundle_writer(bundle_path, bundle_text, uid=uid, gid=gid)
        return {name: str(bundle_path) for name in missing}
    try:
        written = _write_managed_ca_bundle(bundle_path, bundle_text, uid=uid, gid=gid)
    except Exception as exc:
        logger.warning(
            "受管合并 CA 包写入异常，跳过证书信任注入 path=%s 原因=%s: %s",
            bundle_path,
            type(exc).__name__,
            exc,
        )
        return {}
    if not written:
        logger.warning(
            "受管合并 CA 包写入失败（或目标路径为软链），跳过证书信任注入 path=%s",
            bundle_path,
        )
        return {}
    if not _path_readable_by(bundle_path, uid=uid, gid=gid):
        logger.warning(
            "受管合并 CA 包对目标用户不可读，跳过证书信任注入 path=%s uid=%s gid=%s；"
            "请确认目标配置目录与父目录对目标用户可遍历",
            bundle_path,
            uid,
            gid,
        )
        return {}
    return {name: str(bundle_path) for name in missing}


# 容量单位 → 字节数（十进制 KB/MB/GB 与二进制 KiB/MiB/GiB 均支持）
_SIZE_UNITS = {
    "B": 1,
    "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4,
    "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4,
    "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4,
}

_SIZE_RE = re.compile(r"\s*([\d.]+)\s*([A-Za-z]*)\s*")


def parse_size(value: int | float | str) -> int:
    """把 ``"5 GiB"`` / ``"500 MB"`` / ``1024`` 解析成字节数；纯数字视为字节。"""
    if isinstance(value, bool):  # bool 是 int 子类，先排除
        raise ValueError(f"无法解析容量: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    m = _SIZE_RE.fullmatch(str(value))
    if not m:
        raise ValueError(f"无法解析容量: {value!r}")
    num = float(m.group(1))
    unit = m.group(2).upper() or "B"
    if unit not in _SIZE_UNITS:
        raise ValueError(f"未知容量单位: {m.group(2)!r}")
    return int(num * _SIZE_UNITS[unit])


def load_logging_config(paths: AgentBridgePaths) -> LoggingConfig:
    """读取 server.toml 的 ``[logging]`` 段；文件或段缺失时返回全默认值。

    仅在启动期读取一次（:func:`agent_bridge.core.logging.setup_logging` 调用）。
    """
    if not paths.server_config_path.exists():
        return LoggingConfig()
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    section = raw.get("logging")
    if not section:
        return LoggingConfig()
    return LoggingConfig(
        level=str(section.get("level", "INFO")),
        console=bool(section.get("console", True)),
        rotation_size_mb=int(section.get("rotation_size_mb", 100)),
        retention_days=int(section.get("retention_days", 90)),
        retention_max_bytes=parse_size(section.get("retention_max_bytes", "5 GiB")),
        compression=str(section.get("compression", "zip")),
        access_log=str(section.get("access_log", "errors_only")),
        httpx_log_level=str(section.get("httpx_log_level", "WARNING")),
    )


@dataclass(frozen=True)
class McpConfig:
    enabled: bool = False
    transport: str = "stdio"


def load_mcp_config(paths: AgentBridgePaths) -> McpConfig:
    if not paths.server_config_path.exists():
        return McpConfig()
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    mcp_section = raw.get("mcp", {})
    return McpConfig(
        enabled=bool(mcp_section.get("enabled", False)),
        transport=str(mcp_section.get("transport", "stdio")),
    )


def load_backend_configs(paths: AgentBridgePaths) -> list[BackendConfig]:
    if not paths.server_config_path.exists():
        return []
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    backends_raw = raw.get("backends", {})
    if not backends_raw:
        return []
    result = []
    skipped_pageindex_slugs: set[str] = set()
    for slug, section in backends_raw.items():
        if "backend_type" not in section:
            raise ValueError(f"backend '{slug}' missing required field: backend_type")
        if str(section["backend_type"]).strip().lower() == "pageindex":
            # PageIndex 后端已移除；保留用户原有 server.toml，不自动改写文件。
            skipped_pageindex_slugs.add(str(slug))
            logger.warning(
                "server.toml 中的 PageIndex 后端配置已忽略（该后端已移除） backend=%s",
                slug,
            )
            continue
        result.append(BackendConfig(
            slug=slug,
            backend_type=section["backend_type"],
            base_url=section.get("base_url"),
            api_key=section.get("api_key"),
            timeout=int(section.get("timeout", 120)),
            embedding_model_id=section.get("embedding_model_id"),
            summary_model_id=section.get("summary_model_id"),
            rerank_model_id=section.get("rerank_model_id"),
        ))
    default_backend = raw.get("default_backend")
    if default_backend and str(default_backend) in skipped_pageindex_slugs:
        logger.warning(
            "server.toml 顶层 default_backend 指向已移除的 PageIndex 后端，"
            "检索时将回落到可用后端 default_backend=%s",
            default_backend,
        )
    return result


def load_agent_runtime_config(paths: AgentBridgePaths) -> AgentRuntimeConfig:
    """读取通用 Coding Agent 运行时配置。

    遗留 Claude 配置只在读取时隔离并报告迁移提示，不改写原文件或默认选择。
    """
    if not paths.server_config_path.exists():
        return AgentRuntimeConfig()
    raw = tomllib.loads(paths.server_config_path.read_text(encoding="utf-8"))
    agents_raw = raw.get("agents", {})
    if not agents_raw:
        return AgentRuntimeConfig()
    if not isinstance(agents_raw, dict):
        raise ValueError("[agents] 必须是 TOML 表")
    default_backend = str(agents_raw.get("default", "dsh"))
    configs: list[AgentBackendConfig] = []
    for slug, section in agents_raw.items():
        if slug == "default":
            continue
        if not isinstance(section, dict):
            raise ValueError(f"Agent 后端 '{slug}' 必须是 TOML 表")
        if "type" not in section:
            raise ValueError(f"Agent 后端 '{slug}' 缺少必填字段 type")
        configs.append(
            AgentBackendConfig(
                slug=str(slug),
                agent_type=str(section["type"]),
                model=section.get("model"),
                command=section.get("command"),
                effort=section.get("effort"),
            )
        )
    return normalize_agent_runtime_config(
        AgentRuntimeConfig(default_backend=default_backend, backends=tuple(configs)),
        allow_retired=True,
    )


_AGENT_BACKEND_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SUPPORTED_AGENT_TYPES = {"codex", "opencode", "pi", "dsh"}
RETIRED_AGENT_MESSAGE = "Claude 后端已停用，请明确迁移到 DSH、Pi、Codex 或 OpenCode 后再运行"


def save_agent_runtime_config(paths: AgentBridgePaths, config: AgentRuntimeConfig) -> AgentRuntimeConfig:
    """将 ``[agents]`` 写入 server.toml，同时保留其他配置段。"""
    ensure_directories(paths)
    normalized = normalize_agent_runtime_config(config)
    existing = paths.server_config_path.read_text(encoding="utf-8") if paths.server_config_path.exists() else ""
    kept = _strip_agents_toml_section(existing)
    rendered = _render_agent_runtime_config(normalized)
    next_text = kept.rstrip()
    if next_text:
        next_text += "\n\n"
    next_text += rendered
    paths.server_config_path.write_text(next_text + "\n", encoding="utf-8")
    return normalized


def normalize_agent_runtime_config(
    config: AgentRuntimeConfig, *, allow_retired: bool = False
) -> AgentRuntimeConfig:
    """归一化 Agent 后端配置并执行所有入口共享的契约校验。"""
    default_backend = str(config.default_backend).strip()
    if not default_backend:
        raise ValueError("请选择支持的默认 Agent 后端")
    warnings = list(config.migration_warnings) if allow_retired else []
    retired = set(config.retired_backends) if allow_retired else set()
    if not allow_retired and default_backend in config.retired_backends:
        raise ValueError(RETIRED_AGENT_MESSAGE)
    if default_backend == "claude":
        if not allow_retired:
            raise ValueError(RETIRED_AGENT_MESSAGE)
        if RETIRED_AGENT_MESSAGE not in warnings:
            warnings.append(RETIRED_AGENT_MESSAGE)
    if not _AGENT_BACKEND_SLUG_RE.fullmatch(default_backend):
        raise ValueError(f"默认 Agent 后端名称不合法：{default_backend!r}")
    backends: list[AgentBackendConfig] = []
    seen: set[str] = set()
    for backend in config.backends:
        slug = str(backend.slug or "").strip()
        agent_type = str(backend.agent_type or "").strip()
        if not _AGENT_BACKEND_SLUG_RE.fullmatch(slug):
            raise ValueError(f"Agent 后端 slug 不合法：{slug!r}")
        if slug == "claude" or agent_type == "claude":
            if not allow_retired:
                raise ValueError(RETIRED_AGENT_MESSAGE)
            retired.add(slug)
            message = f"旧配置 agents.{slug} 已隔离：{RETIRED_AGENT_MESSAGE}"
            if message not in warnings:
                warnings.append(message)
            continue
        if agent_type not in _SUPPORTED_AGENT_TYPES:
            raise ValueError(f"不支持的 Agent 后端 type：{agent_type!r}")
        if slug != agent_type:
            raise ValueError(
                f"Agent 后端 slug 必须与 type 完全一致：slug={slug!r}，type={agent_type!r}"
            )
        if slug in seen:
            raise ValueError(f"Agent 后端 slug 重复：{slug}")
        seen.add(slug)
        effort = str(backend.effort or "").strip() or None
        if effort is not None and not _AGENT_BACKEND_SLUG_RE.fullmatch(effort):
            raise ValueError(
                f"Agent 后端 '{slug}' 的 effort 取值不合法：{effort!r}，"
                f"仅允许字母、数字、下划线和连字符"
            )
        backends.append(
            AgentBackendConfig(
                slug=slug,
                agent_type=agent_type,
                model=str(backend.model).strip() if backend.model else None,
                command=str(backend.command).strip() if backend.command else None,
                effort=effort,
            )
        )
    if default_backend not in {"dsh", "claude", *retired} and default_backend not in seen:
        raise ValueError(f"默认 Agent 后端 '{default_backend}' 尚未配置")
    return AgentRuntimeConfig(
        default_backend=default_backend, backends=tuple(backends), migration_warnings=tuple(warnings),
        retired_backends=tuple(sorted(retired)),
    )


def _strip_agents_toml_section(text: str) -> str:
    lines = text.splitlines()
    kept: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped.strip("[]").strip()
            skipping = section == "agents" or section.startswith("agents.")
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


def _render_agent_runtime_config(config: AgentRuntimeConfig) -> str:
    lines = [
        "[agents]",
        f"default = {json.dumps(config.default_backend)}",
    ]
    for backend in config.backends:
        lines.extend([
            "",
            f"[agents.{backend.slug}]",
            f"type = {json.dumps(backend.agent_type)}",
        ])
        if backend.command:
            lines.append(f"command = {json.dumps(backend.command)}")
        if backend.model:
            lines.append(f"model = {json.dumps(backend.model)}")
        if backend.effort:
            lines.append(f"effort = {json.dumps(backend.effort)}")
    return "\n".join(lines)


def migrate_toml_backends_to_db(paths: AgentBridgePaths, store: Any) -> None:
    """One-time migration: TOML backends → DB (skips slugs already in DB)."""
    toml_configs = load_backend_configs(paths)
    if not toml_configs:
        return
    existing = {b["slug"] for b in store.list_backends()}
    for cfg in toml_configs:
        if cfg.slug not in existing:
            store.upsert_backend(
                slug=cfg.slug,
                backend_type=cfg.backend_type,
                base_url=cfg.base_url,
                api_key=cfg.api_key,
                timeout=cfg.timeout,
                embedding_model_id=cfg.embedding_model_id,
                summary_model_id=cfg.summary_model_id,
                rerank_model_id=cfg.rerank_model_id,
            )
