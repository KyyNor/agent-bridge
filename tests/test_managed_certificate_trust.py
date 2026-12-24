"""HTTPS 直连模式下受管子进程的证书信任环境变量注入测试。"""
from __future__ import annotations

import asyncio
import os
import pwd
import ssl
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core.config import (
    MANAGED_SUBPROCESS_CA_ENV_VARS,
    AgentBridgePaths,
    load_server_config,
    local_mcp_url,
    managed_subprocess_trust_env,
)


def _write_config(paths: AgentBridgePaths, text: str) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(text, encoding="utf-8")


def _http_config_text() -> str:
    return 'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n'


def _https_config_text(cert: Path, key: Path, *, port: int = 9443) -> str:
    return (
        'host = "127.0.0.1"\n'
        f"port = {port}\n"
        'admins = ["root"]\n'
        'mode = "https"\n'
        f'ssl_certfile = "{cert}"\n'
        f'ssl_keyfile = "{key}"\n'
    )


def _clear_trust_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in MANAGED_SUBPROCESS_CA_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _certificate_chain(tmp_path: Path) -> tuple[Path, Path]:
    """生成 CA + 服务器叶子证书的 PEM 证书链（模拟 fullchain.pem）。"""
    import ipaddress
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Agent Bridge Test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    chain_path = tmp_path / "fullchain.pem"
    chain_path.write_bytes(
        leaf_cert.public_bytes(serialization.Encoding.PEM)
        + ca_cert.public_bytes(serialization.Encoding.PEM)
    )
    key_path = tmp_path / "privkey.pem"
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return chain_path, key_path


# -- helper 单元 --


