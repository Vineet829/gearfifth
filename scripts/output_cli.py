#!/usr/bin/env python3
"""Recoverable command output through the full CLI, with no model credentials."""

import argparse
import json
import re
from pathlib import Path

from features_cli import current, fixture, skip_without_isolation


def payload(f):
    lines = [f"record-{i:04d}: value-{i * 7919 + 17}\n" for i in range(1000)]
    (f.project / "payload.txt").write_text("".join(lines))
    return lines[500].strip()


def log_id(text):
    match = re.search(r"saved output id=(cmd-[A-Za-z0-9_-]{12})", text)
    assert match, text
    return match.group(1)


def selective_recall_and_resume_without_reexecution(binary):
    for sandbox in [False, True]:
        if sandbox and skip_without_isolation(binary, "recall from an isolated command"):
            continue
        with fixture(binary) as f:
            expected = payload(f)
            # Linux shell commands may change existing files but not create new ones.
            (f.project / "count").write_text("")
            f.configure(limits={"tool_output_max_bytes": 1024})
            selected, listed = [], []

            def respond(body):
                task, results = current(body)
                names = [t["function"]["name"] for t in body["tools"]]
                if "feature-resumed" in task:
                    if not results:
                        return [("output", {"id": selected[0], "stream": "stderr"})]
                    assert json.loads(results[-1]["content"])["text"] == "separate-error\n"
                    return "Recovered stderr."
                if not results:
                    # The tool list stays fixed, so the cached request prefix does too.
                    assert "output" in names
                    listed.append(names)
                    return [
                        (
                            "shell",
                            {
                                "command": "printf 'once\\n' >> count; cat payload.txt; printf 'separate-error\\n' >&2"
                            },
                        )
                    ]
                if len(results) == 1:
                    assert names == listed[0]
                    text = results[0]["content"]
                    assert expected not in text and len(text.encode()) <= 1024
                    selected.append(log_id(text))
                    return [("output", {"id": selected[0], "query": "record-0500:"})]
                page = json.loads(results[-1]["content"])
                assert expected in page["text"] and page["capture_complete"]
                assert page["query_found"] and page["next_offset"] is not None
                assert len(results[-1]["content"].encode()) <= 1024
                assert sum(len(r["content"].encode()) for r in results) <= 2048
                return "Recovered the requested record."

            f.server.respond = respond
            flags = ["--json", "--sandbox"] if sandbox else []
            f.run(*flags, "feature-output", input="y\n")
            f.run("--continue", "--", "feature-resumed")
            assert (f.project / "count").read_text() == "once\n"
            files = list((f.home / ".gearfifth/output").glob("*/cmd-*/stdout"))
            assert (
                len(files) == 1
                and files[0].read_bytes() == (f.project / "payload.txt").read_bytes()
            )
            result = f.run(
                "--continue", input=f"/details logs\n/details logs {selected[0]} stderr\n/quit\n"
            )
            assert selected[0] in result.stdout and "separate-error" in result.stdout
            assert len([r for r in f.events() if r["kind"]["type"] == "user_message"]) == 2


def forgotten_or_corrupt_logs_do_not_rerun_commands(binary):
    for corrupt in [False, True]:
        with fixture(binary) as f:
            payload(f)
            f.configure(limits={"tool_output_max_bytes": 1024})
            f.server.respond = lambda body: (
                [("shell", {"command": "printf 'once\\n' >> count; cat payload.txt"})]
                if not current(body)[1]
                else "Done."
            )
            f.run("feature-create-log", input="y\n")
            path = next((f.home / ".gearfifth/output").glob("*/cmd-*/stdout"))
            identifier = path.parent.name
            if corrupt:
                text = path.read_bytes()
                path.write_bytes(b"X" + text[1:])
            else:
                f.run("--continue", input=f"/details logs forget {identifier}\n/quit\n")
                assert not path.exists()

            def recall(body):
                _, results = current(body)
                if not results:
                    return [("output", {"id": identifier, "query": "record-0500"})]
                assert ("integrity" if corrupt else "expired") in results[0]["content"]
                return "That log cannot be recovered."

            f.server.respond = recall
            f.run("--continue", "--", "feature-recall-log")
            assert (f.project / "count").read_text() == "once\n"


