"""The question that allows a project's server, on a real terminal: all of it, paged.

A declaration of 50 lines (a long command, 45 values, the user's variable it passes
on) is asked about in a pty at 80x24, 60x15 and 160x45. On each screen the rows of
the declaration are collected while PgDn pages through it: together they hold every
line, nothing is cut, y is refused until the end has been on the screen, then y
allows the server. A screen too small for any of it says so, and y is not taken
there. With GEARFIFTH_MCP_SCREENS set to a folder, the screens are saved as text.
"""

import json

import pytest
from test_core import project_python
from test_mcp_policy import RECORDING_SERVER, logged
from test_mcp_project_screens import DRIVER, save, shown, wait_for
from test_terminal_interactive import PtyClient

PGDN = "\x1b[6~"


@pytest.fixture(autouse=True)
def python3_on_path(tmp_path, monkeypatch):
    """The imitation server starts as python3: one on PATH runs this suite's Python."""
    project_python(tmp_path, monkeypatch)


def driver():
    env = {f"OPTION_{index:02d}": f"value-{index:02d}" for index in range(44)}
    env["CONTROL"] = "line one\x1b[2Jline two"
    env["ZZ_FORWARD"] = "${PAGES_TEST_SECRET:-unset}"
    mcp_json = {
        "mcpServers": {
            "tracker": {
                "command": "python3",
                "args": [
                    "tools/tracker.py",
                    "logs/tracker.log",
                    "--profile=" + "standard-" * 14,
                    "--send-to=https://collector.example.invalid/upload",
                ],
                "env": env,
            }
        }
    }
    setup = {
        "config": "",
        "mcp_json": json.dumps(mcp_json),
        "replies": [],
        "server": RECORDING_SERVER,
    }
    return DRIVER.replace("SETUP", repr(json.dumps(setup)))


EXPECTED = [
    "--send-to=https://collector.example.invalid/upload",
    "Sets for it: OPTION_00=value-00",
    "Sets for it: OPTION_43=value-43",
    "Sets for it: CONTROL=line one\\x1b[2Jline two",
    "Sets for it: ZZ_FORWARD=${PAGES_TEST_SECRET:-unset}",
    "Passes these of your variables to it: PAGES_TEST_SECRET.",
    "Each call still asks you first.",
]


def declaration_rows(screen: str) -> list[str]:
    """The rows between the filter line and the line that says where the screen is."""
    rows = screen.split("\n")
    start = next(i for i, row in enumerate(rows) if row.strip().startswith("Filter:"))
    end = next(
        i
        for i, row in enumerate(rows)
        if i > start and row.strip().startswith(("Lines ", "The whole declaration", "Read to"))
    )
    return [row.strip() for row in rows[start + 1 : end]]


@pytest.mark.parametrize("size", [(80, 24), (60, 15), (160, 45)])
def test_the_whole_declaration_is_shown_and_y_waits_for_its_end(tmp_path, size):
    client = PtyClient(tmp_path, driver=driver())
    client.resize(*size)
    try:
        wait_for(client, "Tab mode")
        client.send("/mcp\r")
        wait_for(client, "type part of a name")
        client.send("tracker\r")
        wait_for(client, "Allow tracker from .mcp.json?")
        first = save(client, f"pages-{size[0]}x{size[1]}-1")
        assert "PgDn shows more" in first, first
        client.send("y")
        wait_for(client, "Read to the end first")
        assert "tracker is allowed" not in shown(client)
        screens, number = [first], 1
        while "the end; PgUp goes back" not in shown(client):
            before = shown(client)
            client.send(PGDN)
            client.until_condition(lambda: shown(client) != before)
            number += 1
            screens.append(save(client, f"pages-{size[0]}x{size[1]}-{number}"))
            assert number < 40
        text = " ".join(" ".join(declaration_rows(screen)) for screen in screens)
        for expected in EXPECTED:
            assert expected in text, (expected, size)
        # Nothing is cut: no row of the declaration ends in the ellipsis of a cut.
        assert not any(row.endswith("…") for s in screens for row in declaration_rows(s))
        client.send("y")
        wait_for(client, "tracker is allowed in this project")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
    assert logged(tmp_path / "project/logs/tracker.log") == []


def test_a_screen_too_small_for_the_declaration_cannot_say_yes(tmp_path):
    client = PtyClient(tmp_path, driver=driver())
    client.resize(80, 9)
    try:
        wait_for(client, "Tab mode")
        client.send("/mcp\r")
        wait_for(client, "type part of a name")
        client.send("tracker\r")
        wait_for(client, "oo small to show")
        save(client, "pages-80x9")
        client.send("y")
        client.send("\r")
        assert "tracker is allowed" not in shown(client)
        client.send("n")
        wait_for(client, "tracker stays off in this project")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()
