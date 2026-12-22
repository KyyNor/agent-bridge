"""HTTP / HTTPS 监听模式配置、校验、启动参数与本地自访问测试。"""
from __future__ import annotations

import ssl
from pathlib import Path

import httpx
import pytest

from agent_bridge.client import AgentBridgeClient
from agent_bridge.core.config import (
    AgentBridgePaths,
    ServerConfig,
    load_server_admins,
    load_server_config,
    local_mcp_url,
    local_server_base_url,
    local_server_target,
)
from agent_bridge.server_runtime import server_process
from agent_bridge.server_runtime.server_process import (
    build_uvicorn_command,
    server_status,
    start_server,
)


def _write_config(paths: AgentBridgePaths, text: str) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(text, encoding="utf-8")


def _https_config_text(cert: Path, key: Path, *, host: str = "127.0.0.1", port: int = 8765) -> str:
    return (
        f'host = "{host}"\n'
        f"port = {port}\n"
        'admins = ["root"]\n'
        'mode = "https"\n'
        f'ssl_certfile = "{cert}"\n'
        f'ssl_keyfile = "{key}"\n'
    )


def test_server_mode_defaults_to_http(tmp_path: Path) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    config = load_server_config(paths)
    assert config.mode == "http"
    assert config.scheme == "http"
    assert config.ssl_certfile is None
    assert config.ssl_keyfile is None
    assert config.base_url() == "http://127.0.0.1:8765"
    template = paths.server_config_path.read_text(encoding="utf-8")
    assert 'mode = "http"' in template
    assert "ssl_certfile" in template
    assert "ssl_keyfile" in template


def test_http_mode_ignores_cert_fields_and_does_not_require_files(tmp_path: Path) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(
        paths,
        'host = "127.0.0.1"\nport = 9000\nadmins = ["root"]\n'
        'ssl_certfile = "/missing/cert.pem"\nssl_keyfile = "/missing/key.pem"\n',
    )
    config = load_server_config(paths)
    assert config.mode == "http"
    assert config.ssl_certfile is None
    assert config.ssl_keyfile is None
    assert config.scheme == "http"


def test_https_mode_requires_cert_and_key(tmp_path: Path) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, 'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\nmode = "https"\n')
    with pytest.raises(ValueError, match="ssl_certfile"):
        load_server_config(paths)

    _write_config(
        paths,
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\nmode = "https"\n'
        'ssl_certfile = "/tmp/cert.pem"\n',
    )
    with pytest.raises(ValueError, match="ssl_keyfile"):
        load_server_config(paths)


def test_invalid_server_mode_is_rejected(tmp_path: Path) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, 'host = "127.0.0.1"\nport = 8765\nmode = "tls"\n')
    with pytest.raises(ValueError, match='必须是 "http" 或 "https"'):
        load_server_config(paths)


def test_https_mode_rejects_missing_files(tmp_path: Path) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, _https_config_text(tmp_path / "nope.pem", tmp_path / "nope.key"))
    with pytest.raises(ValueError, match="文件不存在"):
        load_server_config(paths)


def test_https_mode_rejects_unreadable_file(tmp_path: Path, self_signed_cert: tuple[Path, Path]) -> None:
    cert, key = self_signed_cert
    key.chmod(0o000)
    try:
        paths = AgentBridgePaths.from_root(tmp_path / "root")
        _write_config(paths, _https_config_text(cert, key))
        with pytest.raises(ValueError, match="不可读"):
            load_server_config(paths)
    finally:
        key.chmod(0o600)


def test_https_mode_rejects_invalid_pem_and_mismatched_key(
    tmp_path: Path, self_signed_cert: tuple[Path, Path]
) -> None:
    cert, key = self_signed_cert
    bad_cert = tmp_path / "bad-cert.pem"
    bad_cert.write_text("not a certificate\n", encoding="utf-8")
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, _https_config_text(bad_cert, key))
    with pytest.raises(ValueError, match="格式非法"):
        load_server_config(paths)

    # 生成另一把不匹配的私钥：文件名不同、内容不匹配。
    other_key = tmp_path / "other-key.pem"
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    other_key.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    _write_config(paths, _https_config_text(cert, other_key))
    with pytest.raises(ValueError, match="格式非法"):
        load_server_config(paths)


