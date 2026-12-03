"""Write small PDF files byte by byte, for the tests of PDF reading.

Nothing here uses a PDF library: each file is written from its objects with a
cross-reference table of the real byte offsets, so every case a test checks is
visible in the test. Text uses the standard Helvetica font, whose characters
are Windows-1252 bytes; a page can also use a font with its own character map
(ToUnicode), which is how real files carry ligatures and unusual spaces.

The last part writes oversized files: each is shaped like the files that make a
PDF library loop or use a great deal of memory, and stays under 20 MB.

Every writer is deterministic: the same input gives the same bytes. All text is
made up for the tests.
"""

from __future__ import annotations

import hashlib
import struct
import zlib

FILE_ID = b"gearfifth-test-1"  # the 16-byte file identifier of every file written here
LEADING = 14  # points from one line to the next
HELVETICA = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"


def literal(text: str | bytes) -> bytes:
    """A PDF literal string, (text), with its delimiters escaped; text as Windows-1252."""
    data = text.encode("cp1252") if isinstance(text, str) else text
    data = data.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b"(" + data + b")"


def stream(entries: bytes, data: bytes, *, compress: bool = False) -> bytes:
    """A stream object: its dictionary entries, the length, then the data."""
    if compress:
        data = zlib.compress(data, 9)
        entries += b" /Filter /FlateDecode"
    return b"<< %s /Length %d >>\nstream\n%s\nendstream" % (entries, len(data), data)


class Writer:
    """Objects by number, written in order with a cross-reference table."""

    def __init__(self, version: bytes = b"1.7"):
        self.version = version
        self.objects: dict[int, bytes] = {}
        self.next = 1

    def reserve(self) -> int:
        number = self.next
        self.next += 1
        return number

    def set(self, number: int, body: bytes) -> int:
        self.objects[number] = body
        self.next = max(self.next, number + 1)
        return number

    def add(self, body: bytes) -> int:
        return self.set(self.reserve(), body)

    def body(self) -> tuple[bytes, dict[int, int]]:
        """The header and the objects, with the byte offset of each object."""
        out = bytearray(b"%PDF-" + self.version + b"\n%\xe2\xe3\xcf\xd3\n")
        offsets = {}
        for number in sorted(self.objects):
            offsets[number] = len(out)
            out += b"%d 0 obj\n%s\nendobj\n" % (number, self.objects[number])
        return bytes(out), offsets

    def build(self, root: int, trailer: bytes = b"") -> bytes:
        out, offsets = self.body()
        size = max(offsets, default=0) + 1
        start = len(out)
        return (
            out
            + table(offsets, size)
            + b"trailer\n<< /Size %d /Root %d 0 R /ID [<%s> <%s>] %s >>\n"
            % (size, root, FILE_ID.hex().encode(), FILE_ID.hex().encode(), trailer)
            + b"startxref\n%d\n%%%%EOF\n" % start
        )


def table(offsets: dict[int, int], size: int) -> bytes:
    """A cross-reference table of objects 0 to size - 1."""
    rows = [b"xref\n0 %d\n0000000000 65535 f \n" % size]
    for number in range(1, size):
        if number in offsets:
            rows.append(b"%010d 00000 n \n" % offsets[number])
        else:
            rows.append(b"0000000000 65535 f \n")
    return b"".join(rows)


# --- Pages of text ------------------------------------------------------------------------


def wrap(text: str, width: int) -> list[str]:
    """Lines of at most width characters, broken at spaces."""
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}" if line else word
    if line:
        lines.append(line)
    return lines


def show(x: float, y: float, text: str | bytes, font: bytes = b"/F1", size: int = 11) -> bytes:
    """Content-stream operators that show one line of text at (x, y)."""
    return b"BT %s %d Tf 1 0 0 1 %g %g Tm %s Tj ET\n" % (font, size, x, y, literal(text))


