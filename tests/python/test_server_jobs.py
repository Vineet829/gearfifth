"""The line protocol's ``jobs`` method: the folder's background commands, listed, read and
stopped through the real runtime, while a task runs as well.

Jobs run inside the test's temporary workspace with a temporary HOME; ``lab`` checks both
before anything runs. Each job a test starts ends by itself or is stopped by its job ID.
"""

import asyncio
import json
import shutil
import threading

import pytest
from test_risk_agent import make_lab
from test_runtime_server import Writer, factories

from gearfifth.config import default_config
from gearfifth.execution.logs import LogStore, page_end
from gearfifth.execution.storage import save_json
from gearfifth.protocol import GearFifthError
from gearfifth.providers import common
from gearfifth.providers.common import hide_in_records
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.server import HISTORY_BYTES, JsonServer, serve

WAIT = 60  # generous: a condition is waited for, never a time


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return make_lab(tmp_path, monkeypatch)


class Open:
    """A connection with its session open, which answers every question with yes."""

    def __init__(self, lab, replies=()):
        config = default_config()
        config.update(mode="build", model={"provider": "scripted", "model": "scripted-model"})

        async def factory(**options):
            provider = ScriptedProvider(list(replies))
            return await open_runtime(
                **options, factories=RuntimeFactories(provider=lambda *_, **__: provider)
            )

        async def emit(packet):
            if "approval" in packet:
                answer = {
                    "request_id": packet["approval"]["request_id"],
                    "response": {"decision": "approve"},
                }
                self.answers.append(asyncio.create_task(self.server.dispatch("approve", answer)))

        self.answers = []
        self.server = JsonServer(
            emit,
            home=lab.home,
            factory=factory,
            resolver=lambda *_, **__: {
                "config": config,
                "workspace": lab.workspace,
                "home": lab.home,
            },
        )

    async def __aenter__(self):
        await self.server.dispatch("open", {})
        return self

    async def __aexit__(self, *_):
        for job in (await self("list"))["jobs"]:
            if job["active"]:
                await self("stop", id=job["id"])
        await self.server.close()
        await asyncio.gather(*self.answers, return_exceptions=True)

    @property
    def store(self):
        return self.server.runtime.tools.jobs

    async def __call__(self, action, **params):
        return await self.server.dispatch("jobs", {"action": action, **params})

    async def until(self, ready):
        """The list, once ``ready`` holds for it."""
        async with asyncio.timeout(WAIT):
            while not ready((listed := await self("list"))["jobs"]):
                await asyncio.sleep(0.02)
        return listed["jobs"]

    async def ran(self, command):
        """Start ``command`` in the background, as the model's tool does, and let it end."""
        call = {"id": "b", "name": "background", "arguments": {"command": command}}
        result = await self.server.runtime.tools.execute(call, {"mode": "build", "approved": True})
        assert result["status"] == "success", result
        identifier = json.loads(result["output"])["id"]
        jobs = await self.until(
            lambda jobs: not next(j for j in jobs if j["id"] == identifier)["active"]
        )
        return next(job for job in jobs if job["id"] == identifier)


def background(identifier, command):
    return tool_reply(identifier, "background", {"command": command})


