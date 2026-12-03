# Python runtime provenance

The Python console executable is a small launcher script. Its SHA-256 alone
does not identify Gear Fifth's implementation: editing an imported module leaves that
launcher unchanged. A report that compares Gear Fifth runs therefore needs a record
of the code that actually ran.

`scripts/runtime_provenance.py` follows the console entrypoint's interpreter
without resolving away a virtual environment. It identifies the Gear Fifth package
that interpreter imports, then records:

- The separate `executable_sha256` of the launcher.
- A sorted `source_manifest` of package paths, byte lengths and SHA-256 values,
  excluding Python bytecode caches, and its combined `source_sha256`.
- The Python implementation/version and installed distribution versions.
- `dependency_lock_sha256` when the imported package belongs to a source checkout
  with an adjacent `uv.lock`.
- `wheel_sha256` when installation metadata supplies the wheel archive digest.
- `implementation_sha256`, combining executable, sources, interpreter version,
  dependencies and the available source lock. Installation paths are descriptive
  metadata and do not affect this digest.

Native executable reports remain supported: their implementation digest is the
executable digest. A shell launcher or an unidentifiable Python package is refused
rather than reported as a fully identified implementation.

This is a point-in-time source record, not a guarantee that a mutable checkout
stayed unchanged during a run. For comparative model trials, build a wheel, install
it into an isolated environment, retain that wheel and its digest, and avoid
editing the installation during the trial. Record the complete task outcome and
native usage separately; provenance is not evidence of model quality or savings.

Tests in `tests/python/test_runtime_provenance.py` verify that a source change
alters the implementation digest while leaving the launcher digest unchanged,
that bytecode caches do not change it, and that a symlink out of the package is
refused.
