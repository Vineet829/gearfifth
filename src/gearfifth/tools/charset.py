"""A web page's text from its bytes, decoded as browsers find and decode it.

The encoding is found as the HTML standard's encoding sniffing algorithm finds
it: a byte order mark; then the charset of the reply's Content-Type; then, for
HTML, a prescan of the page's first 1,024 bytes for a <meta> declaration of
its charset, or an XML declaration; otherwise UTF-8, the default the standard
suggests. Each name is read with the Encoding Standard's table of labels
(https://encoding.spec.whatwg.org/), and the bytes are decoded as its decoders
decode them: with Python's codecs where they give the same characters as the
standard's index tables, and with the tables below where they do not. Decoding
never fails: bytes that stand for no character become U+FFFD, as the standard
says.
"""

from __future__ import annotations

import codecs
import functools
import re

# The Encoding Standard's labels of each encoding (encodings.json there).
LABELS = {
    "UTF-8": "unicode-1-1-utf-8 unicode11utf8 unicode20utf8 utf-8 utf8 x-unicode20utf8",
    "IBM866": "866 cp866 csibm866 ibm866",
    "ISO-8859-2": "csisolatin2 iso-8859-2 iso-ir-101 iso8859-2 iso88592 iso_8859-2 iso_8859-2:1987 l2 latin2",
    "ISO-8859-3": "csisolatin3 iso-8859-3 iso-ir-109 iso8859-3 iso88593 iso_8859-3 iso_8859-3:1988 l3 latin3",
    "ISO-8859-4": "csisolatin4 iso-8859-4 iso-ir-110 iso8859-4 iso88594 iso_8859-4 iso_8859-4:1988 l4 latin4",
    "ISO-8859-5": "csisolatincyrillic cyrillic iso-8859-5 iso-ir-144 iso8859-5 iso88595 iso_8859-5 iso_8859-5:1988",
    "ISO-8859-6": "arabic asmo-708 csiso88596e csiso88596i csisolatinarabic ecma-114 iso-8859-6 iso-8859-6-e iso-8859-6-i iso-ir-127 iso8859-6 iso88596 iso_8859-6 iso_8859-6:1987",
    "ISO-8859-7": "csisolatingreek ecma-118 elot_928 greek greek8 iso-8859-7 iso-ir-126 iso8859-7 iso88597 iso_8859-7 iso_8859-7:1987 sun_eu_greek",
    "ISO-8859-8": "csiso88598e csisolatinhebrew hebrew iso-8859-8 iso-8859-8-e iso-ir-138 iso8859-8 iso88598 iso_8859-8 iso_8859-8:1988 visual",
    "ISO-8859-8-I": "csiso88598i iso-8859-8-i logical",
    "ISO-8859-10": "csisolatin6 iso-8859-10 iso-ir-157 iso8859-10 iso885910 l6 latin6",
    "ISO-8859-13": "iso-8859-13 iso8859-13 iso885913",
    "ISO-8859-14": "iso-8859-14 iso8859-14 iso885914",
    "ISO-8859-15": "csisolatin9 iso-8859-15 iso8859-15 iso885915 iso_8859-15 l9",
    "ISO-8859-16": "iso-8859-16",
    "KOI8-R": "cskoi8r koi koi8 koi8-r koi8_r",
    "KOI8-U": "koi8-ru koi8-u",
    "macintosh": "csmacintosh mac macintosh x-mac-roman",
    "windows-874": "dos-874 iso-8859-11 iso8859-11 iso885911 tis-620 windows-874",
    "windows-1250": "cp1250 windows-1250 x-cp1250",
    "windows-1251": "cp1251 windows-1251 x-cp1251",
    "windows-1252": "ansi_x3.4-1968 ascii cp1252 cp819 csisolatin1 ibm819 iso-8859-1 iso-ir-100 iso8859-1 iso88591 iso_8859-1 iso_8859-1:1987 l1 latin1 us-ascii windows-1252 x-cp1252",
    "windows-1253": "cp1253 windows-1253 x-cp1253",
    "windows-1254": "cp1254 csisolatin5 iso-8859-9 iso-ir-148 iso8859-9 iso88599 iso_8859-9 iso_8859-9:1989 l5 latin5 windows-1254 x-cp1254",
    "windows-1255": "cp1255 windows-1255 x-cp1255",
    "windows-1256": "cp1256 windows-1256 x-cp1256",
    "windows-1257": "cp1257 windows-1257 x-cp1257",
    "windows-1258": "cp1258 windows-1258 x-cp1258",
    "x-mac-cyrillic": "x-mac-cyrillic x-mac-ukrainian",
    "GBK": "chinese csgb2312 csiso58gb231280 gb2312 gb_2312 gb_2312-80 gbk iso-ir-58 x-gbk",
    "gb18030": "gb18030",
    "Big5": "big5 big5-hkscs cn-big5 csbig5 x-x-big5",
    "EUC-JP": "cseucpkdfmtjapanese euc-jp x-euc-jp",
    "ISO-2022-JP": "csiso2022jp iso-2022-jp",
    "Shift_JIS": "csshiftjis ms932 ms_kanji shift-jis shift_jis sjis windows-31j x-sjis",
    "EUC-KR": "cseuckr csksc56011987 euc-kr iso-ir-149 korean ks_c_5601-1987 ks_c_5601-1989 ksc5601 ksc_5601 windows-949",
    "replacement": "csiso2022kr hz-gb-2312 iso-2022-cn iso-2022-cn-ext iso-2022-kr replacement",
    "UTF-16BE": "unicodefffe utf-16be",
    "UTF-16LE": "csunicode iso-10646-ucs-2 ucs-2 unicode unicodefeff utf-16 utf-16le",
    "x-user-defined": "x-user-defined",
}

