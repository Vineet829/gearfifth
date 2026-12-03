"""PDF files: the text of each page, read with the optional pypdf library.

PDF reading is the ``pdf`` extra of the package, which adds pypdf (pure Python,
BSD licence). Without it, PDF files are listed as left out with the command that
adds it; the base install needs no library to read any other format.

pypdf is imported only in the reader process (reader.py), never in Gear Fifth's
own process: this module imports it inside its functions, and the indexer only
asks whether it is installed. The reader process gets the file's bytes, cannot
open a file or a socket, and is bounded in time and memory; on top of that, the
library's own limits are set on every read (LIMITS), so a damaged or deliberately
oversized file ends at one of them and is listed as left out with a plain reason.

What is read, and where a passage points:

- The text of each page, in the order the file draws it (pypdf's plain
  extraction). Most producers draw a column at a time, so ordinary one- and
  two-column pages read in order; a table comes out row by row as runs of cell
  text, without its grid; text the producer drew in an unusual order comes out
  in that order.
- Every passage stays on one page and is located by it: ``page 12``. Where the
  document numbers its pages itself (page labels) and the label is not the page
  number, it follows: ``page 3, labelled iii``. A heading from the document's
  outline (its bookmarks) follows a dot: ``page 12 · Warranty › Exclusions``;
  a lone top entry is the document's title and is not repeated in every
  location. A page is cut where an outline heading's text starts on it.
- Words broken at line ends with a hyphen are joined; ligatures (``ﬁ``) become
  letters; unusual spaces become plain spaces; invisible characters go.

Never read: attachments, form fields, comments and other annotations, scripts,
and links; nothing in a file is run or fetched (the program that pypdf could
start for some images is switched off, and images are not decoded at all).
Pages that are only an image give no text; a file whose pages give no text but
show images is "a scanned PDF with no text" (reading those needs OCR, later).
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from . import kinds
from .formats import Budget, Document, Full, Unreadable
from .passages import Block, Unit, heading_path, short_heading

# The command that adds PDF reading: the one-command install with the extra, or,
# in a checkout, the extra added to its .venv.
TOOL_INSTALL = 'uv tool install "gearfifth[pdf] @ git+https://github.com/Vineet829/gearfifth"'
CHECKOUT_INSTALL = "uv sync --extra pdf"

PASSWORD = "password-protected"
AES = "encrypted with AES, which Gear Fifth cannot decrypt"
SCANNED = "a scanned PDF with no text"
DAMAGED = "damaged or not a valid PDF file"
TOO_COMPLEX = "too large or complex to read safely"

MAX_STREAM_BYTES = kinds.MAX_MEMBER_BYTES  # one stream, decoded (pypdf's default is 75 MB)
MAX_HEADINGS = 10_000  # outline entries used for locations
MAX_LABEL = 40  # characters of a page label shown in a location
MAX_TITLE = 200  # characters of the document title

# pypdf's own limits (pypdf.Configuration), set on every read. The decoded size of
# one stream is the expanded size allowed for one member of an Office file.
LIMITS = {
    "jbig2dec_binary": None,  # never start the jbig2dec program
    "maximum_declared_stream_length": MAX_STREAM_BYTES,
    "array_based_stream_maximum_output_length": MAX_STREAM_BYTES,
    "zlib_maximum_output_length": MAX_STREAM_BYTES,
    "lzw_maximum_output_length": MAX_STREAM_BYTES,
    "run_length_maximum_output_length": MAX_STREAM_BYTES,
    "brotli_maximum_output_length": MAX_STREAM_BYTES,
    "jbig2_maximum_output_length": MAX_STREAM_BYTES,
    "image_maximum_buffer_size": MAX_STREAM_BYTES,
    "stream_decoding_work_maximum_length": 2 * MAX_STREAM_BYTES,
    "xmp_maximum_input_length": 1024 * 1024,
}
XREF_ENTRIES = 1_000_000  # objects a cross-reference stream may list (pypdf: 2,000,000)


def installed() -> bool:
    """Whether pypdf can be imported; it is looked for, not imported."""
    try:
        return importlib.util.find_spec("pypdf") is not None
    except (ImportError, ValueError):
        return False


def not_installed() -> str:
    """The reason a PDF is left out when pypdf is missing, with the command that adds it."""
    source = Path(__file__).resolve().parents[2]  # CHECKOUT/src when run from a checkout
    if source.name == "src" and (source.parent / "pyproject.toml").is_file():
        return f"PDF reading is not installed; run {CHECKOUT_INSTALL} in the checkout to add it"
    return f"PDF reading is not installed; run {TOOL_INSTALL} to add it"


def missing() -> str | None:
    """Why PDF files cannot be read, or None when they can."""
    return None if installed() else not_installed()


# --- Text --------------------------------------------------------------------------------

# Characters are written as code points: most of them cannot be seen in the source.
SOFT_HYPHEN = chr(0xAD)
_LIGATURES = {
    chr(0xFB00): "ff",
    chr(0xFB01): "fi",
    chr(0xFB02): "fl",
    chr(0xFB03): "ffi",
    chr(0xFB04): "ffl",
    chr(0xFB05): "st",
    chr(0xFB06): "st",
}
# Tabs, form feeds, the no-break space and the other spaces of Unicode.
_SPACES = [0x09, 0x0B, 0x0C, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000]
# Zero-width space, word joiner, byte-order mark, and control characters.
_INVISIBLE = [0x200B, 0x2060, 0xFEFF, *range(0, 9), *range(14, 32), 127]
TEXT = str.maketrans(
    {
        **_LIGATURES,
        **{chr(code): " " for code in _SPACES},
        **{chr(code): None for code in _INVISIBLE},
        "\r": "\n",
        chr(0x2028): "\n",  # line separator
        chr(0x2029): "\n\n",  # paragraph separator
    }
)
HYPHENS = ("-", chr(0x2010), SOFT_HYPHEN)  # a hyphen, the Unicode hyphen, a soft hyphen


def clean(text: str) -> list[str]:
    """A page's text as paragraphs: lines kept, words broken at line ends joined."""
    text = text.replace("\r\n", "\n").translate(TEXT)
    lines = [" ".join(line.split()) for line in text.split("\n")]
    joined: list[str] = []
    for line in lines:
        previous = joined[-1] if joined else ""
        if (
            line
            and len(previous) > 1
            and previous.endswith(HYPHENS)
            and previous[-2].isalpha()
            and (line[0].islower() or previous.endswith(SOFT_HYPHEN) and line[0].isalpha())
        ):
            joined[-1] = previous[:-1] + line
        else:
            joined.append(line)
    paragraphs, current = [], []
    for line in joined:
        line = line.replace(SOFT_HYPHEN, "")
        if line:
            current.append(line)
        elif current:
            paragraphs.append("\n".join(current))
            current = []
    if current:
        paragraphs.append("\n".join(current))
    return paragraphs


