#!/usr/bin/env bash
# The offline gate. Run `bash scripts/install.sh` first.
#
# Every stage runs, even after one fails, and the last line sums up the run.
# All Python runs with the checkout's own environment in .venv, whatever the
# caller has on PATH. No model account or network credential is needed: the
# suites use temporary homes and loopback model servers.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

# Usage: at_least COMMAND MAJOR MINOR. True when `COMMAND --version` reports
# MAJOR.MINOR or newer.
at_least() {
    local found major minor
    found=$("$1" --version 2>/dev/null | grep -Eo '[0-9]+\.[0-9]+' | head -n 1)
    [[ -n $found ]] || return 1
    major=${found%%.*}
    minor=${found#*.}
    ((major > $2 || (major == $2 && minor >= $3)))
}

missing=0
need() {
    printf 'check.sh: missing %s\n' "$1" >&2
    missing=$((missing + 1))
}

if [[ ! -x .venv/bin/python || ! -x .venv/bin/gearfifth || ! -x .venv/bin/ruff ]]; then
    need "the checkout environment .venv: run bash scripts/install.sh"
elif ! .venv/bin/python -c 'import sys, pytest, pytest_asyncio; sys.exit(sys.version_info < (3, 12))' \
    >/dev/null 2>&1; then
    need "Python 3.12 or newer with pytest in .venv: run bash scripts/install.sh"
fi
if ! at_least node 20 0; then
    need "Node.js 20 or newer as 'node' on PATH (found: $(node --version 2>/dev/null || echo none))"
fi
if ! at_least cargo 1 85; then
    need "Cargo 1.85 or newer as 'cargo' on PATH, for example from https://rustup.rs (found: $(cargo --version 2>/dev/null || echo none))"
fi
for tool in ps pgrep; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        need "'$tool' on PATH (Debian and Ubuntu package: procps)"
    fi
done
if ((missing)); then
    printf 'check.sh: install what is missing above, then run the gate again.\n' >&2
    exit 2
fi
# The tests run commands only in temporary folders outside the home folder and
# refuse every other one, so a temporary folder inside it would fail them all.
temporary=$(cd "${TMPDIR:-/tmp}" 2>/dev/null && pwd -P)
home=$(cd "$HOME" 2>/dev/null && pwd -P)
if [[ -n $temporary && -n $home && ($temporary == "$home" || $temporary == "${home%/}"/*) ]]; then
    printf 'check.sh: the temporary folder %s is inside the home folder %s; set TMPDIR to a folder outside it, for example TMPDIR=/tmp\n' \
        "$temporary" "$home" >&2
    exit 2
fi

# Some tests run `python3` from PATH, for example in TDD fixture projects.
# Put the checkout's environment first, so that is .venv's Python with pytest.
export PATH="$PWD/.venv/bin:$PATH"
export PYTHONUNBUFFERED=1
started=$SECONDS
total=16
number=0
passed=0
failed=""

stage() {
    local name=$1 began=$SECONDS
    shift
    number=$((number + 1))
    printf '\n==> [%d/%d] %s\n' "$number" "$total" "$name"
    if "$@"; then
        passed=$((passed + 1))
        printf '<== %s passed in %d s\n' "$name" $((SECONDS - began))
    else
        failed="$failed $name"
        printf '<== %s FAILED in %d s\n' "$name" $((SECONDS - began))
    fi
}

stage "ruff check" .venv/bin/ruff check
stage "ruff format" .venv/bin/ruff format --check
stage "pytest" .venv/bin/python -m pytest tests/python -rfEs
stage "node --test" node --test editors/vscode/test/*.test.js
for suite in smoke signals ui tdd features integrations memory output jobs risk approval strict; do
    stage "${suite}_cli" .venv/bin/python "scripts/${suite}_cli.py" --binary .venv/bin/gearfifth
done

elapsed=$((SECONDS - started))
if [[ -z $failed ]]; then
    printf '\nGate passed: %d of %d stages in %d min %d s.\n' "$passed" "$total" \
        $((elapsed / 60)) $((elapsed % 60))
else
    printf '\nGate FAILED: %d of %d stages failed (%s) in %d min %d s.\n' \
        $((total - passed)) "$total" "${failed# }" $((elapsed / 60)) $((elapsed % 60))
    exit 1
fi
