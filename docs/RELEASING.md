# Releasing

A maintainer releases Gear Fifth by hand. There is no publish workflow.
Run every command from the checkout root, on a clean `main`.

1. **Choose the version.** Set it in one place, the `__version__` line of
   `src/gearfifth/__init__.py`. `pyproject.toml` reads it from there, and `uv.lock`
   does not store the project version. The VS Code extension has its own
   version in `editors/vscode/package.json`, which this step does not change.
   Check that the lock still matches:

   ```sh
   uv lock --check
   ```

2. **Update the changelog.** In [CHANGELOG.md](../CHANGELOG.md), rename
   "Unreleased" to `[X.Y.Z] - YYYY-MM-DD`, add a new empty "Unreleased" section
   above it, and update the comparison links at the end of the file.

3. **Run the full gate** on macOS with Python 3.13:

   ```sh
   bash scripts/check.sh
   ```

   Its pytest stage includes `tests/python/test_check_wheel.py`, which installs
   the package as users install it, with `uv tool install` into temporary
   folders, and runs `gearfifth --version` and a first start from another
   folder. The summary must not list it as skipped. To run only that check:

   ```sh
   .venv/bin/python -m pytest tests/python/test_check_wheel.py
   ```

4. **Commit and tag.**

   ```sh
   git commit -am "chore(release): X.Y.Z"
   git tag -a vX.Y.Z -m "Gear Fifth X.Y.Z"
   ```

5. **Build** into `dist/`, which Git ignores:

   ```sh
   rm -rf dist
   uv build --out-dir dist
   uvx twine check dist/*
   tar tzf dist/gearfifth-X.Y.Z.tar.gz
   ```

   The sdist must hold only `src/gearfifth`, `tests/python`, `scripts`, the lockfile,
   the top-level `pyproject.toml`, `.gitignore`, `README.md`, `LICENSE` and
   `CHANGELOG.md`, the three files some tests read (`docs/MODELS.md`,
   `editors/vscode/media/app.js` and `editors/vscode/media/index.html`), and the
   generated `PKG-INFO`.

6. **Check the wheel** in a fresh environment, with a temporary home:

   ```sh
   venv="$(mktemp -d)/venv"
   uv venv "$venv"
   uv pip install -p "$venv/bin/python" dist/gearfifth-X.Y.Z-py3-none-any.whl
   for command in gearfifth gearfifth-server gearfifth-acp; do
       HOME="$(mktemp -d)" "$venv/bin/$command" --help >/dev/null || echo "$command failed"
   done
   HOME="$(mktemp -d)" "$venv/bin/gearfifth" --version
   ```

   `gearfifth --version` must print the version from step 1. Then check the
   wheel as a uv tool, in temporary folders, so your own tools stay as they are:

   ```sh
   base="$(mktemp -d)"
   UV_TOOL_DIR="$base/tools" UV_TOOL_BIN_DIR="$base/bin" uv tool install dist/gearfifth-X.Y.Z-py3-none-any.whl
   mkdir "$base/home"
   HOME="$base/home" "$base/bin/gearfifth" --version
   ```

7. **Publish.** Push the commit and the tag, then upload the wheel and the sdist
   from `dist/` where the project distributes releases, and attach both files
   to a GitHub release for the tag. Then run the install command of the README
   once, in temporary folders, and check the version it prints:

   ```sh
   base="$(mktemp -d)"
   UV_TOOL_DIR="$base/tools" UV_TOOL_BIN_DIR="$base/bin" uv tool install git+https://github.com/Vineet829/gearfifth@vX.Y.Z
   mkdir "$base/home"
   HOME="$base/home" "$base/bin/gearfifth" --version
   ```

8. **Start the next cycle.** Set `__version__` to the next development version,
   for example `X.Y.(Z+1).dev0`, so builds from `main` are not mistaken for the
   release. Users who installed with `git+https://github.com/Vineet829/gearfifth`
   get the newest commit of `main` with `uv tool upgrade gearfifth`, so they see
   that version too.

## When Gear Fifth is on a package index

Until then, users install from the repository with
`uv tool install git+https://github.com/Vineet829/gearfifth`, which builds the
newest commit of `main`. Once the wheel and the sdist are uploaded to a package
index such as PyPI:

- The install command becomes `uv tool install gearfifth`, and
  `uv tool upgrade gearfifth` takes the newest release instead of the newest
  commit of `main`. Change the command in `README.md` (Status and Install),
  `scripts/install.sh` (its help and last lines, and
  `tests/python/test_install_script.py`), `docs/LINUX_WINDOWS.md`,
  `docs/FRONTENDS.md` (the SOCKS proxy line) and the bug report template.
- Check the published install as in step 7, with `uv tool install gearfifth==X.Y.Z`
  in place of the `git+https` address.
