from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge.core.config import (
    AgentBridgePaths,
    AgentRuntimeConfig,
    load_agent_runtime_config,
    load_backend_configs,
    load_mcp_config,
    load_server_config,
    save_agent_runtime_config,
    AgentBackendConfig,
)


def _write_config(config_dir: Path, content: str) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "server.toml").write_text(content, encoding="utf-8")


def test_no_backends_returns_empty(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, 'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n')
    backends = load_backend_configs(paths)
    assert backends == []


def test_single_backend_config(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, (
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
        '[backends.mock]\nbackend_type = "mock"\n'
    ))
    backends = load_backend_configs(paths)
    assert len(backends) == 1
    assert backends[0].slug == "mock"
    assert backends[0].backend_type == "mock"


def test_multiple_backend_configs(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, (
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
        '[backends.mock]\nbackend_type = "mock"\n\n'
        '[backends.ragflow]\nbackend_type = "ragflow"\nbase_url = "http://localhost:9380"\napi_key = "ragflow-test"\ntimeout = 120\n'
    ))
    backends = load_backend_configs(paths)
    assert len(backends) == 2
    slugs = {b.slug for b in backends}
    assert slugs == {"mock", "ragflow"}
    ragflow = next(b for b in backends if b.slug == "ragflow")
    assert ragflow.base_url == "http://localhost:9380"
    assert ragflow.api_key == "ragflow-test"
    assert ragflow.timeout == 120


def test_weknora_backend_config_reads_model_ids(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, (
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
        '[backends.weknora]\n'
        'backend_type = "weknora"\n'
        'base_url = "http://localhost"\n'
        'api_key = "wek-test"\n'
        'timeout = 120\n'
        'embedding_model_id = "emb-1"\n'
        'summary_model_id = "chat-1"\n'
        'rerank_model_id = "rerank-1"\n'
    ))
    backends = load_backend_configs(paths)
    weknora = backends[0]
    assert weknora.slug == "weknora"
    assert weknora.embedding_model_id == "emb-1"
    assert weknora.summary_model_id == "chat-1"
    assert weknora.rerank_model_id == "rerank-1"


def test_weknora_backend_config_rerank_optional(tmp_path: Path):
    """rerank_model_id is optional — absent in TOML → None."""
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, (
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
        '[backends.weknora]\n'
        'backend_type = "weknora"\n'
        'base_url = "http://localhost"\n'
        'api_key = "wek-test"\n'
        'embedding_model_id = "emb-1"\n'
        'summary_model_id = "chat-1"\n'
    ))
    backends = load_backend_configs(paths)
    assert backends[0].rerank_model_id is None


def test_backend_config_missing_required_field(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, (
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
        '[backends.ragflow]\nbase_url = "http://localhost:9380"\n'
    ))
    with pytest.raises(ValueError, match="backend_type"):
        load_backend_configs(paths)


def test_legacy_pageindex_backend_config_is_skipped_with_warning(tmp_path: Path, caplog) -> None:
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(paths.config_dir, (
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n'
        'default_backend = "pageindex-main"\n\n'
        '[backends.mock]\nbackend_type = "mock"\n\n'
        '[backends.pageindex-main]\nbackend_type = "pageindex"\n'
        'base_url = "http://litellm.internal/v1"\n'
    ))
    with caplog.at_level("WARNING"):
        backends = load_backend_configs(paths)
    assert [b.slug for b in backends] == ["mock"]
    assert "PageIndex 后端配置已忽略" in caplog.text
    assert "default_backend 指向已移除的 PageIndex 后端" in caplog.text
    assert "litellm.internal" not in caplog.text


def test_load_server_config_reads_default_backend(tmp_path):
    config_path = tmp_path / "server.toml"
    config_path.write_text(
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\ndefault_backend = "ragflow"\n',
        encoding="utf-8",
    )
    paths = AgentBridgePaths.from_root(tmp_path)
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copy2(config_path, paths.server_config_path)

    config = load_server_config(paths)
    assert config.default_backend == "ragflow"


def test_load_server_config_default_backend_none_when_missing(tmp_path):
    paths = AgentBridgePaths.from_root(tmp_path)
    config = load_server_config(paths)
    assert config.default_backend is None


def test_load_mcp_config_returns_defaults(tmp_path):
    paths = AgentBridgePaths.from_root(tmp_path)
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    # No [mcp] section in config
    config = load_mcp_config(paths)
    assert config.enabled is False
    assert config.transport == "stdio"


def test_load_mcp_config_reads_values(tmp_path):
    config_path = tmp_path / "server.toml"
    config_path.write_text(
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n[mcp]\nenabled = true\ntransport = "sse"\n',
        encoding="utf-8",
    )
    paths = AgentBridgePaths.from_root(tmp_path)
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copy2(config_path, paths.server_config_path)

    config = load_mcp_config(paths)
    assert config.enabled is True
    assert config.transport == "sse"