LABEL_TO_ENCODING = {label: name for name, labels in LABELS.items() for label in labels.split()}
ASCII_WHITESPACE = "\t\n\f\r "

# Single-byte encodings and the Python codec whose table each one starts from.
SINGLE_BYTE = {
    "IBM866": "cp866",
    **{f"ISO-8859-{n}": f"iso8859-{n}" for n in (2, 3, 4, 5, 6, 7, 8, 10, 13, 14, 15, 16)},
    "ISO-8859-8-I": "iso8859-8",
    "KOI8-R": "koi8-r",
    "KOI8-U": "koi8-u",
    "macintosh": "mac-roman",
    "windows-874": "cp874",
    **{f"windows-{n}": f"cp{n}" for n in range(1250, 1259)},
    "x-mac-cyrillic": "mac-cyrillic",
}
# Where the standard's single-byte tables differ from Python's codecs: in
# windows-874 and windows-1250 to windows-1258, a byte from 0x80 to 0x9F that
# the codec leaves undefined is the code point of the same value; and these bytes.
SINGLE_BYTE_FIXES = {"KOI8-U": {0xAE: 0x045E, 0xBE: 0x040E}, "windows-1255": {0xCA: 0x05BA}}
# Pointers of the standard's index tables whose code point Python's codec
# (big5hkscs, euc_jp, gb18030) does not give, -1 for none; a pair for two code
# points. jis0208 needs none: Python's cp932 gives every pointer of it.
BIG5_FIXES = {
    1000: 0x3875,
    1001: 0x21D53,
    1002: 0x2369E,
    1003: 0x26021,
    1004: 0x3EEC,
    1005: 0x258DE,
    1006: 0x3AF5,
    1007: 0x7AFC,
    1008: 0x9F97,
    1009: 0x24161,
    1010: 0x2890D,
    1011: 0x231EA,
    1012: 0x20A8A,
    1013: 0x2325E,
    1014: 0x430A,
    1015: 0x8484,
    1016: 0x9F96,
    1017: 0x942F,
    1018: 0x4930,
    1019: 0x8613,
    1020: 0x5896,
    1021: 0x974A,
    1022: 0x9218,
    1023: 0x79D0,
    1024: 0x7A32,
    1025: 0x6660,
    1026: 0x6A29,
    1027: 0x889D,
    1028: 0x744C,
    1029: 0x7BC5,
    1030: 0x6782,
    1031: 0x7A2C,
    1032: 0x524F,
    1033: 0x9046,
    1034: 0x34E6,
    1035: 0x73C4,
    1036: 0x25DB9,
    1037: 0x74C6,
    1038: 0x9FC7,
    1039: 0x57B3,
    1040: 0x492F,
    1041: 0x544C,
    1042: 0x4131,
    1043: 0x2368E,
    1044: 0x5818,
    1045: 0x7A72,
    1046: 0x27B65,
    1047: 0x8B8F,
    1048: 0x46AE,
    1049: 0x26E88,
    1050: 0x4181,
    1051: 0x25D99,
    1052: 0x7BAE,
    1053: 0x224BC,
    1054: 0x9FC8,
    1055: 0x224C1,
    1056: 0x224C9,
    1057: 0x224CC,
    1058: 0x9FC9,
    1059: 0x8504,
    1060: 0x235BB,
    1061: 0x40B4,
    1062: 0x9FCA,
    1063: 0x44E1,
    1064: 0x2ADFF,
    1065: 0x62C1,
    1066: 0x706E,
    1067: 0x9FCB,
    2082: 0x7BB8,
    2088: 0x7C06,
    2103: 0x7CCE,
    2114: 0x7DD2,
    2123: 0x7E1D,
    2148: 0x8005,
    2151: 0x8028,
    2221: 0x83C1,
    2239: 0x84A8,
    2244: 0x840F,
    2303: 0x89A6,
    2304: 0x89A9,
    2354: 0x8D77,
    2400: 0x90FD,
    2413: 0x92B9,
    2477: 0x975C,
    2498: 0x97FF,
    2605: 0x9F16,
    2673: 0x8503,
    2746: 0x5159,
    2747: 0x515B,
    2748: 0x515D,
    2749: 0x515E,
    2771: 0x936E,
    2780: 0x7479,
    2990: 0x6D67,
    3087: 0x799B,
    3259: 0x9097,
    3301: 0x975D,
    3436: 0x701E,
    3451: 0x5B28,
    4136: 0x7201,
    4138: 0x77D7,
    4141: 0x7E87,
    4182: 0x99D6,
    4206: 0x91D4,
    4220: 0x60DE,
    4230: 0x6FB6,
    4241: 0x8F36,
    4258: 0x4FBB,
    4273: 0x71DF,
    4279: 0x9104,
    4282: 0x9DF0,
    4294: 0x83CF,
    4329: 0x5C10,
    4330: 0x79E3,
    4349: 0x5A67,
    4419: 0x8F0B,
    4422: 0x7B51,
    4494: 0x62D0,
    4624: 0x6062,
    4694: 0x75F9,
    4708: 0x6C4A,
    4742: 0x9B2E,
    4748: 0x9F17,
    4815: 0x50ED,
    4828: 0x5F0C,
    4902: 0x880F,
    4922: 0x62CE,
    4982: 0x7468,
    4992: 0x7162,
    4997: 0x7250,
    5029: 0x2027,
    5038: 0xFE51,
    5120: 0x00AF,
    5153: 0xFF5E,
    5168: 0x2295,
    5169: 0x2299,
    5182: 0x2215,
    5183: 0xFE68,
    5185: 0xFFE5,
    5187: 0xFFE0,
    5188: 0xFFE1,
    5432: 0x2400,
    5433: 0x2401,
    5434: 0x2402,
    5435: 0x2403,
    5436: 0x2404,
    5437: 0x2405,
    5438: 0x2406,
    5439: 0x2407,
    5440: 0x2408,
    5441: 0x2409,
    5442: 0x240A,
    5443: 0x240B,
    5444: 0x240C,
    5445: 0x240D,
    5446: 0x240E,
    5447: 0x240F,
    5448: 0x2410,
    5449: 0x2411,
    5450: 0x2412,
    5451: 0x2413,
    5452: 0x2414,
    5453: 0x2415,
    5454: 0x2416,
    5455: 0x2417,
    5456: 0x2418,
    5457: 0x2419,
    5458: 0x241A,
    5459: 0x241B,
    5460: 0x241C,
    5461: 0x241D,
    5462: 0x241E,
    5463: 0x241F,
    5464: 0x2421,
    5465: 0x20AC,
    10942: 0x5EF4,
    10946: 0x65E0,
    10948: 0x7676,
    10950: 0x96B6,
    10957: 0x3003,
    10958: 0x4EDD,
    19028: 0x5029,
    19035: 0x507D,
    19088: 0x5305,
    19096: 0x5344,
    19112: 0x537F,
    19162: 0x5605,
    19240: 0x5A77,
    19299: 0x5E75,
    19305: 0x5ED0,
    19326: 0x5F58,
    19355: 0x60A4,
    19398: 0x6490,
    19439: 0x6674,
    19454: 0x675E,
    19553: 0x6C9C,
    19554: 0x6E1D,
    19557: 0x6E2F,
    19611: 0x716E,
    19643: 0x732A,
    19672: 0x745C,
    19697: 0x74E9,
    19748: 0x7809,
}
JIS0212_FIXES = {
    116: 0xFF5E,
}
GB18030_FIXES = {
    6555: 0x3000,
    7182: 0xFE10,
    7183: 0xFE12,
    7184: 0xFE11,
    7185: 0xFE13,
    7186: 0xFE14,
    7187: 0xFE15,
    7188: 0xFE16,
    7201: 0xFE17,
    7202: 0xFE18,
    7208: 0xFE19,
    7533: 0x1E3F,
    23775: 0x9FB4,
    23783: 0x9FB5,
    23788: 0x9FB6,
    23789: 0x9FB7,
    23795: 0x9FB8,
    23812: 0x9FB9,
    23829: 0x9FBA,
    23845: 0x9FBB,
}
GB18030_FOUR_BYTE_FIXES = {7457: 0xE7C7}

