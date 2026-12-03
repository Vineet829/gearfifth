"""The signs of SPEC-2, section 2, from hand-written step facts: results and repeats,
slipping and going in circles, and how far the steps reach."""

import itertools
import subprocess
import time

import pytest

from gearfifth import command_lines
from gearfifth.activity import Reach, Sign
from gearfifth.signs import (
    REACH_CLASSES,
    StepFact,
    exit_tells,
    fact_of,
    is_result,
    is_test_run,
    reach_of,
    reach_summary,
    repeats,
    sign_of,
    untested_files,
)

S = 1000  # one second, in ms


def read(id, path, at, **extra):
    return StepFact(
        id, "read", key=f"read {path}", tool="read", subject=path, start_ms=at,
        end_ms=at + S, effects=("read",), **extra,
    )  # fmt: skip


def search(id, pattern, at):
    return StepFact(
        id, "read", key=f"grep {pattern}", tool="grep", subject=pattern, start_ms=at,
        end_ms=at + S, effects=("read",),
    )  # fmt: skip


def edit(id, path, at, *, added=1, removed=0, before="", after="", flags=(), **extra):
    return StepFact(
        id, "edit", key=f"edit {path}", tool="edit", subject=path, start_ms=at,
        end_ms=at + S, added=added, removed=removed, effects=("write",), before=before,
        after=after, flags=flags, **extra,
    )  # fmt: skip


def run(id, command, at, *, ok=True, length=5 * S, flags=(), state=None, **extra):
    refused = state == "refused"
    return StepFact(
        id, "run", key=f"shell {command}", tool="shell", subject=command, start_ms=at,
        end_ms=at + length, state=state or ("done" if ok else "failed"),
        exit_code=None if refused else 0 if ok else 1, is_test=is_test_run(command),
        effects=("execute",), flags=flags, **extra,
    )  # fmt: skip


def think(id, at, flags=()):
    return StepFact(id, "think", start_ms=at, end_ms=at + 2 * S, flags=flags)


def plan_done(id, at):
    return StepFact(id, "other", tool="update_plan", start_ms=at, end_ms=at, flags=("plan_done",))


# Which commands run tests, and what their exit status says ------------------------

RUNS_TESTS = """
pytest
pytest -q tests/test_a.py::test_b
py.test
.venv/bin/pytest -x
"$VENV/bin/pytest" -q
cd web && npm test
PYTHONPATH=src pytest -q
env CI=1 pytest
env KEY="$KEY" pytest
time pytest
nice -n 5 pytest
timeout -k 5 60 pytest
.venv/bin/python -m pytest
python -m pytest -k "a and b"
python3.13 -m pytest
python3 -X dev -m unittest discover -q -s tests
python3 -m tox
python manage.py test
python3 run_tests.py
./run_tests.sh
scripts/test.sh --fast
bash scripts/test.sh
bin/test
uv run pytest
uv run --with pytest -p 3.12 pytest
uv run -m pytest
uv run python -m pytest
poetry run pytest
pipenv run test
pdm run test:unit
hatch run test
rye run pytest
bundle exec rspec
npx vitest run
npx --yes jest@29
npx playwright test
bunx vitest
pnpm exec jest
yarn exec jest
npm test
npm t
CI=true npm test -- --watchAll=false
pytest --count 3
go test -count=1 ./...
mvn test -DskipTests=false
npm run test:unit
npm run -w pkg test
npm --prefix web test
yarn workspace x test
yarn --cwd web jest
pnpm --filter web test
bun test
deno test
deno task test
node --test
node --import tsx --test tests/
./node_modules/.bin/vitest run
cargo test
cargo +nightly test
cargo nextest run
go test ./...
swift test
dotnet test
mix test
gradle test
./gradlew :app:testDebugUnitTest
./gradlew check
mvn verify
./mvnw -q test
make check
make -s test
gmake check
make -C dir test
make test-unit
just test
task test
rake test
sbt test
lein test
zig build test
flutter test
bazel test //...
nx test app
turbo run test
meson test -C build
ninja test
composer test
php artisan test
xcodebuild -scheme App test
karma start
cypress run
ctest --output-on-failure
bash -c 'pytest -q'
sh -lc "cd web && npm test"
(cd web && npm test)
pytest 2>&1 | tail -20
pytest > out.txt 2>&1
pytest "$FILE" '$(not run)' "a \\"quoted\\" word" ${OPTIONS}
tox
tox -p auto
tox run -e py312
tox -re py311,py312
tox -epy3.12-django
nox
nox -s tests
nox -rs tests-3.12
nox --session=tests
nox --sessions lint tests
""".strip().splitlines()
RUNS_NO_TESTS = """
grep -rn pytest .
pip install pytest
npm install jest
cat tests/test_x.py
echo "npm test"
echo 'a; npm test'
echo a \\; npm test
git commit -m "cargo test passes"
ls tests
rm -rf .pytest_cache
sed -n 1,5p test.py
python3 -c "import pytest"
pytest --version
pytest --help
pytest --collect-only -q
go vet ./...
go test -c
cargo test --no-run
cargo test -- --list
which pytest
command -v pytest
code test.py
python3 test.py
node tests.js
python test_data_loader.py
python tests/test_parser.py
# pytest -q
ls # && pytest
test -f setup.py
/bin/test -f setup.py
[ -f run_tests.sh ]
npm run build
npm run build test
npm run test:lint
npm run pretest
npm add test
make test-data
make clean
make -n test
make -ik test
gmake -i test
make -C test all
just --show test
gradle build -x test
gradle help --task test
mvn package
mvn verify -DskipTests
tox -e lint
nox -s lint
tox -l
nox --list-sessions
uv run --help pytest
pytest --cache-show
go test -run '^$' -bench .
jest --listTests
vitest list
ctest -N
playwright show-report
cypress open
uv pip install pytest
uv add --dev pytest
cargo new test
cargo help test
dotnet new test
git checkout test
trunk check
act
./deploy.sh test
./latest.sh
node -e "test()"
node --check test.js
bash -n scripts/test.sh
sh -nc pytest
pytest "unterminated
pytest $(cat list
pytest &&
&& pytest
pytest ;; ls
pytest ( a
$(which pytest) -q
pytest $(git diff --name-only)
out=$(pytest a); pytest b
pytest "`cat list`"
if pytest; then echo yes; fi
for d in a b; do pytest $d; done
pytest() { true; }; pytest
! pytest
((pytest))
""".strip().splitlines()