def _single_line(text) -> str:
    return " ".join(str(text or "").translate(TEXT).split())


# --- Reading -----------------------------------------------------------------------------


def read_pdf(data: bytes, name: str) -> Document:
    """The text of a PDF file by page; raises Unreadable with the reason it cannot be read."""
    import io
    import warnings

    try:
        import pypdf
        from pypdf.errors import DependencyError, FileNotDecryptedError, LimitReachedError

        known = set(pypdf.Configuration.__dataclass_fields__)
    except Exception:  # missing, or older than the pdf extra requires
        raise Unreadable(not_installed()) from None
    limits = {key: value for key, value in LIMITS.items() if key in known}
    try:
        with warnings.catch_warnings(), pypdf.apply_configuration(**limits):
            warnings.simplefilter("ignore")
            return _read(pypdf, io.BytesIO(data))
    except Unreadable:
        raise
    except DependencyError:
        raise Unreadable(AES) from None
    except FileNotDecryptedError:
        raise Unreadable(PASSWORD) from None
    except (LimitReachedError, RecursionError):
        raise Unreadable(TOO_COMPLEX) from None
    except MemoryError:
        raise
    except Exception:
        raise Unreadable(DAMAGED) from None


def _read(pypdf, stream) -> Document:
    from pypdf.errors import DependencyError, FileNotDecryptedError, LimitReachedError

    reader = pypdf.PdfReader(stream, strict=False, xref_stream_maximum_entries=XREF_ENTRIES)
    # The empty password opens files that only restrict printing or copying; no
    # other password is ever tried.
    if reader.is_encrypted and not reader.decrypt(""):
        raise Unreadable(PASSWORD)
    count = len(reader.pages)
    labels = _labels(reader, count)
    title, headings = _headings(reader)
    document = Document(title=_metadata_title(reader) or title)
    budget = Budget()
    current: list[str] = []  # the heading path in force, outermost first
    texts = damaged = 0
    images = False
    for index in range(count):
        try:
            page = reader.pages[index]
            text = page.extract_text(extraction_mode="plain")
        except (DependencyError, FileNotDecryptedError, LimitReachedError, RecursionError):
            raise
        except MemoryError:
            raise
        except Exception:  # one damaged page; the others are still read
            damaged += 1
            current = _last_path(headings.get(index), current)
            continue
        paragraphs = clean(text)
        if not paragraphs:
            images = images or _shows_images(page)
            current = _last_path(headings.get(index), current)
            continue
        texts += 1
        place = f"page {index + 1}"
        if labels[index] != str(index + 1):
            place += f", labelled {labels[index]}"
        try:
            for path, part in _sections(paragraphs, headings.get(index, [])):
                if path is not None:
                    current = path
                _unit(document, place, current, title, part, budget)
        except Full:
            document.truncated = True
            break
    if not texts:
        if damaged and damaged == count:
            raise Unreadable(DAMAGED)
        if images:
            raise Unreadable(SCANNED)
    return document