def column(paragraphs: list[str], x: float = 72, top: float = 720, width: int = 80) -> bytes:
    """A column of paragraphs wrapped at width characters, from top down."""
    out = bytearray()
    y = top
    for paragraph in paragraphs:
        for line in wrap(paragraph, width):
            out += show(x, y, line)
            y -= LEADING
        y -= LEADING  # a blank line between paragraphs
    return bytes(out)


def lines(rows: list[str], x: float = 72, top: float = 720) -> bytes:
    """Lines exactly as given, one under the other."""
    return b"".join(show(x, top - LEADING * row, text) for row, text in enumerate(rows))


def mapped_font(writer: Writer, codes: dict[int, str]) -> int:
    """Helvetica with a ToUnicode map: each code in codes stands for its text, the
    others for their Windows-1252 character. Real files carry ligatures this way."""
    pairs = []
    for code in range(32, 256):
        if code not in codes:
            try:
                pairs.append((code, bytes([code]).decode("cp1252")))
            except UnicodeDecodeError:
                pass
    pairs += sorted(codes.items())
    parts = [
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap",
        b"/CMapName /Test-UCS def /CMapType 2 def",
        b"1 begincodespacerange <00> <FF> endcodespacerange",
    ]
    for start in range(0, len(pairs), 100):
        chunk = pairs[start : start + 100]
        parts.append(b"%d beginbfchar" % len(chunk))
        for code, text in chunk:
            parts.append(b"<%02X> <%s>" % (code, text.encode("utf-16-be").hex().upper().encode()))
        parts.append(b"endbfchar")
    parts.append(b"endcmap CMapName currentdict /CMap defineresource pop end end")
    cmap = writer.add(stream(b"", b"\n".join(parts)))
    widths = b" ".join([b"556"] * 256)
    return writer.add(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /FirstChar 0 /LastChar 255 "
        b"/Widths [%s] /ToUnicode %d 0 R >>" % (widths, cmap)
    )


IMAGE = stream(
    b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
    b"/BitsPerComponent 8",
    b"\x80",
)
DRAW_IMAGE = b"q 400 0 0 600 100 100 cm /Im1 Do Q\n"  # the whole page, as a scan draws it


def document(
    pages: list[bytes],
    *,
    outline: list | None = None,
    labels: bytes | None = None,
    title: str | None = None,
    fonts: dict[bytes, int] | None = None,
    image: bool = False,
    compress: bool = False,
    catalog: bytes = b"",
    page: bytes = b"",
    writer: Writer | None = None,
) -> bytes:
    """A PDF of pages, each given as its content-stream operators.

    outline: [(title, page index, top y, [entries under it...]), ...];
    labels: the entries of the /PageLabels number tree, e.g. b"0 << /S /r >> 2 << /S /D >>";
    image: every page has the image /Im1 among its resources (DRAW_IMAGE draws it);
    catalog, page: more entries for the catalog and for every page dictionary.
    """
    writer = writer or Writer()
    root = writer.reserve()
    tree = writer.reserve()
    fonts_entry = b"/F1 %d 0 R" % writer.add(HELVETICA)
    for name, number in (fonts or {}).items():
        fonts_entry += b" %s %d 0 R" % (name, number)
    resources = b"/Font << %s >>" % fonts_entry
    if image:
        resources += b" /XObject << /Im1 %d 0 R >>" % writer.add(IMAGE)
    kids = []
    for operators in pages:
        content = writer.add(stream(b"", operators, compress=compress))
        kids.append(
            writer.add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources << %s >> "
                b"/Contents %d 0 R %s >>" % (tree, resources, content, page)
            )
        )
    references = b" ".join(b"%d 0 R" % kid for kid in kids)
    writer.set(tree, b"<< /Type /Pages /Kids [%s] /Count %d >>" % (references, len(kids)))
    entries = b"/Type /Catalog /Pages %d 0 R" % tree
    if outline:
        entries += b" /Outlines %d 0 R" % _outline(writer, outline, kids)
    if labels is not None:
        entries += b" /PageLabels << /Nums [%s] >>" % labels
    writer.set(root, b"<< %s %s >>" % (entries, catalog))
    trailer = b""
    if title is not None:
        trailer = b"/Info %d 0 R" % writer.add(b"<< /Title %s >>" % literal(title))
    return writer.build(root, trailer)