def test_trust_env_only_injected_in_https_mode(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert

    # 未配置 server.toml：不注入且不创建配置文件。
    assert managed_subprocess_trust_env(wm_paths) == {}
    assert not wm_paths.server_config_path.exists()

    # http 模式即使写了证书字段也不注入。
    _write_config(
        wm_paths,
        _http_config_text()
        + f'ssl_certfile = "{cert}"\nssl_keyfile = "{key}"\n',
    )
    assert managed_subprocess_trust_env(wm_paths) == {}

    # https 模式注入三项证书信任变量，且不注入任何关闭校验的开关。
    _write_config(wm_paths, _https_config_text(cert, key))
    resolved_cert = str(cert.resolve())
    env = managed_subprocess_trust_env(wm_paths)
    assert env == {
        "NODE_EXTRA_CA_CERTS": resolved_cert,
        "SSL_CERT_FILE": resolved_cert,
        "REQUESTS_CA_BUNDLE": resolved_cert,
    }
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in env
    assert local_mcp_url(wm_paths) == "https://127.0.0.1:9443/mcp"


def test_trust_env_preserves_explicit_caller_values(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    explicit = {
        "NODE_EXTRA_CA_CERTS": "/custom/node-ca.pem",
        "SSL_CERT_FILE": "",
        "REQUESTS_CA_BUNDLE": "/custom/requests-ca.pem",
    }
    env = managed_subprocess_trust_env(wm_paths, base_env=explicit)
    # 显式非空值原样保留；空字符串视为未设置，按 HTTPS 模式注入。
    assert env == {"SSL_CERT_FILE": str(cert.resolve())}

    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/custom/node-ca.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/custom/requests-ca.pem")
    assert managed_subprocess_trust_env(wm_paths) == {"SSL_CERT_FILE": str(cert.resolve())}


def test_trust_env_raises_for_invalid_existing_config(
    wm_paths: AgentBridgePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_trust_env(monkeypatch)
    _write_config(wm_paths, 'host = "127.0.0.1"\nport = 8765\nmode = "bogus"\n')
    with pytest.raises(ValueError, match="mode"):
        managed_subprocess_trust_env(wm_paths)


def test_trust_env_accepts_pem_certificate_chain(
    wm_paths: AgentBridgePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_trust_env(monkeypatch)
    chain, key = _certificate_chain(tmp_path)
    _write_config(wm_paths, _https_config_text(chain, key))

    config = load_server_config(wm_paths)
    assert config.is_https
    assert config.ssl_certfile == str(chain.resolve())
    env = managed_subprocess_trust_env(wm_paths)
    # 多证书链原样交给 Node/Python/requests，不做改写或截断。
    assert env["NODE_EXTRA_CA_CERTS"] == config.ssl_certfile
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=env["NODE_EXTRA_CA_CERTS"])
    assert env["NODE_EXTRA_CA_CERTS"] == str(chain.resolve())


# -- 工作台 adapter --


def _build_workspace_envs(
    paths: AgentBridgePaths, tmp_path: Path, *, https: bool
) -> dict[str, dict[str, str]]:
    from agent_bridge.agent_workspace.adapters.dsh import DshWorkspaceAdapter
    from agent_bridge.agent_workspace.adapters.dshbot import DshBotWorkspaceAdapter
    from agent_bridge.agent_workspace.adapters.orca import OrcaWorkspaceAdapter
    from agent_bridge.agent_workspace.adapters.pi import PiWorkspaceAdapter
    from agent_bridge.agent_workspace.launcher import LinuxIdentity
    from agent_bridge.agent_workspace.terminal_adapter import (
        DshTerminalAdapter,
        PiTerminalAdapter,
    )

    scheme = "https" if https else "http"
    mcp_url = f"{scheme}://127.0.0.1:8765/mcp"
    identity = LinuxIdentity(
        user="tester", uid=os.getuid(), gid=os.getgid(), home=tmp_path
    )
    dsh = DshWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    dsh_bot = DshBotWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    pi = PiWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    orca = OrcaWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    dsh_tui = DshTerminalAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    pi_tui = PiTerminalAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    pi_env, _password = pi._build_env(
        identity, tmp_path / "pi", {"api_key": ""}, workspace=None, mark="m"
    )
    return {
        "dsh": dsh._build_env(identity, tmp_path / "dsh", {}, mark="m"),
        "dshbot": dsh_bot._build_env(identity, tmp_path / "dshbot", {}, mark="m"),
        "dsh_tui": dsh_tui._build_env(identity, tmp_path / "dsh_tui", {}, mark="m"),
        "pi": pi_env,
        "pi_tui": pi_tui._build_env(
            identity, tmp_path / "pi_tui", {"api_key": ""}, workspace=None, mark="m"
        )[0],
        "orca": orca._build_env(identity, tmp_path / "orca", mark="m"),
    }


def test_workspace_adapters_inject_trust_env_https_and_skip_http(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    resolved = str(cert.resolve())

    _write_config(wm_paths, _https_config_text(cert, key))
    https_envs = _build_workspace_envs(wm_paths, tmp_path, https=True)
    assert set(https_envs) == {"dsh", "dshbot", "dsh_tui", "pi", "pi_tui", "orca"}
    for name, env in https_envs.items():
        for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
            assert env[var] == resolved, f"{name} 缺少 {var}"
        assert "NODE_TLS_REJECT_UNAUTHORIZED" not in env

    _write_config(wm_paths, _http_config_text())
    http_envs = _build_workspace_envs(wm_paths, tmp_path, https=False)
    for name, env in http_envs.items():
        for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
            assert var not in env, f"{name} 在 http 模式不应注入 {var}"


def test_workspace_adapter_preserves_explicit_trust_env(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/custom/node-ca.pem")

    from agent_bridge.agent_workspace.adapters.dsh import DshWorkspaceAdapter
    from agent_bridge.agent_workspace.launcher import LinuxIdentity

    identity = LinuxIdentity(
        user="tester", uid=os.getuid(), gid=os.getgid(), home=tmp_path
    )
    adapter = DshWorkspaceAdapter(
        configs=None, mcp_url="https://127.0.0.1:8765/mcp", paths=wm_paths
    )
    env = adapter._build_env(identity, tmp_path / "dsh", {}, mark="m")
    assert env["NODE_EXTRA_CA_CERTS"] == "/custom/node-ca.pem"
    assert env["SSL_CERT_FILE"] == str(cert.resolve())
    assert env["REQUESTS_CA_BUNDLE"] == str(cert.resolve())


def test_workspace_services_pass_paths_and_https_mcp_url(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    from agent_bridge.app.service import AgentBridgeService

    service = AgentBridgeService.create(wm_paths, {"root"})
    assert service.dsh.adapter._paths is wm_paths
    assert service.dshbot.adapter._paths is wm_paths
    assert service.pi.adapter._paths is wm_paths
    assert service.orca.adapter._paths is wm_paths
    assert all(
        runtime.adapter._paths is wm_paths
        for runtime in service.workspace_terminals.values()
    )
    assert service.dsh_agent_runtime._paths is wm_paths
    assert service.dsh.adapter.mcp_url == "https://127.0.0.1:9443/mcp"


# -- Agent 运行（DSH ACP / Coding Agent 通用环境） --


def test_dsh_acp_binding_process_env_includes_https_trust_env(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    from agent_bridge.agent_workspace.models import workspace_model
    from agent_bridge.dsh.agent_runtime import DshAgentRuntimeResolver

    class _Configs:
        def group_config_for_runtime(self, group_key: str) -> dict[str, Any]:
            return {"linux_user": "bob", "default_model": "", "api_key": "secret"}

        def model_binding_for(self, group_key: str) -> dict[str, Any]:
            return {
                "base_url": "https://gateway.example/v1",
                "model_configs": [workspace_model("deepseek-flash")],
                "default_model": "",
                "api_key": "secret",
            }

        def runtime_config_for_runtime(self) -> dict[str, Any]:
            return {"web_command": "dsh web {patch} --port {port} --no-open"}

    class _Access:
        def actor_group_key(self, actor: str, *, required: bool = False) -> str:
            return "groupa"

    home = tmp_path / "home-bob"
    home.mkdir()

    def lookup(name: str) -> pwd.struct_passwd:
        return pwd.struct_passwd(
            (
                name,
                "*",
                os.geteuid(),
                os.getegid(),
                "",
                str(home),
                "/bin/zsh",
            )
        )

    resolver = DshAgentRuntimeResolver(
        configs=_Configs(),
        access=_Access(),
        passwd_lookup=lookup,
        config_reader=lambda **_: [],
        paths=wm_paths,
    )
    binding = resolver.resolve_execution("bob", "groupa")
    env = binding.process_env()
    resolved = str(cert.resolve())
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert env[var] == resolved
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in env

    _write_config(wm_paths, _http_config_text())
    http_binding = resolver.resolve_execution("bob", "groupa")
    http_env = http_binding.process_env()
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert var not in http_env


def test_agent_service_request_carries_trust_env(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    from agent_bridge.agent_runtime.registry import CodingAgentRegistry
    from agent_bridge.agent_runtime.types import CodingAgentFinal, CodingAgentUpdate
    from agent_bridge.app.service import AgentBridgeService

    captured: dict[str, Any] = {}

    class _FakeRun:
        async def updates(self):
            yield CodingAgentUpdate(final=CodingAgentFinal(result="done"))

        async def abort(self) -> None:
            pass

    class _FakeAgent:
        backend_key = "fake"
        display_name = "Fake"
        source = "fake_agent"
        capabilities = None
        supported_efforts = None

        def start(self, request):
            captured["request"] = request
            return _FakeRun()

    service = AgentBridgeService.create(wm_paths, {"root"}).agents
    service.coding_agents = CodingAgentRegistry(
        default_backend="fake", agents=[_FakeAgent()]
    )
    resolved = str(cert.resolve())

    https_result = asyncio.run(service.run(prompt="hi", agent_name="https-run"))
    assert https_result.ok is True
    assert captured["request"].trust_env == {
        var: resolved for var in MANAGED_SUBPROCESS_CA_ENV_VARS
    }

    _write_config(wm_paths, _http_config_text())
    http_result = asyncio.run(service.run(prompt="hi", agent_name="http-run"))
    assert http_result.ok is True
    assert captured["request"].trust_env == {}


def test_jsonl_cli_merges_request_trust_env_into_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.agent_runtime.adapters.jsonl_cli import JsonlCliProcess
    from agent_bridge.agent_runtime.types import CodingAgentRequest

    class _AsyncPipe:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class _FakeProcess:
        stdout = _AsyncPipe()
        stderr = _AsyncPipe()
        returncode = 0

        async def wait(self) -> int:
            return 0

    captured: dict[str, Any] = {}

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        captured["kwargs"] = kwargs
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    request = CodingAgentRequest(
        prompt="hi",
        cwd=tmp_path,
        mcp_servers={},
        setting_sources=[],
        trust_env={"NODE_EXTRA_CA_CERTS": "/ca.pem"},
    )
    cli = JsonlCliProcess(request=request, args=["example"])

    async def run_cli() -> None:
        await cli.start()
        await cli.wait()

    asyncio.run(run_cli())
    env = captured["kwargs"]["env"]
    assert env["NODE_EXTRA_CA_CERTS"] == "/ca.pem"
    assert env.get("PATH") == os.environ.get("PATH")


# -- 脚本运行 --


_SCRIPT_ENV_ECHO = '''
import os


def main(envelope):
    return {
        "NODE_EXTRA_CA_CERTS": os.environ.get("NODE_EXTRA_CA_CERTS", ""),
        "SSL_CERT_FILE": os.environ.get("SSL_CERT_FILE", ""),
        "REQUESTS_CA_BUNDLE": os.environ.get("REQUESTS_CA_BUNDLE", ""),
        "TLS_DISABLED": os.environ.get("NODE_TLS_REJECT_UNAUTHORIZED", ""),
    }
'''


def test_script_runtime_injects_trust_env_in_https_and_preserves_explicit(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    from agent_bridge.app.service import AgentBridgeService

    service = AgentBridgeService.create(wm_paths, {"root"})
    service.scripts.upsert_script(
        actor="root",
        script_key="system.env_echo",
        name="Env Echo",
        description="",
        language="python",
        code=_SCRIPT_ENV_ECHO,
        input_schema={"type": "object", "properties": {}, "additionalProperties": True},
        status="active",
        owner_type="system",
        owner_key="",
    )
    resolved = str(cert.resolve())
    result = service.scripts.test_script(
        actor="root",
        script_key="system.env_echo",
        script_params={},
        timeout_seconds=20,
    )["result"]
    assert result == {
        "NODE_EXTRA_CA_CERTS": resolved,
        "SSL_CERT_FILE": resolved,
        "REQUESTS_CA_BUNDLE": resolved,
        "TLS_DISABLED": "",
    }

    # 调用方显式设置时保留原值，只补未设置的变量。
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/custom/node-ca.pem")
    explicit = service.scripts.test_script(
        actor="root",
        script_key="system.env_echo",
        script_params={},
        timeout_seconds=20,
    )["result"]
    assert explicit["NODE_EXTRA_CA_CERTS"] == "/custom/node-ca.pem"
    assert explicit["SSL_CERT_FILE"] == resolved

    # http 模式不注入。
    _write_config(wm_paths, _http_config_text())
    monkeypatch.delenv("NODE_EXTRA_CA_CERTS", raising=False)
    http_result = service.scripts.test_script(
        actor="root",
        script_key="system.env_echo",
        script_params={},
        timeout_seconds=20,
    )["result"]
    assert http_result == {
        "NODE_EXTRA_CA_CERTS": "",
        "SSL_CERT_FILE": "",
        "REQUESTS_CA_BUNDLE": "",
        "TLS_DISABLED": "",
    }


def test_opencode_server_merges_trust_env_into_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.agent_runtime.adapters.opencode_server import OpenCodeServerProcess

    class _Pipe:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = list(lines)

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            if not self._lines:
                raise StopAsyncIteration
            return self._lines.pop(0)

    class _FakeProcess:
        def __init__(self) -> None:
            self.stdout = _Pipe([b"http://127.0.0.1:12345\n"])
            self.stderr = _Pipe([])
            self.returncode = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return 0

    captured: dict[str, Any] = {}

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    server = OpenCodeServerProcess(
        command="opencode",
        trust_env={"NODE_EXTRA_CA_CERTS": "/ca.pem"},
    )

    async def wait_ready() -> None:
        return None

    server._wait_until_http_ready = wait_ready  # type: ignore[method-assign]

    async def run_server() -> None:
        await server.start(cwd=tmp_path)
        await server.close()

    asyncio.run(run_server())
    assert captured["args"][:2] == ("opencode", "serve")
    env = captured["kwargs"]["env"]
    assert env["NODE_EXTRA_CA_CERTS"] == "/ca.pem"
    assert env.get("PATH") == os.environ.get("PATH")