@pytest.mark.parametrize("command", RUNS_TESTS)
def test_a_command_line_that_runs_tests_is_a_test_run(command):
    assert is_test_run(command)


@pytest.mark.parametrize("command", RUNS_NO_TESTS)
def test_a_command_line_that_only_names_tests_or_cannot_be_read_is_none(command):
    assert not is_test_run(command)


@pytest.mark.parametrize(
    "command",
    """
tox -elint
tox -epep8
tox -e lint
tox -e latest
tox -e test-lint
tox -av
tox -l
tox -m lint
tox config
tox devenv venv
tox exec -e py312 -- pytest
tox --sdistonly
nox --session lint
nox --session=lint
nox --sessions=lint,docs
nox -e lint
nox -t lint
nox -rs lint
nox -k "not slow"
./gradlew check -x test
./gradlew check -x :app:test
./gradlew check --exclude-task=test
go test -list=. ./...
go test -run=XXX -bench=.
go test -run XXX ./...
phpunit --list-groups
vendor/bin/phpunit --list-suites
bash run_tests.sh --help
sh scripts/test.sh --list
jest -o
jest --onlyChanged
jest --passWithNoTests
npm test -- --passWithNoTests
npm -v test
npx -v jest
mocha -V
cargo -V test
make -v test
python -V -m pytest
npm run test:typecheck
npm run test:tsc
make test-certs
make test-keys
make test-tokens
gradle testFixturesJar
tox --showconfig
tox --help-ini
nox --install-only
pytest --collectonly
pytest --setupplan
jest --pass-with-no-tests
jest --list-tests
python -i -m pytest
node -e "run()" --test
swift test --show-codecov-path
bazel test --nobuild //...
""".strip().splitlines(),
)
def test_a_runner_that_need_not_run_the_tests_here_is_no_test_run(command):
    assert exit_tells(command) is None


def test_a_test_run_may_stand_on_a_later_line_but_not_in_a_here_document_or_a_huge_line():
    assert is_test_run("cd web\nnpm test") and is_test_run("# first\n\npytest -q")
    assert is_test_run("cd web &&\n  npm test") and is_test_run("pytest \\\n  -q")
    assert not is_test_run("cat > notes <<'EOF'\npytest -q\nEOF")
    assert not is_test_run("bash <<EOF\npytest -q\nEOF")
    assert not is_test_run("pytest " + "a" * 20_000)
    assert not is_test_run("") and not is_test_run("\n;") and not is_test_run("(" * 9_000)


