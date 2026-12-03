"""HTML pages reduced to readable text with the standard library."""

import time
import tracemalloc
from html.parser import HTMLParser

import pytest

from gearfifth.tools import html_text
from gearfifth.tools.html_text import (
    MAX_LIST_INDENT,
    MAX_TAG_CHARACTERS,
    MAX_TARGET_CHARACTERS,
    USED_ATTRIBUTES,
    Conversion,
    _Reader,
    convert,
    html_to_text,
)

BASE = "https://docs.example.test/guide/page.html"


def test_structure_survives_as_markdown_like_text():
    page = """<!doctype html><html><head><title> Install  &amp; run </title></head><body>
    <h1>Install <code>tool</code></h1>
    <p>Run the   installer,
       then read <a href="intro.html">the introduction</a> or <a href="/">https://docs.example.test/</a>.</p>
    <h2>Steps</h2>
    <ol><li>Download</li><li><p>Unpack</p><ul><li>on Linux</li><li>on macOS</li></ul></li></ol>
    <pre><code class="language-sh">pip install tool
  tool --help
</code></pre>
    <table><tr><th>Option</th><th>Meaning</th></tr><tr><td>-q</td><td>quiet</td></tr></table>
    <dl><dt>Term</dt><dd>Definition</dd></dl>
    </body></html>"""
    assert html_to_text(page, BASE) == "\n".join(
        [
            "Title: Install & run",
            "",
            "# Install `tool`",
            "",
            "Run the installer, then read [the introduction]"
            "(https://docs.example.test/guide/intro.html) or https://docs.example.test/.",
            "",
            "## Steps",
            "",
            "1. Download",
            "2. Unpack",
            "",
            "  - on Linux",
            "  - on macOS",
            "",
            "```",
            "pip install tool",
            "  tool --help",
            "```",
            "",
            "Option | Meaning",
            "-q | quiet",
            "",
            "Term",
            "Definition",
        ]
    )


def test_scripts_styles_navigation_and_hidden_elements_are_dropped():
    # A noscript element's text stays: Gear Fifth reads a page as a browser
    # without scripts shows it.
    page = """<html><head><style>p { color: red }</style>
    <script>document.write("<p>from a script</p>")</script></head><body>
    <header><a href="/">Site name</a></header>
    <nav><a href="/a">Menu entry</a></nav>
    <div role="navigation"><div>Breadcrumb</div>still navigation</div>
    <p>Visible text<span aria-hidden="true">icon</span><span hidden>hidden</span>
    <span style="display: none">collapsed</span></p>
    <noscript>Enable scripts</noscript><svg><text>drawing</text></svg>
    <form><label>Search</label><input name="q"><button>Go</button><select><option>A</option></select></form>
    <aside>Sidebar</aside>
    <footer>Copyright</footer>
    </body></html>"""
    assert html_to_text(page, BASE) == "Visible text\n\nEnable scripts\nSearch"


def test_main_content_is_preferred_and_keeps_its_own_header_and_notes():
    page = """<body><header>Site banner</header><p>Cookie notice</p>
    <main><article><header><h1>Article title</h1></header>
    <p>Body text.</p><aside>A note in the article</aside><footer>Written by someone</footer>
    </article></main><p>After main</p></body>"""
    assert html_to_text(page, BASE) == (
        "# Article title\n\nBody text.\n\nA note in the article\n\nWritten by someone"
    )


def test_links_within_the_page_or_to_scripts_keep_only_their_text():
    page = """<p><a href="#install">Jump</a> <a href="javascript:void(0)">Click</a>
    <a href="mailto:team@example.test">Mail</a> <a href="https://other.test/x"><img src="i.png"></a>
    <a href="/a"><div>Block link</div></a></p>"""
    assert html_to_text(page, BASE) == ("Jump Click [Mail](mailto:team@example.test)\nBlock link")


def test_base_element_sets_the_link_root_and_entities_are_decoded():
    page = '<head><base href="https://cdn.example.test/v2/"></head><p><a href="a&amp;b">x &lt; y&nbsp;z</a></p>'
    assert html_to_text(page, BASE) == "[x < y z](https://cdn.example.test/v2/a&b)"


def test_unclosed_elements_do_not_swallow_the_page():
    # Past its 1,000 characters, an unclosed title's text is page text, read as HTML.
    assert html_to_text("<title>Only a title" + "x" * 2000 + "<p>body", BASE) == (
        "Title: Only a title" + "x" * 988 + "\n\n" + "x" * 1012 + "\n\nbody"
    )
    assert html_to_text("<p>before<pre>code without an end", BASE) == (
        "before\n\n```\ncode without an end\n```"
    )
    assert html_to_text("<div><nav>menu</div></body><p>after", BASE) == "after"
    assert html_to_text("", BASE) == ""