async def test_jobs_are_listed_read_and_stopped_while_a_task_runs(lab):
    failing = "echo building; echo missing module >&2; exit 2"
    async with Open(
        lab,
        [
            background("a", "echo ready; exec sleep 300"),
            background("b", failing),
            tool_reply("c", "shell", {"command": "while [ ! -e go ]; do sleep 0.05; done"}),
            text_reply("done"),
        ],
    ) as jobs:
        task = asyncio.create_task(jobs.server.dispatch("send", {"text": "start"}))
        failed, server = await jobs.until(lambda found: len(found) == 2 and not found[0]["active"])
        # The task still runs: every other use of the session is refused.
        assert not task.done()
        with pytest.raises(GearFifthError) as refused:
            await jobs.server.dispatch("command", {"text": "/jobs"})
        assert refused.value.code == "busy"
        assert (failed["command"], failed["exit_code"], failed["active"]) == (failing, 2, False)
        assert failed["created_ms"] <= failed["started_ms"] <= failed["ended_ms"]
        assert (server["state"], server["active"], server["ended_ms"]) == ("running", True, None)
        read = await jobs("output", id=failed["id"], stream="stderr")
        assert read["job"] == failed
        assert (read["output"]["text"], read["output"]["next_offset"]) == ("missing module\n", None)
        assert read["output"]["id"] == failed["log_id"] and read["output"]["capture_complete"]
        stopped = (await jobs("stop", id=server["id"]))["job"]
        assert stopped["stop_requested"] and not task.done()
        ended = await jobs.until(lambda found: not found[1]["active"])
        assert ended[1]["state"] == "cancelled" and ended[1]["ended_ms"]
        (lab.workspace / "go").touch()
        assert (await task)["stop"] == "completed"


async def test_the_parts_of_an_output_join_to_the_whole_and_say_what_is_missing(lab):
    async with Open(lab) as jobs:
        line = "✓ größe 𝄞 done\\n"
        job = await jobs.ran(f"i=0; while [ $i -lt 600 ]; do printf '{line}'; i=$((i+1)); done")
        parts, offset = [], 0
        while offset is not None:
            page = (await jobs("output", id=job["id"], stream="stdout", offset=offset))["output"]
            # The bound and the facts of /jobs ID STREAM OFFSET.
            assert page == jobs.store.read_output(job["id"], "stdout", offset)
            assert len(json.dumps(page, ensure_ascii=False).encode()) <= 4096 + 128
            assert not page["utf8_lossy"] and page["capture_complete"]
            parts.append(page["text"])
            offset = page["next_offset"]
        assert len(parts) > 2 and "".join(parts) == "✓ größe 𝄞 done\n" * 600
        past = (await jobs("output", id=job["id"], stream="stdout", offset=10**6))["output"]
        assert past["text"] == "" and past["next_offset"] is None
        binary = await jobs.ran("head -c 9000 /dev/urandom; printf '\\000\\033[1m'")
        page = (await jobs("output", id=binary["id"], stream="stdout"))["output"]
        assert page["utf8_lossy"] and page["next_offset"] and json.dumps(page)
        # A capture that did not keep all it saw says so.
        meta = jobs.store.logs.root / job["log_id"] / "meta.json"
        save_json(
            meta,
            {**(info := json.loads(meta.read_text())), "stderr": {**info["stderr"], "eof": False}},
        )
        cut = (await jobs("output", id=job["id"], stream="stderr"))["output"]
        assert cut["capture_complete"] is False
        # And one whose saved log is gone, as after many later commands.
        shutil.rmtree(meta.parent)
        with pytest.raises(GearFifthError, match="unavailable or expired"):
            await jobs("output", id=job["id"], stream="stdout")


def test_a_saved_page_never_splits_a_character(tmp_path):
    raw = "aé✓𝄞b".encode()
    ends = [page_end(raw, 0, n) for n in range(len(raw) + 1)]
    assert ends == [0, 1, 1, 3, 3, 3, 6, 6, 6, 6, 10, 11]
    assert page_end(raw, 3, 4) == 4  # a page is never empty for it
    assert [page_end(b"\x80" * 9, 0, n) for n in range(10)] == list(range(10))  # not text
    log = LogStore(tmp_path, tmp_path)
    recording = log.begin("c")
    recording.append("stdout", "✓".encode() * 4000)
    recording.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
    page = log.read(recording.id)
    assert set(page["text"]) == {"✓"} and not page["utf8_lossy"]
    assert page["next_offset"] == len(page["text"].encode())


