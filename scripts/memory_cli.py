#!/usr/bin/env python3
"""User-owned memory through the complete CLI, without model credentials."""

import argparse
import json
from pathlib import Path

from features_cli import current, fixture


def correction_recall_and_forgetting(binary):
    with fixture(binary) as f:

        def respond(body):
            task, results = current(body)
            if not results:
                assert any(t["function"]["name"] == "memory" for t in body["tools"])
                if "feature-second" in task or "feature-third" in task:
                    assert "Previously recalled entries" in task, task
                return [("memory", {"id": 1})]
            text = results[-1]["content"]
            if "feature-first" in task:
                assert json.loads(text)["text"] == "The deployment region is Mumbai"
            elif "feature-second" in task:
                packet = json.loads(text)
                assert (
                    packet["text"] == "The deployment region is Chennai" and packet["revision"] == 2
                ), packet
            else:
                assert "does not exist" in text, text
            return "Done."

        f.server.respond = respond
        result = f.run(
            input="/memory add The deployment region is Mumbai\nfeature-first\n/memory set 1 The deployment region is Chennai\nfeature-second\n/memory forget 1\nfeature-third\n/quit\n"
        )
        assert (
            "Saved memory #1" in result.stdout
            and "Updated memory #1" in result.stdout
            and "Forgot memory #1" in result.stdout
        )
        kinds = [e["kind"] for e in f.events()]
        assert len([k for k in kinds if k["type"] == "user_message"]) == 3
        assert len([k for k in kinds if k["type"] == "project_memory_changed"]) == 3
        memory = list((f.home / ".gearfifth/memory").glob("*/memory.json"))
        assert len(memory) == 1 and json.loads(memory[0].read_text())["entries"] == []


def resume_preserves_notice_and_only_retrieves_needed_note(binary):
    with fixture(binary) as f:
        f.run(
            input="/memory add The release date is October 12\n/memory add Unrelated private financial note\n/quit\n"
        )
        assert not f.server.requests

        def respond(body):
            _, results = current(body)
            text = json.dumps(body)
            assert "Unrelated private financial note" not in text
            if not results:
                assert "Project memory was changed" in text
                assert text.count("Project memory was changed") == 1, (
                    "repeated saves bloated context"
                )
                assert "October 12" not in text, "memory database text reached the prompt"
                return [("memory", {"query": "release"})]
            if len(results) == 1:
                assert json.loads(results[0]["content"])["entries"][0]["id"] == 1
                return [("memory", {"id": 1})]
            assert json.loads(results[-1]["content"])["text"] == "The release date is October 12"
            return "October 12."

        f.server.respond = respond
        f.run("--continue", "--", "feature-resumed-memory")
        kinds = [e["kind"] for e in f.events()]
        assert len([k for k in kinds if k["type"] == "user_message"]) == 1


def project_scope_and_empty_default(binary):
    with fixture(binary) as f:

        def empty(body):
            assert not any(t["function"]["name"] == "memory" for t in body["tools"])
            return "No memory configured."

        f.server.respond = empty
        f.run("feature-empty")
        f.run(input="/memory add Main project only\n/quit\n")
        other = f.project / "other"
        other.mkdir()
        previous_command = f.command[:]
        f.command = [f.command[0], "--workspace", str(other)]
        f.run("feature-other-project")
        f.command = previous_command
        f.server.respond = lambda _body: "Done."
        result = f.run(input="/memory\n/memory show 1\n/quit\n")
        assert "Main project only" in result.stdout


def corrupted_memory_is_visible_and_cannot_be_overwritten(binary):
    with fixture(binary) as f:
        f.run(input="/memory add Original\n/quit\n")
        path = next((f.home / ".gearfifth/memory").glob("*/memory.json"))
        text = path.read_text().replace("Original", "Altered")
        path.write_text(text)
        result = f.run(input="/memory\n/memory add Should fail\n/quit\n")
        assert "integrity check failed" in result.stdout
        assert path.read_text() == text


def main():
    tests = [
        correction_recall_and_forgetting,
        resume_preserves_notice_and_only_retrieves_needed_note,
        project_scope_and_empty_default,
        corrupted_memory_is_visible_and_cannot_be_overwritten,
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
    print(f"{len(tests)} memory integration groups passed")


if __name__ == "__main__":
    main()