def _unit(document: Document, place: str, path: list[str], title: str, part: list[str], budget):
    """Add one run of paragraphs of a page under the heading path in force."""
    shown = path[1:] if title and path[:1] == [title] else path
    location = f"{place} · {heading_path(shown)}" if shown else place
    unit = Unit(location=location, head=heading_path(path))
    document.units.append(unit)
    try:
        for paragraph in part:
            budget.add(paragraph)  # raises Full at the text limit; what came before is kept
            unit.blocks.append(Block(paragraph))
    finally:
        if not unit.blocks:
            document.units.remove(unit)


def _sections(paragraphs: list[str], headings: list[list[str]]):
    """The page's paragraphs cut where its headings start: (heading path or None, paragraphs).

    A heading is matched by its words at the start of a paragraph or of a line; one
    whose text is not found on the page starts where the previous one did.
    """
    text = "\n\n".join(paragraphs)
    cuts: list[tuple[int, list[str]]] = []
    cursor = 0
    for path in headings:
        found = _find(text, path[-1], cursor)
        if found is not None:
            cursor = found
        cuts.append((cursor, path))
    pieces: list[tuple[list[str] | None, list[str]]] = []
    starts = [0] + [start for start, _ in cuts]
    paths: list[list[str] | None] = [None] + [path for _, path in cuts]
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(text)
        part = [piece for piece in re.split(r"\n\n+", text[start:end]) if piece.strip()]
        pieces.append((paths[position], [piece.strip("\n") for piece in part]))
    return [(path, part) for path, part in pieces if part or path is not None]


def _find(text: str, heading: str, start: int) -> int | None:
    """Where the line with heading's words starts, at or after start, else None.

    A line that starts with the words (after a number such as "2.1" or "IV.") is
    preferred to one that has them elsewhere. Lines come from clean(): no space
    starts a line and no two spaces follow each other, so no pattern can backtrack.
    """
    words = heading.split()[:12]
    if not words:
        return None
    pattern = r"\s+".join(re.escape(word) for word in words)
    numbered = re.compile(r"(?im)^(?:[\d.)]+ |[ivxlc]+[.)] )?" + pattern)
    match = numbered.search(text, start) or re.compile(pattern, re.IGNORECASE).search(text, start)
    if match is None:
        return None
    line = text.rfind("\n", start, match.start()) + 1
    return max(line, start)


def _last_path(headings, current: list[str]) -> list[str]:
    return headings[-1] if headings else current


def _labels(reader, count: int) -> list[str]:
    """The document's own page labels, else the page numbers."""
    numbers = [str(index + 1) for index in range(count)]
    try:
        labels = reader.page_labels
    except Exception:  # a damaged label tree: the page numbers are enough
        return numbers
    if len(labels) != count:
        return numbers
    shown = []
    for number, label in zip(numbers, labels):
        label = _single_line(label)[:MAX_LABEL]
        shown.append(label or number)
    return shown


def _metadata_title(reader) -> str:
    try:
        return _single_line((reader.metadata or {}).get("/Title"))[:MAX_TITLE]
    except Exception:
        return ""