# The bytes of one character, or of a run of ASCII characters, in each
# multi-byte encoding, as its decoder in the standard reads them; any other
# byte is an error on its own.
TOKENS = {
    "Shift_JIS": rb"[\x00-\x7f]+|[\x81-\x9f\xe0-\xfc][\x40-\x7e\x80-\xfc]|[\x81-\x9f\xe0-\xfc][\xfd-\xff]|[\x80-\xff]",
    "EUC-KR": rb"[\x00-\x7f]+|[\x81-\xfe][\x41-\xfe]|[\x81-\xfe]\xff|[\x80-\xff]",
    "Big5": rb"[\x00-\x7f]+|[\x81-\xfe][\x40-\x7e\xa1-\xfe]|[\x81-\xfe][\x80-\xa0\xff]|[\x80-\xff]",
    "EUC-JP": (
        rb"[\x00-\x7f]+|\x8e[\xa1-\xdf]|\x8f[\xa1-\xfe][\xa1-\xfe]|\x8f[\xa1-\xfe][\x80-\xa0\xff]"
        rb"|\x8f[\xa1-\xfe]|[\xa1-\xfe][\xa1-\xfe]|\x8e[\x80-\xa0\xe0-\xff]|[\x8f\xa1-\xfe][\x80-\xa0\xff]"
        rb"|[\x80-\xff]"
    ),
    "gb18030": (
        rb"[\x00-\x7f]+|[\x81-\xfe][\x30-\x39][\x81-\xfe][\x30-\x39]|[\x81-\xfe][\x40-\x7e\x80-\xfe]"
        rb"|[\x81-\xfe]\xff|[\x81-\xfe][\x30-\x39][\x81-\xfe]?\Z|[\x80-\xff]"
    ),
}
TOKENS = {name: re.compile(pattern) for name, pattern in TOKENS.items()}
PRESCAN_BYTES = 1024
META = re.compile(rb"<meta[\t\n\f\r /]", re.IGNORECASE)
TAG_START = re.compile(rb"</?[A-Za-z]")
CHARSET_WORD = re.compile(r"charset", re.IGNORECASE)


