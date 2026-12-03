"""A page's encoding found and decoded as browsers do it (the HTML and Encoding standards)."""

import pytest

from gearfifth.tools import charset
from gearfifth.tools.charset import decode, encoding_for, page_text, prescan

TEXT = "<p>Gr\u00fc\u00dfe \u2013 \u6771\u4eac \u2460</p>"


@pytest.mark.parametrize(
    ("label", "name"),
    [
        ("utf-8", "UTF-8"),
        (" UTF8\t", "UTF-8"),
        ("latin1", "windows-1252"),
        ("ISO-8859-1", "windows-1252"),
        ("us-ascii", "windows-1252"),
        ("iso-8859-9", "windows-1254"),
        ("tis-620", "windows-874"),
        ("ks_c_5601-1987", "EUC-KR"),
        ("windows-949", "EUC-KR"),
        ("windows-31j", "Shift_JIS"),
        ("sjis", "Shift_JIS"),
        ("gb2312", "GBK"),
        ("x-gbk", "GBK"),
        ("big5-hkscs", "Big5"),
        ("utf-16", "UTF-16LE"),
        ("unicodefffe", "UTF-16BE"),
        ("hz-gb-2312", "replacement"),
        ("x-user-defined", "x-user-defined"),
        ("utf-7", None),
        ("latin_1", None),
        ("utf\u00ad8", None),
        ("", None),
    ],
)
def test_labels_are_the_encoding_standards(label, name):
    assert encoding_for(label) == name


@pytest.mark.parametrize(
    ("body", "header", "text"),
    [
        # A byte order mark decides before the header and the page
        ("\ufeff".encode("utf-16-le") + TEXT.encode("utf-16-le"), None, TEXT),
        ("\ufeff".encode("utf-16-be") + TEXT.encode("utf-16-be"), "iso-8859-1", TEXT),
        (b"\xef\xbb\xbf" + TEXT.encode(), "iso-8859-1", TEXT),
        # The header's charset, then the page's own declaration
        (TEXT.encode("cp1252", "ignore"), "latin1", "<p>Gr\u00fc\u00dfe \u2013  </p>"),
        (
            b'<meta charset="koi8-r">\xf0\xd2\xc9',
            "nonsense",
            '<meta charset="koi8-r">\u041f\u0440\u0438',
        ),
        # A meta naming UTF-16 means UTF-8, as the page could not be read otherwise
        (b'<meta charset="utf-16">' + TEXT.encode(), None, '<meta charset="utf-16">' + TEXT),
        # A meta in a comment is no declaration
        (
            b'<!-- <meta charset="koi8-r"> -->' + TEXT.encode(),
            None,
            '<!-- <meta charset="koi8-r"> -->' + TEXT,
        ),
        # Without any, UTF-8
        (TEXT.encode(), None, TEXT),
        (b"\xff", None, "\ufffd"),
    ],
)
def test_the_encoding_is_found_as_the_html_standard_finds_it(body, header, text):
    assert page_text(body, header, html=True) == text


def test_text_that_is_not_html_is_not_scanned_for_a_declaration():
    body = b'<meta charset="koi8-r">\xf0'
    assert page_text(body, None, html=False) == '<meta charset="koi8-r">\ufffd'


@pytest.mark.parametrize(
    ("head", "name"),
    [
        (b'<meta charset="Shift_JIS">', "Shift_JIS"),
        (b"<meta charset=euc-kr>", "EUC-KR"),
        (b"<META CHARSET='big5'>", "Big5"),
        (
            b'<meta http-equiv="Content-Type" content="text/html; charset=windows-1251">',
            "windows-1251",
        ),
        (
            b'<meta content="text/html; charset=windows-1251" http-equiv=content-type>',
            "windows-1251",
        ),
        # content without the http-equiv pragma does not count
        (b'<meta content="text/html; charset=windows-1251">', None),
        (b'<meta charset="nonsense"><meta charset="koi8-r">', "koi8-r".upper()),
        (b'<meta charset="x-user-defined">', "windows-1252"),
        (b"<p title='<meta charset=koi8-r>'>", None),
        (b"<script>document.write('<meta charset=koi8-r>')", "KOI8-R"),
        (b'<?xml version="1.0" encoding="windows-1250"?>', "windows-1250"),
        (b'<?xml version="1.0" encoding="utf-16"?>', "UTF-8"),
        (b"<\x00?\x00x\x00m\x00l\x00", "UTF-16LE"),
        (b"<!-- unclosed <meta charset=koi8-r>", None),
        (b'<meta charset="koi8-r"', None),
    ],
)
def test_the_prescan_reads_declarations_as_the_html_standard_does(head, name):
    # A script's text is not skipped by the prescan, so a meta written in it counts.
    assert prescan(head) == name