def unavailable_store_does_not_repeat_or_prevent_approved_execution(binary):
    with fixture(binary) as f:
        (f.home / ".gearfifth/output").write_text("not a directory")
        f.server.respond = lambda body: (
            [("shell", {"command": "printf 'once\\n' >> count; printf 'done\\n'"})]
            if not current(body)[1]
            else "Done."
        )
        f.run("feature-storage-failure", input="y\n")
        assert (f.project / "count").read_text() == "once\n"
        result = next(
            e["kind"]["result"] for e in f.events() if e["kind"]["type"] == "tool_finished"
        )
        assert result["status"] == "success" and "log unavailable" in result["output"]


def small_output_has_no_extra_result_text_and_scope_does_not_leak(binary):
    with fixture(binary) as f:
        f.server.respond = lambda body: (
            [("shell", {"command": "printf 'short'"})] if not current(body)[1] else "Done."
        )
        f.run("feature-small", input="y\n")
        result = next(
            e["kind"]["result"] for e in f.events() if e["kind"]["type"] == "tool_finished"
        )
        assert result["output"] == "short\nexit 0", result
        identifier = next((f.home / ".gearfifth/output").glob("*/cmd-*/stdout")).parent.name
        other = f.project / "other"
        other.mkdir()
        f.command = [binary, "--workspace", str(other)]

        def recall(body):
            _, results = current(body)
            # The tool is always listed; another project's log stays out of reach.
            assert any(t["function"]["name"] == "output" for t in body["tools"])
            if not results:
                return [("output", {"id": identifier})]
            assert "expired" in results[0]["content"] and "short" not in results[0]["content"]
            return "No output for this project."

        f.server.respond = recall
        f.run("--mode", "plan", "feature-other-project")


def recalled_output_cannot_substitute_for_tdd_evidence(binary):
    with fixture(binary) as f:
        (f.project / "calc.py").write_text("def add(a, b): return a - b\n")
        f.server.respond = lambda body: (
            [("shell", {"command": "printf 'Ran 1 test\\nOK\\n'"})]
            if not current(body)[1]
            else "Done."
        )
        f.run("feature-old-test-output", input="y\n")
        identifier = next((f.home / ".gearfifth/output").glob("*/cmd-*/stdout")).parent.name
        steps = iter(
            [
                ("output", {"id": identifier}),
                ("edit", {"path": "calc.py", "old": "a - b", "new": "a + b"}),
            ]
        )

        def respond(_body):
            step = next(steps, None)
            return [step] if step else "Done."

        f.server.respond = respond
        result = f.run(
            "--mode",
            "tdd",
            "--continue",
            "--",
            "feature-tdd-log @calc.py",
            input="y\n",
            success=False,
        )
        assert result.returncode != 0
        assert "a - b" in (f.project / "calc.py").read_text()
        kinds = [e["kind"] for e in f.events()]
        assert any(k["type"] == "tool_call_rejected" for k in kinds)
        assert any(
            k["type"] == "tool_finished" and '"capture_complete":true' in k["result"]["output"]
            for k in kinds
        )


def main():
    tests = [
        selective_recall_and_resume_without_reexecution,
        forgotten_or_corrupt_logs_do_not_rerun_commands,
        unavailable_store_does_not_repeat_or_prevent_approved_execution,
        small_output_has_no_extra_result_text_and_scope_does_not_leak,
        recalled_output_cannot_substitute_for_tdd_evidence,
    ]
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default=".venv/bin/gearfifth")
    parser.add_argument(
        "--case", choices=["all", *(test.__name__ for test in tests)], default="all"
    )
    args = parser.parse_args()
    binary = str(Path(args.binary).resolve())
    tests = [test for test in tests if args.case in ("all", test.__name__)]
    for test in tests:
        test(binary)
        print("PASS", test.__name__, flush=True)
    print(f"{len(tests)} command output integration groups passed")


if __name__ == "__main__":
    main()
