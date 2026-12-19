from pathlib import Path

import pytest

from okf_retrieval.mcp_server import resolve_root, resolve_root_info


def _make_bundle(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "index.md").write_text("---\ntitle: Test\nokf_version: '0.3'\n---\n", encoding="utf-8")
    return path.resolve(strict=True)


def test_resolve_root_priority_and_vaults(tmp_path: Path, monkeypatch) -> None:
    explicit = _make_bundle(tmp_path / "explicit")
    env_bundle = _make_bundle(tmp_path / "env")
    mcp_ws = tmp_path / "mcp_project"
    mcp_ws.mkdir()
    mcp_bundle = _make_bundle(mcp_ws / ".mneme")
    ws_dir = tmp_path / "workspace" / "sub"
    ws_dir.mkdir(parents=True)
    ws_bundle = _make_bundle(tmp_path / "workspace" / ".mneme")
    cfg_bundle = _make_bundle(tmp_path / "configured")
    work_vault = _make_bundle(tmp_path / "work_vault")

    cfg_home = tmp_path / "xdg_config"
    (cfg_home / "mneme").mkdir(parents=True)
    (cfg_home / "mneme" / "config.toml").write_text(
        f'default = "{cfg_bundle}"\n\n[vaults]\nwork = "{work_vault}"\n',
        encoding="utf-8",
    )
    data_home = tmp_path / "xdg_data"

    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("MNEME_MEMORY_DIR", str(env_bundle))

    # 1. Named vault wins over everything
    info = resolve_root_info(explicit, vault="work", cwd=ws_dir, mcp_roots=[mcp_ws])
    assert info.path == work_vault
    assert info.source == "vault"
    assert info.vault == "work"

    with pytest.raises(ValueError, match="unknown vault"):
        resolve_root_info(None, vault="missing")

    # 2. Explicit wins over env/mcp/workspace/config/xdg
    assert resolve_root(explicit, cwd=ws_dir) == explicit
    # 3. Env wins over mcp/workspace/config/xdg
    assert resolve_root_info(None, cwd=ws_dir, mcp_roots=[mcp_ws]).path == env_bundle

    # 4. MCP roots/list wins over cwd and global config
    monkeypatch.delenv("MNEME_MEMORY_DIR", raising=False)
    mcp_info = resolve_root_info(None, cwd=ws_dir, mcp_roots=[mcp_ws])
    assert mcp_info.path == mcp_bundle
    assert mcp_info.source == "mcp-root"

    # 5. Workspace .mneme wins over global config
    ws_info = resolve_root_info(None, cwd=ws_dir)
    assert ws_info.path == ws_bundle
    assert ws_info.source == "workspace"

    # 6. Global config wins over XDG default when workspace has no bundle
    empty_ws = tmp_path / "plain_project"
    empty_ws.mkdir()
    cfg_info = resolve_root_info(None, cwd=empty_ws)
    assert cfg_info.path == cfg_bundle
    assert cfg_info.source == "config"

    # 7. XDG default auto-initializes when no config exists
    (cfg_home / "mneme" / "config.toml").unlink()
    auto_info = resolve_root_info(None, cwd=empty_ws)
    assert auto_info.path == (data_home / "mneme" / "memory").resolve(strict=True)
    assert auto_info.source == "xdg"
    assert (auto_info.path / "index.md").is_file()
