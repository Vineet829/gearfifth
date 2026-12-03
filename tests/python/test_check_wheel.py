"""What users install works on its own: the package as a uv tool, outside the checkout.

The gate runs this in its pytest stage. The install goes into temporary folders,
never into the user's own uv tools or PATH, and works offline once uv's cache
holds the locked packages, as it does after scripts/install.sh.
"""

import importlib.util
import re
import shutil
import sys
from pathlib import Path

import pytest

import gearfifth

REPO = Path(__file__).resolve().parents[2]


def load_check_wheel(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    spec = importlib.util.spec_from_file_location("check_wheel", REPO / "scripts/check_wheel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_the_package_installs_as_a_uv_tool_and_starts_from_another_folder(tmp_path, monkeypatch):
    check_wheel = load_check_wheel(monkeypatch)
    steps = check_wheel.check_tool_install(REPO, tmp_path, python=sys.executable)
    names = [step["name"] for step in steps]
    assert names == [
        "build wheel",
        "export locked versions",
        "uv tool install",
        "gearfifth --version",
        "first start without a terminal",
        "package origin",
        "uv tool uninstall",
    ]
    installed = next(step for step in steps if step["name"] == "uv tool install")
    # The commands were installed into the temporary executable folder.
    for command in ("gearfifth", "gearfifth-acp", "gearfifth-server"):
        assert command in installed["stdout"] + installed["stderr"]
    assert steps[3]["stdout"] == f"gearfifth {gearfifth.__version__}\n"


def test_messages_point_to_the_guides_online_not_to_files_of_the_checkout():
    """An installed Gear Fifth has no docs folder, so a message names the online guide."""
    assert gearfifth.DOCS_URL == "https://github.com/Vineet829/gearfifth/blob/main/docs/"
    local = re.compile(r"""(?<![\w/])(docs|scripts|editors)/[\w./-]+""")
    found = [
        f"{path.relative_to(REPO)}:{number}: {line.strip()}"
        for path in sorted((REPO / "src/gearfifth").rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if local.search(line) and "DOCS_URL =" not in line
    ]
    assert found == []