def encoding_for(label: str | bytes | None) -> str | None:
    """The encoding a label names in the Encoding Standard, or None."""
    if label is None:
        return None
    if isinstance(label, bytes):
        label = label.decode("latin-1")
    return LABEL_TO_ENCODING.get(label.strip(ASCII_WHITESPACE).lower() if label.isascii() else "")


def page_text(body: bytes, charset: str | None, html: bool) -> str:
    """The text of a reply: body decoded in the encoding found for it.

    charset is the label of the reply's Content-Type, if any; html says
    whether the body is an HTML page, whose start is scanned for a declaration.
    """
    for mark, name in (
        (b"\xef\xbb\xbf", "UTF-8"),
        (b"\xfe\xff", "UTF-16BE"),
        (b"\xff\xfe", "UTF-16LE"),
    ):
        if body.startswith(mark):
            return decode(body[len(mark) :], name)
    name = encoding_for(charset)
    if name is None and html:
        name = prescan(body[:PRESCAN_BYTES])
    return decode(body, name or "UTF-8")


def decode(body: bytes, name: str) -> str:
    """body decoded as the Encoding Standard's decoder for the encoding name decodes it."""
    if name == "UTF-8":
        return body.decode("utf-8", "replace")
    if name in ("UTF-16LE", "UTF-16BE"):
        return body.decode(name.lower(), "replace")
    if name in SINGLE_BYTE:
        return codecs.charmap_decode(body, "strict", _single_byte_table(name))[0]
    if name == "replacement":
        return "\ufffd" if body else ""
    if name == "x-user-defined":
        return "".join(chr(byte) if byte < 0x80 else chr(0xF700 + byte) for byte in body)
    if name == "ISO-2022-JP":
        return _iso_2022_jp(body)
    if name == "GBK":
        name = "gb18030"  # the standard decodes GBK as gb18030
    fast = _fast(body, name)
    if fast is not None:
        return fast
    decode_token = _TOKEN_DECODERS[name]
    parts = []
    for found in TOKENS[name].finditer(body):
        token = found.group()
        parts.append(token.decode("ascii") if token[0] < 0x80 else decode_token(token))
    return "".join(parts)