# Pages that Python's html.parser reads differently from one release to another:
# 3.12.12, 3.13.6 and 3.14.0 changed how it reads end tags, comments, unfinished
# constructs, title and textarea (before them, for example, "</script x>" did not
# end a script, so the rest of the page was left out without a word); 3.12.13,
# 3.13.10 and 3.14.1 made xmp, iframe, noembed, noframes and plaintext raw text;
# earlier releases also split tags at other spaces, and releases before 3.13.4,
# every 3.12 one included, decode attribute values differently. Gear Fifth reads
# these itself, so each page gives the text below on every release; run this
# file with each interpreter to check.

HIDDEN_RAW_TEXT = ["script", "style", "textarea", "iframe", "noembed", "noframes"]
# End tags that end raw text; {t} is the element's name, {T} in capitals, {M} mixed.
RAW_TEXT_ENDS = [
    "</{t}>",
    "</{T}>",
    "</{M}>",
    "</{t} x>",
    '</{t} x="1">',
    "</{t}/>",
    "</{t} />",
    "</{t} >",
    "</{t}\n>",
    "</{t}\t>",
    "</{t}\r\n>",
    "</{t}\f>",
    "</{t}\n x\n>",
    '</{t} a=">">',
    "</{t} a='>'>",
    '</{t} "a>',
    "</{t} =x>",
    "</{t} /x>",
]
# Text that does not end raw text: the element ends at the "</{t}>" after it.
RAW_TEXT_NON_ENDS = [
    "</ {t}>",
    "</{t}x>",
    "</{t}-->",
    "</{t}\v>",
    "</{t}\xa0>",
    "</{t}\x00>",
    "</{long_s}>",  # with U+017F, a long s, which matches s only ignoring case beyond ASCII
    "</{dotted_i}>",  # with U+0130, which matches i in the same way
]
# A page that ends inside raw text or its end tag: the text stops before the element.
RAW_TEXT_UNFINISHED = [
    "x <p>rest",
    "x</{t}",
    "x</{t} ",
    'x</{t} a="<p>rest',
    "x</{T}\n",
    "x</",
    "x<!--",
]


def _name(form, tag):
    return form.format(
        t=tag,
        T=tag.upper(),
        M=tag[0].upper() + tag[1:],
        long_s=tag.replace("s", "\u017f", 1),
        dotted_i=tag.replace("i", "\u0130", 1),
    )


READINGS = {}
for _tag in HIDDEN_RAW_TEXT:
    for _form in RAW_TEXT_ENDS:
        _page = f"<p>before</p><{_tag}>x <p>in</p> &amp; y{_name(_form, _tag)}<p>after</p>"
        READINGS[f"{_tag} ended by {_form!r}"] = (_page, "before\n\nafter", None)
    _page = f'<p>before</p><{_tag}>x</{_tag} a=x="y>z"><p>after</p>'
    READINGS[f"{_tag} end tag with an unquoted value"] = (_page, 'before\n\nz">\n\nafter', None)
    for _form in RAW_TEXT_NON_ENDS:
        if "s" not in _tag and "long_s" in _form or "i" not in _tag and "dotted_i" in _form:
            continue
        _page = f"<p>before</p><{_tag}>x{_name(_form, _tag)}<p>in</p></{_tag}><p>after</p>"
        READINGS[f"{_tag} not ended by {_form!r}"] = (_page, "before\n\nafter", None)
    for _form in RAW_TEXT_UNFINISHED:
        _page = f"<p>before</p><{_tag}>{_name(_form, _tag)}"
        READINGS[f"{_tag} unfinished as {_form!r}"] = (_page, "before", "malformed")
    _page = f"<p>before</p><{_tag}><{_tag}>x</{_tag}><p>after</p></{_tag}><p>last</p>"
    READINGS[f"{_tag} inside itself"] = (_page, "before\n\nafter\n\nlast", None)
    _page = f"<p>before</p><{_tag}><script>x</{_tag}><p>after</p>"
    READINGS[f"{_tag} holding a script start"] = (_page, "before\n\nafter", None)
    _page = f'<p>before</p><{_tag} a=">" b>x</{_tag}><p>after</p>'
    READINGS[f"{_tag} with a quoted > in its start tag"] = (_page, "before\n\nafter", None)
    _page = f"<div hidden><{_tag}>x</div><p>in</p></{_tag}></div><p>after</p>"
    READINGS[f"{_tag} inside a hidden element"] = (_page, "after", None)
