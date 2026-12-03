"""Links and redirects resolved as the URL Standard says, the same on every Python release.

urllib.parse.urljoin, which these replace, gave other addresses for several of
the references below on 3.12 and 3.13 than on 3.14 ("?", "a?", "a#", ";",
"..?"), and unlike browsers on all of them (backslashes, "%2e%2e", "a//b",
"///host", "https:host", spaces). Run this file with each interpreter to check.
"""

import urllib.parse

import pytest

from gearfifth.tools import urls
from gearfifth.tools.urls import clean, resolve

PAGE = "https://f.test/dir/page.html?q=1#frag"

REFERENCES = {
    # Empty query and fragment, and ";", which differed between Python releases
    "?": "https://f.test/dir/page.html?",
    "a?": "https://f.test/dir/a?",
    "a#": "https://f.test/dir/a#",
    "?#": "https://f.test/dir/page.html?#",
    ";": "https://f.test/dir/;",
    ";x": "https://f.test/dir/;x",
    "a;b": "https://f.test/dir/a;b",
    "../?": "https://f.test/?",
    "..?": "https://f.test/?",
    "..#": "https://f.test/#",
    # Queries and fragments
    "?a#b": "https://f.test/dir/page.html?a#b",
    "#f": "https://f.test/dir/page.html?q=1#f",
    "x?y?z#w#v": "https://f.test/dir/x?y?z#w#v",
    "": "https://f.test/dir/page.html?q=1",
    # Dot segments, written plainly or percent-encoded
    ".": "https://f.test/dir/",
    "./": "https://f.test/dir/",
    "..": "https://f.test/",
    "../": "https://f.test/",
    "../..": "https://f.test/",
    "../../../x": "https://f.test/x",
    "/..": "https://f.test/",
    "/./x": "https://f.test/x",
    "/a/..": "https://f.test/",
    "/a/.": "https://f.test/a/",
    "a/..": "https://f.test/dir/",
    "a/.": "https://f.test/dir/a/",
    "a/./b/../c": "https://f.test/dir/a/c",
    "%2e%2e/x": "https://f.test/x",
    ".%2E/x": "https://f.test/x",
    "%2e/x": "https://f.test/dir/x",
    "%2E": "https://f.test/dir/",
    "https://h.test/a/../b": "https://h.test/b",
    # Empty segments are kept
    "a//b": "https://f.test/dir/a//b",
    "a/": "https://f.test/dir/a/",
    "/": "https://f.test/",
    # Another host, with the page's scheme, and any number of slashes
    "//other.test": "https://other.test",
    "//other.test/x?y": "https://other.test/x?y",
    "///x": "https://x",
    "////other.test/x": "https://other.test/x",
    "//": None,
    "//h.test?x": "https://h.test?x",
    # Backslashes are slashes
    "\\\\other.test\\x": "https://other.test/x",
    "\\x": "https://f.test/x",
    "a\\b": "https://f.test/dir/a/b",
    # The page's scheme without "//" is relative; another scheme is absolute
    "https:": "https://f.test/dir/page.html?q=1",
    "https:x": "https://f.test/dir/x",
    "https:/x": "https://f.test/x",
    "http:x": "http://x",
    "http:/x": "http://x",
    "HTTPS://Other.Test/": "https://Other.Test/",
    "https://h.test?x": "https://h.test?x",
    "https://h.test#x": "https://h.test#x",
    # Other schemes are returned for the caller to keep or refuse
    "mailto:a@b.test": "mailto:a@b.test",
    "MAILTO:a b@x.test?subject=a b": "mailto:a b@x.test?subject=a%20b",
    "javascript:x": "javascript:x",
    "x:y": "x:y",
    # Spaces and control characters
    "  /x  ": "https://f.test/x",
    "\t/x\n": "https://f.test/x",
    "a\tb\nc\rd": "https://f.test/dir/abcd",
    "\x00/x\x1f": "https://f.test/x",
    "a b": "https://f.test/dir/a%20b",
    "a\x01b\x7fc": "https://f.test/dir/a%01b%7Fc",
    "a?b c#d e": "https://f.test/dir/a?b%20c#d%20e",
    "#a b": "https://f.test/dir/page.html?q=1#a%20b",
    # Hosts and ports, kept as written when valid
    "https://[::1]:8443/x": "https://[::1]:8443/x",
    "//h.test:/x": "https://h.test:/x",
    "//h.test:099/x": "https://h.test:099/x",
    "//h.test:65535/": "https://h.test:65535/",
    "//h.test:65536/": None,
    "//h.test:8a/": None,
    "//h.test:1:2/": None,
    "//h t/": None,
    "//h<t/": None,
    "//exa%41mple.test/": "https://exa%41mple.test/",
    "//%C3%BC.test/": "https://%C3%BC.test/",
    "//%C3/": None,
    "//%/": None,
    "//%2F.test/": None,
    "//b\u00fccher.test/\u00fc?\u00fc#\u00fc": "https://b\u00fccher.test/\u00fc?\u00fc#\u00fc",
    "//x\uff0fy.test/": None,
    "//a\uff03b.test/": None,
    "//h..t/": "https://h..t/",
    "//0x7f.1/": "https://0x7f.1/",
    "//1.2.3/": "https://1.2.3/",
    "//0x/": "https://0x/",
    "//1.2.3.256/": None,
    "//08.1/": None,
    "//1.2.3.4.5/": None,
    "//4294967296/": None,
    "//[::1/": None,
    "//[::1]x/": None,
    "//[fe80::1%25en0]/": None,
    "//[1::2::3]/": None,
    "//[::ffff:1.2.3.4]/": "https://[::ffff:1.2.3.4]/",
    # User names and passwords
    "https://user:pa:ss@other.test/": "https://user:pa%3Ass@other.test/",
    "https://u@v@w.test/": "https://u%40v@w.test/",
    "https://:pw@w.test/": "https://:pw@w.test/",
    "https://user:@w.test/": "https://user@w.test/",
    "//@h.test/": "https://h.test/",
    "//user@/": None,
    # Hosts the standard's mapping rejects: a noncharacter, U+FFFD, and a host
    # that is only a soft hyphen, which the mapping removes
    "//\ufdd0zyx.com/": None,
    "//%ef%b7%90zyx.com/": None,
    "//\ufffd/": None,
    "//%EF%BF%BD/": None,
    "//\uffffy/": None,
    "//\u00ad/": None,
    "//%C2%AD/": None,
    "//a\u00adb.test/": "https://a\u00adb.test/",
    # Characters Unicode 3.2 did not have are kept: the verdict is the same on
    # every Python release, whatever its Unicode data (outlined digits of
    # Unicode 16.0 do not read as digits)
    "//1.2.3.\U0001ccf9\U0001ccf9\U0001ccf9/": "https://1.2.3.\U0001ccf9\U0001ccf9\U0001ccf9/",
    # Here the last part is a number, so the host must be an IPv4 address, and
    # "0x" with an outlined digit is not a part of one.
    "//0x\U0001ccf7f.1/": None,
    # Other schemes: their host and port are checked as the standard does
    "mailto://[:1]": None,
    "mailto://test:test": None,
    "mailto://:443": None,
    "mailto://host:25/x": "mailto://host:25/x",
    "ftp://example.com%80/": None,
    "file://example:1/": None,
    "file:///etc/hosts": "file:///etc/hosts",
}