@functools.cache
def _single_byte_table(name: str) -> str:
    table = list(bytes(range(256)).decode(SINGLE_BYTE[name], "replace"))
    for byte in range(0x80, 0x100):
        if table[byte] == "\ufffd" and name.startswith("windows-") and byte < 0xA0:
            table[byte] = chr(byte)
    for byte, code_point in SINGLE_BYTE_FIXES.get(name, {}).items():
        table[byte] = chr(code_point)
    return "".join(table)


# Python's codec decodes these at once, and gives the same text as the
# standard's decoder for a body it accepts that holds none of the sequences in
# the second field (test_charset.py checks every sequence of one and two
# bytes); any other body is decoded token by token.
FAST = {
    "Shift_JIS": ("cp932", re.compile(rb"\xa0|[\xfd-\xff]")),
    "EUC-KR": ("cp949", re.compile(rb"\xc9[\xa1-\xfe]|\xfe[\xa1-\xfe]")),
    "gb18030": (
        "gb18030",
        re.compile(rb"\x81\x35\xf4\x37|[\x81-\xfe][\x30-\x39][\x81-\xfe][\x30-\x39]"),
    ),
}
GB18030_TRANSLATION = None  # built on first use from GB18030_FIXES


def _fast(body: bytes, name: str) -> str | None:
    if name not in FAST:
        return None
    codec, slow = FAST[name]
    if slow.search(body):
        return None
    try:
        text = body.decode(codec)
    except UnicodeDecodeError:
        return None
    if name == "gb18030":
        text = text.translate(_gb18030_translation())
    return text


@functools.cache
def _gb18030_translation() -> dict[int, int]:
    """The characters Python gives for the pointers the standard maps otherwise."""
    table = {}
    for pointer, code_point in GB18030_FIXES.items():
        lead, rest = divmod(pointer, 190)
        token = bytes([0x81 + lead, rest + (0x40 if rest < 0x3F else 0x41)])
        table[ord(token.decode("gb18030"))] = code_point
    return table


def _error(token: bytes) -> str:
    """U+FFFD for a token with no character; an ASCII second byte is read again, as text."""
    return "\ufffd" + (chr(token[1]) if len(token) == 2 and token[1] < 0x80 else "")


def _python(token: bytes, codec: str) -> str | None:
    try:
        return token.decode(codec)
    except UnicodeDecodeError:
        return None


def _fixed(fixes: dict, pointer: int) -> str | None:
    value = fixes[pointer]
    if value == -1:
        return None
    return "".join(map(chr, value)) if isinstance(value, tuple) else chr(value)