async def test_a_stop_has_the_checks_and_the_words_of_the_terminal_s(lab):
    async with Open(lab) as jobs:
        job = await jobs.ran("exit 0")
        late = (await jobs("stop", id=job["id"]))["job"]
        assert (late["state"], late["exit_code"], late["stop_requested"]) == ("exited", 0, False)
        for identifier in ("job-aaaaaaaaaaaa", "job-a"):
            told = (await jobs.server.dispatch("command", {"text": f"/jobs stop {identifier}"}))[
                "text"
            ]
            with pytest.raises(GearFifthError) as refused:
                await jobs("stop", id=identifier)
            assert refused.value.message in told


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"action": "forget", "id": "job-123456789abc"},
        {"action": "list", "id": "job-123456789abc"},
        {"action": "stop"},
        {"action": "stop", "id": 7},
        {"action": "stop", "id": "job-123456789abc", "offset": 0},
        {"action": "output", "id": "job-123456789abc"},
        {"action": "output", "id": "job-123456789abc", "stream": "both"},
        {"action": "output", "id": "../../journals", "stream": "stdout"},
        {"action": "output", "id": "job-123456789abc", "stream": "stdout", "offset": -1},
        {"action": "output", "id": "job-123456789abc", "stream": "stdout", "offset": True},
        {"action": "output", "id": "job-123456789abc", "stream": "stdout", "query": "x"},
    ],
)
async def test_jobs_takes_only_its_own_parameters(lab, params):
    async with Open(lab) as jobs:
        with pytest.raises(GearFifthError) as refused:
            await jobs.server.dispatch("jobs", params)
        assert refused.value.code == "invalid_arguments"


async def test_a_record_that_cannot_be_read_hides_no_other_and_neither_does_one_being_made(lab):
    async with Open(lab) as jobs:
        job = await jobs.ran("echo fine")
        damaged = jobs.store.root / "job-aaaaaaaaaaaa"
        damaged.mkdir(mode=0o700)
        assert (await jobs("list"))["unreadable"] == 0  # a folder without its record yet
        (damaged / "meta.json").write_text("{not json")
        (damaged / "meta.json").chmod(0o600)
        listed = await jobs("list")
        assert [row["id"] for row in listed["jobs"]] == [job["id"]]
        assert (listed["unreadable"], listed["truncated"]) == (1, False)
        with pytest.raises(GearFifthError):
            jobs.store.list()  # /jobs still says what is wrong with it


@pytest.mark.parametrize(
    "changes",
    [
        {"state": None},
        {"created_ms": None},
        {"created_ms": "1"},
        {"command": 7},
        {"error": ["no"]},
        {"ended_ms": "now"},
        {"exit_code": "0"},
        {"log_id": 3},
        {"timeout_ms": None, "state": "running", "owner": {"pid": 1}},
    ],
    ids=str,
)
async def test_a_record_with_a_missing_or_mistyped_field_counts_as_unreadable(lab, changes):
    async with Open(lab) as jobs:
        job = await jobs.ran("echo fine")
        good = json.loads((jobs.store.root / job["id"] / "meta.json").read_text())
        for number, missing in enumerate((False, True)):
            odd = jobs.store.root / f"job-{number:012d}"
            odd.mkdir(mode=0o700)
            record = {**good, "id": odd.name, **changes}
            for key in changes if missing and "owner" not in changes else ():
                if key in ("state", "created_ms", "command", "timeout_ms"):
                    del record[key]
            save_json(odd / "meta.json", record)
        listed = await jobs("list")
        assert [row["id"] for row in listed["jobs"]] == [job["id"]]
        assert listed["unreadable"] == 2