def test_https_mode_accepts_valid_relative_paths(
    tmp_path: Path, self_signed_cert: tuple[Path, Path]
) -> None:
    cert, key = self_signed_cert
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    tls_dir = paths.config_dir / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    cert_target = tls_dir / "cert.pem"
    key_target = tls_dir / "key.pem"
    cert_target.write_bytes(cert.read_bytes())
    key_target.write_bytes(key.read_bytes())
    key_target.chmod(0o600)
    _write_config(
        paths,
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n'
        'mode = "https"\nssl_certfile = "tls/cert.pem"\nssl_keyfile = "tls/key.pem"\n',
    )

    config = load_server_config(paths)
    assert config.mode == "https"
    assert config.scheme == "https"
    assert config.ssl_certfile == str(cert_target.resolve())
    assert config.ssl_keyfile == str(key_target.resolve())
    assert config.base_url() == "https://127.0.0.1:8765"
    # 动态管理员刷新路径不重新校验/解析 TLS 文件
    assert load_server_admins(paths) == {"root"}


def test_local_server_target_switches_scheme_and_builds_verify_context(
    tmp_path: Path, self_signed_cert: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, key = self_signed_cert
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, _https_config_text(cert, key, port=9443))
    monkeypatch.setenv("AGENT_BRIDGE_ROOT", str(paths.root))

    base_url, verify = local_server_target(paths)
    assert base_url == "https://127.0.0.1:9443"
    assert isinstance(verify, ssl.SSLContext)
    assert local_mcp_url(paths) == "https://127.0.0.1:9443/mcp"
    assert local_server_base_url(paths) == "https://127.0.0.1:9443"

    client = AgentBridgeClient.from_config()
    assert client.base_url == "https://127.0.0.1:9443"
    assert isinstance(client.verify, ssl.SSLContext)


def test_client_without_config_uses_default_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "absent-root"
    monkeypatch.setenv("AGENT_BRIDGE_ROOT", str(root))
    monkeypatch.setattr("agent_bridge.client.getpass.getuser", lambda: "alice")

    base_url, verify = local_server_target()
    assert base_url == "http://127.0.0.1:8765"
    assert verify is None
    client = AgentBridgeClient.from_config()
    assert client.base_url == "http://127.0.0.1:8765"
    assert client.verify is True
    assert not root.exists()


def test_uvicorn_command_switches_between_http_and_https(self_signed_cert: tuple[Path, Path]) -> None:
    http_config = ServerConfig(host="127.0.0.1", port=8765, admins={"root"})
    http_command = build_uvicorn_command(http_config)
    assert "--ssl-certfile" not in http_command
    assert "--ssl-keyfile" not in http_command
    assert http_command[http_command.index("--port") + 1] == "8765"

    cert, key = self_signed_cert
    https_config = ServerConfig(
        host="127.0.0.1",
        port=8765,
        admins={"root"},
        mode="https",
        ssl_certfile=str(cert),
        ssl_keyfile=str(key),
    )
    https_command = build_uvicorn_command(https_config)
    assert https_command[https_command.index("--ssl-certfile") + 1] == str(cert)
    assert https_command[https_command.index("--ssl-keyfile") + 1] == str(key)
    assert https_command.count("--port") == 1
    assert https_command[https_command.index("--port") + 1] == "8765"

    with pytest.raises(ValueError, match="ssl_certfile"):
        build_uvicorn_command(ServerConfig(host="127.0.0.1", port=8765, admins={"root"}, mode="https"))