def test_load_agent_runtime_config_defaults_to_dsh(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    paths.config_dir.mkdir(parents=True, exist_ok=True)

    assert load_agent_runtime_config(paths) == AgentRuntimeConfig()


def test_load_agent_runtime_config_reads_agents_section(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(
        paths.config_dir,
        (
            'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
            '[agents]\n'
            'default = "opencode"\n\n'
            '[agents.opencode]\n'
            'type = "opencode"\n'
            'model = "anthropic/claude-sonnet-test"\n'
            'command = "/usr/local/bin/opencode"\n'
        ),
    )

    config = load_agent_runtime_config(paths)

    assert config.default_backend == "opencode"
    assert len(config.backends) == 1
    assert config.backends[0].slug == "opencode"
    assert config.backends[0].agent_type == "opencode"
    assert config.backends[0].model == "anthropic/claude-sonnet-test"
    assert config.backends[0].command == "/usr/local/bin/opencode"


def test_load_agent_runtime_config_rejects_slug_type_mismatch(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(
        paths.config_dir,
        (
            '[agents]\n'
            'default = "codex"\n\n'
            '[agents.pi]\n'
            'type = "codex"\n'
        ),
    )

    with pytest.raises(ValueError, match="slug 必须与 type 完全一致"):
        load_agent_runtime_config(paths)


def test_load_agent_runtime_config_requires_backend_type(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(
        paths.config_dir,
        (
            'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
            '[agents]\n'
            'default = "custom"\n\n'
            '[agents.custom]\n'
            'model = "x"\n'
        ),
    )

    with pytest.raises(ValueError, match="type"):
        load_agent_runtime_config(paths)


def test_save_agent_runtime_config_replaces_only_agents_section(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(
        paths.config_dir,
        (
            'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
            '[agents]\ndefault = "old"\n\n'
            '[agents.old]\ntype = "codex"\n\n'
            '[logging]\nlevel = "DEBUG"\n'
        ),
    )

    saved = save_agent_runtime_config(
        paths,
        AgentRuntimeConfig(
            default_backend="opencode",
            backends=(
                AgentBackendConfig(
                    slug="opencode",
                    agent_type="opencode",
                    command="opencode",
                    model="anthropic/claude-sonnet-4",
                ),
            ),
        ),
    )

    text = paths.server_config_path.read_text(encoding="utf-8")
    assert saved.default_backend == "opencode"
    assert '[logging]\nlevel = "DEBUG"' in text
    assert '[agents.old]' not in text
    assert '[agents.opencode]' in text
    assert 'command = "opencode"' in text
    assert load_agent_runtime_config(paths).default_backend == "opencode"


def test_save_agent_runtime_config_requires_default_backend_to_exist(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)

    with pytest.raises(ValueError, match="尚未配置"):
        save_agent_runtime_config(
            paths,
            AgentRuntimeConfig(default_backend="opencode", backends=()),
        )


def test_save_agent_runtime_config_rejects_slug_type_mismatch(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)

    with pytest.raises(ValueError, match="slug 必须与 type 完全一致"):
        save_agent_runtime_config(
            paths,
            AgentRuntimeConfig(
                backends=(AgentBackendConfig(slug="pi", agent_type="codex"),),
            ),
        )


def test_agent_runtime_config_accepts_codex_backend(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)

    saved = save_agent_runtime_config(
        paths,
        AgentRuntimeConfig(
            default_backend="codex",
            backends=(
                AgentBackendConfig(
                    slug="codex",
                    agent_type="codex",
                    command="codex",
                    model="gpt-5",
                ),
            ),
        ),
    )

    loaded = load_agent_runtime_config(paths)

    assert saved.default_backend == "codex"
    assert loaded.default_backend == "codex"
    assert loaded.backends[0].slug == "codex"
    assert loaded.backends[0].agent_type == "codex"
    assert loaded.backends[0].command == "codex"
    assert loaded.backends[0].model == "gpt-5"


def test_load_agent_runtime_config_reads_effort(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)
    _write_config(
        paths.config_dir,
        (
            '[agents]\n'
            'default = "codex"\n\n'
            '[agents.codex]\n'
            'type = "codex"\n'
            'effort = "xhigh"\n'
        ),
    )

    config = load_agent_runtime_config(paths)

    assert config.backends[0].slug == "codex"
    assert config.backends[0].effort == "xhigh"


def test_agent_runtime_config_roundtrips_effort(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)

    save_agent_runtime_config(
        paths,
        AgentRuntimeConfig(
            default_backend="codex",
            backends=(AgentBackendConfig(slug="codex", agent_type="codex", effort="medium"),),
        ),
    )

    text = paths.server_config_path.read_text(encoding="utf-8")
    assert 'effort = "medium"' in text
    assert load_agent_runtime_config(paths).backends[0].effort == "medium"


def test_agent_runtime_config_rejects_invalid_effort_characters(tmp_path: Path):
    paths = AgentBridgePaths.from_root(tmp_path)

    with pytest.raises(ValueError, match="effort 取值不合法"):
        save_agent_runtime_config(
            paths,
            AgentRuntimeConfig(
                default_backend="codex",
                backends=(AgentBackendConfig(slug="codex", agent_type="codex", effort="high;rm"),),
            ),
        )