def _outline(writer: Writer, items: list, kids: list[int]) -> int:
    root = writer.reserve()

    def level(entries: list, parent: int) -> tuple[int, int, int]:
        numbers = [writer.reserve() for _ in entries]
        count = len(entries)
        for position, (title, page, top, children) in enumerate(entries):
            body = b"/Title %s /Parent %d 0 R /Dest [%d 0 R /XYZ 0 %d 0]" % (
                literal(title),
                parent,
                kids[page],
                top,
            )
            if position:
                body += b" /Prev %d 0 R" % numbers[position - 1]
            if position + 1 < len(numbers):
                body += b" /Next %d 0 R" % numbers[position + 1]
            if children:
                first, last, inner = level(children, numbers[position])
                body += b" /First %d 0 R /Last %d 0 R /Count %d" % (first, last, inner)
                count += inner
            writer.set(numbers[position], b"<< %s >>" % body)
        return numbers[0], numbers[-1], count

    first, last, count = level(items, root)
    writer.set(
        root, b"<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count %d >>" % (first, last, count)
    )
    return root


def text_document(pages: list[list[str]], **options) -> bytes:
    """One column of wrapped paragraphs per page, from the top of the page."""
    return document([column(paragraphs) for paragraphs in pages], **options)


def two_columns(left: list[str], right: list[str]) -> bytes:
    """A page of two columns, drawn as most producers draw them: the left one first."""
    return column(left, x=72, width=40) + column(right, x=320, width=40)


# --- The standard security handler, for password tests ---------------------------------------

PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")


def rc4(key: bytes, data: bytes) -> bytes:
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) % 256
        state[i], state[j] = state[j], state[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + state[i]) % 256
        state[i], state[j] = state[j], state[i]
        out.append(byte ^ state[(state[i] + state[j]) % 256])
    return bytes(out)


def _padded(password: bytes) -> bytes:
    return (password + PAD)[:32]


