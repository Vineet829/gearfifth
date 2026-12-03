"""Fingerprint the implementation behind a native binary or Python console entry.

A Python entrypoint is only a launcher stub. Its digest is retained separately
from the imported package manifest, interpreter, and dependency versions. This
module makes no model requests and never reads credentials or historical reports.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

MAX_PACKAGE_FILES = 10_000
MAX_PACKAGE_BYTES = 256 * 1024 * 1024

_INSPECT = """
import importlib.metadata
import importlib.util
import json
import platform
import sys
from pathlib import Path
spec = importlib.util.find_spec('gearfifth')
if spec is None or spec.origin is None:
    raise SystemExit(3)
distribution = importlib.metadata.distribution('gearfifth')
direct = distribution.read_text('direct_url.json')
direct = json.loads(direct) if direct else {}
archive = direct.get('archive_info', {})
hashes = archive.get('hashes', {})
print(json.dumps({
    'package_root': str(Path(spec.origin).parent.resolve()),
    'package_version': distribution.version,
    'python_version': platform.python_version(),
    'python_implementation': platform.python_implementation(),
    'python_executable': sys.executable,
    'dependencies': sorted({(d.metadata['Name'], d.version) for d in importlib.metadata.distributions() if d.metadata['Name']}),
    'wheel_sha256': hashes.get('sha256'),
}))
"""


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _hash_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def package_manifest(package_root: Path) -> list[dict]:
    """Hash runtime package files; caches do not alter implementation identity."""
    root = Path(package_root).resolve(strict=True)
    manifest = []
    total_bytes = 0
    for directory, folders, files in os.walk(root, followlinks=False):
        folders[:] = sorted(name for name in folders if name != "__pycache__")
        for name in sorted(files):
            if name.endswith((".pyc", ".pyo")):
                continue
            path = Path(directory) / name
            if not path.resolve(strict=True).is_relative_to(root):
                raise ValueError("Cannot fingerprint package files linked outside its source tree")
            if not path.is_file():
                raise ValueError("Cannot fingerprint a nonregular package source file")
            size = path.stat().st_size
            total_bytes += size
            if len(manifest) >= MAX_PACKAGE_FILES or total_bytes > MAX_PACKAGE_BYTES:
                raise ValueError("Package exceeds provenance file or byte limits")
            manifest.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "bytes": size,
                    "sha256": _hash_file(path),
                }
            )
        if any((Path(directory) / name).is_symlink() for name in folders):
            raise ValueError("Cannot fingerprint a package containing a linked source directory")
    if not manifest:
        raise ValueError("Cannot fingerprint an empty Python package")
    return sorted(manifest, key=lambda entry: entry["path"])


def _python_from_sh_launcher(header: bytes) -> list[str] | None:
    """Return the interpreter named by the /bin/sh launcher that uv and pip write.

    They write it instead of a direct interpreter line when the interpreter path
    is too long for one, for example in a deep checkout, or contains spaces.
    Line 2 is ``'''exec' '<python>' "$0" "$@"`` for the shell; line 3 closes
    the string that hides line 2 from Python. Any other shell script is None.
    """
    lines = header.split(b"\n", 3)
    if len(lines) < 4 or lines[0].rstrip() != b"#!/bin/sh" or lines[2] != b"' '''":
        return None
    try:
        words = shlex.split(lines[1].decode())
    except (ValueError, UnicodeError):
        return None
    if len(words) != 4 or words[0] != "exec" or words[2:] != ["$0", "$@"]:
        return None
    return [words[1]]


def _python_from_shebang(header: bytes) -> list[str] | None:
    if not header.startswith(b"#!"):
        return None
    try:
        command = shlex.split(header[2:].splitlines()[0].decode())
    except (ValueError, UnicodeError):
        raise ValueError("Cannot inspect the executable's interpreter line") from None
    if not command:
        raise ValueError("Executable has an empty interpreter line")
    if Path(command[0]).name == "env":
        command = command[1:]
        if command and command[0] == "-S":
            command = command[1:]
        if not command or command[0].startswith("-") or "=" in command[0]:
            raise ValueError("Use a direct Python console entrypoint for reproducible evidence")
        interpreter = shutil.which(command[0])
        if interpreter is None:
            raise ValueError("The console entrypoint's Python interpreter is unavailable")
        command[0] = interpreter
    if command == ["/bin/sh"]:
        command = _python_from_sh_launcher(header) or command
    if not Path(command[0]).name.startswith(("python", "pypy")):
        raise ValueError("Fingerprint the actual executable, not a shell launcher")
    # Preserve virtualenv symlinks: resolving one selects the base environment.
    command[0] = str(Path(command[0]).expanduser().absolute())
    return command


def _inspect_python(entrypoint: Path, interpreter: list[str]) -> dict:
    probe = subprocess.run(
        [*interpreter, "-B", "-c", _INSPECT],
        cwd=entrypoint.parent,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    if probe.returncode != 0 or len(probe.stdout) > 1024 * 1024:
        raise ValueError("Cannot inspect the Python Gear Fifth package used by this executable")
    try:
        return json.loads(probe.stdout)
    except ValueError:
        raise ValueError("Python runtime provenance probe returned invalid metadata") from None


def runtime_provenance(binary: str | Path) -> dict:
    """Return additive evidence, failing closed if Python sources cannot be identified.

    ``implementation_sha256`` binds entrypoint, source manifest, interpreter
    version, installed distributions, and the source checkout lock when present.
    Paths are descriptive metadata and do not change the implementation digest.
    """
    entrypoint = Path(binary).expanduser().absolute()
    with entrypoint.open("rb") as source:
        header = source.read(4096)
    executable_sha256 = _hash_file(entrypoint)
    identity = {"schema_version": 1, "executable_sha256": executable_sha256}
    interpreter = _python_from_shebang(header)
    if interpreter is None:
        identity.update(kind="native", implementation_sha256=executable_sha256)
        return identity
    inspected = _inspect_python(entrypoint, interpreter)
    package_root = Path(inspected["package_root"])
    manifest = package_manifest(package_root)
    identity.update(kind="python", **inspected)
    identity["source_manifest"] = manifest
    identity["source_sha256"] = hashlib.sha256(_canonical(manifest)).hexdigest()
    # Only a source checkout's adjacent lock describes its editable installation;
    # do not accidentally attach a parent repository's lock to an installed wheel.
    project_root = (
        package_root.parent.parent if package_root.parent.name == "src" else package_root.parent
    )
    lock = project_root / "uv.lock"
    if (project_root / "pyproject.toml").is_file() and lock.is_file():
        identity["dependency_lock_sha256"] = _hash_file(lock)
    inputs = {
        key: identity[key]
        for key in (
            "kind",
            "executable_sha256",
            "source_sha256",
            "python_version",
            "python_implementation",
            "dependencies",
        )
    }
    if "dependency_lock_sha256" in identity:
        inputs["dependency_lock_sha256"] = identity["dependency_lock_sha256"]
    identity["implementation_sha256"] = hashlib.sha256(_canonical(inputs)).hexdigest()
    return identity