@functools.lru_cache(maxsize=65536)
def _shift_jis(token: bytes) -> str:
    if len(token) == 1:
        byte = token[0]
        if byte == 0x80:
            return "\x80"
        return chr(0xFF61 + byte - 0xA1) if 0xA1 <= byte <= 0xDF else "\ufffd"
    lead, trail = token
    if trail > 0xFC:
        return "\ufffd"
    pointer = (
        (lead - (0x81 if lead < 0xA0 else 0xC1)) * 188 + trail - (0x40 if trail < 0x7F else 0x41)
    )
    if 8836 <= pointer <= 10715:
        return chr(0xE000 - 8836 + pointer)
    return _python(token, "cp932") or _error(token)


@functools.lru_cache(maxsize=65536)
def _euc_kr(token: bytes) -> str:
    if len(token) == 1 or token[1] == 0xFF:
        return "\ufffd"
    return _python(token, "cp949") or _error(token)


@functools.lru_cache(maxsize=65536)
def _big5(token: bytes) -> str:
    if len(token) == 1 or 0x80 <= token[1] <= 0xA0 or token[1] == 0xFF:
        return "\ufffd"
    lead, trail = token
    pointer = (lead - 0x81) * 157 + trail - (0x40 if trail < 0x7F else 0x62)
    text = _fixed(BIG5_FIXES, pointer) if pointer in BIG5_FIXES else _python(token, "big5hkscs")
    return text or _error(token)


@functools.lru_cache(maxsize=65536)
def _euc_jp(token: bytes) -> str:
    if len(token) == 2 and token[0] == 0x8E and 0xA1 <= token[1] <= 0xDF:
        return chr(0xFF61 + token[1] - 0xA1)
    if len(token) == 3 and token[2] >= 0xA1 and token[2] != 0xFF:
        pointer = (token[1] - 0xA1) * 94 + token[2] - 0xA1
        if pointer in JIS0212_FIXES:
            return _fixed(JIS0212_FIXES, pointer) or "\ufffd"
        return _python(token, "euc_jp") or "\ufffd"
    if len(token) == 2 and token[0] >= 0xA1 and token[1] >= 0xA1 and token[1] != 0xFF:
        # A jis0208 pointer, decoded through the Shift_JIS bytes of the same pointer.
        lead, trail = divmod((token[0] - 0xA1) * 94 + token[1] - 0xA1, 188)
        sjis = bytes(
            [lead + (0x81 if lead < 0x1F else 0xC1), trail + (0x40 if trail < 0x3F else 0x41)]
        )
        return _python(sjis, "cp932") or "\ufffd"
    return "\ufffd"


@functools.lru_cache(maxsize=65536)
def _gb18030(token: bytes) -> str:
    if len(token) == 1:
        return "\u20ac" if token[0] == 0x80 else "\ufffd"
    if len(token) == 3 or len(token) == 2 and 0x30 <= token[1] <= 0x39:
        return "\ufffd"  # a four-byte sequence that the input ends inside
    if len(token) == 4:
        first, second, third, fourth = token
        pointer = (
            (first - 0x81) * 12600 + (second - 0x30) * 1260 + (third - 0x81) * 10 + fourth - 0x30
        )
        if pointer in GB18030_FOUR_BYTE_FIXES:
            return chr(GB18030_FOUR_BYTE_FIXES[pointer])
        if 39419 < pointer < 189000 or pointer > 1237575:
            return "\ufffd"
        return _python(token, "gb18030") or "\ufffd"
    lead, trail = token
    if trail == 0xFF:
        return "\ufffd"
    pointer = (lead - 0x81) * 190 + trail - (0x40 if trail < 0x7F else 0x41)
    text = _fixed(GB18030_FIXES, pointer) if pointer in GB18030_FIXES else _python(token, "gb18030")
    return text or _error(token)


_TOKEN_DECODERS = {
    "Shift_JIS": _shift_jis,
    "EUC-KR": _euc_kr,
    "Big5": _big5,
    "EUC-JP": _euc_jp,
    "gb18030": _gb18030,
}