def test_server_status_uses_https_and_local_probe_skips_cert_verify(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key, port=9443))
    wm_paths.run_dir.mkdir(parents=True, exist_ok=True)
    wm_paths.server_pid_path.write_text("123", encoding="utf-8")
    monkeypatch.setattr(server_process, "_server_alive", lambda pid: True)
    captured: dict[str, object] = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return httpx.Response(200)

    monkeypatch.setattr(server_process.httpx, "get", fake_get)

    status = server_status(wm_paths)
    assert status == {"running": True, "healthy": True, "pid": 123}
    assert captured["url"] == "https://127.0.0.1:9443/health"
    assert captured["kwargs"]["verify"] is False


def test_start_server_passes_ssl_flags_and_probes_https(
    tmp_path: Path,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert, key = self_signed_cert
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, _https_config_text(cert, key))
    captured: dict[str, object] = {}

    class FakeProcess:
        pid = 321

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        return FakeProcess()

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["verify"] = kwargs.get("verify")
        return httpx.Response(200)

    monkeypatch.setattr(server_process.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(server_process.httpx, "get", fake_get)

    result = start_server(paths)
    assert result == {"running": True, "pid": 321}
    command = captured["command"]
    assert isinstance(command, list)
    assert command[command.index("--ssl-certfile") + 1] == str(cert.resolve())
    assert command[command.index("--ssl-keyfile") + 1] == str(key.resolve())
    assert captured["url"] == "https://127.0.0.1:8765/health"
    assert captured["verify"] is False


def test_start_server_reports_invalid_https_config_before_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, 'host = "127.0.0.1"\nport = 8765\nmode = "https"\n')
    monkeypatch.setattr(
        server_process.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("must not spawn uvicorn with invalid config"),
    )
    with pytest.raises(ValueError, match="ssl_certfile"):
        start_server(paths)


@pytest.mark.process
def test_https_server_end_to_end(
    tmp_path: Path,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    cert, key = self_signed_cert
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, _https_config_text(cert, key, port=port))
    monkeypatch.setenv("AGENT_BRIDGE_ROOT", str(paths.root))
    start_server(paths)
    try:
        response = httpx.get(f"https://127.0.0.1:{port}/health", verify=False, timeout=5)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        status = server_status(paths)
        assert status["running"] is True and status["healthy"] is True
        # 本机 CLI 自访问按 server.toml 使用 https，并信任配置的证书（自签也可用）。
        client = AgentBridgeClient.from_config()
        assert client.base_url == f"https://127.0.0.1:{port}"
        assert client._request("GET", "/health").json() == {"status": "ok"}
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"http://127.0.0.1:{port}/health", timeout=2)
    finally:
        server_process.stop_server(paths)


def test_local_server_target_falls_back_when_default_root_inaccessible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restricted_root = tmp_path / "restricted"
    monkeypatch.setenv("AGENT_BRIDGE_ROOT", str(restricted_root))
    monkeypatch.setattr("agent_bridge.client.getpass.getuser", lambda: "alice")
    original_is_file = Path.is_file

    def deny_server_config(self: Path) -> bool:
        if self == AgentBridgePaths.from_root(restricted_root).server_config_path:
            raise PermissionError(13, "Permission denied", str(self))
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", deny_server_config)

    base_url, verify = local_server_target()
    assert base_url == "http://127.0.0.1:8765"
    assert verify is None
    client = AgentBridgeClient.from_config()
    assert client.base_url == "http://127.0.0.1:8765"
    assert client.verify is True
    assert not restricted_root.exists()


def test_invalid_explicit_server_config_is_not_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AgentBridgePaths.from_root(tmp_path / "root")
    _write_config(paths, 'host = "127.0.0.1"\nport = 8765\nmode = "bogus"\n')
    monkeypatch.setenv("AGENT_BRIDGE_ROOT", str(paths.root))

    with pytest.raises(ValueError, match="mode"):
        local_server_target(paths)
    with pytest.raises(ValueError, match="mode"):
        local_server_target()
    with pytest.raises(RuntimeError, match="server.toml"):
        AgentBridgeClient.from_config()
