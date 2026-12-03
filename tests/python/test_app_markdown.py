"""The app's Markdown reader: blocks and spans, never markup, with text made safe."""

from gearfifth.app.markdown import Block, Span, inline, parse, plain_text


def kinds(blocks):
    return [block.kind for block in blocks]


def test_headings_paragraphs_lists_quotes_rules_and_tables():
    blocks = parse(
        "# Title\n\nSome *words* and **strong** text.\nSecond line.\n\n"
        "- one\n- two\n  - nested\n1. first\n2. second\n\n> quoted\n\n---\n\n"
        "| a | b |\n|---|---|\n| 1 | `x` |\n"
    )
    assert kinds(blocks) == ["heading", "paragraph", "list", "list", "quote", "rule", "table"]
    assert blocks[0].level == 1 and blocks[0].spans == [Span("Title")]
    assert Span("words", italic=True) in blocks[1].spans
    assert Span("strong", bold=True) in blocks[1].spans
    assert "Second line." in plain_text([blocks[1]])
    bullets, numbers = blocks[2], blocks[3]
    assert not bullets.ordered and len(bullets.items) == 2
    assert kinds(bullets.items[1]) == ["paragraph", "list"]
    assert numbers.ordered and numbers.start == 1 and len(numbers.items) == 2
    assert plain_text(blocks[4].children) == "quoted"
    assert [
        [plain_text([Block("paragraph", spans=cell)]) for cell in row] for row in blocks[6].rows
    ] == [
        ["a", "b"],
        ["1", "x"],
    ]


def test_code_blocks_keep_their_text_and_an_open_fence_streams():
    blocks = parse("Run:\n\n```python\nprint('<b>hi</b>')\n\n# not a heading\n```\nAfter")
    assert kinds(blocks) == ["paragraph", "code", "paragraph"]
    assert blocks[1].language == "python" and blocks[1].closed
    assert blocks[1].text == "print('<b>hi</b>')\n\n# not a heading"
    streaming = parse("```js\nconst a = 1;")
    assert streaming[0].kind == "code" and not streaming[0].closed
    assert streaming[0].text == "const a = 1;"


def test_links_are_spans_with_their_address_and_images_are_never_loaded():
    spans = inline("See [the guide](https://example.com/guide) and ![logo](https://x.test/a.png).")
    link = next(span for span in spans if span.href == "https://example.com/guide")
    assert link.text == "the guide"
    image = next(span for span in spans if span.href == "https://x.test/a.png")
    assert image.text == "[image: logo]"
    bare = inline("Open https://example.org/path_(x). Next")
    assert [span.href for span in bare if span.href] == ["https://example.org/path_(x)"]
    assert "".join(span.text for span in bare) == "Open https://example.org/path_(x). Next"


def test_markup_in_model_text_stays_text():
    blocks = parse('<script>alert(1)</script> <img src="file:///etc/passwd"> &amp;')
    assert plain_text(blocks) == '<script>alert(1)</script> <img src="file:///etc/passwd"> &amp;'
    assert not any(span.href for block in blocks for span in block.spans)


def test_control_and_direction_characters_show_escaped_as_the_terminal_shows_them():
    text = "safe‮turned⁦ bell\x07 escape\x1b[31mred\x1b[0m"
    shown = plain_text(parse(text))
    assert "‮" not in shown and "\x07" not in shown and "\x1b" not in shown
    assert "\\u{202e}" in shown and "\\u{2066}" in shown and "\\x07" in shown
    code = parse("```\nx‮y\n```")[0]
    assert code.text == "x\\u{202e}y"


def test_snake_case_and_escaped_markers_are_not_emphasis():
    spans = inline(r"call my_function_name with \*literal\* stars and 2 * 3 * 4")
    assert all(not span.italic and not span.bold for span in spans)
    assert "".join(span.text for span in spans) == (
        "call my_function_name with *literal* stars and 2 * 3 * 4"
    )


def test_code_spans_keep_markers_inside():
    spans = inline("Use `**not bold**` and ``a ` tick``")
    assert Span("**not bold**", code=True) in spans
    assert Span("a ` tick", code=True) in spans


def test_a_huge_answer_is_plain_text():
    blocks = parse("# x\n" + "y" * 210_000)
    assert kinds(blocks) == ["paragraph"] and blocks[0].spans[0].text.startswith("# x")
