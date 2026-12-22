from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge.core.config import AgentBridgePaths


@pytest.fixture(autouse=True)
def _stub_dsh_dump_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """单元测试不执行真实 ``dsh --dump-config``：只保留基础压缩器（无用户供应商）。

    需要模拟用户供应商的测试自行覆盖 ``injection.read_profile_entries``；真实
    DSH 进程测试在模块导入时保留原函数引用。
    """
    from agent_bridge.dsh import injection

    monkeypatch.setattr(
        injection, "read_profile_entries",
        lambda **_kwargs: [{"id": "compaction-basic", "name": "@deepseek-ai/dsh-compaction-basic"}],
    )


@pytest.fixture
def wm_paths(tmp_path: Path) -> AgentBridgePaths:
    return AgentBridgePaths.from_root(tmp_path / "agent-bridge")


@pytest.fixture
def self_signed_cert(tmp_path: Path) -> tuple[Path, Path]:
    """生成临时自签 PEM 证书与私钥（含 127.0.0.1/localhost SAN，私钥 0600）。"""
    import ipaddress
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return cert_path, key_path
