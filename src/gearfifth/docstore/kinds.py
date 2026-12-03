"""Which files docs mode reads, by name, and the limits that bound the work.

A file's kind comes from its extension, or from a few well-known names without
one (README, LICENSE). The reader then confirms the kind from the content: a
Word file that is not a ZIP archive, or a text file with NUL bytes, is left out
with a reason instead of being indexed as garbage.
"""

from __future__ import annotations

# The limits of the design (G1 §3.3). Exceeding one is reported, never silent.
MAX_DOCUMENTS = 20_000  # documents read per folder
MAX_ENTRIES = 200_000  # files and folders looked at per folder, read or not
MAX_DEPTH = 64  # folder depth
MAX_FILE_BYTES = 20 * 1024 * 1024  # per file
MAX_PDF_BYTES = 100 * 1024 * 1024  # per PDF file
MAX_TEXT_BYTES = 16 * 1024 * 1024  # extracted text per file
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # expanded size of one ZIP member
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024  # expanded size of all members read from one file
MAX_MEMBERS = 10_000  # entries in one ZIP archive
READ_SECONDS = 60.0  # per file, in the reader process
READER_MEMORY = 1024 * 1024 * 1024  # bytes the reader process may use
MAX_INDEX_BYTES = 2 * 1024 * 1024 * 1024  # the index file

# Internal kind -> the name a person knows it by.
DISPLAY = {
    "text": "Text",
    "markdown": "Markdown",
    "html": "Web page",
    "csv": "CSV",
    "code": "Code",
    "email": "Email",
    "mbox": "Email",
    "docx": "Word",
    "xlsx": "Excel",
    "pptx": "PowerPoint",
    "odt": "OpenDocument",
    "ods": "OpenDocument",
    "odp": "OpenDocument",
    "epub": "EPUB",
    "pdf": "PDF",
}

EXTENSIONS = {
    **dict.fromkeys((".txt", ".text", ".rst", ".adoc", ".asciidoc", ".org", ".tex"), "text"),
    **dict.fromkeys((".log",), "text"),
    **dict.fromkeys((".md", ".markdown", ".mdown", ".mkd", ".mdx"), "markdown"),
    **dict.fromkeys((".html", ".htm", ".xhtml"), "html"),
    **dict.fromkeys((".csv", ".tsv"), "csv"),
    **dict.fromkeys((".eml",), "email"),
    **dict.fromkeys((".mbox", ".mbx"), "mbox"),
    **dict.fromkeys((".docx", ".docm"), "docx"),
    **dict.fromkeys((".xlsx", ".xlsm"), "xlsx"),
    **dict.fromkeys((".pptx", ".pptm"), "pptx"),
    ".odt": "odt",
    ".ods": "ods",
    ".odp": "odp",
    ".epub": "epub",
    ".pdf": "pdf",
    **dict.fromkeys(
        (
            # Source code and the plain-text data and configuration that sits beside it.
            ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".java", ".kt",
            ".kts", ".scala", ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
            ".hh", ".cs", ".fs", ".swift", ".m", ".mm", ".rb", ".php", ".pl", ".pm",
            ".lua", ".r", ".jl", ".dart", ".ex", ".exs", ".erl", ".hs", ".clj", ".elm",
            ".sh", ".bash", ".zsh", ".fish", ".ps1", ".sql", ".graphql", ".proto",
            ".css", ".scss", ".less", ".vue", ".svelte", ".json", ".jsonl", ".yaml",
            ".yml", ".toml", ".ini", ".cfg", ".conf", ".xml", ".gradle", ".cmake",
            ".mk", ".bat",
        ),
        "code",
    ),
}  # fmt: skip

# Well-known names without an extension, compared case-insensitively.
NAMES = {
    **dict.fromkeys(
        ("readme", "license", "licence", "copying", "notice", "authors", "changelog",
         "contributing", "todo", "install", "news", "history"),
        "text",
    ),
    **dict.fromkeys(("makefile", "dockerfile", "gemfile", "rakefile", "justfile"), "code"),
}  # fmt: skip

# Documents a person expects to be read, which this version cannot read.
NOT_READ = {
    ".doc": "older Word format (.doc); save it as .docx to include it",
    ".xls": "older Excel format (.xls); save it as .xlsx to include it",
    ".ppt": "older PowerPoint format (.ppt); save it as .pptx to include it",
    ".rtf": "RTF is not read; save it as .docx to include it",
}

# Folders of tools and packages, never documents, skipped like hidden folders.
TOOL_FOLDERS = frozenset(
    {"node_modules", "__pycache__", "site-packages", "bower_components", "__MACOSX"}
)


# Files that tools write for themselves, never documents.
GENERATED = frozenset({"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"})


def kind_of(name: str) -> str | None:
    """The internal kind of a file name, or None when docs mode does not read it."""
    lowered = name.lower()
    if lowered in GENERATED:
        return None
    dot = lowered.rfind(".")
    if dot > 0:
        return EXTENSIONS.get(lowered[dot:])
    return NAMES.get(lowered)


def not_read(name: str) -> str | None:
    """Why a document of a known but unread format is left out, else None."""
    lowered = name.lower()
    dot = lowered.rfind(".")
    if dot > 0 and lowered[dot:] == ".pdf":  # read only with the optional pdf extra
        from .pdf import missing

        return missing()
    return NOT_READ.get(lowered[dot:]) if dot > 0 else None


def max_bytes(kind: str | None) -> int:
    """The size limit of one file of this kind: PDFs are often larger for their text."""
    return MAX_PDF_BYTES if kind == "pdf" else MAX_FILE_BYTES


def megabytes(count: int) -> str:
    return f"{count // (1024 * 1024)} MB"