READINGS.update(
    {
        "script ended inside a comment": (
            "<p>before</p><script><!--</script>--><p>after</p>",
            "before\n\n-->\n\nafter",
            None,
        ),
        "title text with markup and a reference": (
            "<title>a &amp; <b>b</b></title x><p>body</p>",
            "Title: a & <b>b</b>\n\nbody",
            None,
        ),
        "title ended by a self-closing capital tag": (
            "<title>a</TITLE/><p>body</p>",
            "Title: a\n\nbody",
            None,
        ),
        "title ended by a tag with a quoted >": (
            '<title>a</title b=">"><p>body</p>',
            "Title: a\n\nbody",
            None,
        ),
        "title not ended by a space after the slash": (
            "<title>a</ title>b</title><p>body</p>",
            "Title: a</ title>b\n\nbody",
            None,
        ),
        "unclosed title read as HTML": (
            "<p>before</p><title>a <b>bold</b><p>body",
            "Title: a boldbody\n\nbefore",
            None,
        ),
        "title ended by an unfinished tag": (
            '<p>before</p><title>a</title x="',
            "Title: a\n\nbefore",
            "malformed",
        ),
        "xmp text as written": (
            "<p>before</p><xmp>a &amp; <b>b</b></xmp x><p>after</p>",
            "before\n\na &amp; <b>b</b>\n\nafter",
            None,
        ),
        "unclosed xmp text to the end": (
            "<p>before</p><xmp>a <b>b",
            "before\n\na <b>b",
            None,
        ),
        "plaintext to the end": (
            "<p>before</p><plaintext>a <b>b</b></plaintext><p>c",
            "before\n\na <b>b</b></plaintext><p>c",
            None,
        ),
        "noscript ended by a tag with attributes": (
            "<p>before</p><noscript><p>x</p></noscript x><p>after</p>",
            "before\n\nx\n\nafter",
            None,
        ),
        # End tags of other elements
        "end tag with a quoted >": ('<p>before</p a=">"><p>after</p>', "before\n\nafter", None),
        "end tag with a single-quoted >": ("<b>a</b x='>'>b", "ab", None),
        "end tag ended on the next line": ("<p>a</p\n>b", "a\n\nb", None),
        "space after the slash: a comment": ("<p>a</ p>b</p>", "ab", None),
        "empty end tag": ("<p>a</>b</p>", "ab", None),
        "end tag without a letter: a comment": ("<p>a</3>b</p>", "ab", None),
        "slash at the end of the page": ("<p>a</p></", "a\n\n</", None),
        "less-than sign at the end of the page": ("<p>a</p><", "a\n\n<", None),
        # Comments, declarations and processing instructions
        "empty comment": ("<p>a</p><!-->b", "a\n\nb", None),
        "empty comment with a dash": ("<p>a</p><!--->b", "a\n\nb", None),
        "empty comment before a later end": ("<p>a</p><!-->x-->", "a\n\nx-->", None),
        "comment ended by --!>": ("<p>a</p><!--x--!>b", "a\n\nb", None),
        "comment not ended by -- >": ("<p>a</p><!-- x -- >b-->c", "a\n\nc", None),
        "comment with -- inside": ("<p>a</p><!--a-- b-->c", "a\n\nc", None),
        "doctype, declaration and instruction": (
            # Outside SVG and MathML, "<![CDATA[" is a comment up to the next ">".
            "<!DOCTYPE html><p>a</p><!x><?x?><![CDATA[x>y]]><![if !IE]><![ x>b",
            "a\n\ny]]>b",
            None,
        ),
        # Start tags
        "NUL in a tag name": ("<p>before</p><p\x00>t</p>", "before\n\nt", None),
        "no-break space inside an unquoted value": (
            "<p>before</p><div a=b\xa0hidden>t</div>",
            "before\n\nt",
            None,
        ),
        "attribute right after a quoted value": ('<div a="b"hidden>t</div><p>u</p>', "u", None),
        "empty value": ("<div hidden=>t</div><p>u</p>", "u", None),
        "references in a link target": (
            '<a href="?a=1&notify=1&copy=2&para=3&region=4&amp;x&ampx&amp=1&#38;y&copy;z&not">l</a>',
            "[l](https://docs.example.test/guide/page.html"
            "?a=1&notify=1&copy=2&para=3&region=4&x&ampx&amp=1&y\u00a9z\u00ac)",
            None,
        ),
        "references in an unquoted link target": (
            "<a href=?a=1&section=2&amp;b>l</a>",
            "[l](https://docs.example.test/guide/page.html?a=1&section=2&b)",
            None,
        ),
        # Link targets, which urllib.parse.urljoin read differently on 3.14 than on
        # 3.12 and 3.13 ("?" and ";"), and unlike browsers on all of them; see test_urls.py.
        "link with an empty query": (
            '<a href="a?">l</a>',
            "[l](https://docs.example.test/guide/a?)",
            None,
        ),
        "link to a lone semicolon": (
            '<a href=";">l</a>',
            "[l](https://docs.example.test/guide/;)",
            None,
        ),
        "link with backslashes": (
            '<a href="\\\\other.test\\x">l</a>',
            "[l](https://other.test/x)",
            None,
        ),
        "link with spaces and a line break": (
            '<a href=" a b\n/c ">l</a>',
            "[l](https://docs.example.test/guide/a%20b/c)",
            None,
        ),
        "base with a lone semicolon": (
            '<base href=";/"><a href="x">l</a>',
            "[l](https://docs.example.test/guide/;/x)",
            None,
        ),
    }
)
# A page that ends inside a construct: the text stops before it.
for _end in [
    "<!-- x",
    "<!-- x > y",
    "<!--x--",
    "<!--",
    "<!doctype",
    "<!x",
    "<?x",
    "<![CDATA[x",
    "</ x",
    "<p",
    '<p a="x',
    '<p a="x>y<p>more',
    "<p a='x>y",
    "<a b c",
    "<p/",
    "<p a=",
    "</p",
    '</p a="x>y<p>more',
]:
    READINGS[f"page ending inside {_end!r}"] = (f"<p>before</p>{_end}", "before", "malformed")