async def test_another_session_of_the_folder_lists_reads_and_stops_the_same_jobs(lab):
    async with Open(lab, [background("a", "echo up; exec sleep 300"), text_reply("ok")]) as first:
        await first.server.dispatch("send", {"text": "start"})
        async with Open(lab) as second:
            (job,) = await second.until(lambda found: found and found[0]["log_id"])
            async with asyncio.timeout(WAIT):
                while not (read := await second("output", id=job["id"], stream="stdout"))["output"][
                    "text"
                ]:
                    await asyncio.sleep(0.02)
            assert read["output"]["text"] == "up\n" and not read["output"]["capture_complete"]
            await second("stop", id=job["id"])
            (ended,) = await first.until(lambda found: not found[0]["active"])
            assert ended["state"] == "cancelled"


async def test_the_list_is_bounded_by_leaving_out_the_oldest_that_ended(lab):
    async with Open(lab) as jobs:
        job = await jobs.ran("exit 0")
        record = json.loads((jobs.store.root / job["id"] / "meta.json").read_text())
        for number in range(100):
            identifier = f"job-{number:012d}"
            folder = jobs.store.root / identifier
            folder.mkdir(mode=0o700)
            save_json(
                folder / "meta.json",
                {**record, "id": identifier, "created_ms": number, "error": "e" * 6000},
            )
        listed = await jobs("list")
        assert listed["truncated"] and len(json.dumps(listed["jobs"])) <= HISTORY_BYTES
        kept = [row["created_ms"] for row in listed["jobs"]]
        assert kept == sorted(kept, reverse=True) and kept[0] == job["created_ms"]
        assert 20 < len(kept) < 100 and kept[1] == 99


async def test_readings_take_turns_away_from_the_event_loop(lab):
    async with Open(lab) as jobs:
        job = await jobs.ran("echo one")
        real, go, inside = jobs.store.list, threading.Event(), []

        def slow(*arguments):
            inside.append(threading.current_thread())
            assert len(inside) == 1, "two readings at once"
            assert go.wait(WAIT)
            found = real(*arguments)
            inside.pop()
            return found

        jobs.store.list = slow
        waiting = [asyncio.create_task(jobs("list")) for _ in range(3)]
        async with asyncio.timeout(WAIT):
            while not inside:
                await asyncio.sleep(0.005)
        # The loop goes on, and a stop does not wait for a slow reading.
        assert inside[0] is not threading.main_thread()
        assert (await jobs.server.dispatch("status", {}))["busy"] is False
        assert (await jobs("stop", id=job["id"]))["job"]["state"] == "exited"
        assert not any(task.done() for task in waiting)
        go.set()
        assert all(len(listed["jobs"]) == 1 for listed in await asyncio.gather(*waiting))
        jobs.store.list = real


async def test_a_value_hidden_from_records_is_hidden_here_too(lab):
    secret = "sk-fixture-0123456789abcdef"
    hide_in_records(secret)
    async with Open(lab) as jobs:
        job = await jobs.ran(f"echo {secret}")
        read = await jobs("output", id=job["id"], stream="stdout")
        assert read["output"]["text"] == "<redacted>\n"
        assert job["command"] == "echo <redacted>"
        assert secret not in json.dumps([job, read])


async def test_closing_does_not_wait_for_a_reading_that_is_stuck(lab):
    reader, writer = asyncio.StreamReader(), Writer()
    inside, go, runtimes = threading.Event(), threading.Event(), []

    async def factory(**options):
        runtime = await open_runtime(**options, factories=factories([]))
        runtimes.append(runtime)

        def stuck(*_):
            inside.set()
            go.wait(WAIT)
            return []

        runtime.tools.jobs.list = stuck
        return runtime

    config = default_config()
    config.update(mode="build", model={"provider": "scripted", "model": "scripted-model"})
    opening = {"config": config, "workspace": lab.workspace, "home": lab.home}
    serving = asyncio.create_task(
        serve(reader, writer, home=lab.home, factory=factory, resolver=lambda *_, **__: opening)
    )
    try:
        reader.feed_data(b'{"id":1,"method":"open","params":{}}\n')
        await writer.until(lambda packet: packet.get("id") == 1)
        reader.feed_data(b'{"id":2,"method":"jobs","params":{"action":"list"}}\n')
        assert await asyncio.to_thread(inside.wait, WAIT)
        reader.feed_eof()
        await asyncio.wait_for(asyncio.shield(serving), WAIT)
        assert not go.is_set()
        told = [packet for packet in writer.packets if packet.get("id") == 2]
        assert [packet["error"]["code"] for packet in told] == ["cancelled"]
    finally:
        go.set()
        reader.feed_eof()
        await asyncio.gather(serving, return_exceptions=True)
        for runtime in runtimes:
            await runtime.close()