def _headings(reader) -> tuple[str, dict[int, list[list[str]]]]:
    """The outline as (title, page index -> heading paths starting there, in order).

    A lone top entry with entries under it is the document's title. A damaged
    outline, or one past pypdf's limits, gives no headings; the text is still read.
    """
    try:
        outline = reader.outline
    except Exception:
        return "", {}
    entries: list[tuple[int, int, list[str]]] = []  # page, order, path

    def walk(items, path: list[str], depth: int) -> None:
        inner = path  # the path of the entries under the last entry
        for item in items:
            if len(entries) >= MAX_HEADINGS or depth > 100:
                return
            if isinstance(item, list):
                walk(item, inner, depth + 1)
                continue
            heading = short_heading(_single_line(getattr(item, "title", "")))
            inner = [*path, heading] if heading else path
            if not heading:
                continue
            try:
                page = reader.get_destination_page_number(item)
            except Exception:
                page = None
            if page is not None and page >= 0:
                entries.append((page, len(entries), inner))

    try:
        walk(outline, [], 0)
    except Exception:
        return "", {}
    top = [item for item in outline if not isinstance(item, list)]
    title = ""
    if len(top) == 1 and any(isinstance(item, list) for item in outline):
        title = short_heading(_single_line(getattr(top[0], "title", "")))
    pages: dict[int, list[list[str]]] = {}
    for page, _, path in sorted(entries):
        pages.setdefault(page, []).append(path)
    return title, pages


def _shows_images(page, depth: int = 0) -> bool:
    """Whether a page (or a form it draws) shows an image: an image XObject or an inline one."""
    try:
        resources = page.get("/Resources")
        resources = resources.get_object() if resources is not None else {}
        objects = resources.get("/XObject")
        objects = objects.get_object() if objects is not None else {}
        for number, reference in enumerate(objects.values()):
            if number >= 1000:
                break
            target = reference.get_object()
            subtype = target.get("/Subtype")
            if subtype == "/Image":
                return True
            if subtype == "/Form" and depth < 3 and _shows_images(target, depth + 1):
                return True
        if depth == 0:
            contents = page.get_contents()
            return contents is not None and _inline_image(contents.get_data())
    except Exception:
        return False
    return False


INLINE_IMAGE = re.compile(rb"BI\s")  # the operator that starts an image inside a content stream
WHITESPACE = b"\0\t\n\x0c\r "


def _inline_image(data: bytes) -> bool:
    """Whether a content stream has a BI operator; the first 100 candidates are looked at."""
    for count, match in enumerate(INLINE_IMAGE.finditer(data)):
        if count >= 100:
            break
        if match.start() == 0 or data[match.start() - 1] in WHITESPACE:
            return True
    return False


# --- In the reader process -----------------------------------------------------------------


def prepare() -> None:
    """Load pypdf and every module it may load while reading, then read a sample.

    Called in the reader process before it gives up opening files: a module
    imported for the first time during a read would then fail to load. Parts of
    pypdf that need optional libraries (images, font files, cryptography) are
    skipped; reading text never needs them.
    """
    try:
        import pypdf
    except ImportError:
        return
    import importlib
    import logging
    import pkgutil

    # pypdf reports every repair it makes; in the reader nobody reads them.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
    for module in pkgutil.walk_packages(pypdf.__path__, "pypdf.", onerror=lambda name: None):
        try:
            importlib.import_module(module.name)
        except Exception:
            pass
    try:
        read_pdf(sample(), "warm-up.pdf")
    except Exception:  # a reader that cannot read the sample still reads every other format
        pass


def sample() -> bytes:
    """A small PDF with an outline, page labels, a compressed page and an image."""
    import zlib

    text = b"BT /F1 12 Tf 72 720 Td (Warm-up \\(sample\\) text) Tj ET"
    content = zlib.compress(b"q 10 0 0 10 0 0 cm /Im1 Do Q " + text)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /Outlines 6 0 R /PageLabels << /Nums [0 << /S /r >>] >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> /XObject << /Im1 8 0 R >> >> >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (len(content), content),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Outlines /First 7 0 R /Last 7 0 R /Count 1 >>",
        b"<< /Title (Sample) /Parent 6 0 R /Dest [3 0 R /XYZ 0 792 0] >>",
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream",
        b"<< /Title (Sample) >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 9 0 R >>\n" % (len(objects) + 1)
    out += b"startxref\n%d\n%%%%EOF\n" % start
    return bytes(out)