@pytest.mark.parametrize("form", READINGS)
def test_each_page_reads_the_same_on_every_python_release(form):
    page, text, cut = READINGS[form]
    assert convert(page, BASE) == Conversion(text, cut)


def test_the_parsers_own_readers_of_tags_comments_and_raw_text_are_not_used(monkeypatch):
    # They differ between Python releases. Should any be called, the page would
    # depend on the release again; here every one of them fails instead.
    def unused(*args, **kwargs):
        raise RuntimeError("html.parser read a construct itself")

    for name in (
        "parse_starttag",
        "check_for_whole_start_tag",
        "parse_endtag",
        "parse_comment",
        "parse_bogus_comment",
        "parse_html_declaration",
        "parse_pi",
        "parse_marked_section",
        "set_cdata_mode",
    ):
        monkeypatch.setattr(HTMLParser, name, unused)
    for page, text, cut in READINGS.values():
        assert convert(page, BASE) == Conversion(text, cut)


# Pages read in the states of HTML's tokenizer and the rules of its tree, as a
# browser reads them (the text a browser shows, without scripts).

LONG_VALUE = "y" * 1100  # a quoted value that closes past the first 1,024 characters read

STATES = {
    # A quoted value holding ">", after "name =", in a tag of any length
    **{
        f"quoted > after a space before =, value of {size}": (
            f'<p>before</p><div data-x ="a>{"y" * size}" hidden>secret</div><p>after</p>',
            "before\n\nafter",
            None,
        )
        for size in (10, 1100, 5000, 20000)
    },
    "link title holding markup, past 1,024 characters": (
        f'<p>before</p><a title ="<b>{LONG_VALUE}</b>" href="/x">link</a><p>after</p>',
        "before\n\n[link](https://docs.example.test/x)\n\nafter",
        None,
    ),
    # After "name/", an "=" starts another attribute, whose name ends at ">":
    # the same in a short tag and a long one.
    "a slash before =, short": (
        '<p>before</p><div data-x/="a>b" hidden>secret</div><p>after</p>',
        'before\n\nb" hidden>secret\n\nafter',
        None,
    ),
    "a slash before =, long": (
        f'<p>before</p><div data-x/="a>{LONG_VALUE}" hidden>secret</div><p>after</p>',
        f'before\n\n{LONG_VALUE}" hidden>secret\n\nafter',
        None,
    ),
    "a repeated attribute: the first counts": (
        '<a href="/first" href="/second">l</a><div hidden hidden=no>x</div>',
        "[l](https://docs.example.test/first)",
        None,
    ),
    # Script text after "<!--": "<script" there keeps the script open past a
    # "</script>", until "-->" (escaped and double escaped states)
    "a script writing a script inside <!--": (
        "<p>before</p><script><!--\ndocument.write('<script src=\"a.js\"></script>');\n"
        "var secret = 'tracking-config';\n//--></script><p>after</p>",
        "before\n\nafter",
        None,
    ),
    "a script ended in its escaped part": (
        "<p>before</p><script><!--<script>x</script>y</script>z--></script><p>after</p>",
        "before\n\nz-->\n\nafter",
        None,
    ),
    "a script with <scripts, which does not double escape": (
        "<p>before</p><script><!--<scripts>x</script><p>after</p>",
        "before\n\nafter",
        None,
    ),
    "a script with an empty <!-->": (
        "<p>before</p><script><!--><script></script><p>after</p>",
        "before\n\nafter",
        None,
    ),
    "a script left in its double escaped part": (
        "<p>before</p><script><!--<script></script><p>rest",
        "before",
        "malformed",
    ),
    # In HTML, "/>" closes only void elements; in SVG and MathML any element
    "<style/>": (
        "<p>before</p><style/>body { color: red }</style><p>after</p>",
        "before\n\nafter",
        None,
    ),
    "<script/>": (
        '<p>before</p><script src="a.js"/>var x = 1;</script><p>after</p>',
        "before\n\nafter",
        None,
    ),
    "<div hidden/>": (
        "<p>before</p><div hidden/>secret</div><p>after</p>",
        "before\n\nafter",
        None,
    ),
    "<textarea/>": (
        "<p>before</p><textarea/>typed</textarea><p>after</p>",
        "before\n\nafter",
        None,
    ),
    "<br/> and <img/>": ("<p>a<br/>b<img src=x/>c</p>", "a\nbc", None),
    "<svg/>": ("<p>before</p><svg/><p>after</p>", "before\n\nafter", None),
    "<style/> in SVG": ("<p>before</p><svg><style/></svg><p>after</p>", "before\n\nafter", None),
    # CDATA: text in SVG and MathML up to "]]>", a comment up to ">" elsewhere
    "CDATA in HTML": (
        "<p>before</p><![CDATA[ x ]> <p>shown text</p> ]]><p>after</p>",
        "before\n\nshown text\n\n]]>\n\nafter",
        None,
    ),
    "CDATA in HTML without ]]>": (
        "<p>before</p><![CDATA[ x ><p>shown text</p><p>after</p>",
        "before\n\nshown text\n\nafter",
        None,
    ),
    "CDATA in SVG holding </svg>": (
        "<p>before</p><svg><![CDATA[a>b</svg>]]></svg><p>after</p>",
        "before\n\nafter",
        None,
    ),
    # SVG and MathML: an HTML element such as <p> ends them; their integration
    # points hold HTML, where a style is raw text
    "an unclosed SVG ended by <p>": ("<svg><text>drawing<p>shown</p>", "shown", None),
    "a style in an SVG foreignObject": (
        "<svg><foreignObject><style>x</svg>y</style></foreignObject></svg><p>after</p>",
        "after",
        None,
    ),
    # HTML's stack of open elements, with its rules for end tags in foreign content:
    # an end tag ends the innermost open SVG or MathML element of its name; failing
    # that, at the first HTML element below, HTML's rule for that end tag applies,
    # and an element it ends in scope ends the SVG or MathML open inside it.
    "an SVG left open inside a div ended by </div>": (
        "<div><svg><text>drawing</div>after",
        "after",
        None,
    ),
    "an SVG style left open inside a div ended by </div>": (
        "<div><svg><style>x</div><section>after</section>",
        "after",
        None,
    ),
    "a MathML row left open inside a section ended by </section>": (
        "<section><math><mrow>x</section><a href=/x>after</a>",
        "[after](https://docs.example.test/x)",
        None,
    ),
    "an SVG left open inside a table cell ended by </td>": (
        "<table><tr><td><svg><g>x</td><td>after</td></tr></table>",
        "| after",
        None,
    ),
    "an end tag of an element that is not open leaves the SVG open": (
        "<p>a</p><svg><g>x</div>y</svg>after",
        "a\n\nafter",
        None,
    ),
    "</span> does not end an SVG inside a div, which is a special element": (
        "<span><div><svg><g>x</span>y</svg></div>after",
        "after",
        None,
    ),
    "an SVG foreignObject is a scope boundary for </div>": (
        "<div><svg><foreignObject></div>y</foreignObject></svg><p>after</p>",
        "after",
        None,
    ),
    "a MathML mi is a scope boundary for </div>": (
        "<div><math><mi>x</div>in</mi></math><p>after</p>",
        "after",
        None,
    ),
    "</g> ends the innermost open g and an SVG inside it": (
        "<svg><g><svg></g>x</svg><p>after</p>",
        "after",
        None,
    ),
    "</svg> from HTML inside a foreignObject is ignored": (
        "<svg><foreignObject><div>x</svg>y</div></foreignObject></svg><p>after</p>",
        "after",
        None,
    ),
    "<p> in an SVG inside a foreignObject ends only the inner SVG": (
        "<svg><foreignObject><svg><p>x</p></foreignObject></svg><p>after</p>",
        "after",
        None,
    ),
    "CDATA at an SVG integration point": (
        "<svg><desc><![CDATA[x></desc></svg><p>shown]]></desc></svg><p>after</p>",
        "after",
        None,
    ),
    "a MathML annotation-xml holds HTML only with an HTML encoding": (
        "<math><annotation-xml><p>shown</p></annotation-xml></math>"
        '<math><annotation-xml encoding="text/html"><p>hidden</p></annotation-xml></math>'
        "<p>after</p>",
        "shown\n\nafter",
        None,
    ),
    "a hidden element left open inside a div ended by </div>": (
        "<div><nav>menu</div>after",
        "after",
        None,
    ),
    "a hidden element ends with the inline element it was left open in": (
        "<b><span hidden>secret</b>after",
        "after",
        None,
    ),
    "</b> does not end a hidden section, a special element": (
        "<b><nav>menu</b>in</nav>after",
        "after",
        None,
    ),
    # noscript: what a browser without scripts shows, up to its end tag
    "noscript text": (
        "<p>a</p><noscript>Enable scripts</noscript><p>b</p>",
        "a\n\nEnable scripts\n\nb",
        None,
    ),
    "noscript holding an iframe without its end tag": (
        '<noscript><iframe src="https://t.example.test/ns"></noscript>'
        "<p>Main article text.</p><iframe src=v></iframe><p>after</p>",
        "Main article text.\n\nafter",
        None,
    ),
    "noscript holding a comment with </noscript>": (
        "<noscript><!-- </noscript> --><p>Hello</p></body>",
        "-->\n\nHello",
        None,
    ),
    "noscript holding an unclosed hidden element": (
        "<noscript><div hidden>x</noscript><p>after</p>",
        "after",
        None,
    ),
    "noscript holding an unclosed list and link": (
        '<noscript><ul><li><a href="/n">n</noscript><p>after</p>',
        "- [n](https://docs.example.test/n)\n\nafter",
        None,
    ),
    "noscript without its end tag": ("<noscript><p>a<p>b", "a\n\nb", None),
    "noscript in the head": (
        "<head><noscript><link rel=stylesheet href=x><style>p{}</style></noscript></head><p>a</p>",
        "a",
        None,
    ),
    # <base>: the first one with an href counts, for every link of the page
    "two base elements": (
        '<base href="/a/"><base href="b/"><a href="x">l</a>',
        "[l](https://docs.example.test/a/x)",
        None,
    ),
    "a link before the base": (
        '<a href="x">early</a> <base href="/other/"><a href="x">late</a>',
        "[early](https://docs.example.test/other/x) [late](https://docs.example.test/other/x)",
        None,
    ),
    "a base without href, then one with it": (
        '<base target=_blank><base href="/t/"><a href="x">l</a>',
        "[l](https://docs.example.test/t/x)",
        None,
    ),
    "a base in a template, an SVG, a comment and a script": (
        '<template><base href="/1/"></template><svg><base href="/2/"></svg><!-- <base href="/3/"> -->'
        '<script>"<base href=/4/>"</script><a href="x">l</a>',
        "[l](https://docs.example.test/guide/x)",
        None,
    ),
    "a javascript: base": (
        '<base href="javascript:void(0)"><a href="x">l</a>',
        "[l](https://docs.example.test/guide/x)",
        None,
    ),
    # Input as HTML reads it: a NUL character is dropped from text (U+FFFD in a
    # title), and a carriage return is a line feed
    "NUL characters": ("<title>a\x00b</title><p>c\x00d</p>", "Title: a\ufffdb\n\ncd", None),
    "carriage returns in preformatted text": ("<pre>a\rb\r\nc</pre>", "```\na\nb\nc\n```", None),
}