@pytest.mark.parametrize(
    ("command", "passed", "failed"),
    [
        ("pytest -q", True, True),
        ("cd web && npm test", True, True),
        ("cd web; npm test", True, True),
        ("cd web\nnpm test\n", True, True),
        ("(cd web && npm test)", True, True),
        ("sh -c 'cd web && npm test'", True, True),
        ("npm run build && npm test", True, True),
        # When the line succeeded its tests passed; when it did not, the push may have failed.
        ("npm test && git push", True, False),
        ("pytest || true", False, False),
        ("pytest || exit 1", False, False),
        ("pytest | tail -5", False, False),
        ("pytest 2>&1 | tee log", False, False),
        ("pytest; echo done", False, False),
        ("pytest\necho done", False, False),
        ("pytest &", False, False),
        ("pytest & wait", False, False),
        ("pytest a; pytest b", False, False),
        ("make build || make test", False, False),
        ("(pytest; echo done) && echo ok", False, False),
        ("sh -c 'pytest; echo done'", False, False),
        ("exit 0; pytest", False, False),
        ("(pytest;)", True, True),
        ("exec pytest", False, False),
        ("exec true; pytest", False, False),
        ("sh -c 'exec pytest a | cat'; pytest b", False, False),
        ("[ -f x ] || exit 0; pytest", False, False),
        ("trap 'exit 0' EXIT; pytest", False, False),
        ("pytest && exit 0", False, False),
    ],
)
def test_the_exit_status_tells_only_what_it_says_of_the_tests(command, passed, failed):
    assert exit_tells(command) == (passed, failed)


def test_the_real_shell_never_contradicts_what_the_status_is_said_to_tell(tmp_path):
    """Every way to join a test run that passes or fails with another command, run by sh."""
    log = tmp_path / "log"
    for name, body in {"pytest": 'echo "$1" >> "$LOG"; [ "$1" = ok ]', "other": "exit $1"}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    environment = {"PATH": f"{tmp_path}:/usr/bin:/bin", "LOG": str(log)}
    forms = ["{0}", "{0} && {1}", "{1} && {0}", "{0} || {1}", "{1} || {0}", "{0}; {1}", "{1}; {0}"]
    forms += ["{0} | cat", "({1}; {0})", "({0}; {1}) && {1}", "sh -c '{0}; {1}'", "{0}\n{1}"]
    forms += ["exit 0; {0}", "{1} && ({1}; {0})", "{0} && {0}", "set -e; {0}; {1}", "{1} & {0}"]
    for form, test, other in itertools.product(forms, ("ok", "bad"), ("other 0", "other 1")):
        command = form.format(f"pytest {test}", other)
        told = exit_tells(command)
        log.write_text("")
        code = subprocess.run(["/bin/sh", "-c", command], env=environment, timeout=30).returncode
        if told.passed and code == 0:
            assert log.read_text() and "bad" not in log.read_text(), command
        if told.failed and code != 0:
            # A chain that stopped before its test run counts as a test run that failed.
            assert "bad" in log.read_text() or "&&" in command, command


def test_reading_a_line_is_fast_and_its_answers_are_kept():
    lines = [f"cd web && npm run test:unit -- --shard {n}" for n in range(200)]
    started = time.process_time()
    for _ in range(50):
        assert all(map(is_test_run, lines))
    assert not is_test_run("a " * 8_000) and not is_test_run("uv run " * 2_000)
    assert time.process_time() - started < 2.0
    # Enough for a long task's different commands, and none of endless length.
    assert 1_000 < command_lines._told.cache_info().maxsize <= 4_096
    kept = command_lines._told.cache_info().currsize
    assert not is_test_run("pytest " + "x" * command_lines.MAX_COMMAND)
    assert command_lines._told.cache_info().currsize == kept


def test_a_step_s_fact_reads_the_whole_command_and_a_background_launch_tells_nothing():
    def fact(tool, command, status="success"):
        call = {"name": tool, "arguments": {"command": command}}
        return fact_of("c", {"call": call, "effects": ["execute"]}, status, at_ms=0)

    edited = edit("e", "a.py", 0)
    for command in ("pytest -q", "cd web\nnpm test"):
        passed = fact("shell", command)
        assert passed.is_test and is_result(passed, ())
        assert untested_files((edited, passed)) == {}
    for command in ("pytest | tail", "pytest || true", "cd web\nnpm test\necho done"):
        untold = fact("shell", command)
        assert untold.is_test and not is_result(untold, ())
        assert untested_files((edited, untold)) == {"a.py": 0}
    launched = fact("background", "npm test")
    assert launched.is_test and not is_result(launched, ())
    assert untested_files((edited, launched)) == {"a.py": 0}


