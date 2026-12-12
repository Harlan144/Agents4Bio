"""Layer 1: Text grounding (OA quote & closed-access sentence hash)."""

from __future__ import annotations

import functools
import hashlib
import re
import unicodedata
from collections.abc import Iterator

from a4b._confusables import CONFUSABLE_TABLE
from a4b.charset import strip_format_chars

MAX_ANCHOR_WORDS = 8
LOCATOR_ANCHOR_WORDS = 5
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
MIN_WHOLE_SENTENCE_WORDS = 4
MIN_CONTAINED_SENTENCE_WORDS = 6
MIN_EXACT_SKELETON_CHARS = 12
MIN_SKELETON_CHARS = 18
MIN_UNBOUNDED_FREE_TEXT_SKELETON_CHARS = 32
_EXTRA_INVISIBLE = re.compile(r"[\u034f\u115f\u1160\u180e\u2800\u3164\uffa0\ufe00-\ufe0f\U000e0100-\U000e01ef]")
_PARAGRAPH_SPLIT_RE = re.compile(r"[\n\r]+")
_PUNCT_SPLIT_RE = re.compile(r"(?<=[!?;:])\s*|(?<=\.)(?!\d)\s+|(?<!\d)[,.](?=\S)|[,.](?!\d)(?=\S)")
_BRACKET_SPLIT_RE = re.compile(r"(?=[(\[{])|(?<=[)\]}])")
_ANY_GLUE_SPLIT_RE = re.compile(r"[^0-9A-Za-z_\u03b1-\u03c9\u0391-\u03a9\s-]+")
_RAW_GLUE_SPLIT_RE = re.compile(r"[^\w\s-]+")
_NON_ANCHOR_GLUE_RE = re.compile(
    r"[^0-9A-Za-z_\u03b1-\u03c9\u0391-\u03a9\s:/()\[\]{}.>,-]+|(?<!\d),|,(?!\d)|(?<=[A-Za-z\u03b1-\u03c9\u0391-\u03a9])\.(?=[(\[{]?\d)"
)
_GLUE_LETTER_EDGE_RE = re.compile(
    r"(?<=[a-z\u03b1-\u03c9])(?=[^0-9a-z\u03b1-\u03c9\s])|(?<=[^a-z\u03b1-\u03c9\s])(?=[a-z\u03b1-\u03c9])"
)
_NON_ASCII_DASH_RE = re.compile(r"(?:[\u058a\u02d7\u2012-\u2015\u2043\u2e3a\u2e3b\u30a0\ufe58]+|--+)")
_LEADING_HYPHEN_TAG_RE = re.compile(r"^[^-\s]+-(?=\S)")
_TRAILING_HYPHEN_TAG_RE = re.compile(r"(?<=\S)-[^-\s]+([.!?]*)$")
_STANDALONE_MINUS_RE = re.compile(r"(?:^|(?<=[\s;/]))[\u2212\u2796]+(?=$|[\s;/])")
_ABBREV_END_RE = re.compile(r"(?i)(?:^|[\s(\[{])(?:figs?|eqs?|refs?|nos?|vol|vs|al|e\.g|i\.e|ca|dr|prof|st|etc)\.$")
_NON_SENTENCE_END_ABBREV_RE = re.compile(
    r"(?i)(?:^|[\s(\[{])(?:figs?|eqs?|refs?|vol|e\.g|i\.e|ca|dr|prof)\.$"
)
_CAPTION_NUM_PREFIX_RE = re.compile(
    r"(?i)^(?:extended\s+data\s+|supplementary\s+)?(?:fig(?:ure)?s?\.?|tables?)\s+\S+\.$"
)
_SKELETON_ASCII_MAP = str.maketrans({"1": "l", "i": "l", "0": "o", "m": "rn", "w": "vv", "d": "cl"})
_KEPT_GREEK_LOWER = frozenset("\u03b1\u03b2\u03b3\u03b4\u03bc\u03c6\u03c8\u03c4\u03bb\u03b6\u03c9")
_CLOSING_SENT_END_CHARS = frozenset(")\"']}\u00bb\u203a\u27e9\u3009\u300b\u300d\u300f\u3011\u3015\u3017\u3019\u301b")
_GLUED_CITATION_TRAILER_RE = re.compile(
    r"(?:\d+(?:[,–-]\d+)*|\[\d+(?:\s*[,–-]\s*\d+)*\]|\(\d+(?:\s*[,–-]\s*\d+)*\)|[\u00b2\u00b3\u00b9\u2070-\u207f*†‡§¶∗⁎]+(?:[,–-][\u00b2\u00b3\u00b9\u2070-\u207f*†‡§¶∗⁎]+)*)+"
)
_OPEN_BRACKET_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CLOSE_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{"}
_NON_ASCII_BRACKET_MAP = str.maketrans({
    "\u00ab": "[", "\u00bb": "]", "\u2039": "[", "\u203a": "]",
    "\u27e8": "[", "\u27e9": "]", "\u3001": ",", "\u3002": ".",
    "\u3008": "[", "\u3009": "]", "\u300a": "[", "\u300b": "]",
    "\u300c": "[", "\u300d": "]", "\u300e": "[", "\u300f": "]",
    "\u3010": "[", "\u3011": "]", "\u3014": "[", "\u3015": "]",
    "\u3016": "[", "\u3017": "]", "\u3018": "[", "\u3019": "]",
    "\u301a": "[", "\u301b": "]",
})
_HOMOGLYPH_TABLE = CONFUSABLE_TABLE


_LINEBREAK_HYPHEN_RE = re.compile(r"[-\u00ad\u2010\u2011][ \t]*[\r\n]+[ \t]*(?=\w)")


def _collapse_linebreak_hyphens(text: str) -> str:
    """Remove word-breaking hyphens across line breaks, including after combining marks (Mn/Me)."""
    def _replace(m: re.Match[str]) -> str:
        i = m.start() - 1
        while i >= 0 and unicodedata.category(text[i]) in ("Mn", "Me"):
            i -= 1
        if i >= 0 and (text[i].isalnum() or text[i] == "_"):
            return ""
        return m.group(0)

    return _LINEBREAK_HYPHEN_RE.sub(_replace, text)
_CANONICAL_PUNCT_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "\u2035": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"', "\u2036": '"',
    "\u00ab": '"', "\u00bb": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-",
    "\u2212": "-", "\ufe58": "-", "\ufe63": "-", "\uff0d": "-",
})