async def test_a_hidden_value_is_whole_in_no_reply_and_in_no_parts_joined(lab, monkeypatch):
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    secret = "sk-live-0123456789abcdefghijklmnopqrstuvwxyz"
    long = "".join(f"{n:04d}" for n in range(1500))  # longer than a page
    async with Open(lab) as jobs:

        async def parts(text):
            (lab.workspace / "out.txt").write_text(text)
            job = await jobs.ran("cat out.txt")
            read, offset = [], 0
            while offset is not None:
                page = (await jobs("output", id=job["id"], stream="stdout", offset=offset))[
                    "output"
                ]
                assert page["next_offset"] is None or page["next_offset"] > offset
                read.append(page["text"])
                offset = page["next_offset"]
            return read

        end = len((await parts("y" * 9000))[0])
        hide_in_records(secret)
        for back in (1, 2, 20, len(secret) - 1, len(secret)):
            text = "y" * (end - back) + secret + "\nend\n" + "w" * 6000
            read = await parts(text)
            assert "".join(read) == text.replace(secret, "<redacted>"), back
        hide_in_records(long)
        for before in ("", "y" * 10, "y" * (end - 5)):
            text = before + long + "\nend\n"
            read = await parts(text)
            assert "".join(read) == text.replace(long, "<redacted>")
        assert (await parts(secret))[0] == "<redacted>"


def test_the_end_of_a_growing_stream_holds_no_part_of_a_hidden_value(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    secret = "sk-live-0123456789abcdefghijklmnopqrstuvwxyz"
    hide_in_records(secret)
    log = LogStore(tmp_path, tmp_path)
    recording = log.begin("c")
    for number in range(1, len(secret)):
        recording.append("stdout", secret[number - 1].encode() if number > 1 else b"key: s")
        recording.publish()
        page = log.read(recording.id, redact=True)
        # What it holds back comes when this page is read again.
        assert (page["text"], page["next_offset"]) == ("key: ", None), number
    recording.append("stdout", secret[-1].encode() + b"\nnext")
    recording.publish()
    assert log.read(recording.id, redact=True)["text"] == "key: <redacted>\nnext"
    # Also where the page ends before the stream does.
    recording.append("stdout", b"y" * 9000)
    recording.publish()
    end = log.read(recording.id, redact=True)["next_offset"]
    other = log.begin("d")
    other.append("stdout", b"y" * (end - 10) + secret[:-1].encode())
    other.publish()
    first = log.read(other.id, redact=True)
    assert "sk" not in first["text"] and first["next_offset"] in (None, end - 10)
    other.append("stdout", secret[-1].encode() + b"done")
    other.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
    rest = log.read(other.id, offset=end - 10, redact=True)
    assert rest["text"] == "<redacted>done"


async def test_a_command_is_redacted_before_its_record_cuts_it(lab, monkeypatch):
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    secret = "sk-live-0123456789abcdefghijklmnopqrstuvwxyz"
    hide_in_records(secret)
    command = "exit 0 # " + "x" * (512 - 9 - 30) + secret
    assert command[:512].endswith(secret[:30])
    async with Open(lab) as jobs:
        job = await jobs.ran(command)
        assert job["command"] == (command.replace(secret, "<redacted>"))[:512]
        assert "sk-live" not in json.dumps(jobs.store.list())