@pytest.mark.parametrize("reference", REFERENCES)
def test_each_reference_resolves_to_the_address_the_url_standard_gives(reference):
    assert resolve(PAGE, reference) == REFERENCES[reference]


BASES = [
    # A base written without a path has the path "/"
    ("https://h.test", "?x", "https://h.test/?x"),
    ("https://h.test", "a", "https://h.test/a"),
    ("https://h.test", "", "https://h.test/"),
    ("https://h.test?q", "#f", "https://h.test/?q#f"),
    ("https://h.test/a/b/", "../c", "https://h.test/a/c"),
    ("http://localhost:8080/x/y?z", "https:", None),
    ("http://localhost:8080/x/y?z", "https:x", "https://x"),
    ("HTTP://LOCALHOST/x", "y", "http://LOCALHOST/y"),
    (" https://h.test/a\t", "b", "https://h.test/b"),
    # Without a base, or against one that is not http or https, only absolute
    # references resolve
    (None, "a", None),
    (None, "https://x.test", "https://x.test"),
    (None, "//x.test/", None),
    ("mailto:x@y.test", "a", None),
    ("mailto:x@y.test", "https://x.test/", "https://x.test/"),
    ("https://", "a", None),
]


@pytest.mark.parametrize(("base", "reference", "address"), BASES)
def test_a_reference_resolves_against_its_base_as_the_url_standard_says(base, reference, address):
    assert resolve(base, reference) == address


def test_clean_removes_what_the_standard_removes_and_nothing_else():
    assert clean(" \x00\t a\tb\nc\rd \x1f") == "abcd"
    assert clean("a b\x01\x7f") == "a b\x01\x7f"  # encoded later, not removed
    assert clean("\u00a0a\u00a0") == "\u00a0a\u00a0"  # a no-break space is kept


def test_hosts_are_checked_with_unicode_data_that_no_python_release_changes(monkeypatch):
    # unicodedata.normalize uses the interpreter's own Unicode version (15.0 in
    # 3.12, 16.0 in 3.14); a host is mapped with the Unicode 3.2 data every
    # release keeps unchanged.
    import unicodedata

    def changed(form, text):
        raise RuntimeError("the interpreter's own Unicode data was used")

    references = [
        "//x\uff0fy.test/",
        "//b\u00fccher.test/",
        "//\u00ad/",
        "//1.2.3.\U0001ccf9/",
        "//\uff21.test/",
    ]
    expected = [
        None,
        "https://b\u00fccher.test/",
        None,
        "https://1.2.3.\U0001ccf9/",
        "https://\uff21.test/",
    ]
    urls._base.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(unicodedata, "normalize", changed)
        results = [resolve(PAGE, reference) for reference in references]
    assert results == expected


def test_no_function_of_urllib_parse_is_used(monkeypatch):
    # urllib.parse differs between Python releases; should urls.py call it, the
    # result would depend on the release again.
    def unused(*args, **kwargs):
        raise RuntimeError("urllib.parse was used")

    for name in ("urljoin", "urlsplit", "urlparse", "urlunsplit", "urlunparse", "unquote", "quote"):
        monkeypatch.setattr(urllib.parse, name, unused)
    urls._base.cache_clear()
    for reference, address in REFERENCES.items():
        assert resolve(PAGE, reference) == address
    for base, reference, address in BASES:
        assert resolve(base, reference) == address
