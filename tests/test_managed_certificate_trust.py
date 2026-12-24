"""HTTPS 直连模式下受管子进程的证书信任环境变量注入测试。"""
from __future__ import annotations

import asyncio
import logging
import os
import pwd
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.core import config as core_config
from agent_bridge.core.config import (
    MANAGED_CA_BUNDLE_FILENAME,
    MANAGED_SUBPROCESS_CA_ENV_VARS,
    AgentBridgePaths,
    load_server_config,
    local_mcp_url,
    managed_subprocess_trust_env,
    system_ca_bundle_pem,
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


def _build_three_level_chain(tmp_path: Path) -> dict[str, Path]:
    """生成 root → intermediate → leaf 三级链，含根与不含根两个服务器链文件。"""
    import ipaddress
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)

    def _cert(subject_name, issuer_name, public_key, issuer_key, *, ca: bool, san=None):
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject_name)
            .issuer_name(issuer_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        )
        if san is not None:
            builder = builder.add_extension(
                x509.SubjectAlternativeName(san), critical=False
            )
        return builder.sign(issuer_key, hashes.SHA256())

    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Agent Bridge Test Root CA")])
    root_cert = _cert(root_name, root_name, root_key.public_key(), root_key, ca=True)

    intermediate_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    intermediate_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Agent Bridge Test Intermediate CA")]
    )
    intermediate_cert = _cert(
        intermediate_name, root_name, intermediate_key.public_key(), root_key, ca=True
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    leaf_cert = _cert(
        leaf_name,
        intermediate_name,
        leaf_key.public_key(),
        intermediate_key,
        ca=False,
        san=[
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ],
    )

    leaf_pem = leaf_cert.public_bytes(serialization.Encoding.PEM)
    intermediate_pem = intermediate_cert.public_bytes(serialization.Encoding.PEM)
    root_pem = root_cert.public_bytes(serialization.Encoding.PEM)
    without_root = tmp_path / "fullchain-no-root.pem"
    with_root = tmp_path / "fullchain-with-root.pem"
    without_root.write_bytes(leaf_pem + intermediate_pem)
    with_root.write_bytes(leaf_pem + intermediate_pem + root_pem)
    key_path = tmp_path / "leaf-key.pem"
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return {
        "without_root": without_root,
        "with_root": with_root,
        "key": key_path,
        "root": root_pem,
        "leaf": leaf_pem,
        "intermediate": intermediate_pem,
    }


def _tls_handshake(*, certfile: Path, keyfile: Path, cafile: Path) -> None:
    """启动一次性本地 TLS 服务并用 cafile 完成真实握手（失败抛 SSLError）。"""
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(certfile), keyfile=str(keyfile))
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    server_errors: list[BaseException] = []

    def serve_once() -> None:
        try:
            conn, _addr = listener.accept()
            with conn:
                with server_ctx.wrap_socket(conn, server_side=True) as tls:
                    tls.settimeout(2)
                    try:
                        tls.recv(1)
                    except OSError:
                        pass
        except BaseException as exc:  # 握手失败由客户端断言，不吞掉服务端异常
            server_errors.append(exc)
        finally:
            listener.close()

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    client_ctx = ssl.create_default_context(cafile=str(cafile))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                pass
    finally:
        try:
            listener.close()
        except OSError:
            pass
        thread.join(timeout=5)
    # 客户端握手成功时，服务端不应出现证书校验类错误；记录异常供排查。
    if server_errors:
        raise AssertionError(f"TLS server error: {server_errors[0]!r}")


def _assert_merged_bundle(env: dict[str, str], cert: Path, *, expected_dir: Path) -> Path:
    resolved = {env[name] for name in MANAGED_SUBPROCESS_CA_ENV_VARS}
    assert len(resolved) == 1
    bundle = Path(resolved.pop())
    assert bundle == expected_dir / MANAGED_CA_BUNDLE_FILENAME
    assert bundle.is_file()
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in env
    text = bundle.read_text(encoding="utf-8")
    assert cert.read_text(encoding="utf-8").strip() in text
    system_pem = system_ca_bundle_pem().strip()
    if system_pem:
        assert system_pem in text
    # 合并包本身可被 Python/OpenSSL 解析，并含至少系统根与服务器证书两份。
    assert text.count("BEGIN CERTIFICATE") >= cert.read_text(encoding="utf-8").count(
        "BEGIN CERTIFICATE"
    )
    ssl.create_default_context(cafile=str(bundle))
    return bundle


