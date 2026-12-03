"""Turn a question as people type it into a safe SQLite FTS5 query, and prepare text for it.

The index uses FTS5's ``porter unicode61 remove_diacritics 2`` tokenizer: words
are split at spaces and punctuation, compared without case or accents, and
reduced to an English stem (warranty, warranties). The same text preparation
runs on both sides, so what is indexed and what is asked agree:

- Text is NFKC-normalized (full-width letters, ligatures and similar forms
  become their plain letters).
- Chinese, Japanese and Korean are written without spaces between words, which
  the tokenizer would keep as one long token. In indexed text every such
  character becomes a token of its own; in a question, a run of them becomes
  overlapping two-character phrases, so a word of two or more characters
  matches where its characters stand together. Thai, Lao, Khmer and Burmese
  are not segmented: a run of them matches only as a whole.

A question becomes the OR of its words, best matches ranked by BM25 (the index
then drops a word found in half the passages or more, which BM25 gives no weight;
see store.py):

- Quoted text ("...", “...”, «...») is kept as a phrase.
- Common words that carry no topic (the, what, does, ...; a short list for
  English, French, German, Spanish, Italian, Portuguese and Dutch) are dropped,
  unless the question has nothing else; then it is searched as one phrase.
- A word joined by punctuation (e-mail, 3.5, TCP/IP) is searched as a phrase of
  its parts, as the tokenizer splits it in the documents. The short part of an
  apostrophe word is dropped (the manual's, l'eau).
- Every word is quoted, so user text never reaches FTS5 as an operator
  (AND, OR, NOT, NEAR, *, ^, column filters, brackets).
"""

from __future__ import annotations

import re
import unicodedata

MAX_QUERY_CHARACTERS = 2000
MAX_TERMS = 40

# Scripts written without spaces between words, indexed one character at a time.
_CJK = (
    "⺀-⿟々-〇〡-〩〱-〵〸-〼"
    "぀-ゟ゠-ヿ㄀-ㄯ㄰-㆏ㆠ-ㆿㇰ-ㇿ"
    "㐀-䶿一-鿿ꥠ-꥿가-힯ힰ-퟿豈-﫿"
    "ｦ-ﾟ\U00020000-\U0003134f"
)
CJK_CHARACTER = re.compile(f"[{_CJK}]")
CJK_RUN = re.compile(f"([{_CJK}]+)")
# A word: letters and digits, the same characters the tokenizer keeps.
WORD = re.compile(r"[^\W_]+")
QUOTED = re.compile(r'"([^"]*)"|“([^”]*)”|„([^“”]*)[“”]|«([^»]*)»|「([^」]*)」')
APOSTROPHES = re.compile(r"['’ʼ]")

# Words that carry no topic, compared without case or accents. Words that are
# also English content words (German "die", "hat", "war"; French "son";
# Italian "come") are left out of the list on purpose.
STOP_WORDS = frozenset(
    """
    a about above after again against all also am an and any are as at be because been before
    being below between both but by can could did do does doing done down during each either
    else ever every few for from further get gets got had has have having he her here hers
    herself him himself his how however i if in into is it its itself just let me might more
    most much must my myself no nor not now of off on once only or other ought our ours
    ourselves out over own please same shall she should so some such tell than that the their
    theirs them themselves then there these they this those through to too under until up upon
    us very was we were what whatever when where whether which while who whom whose why will
    with within without would yes yet you your yours yourself yourselves
    aren couldn didn doesn don hadn hasn haven isn shouldn wasn weren won wouldn
    au aux avec ce ces cette comment dans des du elle elles est et ils je le les leur lui ma
    mais me mes moi ne nous ou par pas pour pourquoi quel quelle quelles quels qui quoi sa
    sont sur ta te tes toi ton tu une vos votre vous
    auch bin bist das dass dem den der des du ein eine einem einen einer eines er es ich ihr
    ist mit nicht oder sein sich sind und uns von warum was welche welcher welches wer wie wir
    wo zu
    al como con cual cuales cuando de del donde el ella ellos en es esta este esto la las lo
    los mas para pero por porque que se sin son su sus una unas uno unos y
    che chi cosa degli del della delle dei di gli il nel nella perche quale quali quando sono
    uno
    ao aos as da das do dos em na nas no nos onde os ou para pela pelo porque um uma
    dat een het hoe ik is met niet op van voor waar wat welk welke wie zijn
    """.split()
)


def fold(word: str) -> str:
    """A word without case or accents, as the tokenizer compares it."""
    decomposed = unicodedata.normalize("NFKD", word.casefold())
    return "".join(character for character in decomposed if not unicodedata.combining(character))


# Arabic short vowels are separators for SQLite's unicode61 tokenizer. Match
# only these marks; distinguish letters such as alef and alef-with-hamza.
_ARABIC_VOWELS = "\u064b-\u0652\u0670"
_ARABIC_BASE = "\u0621-\u063a\u0641-\u064a"
_ARABIC_WORD = re.compile(f"[{_ARABIC_BASE}][{_ARABIC_BASE}{_ARABIC_VOWELS}]*")
_ARABIC_HARAKAT = re.compile(f"[{_ARABIC_VOWELS}]")
_ARABIC_SHORT_VOWEL = re.compile("[\u064b-\u0650\u0652]")


def arabic_word(text: str) -> tuple[str, str] | None:
    """A single Arabic word whose short vowels can split one FTS token into many."""
    if not isinstance(text, str) or len(text) > 96:
        return None
    word = unicodedata.normalize("NFKC", text.strip())
    if not _ARABIC_WORD.fullmatch(word):
        return None
    bare = _ARABIC_HARAKAT.sub("", word)
    return (word, bare) if 2 <= len(bare) <= 32 else None


