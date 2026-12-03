"""Web addresses resolved as the URL Standard says, the same on every Python release.

A link in a page and a redirect's Location name an address relative to the
page. urllib.parse.urljoin resolves some of these differently from one Python
release to another: from 3.14 it keeps an empty query ("a?") or fragment and
reads a lone ";" as a path, where 3.12 and 3.13 drop the "?" and "#" and give
the page's own address for ";". In other forms it differs from browsers on every
release: it keeps backslashes, "%2e%2e" and spaces as written, joins "a//b" into
"a/b", and reads "https:host" and "///host" as paths. So Gear Fifth resolves
references itself, as the URL Standard (https://url.spec.whatwg.org/) does for
http and https, without urllib.parse.

The result keeps the parts of the address as they were written: a host keeps
its case and is not converted to ASCII, a port is kept as written, an absolute
address written without a path gets none, and characters are not
percent-encoded, with these exceptions, as the standard has them: C0 control
characters and spaces at either end are removed, as are tabs and line breaks
anywhere; other control characters, spaces and DEL are percent-encoded;
backslashes are slashes; and "." and ".." path segments are resolved. An
address the standard rejects, such as one whose host is empty or holds a
character a host cannot hold, or whose port is not a number up to 65535,
gives None.
"""

from __future__ import annotations

import functools
import ipaddress
import re
import stringprep
from typing import NamedTuple
from unicodedata import ucd_3_2_0

WEB_SCHEMES = frozenset({"http", "https"})
# The standard's other special schemes, whose hosts it reads as those of http.
OTHER_SPECIAL_SCHEMES = frozenset({"ftp", "ws", "wss", "file"})
WINDOWS_DRIVE = re.compile(r"[a-zA-Z][:|]")
SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")
# Removed from both ends of a reference: C0 control characters and space.
EDGES = "".join(map(chr, range(0x21)))
# Removed anywhere: tab, line feed and carriage return.
BREAKS = str.maketrans("", "", "\t\n\r")
SLASHES = "/\\"
SEPARATOR = re.compile(r"[/\\]")
AUTHORITY_END = re.compile(r"[/\\?#]")
PATH_END = re.compile(r"[?#]")
# Percent-encoded in a path, query or fragment.
ENCODED = re.compile(r"[\x00-\x20\x7f]")
# Percent-encoded in an opaque path, such as that of a mailto: address.
OPAQUE_ENCODED = re.compile(r"[\x00-\x1f\x7f]")
# Percent-encoded in a user name or password (the standard's userinfo set).
USERINFO_ENCODED = re.compile(r"""[\x00-\x20\x7f"#<>?`{}/:;=@\[\\\]^|]""")
# Characters no host may hold once its percent-escapes are decoded.
FORBIDDEN_IN_HOST = re.compile(r"[\x00-\x20#%/:<>?@\[\\\]^|\x7f]")
# The same for the host of an address of another scheme, which may hold "%".
FORBIDDEN_IN_OPAQUE_HOST = re.compile(r"[\x00\t\n\r #/:<>?@\[\\\]^|]")
OPAQUE_AUTHORITY_END = re.compile(r"[/?#]")
IPV6_CHARACTERS = re.compile(r"[0-9A-Fa-f:.]+")
PORT = re.compile(r"[0-9]*")
PERCENT_ESCAPE = re.compile(rb"%([0-9A-Fa-f]{2})")
DIGITS = re.compile(r"[0-9]+")
SINGLE_DOT = frozenset({".", "%2e", "%2E"})
DOUBLE_DOT = frozenset(
    {"..", ".%2e", ".%2E", "%2e.", "%2E.", "%2e%2e", "%2e%2E", "%2E%2e", "%2E%2E"}
)


class _Address(NamedTuple):
    scheme: str
    authority: str  # as written, with the user name and password percent-encoded
    path: tuple[str, ...] | None  # segments; None for an address written without a path
    query: str | None
    fragment: str | None


def clean(reference: str) -> str:
    """The reference without C0 controls and spaces at either end, or tabs and line breaks."""
    return reference.strip(EDGES).translate(BREAKS)


def resolve(base: str | None, reference: str) -> str | None:
    """The address reference names, read against base, or None when it names none.

    base is an http or https address, or None when there is none; then only an
    absolute reference resolves. An address of another scheme, such as mailto:,
    is returned with its scheme for the caller to keep or refuse; a relative
    reference against a base that is not http or https gives None.
    """
    text = clean(reference)
    named = SCHEME.match(text)
    scheme = named.group()[:-1].lower() if named else None
    rest = text[named.end() :] if named else text
    if scheme is not None and scheme not in WEB_SCHEMES:
        return _opaque(scheme, rest)
    page = _base(base) if base is not None else None
    if scheme is not None and (page is None or page.scheme != scheme):
        address = _absolute(scheme, rest)
    elif page is None:
        return None
    else:
        # A relative reference, or one with the base's scheme and no "//", such
        # as "https:page" on an https page, which the standard reads as relative.
        address = _relative(page, rest)
    return None if address is None else _written(address)