@pytest.mark.parametrize("form", STATES)
def test_each_page_reads_as_html_reads_it(form):
    page, text, cut = STATES[form]
    assert convert(page, BASE) == Conversion(text, cut)


# Bounds. Inputs are small; each test also caps its own time through should_stop,
# so a conversion that grew without bound would end and fail instead of running on.


def deadline(seconds):
    end = time.monotonic() + seconds
    return lambda: time.monotonic() >= end


def test_list_indentation_stops_growing_after_eight_levels():
    text = html_to_text("<ul><li>x" * 12, BASE)
    indents = [len(line) - len(line.lstrip()) for line in text.split("\n")]
    assert indents == [2 * min(level, MAX_LIST_INDENT) for level in range(12)]
    # The text grows in proportion to the page, not with the square of its depth.
    page = "<ul><li>x" * 3000
    result = convert(page, BASE, should_stop=deadline(10))
    assert result.cut is None and len(result.text) < 3 * len(page)


def test_long_base_and_link_targets_keep_only_the_link_text():
    long_base = f'<base href="https://cdn.example.test/{"b" * 3000}/">'
    links = '<p><a href="?q">relative</a> <a href="https://other.test/x">absolute</a></p>'
    assert html_to_text(long_base + links, BASE) == "relative [absolute](https://other.test/x)"
    target = "https://other.test/" + "t" * MAX_TARGET_CHARACTERS
    assert html_to_text(f'<a href="{target}">far</a>', BASE) == "far"
    # 300 links under a base of 200,000 characters stay as short as their text.
    page = f'<base href="https://cdn.example.test/{"b" * 200_000}/">' + '<a href="?">x</a>' * 300
    assert html_to_text(page, BASE) == "x" * 300