# Results -------------------------------------------------------------------------


def test_a_result_is_a_passing_test_run_a_command_passing_after_failing_a_plan_item_or_the_reply():
    failed = run("r1", "pytest -q", 0, ok=False)
    assert not is_result(failed, ())
    assert is_result(run("r2", "pytest -q", 10 * S), (failed,))
    assert is_result(run("r3", "make build", 10 * S), (run("r0", "make build", 0, ok=False),))
    # A command that never failed, passing, is no result; a test run passing is.
    assert not is_result(run("r4", "ls -la", 0), ())
    assert is_result(run("r5", "pytest -q", 0), ())
    assert is_result(plan_done("p", 0), ())
    assert is_result(think("t", 0, flags=("reply",)), ())
    assert not is_result(think("t2", 0), ()) and not is_result(edit("e", "a.py", 0), ())


# Repeats -------------------------------------------------------------------------


def words(facts):
    return [repeat.what for repeat in repeats(facts)]


def test_the_same_command_failing_again_is_a_repeat_the_first_failure_is_not():
    facts = (run("1", "pytest -q", 0, ok=False), edit("2", "a.py", 6 * S))
    assert words(facts) == []
    assert words((*facts, run("3", "pytest -q", 8 * S, ok=False))) == ["failed again"]


def test_a_file_edited_again_after_a_failed_run_is_a_repeat():
    first = (edit("1", "a.py", 0), run("2", "pytest -q", 2 * S, ok=False))
    assert words((*first, edit("3", "a.py", 8 * S))) == ["edited again"]
    # Edited again with no failed run between, or a different file: no repeat.
    assert words((edit("1", "a.py", 0), edit("2", "a.py", 2 * S))) == []
    assert words((*first, edit("3", "b.py", 8 * S))) == []


def test_the_same_read_a_third_time_with_no_edit_between_is_a_repeat():
    reads = (read("1", "a.py", 0), read("2", "a.py", 2 * S))
    assert words(reads) == []
    assert words((*reads, read("3", "a.py", 4 * S))) == ["read again"]
    assert words((*reads, edit("e", "a.py", 3 * S), read("3", "a.py", 4 * S))) == []


def test_the_same_search_again_and_a_model_retry_are_repeats():
    assert words((search("1", "strip(", 0), search("2", "strip(", 2 * S))) == ["searched again"]
    assert words((search("1", "strip(", 0), search("2", "upper(", 2 * S))) == []
    assert words((think("t", 0, flags=("retry",)),)) == ["tried again"]


def test_a_file_back_to_a_state_it_had_earlier_is_a_repeat():
    facts = (
        edit("1", "a.py", 0, before="h0", after="h1"),
        edit("2", "a.py", 2 * S, before="h1", after="h2"),
        edit("3", "a.py", 4 * S, before="h2", after="h1"),
    )
    assert words(facts) == ["went back"]
    # Unknown contents or a new state: no repeat.
    assert words(facts[:2]) == [] and words((edit("1", "a.py", 0),)) == []


def test_in_tdd_the_first_failing_run_after_a_test_edit_is_no_repeat():
    tdd = ("tdd",)
    facts = (
        run("1", "pytest -q", 0, ok=False, flags=tdd),
        edit("2", "test_a.py", 6 * S, flags=("tdd", "test_file")),
        run("3", "pytest -q", 8 * S, ok=False, flags=tdd),
    )
    assert words(facts) == []
    # Outside TDD, or a second failure after that edit, it is.
    assert words((*facts, run("4", "pytest -q", 14 * S, ok=False, flags=tdd))) == ["failed again"]
    plain = tuple(
        StepFact(**{**fact.__dict__, "flags": ("test_file",) if fact.kind == "edit" else ()})
        for fact in facts
    )
    assert words(plain) == ["failed again"]


# Slipping and going in circles ---------------------------------------------------


def slipping_task():
    """C of SPEC-2: the tests fail at 0:44 and again, names.py edited 3 times, read 4."""
    return (
        read("r1", "names.py", 0),
        edit("e1", "names.py", 20 * S),
        run("t1", "pytest -q", 44 * S, ok=False),
        read("r2", "names.py", 60 * S),
        edit("e2", "names.py", 70 * S),
        run("t2", "pytest -q", 80 * S, ok=False),
        read("r3", "names.py", 100 * S),
        read("r4", "names.py", 110 * S),
        edit("e3", "names.py", 130 * S),
        read("r5", "names.py", 151 * S),
    )