def arabic_fragments(bare: str) -> str:
    """A marked word always starts and ends with one of these indexed fragments."""
    beginnings = " OR ".join(_quote([bare[:n]]) for n in range(1, len(bare) + 1))
    endings = " OR ".join(_quote([bare[n:]]) for n in range(len(bare)))
    return f"({beginnings}) AND ({endings})"


def arabic_spelling(bare: str) -> re.Pattern[str]:
    """Keep other letters and marks outside a matched whole word."""
    boundary = r"[\w\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]"
    spelling = "".join(f"{letter}([{_ARABIC_VOWELS}]*)" for letter in bare)
    return re.compile(f"(?<!{boundary}){spelling}(?!{boundary})")


def compatible_vowels(needle: re.Match[str], hit: re.Match[str]) -> bool:
    """Missing vowels are unspecified; two different written short vowels disagree."""
    for wanted, seen in zip(needle.groups(), hit.groups(), strict=True):
        if wanted and seen:
            wanted_vowel = _ARABIC_SHORT_VOWEL.search(wanted)
            seen_vowel = _ARABIC_SHORT_VOWEL.search(seen)
            if wanted_vowel and seen_vowel and wanted_vowel.group() != seen_vowel.group():
                return False
    return True


def search_text(text: str) -> str:
    """Text as it is indexed: NFKC, with each CJK character standing apart."""
    text = unicodedata.normalize("NFKC", text)
    if CJK_CHARACTER.search(text) is None:
        return text
    return CJK_CHARACTER.sub(lambda match: f" {match.group()} ", text)


def _quote(tokens: list[str]) -> str:
    # Tokens hold only letters and digits, so no quote character needs escaping.
    return '"' + " ".join(tokens) + '"'


def _tokens(chunk: str) -> list[str]:
    """The tokens of one space-free chunk, CJK characters one at a time."""
    tokens = []
    for word in WORD.findall(chunk):
        if CJK_CHARACTER.search(word) is None:
            tokens.append(word)
        else:  # CJK runs stay whole here; the caller splits them
            tokens.extend(part for part in CJK_RUN.split(word) if part)
    return tokens


def _chunk_terms(chunk: str) -> list[tuple[list[str], bool]]:
    """(tokens of one search term, whether it may be dropped as a stop word)."""
    terms: list[tuple[list[str], bool]] = []
    # An apostrophe word: keep its long parts as separate words.
    parts = APOSTROPHES.split(chunk)
    if len(parts) > 1:
        # The longer parts: "manual" of "manual's", "eau" of "l'eau", "it" of "it's".
        for shortest in (3, 2, 1):
            kept = [part for part in parts if len("".join(WORD.findall(part))) >= shortest]
            if kept:
                parts = kept
                break
        for part in parts:
            terms.extend(_chunk_terms(part))
        return terms
    tokens = _tokens(chunk)
    plain: list[str] = []
    for token in tokens:
        if CJK_CHARACTER.match(token):
            if plain:
                terms.append((plain, len(plain) == 1))
                plain = []
            if len(token) == 1:
                terms.append(([token], False))
            else:
                terms.extend(([a, b], False) for a, b in zip(token, token[1:]))
        else:
            plain.append(token)
    if plain:
        terms.append((plain, len(plain) == 1))
    return terms


def expression(question: str) -> str | None:
    """The FTS5 query for a question, or None when it holds no searchable word."""
    return join(terms(question))


def join(found: list[list[str]]) -> str | None:
    """The FTS5 query that ORs terms, each a phrase of one or more tokens."""
    return " OR ".join(_quote(tokens) for tokens in found) or None


def terms(question: str) -> list[list[str]]:
    """The search terms of a question: each a list of tokens to find side by side."""
    if not isinstance(question, str):
        return []
    text = unicodedata.normalize("NFKC", question[:MAX_QUERY_CHARACTERS])
    phrases: list[list[str]] = []
    rest = []
    position = 0
    for match in QUOTED.finditer(text):
        rest.append(text[position : match.start()])
        position = match.end()
        quoted = next(group for group in match.groups() if group is not None)
        tokens = [token for chunk in quoted.split() for token in _flat(chunk)]
        if tokens:
            phrases.append(tokens)
    rest.append(text[position:])
    candidates: list[tuple[list[str], bool]] = []
    for chunk in " ".join(rest).replace('"', " ").split():
        candidates.extend(_chunk_terms(chunk))
    words = [tokens for tokens, droppable in candidates if not (droppable and _stop(tokens[0]))]
    if not words and not phrases and candidates:
        # Only common words: search them as they were typed, as one phrase.
        phrases.append([token for tokens, _ in candidates for token in tokens])
    seen: set[str] = set()
    found = []
    for tokens in [*phrases, *words]:
        key = " ".join(fold(token) for token in tokens)
        if key in seen:
            continue
        seen.add(key)
        found.append(tokens)
        if len(found) >= MAX_TERMS:
            break
    return found


def _flat(chunk: str) -> list[str]:
    """The tokens of a chunk inside a quoted phrase, CJK characters one at a time."""
    tokens = []
    for token in _tokens(chunk):
        if CJK_CHARACTER.match(token):
            tokens.extend(token)
        else:
            tokens.append(token)
    return tokens


def _stop(token: str) -> bool:
    return fold(token) in STOP_WORDS