def test_the_text_is_bounded_while_it_is_produced():
    # Unbounded, this page would give about 60 million characters: 30,000 links
    # with a 2,000-character target each.
    base = f'<base href="https://cdn.example.test/{"b" * 1950}/">'
    page = base + '<p><a href="x">y</a></p>' * 30_000
    tracemalloc.start()
    try:
        result = convert(page, BASE, max_characters=50_000, should_stop=deadline(10))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.cut == "size" and len(result.text) == 50_000
    assert result.text.startswith("[y](https://cdn.example.test/")
    assert peak < 3 * 1024 * 1024, f"peak {peak} bytes while converting"


def test_conversion_stops_when_asked_with_the_text_so_far():
    page = "".join(f"<p>paragraph {n}</p>" for n in range(5000))
    calls = []

    def stop_after_three():
        calls.append(1)
        return len(calls) >= 3

    result = convert(page, BASE, should_stop=stop_after_three)
    assert result.cut == "stopped" and len(calls) == 3
    full = html_to_text(page, BASE)
    assert result.text and full.startswith(result.text) and len(result.text) < len(full)


def test_nested_links_and_code_do_not_wrap_each_other():
    assert html_to_text('<a href="/1">x<a href="/2">y</a>z</a>', BASE) == (
        "[x](https://docs.example.test/1)[y](https://docs.example.test/2)z"
    )
    assert html_to_text("<code>a<code>b</code>c</code>", BASE) == "`abc`"
    assert html_to_text('<a href="/d"><code>name</code></a>', BASE) == (
        "[`name`](https://docs.example.test/d)"
    )