@functools.lru_cache(maxsize=16)
def _base(base: str) -> _Address | None:
    """The base address, parsed once for all the links of a page."""
    text = clean(base)
    named = SCHEME.match(text)
    if named is None or named.group()[:-1].lower() not in WEB_SCHEMES:
        return None
    return _absolute(named.group()[:-1].lower(), text[named.end() :])


def _absolute(scheme: str, text: str) -> _Address | None:
    """An http or https address after its "scheme:"; slashes before the host are skipped."""
    start = len(text) - len(text.lstrip(SLASHES))
    found = AUTHORITY_END.search(text, start)
    end = found.start() if found else len(text)
    authority = _authority(text[start:end])
    if authority is None:
        return None
    rest = text[end:]
    if rest[:1] in ("/", "\\"):
        path, rest = _path([], rest[1:])
        return _Address(scheme, authority, path, *_query_and_fragment(rest, None))
    return _Address(scheme, authority, None, *_query_and_fragment(rest, None))


def _relative(page: _Address, text: str) -> _Address | None:
    """A reference without a scheme of its own, read against the page's address."""
    path = page.path if page.path is not None else ("",)  # an http address always has a path
    if text[:1] in ("/", "\\"):
        if text[1:2] in ("/", "\\"):
            return _absolute(page.scheme, text)  # "//host/...": another host, same scheme
        segments, rest = _path([], text[1:])
        return _Address(page.scheme, page.authority, segments, *_query_and_fragment(rest, None))
    if not text or text[0] in "?#":
        return _Address(page.scheme, page.authority, path, *_query_and_fragment(text, page.query))
    segments, rest = _path(list(path[:-1]), text)
    return _Address(page.scheme, page.authority, segments, *_query_and_fragment(rest, None))


def _path(segments: list[str], text: str) -> tuple[tuple[str, ...], str]:
    """Add the path at the start of text to segments; return them and the rest of text."""
    found = PATH_END.search(text)
    end = found.start() if found else len(text)
    parts = SEPARATOR.split(text[:end])
    for index, part in enumerate(parts):
        last = index == len(parts) - 1  # not followed by a slash
        if part in DOUBLE_DOT:
            if segments:
                segments.pop()
            if last:
                segments.append("")
        elif part in SINGLE_DOT:
            if last:
                segments.append("")
        else:
            segments.append(_encoded(part))
    return tuple(segments), text[end:]


def _query_and_fragment(text: str, query: str | None) -> tuple[str | None, str | None]:
    """The query and fragment of text, which is empty or starts with "?" or "#".

    query is kept when text has none: the base's for a reference that is empty
    or only a fragment, None otherwise.
    """
    fragment = None
    hash_at = text.find("#")
    if hash_at >= 0:
        text, fragment = text[:hash_at], _encoded(text[hash_at + 1 :])
    if text.startswith("?"):
        query = _encoded(text[1:])
    return query, fragment


def _authority(authority: str) -> str | None:
    """The authority as written, or None when the standard rejects it."""
    userinfo, at, host_and_port = authority.rpartition("@")
    credentials = ""
    if at:
        user, _, password = userinfo.partition(":")
        if user or password:
            credentials = _encoded(user, USERINFO_ENCODED)
            credentials += ":" + _encoded(password, USERINFO_ENCODED) if password else ""
            credentials += "@"
    if host_and_port.startswith("["):
        close = host_and_port.find("]")
        host, port = host_and_port[: close + 1], host_and_port[close + 1 :]
        if close < 0 or not _ipv6(host[1:-1]):
            return None
    else:
        host, colon, number = host_and_port.partition(":")
        port = colon + number
        if not _domain(host):
            return None
    if port and (port[0] != ":" or not PORT.fullmatch(port, 1) or int(port[1:] or 0) > 65535):
        return None
    return credentials + host + port


def _ipv6(text: str) -> bool:
    if not IPV6_CHARACTERS.fullmatch(text):
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def _domain(host: str) -> bool:
    """Whether host can be a domain or an IPv4 address."""
    raw = host.encode("utf-8", "surrogatepass")
    escaped = PERCENT_ESCAPE.sub(lambda found: bytes.fromhex(found.group(1).decode()), raw)
    try:
        name = escaped.decode("utf-8")
    except UnicodeDecodeError:
        return False  # the escapes, or the host itself, are not UTF-8
    if not name.isascii():
        name = _mapped(name)
    if not name or FORBIDDEN_IN_HOST.search(name):
        return False
    labels = name.split(".")
    if labels[-1] == "" and len(labels) > 1:
        labels.pop()
    if not (DIGITS.fullmatch(labels[-1]) or _ipv4_number(labels[-1]) is not None):
        return True  # a domain
    # A host that ends in a number must be an IPv4 address.
    numbers = [_ipv4_number(label) for label in labels]
    if len(numbers) > 4 or None in numbers:
        return False
    if any(number > 255 for number in numbers[:-1]):
        return False
    return numbers[-1] < 256 ** (5 - len(numbers))