def test_slipping_needs_two_repeats_and_six_steps_since_the_last_result():
    facts = slipping_task()
    sign = sign_of(facts)
    # Slipping from the sixth step, the second repeat: the second failing run at 1:20.
    assert sign == Sign(
        "slipping",
        ("pytest -q failed twice since 0:44", "names.py edited 3 times, read 5"),
        80 * S,
    )
    # Five steps since the last result: not yet.
    assert sign_of(facts[:5]) is None
    # One repeat in many steps: not slipping either.
    calm = (
        run("t1", "pytest -q", 0, ok=False),
        *(read(f"r{n}", f"f{n}.py", n * S) for n in range(9)),
    )
    assert len(repeats(calm)) == 0 and sign_of(calm) is None


def test_a_sign_ends_at_the_next_result():
    facts = slipping_task()
    assert sign_of((*facts, run("t3", "pytest -q", 160 * S))) is None
    assert sign_of((*facts, plan_done("p", 160 * S))) is None


def test_going_in_circles_a_command_failing_three_times_with_edits_between():
    facts = (
        run("t1", "pytest -q", 0, ok=False),
        edit("e1", "a.py", 6 * S),
        run("t2", "pytest -q", 8 * S, ok=False),
        edit("e2", "a.py", 14 * S),
        run("t3", "pytest -q", 16 * S, ok=False),
    )
    sign = sign_of(facts)
    assert sign.kind == "circles" and sign.since_ms == 16 * S
    assert sign.lines[0] == "pytest -q failed 3 times, with changes between"
    assert sign_of(facts[:4]) is None or sign_of(facts[:4]).kind != "circles"


def test_going_in_circles_a_file_back_to_an_earlier_state_twice():
    facts = (
        edit("1", "a.py", 0, before="h0", after="h1"),
        edit("2", "a.py", 2 * S, before="h1", after="h0"),
        edit("3", "a.py", 4 * S, before="h0", after="h1"),
    )
    sign = sign_of(facts)
    assert sign.kind == "circles" and sign.since_ms == 4 * S
    assert sign.lines[0] == "a.py went back to an earlier state twice"


def test_going_in_circles_the_same_step_with_the_same_outcome_three_times_in_a_row():
    facts = tuple(run(f"l{n}", "ls src", n * 2 * S) for n in range(3))
    sign = sign_of(facts)
    assert sign.kind == "circles" and sign.lines[0] == "ls src 3 times in a row, the same each time"
    # A different outcome breaks the row.
    broken = (*facts[:2], run("l2", "ls src", 4 * S, ok=False))
    assert sign_of(broken) is None


# Reach ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fact,reach",
    [
        (read("1", "a.py", 0), "look"),
        (search("1", "x", 0), "look"),
        (run("1", "ls -la", 0, flags=("safe",)), "look"),
        (edit("1", "src/a.py", 0), "files"),
        (edit("1", "pyproject.toml", 0), "project"),
        (edit("1", ".github/workflows/ci.yml", 0), "project"),
        (edit("1", "AGENTS.md", 0), "project"),
        (edit("1", "web/package-lock.json", 0), "project"),
        (run("1", "pytest -q", 0), "project"),
        (run("1", "./deploy.sh", 0, flags=("unknown",)), "project"),
        (run("1", "git commit -m x", 0, flags=("history",)), "protected"),
        (edit("1", ".env", 0, flags=("protected",)), "protected"),
        (edit("1", "/etc/hosts", 0, flags=("outside",)), "outside"),
        (StepFact("1", "read", tool="web_fetch", effects=("network",)), "network"),
        (run("1", "curl https://x.test", 0, flags=("network",)), "network"),
    ],
)
def test_each_step_reaches_its_class(fact, reach):
    assert reach in REACH_CLASSES and reach_of(fact) == reach