def encrypted_document(rows: list[str], *, user: bytes, owner: bytes, aes: bool = False) -> bytes:
    """One page of text, encrypted with the standard handler (revision 3, 128-bit RC4).

    user is the password that opens the file; b"" opens it without one, as in a
    file that only restricts printing or copying. aes=True declares AES-128
    (V4, AESV2) instead; its data is then not really encrypted, since the file
    must only be recognised: it cannot be decrypted without a cryptography library.
    """
    length, permissions = 16, -44
    key = hashlib.md5(_padded(owner)).digest()
    for _ in range(50):
        key = hashlib.md5(key).digest()
    o_value = rc4(key, _padded(user))
    for round_ in range(1, 20):
        o_value = rc4(bytes(byte ^ round_ for byte in key), o_value)
    seed = _padded(user) + o_value + struct.pack("<i", permissions) + FILE_ID
    file_key = hashlib.md5(seed).digest()
    for _ in range(50):
        file_key = hashlib.md5(file_key[:length]).digest()
    file_key = file_key[:length]
    u_value = rc4(file_key, hashlib.md5(PAD + FILE_ID).digest())
    for round_ in range(1, 20):
        u_value = rc4(bytes(byte ^ round_ for byte in file_key), u_value)
    u_value += bytes(16)

    operators = lines(rows)
    if aes:
        data = bytes(16) + operators  # an initial vector, then data that is never decrypted
    else:
        object_key = hashlib.md5(file_key + struct.pack("<I", 4)[:3] + b"\0\0").digest()
        data = rc4(object_key[: min(length + 5, 16)], operators)
    writer = Writer()
    writer.set(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    writer.set(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    writer.set(
        3,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
    )
    writer.set(4, b"<< /Length %d >>\nstream\n%s\nendstream" % (len(data), data))
    writer.set(5, HELVETICA)
    if aes:
        handler = (
            b"/Filter /Standard /V 4 /R 4 /Length 128 /StmF /StdCF /StrF /StdCF "
            b"/CF << /StdCF << /CFM /AESV2 /Length 16 /AuthEvent /DocOpen >> >>"
        )
    else:
        handler = b"/Filter /Standard /V 2 /R 3 /Length 128"
    writer.set(
        6,
        b"<< %s /O <%s> /U <%s> /P %d >>"
        % (handler, o_value.hex().encode(), u_value.hex().encode(), permissions),
    )
    return writer.build(1, b"/Encrypt 6 0 R")


# --- What a PDF may refer to, which is never fetched, run or read ------------------------------


def outside_references(url: str) -> bytes:
    """A page of text whose file refers to url in every way a PDF can, and carries an
    attachment, a form, a comment and scripts, each with a word of its own:
    ATTACHMENTWORD, FORMWORD, COMMENTWORD and SCRIPTWORD never appear in its text."""
    link = literal(url)
    writer = Writer()
    script = writer.add(
        b"<< /S /JavaScript /JS (app.alert\\('SCRIPTWORD'\\); this.submitForm\\(%s\\);) >>"
        % link[1:-1]
    )
    attachment = writer.add(
        stream(b"/Type /EmbeddedFile", b"ATTACHMENTWORD: an attached file is never read")
    )
    spec = writer.add(
        b"<< /Type /Filespec /F (notes.txt) /EF << /F %d 0 R >> /UF (notes.txt) >>" % attachment
    )
    remote = b"<< /FS /URL /F %s >>" % link
    annotations = [
        b"<< /Type /Annot /Subtype /Link /Rect [72 700 300 720] /A << /S /URI /URI %s >> >>" % link,
        b"<< /Type /Annot /Subtype /Link /Rect [72 680 300 700] "
        b"/A << /S /Launch /F %s >> >>" % remote,
        b"<< /Type /Annot /Subtype /Link /Rect [72 660 300 680] "
        b"/A << /S /GoToR /F %s /D [0 /Fit] >> >>" % remote,
        b"<< /Type /Annot /Subtype /Text /Rect [72 640 90 660] /Contents (COMMENTWORD) >>",
        b"<< /Type /Annot /Subtype /FileAttachment /Rect [72 620 90 640] /FS %d 0 R >>" % spec,
    ]
    field = writer.add(
        b"<< /FT /Tx /T (name) /V (FORMWORD) /Type /Annot /Subtype /Widget "
        b"/Rect [72 600 300 620] /A << /S /SubmitForm /F %s >> >>" % remote
    )
    references = [writer.add(annotation) for annotation in annotations] + [field]
    # A stream whose data is kept at the address: it is read as the (empty) data here.
    external = writer.add(
        b"<< /Length 0 /F %s /FFilter /FlateDecode >>\nstream\n\nendstream" % remote
    )
    catalog = (
        b"/OpenAction %d 0 R /AA << /WC %d 0 R >> "
        b"/Names << /JavaScript << /Names [(start) %d 0 R] >> "
        b"/EmbeddedFiles << /Names [(notes.txt) %d 0 R] >> >> "
        b"/AcroForm << /Fields [%d 0 R] /XFA %s >> /URI << /Base %s >>"
        % (script, script, script, spec, field, link, link)
    )
    page = b"/Annots [%s] /AA << /O %d 0 R >> /Thumb %d 0 R" % (
        b" ".join(b"%d 0 R" % number for number in references),
        script,
        external,
    )
    text = lines(["The visible text of the page.", "Nothing else in this file is read."])
    return document([text], catalog=catalog, page=page, writer=writer)


# --- Oversized files -------------------------------------------------------------------------


def zeros(megabytes: int) -> bytes:
    """A zlib stream that inflates to megabytes MiB of zero bytes, in about 1 KB per MiB.

    After a full flush, each MiB of zeros compresses to the same bytes, so the
    stream is written without compressing gigabytes.
    """
    mebibyte = bytes(1 << 20)
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    first = packer.compress(mebibyte) + packer.flush(zlib.Z_FULL_FLUSH)
    repeat = packer.compress(mebibyte) + packer.flush(zlib.Z_FULL_FLUSH)
    end = packer.flush()
    adler = (((megabytes << 20) % 65521) << 16) | 1  # Adler-32 of zero bytes
    return b"\x78\xda" + first + repeat * (megabytes - 1) + end + struct.pack(">I", adler)


def flate(data: bytes) -> bytes:
    """A stream object whose data is already compressed."""
    return b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (len(data), data)


def one_page(entries: bytes = b"", content: bytes | None = None) -> bytes:
    """One page of text with more page-dictionary entries, or another content stream."""
    writer = Writer()
    _one_page(writer, entries, content)
    return writer.build(1)


def _one_page(writer: Writer, entries: bytes = b"", content: bytes | None = None) -> None:
    writer.set(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    writer.set(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    writer.set(
        3,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R %s >>" % entries,
    )
    writer.set(4, content if content is not None else stream(b"", show(72, 720, "A page.")))
    writer.set(5, HELVETICA)


def _pages(writer: Writer, contents: list[int]) -> bytes:
    """A catalog and a page tree of one page for each content-stream object."""
    root, tree, font = writer.reserve(), writer.reserve(), writer.add(HELVETICA)
    kids = [
        writer.add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>" % (tree, font, content)
        )
        for content in contents
    ]
    references = b" ".join(b"%d 0 R" % kid for kid in kids)
    writer.set(tree, b"<< /Type /Pages /Kids [%s] /Count %d >>" % (references, len(kids)))
    writer.set(root, b"<< /Type /Catalog /Pages %d 0 R >>" % tree)
    return writer.build(root)


def inflating_stream(gigabytes: int = 4) -> bytes:
    """A page whose content stream inflates to gigabytes of zero bytes (4 MB on disk)."""
    return one_page(content=flate(zeros(gigabytes * 1024)))


def inflating_pages(pages: int = 40, megabytes: int = 60) -> bytes:
    """Pages that each have their own stream inflating to megabytes MiB: each under the
    size pypdf accepts for one stream, gigabytes together (2.5 MB on disk)."""
    writer = Writer()
    data = flate(zeros(megabytes))
    return _pages(writer, [writer.add(data) for _ in range(pages)])


def nested_arrays(depth: int = 500_000) -> bytes:
    """A page dictionary with an array nested depth levels deep: [[[[...]]]]."""
    return one_page(b"/Nested " + b"[" * depth + b"]" * depth)


def nested_dictionaries(depth: int = 300_000) -> bytes:
    """A page dictionary with dictionaries nested depth levels deep."""
    return one_page(b"/Nested " + b"<< /A " * depth + b">> " * depth)


def circular_xref() -> bytes:
    """Two cross-reference sections whose /Prev entries point at each other."""
    writer = Writer()
    _one_page(writer)
    body, offsets = writer.body()
    rows = table(offsets, 6)
    first = len(body)
    trailer = b"trailer\n<< /Size 6 /Root 1 0 R /Prev %010d >>\n"
    second = first + len(rows) + len(trailer % 0)
    return (
        body
        + rows
        + trailer % second
        + rows
        + trailer % first
        + b"startxref\n%d\n%%%%EOF\n" % first
    )


def circular_pages() -> bytes:
    """A page tree whose nodes list themselves and each other among their kids, and a
    content stream that is a reference to a reference to itself."""
    writer = Writer()
    writer.set(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    writer.set(2, b"<< /Type /Pages /Kids [2 0 R 3 0 R 6 0 R] /Count 3 >>")
    writer.set(
        3,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
    )
    writer.set(4, b"7 0 R")
    writer.set(5, HELVETICA)
    writer.set(6, b"<< /Type /Pages /Parent 2 0 R /Kids [6 0 R 2 0 R] /Count 2 >>")
    writer.set(7, b"4 0 R")
    return writer.build(1)


def million_kids(count: int = 1_000_000) -> bytes:
    """A page tree whose one node lists the same page count times (6 MB on disk)."""
    writer = Writer()
    _one_page(writer)
    writer.set(2, b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b"3 0 R " * count, count))
    return writer.build(1)


def million_pages(width: int = 1000) -> bytes:
    """A page tree of width nodes that each list the same page width times: a million
    page entries by default (6 MB on disk)."""
    writer = Writer()
    _one_page(writer)
    kids = b"3 0 R " * width
    nodes = [
        writer.add(b"<< /Type /Pages /Parent 2 0 R /Kids [%s] /Count %d >>" % (kids, width))
        for _ in range(width)
    ]
    references = b" ".join(b"%d 0 R" % node for node in nodes)
    writer.set(2, b"<< /Type /Pages /Kids [%s] /Count %d >>" % (references, width * width))
    return writer.build(1)


def enormous_content(megabytes: int = 60) -> bytes:
    """A page whose compressed content stream holds megabytes MiB of text operators."""
    unit = b"BT /F1 9 Tf 72 720 Td (word) Tj ET\n"
    return one_page(content=flate(zlib.compress(unit * ((megabytes << 20) // len(unit)), 9)))


def enormous_plain_content(megabytes: int = 19) -> bytes:
    """A page whose uncompressed content stream is megabytes MiB of drawing and text."""
    unit = b"0 0 m 1 1 l S BT (w) Tj ET\n"
    return one_page(content=stream(b"", unit * ((megabytes << 20) // len(unit))))


def slow_pages(pages: int = 40, operators: int = 600_000) -> bytes:
    """Pages that all draw one long content stream: each page stays within every limit
    pypdf has and takes it seconds; together they take minutes (6 KB on disk)."""
    writer = Writer()
    content = writer.add(stream(b"", b"0 0 m " * operators + show(72, 720, "Slow"), compress=True))
    return _pages(writer, [content] * pages)


def whitespace_content(megabytes: int = 60) -> bytes:
    """A content stream of megabytes MiB of spaces, then one line of text."""
    data = b" " * (megabytes << 20) + show(72, 720, "After the spaces.")
    return one_page(content=stream(b"", data, compress=True))


def whitespace_tail(megabytes: int = 19) -> bytes:
    """A valid file followed by megabytes MiB of line ends, so its end marker is far away."""
    return one_page() + b"\n" * (megabytes << 20)


def whitespace_object(megabytes: int = 19) -> bytes:
    """A page dictionary with an array of megabytes MiB of spaces."""
    return one_page(b"/Spaces [" + b" " * (megabytes << 20) + b"1]")


# name: (writer, what it is shaped to do)
HOSTILE = {
    "inflating-stream": (inflating_stream, "a stream that inflates to 4 GB"),
    "inflating-pages": (inflating_pages, "40 streams of 60 MB each, 2.4 GB together"),
    "nested-arrays": (nested_arrays, "arrays nested 500,000 deep"),
    "nested-dictionaries": (nested_dictionaries, "dictionaries nested 300,000 deep"),
    "circular-xref": (circular_xref, "cross-reference sections that point at each other"),
    "circular-pages": (circular_pages, "a page tree and references that point in circles"),
    "million-kids": (million_kids, "a page tree node with a million entries"),
    "million-pages": (million_pages, "a page tree of a million page entries"),
    "enormous-content": (enormous_content, "a content stream of 60 MB of text operators"),
    "enormous-plain-content": (enormous_plain_content, "an uncompressed 19 MB content stream"),
    "slow-pages": (slow_pages, "40 pages that each take seconds"),
    "whitespace-content": (whitespace_content, "a content stream of 60 MB of spaces"),
    "whitespace-tail": (whitespace_tail, "19 MB of line ends after the end of the file"),
    "whitespace-object": (whitespace_object, "an array of 19 MB of spaces"),
}