def best_time(page, repeats=3):
    best = None
    for _ in range(repeats):
        began = time.perf_counter()
        result = convert(page, BASE, should_stop=deadline(15))
        took = time.perf_counter() - began
        assert result.cut is None, "conversion hit its test deadline"
        best = took if best is None else min(best, took)
    return best


FORMS = {
    "skipped nesting": lambda n: "<div hidden>" + "<div>" * n + "<b>" * n,
    "nested links": lambda n: '<a href="x">' * n + "t" + "</a>" * n,
    "nested code": lambda n: "<code>" * n + "t" + "</code>" * n,
    "nested lists": lambda n: "<ul><li>x" * n,
    # End tags that end nothing, or one element each, above many open elements.
    "end tags above open elements": lambda n: "<b>" * n + "<div>" + "</b></i>" * n,
    "end tags in SVG": lambda n: "<div>" * n + "<svg>" + "<g>" * n + "</div></p>" * n,
    "scripts and styles": lambda n: "<script>x</script a=b><style>y</style/>" * n,
    # An unclosed title is searched for its end once, however many there are.
    "unclosed titles": lambda n: "<title>x" * n,
    "comments": lambda n: "<!-- x -- y --!><!-->" * n,
    # One tag of up to 256 KB.
    "attribute flood": lambda n: "<p" + " a" * (8 * n) + ">x",
    "quoted attribute flood": lambda n: "<p" + ' a=">"' * (2 * n) + ">x",
}


@pytest.mark.parametrize("form", FORMS)
def test_conversion_time_grows_in_proportion_to_the_page(form):
    # Quadratic growth would give 4 and 16; proportional growth gives 2 and 4.
    # The bounds leave room for a busy machine.
    make = FORMS[form]
    small, double, quadruple = (best_time(make(n)) for n in (4000, 8000, 16000))
    ratios = (double / small, quadruple / small)
    assert ratios[0] < 3.2 and ratios[1] < 8, f"{form}: times {small:.4f} s, ratios {ratios}"


# Long tags. Every tag is read to its end, as HTML reads it. Past max_tag
# characters, only the attributes the conversion uses are kept: a tag holds at
# most about max_tag attributes, however long it is. Pages here stay at 256 KB,
# and should_stop ends each conversion by 10 s.


@pytest.fixture
def kept_attributes(monkeypatch):
    """How many attributes each start tag holds."""
    counts = []
    real = _Reader.handle_starttag

    def spy(self, tag, attrs):
        counts.append(len(attrs))
        return real(self, tag, attrs)

    monkeypatch.setattr(_Reader, "handle_starttag", spy)
    return counts


FLOOD = " a" * 5000
NAMES = "".join(f" a{n}" for n in range(3000))  # distinct names


LONG_TAGS = {
    "closed": ("<p>before</p><p" + FLOOD + ">after", "before\n\nafter", None),
    # A tag that does not end: the page ends inside it, and the result says so.
    "unclosed": ("<p>before</p><p" + FLOOD, "before", "malformed"),
    "quoted >": ("<p" + ' a=">"' * 2000 + ">after", "after", None),
    "single-quoted >": ("<p" + " a='>'" * 2000 + ">after", "after", None),
    "one long value": ('<p title="' + "x>" * 5000 + '">after', "after", None),
    "an unquoted value holding =": (
        '<p a=b="c>' + "x" * 3000 + '">after',
        "x" * 3000 + '">after',
        None,
    ),
    "end tag": ("<p>before</p" + FLOOD + "><p>after", "before\n\nafter", None),
    "unclosed end tag": ("<p>before</p" + FLOOD, "before", "malformed"),
    "tags inside": ("<p" + " a<b c" * 2000 + ">after", "after", None),
    "script start": ("<script" + FLOOD + ">hidden()</script><p>after", "after", None),
    "script end": ("<script>hidden()</script" + FLOOD + "><p>after", "after", None),
    "unclosed script end": ("<p>before</p><script>hidden()</script" + FLOOD, "before", "malformed"),
    "hidden first": ("<div hidden" + FLOOD + ">secret</div><p>after", "after", None),
    "hidden past the first part": ("<div" + NAMES + " hidden>secret</div><p>after", "after", None),
    "a link target past the first part": (
        "<a" + NAMES + ' href="/x">l</a>',
        "[l](https://docs.example.test/x)",
        None,
    ),
    "many": (("<p" + FLOOD + ">w") * 20, "\n\n".join(["w"] * 20), None),
}