def _iso_2022_jp(body: bytes) -> str:
    """The Encoding Standard's ISO-2022-JP decoder."""
    out: list[str] = []
    state = output_state = "ascii"
    lead = 0
    output = False  # the last escape sequence was not followed by any output
    position = 0
    while True:
        byte = body[position] if position < len(body) else None
        position += 1
        if state in ("ascii", "roman", "katakana", "lead"):
            if byte is None:
                break
            if byte == 0x1B:
                state = "escape start"
                continue
            output = False
            if state == "lead" and byte == 0x0A:
                out.append("\n")
            elif state == "lead" and 0x21 <= byte <= 0x7E:
                output, lead, state = False, byte, "trail"
            elif state == "katakana" and 0x21 <= byte <= 0x5F:
                out.append(chr(0xFF61 - 0x21 + byte))
            elif state == "roman" and byte in (0x5C, 0x7E):
                out.append("\u00a5" if byte == 0x5C else "\u203e")
            elif state in ("ascii", "roman") and byte <= 0x7F and byte not in (0x0E, 0x0F):
                out.append(chr(byte))
            else:
                out.append("\ufffd")
        elif state == "trail":
            if byte == 0x1B:
                state = "escape start"
                out.append("\ufffd")
                continue
            state = "lead"
            if byte is not None and 0x21 <= byte <= 0x7E:
                pointer = (lead - 0x21) * 94 + byte - 0x21
                found = None
                if pointer < 94 * 94:
                    row, cell = divmod(pointer, 188)
                    sjis = bytes(
                        [
                            row + (0x81 if row < 0x1F else 0xC1),
                            cell + (0x40 if cell < 0x3F else 0x41),
                        ]
                    )
                    found = _python(sjis, "cp932")
                out.append(found or "\ufffd")
            else:
                if byte is None:
                    position -= 1  # end of input: read it again in the lead byte state
                out.append("\ufffd")
        elif state == "escape start":
            if byte in (0x24, 0x28):
                lead, state = byte, "escape"
                continue
            position -= 1  # read the byte again
            output, state = False, output_state
            out.append("\ufffd")
        else:  # escape
            first, lead = lead, 0
            chosen = None
            if first == 0x28 and byte == 0x42:
                chosen = "ascii"
            elif first == 0x28 and byte == 0x4A:
                chosen = "roman"
            elif first == 0x28 and byte == 0x49:
                chosen = "katakana"
            elif first == 0x24 and byte in (0x40, 0x42):
                chosen = "lead"
            if chosen is not None:
                state = output_state = chosen
                if output:
                    out.append("\ufffd")
                output = True
                continue
            position -= 2 if byte is not None else 1  # read both bytes again
            output, state = False, output_state
            out.append("\ufffd")
    return "".join(out)


def prescan(head: bytes) -> str | None:
    """The encoding a page's first bytes declare, found as the HTML standard's
    prescan finds it: a <meta charset> or <meta http-equiv content> outside
    comments, or an XML declaration; None when there is none."""
    if head.startswith(b"<\x00?\x00x\x00"):
        return "UTF-16LE"
    if head.startswith(b"\x00<\x00?\x00x"):
        return "UTF-16BE"
    position, size = 0, len(head)
    while position < size:
        if head.startswith(b"<!--", position):
            end = head.find(b"-->", position + 2)
            if end < 0:
                break
            position = end + 3
            continue
        if META.match(head, position):
            found, position = _meta(head, position + 5)
            if found is _UNFINISHED:
                break
            if found is not None:
                return found
            continue
        if TAG_START.match(head, position):
            position = _skip_tag(head, position)
            if position < 0:
                break
            continue
        if head.startswith((b"<!", b"</", b"<?"), position):
            end = head.find(b">", position + 1)
            if end < 0:
                break
            position = end + 1
            continue
        position += 1
    return _xml_declaration(head)


_UNFINISHED = object()


def _meta(head: bytes, position: int):
    """Read the attributes of a <meta> tag; return the encoding it declares (or
    None, or _UNFINISHED when the bytes end first) and the position after it."""
    names: set[str] = set()
    got_pragma, need_pragma, charset = False, None, None
    while True:
        attribute = _attribute(head, position)
        if attribute is None:
            return _UNFINISHED, position
        name, value, position = attribute
        if name is None:
            break
        if name in names:
            continue
        names.add(name)
        if name == "http-equiv" and value == "content-type":
            got_pragma = True
        elif name == "content":
            declared = _content_charset(value)
            if declared is not None and charset is None:
                charset, need_pragma = declared, True
        elif name == "charset":
            charset, need_pragma = encoding_for(value) or False, False
    position += 1
    if need_pragma is None or (need_pragma and not got_pragma) or not charset:
        return None, position
    if charset in ("UTF-16BE", "UTF-16LE"):
        charset = "UTF-8"
    if charset == "x-user-defined":
        charset = "windows-1252"
    return charset, position