def _mapped(name: str) -> str:
    """A non-ASCII host as the standard maps it before checking, or "" when it
    holds a character no host may hold.

    The standard's mapping uses Unicode's IDNA tables, which Python does not
    have. This one uses the Unicode 3.2 data that every Python release keeps
    unchanged (IDNA 2003's, which the standard's tables extend), so the result
    is the same on every release: characters mapped to nothing, such as the
    soft hyphen, are removed; wide and compatibility forms read as the
    characters they stand for (NFKC), such as "/" for U+FF0F; and a host
    holding a space or control character, a private-use character, a
    noncharacter, U+FFFD or another character IDNA 2003 prohibits is refused.
    A character Unicode 3.2 did not have is kept as it is.
    """
    name = ucd_3_2_0.normalize("NFKC", "".join(c for c in name if not stringprep.in_table_b1(c)))
    for character in name:
        if (
            stringprep.in_table_c12(character)
            or stringprep.in_table_c22(character)
            or stringprep.in_table_c3(character)
            or stringprep.in_table_c4(character)
            or stringprep.in_table_c5(character)
            or stringprep.in_table_c6(character)
            or stringprep.in_table_c7(character)
            or stringprep.in_table_c8(character)
            or stringprep.in_table_c9(character)
        ):
            return ""
    return name


def _ipv4_number(label: str) -> int | None:
    """A part of an IPv4 address in decimal, octal (leading 0) or hexadecimal (0x)."""
    if not label:
        return None
    radix, digits = 10, label
    if label[:2] in ("0x", "0X"):
        radix, digits = 16, label[2:]
    elif len(label) > 1 and label[0] == "0":
        radix, digits = 8, label[1:]
    if not digits:
        return 0
    allowed = "0123456789abcdefABCDEF"[: 22 if radix == 16 else radix]
    if not all(character in allowed for character in digits):
        return None
    return int(digits, radix)


def _opaque(scheme: str, text: str) -> str | None:
    """An address of another scheme, such as mailto:, with what the standard
    encodes there, or None when the standard rejects its host or port."""
    if text.startswith("//"):
        found = OPAQUE_AUTHORITY_END.search(text, 2)
        end = found.start() if found else len(text)
        authority = text[2:end]
        if scheme == "file":
            # A file address may have no host, or a drive letter in its place.
            valid = not authority or WINDOWS_DRIVE.fullmatch(authority) or _file_host(authority)
        elif scheme in OTHER_SPECIAL_SCHEMES:
            valid = _authority(authority) is not None
        else:
            valid = _opaque_authority(authority)
        if not valid:
            return None
    found = PATH_END.search(text)
    end = found.start() if found else len(text)
    path = _encoded(text[:end], OPAQUE_ENCODED)
    if end < len(text) and path.endswith(" "):
        path = path[:-1] + "%20"  # a space before "?" or "#" would be lost
    query, fragment = _query_and_fragment(text[end:], None)
    return _joined(scheme + ":" + path, query, fragment)


def _file_host(host: str) -> bool:
    """Whether the standard accepts host, with no user name or port, in a file: address."""
    if host.startswith("["):
        return host.endswith("]") and _ipv6(host[1:-1])
    return _domain(host)


def _opaque_authority(authority: str) -> bool:
    """Whether the standard accepts the host and port after "//" in such an address."""
    _, at, host_and_port = authority.rpartition("@")
    if host_and_port.startswith("["):
        close = host_and_port.find("]")
        host, port = host_and_port[: close + 1], host_and_port[close + 1 :]
        if close < 0 or not _ipv6(host[1:-1]):
            return False
    else:
        host, colon, number = host_and_port.partition(":")
        port = colon + number
        if FORBIDDEN_IN_OPAQUE_HOST.search(host):
            return False
    if not host and (at or port):
        return False  # a user name or a port needs a host
    return not port or (PORT.fullmatch(port, 1) is not None and int(port[1:] or 0) <= 65535)


def _written(address: _Address) -> str:
    text = f"{address.scheme}://{address.authority}"
    if address.path is not None:
        text += "/" + "/".join(address.path)
    return _joined(text, address.query, address.fragment)


def _joined(text: str, query: str | None, fragment: str | None) -> str:
    if query is not None:
        text += "?" + query
    if fragment is not None:
        text += "#" + fragment
    return text


def _encoded(text: str, characters: re.Pattern = ENCODED) -> str:
    return characters.sub(lambda found: f"%{ord(found.group()):02X}", text)