@pytest.mark.parametrize(
    ("name", "data", "text"),
    [
        # Single-byte tables where Python's codecs differ from the standard's
        ("windows-1252", b"\x80\x81\x8d\x9d\xff", "\u20ac\x81\x8d\x9d\u00ff"),
        ("windows-1253", b"\x81\xaa\xff", "\x81\ufffd\ufffd"),
        ("windows-1255", b"\xca\xd9", "\u05ba\ufffd"),
        ("windows-874", b"\x81\xdb", "\x81\ufffd"),
        ("KOI8-U", b"\xae\xbe", "\u045e\u040e"),
        ("ISO-8859-3", b"\xa5", "\ufffd"),
        # Shift_JIS is windows-31J: NEC row 13 and the user-defined area
        (
            "Shift_JIS",
            "\u6771\u4eac \u2460".encode("cp932") + b"\xf0\x40\xa1\x80\xa0",
            "\u6771\u4eac \u2460\ue000\uff61\x80\ufffd",
        ),
        ("Shift_JIS", b"\x81\x20\x81\xfd", "\ufffd \ufffd"),
        # EUC-KR is windows-949
        (
            "EUC-KR",
            "\ud55c\uad6d\uc5b4 \ub620\ubc29\uac01\ud558".encode("cp949"),
            "\ud55c\uad6d\uc5b4 \ub620\ubc29\uac01\ud558",
        ),
        # Big5 pointers Python's big5hkscs reads otherwise, and the pairs of code points
        ("Big5", b"\x87\x40\xa1\x45\x88\x62", "\u43f0\u2027\u00ca\u0304"),
        ("Big5", b"\x81\x20\x80", "\ufffd \ufffd"),
        # EUC-JP: jis0208 with NEC rows, jis0212 and half-width katakana
        ("EUC-JP", b"\xa1\xc1\xad\xa1\x8f\xa2\xb7\x8e\xb1", "\uff5e\u2460\uff5e\uff71"),
        ("EUC-JP", b"\x8f\xa1 \xa1", "\ufffd \ufffd"),
        # gb18030 (and GBK): the 2022 mappings, the euro sign at 0x80 and four-byte forms
        ("gb18030", b"\xa6\xd9\x80\x81\x30\x81\x30\x81\x35\xf4\x37", "\ufe10\u20ac\u0080\ue7c7"),
        ("GBK", b"\x81\x30\x81", "\ufffd"),
        ("gb18030", b"\x81\x30 ", "\ufffd0 "),
        # ISO-2022-JP
        ("ISO-2022-JP", b"a\x1b$B\x45\x6c\x35\x7e\x1b(Bb", "a\u6771\u4eacb"),
        ("ISO-2022-JP", b"\x1b(J\x5c\x7e\x1b(I\x31\x1b(B", "\u00a5\u203e\uff71"),
        ("ISO-2022-JP", b"\x1b(B\x1b(Bx\x1b$Bz", "\ufffdx\ufffd"),
        # The others
        ("x-user-defined", b"a\x80\xff", "a\uf780\uf7ff"),
        ("replacement", b"anything", "\ufffd"),
        # A lone surrogate, then an odd byte at the end: one error
        ("UTF-16LE", b"a\x00\x00\xd8b", "a\ufffd"),
        ("UTF-8", b"a\xf0\x80\x80b\xe0\xa0", "a\ufffd\ufffd\ufffdb\ufffd"),
    ],
)
def test_bytes_decode_as_the_encoding_standards_decoders_decode_them(name, data, text):
    assert decode(data, name) == text


@pytest.mark.parametrize("name", list(charset.FAST))
def test_the_quick_python_decoding_gives_what_the_standards_decoder_gives(name, monkeypatch):
    # Every byte sequence of one and two bytes, and the starts of longer ones:
    # decoded at once by Python's codec where it applies, and token by token.
    cases = [bytes([a]) for a in range(256)] + [
        bytes([a, b]) for a in range(0x80, 0x100) for b in range(256)
    ]
    quick = [decode(data, name) for data in cases]
    monkeypatch.setattr(charset, "_fast", lambda body, name: None)
    assert quick == [decode(data, name) for data in cases]


def test_the_fix_tables_are_applied():
    for pointer, value in charset.BIG5_FIXES.items():
        lead, rest = divmod(pointer, 157)
        data = bytes([0x81 + lead, rest + (0x40 if rest < 0x3F else 0x62)])
        expected = (
            "\ufffd" + (chr(data[1]) if data[1] < 0x80 else "")
            if value == -1
            else ("".join(map(chr, value)) if isinstance(value, tuple) else chr(value))
        )
        assert decode(data, "Big5") == expected, pointer
    for pointer, value in charset.GB18030_FIXES.items():
        lead, rest = divmod(pointer, 190)
        data = bytes([0x81 + lead, rest + (0x40 if rest < 0x3F else 0x41)])
        assert decode(data, "gb18030") == chr(value), pointer
