"""A reply's Markdown on the full-screen view: rendered, streamed and laid out per width."""

import re

import pytest
from prompt_toolkit.utils import get_cwidth

from gearfifth.terminal_markdown import ReplyMarkdown, Table, inline
from gearfifth.terminal_style import EdgeRow

SGR = re.compile(r"\x1b\[[0-9;:]*m")

REPLY = """## How settings load

Settings come from **two places**, merged *in order*; see `src/settings.py`.

1. The defaults.
2. The file, whose values ~~never~~ override them.

- Unknown keys are ignored.
  - Nested, with its own mark.

```python
def load():
    return {"a": 1}
```

| Key | Default | Set in |
|---|--:|---|
| `timeout` | 30 | settings.py |
| retries | 3 | config.toml |

> The loader never writes the file.

Read [the guide](https://example.org/guide), or <https://example.org>.
snake_case_name and 2 * 3 * 4 stay as written; \\*escaped\\* too.
"""


def rendered(items, columns=100):
    """Each item as the screen shows it, without colours."""
    rows = []
    for item in items:
        if item.blank:
            rows.append("")
        elif item.layout is not None:
            rows.append(SGR.sub("", item.layout(columns)))
        else:
            rows.append(SGR.sub("", item.text))
    return rows


def stream(text, size, columns=100):
    reply = ReplyMarkdown(lambda: columns)
    items, partials = [], []
    for start in range(0, len(text), size):
        items += reply.feed(text[start : start + size])
        partial = reply.partial()
        if partial is not None:
            partials.append(SGR.sub("", partial.text))
    return items + reply.flush(), partials


def test_the_reply_is_shown_without_its_markdown_marks():
    items, _ = stream(REPLY, 4096)
    rows = rendered(items)
    # The reply block starts with the bullet; the rest hangs under its text.
    assert rows == [
        "  ● How settings load",
        "",
        "    Settings come from two places, merged in order; see src/settings.py.",
        "",
        "    1. The defaults.",
        "    2. The file, whose values never override them.",
        "",
        "    • Unknown keys are ignored.",
        "      ◦ Nested, with its own mark.",
        "",
        "    ╭─ python " + "─" * 84,
        "    │ def load():",
        '    │     return {"a": 1}',
        "    ╰" + "─" * 93,
        "",
        "    Key      Default  Set in",
        "    ───────  ───────  ───────────",
        "    timeout       30  settings.py",
        "    retries        3  config.toml",
        "",
        "    │ The loader never writes the file.",
        "",
        "    Read the guide (https://example.org/guide), or https://example.org.",
        "    snake_case_name and 2 * 3 * 4 stay as written; *escaped* too.",
    ]


def test_inline_styles_are_terminal_styles_and_the_text_stays_whole():
    text, plain = inline("**bold** *it* `code` ~~gone~~ [link](https://x.org)")
    assert plain == "bold it code gone link (https://x.org)"
    assert "\x1b[1mbold\x1b[0m" in text and "\x1b[3mit\x1b[0m" in text
    assert "\x1b[38;5;180mcode\x1b[0m" in text and "\x1b[9mgone\x1b[0m" in text
    assert "\x1b[4mlink\x1b[0m" in text
    # Code is literal; emphasis inside it is not read.
    assert inline("`**not bold**`")[1] == "**not bold**"
    # Citations of documents are not links.
    assert inline("covered [2] and [3].")[1] == "covered [2] and [3]."


@pytest.mark.parametrize("size", [1, 2, 7, 4096])
def test_any_chunking_shows_the_same_lines(size):
    whole, _ = stream(REPLY, 4096)
    assert rendered(stream(REPLY, size)[0]) == rendered(whole)


def test_the_line_being_written_shows_as_it_grows_with_its_open_marks():
    _, partials = stream("Both facts are in **lease/agreement.pdf**:\n", 5)
    assert "  ● Both facts are in lease/agre" in partials
    assert all("**" not in partial for partial in partials)
    # A possible fence, heading mark or table row waits for the rest of its line.
    reply = ReplyMarkdown(lambda: 80)
    for start in ("``", "```py", "##", "| a |"):
        reply.reset()
        reply.feed(start)
        assert reply.partial() is None, start


def test_a_table_lines_up_and_a_narrow_screen_keeps_every_cell():
    table = Table(["| Name | Value |", "|---|---|", "| a | `1` |", "| longer name | 22 |"])
    rows = [SGR.sub("", table.row(number, 80)) for number in range(table.rows())]
    assert rows == [
        "    Name         Value",
        "    ───────────  ─────",
        "    a            1",
        "    longer name  22",
    ]
    narrow = [SGR.sub("", table.row(number, 20)) for number in range(table.rows())]
    assert narrow[0] == "    Name │ Value" and narrow[3] == "    longer name │ 22"
    assert all(get_cwidth(row) <= 20 for row in narrow[:2])


def test_a_code_block_copies_its_code_and_an_open_one_is_closed_at_the_end():
    items, _ = stream('```sh\necho "hi"\nls\n', 3)
    edges = [item.layout for item in items if isinstance(item.layout, EdgeRow)]
    assert len(edges) == 2, "the reply ended inside the block: its bottom edge is drawn"
    assert edges[0].copy_text() == 'echo "hi"\nls'
    assert edges[1].copy_text() is None
    # Code lines may use the whole width; prose keeps to the measure.
    code = [item for item in items if item.text and "echo" in SGR.sub("", item.text)]
    assert code[0].shape.wide


def test_rows_of_a_list_item_or_a_quote_line_up_under_its_text():
    items, _ = stream("- an item\n12. numbered\n> quoted\n", 4096)
    leads = [item.shape.lead[0][1] for item in items]
    assert leads == ["      ", "        ", "    │ "]


@pytest.mark.parametrize("size", [1, 4096])
def test_code_blocks_and_tables_stand_one_empty_line_apart_from_the_text(size):
    text = "Read it:\n```python\nx = 1\n```\nThen:\n| a | b |\n|---|---|\n| 1 | 2 |\nDone.\n"
    rows = rendered(stream(text, size, 40)[0], 40)
    assert rows == [
        "  ● Read it:",
        "",
        "    ╭─ python " + "─" * 24,
        "    │ x = 1",
        "    ╰" + "─" * 33,
        "",
        "    Then:",
        "",
        "    a  b",
        "    ─  ─",
        "    1  2",
        "",
        "    Done.",
    ]


def test_each_reply_block_starts_with_one_bullet_and_its_rows_hang_under_its_text():
    reply = ReplyMarkdown(lambda: 60)
    first = rendered(reply.feed("First part.\nMore of it.\n") + reply.flush(), 60)
    assert first == ["  ● First part.", "    More of it."]
    # After a step the next block starts with a bullet of its own, also when it opens
    # with a code block, whose edge keeps the block's code to copy.
    items = reply.feed("```sh\nls\n```\n") + reply.flush()
    assert rendered(items, 60)[0].startswith("  ● ╭─ sh ")
    assert items[0].layout.copy_text() == "ls"
    # The line still being written shows the bullet it will keep.
    reply.feed("Third")
    assert SGR.sub("", reply.partial().text) == "  ● Third"
    # Its rows wrap under the text, two cells in from the bullet.
    assert reply.partial().shape.lead[0][1] == "    "