def test_a_prepared_action_reaches_its_class_too(tmp_path):
    def action(name, effects=(), **arguments):
        return {"call": {"name": name, "arguments": arguments}, "effects": list(effects)}

    workspace = str(tmp_path)
    assert reach_of(action("read", ["read"], path=f"{workspace}/a.py"), workspace) == "look"
    assert reach_of(action("edit", ["write"], path=f"{workspace}/a.py"), workspace) == "files"
    assert reach_of(action("edit", ["write"], path=f"{workspace}/Makefile"), workspace) == "project"
    assert reach_of(action("edit", ["write"], path="/elsewhere/a.py"), workspace) == "outside"
    assert reach_of(action("edit", ["write"], path=f"{workspace}/.git/config"), workspace) == (
        "protected"
    )
    assert reach_of(action("shell", ["execute"], command="make"), workspace) == "project"
    assert reach_of(action("web_fetch", ["network"], url="https://x.test"), workspace) == "network"


def test_the_reach_summary_says_the_furthest_class_the_fence_and_what_cannot_be_undone():
    facts = (
        read("1", "a.py", 0),
        edit("2", "a.py", 2 * S, asked=True, answer="yes", can_undo=True),
        run("3", "pytest -q", 4 * S, asked=True, answer="session", can_undo=True),
        run("4", "pytest -q", 12 * S, can_undo=True),
        run(
            "5", "./deploy.sh", 20 * S, flags=("unknown",), asked=True, answer="no", state="refused"
        ),
    )
    reach = reach_summary(facts, permission="ask")
    assert reach == Reach(
        furthest="project",
        fence="",
        past_fence=0,
        cannot_undo=0,
        unknown=0,
        rungs=(
            ("look", 1, "○"),
            ("files", 1, "◉"),
            ("project", 3, "◉◎⊘"),
            ("protected", 0, ""),
            ("outside", 0, ""),
            ("network", 0, ""),
        ),
    )
    # A fence below the furthest class, a step past Ask's line without a yes, and a
    # command that cannot be undone each count.
    loose = (
        *facts,
        run("6", "rm -rf build", 30 * S, can_undo=False),
        run("7", "./build.sh", 40 * S, flags=("unknown",), asked=True, answer="yes"),
    )
    reach = reach_summary(loose, fence="files", permission="ask")
    assert (reach.fence, reach.past_fence, reach.cannot_undo, reach.unknown) == ("files", 4, 1, 1)
    assert reach_summary(loose, permission="ask").past_fence == 1
    # Under Sandbox nothing is asked, so nothing passes the ask line.
    assert reach_summary(loose, permission="sandbox").past_fence == 0


# Bounded work --------------------------------------------------------------------


def long_task(count=300):
    facts = []
    for n in range(count):
        at = n * 9 * S
        kind = n % 5
        if kind == 0:
            facts.append(read(f"s{n}", f"src/m{n % 40}.py", at))
        elif kind == 1:
            facts.append(search(f"s{n}", f"name{n % 7}", at))
        elif kind == 2:
            facts.append(edit(f"s{n}", f"src/m{n % 40}.py", at, before=f"h{n}", after=f"h{n + 1}"))
        elif kind == 3:
            facts.append(run(f"s{n}", "cargo test", at, ok=n % 4 == 0))
        else:
            facts.append(think(f"s{n}", at))
    return tuple(facts)


def test_a_300_step_task_is_read_in_bounded_time():
    facts = long_task()
    started = time.perf_counter()
    sign_of(facts)
    reach_summary(facts, fence="files", permission="ask")
    took = time.perf_counter() - started
    assert took < 0.25, took


# A question or a model turn is never a step's result -------------------------------


def test_a_question_or_a_model_turn_never_counts_as_a_command_an_edit_or_a_pass():
    """Whatever their other fields say, facts of kind "you" and "think" are no command
    result, no repeat and no pass."""
    failed = run("p1", "pytest -q", 0, ok=False)
    for kind in ("you", "think"):
        passing = StepFact(
            "q", kind, key="shell pytest -q", tool="shell", subject="pytest -q",
            start_ms=6 * S, end_ms=7 * S, state="done", exit_code=0, is_test=True,
        )  # fmt: skip
        assert not is_result(passing, (failed,)), kind
        failing = StepFact(**{**passing.__dict__, "id": "q2", "state": "failed", "exit_code": 1})
        posing = (
            StepFact("x", kind, key="edit a.py", tool="edit", subject="a.py", start_ms=9 * S),
            StepFact("y", kind, key="read a.py", tool="read", subject="a.py", start_ms=10 * S),
            StepFact("z", kind, key="grep x", tool="grep", subject="x", start_ms=11 * S),
        )
        facts = (failed, edit("e1", "a.py", 5 * S), passing, failing, *posing, *posing, *posing)
        assert words(facts) == [], kind
        assert sign_of((*facts, run("p2", "pytest -q", 20 * S, ok=False))) is None, kind
