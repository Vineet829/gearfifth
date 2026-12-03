"""Repository settings cannot activate executable or automatic-memory features."""

import pytest

from gearfifth.config import load_config
from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize(
    "section",
    [
        "[automatic_memory]\nenabled=true",
        "[teams]\nenabled=true",
        '[hooks.check]\ncommand="python3"',
        '[lsp_servers.python]\ncommand="pylsp"',
    ],
)
def test_repository_cannot_enable_executable_or_memory_integrations(tmp_path, section):
    home, project = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    (project / ".gearfifth").mkdir(parents=True)
    (project / ".gearfifth/config.toml").write_text(section)
    with pytest.raises(GearFifthError, match="Project config cannot"):
        load_config(project, home=home, trust_project=True)
    assert not load_config(project, home=home)["automatic_memory"]["enabled"]


def test_user_feature_configuration_is_normalized_without_starting_processes(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    project.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        "[automatic_memory]\nenabled=true\nmax_bytes=2048\n"
        "[teams]\nenabled=true\nmax_subagents=2\n"
        '[hooks.check]\ncommand="deliberately-missing-executable"\n'
    )
    config = load_config(project, home=home)
    assert config["automatic_memory"] == {"enabled": True, "max_bytes": 2048, "max_sources": 8}
    assert config["teams"] == {"enabled": True, "max_subagents": 2, "max_requests": 8}
    assert config["hooks"]["check"]["required"]