# -- helper 单元 --


def test_trust_env_only_injected_in_https_mode(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert

    # 未配置 server.toml：不注入且不创建配置文件/受管 CA 包。
    assert managed_subprocess_trust_env(wm_paths) == {}
    assert not wm_paths.server_config_path.exists()
    assert not (wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()

    # http 模式即使写了证书字段也不注入。
    _write_config(
        wm_paths,
        _http_config_text()
        + f'ssl_certfile = "{cert}"\nssl_keyfile = "{key}"\n',
    )
    assert managed_subprocess_trust_env(wm_paths) == {}
    assert not (wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()

    # https 模式写入合并 CA 包并注入三项变量，且不注入任何关闭校验的开关。
    _write_config(wm_paths, _https_config_text(cert, key))
    env = managed_subprocess_trust_env(wm_paths)
    bundle = _assert_merged_bundle(env, cert, expected_dir=wm_paths.run_dir)
    # NODE_EXTRA_CA_CERTS 是追加语义；SSL_CERT_FILE/REQUESTS_CA_BUNDLE 是替代语义，
    # 因此三项都指向含系统根 + 服务器证书的合并包，而不是裸证书文件。
    assert bundle != cert.resolve()
    assert local_mcp_url(wm_paths) == "https://127.0.0.1:9443/mcp"


def test_trust_env_https_missing_cert_raises_instead_of_skipping(
    wm_paths: AgentBridgePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_trust_env(monkeypatch)
    _write_config(wm_paths, 'host = "127.0.0.1"\nport = 8765\nmode = "https"\n')
    with pytest.raises(ValueError, match="ssl_certfile"):
        managed_subprocess_trust_env(wm_paths)
    assert not (wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()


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
    # 显式非空值原样保留；空字符串视为未设置，注入合并包路径。
    assert set(env) == {"SSL_CERT_FILE"}
    assert env["SSL_CERT_FILE"] == str(wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME)

    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/custom/node-ca.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/custom/requests-ca.pem")
    env = managed_subprocess_trust_env(wm_paths)
    assert set(env) == {"SSL_CERT_FILE"}

    # 三项全部显式设置时不再生成或注入任何受管包。
    fresh = AgentBridgePaths.from_root(wm_paths.root.parent / "all-explicit")
    _write_config(fresh, _https_config_text(cert, key))
    assert (
        managed_subprocess_trust_env(
            fresh,
            base_env={name: f"/custom/{name}" for name in MANAGED_SUBPROCESS_CA_ENV_VARS},
        )
        == {}
    )
    assert not (fresh.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()


def test_trust_env_raises_for_invalid_existing_config(
    wm_paths: AgentBridgePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_trust_env(monkeypatch)
    _write_config(wm_paths, 'host = "127.0.0.1"\nport = 8765\nmode = "bogus"\n')
    with pytest.raises(ValueError, match="mode"):
        managed_subprocess_trust_env(wm_paths)


def test_trust_env_certificate_chain_with_and_without_root(
    wm_paths: AgentBridgePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_trust_env(monkeypatch)
    chain = _build_three_level_chain(tmp_path)
    server_without = chain["without_root"]
    server_with = chain["with_root"]
    key = chain["key"]

    # 含根 CA：合并包中的服务器证书链保留 root，真实 TLS 握手成功。
    _write_config(wm_paths, _https_config_text(server_with, key))
    config = load_server_config(wm_paths)
    assert config.ssl_certfile == str(server_with.resolve())
    env_with = managed_subprocess_trust_env(wm_paths)
    bundle_with = Path(env_with["SSL_CERT_FILE"])
    assert chain["root"].strip().decode() in bundle_with.read_text(encoding="utf-8")
    _tls_handshake(certfile=server_with, keyfile=key, cafile=bundle_with)

    # 仅叶子 + 中间证书、不含根 CA：文档要求把根 CA 一并放入 ssl_certfile；
    # 缺失信任锚时真实 TLS 握手必须失败（不被合并系统根掩盖）。
    _write_config(wm_paths, _https_config_text(server_without, key))
    env_without = managed_subprocess_trust_env(wm_paths)
    bundle_without = Path(env_without["SSL_CERT_FILE"])
    assert chain["root"].strip().decode() not in bundle_without.read_text(encoding="utf-8")
    with pytest.raises(ssl.SSLCertVerificationError):
        _tls_handshake(certfile=server_without, keyfile=key, cafile=bundle_without)


@pytest.mark.skipif(shutil.which("node") is None, reason="node 未安装")
def test_node_extra_ca_certs_trusts_chain_with_root_only(
    wm_paths: AgentBridgePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Node 客户端真实握手：合并包含根时成功，无根时失败。"""
    _clear_trust_env(monkeypatch)
    chain = _build_three_level_chain(tmp_path)
    key = chain["key"]

    def node_fetch(certfile: Path, cafile: Path) -> subprocess.CompletedProcess[str]:
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(certfile=str(certfile), keyfile=str(key))
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def serve_once() -> None:
            try:
                conn, _ = listener.accept()
                with conn:
                    with server_ctx.wrap_socket(conn, server_side=True) as tls:
                        tls.settimeout(2)
                        try:
                            tls.recv(1)
                        except OSError:
                            pass
            except Exception:
                pass
            finally:
                listener.close()

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        script = (
            "const tls = require('tls');"
            f"const socket = tls.connect({{host: '127.0.0.1', port: {port}, "
            "rejectUnauthorized: true}, () => { socket.end(); process.exit(0); });"
            "socket.on('error', (e) => { console.error(e.code || e.message); process.exit(1); });"
        )
        try:
            return subprocess.run(
                ["node", "-e", script],
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "NODE_EXTRA_CA_CERTS": str(cafile)},
            )
        finally:
            try:
                listener.close()
            except OSError:
                pass
            thread.join(timeout=5)

    _write_config(wm_paths, _https_config_text(chain["with_root"], key))
    with_env = managed_subprocess_trust_env(wm_paths)
    ok = node_fetch(chain["with_root"], Path(with_env["NODE_EXTRA_CA_CERTS"]))
    assert ok.returncode == 0, ok.stderr

    _write_config(wm_paths, _https_config_text(chain["without_root"], key))
    without_env = managed_subprocess_trust_env(wm_paths)
    failed = node_fetch(chain["without_root"], Path(without_env["NODE_EXTRA_CA_CERTS"]))
    assert failed.returncode != 0
    assert "UNABLE_TO_GET_ISSUER_CERT" in failed.stderr or "CERT" in failed.stderr


def test_managed_bundle_readable_by_non_root_child(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    target_dir = tmp_path / "target-config"
    target_dir.mkdir(mode=0o700)
    env = managed_subprocess_trust_env(
        wm_paths,
        bundle_dir=target_dir,
        target_uid=os.getuid(),
        target_gid=os.getgid(),
    )
    bundle = Path(env["SSL_CERT_FILE"])
    assert bundle == target_dir / MANAGED_CA_BUNDLE_FILENAME
    assert core_config._path_readable_by(
        bundle, uid=os.getuid(), gid=os.getegid()
    )
    # 真实子进程读取受管包（测试通常以非 root 用户运行；root 下为 root 子进程）。
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; data = open(sys.argv[1], 'rb').read(); "
            "sys.exit(0 if b'BEGIN CERTIFICATE' in data else 1)",
            str(bundle),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


def test_trust_env_warns_and_skips_when_bundle_unreadable_for_target(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    monkeypatch.setattr(core_config, "_path_readable_by", lambda *a, **k: False)
    with caplog.at_level(logging.WARNING):
        env = managed_subprocess_trust_env(wm_paths)
    assert env == {}
    assert "不可读" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root 可读取任意权限文件，无法模拟其他用户")
def test_path_readable_by_simulates_target_permissions(tmp_path: Path) -> None:
    restricted = tmp_path / "restricted"
    restricted.mkdir()
    bundle = restricted / "ca.pem"
    bundle.write_text("BEGIN CERTIFICATE\n")
    bundle.chmod(0o600)
    assert core_config._path_readable_by(bundle, uid=os.getuid(), gid=os.getegid())
    assert not core_config._path_readable_by(
        bundle, uid=os.getuid() + 1, gid=os.getegid() + 1
    )
    bundle.chmod(0o644)
    restricted.chmod(0o700)
    assert not core_config._path_readable_by(
        bundle, uid=os.getuid() + 1, gid=os.getegid() + 1
    )



def test_trust_env_write_oserror_is_fail_soft(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    from agent_bridge.agent_workspace import safe_files

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(safe_files, "write_text_secure", boom)
    with caplog.at_level(logging.WARNING):
        assert managed_subprocess_trust_env(wm_paths) == {}
    assert "写入异常" in caplog.text
    assert not (wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()


def test_trust_env_bundle_path_is_directory_is_fail_soft(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    target_dir = tmp_path / "bundle-as-dir"
    target_dir.mkdir()
    bundle_path = target_dir / MANAGED_CA_BUNDLE_FILENAME
    bundle_path.mkdir()
    with caplog.at_level(logging.WARNING):
        assert managed_subprocess_trust_env(wm_paths, bundle_dir=target_dir) == {}
    assert "写入异常" in caplog.text
    assert bundle_path.is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root 可能绕过只读目录权限")
def test_trust_env_readonly_bundle_dir_is_fail_soft(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    target_dir = tmp_path / "readonly-bundle-dir"
    target_dir.mkdir()
    target_dir.chmod(0o555)
    try:
        with caplog.at_level(logging.WARNING):
            assert managed_subprocess_trust_env(wm_paths, bundle_dir=target_dir) == {}
    finally:
        target_dir.chmod(0o755)
    assert "写入异常" in caplog.text


def test_trust_env_skips_unchanged_bundle_write(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    from agent_bridge.agent_workspace import safe_files

    original = safe_files.write_text_secure
    writes: list[Path] = []

    def spy(path: Path, *args: Any, **kwargs: Any) -> bool:
        writes.append(Path(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(safe_files, "write_text_secure", spy)
    first = managed_subprocess_trust_env(wm_paths)
    second = managed_subprocess_trust_env(wm_paths)
    assert first == second
    assert len(writes) == 1


def test_bundle_copies_only_certificate_blocks_from_ssl_certfile(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    combined = tmp_path / "combined.pem"
    combined.write_text(
        "# SUPER-SECRET-COMMENT\n" + cert.read_text(encoding="utf-8")
        + key.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _write_config(wm_paths, _https_config_text(combined, key))
    env = managed_subprocess_trust_env(wm_paths)
    bundle = Path(env["SSL_CERT_FILE"])
    text = bundle.read_text(encoding="utf-8")
    assert cert.read_text(encoding="utf-8").strip() in text
    assert "PRIVATE KEY" not in text
    assert "SUPER-SECRET-COMMENT" not in text


def test_system_ca_bundle_enumerates_capath(
    tmp_path: Path,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert, _key = self_signed_cert
    capath = tmp_path / "capath"
    capath.mkdir()
    (capath / "abcd1234.0").write_bytes(cert.read_bytes())
    fake_verify = SimpleNamespace(
        cafile=None,
        openssl_cafile=None,
        capath=str(capath),
        openssl_capath=str(capath),
    )
    monkeypatch.setattr(core_config.ssl, "get_default_verify_paths", lambda: fake_verify)
    text = core_config.system_ca_bundle_pem(env={})
    assert cert.read_text(encoding="utf-8").strip() in text


def test_system_ca_bundle_uses_ssl_cert_dir_env(
    tmp_path: Path,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert, _key = self_signed_cert
    cert_dir = tmp_path / "env-cert-dir"
    cert_dir.mkdir()
    (cert_dir / "enterprise.pem").write_bytes(cert.read_bytes())
    fake_verify = SimpleNamespace(
        cafile=None,
        openssl_cafile=None,
        capath=None,
        openssl_capath=None,
    )
    monkeypatch.setattr(core_config.ssl, "get_default_verify_paths", lambda: fake_verify)
    text = core_config.system_ca_bundle_pem(env={"SSL_CERT_DIR": str(cert_dir)})
    assert cert.read_text(encoding="utf-8").strip() in text


def test_system_ca_bundle_warns_for_nonempty_capath_without_pem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_dir = tmp_path / "bad-capath"
    bad_dir.mkdir()
    (bad_dir / "not-a-cert").write_text("plain text", encoding="utf-8")
    fake_verify = SimpleNamespace(
        cafile=None,
        openssl_cafile=None,
        capath=str(bad_dir),
        openssl_capath=None,
    )
    monkeypatch.setattr(core_config.ssl, "get_default_verify_paths", lambda: fake_verify)
    with caplog.at_level(logging.WARNING):
        core_config.system_ca_bundle_pem(env={})
    assert "capath 目录非空" in caplog.text


def test_trust_env_without_system_roots_only_injects_node_extra_ca_certs(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    monkeypatch.setattr(core_config, "system_ca_bundle_pem", lambda env=None: "")
    with caplog.at_level(logging.WARNING):
        env = managed_subprocess_trust_env(wm_paths)
    assert set(env) == {"NODE_EXTRA_CA_CERTS"}
    bundle = Path(env["NODE_EXTRA_CA_CERTS"])
    assert bundle.is_file()
    assert cert.read_text(encoding="utf-8").strip() in bundle.read_text(encoding="utf-8")
    assert "跳过替代语义变量注入" in caplog.text

    fresh = AgentBridgePaths.from_root(wm_paths.root.parent / "no-system-roots-explicit-node")
    _write_config(fresh, _https_config_text(cert, key))
    assert (
        managed_subprocess_trust_env(
            fresh, base_env={"NODE_EXTRA_CA_CERTS": "/custom/node.pem"}
        )
        == {}
    )
    assert not (fresh.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()


# -- 工作台 adapter --


def _build_workspace_envs(
    paths: AgentBridgePaths, tmp_path: Path, *, https: bool
) -> tuple[dict[str, dict[str, str]], dict[str, Path]]:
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
        user="tester", uid=os.getuid(), gid=os.getegid(), home=tmp_path
    )
    dsh = DshWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    dsh_bot = DshBotWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    pi = PiWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    orca = OrcaWorkspaceAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    dsh_tui = DshTerminalAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    pi_tui = PiTerminalAdapter(configs=None, mcp_url=mcp_url, paths=paths)
    tmp_path.mkdir(parents=True, exist_ok=True)
    dirs = {
        name: tmp_path / f"config-{name}"
        for name in ("dsh", "dshbot", "dsh_tui", "pi", "pi_tui", "orca")
    }
    for directory in dirs.values():
        directory.mkdir(exist_ok=True)
    pi_env, _password = pi._build_env(
        identity, dirs["pi"], {"api_key": ""}, workspace=None, mark="m"
    )
    return (
        {
            "dsh": dsh._build_env(identity, dirs["dsh"], {}, mark="m"),
            "dshbot": dsh_bot._build_env(identity, dirs["dshbot"], {}, mark="m"),
            "dsh_tui": dsh_tui._build_env(identity, dirs["dsh_tui"], {}, mark="m"),
            "pi": pi_env,
            "pi_tui": pi_tui._build_env(
                identity, dirs["pi_tui"], {"api_key": ""}, workspace=None, mark="m"
            )[0],
            "orca": orca._build_env(identity, dirs["orca"], mark="m"),
        },
        dirs,
    )


def test_workspace_adapters_inject_merged_bundle_https_and_skip_http(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert

    _write_config(wm_paths, _https_config_text(cert, key))
    https_envs, dirs = _build_workspace_envs(
        wm_paths, tmp_path / "https", https=True
    )
    assert set(https_envs) == {"dsh", "dshbot", "dsh_tui", "pi", "pi_tui", "orca"}
    for name, env in https_envs.items():
        bundle = _assert_merged_bundle(env, cert, expected_dir=dirs[name])
        assert core_config._path_readable_by(
            bundle, uid=os.getuid(), gid=os.getegid()
        )

    _write_config(wm_paths, _http_config_text())
    http_envs, http_dirs = _build_workspace_envs(
        wm_paths, tmp_path / "http", https=False
    )
    for name, env in http_envs.items():
        for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
            assert var not in env, f"{name} 在 http 模式不应注入 {var}"
    for directory in http_dirs.values():
        assert not (directory / MANAGED_CA_BUNDLE_FILENAME).exists()


def test_workspace_plugin_and_terminal_launcher_env_wiring(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    from agent_bridge.agent_workspace.adapters.dsh import DshWorkspaceAdapter
    from agent_bridge.agent_workspace.launcher import LinuxIdentity
    from agent_bridge.agent_workspace.terminal_adapter import bridge_plan

    identity = LinuxIdentity(
        user="tester", uid=os.getuid(), gid=os.getegid(), home=tmp_path
    )
    config_dir = tmp_path / "plugin-config"
    config_dir.mkdir()
    adapter = DshWorkspaceAdapter(
        configs=None, mcp_url="https://127.0.0.1:8765/mcp", paths=wm_paths
    )
    plugin_env = adapter._plugin_env(identity, config_dir)
    bundle = _assert_merged_bundle(plugin_env, cert, expected_dir=config_dir)
    assert core_config._path_readable_by(
        bundle, uid=identity.uid, gid=identity.gid
    )

    terminal_env = adapter._build_env(identity, config_dir, {}, mark="")
    plan = bridge_plan(
        ["dsh", "--profile", "tui"],
        terminal_env,
        48700,
        tmp_path / "terminal.log",
        "DSH 终端",
    )
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert plan.env[var] == str(bundle)
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in plan.env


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
        user="tester", uid=os.getuid(), gid=os.getegid(), home=tmp_path
    )
    config_dir = tmp_path / "dsh"
    config_dir.mkdir()
    adapter = DshWorkspaceAdapter(
        configs=None, mcp_url="https://127.0.0.1:8765/mcp", paths=wm_paths
    )
    env = adapter._build_env(identity, config_dir, {}, mark="m")
    assert env["NODE_EXTRA_CA_CERTS"] == "/custom/node-ca.pem"
    assert env["SSL_CERT_FILE"] == str(config_dir / MANAGED_CA_BUNDLE_FILENAME)
    assert env["REQUESTS_CA_BUNDLE"] == str(config_dir / MANAGED_CA_BUNDLE_FILENAME)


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


def _acp_resolver_stubs(tmp_path: Path):
    from agent_bridge.agent_workspace.models import workspace_model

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

    return _Configs(), _Access(), lookup, home


def test_dsh_acp_binding_process_env_includes_https_trust_env(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))

    from agent_bridge.dsh.agent_runtime import DshAgentRuntimeResolver

    configs, access, lookup, home = _acp_resolver_stubs(tmp_path)
    resolver = DshAgentRuntimeResolver(
        configs=configs,
        access=access,
        passwd_lookup=lookup,
        config_reader=lambda **_: [],
        paths=wm_paths,
    )
    binding = resolver.resolve_execution("bob", "groupa")
    env = binding.process_env()
    dsh_home = Path(str(binding.dsh_home))
    bundle = _assert_merged_bundle(env, cert, expected_dir=dsh_home)
    assert dsh_home.is_dir()
    assert Path(env["DSH_HOME"]) == dsh_home
    assert core_config._path_readable_by(
        bundle, uid=os.getuid(), gid=os.getegid()
    )

    _write_config(wm_paths, _http_config_text())
    http_binding = resolver.resolve_execution("bob", "groupa")
    http_env = http_binding.process_env()
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert var not in http_env


def test_dsh_acp_spawn_merges_request_and_binding_trust_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.agent_runtime.adapters import dsh as dsh_module
    from agent_bridge.agent_runtime.adapters.dsh import _DshRun
    from agent_bridge.agent_runtime.types import CodingAgentRequest
    from agent_bridge.agent_workspace.launcher import LinuxIdentity

    captured: dict[str, Any] = {}

    class _Pipe:
        async def readline(self) -> bytes:
            return b""

    class _FakeProcess:
        stdout = _Pipe()
        stderr = _Pipe()
        stdin = None
        returncode = 0
        pid = 424242

        async def wait(self) -> int:
            return 0

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    request = CodingAgentRequest(
        prompt="hi",
        cwd=tmp_path,
        mcp_servers={},
        setting_sources=[],
        trust_env={
            "NODE_EXTRA_CA_CERTS": "/request-node.pem",
            "SSL_CERT_FILE": "/request-ssl.pem",
        },
    )
    identity = LinuxIdentity(
        user="tester", uid=os.getuid(), gid=os.getegid(), home=tmp_path
    )
    binding = SimpleNamespace(
        command="dsh",
        model="deepseek-flash",
        identity=identity,
        process_env=lambda: {
            "DSH_HOME": str(tmp_path / "dsh-home"),
            "SSL_CERT_FILE": "/binding-ssl.pem",
        },
    )
    run = _DshRun(request=request, command="dsh", model="deepseek-flash")

    async def run_spawn() -> None:
        client = await run._spawn(binding, tmp_path / "patch.yml", [])
        await client.cancel_tasks()
        await client.shutdown()

    asyncio.run(run_spawn())
    env = captured["kwargs"]["env"]
    # 合并顺序：os.environ → request.trust_env → binding.process_env（绑定覆盖请求）。
    assert env["NODE_EXTRA_CA_CERTS"] == "/request-node.pem"
    assert env["SSL_CERT_FILE"] == "/binding-ssl.pem"
    assert env["DSH_HOME"] == str(tmp_path / "dsh-home")


def test_agent_service_request_carries_merged_bundle_for_codex_like_runs(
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

    https_result = asyncio.run(service.run(prompt="hi", agent_name="https-run"))
    assert https_result.ok is True
    request_env = captured["request"].trust_env
    bundle = _assert_merged_bundle(
        request_env, cert, expected_dir=wm_paths.run_dir
    )
    # 合并包包含系统根 + 服务器证书：Codex 等使用「替代」语义的
    # SSL_CERT_FILE 仍能访问公共 HTTPS，而不是只信任本服务器证书。
    assert system_ca_bundle_pem().strip() in bundle.read_text(encoding="utf-8")

    _write_config(wm_paths, _http_config_text())
    http_result = asyncio.run(service.run(prompt="hi", agent_name="http-run"))
    assert http_result.ok is True
    assert captured["request"].trust_env == {}



def test_dsh_acp_run_uses_binding_bundle_and_skips_run_dir_bundle(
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

    class _FakeDshAgent:
        backend_key = "dsh"
        display_name = "DSH"
        source = "dsh_acp"
        capabilities = None
        supported_efforts = frozenset()

        def start(self, request):
            captured["request"] = request
            return _FakeRun()

    service = AgentBridgeService.create(wm_paths, {"root"}).agents
    service.coding_agents = CodingAgentRegistry(
        default_backend="dsh", agents=[_FakeDshAgent()]
    )
    result = asyncio.run(service.run(prompt="hi", agent_name="dsh-acp"))
    assert result.ok is True
    # DSH ACP 的受管 bundle 由 resolver 按目标 Linux 用户配置目录写入，
    # AgentService 不应再为它生成服务用户 run/ 下的无关 bundle。
    assert captured["request"].trust_env == {}
    assert not (wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME).exists()

def test_opencode_run_passes_trust_env_to_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.agent_runtime.adapters import opencode as opencode_module
    from agent_bridge.agent_runtime.adapters.opencode import OpenCodeCodingAgent
    from agent_bridge.agent_runtime.types import CodingAgentRequest

    seen: dict[str, Any] = {}

    class _FakeServer:
        def __init__(self, *, command: str) -> None:
            self.command = command
            self.trust_env: dict[str, str] | None = None

        async def start(self, *, cwd) -> None:
            seen["trust_env"] = dict(self.trust_env or {})

        async def request_json(self, method, path, *, params=None, payload=None):
            return {"id": "ses_123"}

        async def request_no_content(self, method, path, *, params=None, payload=None):
            return None

        async def stream_json_events(self, path, *, params=None):
            yield {"type": "session.idle", "properties": {"sessionID": "ses_123"}}

        async def close(self) -> None:
            return None

        async def abort(self) -> None:
            return None

    monkeypatch.setattr(opencode_module, "OpenCodeServerProcess", _FakeServer)
    request = CodingAgentRequest(
        prompt="hello",
        cwd=tmp_path,
        mcp_servers={},
        setting_sources=[],
        trust_env={"NODE_EXTRA_CA_CERTS": "/opencode-ca.pem"},
    )
    run = OpenCodeCodingAgent().start(request)

    async def collect_updates():
        return [update async for update in run.updates()]

    asyncio.run(collect_updates())
    assert seen["trust_env"] == {"NODE_EXTRA_CA_CERTS": "/opencode-ca.pem"}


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
        trust_env={"SSL_CERT_FILE": "/managed-bundle.pem"},
    )
    cli = JsonlCliProcess(request=request, args=["example"])

    async def run_cli() -> None:
        await cli.start()
        await cli.wait()

    asyncio.run(run_cli())
    env = captured["kwargs"]["env"]
    assert env["SSL_CERT_FILE"] == "/managed-bundle.pem"
    assert env.get("PATH") == os.environ.get("PATH")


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
        trust_env={"SSL_CERT_FILE": "/managed-bundle.pem"},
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
    assert env["SSL_CERT_FILE"] == "/managed-bundle.pem"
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
        "API_BASE": os.environ.get("AGENT_BRIDGE_API_BASE", ""),
    }
'''


def test_script_runtime_injects_merged_bundle_in_https_and_preserves_explicit(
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
    bundle_path = str(wm_paths.run_dir / MANAGED_CA_BUNDLE_FILENAME)
    result = service.scripts.test_script(
        actor="root",
        script_key="system.env_echo",
        script_params={},
        timeout_seconds=20,
    )["result"]
    assert result == {
        "NODE_EXTRA_CA_CERTS": bundle_path,
        "SSL_CERT_FILE": bundle_path,
        "REQUESTS_CA_BUNDLE": bundle_path,
        "TLS_DISABLED": "",
        "API_BASE": "https://127.0.0.1:9443",
    }
    bundle = Path(bundle_path)
    text = bundle.read_text(encoding="utf-8")
    assert cert.read_text(encoding="utf-8").strip() in text
    assert system_ca_bundle_pem().strip() in text

    # 调用方显式设置时保留原值，只补未设置的变量。
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/custom/node-ca.pem")
    explicit = service.scripts.test_script(
        actor="root",
        script_key="system.env_echo",
        script_params={},
        timeout_seconds=20,
    )["result"]
    assert explicit["NODE_EXTRA_CA_CERTS"] == "/custom/node-ca.pem"
    assert explicit["SSL_CERT_FILE"] == bundle_path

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
        "API_BASE": "http://127.0.0.1:8765",
    }



def test_script_runtime_preserves_api_base_when_bundle_write_fails(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.agent_workspace import safe_files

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

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(safe_files, "write_text_secure", boom)
    with caplog.at_level(logging.WARNING):
        result = service.scripts.test_script(
            actor="root",
            script_key="system.env_echo",
            script_params={},
            timeout_seconds=20,
        )["result"]
    assert result["API_BASE"] == "https://127.0.0.1:9443"
    assert result["NODE_EXTRA_CA_CERTS"] == ""
    assert result["SSL_CERT_FILE"] == ""
    assert result["REQUESTS_CA_BUNDLE"] == ""
    assert "写入异常" in caplog.text


def test_script_runtime_env_isolates_trust_injection_errors(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.system_config.scripts import service as scripts_service_module

    service = AgentBridgeService.create(wm_paths, {"root"})

    def boom(paths: Any) -> dict[str, str]:
        raise OSError("trust injection failed")

    monkeypatch.setattr(
        scripts_service_module, "managed_subprocess_trust_env", boom
    )
    with caplog.at_level(logging.WARNING):
        env = service.scripts._runtime_env(
            "root", {"workflow": {"enabled": False}}, None
        )
    assert env["AGENT_BRIDGE_API_BASE"] == "https://127.0.0.1:9443"
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert var not in env
    assert "证书信任注入失败" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root 可能绕过只读目录权限")
def test_script_runtime_env_keeps_api_base_with_readonly_bundle_dir(
    wm_paths: AgentBridgePaths,
    self_signed_cert: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_trust_env(monkeypatch)
    cert, key = self_signed_cert
    _write_config(wm_paths, _https_config_text(cert, key))
    from agent_bridge.app.service import AgentBridgeService

    service = AgentBridgeService.create(wm_paths, {"root"})
    wm_paths.run_dir.mkdir(parents=True, exist_ok=True)
    wm_paths.run_dir.chmod(0o555)
    try:
        env = service.scripts._runtime_env(
            "root", {"workflow": {"enabled": False}}, None
        )
    finally:
        wm_paths.run_dir.chmod(0o755)
    assert env["AGENT_BRIDGE_API_BASE"] == "https://127.0.0.1:9443"
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert var not in env
