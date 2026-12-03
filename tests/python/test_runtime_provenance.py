"""A Python launcher stub cannot stand in for the implementation behind it."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

import gearfifth

REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "runtime_provenance", REPO / "scripts/runtime_provenance.py"
)
provenance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(provenance)


def test_source_changes_change_identity_without_changing_entrypoint(tmp_path, monkeypatch):
    package = tmp_path / "src/gearfifth"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('VERSION = "1"\n')
    implementation = package / "agent.py"
    implementation.write_text("def run(): return 1\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="gearfifth"\n')
    lock = tmp_path / "uv.lock"
    lock.write_text("version = 1\n")
    entrypoint = tmp_path / "gearfifth"
    entrypoint.write_text("#!/usr/bin/python3\nfrom gearfifth.agent import run\nrun()\n")
    inspected = {
        "package_root": str(package),
        "python_version": "3.13.12",
        "package_version": "1",
        "python_implementation": "CPython",
        "dependencies": [["gearfifth", "1"]],
        "python_executable": "/usr/bin/python3",
        "wheel_sha256": None,
    }
    monkeypatch.setattr(provenance, "_inspect_python", lambda *_: inspected)
    first = provenance.runtime_provenance(entrypoint)
    implementation.write_text("def run(): return 2\n")
    second = provenance.runtime_provenance(entrypoint)
    assert first["executable_sha256"] == second["executable_sha256"]
    assert first["source_sha256"] != second["source_sha256"]
    assert first["implementation_sha256"] != second["implementation_sha256"]
    assert provenance.runtime_provenance(entrypoint) == second
    lock.write_text("version = 2\n")
    third = provenance.runtime_provenance(entrypoint)
    assert third["source_sha256"] == second["source_sha256"]
    assert third["dependency_lock_sha256"] != second["dependency_lock_sha256"]
    assert third["implementation_sha256"] != second["implementation_sha256"]


def test_cache_files_do_not_change_source_identity(tmp_path):
    (tmp_path / "agent.py").write_text("VALUE = 1\n")
    first = provenance.package_manifest(tmp_path)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__/agent.cpython-313.pyc").write_bytes(b"cache")
    assert provenance.package_manifest(tmp_path) == first


def test_package_manifest_refuses_external_symlink(tmp_path):
    package = tmp_path / "gearfifth"
    package.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("PRIVATE = 1\n")
    (package / "agent.py").symlink_to(outside)
    with pytest.raises(ValueError, match="outside"):
        provenance.package_manifest(package)


def test_current_python_entrypoint_inspects_installed_package():
    identity = provenance.runtime_provenance(REPO / ".venv/bin/gearfifth")
    assert identity["kind"] == "python"
    assert Path(identity["package_root"]) == REPO / "src/gearfifth"
    assert len(identity["source_manifest"]) > 10
    assert identity["dependency_lock_sha256"]
    assert identity["python_version"]
    assert identity["implementation_sha256"] != identity["executable_sha256"]


def test_sh_launcher_in_a_long_checkout_path_names_its_interpreter(tmp_path):
    # uv and pip write this launcher instead of a direct interpreter line when
    # the interpreter path is too long for one, as in a deeply nested checkout.
    assert "'" not in sys.executable
    folder = tmp_path.joinpath(*["a-deliberately-long-checkout-folder"] * 6)
    folder.mkdir(parents=True)
    entrypoint = folder / "gearfifth"
    entrypoint.write_text(
        "#!/bin/sh\n"
        f"'''exec' '{sys.executable}' \"$0\" \"$@\"\n"
        "' '''\n"
        "import sys\n"
        "from gearfifth.cli import main\n"
        "sys.exit(main())\n"
    )
    entrypoint.chmod(0o755)
    assert len(str(entrypoint)) > 200
    version = subprocess.run([entrypoint, "--version"], capture_output=True, text=True, timeout=30)
    assert version.returncode == 0 and version.stdout.startswith("gearfifth "), version.stderr
    identity = provenance.runtime_provenance(entrypoint)
    assert identity["kind"] == "python"
    assert Path(identity["package_root"]) == Path(gearfifth.__file__).parent.resolve()
    assert identity["python_executable"] == sys.executable
    assert identity["implementation_sha256"] != identity["executable_sha256"]


def test_other_shell_scripts_are_still_refused(tmp_path):
    entrypoint = tmp_path / "gearfifth"
    entrypoint.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m gearfifth "$@"\n')
    with pytest.raises(ValueError, match="not a shell launcher"):
        provenance.runtime_provenance(entrypoint)
