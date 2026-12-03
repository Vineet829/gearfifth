"""Mouse selection in the Activity panel on a real prompt_toolkit screen."""

import pytest
from test_terminal_copy import click, copied, copies, move, press, release, selected_cells, start
from test_terminal_interactive import message_box
from test_terminal_panel_screen import F2, MANY_DRIVER, wheel


def panel_bounds(rows):
    """Find the divider spanning the conversation, above the message box."""
    box = message_box(rows)
    if box is None or box.top < 3:
        return None
    pane = rows[: box.top - 2]
    for x, char in enumerate(pane[0]):
        if char in "│┃|#" and all(row[x : x + 1] == char for row in pane):
            return x + 1, len(pane)
    return None


def panel_point(client, text):
    rows = client.screen()
    bounds = panel_bounds(rows)
    if bounds is None:
        return None
    left, bottom = bounds
    for y, row in enumerate(rows[:bottom]):
        x = row.find(text, left)
        if x != -1:
            return x, y
    return None


def visible(client, text):
    client.until_condition(lambda: panel_point(client, text) is not None)
    return panel_point(client, text)


@pytest.mark.parametrize("columns", [100, 150])
def test_drag_on_panel_links_highlights_and_copies_without_opening_or_forking(tmp_path, columns):
    client = start(tmp_path)
    try:
        client.resize(columns, 32)
        if columns == 100:
            client.send(F2)
        x, y = visible(client, "Timelines")
        client.send(press(x, y) + move(x + 8, y))
        client.until_condition(lambda: selected_cells(client)[y : y + 1] == [list(range(x, x + 9))])
        client.send(release(x + 8, y))
        assert copied(client, tmp_path, 1) == "Timelines"
        assert panel_point(client, "Activity") and not panel_point(client, "l Branches")

        client.send(click(x, y))
        visible(client, "Starting workspace")
        client.send("m")
        x, y = visible(client, "Create branch")
        client.send(press(x, y) + move(x + 5, y) + release(x + 5, y))
        assert copied(client, tmp_path, 2) == "Create"
        assert not panel_point(client, "[Main +1]")
        client.send(click(x, y))
        visible(client, "[Main +1]")
        assert len(copies(tmp_path)) == 2
        if columns == 150:
            x, y = visible(client, "workspace")
            client.send(click(x + 1, y, 2))
            assert copied(client, tmp_path, 3) == "workspace"
            rows = client.screen()
            left, _ = panel_bounds(rows)
            row = rows[y][left + 2 :].rstrip()
            client.send(click(x + 1, y, 3))
            assert copied(client, tmp_path, 4) == row
    finally:
        client.close()


def test_timeline_rows_copy_across_lines_and_the_wheel_and_keyboard_still_navigate(tmp_path):
    client = start(tmp_path, body=MANY_DRIVER)
    try:
        columns = 150
        client.resize(columns, 30)
        visible(client, "Timelines")
        client.send("\x1bOS")
        visible(client, "Starting workspace")
        client.send("\x07Create the numbered files\r")
        client.until_condition(
            lambda: any("MANY_DONE" in row for row in client.screen()), timeout=15
        )
        client.send("\x1bOS\x1b[Hm")
        visible(client, "Selected")

        def selected_line():
            x, y = visible(client, "Selected ")
            return client.screen()[y][x:].rstrip()

        before = selected_line()
        row = panel_point(client, "Selected")[1] + 2
        wheel(client, columns, row, up=False)
        client.until_condition(lambda: selected_line() != before)
        after_wheel = selected_line()
        client.send("\x1b[B")
        client.until_condition(lambda: selected_line() != after_wheel)
        rows = client.screen()
        first, last = 3, 4
        left, _ = panel_bounds(rows)
        x = left + 2
        end = len(rows[last].rstrip()) - 1
        expected = "\n".join(row[left + 2 :].rstrip() for row in rows[first : last + 1])
        client.send(press(x, first) + move(end, last) + release(end, last))
        assert copied(client, tmp_path, 1) == expected
    finally:
        client.close()