@pytest.mark.parametrize("form", LONG_TAGS)
def test_a_tag_of_any_length_is_read_to_its_end(kept_attributes, form):
    page, text, cut = LONG_TAGS[form]
    result = convert(page, BASE, should_stop=deadline(10), max_tag_characters=512)
    assert result == Conversion(text, cut)
    assert max(kept_attributes, default=0) <= 512 // 2 + len(USED_ATTRIBUTES)


def test_a_page_given_in_pieces_reads_as_the_whole_page():
    page = "<p>before</p>" + ("<p" + ' a=">"' * 300 + FLOOD + ">w") * 3 + "<script>x</script><p>end"
    whole = _Reader(BASE, 10**6, deadline(10), 512, whole=True)
    whole.feed(page)
    whole.close()
    for piece in (100, 4096):
        reader = _Reader(BASE, 10**6, deadline(10), 512)
        for start in range(0, len(page), piece):
            reader.feed(page[start : start + piece])
        reader.close()
        assert reader.text() == whole.text() == "before\n\nw\n\nw\n\nw\n\nend", piece


def test_ordinary_tags_are_read_whole():
    value = "v" * (MAX_TAG_CHARACTERS - 100)
    page = f'<a href="/x" title="{value}">link</a><p data-x="{value}" hidden>secret</p>'
    assert html_to_text(page, BASE) == "[link](https://docs.example.test/x)"


FLOODS = {
    "closed": lambda size: "<p" + " a" * (size // 2) + ">after",
    "distinct names": lambda size: "<p" + "".join(f" a{n}" for n in range(size // 7)) + ">after",
    "unclosed": lambda size: "<p>after</p><p" + " a" * (size // 2),
    "quoted >": lambda size: "<p" + ' a=">"' * (size // 7) + ">after",
    "end tag": lambda size: "<p>after</p" + " a" * (size // 2) + ">",
    "script end tag": lambda size: "<script>x</script" + " a" * (size // 2) + "><p>after",
}


@pytest.mark.parametrize("form", FLOODS)
def test_an_attribute_flood_costs_memory_in_proportion_to_the_page(form):
    # The ceiling: 2 MiB plus twice the page. A start tag holds at most the
    # attributes of its first MAX_TAG_CHARACTERS, under 1 MiB for the 8,000 of
    # such a part; an end tag holds nothing for each. Read whole by html.parser,
    # the 256 KB page took 46 MiB.
    for size in (64 * 1024, 128 * 1024, 256 * 1024):
        page = FLOODS[form](size)
        tracemalloc.start()
        try:
            result = convert(page, BASE, should_stop=deadline(10))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert result == Conversion("after", "malformed" if form == "unclosed" else None)
        assert peak < 2 * 1024 * 1024 + 2 * len(page), f"{form}: peak {peak} bytes at {size}"


# Malformed parts


def test_a_malformed_link_or_character_reference_is_skipped():
    links = (
        '<p><a href="http://[">bracket</a> <a href="https://a\uff03b.test/">wide</a> '
        '<a href="/ok">ok</a></p>'
    )
    assert html_to_text(links, BASE) == "bracket wide [ok](https://docs.example.test/ok)"
    base = '<base href="http://[x"><a href="next">next</a>'
    assert html_to_text(base, BASE) == "[next](https://docs.example.test/guide/next)"
    digits = "&#" + "9" * 5000 + ";"
    zeros = "0" * 5000
    page = f'<p title="{digits}">a{digits}b &#{zeros}65; &#x{zeros}42; &#x110000; &#55296;</p>'
    assert html_to_text(page, BASE) == "a\ufffdb A B \ufffd \ufffd"


def test_a_construct_the_parser_rejects_keeps_the_text_before_it(monkeypatch):
    def reject(self, data):
        raise ValueError("not accepted")

    monkeypatch.setattr(html_text._Reader, "handle_comment", reject)
    result = convert("<p>before</p><!-- note --><p>after</p>", BASE)
    assert result == Conversion("before", "malformed")