def normalize_text(text: str) -> str:
    """Collapse whitespace and normalize unicode dashes/quotes for grounding."""
    replaced = (
        text.replace("\u00ad", "")
        .replace("\u200b", "")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return re.sub(r"\s+", " ", replaced).strip()


def canonicalize_sentence(text: str) -> str:
    """Canonical PDF-vs-HTML sentence normalization for cross-reader hash matching (KAN-104).

    Applies five deterministic steps in order so the same sentence copied from a PDF
    or HTML article yields an identical canonical string before hashing:
    1. Line-break & soft hyphenation removal: joins word-breaking ``-``/``\\u00ad``/``\\u2010``/``\\u2011``
       across line breaks and removes remaining soft hyphens (``\\u00ad``).
    2. Typographic quotes & dashes: maps curly/prime/guillemet quotes to ASCII ``'``/``"``
       and Unicode hyphens/dashes/minus signs to ASCII ``-``.
    3. Unicode normalization, ligatures, diacritics & confusables: applies ``fold_lookalikes``
       (``NFKD`` compatibility decomposition expanding ligatures such as ``fi``/``fl``/``ff``/``ffi``/``ffl``,
       stripping format/invisible characters and combining diacritical marks ``Mn``/``Me``,
       and folding non-ASCII homoglyphs via ``CONFUSABLE_TABLE`` while keeping scientific Greek
       ``alpha``, ``beta``, ``gamma``, ``delta``, ``mu`` distinct).
    4. Post-NFKD quote/dash cleanup.
    5. Whitespace collapse: collapses all Unicode whitespace runs (including NBSP/tabs/newlines)
       to single ASCII spaces and strips leading/trailing whitespace.
    """
    cleaned = _collapse_linebreak_hyphens(text).replace("\u00ad", "")
    cleaned = cleaned.translate(_CANONICAL_PUNCT_MAP)
    cleaned = fold_lookalikes(cleaned).translate(_CANONICAL_PUNCT_MAP)
    return normalize_text(cleaned)


def sentence_sha256(sentence: str, *, canonical: bool = False) -> str:
    """Return lowercase hex SHA-256 of a sentence (pass ``canonical=True`` for PDF-vs-HTML normalization)."""
    base = canonicalize_sentence(sentence) if canonical else normalize_text(sentence)
    return hashlib.sha256(base.lower().encode("utf-8")).hexdigest()


def canonical_sentence_sha256(sentence: str) -> str:
    """Return lowercase hex SHA-256 under the canonical PDF-vs-HTML normalization rule."""
    return sentence_sha256(sentence, canonical=True)


def canonical_short_anchor(sentence: str, max_words: int = LOCATOR_ANCHOR_WORDS) -> str:
    """First `max_words` whitespace-separated words of a canonically normalized sentence."""
    return " ".join(canonicalize_sentence(sentence).split()[:max_words])


MIN_QUOTE_CHARS = 12


def check_quote_grounding(quote: str, paper_text: str) -> bool:
    visible_quote = _ignoring_format_chars(normalize_text(quote))
    return len(visible_quote) >= MIN_QUOTE_CHARS and visible_quote in _visible_paper_text(paper_text)


def _ignoring_format_chars(norm: str) -> str:
    """A normalised text without its Cf characters, whitespace collapsed again. Only quote matching uses this."""
    return re.sub(r"\s+", " ", strip_format_chars(norm)).strip()


@functools.lru_cache(maxsize=2)
def _visible_paper_text(paper_text: str) -> str:
    return _ignoring_format_chars(normalize_text(paper_text))


def _blocks(text: str) -> Iterator[str]:
    """Lines joined into blocks. A block ends at a blank line. A line that starts with # or [ or holds a tab (a
    heading, a figure or table label, or a table row in converted text) ends the block before it and is a block of
    its own."""
    block: list[str] = []
    for line in text.split("\n"):
        if not line.strip() or line.startswith(("#", "[")) or "\t" in line:
            yield " ".join(block)
            block = []
            if line.strip():
                yield line
        else:
            block.append(line)
    yield " ".join(block)


def split_sentences(paper_text: str, *, canonical: bool = False) -> list[str]:
    """Split paper text into the normalized sentences hashed by closed-access grounding."""
    source = _collapse_linebreak_hyphens(paper_text) if canonical else paper_text
    norm_fn = canonicalize_sentence if canonical else normalize_text
    return [
        sent
        for line in _blocks(source)
        if (norm := norm_fn(line))
        for sent in _SENTENCE_SPLIT_RE.split(norm)
    ]


def sentence_short_anchor(sentence: str) -> str:
    """First LOCATOR_ANCHOR_WORDS whitespace-separated words of a normalized sentence."""
    return " ".join(normalize_text(sentence).split()[:LOCATOR_ANCHOR_WORDS])


def check_closed_access_grounding(
    target_hash: str,
    anchor: str | None,
    local_paper_text: str,
    *,
    canonical: bool = False,
) -> bool:
    """Verify a closed-access sentence hash against a contributor's local text."""
    norm_fn = canonicalize_sentence if canonical else normalize_text
    for sent in split_sentences(local_paper_text, canonical=canonical):
        if sentence_sha256(sent, canonical=canonical) == target_hash:
            if anchor and norm_fn(anchor).lower() not in sent.lower():
                return False
            return True
    return False


def _strip_invisibles(text: str) -> str:
    text = strip_format_chars(text)
    text = _EXTRA_INVISIBLE.sub("", text)
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Mn", "Me"))


def fold_lookalikes(text: str) -> str:
    """Fold NFKD compatibility forms, format/invisible chars, and Latin-lookalike homoglyphs before tokenizing."""
    if not text.isascii():
        text = text.translate(_HOMOGLYPH_TABLE)
        text = _strip_invisibles(unicodedata.normalize("NFKD", text))
        text = text.translate(_HOMOGLYPH_TABLE)
    return text


def _strip_token_punct(tok: str) -> str:
    return "".join(ch for ch in tok if ch.isalnum() or ch == "_")


def _tokens(text: str) -> list[str]:
    if not text.isascii():
        text = _STANDALONE_MINUS_RE.sub(" _sym_ ", text)
    cleaned = normalize_text(fold_lookalikes(text)).lower()
    cleaned = re.sub(r"[;/]", " ", cleaned)
    out: list[str] = []
    for w in cleaned.split():
        if t := _strip_token_punct(w):
            out.append(t)
        elif not w.isascii() and any(ord(ch) >= 128 and unicodedata.category(ch).startswith("S") for ch in w):
            out.append("_sym_")
    return out


def _sentence_tokens(text: str) -> list[str]:
    folded = fold_lookalikes(text.translate(_NON_ASCII_BRACKET_MAP))
    cleaned = normalize_text(folded).lower()
    cleaned = re.sub(r"[;:/()\[\]{}]|(?<!\d)[,.]|[,.](?!\d)", " ", cleaned)
    return [t for w in cleaned.split() if (t := _strip_token_punct(w))]


def _is_skeleton_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("0" <= ch <= "9") or (ch in _KEPT_GREEK_LOWER)


def _skeleton_word(word: str) -> str:
    return word.translate(_SKELETON_ASCII_MAP)


def _smart_pipes(text: str) -> str:
    out: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        if ch != "|":
            out.append(ch)
            continue
        prev_ch = text[i - 1] if i > 0 else " "
        next_ch = text[i + 1] if i + 1 < n else " "
        is_l = (
            ("a" <= prev_ch <= "z" or prev_ch == "|") and ("a" <= next_ch <= "z" or next_ch == "|")
        ) or (
            (prev_ch.isspace() or prev_ch in "([{:,;|") and ("a" <= next_ch <= "z")
        )
        out.append("l" if is_l else " ")
    return "".join(out)


def _record_tag_bounds(raw_word: str, lower_word: str, base_offset: int, tag_bounds: set[int]) -> None:
    m = len(raw_word)
    skel_len = 0
    for k in range(m):
        if k > 0:
            prev_c = raw_word[k - 1]
            next_c = raw_word[k]
            if (
                (prev_c.isdigit() and next_c.isalpha())
                or (prev_c.isalpha() and next_c.isdigit())
                or (prev_c.islower() and next_c.isupper())
                or (k + 1 < m and prev_c.isupper() and next_c.isupper() and raw_word[k + 1].islower())
            ):
                tag_bounds.add(base_offset + skel_len)
        skel_len += 2 if lower_word[k] in ("m", "w", "d") else 1


def _skeleton_parts_and_bounds(text: str, *, pipe_as_l: bool = False) -> tuple[str, set[int], set[int]]:
    """Lowercase alphanumeric skeleton, separator boundaries, and intra-token tag boundaries."""
    folded = fold_lookalikes(text)
    if pipe_as_l:
        folded = folded.replace("|", "l")
    parts: list[str] = []
    bounds: set[int] = {0}
    tag_bounds: set[int] = set()
    raw_cur: list[str] = []
    total = 0

    def flush() -> None:
        nonlocal total
        if not raw_cur:
            return
        raw_word = "".join(raw_cur)
        lower_word = raw_word.lower()
        token = _skeleton_word(lower_word)
        _record_tag_bounds(raw_word, lower_word, total, tag_bounds)
        parts.append(token)
        total += len(token)
        bounds.add(total)
        raw_cur.clear()

    for ch in folded:
        if _is_skeleton_char(ch.lower()):
            raw_cur.append(ch)
        else:
            flush()
    flush()
    return "".join(parts), bounds, tag_bounds


def _skeleton_with_bounds(text: str, *, pipe_as_l: bool = False) -> tuple[str, set[int]]:
    """Lowercase alphanumeric skeleton collapsing ASCII/Unicode homoglyphs and recording separator boundaries."""
    skel, bounds, _ = _skeleton_parts_and_bounds(text, pipe_as_l=pipe_as_l)
    return skel, bounds


def _split_l_profile(skel: str) -> tuple[str, tuple[int, ...]]:
    nol: list[str] = []
    counts: list[int] = [0]
    for ch in skel:
        if ch == "l":
            counts[-1] += 1
        else:
            nol.append(ch)
            counts.append(0)
    return "".join(nol), tuple(counts)


def _parse_piped_skeleton(text: str) -> tuple[str, list[str], list[int], list[int], int]:
    """Single-pass O(n) skeleton representation treating '|' as either 'l' or a word separator."""
    folded = fold_lookalikes(text)
    t_nol: list[str] = []
    gaps: list[list[str]] = [[]]
    raw_cur: list[str] = []
    had_sep = False

    def flush() -> None:
        nonlocal had_sep
        if not raw_cur:
            return
        raw_word = "".join(raw_cur)
        lower_word = raw_word.lower()
        token = _skeleton_word(lower_word)
        tag_offsets: set[int] = set()
        _record_tag_bounds(raw_word, lower_word, 0, tag_offsets)
        for idx, ch in enumerate(token):
            if idx in tag_offsets:
                gaps[-1].append("#")
            if ch == "l":
                gaps[-1].append("l")
            else:
                t_nol.append(ch)
                gaps.append([])
        if len(token) in tag_offsets:
            gaps[-1].append("#")
        raw_cur.clear()
        had_sep = False

    for ch in folded:
        if _is_skeleton_char(ch.lower()):
            raw_cur.append(ch)
        else:
            last_was_digit = bool(raw_cur and raw_cur[-1].isdigit())
            had_any = bool(raw_cur)
            flush()
            if ch == "|":
                if had_sep and (not gaps[-1] or gaps[-1][-1] != " "):
                    gaps[-1].append(" ")
                elif last_was_digit and (not gaps[-1] or gaps[-1][-1] != "#"):
                    gaps[-1].append("#")
                gaps[-1].append("|")
                had_sep = False
            else:
                had_sep = True
                if had_any or (not gaps[-1] or gaps[-1][-1] != " "):
                    gaps[-1].append(" ")
    flush()
    gap_strs = ["".join(g) for g in gaps]
    min_l = [g.count("l") for g in gap_strs]
    max_l = [mn + g.count("|") for mn, g in zip(min_l, gap_strs)]
    return "".join(t_nol), gap_strs, min_l, max_l, len(t_nol) + sum(max_l)


def _gap_has_suffix_bound(gap: str, need_l: int, at_text_start: bool) -> bool:
    a = b = 0
    for i in range(len(gap) - 1, -1, -1):
        ch = gap[i]
        if ch in (" ", "#", "|"):
            if a <= need_l <= a + b:
                return True
            if ch == "|":
                b += 1
        elif ch == "l":
            a += 1
            if a > need_l:
                return False
    return at_text_start and (a <= need_l <= a + b)


def _gap_has_prefix_bound(gap: str, need_l: int, at_text_end: bool) -> bool:
    a = b = 0
    for ch in gap:
        if ch in (" ", "#", "|"):
            if a <= need_l <= a + b:
                return True
            if ch == "|":
                b += 1
        elif ch == "l":
            a += 1
            if a > need_l:
                return False
    return at_text_end and (a <= need_l <= a + b)


def _add_word_runs(runs: set[tuple[str, ...]], words: list[str], n: int) -> None:
    if len(words) < n:
        return
    for seq in (words, [_skeleton_word(t) for t in words]):
        for i in range(len(seq) - n + 1):
            runs.add(tuple(seq[i : i + n]))
        if "_sym_" in seq:
            stripped = [t for t in seq if t != "_sym_"]
            for i in range(len(stripped) - n + 1):
                runs.add(tuple(stripped[i : i + n]))


def word_runs(text: str, n: int, paper: bool = False, *, split_glue: bool = False) -> set[tuple[str, ...]]:
    """Every run of n consecutive words of the text, normalised before comparison. For a paper's text the runs
    stay within one block, and the title and headings (lines that start with #) are left out."""
    blocks = [block for block in _blocks(text) if not block.startswith("#")] if paper else [text]
    runs: set[tuple[str, ...]] = set()
    for block in blocks:
        _add_word_runs(runs, _tokens(block), n)
        if split_glue:
            for variant in (_smart_pipes(block),) if "|" in block else (block,):
                glue_clean = _NON_ANCHOR_GLUE_RE.sub(" ", fold_lookalikes(variant).lower())
                _add_word_runs(runs, _tokens(glue_clean), n)
                _add_word_runs(runs, _tokens(_GLUE_LETTER_EDGE_RE.sub(" ", glue_clean)), n)
    return runs


def label_word_runs(text: str, n: int, paper: bool = False) -> set[tuple[str, ...]]:
    """Like `word_runs`, additionally splitting all non-anchor glue marks (for structural labels)."""
    blocks = [block for block in _blocks(text) if not block.startswith("#")] if paper else [text]
    runs: set[tuple[str, ...]] = set()
    for block in blocks:
        variants = (block, block.replace("|", "l"), _smart_pipes(block)) if "|" in block else (block,)
        for variant in dict.fromkeys(variants):
            split_text = _ANY_GLUE_SPLIT_RE.sub(" ", fold_lookalikes(variant).lower())
            _add_word_runs(runs, _tokens(split_text), n)
    return runs


def _block_sentences(block: str) -> list[tuple[str, list[str]]]:
    norm = normalize_text(block)
    if not norm:
        return []
    out: list[tuple[str, list[str]]] = []
    for sent in _SENTENCE_SPLIT_RE.split(norm):
        tokens = _tokens(sent)
        if tokens:
            out.append((sent, tokens))
    return out


class PaperSentenceIndex:
    """Normalized non-heading prose sentences from a paper for whole-sentence anti-copying checks."""

    def __init__(
        self,
        exact_sentences: set[tuple[str, ...]],
        contained_by_prefix: dict[tuple[str, ...], list[tuple[str, ...]]],
        min_exact_words: int = MIN_WHOLE_SENTENCE_WORDS,
        min_contained_words: int = MIN_CONTAINED_SENTENCE_WORDS,
        exact_skeletons: set[str] | None = None,
        contained_by_skel_prefix: dict[str, list[str]] | None = None,
        short_contained_by_skel_prefix: dict[str, list[str]] | None = None,
        structural_labels: set[tuple[str, ...]] | None = None,
    ) -> None:
        self.exact_sentences = exact_sentences
        self.contained_by_prefix = contained_by_prefix
        self.min_exact_words = min_exact_words
        self.min_contained_words = min_contained_words
        self.exact_skeletons = exact_skeletons if exact_skeletons is not None else set()
        self.contained_by_skel_prefix = contained_by_skel_prefix if contained_by_skel_prefix is not None else {}
        self.short_contained_by_skel_prefix = (
            short_contained_by_skel_prefix if short_contained_by_skel_prefix is not None else {}
        )
        self.structural_labels = structural_labels if structural_labels is not None else set()
        self._exact_skels_by_prefix: dict[str, list[str]] | None = None
        self._piped_tables: tuple[
            dict[str, list[tuple[str, tuple[int, ...]]]],
            dict[str, list[tuple[str, str, tuple[int, ...]]]],
            dict[str, list[tuple[str, str, tuple[int, ...]]]],
        ] | None = None

    def piped_tables(
        self,
    ) -> tuple[
        dict[str, list[tuple[str, tuple[int, ...]]]],
        dict[str, list[tuple[str, str, tuple[int, ...]]]],
        dict[str, list[tuple[str, str, tuple[int, ...]]]],
    ]:
        if self._piped_tables is None:
            exact_nol: dict[str, list[tuple[str, tuple[int, ...]]]] = {}
            for skel in self.exact_skeletons:
                nol, counts = _split_l_profile(skel)
                exact_nol.setdefault(nol, []).append((skel, counts))
            long_nol = _build_nol_prefix_map(self.contained_by_skel_prefix, 6)
            short_nol = _build_nol_prefix_map(self.short_contained_by_skel_prefix, 3)
            self._piped_tables = (exact_nol, long_nol, short_nol)
        return self._piped_tables

    def exact_skels_by_prefix(self) -> dict[str, list[str]]:
        if self._exact_skels_by_prefix is None:
            by_prefix: dict[str, list[str]] = {}
            for skel in self.exact_skeletons:
                if len(skel) >= MIN_EXACT_SKELETON_CHARS:
                    by_prefix.setdefault(skel[:8], []).append(skel)
            self._exact_skels_by_prefix = by_prefix
        return self._exact_skels_by_prefix


def _build_nol_prefix_map(
    skel_prefix_map: dict[str, list[str]], prefix_len: int
) -> dict[str, list[tuple[str, str, tuple[int, ...]]]]:
    out: dict[str, list[tuple[str, str, tuple[int, ...]]]] = {}
    for skels in skel_prefix_map.values():
        for skel in skels:
            nol, counts = _split_l_profile(skel)
            key = nol[:prefix_len] if len(nol) >= prefix_len else ""
            out.setdefault(key, []).append((skel, nol, counts))
    return out


class PaperLabelSkeletonIndex:
    """Skeleton index of n-word paper windows for structural label anti-copying checks."""

    def __init__(
        self,
        long_by_prefix: dict[str, list[str]],
        short_by_prefix: dict[str, list[str]],
    ) -> None:
        self.long_by_prefix = long_by_prefix
        self.short_by_prefix = short_by_prefix
        self._piped_tables: tuple[
            dict[str, list[tuple[str, str, tuple[int, ...]]]],
            dict[str, list[tuple[str, str, tuple[int, ...]]]],
        ] | None = None

    def piped_tables(
        self,
    ) -> tuple[
        dict[str, list[tuple[str, str, tuple[int, ...]]]],
        dict[str, list[tuple[str, str, tuple[int, ...]]]],
    ]:
        if self._piped_tables is None:
            self._piped_tables = (
                _build_nol_prefix_map(self.long_by_prefix, 6),
                _build_nol_prefix_map(self.short_by_prefix, 3),
            )
        return self._piped_tables


def _build_skeleton_window_index(
    paper_text: str, n: int, *, split_glue: bool
) -> PaperLabelSkeletonIndex:
    long_by_prefix: dict[str, list[str]] = {}
    short_by_prefix: dict[str, list[str]] = {}
    seen: set[str] = set()
    for block in _blocks(paper_text):
        if block.startswith("#"):
            continue
        if split_glue:
            split_text = _ANY_GLUE_SPLIT_RE.sub(" ", fold_lookalikes(block).lower())
            raw_words = [w for w in split_text.split() if _strip_token_punct(w)]
        else:
            raw_words = [w for w in _tokens(block) if w != "_sym_"]
        tok_skels = [s for w in raw_words if (s := _skeleton_with_bounds(w)[0])]
        if len(tok_skels) < n:
            continue
        for i in range(len(tok_skels) - n + 1):
            skel = "".join(tok_skels[i : i + n])
            if skel in seen:
                continue
            seen.add(skel)
            if len(skel) >= MIN_SKELETON_CHARS:
                long_by_prefix.setdefault(skel[:8], []).append(skel)
            elif len(skel) >= 4:
                short_by_prefix.setdefault(skel[:4], []).append(skel)
    return PaperLabelSkeletonIndex(long_by_prefix, short_by_prefix)


def paper_label_skeleton_index(paper_text: str, n: int) -> PaperLabelSkeletonIndex:
    """Index skeletons of n consecutive words in non-heading blocks of `paper_text`."""
    return _build_skeleton_window_index(paper_text, n, split_glue=True)


def paper_free_text_skeleton_index(paper_text: str, n: int) -> PaperLabelSkeletonIndex:
    """Index skeletons of n consecutive free-text tokens in non-heading blocks of `paper_text`."""
    return _build_skeleton_window_index(paper_text, n, split_glue=False)


def reproduces_paper_label_skeleton(label: str, index: PaperLabelSkeletonIndex) -> bool:
    """Whether `label`'s skeleton contains the skeleton of an indexed n-word paper window."""
    if not index.long_by_prefix and not index.short_by_prefix:
        return False
    if "|" in label:
        return _matches_contained_with_pipes(label, index.long_by_prefix, index.short_by_prefix, index.piped_tables())
    return _matches_contained_tables(label, index.long_by_prefix, index.short_by_prefix)


def reproduces_paper_free_text_skeleton(value: str, index: PaperLabelSkeletonIndex) -> bool:
    """Whether `value`'s skeleton contains an indexed n-word paper window bounded at least at one end (both when short)."""
    if not index.long_by_prefix and not index.short_by_prefix:
        return False
    if "|" in value:
        return _matches_contained_with_pipes(
            value, index.long_by_prefix, index.short_by_prefix, index.piped_tables(), require_bounds=True
        )
    return _matches_contained_tables(value, index.long_by_prefix, index.short_by_prefix, require_bounds=True)


def paper_sentence_index(
    paper_text: str,
    *,
    min_exact_words: int = MIN_WHOLE_SENTENCE_WORDS,
    min_contained_words: int = MIN_CONTAINED_SENTENCE_WORDS,
) -> PaperSentenceIndex:
    """Build a normalized sentence index from non-heading/non-label blocks of `paper_text`."""
    exact_sentences: set[tuple[str, ...]] = set()
    contained_by_prefix: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
    exact_skeletons: set[str] = set()
    contained_by_skel_prefix: dict[str, list[str]] = {}
    short_contained_by_skel_prefix: dict[str, list[str]] = {}
    structural_labels: set[tuple[str, ...]] = set()
    seen_contained: set[tuple[str, ...]] = set()
    seen_skels: set[str] = set()
    blocks = [block for block in _blocks(paper_text) if block.strip()]
    for idx, block in enumerate(blocks):
        if block.startswith(("#", "[")):
            if lbl_toks := tuple(_sentence_tokens(block)):
                structural_labels.add(lbl_toks)
            continue
        norm = normalize_text(block)
        sents = _split_sentences_outside_brackets(norm) if norm else []
        if idx > 0 and blocks[idx - 1].startswith("[") and sents:
            cap_cand = sents[1] if len(sents) > 1 and _CAPTION_NUM_PREFIX_RE.match(sents[0]) else sents[0]
            cap_toks = tuple(_sentence_tokens(cap_cand))
            if cap_toks and len(cap_toks) <= MAX_ANCHOR_WORDS:
                structural_labels.add(cap_toks)
        if "\t" not in block and len(sents) == 1 and not block.strip().endswith((".", "!", "?")):
            tag_toks = tuple(_sentence_tokens(sents[0]))
            if tag_toks and len(tag_toks) <= MAX_ANCHOR_WORDS:
                structural_labels.add(tag_toks)
        to_index: list[str] = []
        for sent in sents:
            to_index.append(sent)
            for ignore_b in (False, True):
                sub = _split_sentences_outside_brackets(
                    sent,
                    abbrev_re=_NON_SENTENCE_END_ABBREV_RE,
                    ignore_brackets=ignore_b,
                    require_closer_upper=False,
                    split_glued_citations=True,
                )
                if len(sub) > 1:
                    to_index.extend(sub)
        for sent in dict.fromkeys(to_index):
            sent_toks = tuple(_sentence_tokens(sent))
            if len(sent_toks) >= min_exact_words:
                exact_sentences.add(sent_toks)
                skel, _ = _skeleton_with_bounds(sent)
                if skel:
                    exact_skeletons.add(skel)
            if len(sent_toks) >= min_contained_words and sent_toks not in seen_contained:
                seen_contained.add(sent_toks)
                contained_by_prefix.setdefault(sent_toks[:min_contained_words], []).append(sent_toks)
                skel, _ = _skeleton_with_bounds(sent)
                if skel and skel not in seen_skels:
                    seen_skels.add(skel)
                    if len(skel) >= MIN_SKELETON_CHARS:
                        contained_by_skel_prefix.setdefault(skel[:8], []).append(skel)
                    elif len(skel) >= 4:
                        short_contained_by_skel_prefix.setdefault(skel[:4], []).append(skel)
    return PaperSentenceIndex(
        exact_sentences=exact_sentences,
        contained_by_prefix=contained_by_prefix,
        min_exact_words=min_exact_words,
        min_contained_words=min_contained_words,
        exact_skeletons=exact_skeletons,
        contained_by_skel_prefix=contained_by_skel_prefix,
        short_contained_by_skel_prefix=short_contained_by_skel_prefix,
        structural_labels=structural_labels,
    )


def _strip_outer_bracket_tags(piece: str) -> str:
    s = piece.strip()
    if not s:
        return ""
    n = len(s)
    match = [-1] * n
    stack: list[tuple[str, int]] = []
    for i, ch in enumerate(s):
        if ch in _OPEN_BRACKET_PAIRS:
            stack.append((ch, i))
        elif ch in _CLOSE_BRACKET_PAIRS:
            want_open = _CLOSE_BRACKET_PAIRS[ch]
            if stack and stack[-1][0] == want_open:
                _, open_idx = stack.pop()
                match[open_idx] = i
                match[i] = open_idx
            else:
                stack.clear()
    lo, hi = 0, n
    while lo < hi:
        while lo < hi and s[lo].isspace():
            lo += 1
        while lo < hi and s[hi - 1].isspace():
            hi -= 1
        if lo >= hi:
            break
        bare_hi = hi
        while bare_hi > lo and (s[bare_hi - 1] in ".!?" or s[bare_hi - 1].isspace()):
            bare_hi -= 1
        if bare_hi - lo >= 2 and match[lo] == bare_hi - 1:
            lo += 1
            hi = bare_hi - 1
            continue
        changed = False
        if s[lo] in _OPEN_BRACKET_PAIRS and (end := match[lo]) != -1 and end < hi:
            next_lo = end + 1
            while next_lo < hi and s[next_lo].isspace():
                next_lo += 1
            if next_lo < hi:
                lo = next_lo
                changed = True
        if bare_hi > lo and s[bare_hi - 1] in _CLOSE_BRACKET_PAIRS and (start := match[bare_hi - 1]) >= lo:
            next_hi = start
            while next_hi > lo and s[next_hi - 1].isspace():
                next_hi -= 1
            if next_hi > lo:
                hi = next_hi
                changed = True
        if not changed:
            break
    return s[lo:hi].strip()


def _matched_bracket_deltas(text: str) -> list[int] | None:
    if "(" not in text and "[" not in text and "{" not in text:
        return None
    deltas = [0] * len(text)
    stack: list[tuple[str, int]] = []
    counts = {"(": 0, "[": 0, "{": 0}
    for i, ch in enumerate(text):
        if ch in _OPEN_BRACKET_PAIRS:
            stack.append((ch, i))
            counts[ch] += 1
        elif ch in _CLOSE_BRACKET_PAIRS:
            want = _CLOSE_BRACKET_PAIRS[ch]
            if counts[want] > 0:
                while stack:
                    top_ch, open_idx = stack.pop()
                    counts[top_ch] -= 1
                    if top_ch == want:
                        deltas[open_idx] = 1
                        deltas[i] = -1
                        break
    return deltas


def _split_sentences_outside_brackets(
    text: str,
    *,
    abbrev_re: re.Pattern[str] = _ABBREV_END_RE,
    require_sentence_start: bool = False,
    ignore_brackets: bool = False,
    require_closer_upper: bool = True,
    split_glued_citations: bool = False,
) -> list[str]:
    parts: list[str] = []
    deltas = None if ignore_brackets else _matched_bracket_deltas(text)
    start = 0
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        if deltas is not None:
            depth += deltas[i]
        ch = text[i]
        if ch in ".!?":
            if depth == 0 and i + 1 < n and text[i + 1].isspace():
                seg = text[start : i + 1]
                if not abbrev_re.search(seg):
                    j = i + 1
                    while j < n and text[j].isspace():
                        j += 1
                    if not require_sentence_start or (j < n and not text[j].islower() and text[j] not in "([{"):
                        parts.append(seg)
                        i = j
                        start = j
                        continue
            elif i + 1 < n:
                k = i + 1
                close_depth = depth
                while k < n and text[k] in _CLOSING_SENT_END_CHARS:
                    if deltas is not None:
                        close_depth += deltas[k]
                    k += 1
                split_end = k if k > i + 1 else -1
                if close_depth == 0 and k < n and not text[k].isspace() and split_glued_citations:
                    if not (k == i + 1 and text[k].isdigit() and i > 0 and text[i - 1].isdigit()):
                        m = _GLUED_CITATION_TRAILER_RE.match(text, k)
                        if m is not None:
                            end = m.end()
                            if deltas is not None:
                                for idx_c in range(k, end):
                                    close_depth += deltas[idx_c]
                            while end < n and text[end] in _CLOSING_SENT_END_CHARS:
                                if deltas is not None:
                                    close_depth += deltas[end]
                                end += 1
                            split_end = end
                if (
                    split_end != -1
                    and close_depth == 0
                    and (split_end < n and text[split_end].isspace() or (split_end > k and split_end == n))
                    and not abbrev_re.search(text[start : i + 1])
                ):
                    j = split_end
                    while j < n and text[j].isspace():
                        j += 1
                    used_citation = split_end > k
                    if used_citation and split_end == n:
                        parts.append(text[start:k])
                        i = n
                        start = n
                        depth = close_depth
                        continue
                    if (
                        j < n
                        and (used_citation or not require_closer_upper or text[j].isupper())
                        and (not require_sentence_start or (not text[j].islower() and text[j] not in "([{"))
                    ):
                        parts.append(text[start:k] if used_citation else text[start:split_end])
                        i = j
                        start = j
                        depth = close_depth
                        continue
        i += 1
    if start < n:
        parts.append(text[start:])
    return parts


def _boundary_hyphen_variants(piece: str) -> Iterator[str]:
    """Yield `piece` and single outer hyphen-tag-trimmed forms without splitting internal hyphens."""
    s = piece.strip()
    if not s:
        return
    no_lead = _LEADING_HYPHEN_TAG_RE.sub("", s)
    no_trail = _TRAILING_HYPHEN_TAG_RE.sub(r"\1", s)
    both = _TRAILING_HYPHEN_TAG_RE.sub(r"\1", no_lead)
    for cand in dict.fromkeys((s, no_lead, no_trail, both)):
        if cand:
            yield cand


def _clause_pieces(folded: str, extra_variants: tuple[str, ...] = ()) -> Iterator[str]:
    variants = [folded, *extra_variants]
    seen: set[str] = set()
    for variant in dict.fromkeys(v for v in variants if v):
        for para in _PARAGRAPH_SPLIT_RE.split(variant):
            norm_para = normalize_text(para)
            if not norm_para:
                continue
            for sent in _split_sentences_outside_brackets(norm_para):
                for seed in dict.fromkeys(c for c in (sent, _strip_outer_bracket_tags(sent)) if c):
                    for cand in _boundary_hyphen_variants(seed):
                        if cand not in seen:
                            seen.add(cand)
                            yield cand
                    for splitter in (_PUNCT_SPLIT_RE, _ANY_GLUE_SPLIT_RE, _RAW_GLUE_SPLIT_RE):
                        for punct_piece in splitter.split(seed):
                            for p_cand in (punct_piece, _strip_outer_bracket_tags(punct_piece)):
                                if p_cand:
                                    for cand in _boundary_hyphen_variants(p_cand):
                                        if cand not in seen:
                                            seen.add(cand)
                                            yield cand
                            for bracket_piece in _BRACKET_SPLIT_RE.split(punct_piece):
                                if bracket_piece.strip():
                                    for cand in _boundary_hyphen_variants(bracket_piece):
                                        if cand not in seen:
                                            seen.add(cand)
                                            yield cand


def _matches_contained_tables(
    text: str,
    long_by_prefix: dict[str, list[str]],
    short_by_prefix: dict[str, list[str]],
    *,
    pipe_as_l: bool = False,
    require_bounds: bool = False,
) -> bool:
    skel, bounds, tag_bounds = _skeleton_parts_and_bounds(text, pipe_as_l=pipe_as_l)
    all_bounds = bounds | tag_bounds
    if long_by_prefix and len(skel) >= MIN_SKELETON_CHARS:
        for pos in range(len(skel) - MIN_SKELETON_CHARS + 1):
            candidates = long_by_prefix.get(skel[pos : pos + 8])
            if not candidates:
                continue
            for sent_skel in candidates:
                if skel.startswith(sent_skel, pos) and (
                    not require_bounds
                    or len(sent_skel) >= MIN_UNBOUNDED_FREE_TEXT_SKELETON_CHARS
                    or pos in all_bounds
                    or (pos + len(sent_skel)) in all_bounds
                ):
                    return True
    if short_by_prefix and len(skel) >= 6:
        sorted_bounds = sorted(all_bounds)
        for pos in sorted_bounds:
            if pos + 6 > len(skel):
                break
            candidates = short_by_prefix.get(skel[pos : pos + 4])
            if not candidates:
                continue
            for sent_skel in candidates:
                if skel.startswith(sent_skel, pos) and (
                    (pos + len(sent_skel)) in all_bounds
                    or (not require_bounds and len(sent_skel) >= MIN_EXACT_SKELETON_CHARS)
                ):
                    return True
        if not require_bounds:
            for end_pos in sorted_bounds:
                if end_pos < MIN_EXACT_SKELETON_CHARS:
                    continue
                lo_pos = max(0, end_pos - MIN_SKELETON_CHARS + 1)
                hi_pos = max(0, end_pos - MIN_EXACT_SKELETON_CHARS + 1)
                for pos in range(lo_pos, hi_pos):
                    if pos in all_bounds:
                        continue
                    candidates = short_by_prefix.get(skel[pos : pos + 4])
                    if not candidates:
                        continue
                    for sent_skel in candidates:
                        if pos + len(sent_skel) == end_pos and skel.startswith(sent_skel, pos):
                            return True
    return False


def _matches_piped_contained_tables(
    text: str,
    long_nol: dict[str, list[tuple[str, str, tuple[int, ...]]]],
    short_nol: dict[str, list[tuple[str, str, tuple[int, ...]]]],
    *,
    require_bounds: bool = False,
) -> bool:
    t_nol, gaps, min_l, max_l, skel_max = _parse_piped_skeleton(text)
    if long_nol and skel_max >= MIN_SKELETON_CHARS:
        short_fallback = long_nol.get("", ())
        for pos in range(len(t_nol) + 1):
            buckets = (long_nol.get(t_nol[pos : pos + 6]), short_fallback)
            for candidates in buckets:
                if not candidates:
                    continue
                for sent_skel, sent_nol, sent_l in candidates:
                    m = len(sent_nol)
                    if pos + m > len(t_nol) or not t_nol.startswith(sent_nol, pos):
                        continue
                    if sent_l[0] <= max_l[pos] and sent_l[-1] <= max_l[pos + m]:
                        if all(min_l[pos + j] <= sent_l[j] <= max_l[pos + j] for j in range(1, m)):
                            if (
                                not require_bounds
                                or len(sent_skel) >= MIN_UNBOUNDED_FREE_TEXT_SKELETON_CHARS
                                or _gap_has_suffix_bound(gaps[pos], sent_l[0], pos == 0)
                                or _gap_has_prefix_bound(gaps[pos + m], sent_l[-1], pos + m == len(t_nol))
                            ):
                                return True
    if short_nol and skel_max >= 6:
        short_fallback = short_nol.get("", ())
        for pos in range(len(t_nol) + 1):
            buckets = (short_nol.get(t_nol[pos : pos + 3]), short_fallback)
            for candidates in buckets:
                if not candidates:
                    continue
                for sent_skel, sent_nol, sent_l in candidates:
                    m = len(sent_nol)
                    if pos + m > len(t_nol) or not t_nol.startswith(sent_nol, pos):
                        continue
                    if not all(min_l[pos + j] <= sent_l[j] <= max_l[pos + j] for j in range(1, m)):
                        continue
                    has_start = _gap_has_suffix_bound(gaps[pos], sent_l[0], pos == 0)
                    has_end = _gap_has_prefix_bound(gaps[pos + m], sent_l[-1], pos + m == len(t_nol))
                    if (has_start and has_end) or (
                        not require_bounds and len(sent_skel) >= MIN_EXACT_SKELETON_CHARS and (has_start or has_end)
                    ):
                        return True
    return False


def _matches_piped_exact(piece: str, index: PaperSentenceIndex) -> bool:
    exact_nol, _, _ = index.piped_tables()
    if not exact_nol:
        return False
    t_nol, _, min_l, max_l, _ = _parse_piped_skeleton(piece)
    candidates = exact_nol.get(t_nol)
    if not candidates:
        return False
    has_min_words: bool | None = None
    for sent_skel, sent_l in candidates:
        if len(sent_l) != len(min_l):
            continue
        if all(min_l[j] <= sent_l[j] <= max_l[j] for j in range(len(sent_l))):
            if len(sent_skel) >= MIN_EXACT_SKELETON_CHARS:
                return True
            if has_min_words is None:
                has_min_words = (
                    len(_sentence_tokens(piece.replace("|", "l"))) >= index.min_exact_words
                    or len(_sentence_tokens(piece.replace("|", " "))) >= index.min_exact_words
                )
            if has_min_words:
                return True
    return False


def _matches_contained_with_pipes(
    text: str,
    long_by_prefix: dict[str, list[str]],
    short_by_prefix: dict[str, list[str]],
    piped_tables: tuple[
        dict[str, list[tuple[str, str, tuple[int, ...]]]],
        dict[str, list[tuple[str, str, tuple[int, ...]]]],
    ],
    *,
    require_bounds: bool = False,
) -> bool:
    long_nol, short_nol = piped_tables
    if _matches_piped_contained_tables(text, long_nol, short_nol, require_bounds=require_bounds):
        return True
    for variant in dict.fromkeys((text.replace("|", "l"), _smart_pipes(text))):
        if _matches_contained_tables(variant, long_by_prefix, short_by_prefix, require_bounds=require_bounds):
            return True
    return False


def _matches_contained_skeleton(text: str, index: PaperSentenceIndex, *, pipe_as_l: bool = False) -> bool:
    return _matches_contained_tables(
        text, index.contained_by_skel_prefix, index.short_contained_by_skel_prefix, pipe_as_l=pipe_as_l
    )


def _matches_exact_skeletons_contained(text: str, index: PaperSentenceIndex) -> bool:
    by_prefix = index.exact_skels_by_prefix()
    if not by_prefix:
        return False
    if "|" in text:
        for variant in dict.fromkeys((text.replace("|", "l"), text.replace("|", " "), _smart_pipes(text))):
            if _matches_exact_skeletons_contained(variant, index):
                return True
        return False
    skel, bounds, tag_bounds = _skeleton_parts_and_bounds(text)
    if len(skel) < MIN_EXACT_SKELETON_CHARS or len(bounds) < 2:
        return False
    sorted_bounds = sorted(bounds)
    first_word_end = sorted_bounds[1]
    last_word_start = sorted_bounds[-2]
    scan_positions = set(range(min(first_word_end, len(skel) - MIN_EXACT_SKELETON_CHARS + 1)))
    if tag_bounds:
        scan_positions.update(pos for pos in (tag_bounds | {0}) if pos + MIN_EXACT_SKELETON_CHARS <= len(skel))
    end_bounds = tag_bounds | {len(skel)}
    for pos in sorted(scan_positions):
        candidates = by_prefix.get(skel[pos : pos + 8])
        if not candidates:
            continue
        for sent_skel in candidates:
            end_pos = pos + len(sent_skel)
            if not skel.startswith(sent_skel, pos):
                continue
            if (pos < first_word_end and end_pos > last_word_start) or (
                tag_bounds and (pos in tag_bounds or end_pos in tag_bounds) and end_pos in end_bounds
            ):
                return True
    return False


def reproduces_paper_sentence(
    text: str, index: PaperSentenceIndex, *, structural_label: bool = False
) -> bool:
    """Whether `text` reproduces any whole paper sentence in `index` (exact sentence/clause or >=6-word containment)."""
    if not index.exact_sentences and not index.contained_by_prefix:
        return False
    raw_translated = text.translate(_NON_ASCII_BRACKET_MAP)
    full_tokens = tuple(_sentence_tokens(raw_translated))
    if structural_label and full_tokens in index.structural_labels:
        return False
    raw_clean = _strip_invisibles(raw_translated) if not raw_translated.isascii() else raw_translated
    full_skel, full_bounds = _skeleton_with_bounds(raw_translated)
    has_glue_tokens = (
        len(_sentence_tokens(_ANY_GLUE_SPLIT_RE.sub(" ", raw_clean))) >= index.min_exact_words
        or len(full_bounds) - 1 >= index.min_exact_words
        or len(full_skel) >= MIN_EXACT_SKELETON_CHARS
    )
    if len(full_tokens) < index.min_exact_words and not has_glue_tokens:
        return False
    if full_tokens in index.exact_sentences:
        return True
    if (len(full_tokens) >= index.min_exact_words or len(full_skel) >= MIN_EXACT_SKELETON_CHARS) and full_skel in index.exact_skeletons:
        return True
    has_pipe = "|" in raw_translated
    if has_pipe and _matches_piped_exact(raw_translated, index):
        return True
    folded = fold_lookalikes(raw_translated)
    extra: list[str] = []
    if _NON_ASCII_DASH_RE.search(raw_translated):
        extra.append(fold_lookalikes(_NON_ASCII_DASH_RE.sub("\n", raw_translated)))
    if raw_clean != folded:
        extra.append(raw_clean)
    for piece in _clause_pieces(folded, tuple(extra)):
        piece_tokens = tuple(_sentence_tokens(piece))
        if len(piece_tokens) >= index.min_exact_words and piece_tokens in index.exact_sentences:
            return True
        p_skel, p_bounds = _skeleton_with_bounds(piece)
        if (
            len(piece_tokens) >= index.min_exact_words
            or len(p_bounds) - 1 >= index.min_exact_words
            or len(p_skel) >= MIN_EXACT_SKELETON_CHARS
        ) and p_skel in index.exact_skeletons:
            return True
        if _matches_exact_skeletons_contained(piece, index):
            return True
        if has_pipe and "|" in piece:
            if _matches_piped_exact(piece, index):
                return True
            for variant in dict.fromkeys((piece.replace("|", "l"), _smart_pipes(piece))):
                if variant != piece:
                    v_skel, v_bounds = _skeleton_with_bounds(variant)
                    v_toks = tuple(_sentence_tokens(variant))
                    if (
                        len(v_toks) >= index.min_exact_words
                        or len(v_bounds) - 1 >= index.min_exact_words
                        or len(v_skel) >= MIN_EXACT_SKELETON_CHARS
                    ) and v_skel in index.exact_skeletons:
                        return True
    k_prefix = index.min_contained_words
    if index.contained_by_prefix:
        stream_texts: list[str] = []
        if _NON_ASCII_DASH_RE.search(raw_translated):
            stream_texts.append(_NON_ASCII_DASH_RE.sub(" ", raw_translated))
        for base in dict.fromkeys(v for v in (folded, *extra) if v):
            stream_texts.append(_ANY_GLUE_SPLIT_RE.sub(" ", base))
            stream_texts.append(_RAW_GLUE_SPLIT_RE.sub(" ", base))
            for para in _PARAGRAPH_SPLIT_RE.split(base):
                norm_para = normalize_text(para)
                if not norm_para:
                    continue
                stream_texts.extend(_boundary_hyphen_variants(norm_para))
                for sent in _split_sentences_outside_brackets(norm_para):
                    stream_texts.extend(_boundary_hyphen_variants(sent))
                    for punct_piece in _PUNCT_SPLIT_RE.split(sent):
                        stream_texts.extend(_boundary_hyphen_variants(punct_piece))
        streams = list(dict.fromkeys([
            full_tokens,
            *(tuple(_sentence_tokens(s)) for s in dict.fromkeys(stream_texts)),
        ]))
        for toks in streams:
            if len(toks) < k_prefix:
                continue
            for i in range(len(toks) - k_prefix + 1):
                candidates = index.contained_by_prefix.get(toks[i : i + k_prefix])
                if not candidates:
                    continue
                for sent_toks in candidates:
                    k = len(sent_toks)
                    if i + k <= len(toks) and toks[i : i + k] == sent_toks:
                        return True
    if index.exact_skeletons:
        if _matches_exact_skeletons_contained(raw_translated, index):
            return True
        if raw_clean != folded and _RAW_GLUE_SPLIT_RE.search(raw_clean):
            split_clean = _RAW_GLUE_SPLIT_RE.sub(" ", raw_clean)
            if _matches_exact_skeletons_contained(split_clean, index):
                return True
    if index.contained_by_skel_prefix or index.short_contained_by_skel_prefix:
        if has_pipe:
            if _matches_contained_with_pipes(
                raw_translated,
                index.contained_by_skel_prefix,
                index.short_contained_by_skel_prefix,
                index.piped_tables()[1:],
            ):
                return True
        elif _matches_contained_skeleton(raw_translated, index):
            return True
        if raw_clean != folded and _RAW_GLUE_SPLIT_RE.search(raw_clean):
            # Split raw_clean on non-word chars (e.g. '×') before CONFUSABLE_MAP maps '×' -> 'x'.
            split_clean = _RAW_GLUE_SPLIT_RE.sub(" ", raw_clean)
            if "|" in split_clean:
                if _matches_contained_with_pipes(
                    split_clean,
                    index.contained_by_skel_prefix,
                    index.short_contained_by_skel_prefix,
                    index.piped_tables()[1:],
                ):
                    return True
            elif _matches_contained_skeleton(split_clean, index):
                return True
    return False


def covered_passage_sources(
    paper_text: str,
    anchors: list[tuple[str, str | None, str]],
    other_fields: list[tuple[str, str]],
    min_run: int,
    target: int,
) -> list[set[str]]:
    """Return field-path sets for any non-heading block streak of `target`+ covered tokens.

    Pools anchors (including those shorter than `min_run`) and `other_fields` (`min_run`-word runs) together.
    Streaks covered solely by honest `sentence_locator` prefixes across at most two adjacent sentences pass.
    """
    sha_to_expected: dict[str, list[str]] = {}
    for block in _blocks(paper_text):
        for sent, _ in _block_sentences(block):
            expected_tokens = _tokens(" ".join(sent.split()[:LOCATOR_ANCHOR_WORDS]))
            for sha in (sentence_sha256(sent), canonical_sentence_sha256(sent)):
                if sha not in sha_to_expected:
                    sha_to_expected[sha] = expected_tokens

    other_run_map: dict[tuple[str, ...], set[str]] = {}
    for path, value in other_fields:
        for run in word_runs(value, min_run, split_glue=True):
            other_run_map.setdefault(run, set()).add(path)

    honest_anchors: list[tuple[str, str, list[str]]] = []
    non_honest_run_map: dict[tuple[str, ...], set[str]] = {}
    short_non_honest_anchors: list[tuple[str, str, list[str]]] = []
    for path, sha, anchor_text in anchors:
        a_tokens = _tokens(anchor_text)
        if not a_tokens:
            continue
        if sha and sha in sha_to_expected and a_tokens == sha_to_expected[sha]:
            honest_anchors.append((path, sha, a_tokens))
        elif len(a_tokens) >= min_run:
            for run in word_runs(anchor_text, min_run, split_glue=True):
                non_honest_run_map.setdefault(run, set()).add(path)
        elif sha:
            short_non_honest_anchors.append((path, sha, a_tokens))

    if not (other_run_map or honest_anchors or non_honest_run_map or short_non_honest_anchors):
        return []

    violations: list[set[str]] = []
    for block in _blocks(paper_text):
        if block.startswith("#"):
            continue
        sents = _block_sentences(block)
        if not sents:
            continue
        words: list[str] = []
        word_sent_id: list[int] = []
        sent_spans: list[tuple[int, int, frozenset[str], list[str]]] = []
        for s_idx, (sent, s_tokens) in enumerate(sents):
            s_start = len(words)
            words.extend(s_tokens)
            word_sent_id.extend([s_idx] * len(s_tokens))
            sent_spans.append(
                (s_start, len(s_tokens), frozenset((sentence_sha256(sent), canonical_sentence_sha256(sent))), s_tokens)
            )
        total = len(words)
        if total < target:
            continue

        honest_sources: list[set[str]] = [set() for _ in range(total)]
        non_honest_sources: list[set[str]] = [set() for _ in range(total)]

        for i in range(total - min_run + 1):
            w_tuple = tuple(words[i : i + min_run])
            if w_tuple in other_run_map:
                srcs = other_run_map[w_tuple]
                for j in range(i, i + min_run):
                    non_honest_sources[j].update(srcs)
            if w_tuple in non_honest_run_map:
                srcs = non_honest_run_map[w_tuple]
                for j in range(i, i + min_run):
                    non_honest_sources[j].update(srcs)

        for s_start, s_len, s_shas, s_tokens in sent_spans:
            for path, sha, a_tokens in honest_anchors:
                if sha in s_shas:
                    for j in range(s_start, min(s_start + len(a_tokens), s_start + s_len)):
                        honest_sources[j].add(path)
            for path, sha, a_tokens in short_non_honest_anchors:
                if sha in s_shas:
                    k = len(a_tokens)
                    for off in range(s_len - k + 1):
                        if s_tokens[off : off + k] == a_tokens:
                            for j in range(s_start + off, s_start + off + k):
                                non_honest_sources[j].add(path)

        i = 0
        while i < total:
            if not (honest_sources[i] or non_honest_sources[i]):
                i += 1
                continue
            start = i
            while i < total and (honest_sources[i] or non_honest_sources[i]):
                i += 1
            end = i
            if end - start < target:
                continue
            has_non_honest = any(non_honest_sources[j] for j in range(start, end))
            n_sents = len({word_sent_id[j] for j in range(start, end)})
            if has_non_honest or n_sents > 2:
                paths: set[str] = set()
                for j in range(start, end):
                    paths.update(honest_sources[j])
                    paths.update(non_honest_sources[j])
                violations.append(paths)
    return violations


def sentence_locator(sentence: str, paper_text: str, *, canonical: bool = False) -> dict[str, str] | None:
    """The sentence_sha256 and short_anchor of `sentence` when it is one sentence of the text, else None."""
    sha = sentence_sha256(sentence, canonical=canonical)
    anchor = canonical_short_anchor(sentence) if canonical else sentence_short_anchor(sentence)
    if not anchor or not check_closed_access_grounding(sha, anchor, paper_text, canonical=canonical):
        return None
    return {"sentence_sha256": sha, "short_anchor": anchor}