def _skip_tag(head: bytes, position: int) -> int:
    """Skip a tag other than <meta>: up to its name's end, then its attributes."""
    while position < len(head) and head[position] not in b"\t\n\f\r >":
        position += 1
    while True:
        attribute = _attribute(head, position)
        if attribute is None:
            return -1
        name, _, position = attribute
        if name is None:
            return position + 1


def _attribute(head: bytes, position: int):
    """The prescan's "get an attribute": (name, value, position after it), with
    name None at the tag's end ">", or None when the bytes end first."""
    size = len(head)
    while position < size and head[position] in b"\t\n\f\r /":
        position += 1
    if position >= size:
        return None
    if head[position] == 0x3E:
        return None, "", position
    name = bytearray()
    while True:
        if position >= size:
            return None
        byte = head[position]
        if byte == 0x3D and name:
            position += 1
            break
        if byte in b"\t\n\f\r ":
            while position < size and head[position] in b"\t\n\f\r ":
                position += 1
            if position >= size:
                return None
            if head[position] != 0x3D:
                return name.decode("latin-1"), "", position
            position += 1
            break
        if byte in b"/>":
            return name.decode("latin-1"), "", position
        name.append(byte + 0x20 if 0x41 <= byte <= 0x5A else byte)
        position += 1
    while position < size and head[position] in b"\t\n\f\r ":
        position += 1
    if position >= size:
        return None
    value = bytearray()
    quote = head[position]
    if quote in b"\"'":
        end = head.find(bytes([quote]), position + 1)
        if end < 0:
            return None
        value = head[position + 1 : end].lower()
        return name.decode("latin-1"), value.decode("latin-1"), end + 1
    if quote == 0x3E:
        return name.decode("latin-1"), "", position
    while position < size and head[position] not in b"\t\n\f\r >":
        byte = head[position]
        value.append(byte + 0x20 if 0x41 <= byte <= 0x5A else byte)
        position += 1
    if position >= size:
        return None
    return name.decode("latin-1"), value.decode("latin-1"), position


def _content_charset(value: str) -> str | None:
    """The HTML standard's algorithm for extracting a character encoding from a meta element."""
    position = 0
    while (found := CHARSET_WORD.search(value, position)) is not None:
        position = found.end()
        while position < len(value) and value[position] in ASCII_WHITESPACE:
            position += 1
        if value[position : position + 1] != "=":
            continue
        position += 1
        while position < len(value) and value[position] in ASCII_WHITESPACE:
            position += 1
        if position >= len(value):
            return None
        quote = value[position]
        if quote in "\"'":
            end = value.find(quote, position + 1)
            return encoding_for(value[position + 1 : end]) if end >= 0 else None
        end = position
        while end < len(value) and value[end] not in ASCII_WHITESPACE + ";":
            end += 1
        return encoding_for(value[position:end])
    return None


def _xml_declaration(head: bytes) -> str | None:
    """The HTML standard's "get an XML encoding"."""
    if not head.startswith(b"<?xml"):
        return None
    end = head.find(b">")
    if end < 0:
        return None
    position = head.find(b"encoding", 0, end)
    if position < 0:
        return None
    position += 8
    while position < len(head) and head[position] <= 0x20:
        position += 1
    if head[position : position + 1] != b"=":
        return None
    position += 1
    while position < len(head) and head[position] <= 0x20:
        position += 1
    if head[position : position + 1] not in (b'"', b"'"):
        return None
    close = head.find(head[position : position + 1], position + 1)
    if close < 0:
        return None
    label = head[position + 1 : close]
    if any(byte <= 0x20 for byte in label):
        return None
    found = encoding_for(label)
    return "UTF-8" if found in ("UTF-16BE", "UTF-16LE") else found
