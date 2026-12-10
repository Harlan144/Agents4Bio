"""Layers 1 & 2: Text grounding (OA quote & closed-access sentence hash) + statcheck/GRIM."""

from __future__ import annotations

import functools
import hashlib
import math
import re
import unicodedata
from collections.abc import Iterator

from a4b._common import import_datasets_module
from a4b.charset import strip_format_chars

MAX_ANCHOR_WORDS = 8
LOCATOR_ANCHOR_WORDS = 5
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2060\ufeff]")
_OUTER_PUNCT = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~“”‘’«»‹›—–‐‑"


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


def sentence_sha256(sentence: str) -> str:
    norm = normalize_text(sentence).lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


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


def split_sentences(paper_text: str) -> list[str]:
    """Split paper text into the normalized sentences hashed by closed-access grounding."""
    return [
        sent
        for line in _blocks(paper_text)
        if (norm := normalize_text(line))
        for sent in _SENTENCE_SPLIT_RE.split(norm)
    ]


def sentence_short_anchor(sentence: str) -> str:
    """First LOCATOR_ANCHOR_WORDS whitespace-separated words of a normalized sentence."""
    return " ".join(normalize_text(sentence).split()[:LOCATOR_ANCHOR_WORDS])


def check_closed_access_grounding(target_hash: str, anchor: str | None, local_paper_text: str) -> bool:
    """Verify a closed-access sentence hash against a contributor's local text."""
    for sent in split_sentences(local_paper_text):
        if sentence_sha256(sent) == target_hash:
            if anchor and normalize_text(anchor).lower() not in sent.lower():
                return False
            return True
    return False


def _tokens(text: str) -> list[str]:
    cleaned = normalize_text(_INVISIBLE.sub("", unicodedata.normalize("NFKC", text))).lower()
    cleaned = re.sub(r"[;/]", " ", cleaned)
    return [t for w in cleaned.split() if (t := w.strip(_OUTER_PUNCT))]


def word_runs(text: str, n: int, paper: bool = False) -> set[tuple[str, ...]]:
    """Every run of n consecutive words of the text, normalised before comparison. For a paper's text the runs
    stay within one block, and the title and headings (lines that start with #) are left out."""
    blocks = [block for block in _blocks(text) if not block.startswith("#")] if paper else [text]
    return {
        tuple(words[i:i + n])
        for block in blocks
        for words in [_tokens(block)]
        for i in range(len(words) - n + 1)
    }


def covers_consecutive_words(paper_text: str, runs: set[tuple[str, ...]], min_run: int, target: int) -> bool:
    """Whether `runs` of length `min_run` cover `target` or more consecutive tokens in one non-heading paper block."""
    if not runs:
        return False
    for block in _blocks(paper_text):
        if block.startswith("#"):
            continue
        words = _tokens(block)
        if len(words) < target:
            continue
        covered = [False] * len(words)
        for i in range(len(words) - min_run + 1):
            if tuple(words[i:i + min_run]) in runs:
                for j in range(i, i + min_run):
                    covered[j] = True
        streak = 0
        for hit in covered:
            streak = streak + 1 if hit else 0
            if streak >= target:
                return True
    return False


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
            sha = sentence_sha256(sent)
            if sha not in sha_to_expected:
                sha_to_expected[sha] = _tokens(" ".join(sent.split()[:LOCATOR_ANCHOR_WORDS]))

    other_run_map: dict[tuple[str, ...], set[str]] = {}
    for path, value in other_fields:
        for run in word_runs(value, min_run):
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
            for run in word_runs(anchor_text, min_run):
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
        sent_spans: list[tuple[int, int, str, list[str]]] = []
        for s_idx, (sent, s_tokens) in enumerate(sents):
            s_start = len(words)
            words.extend(s_tokens)
            word_sent_id.extend([s_idx] * len(s_tokens))
            sent_spans.append((s_start, len(s_tokens), sentence_sha256(sent), s_tokens))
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

        for s_start, s_len, s_sha, s_tokens in sent_spans:
            for path, sha, a_tokens in honest_anchors:
                if sha == s_sha:
                    for j in range(s_start, min(s_start + len(a_tokens), s_start + s_len)):
                        honest_sources[j].add(path)
            for path, sha, a_tokens in short_non_honest_anchors:
                if sha == s_sha:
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


def sentence_locator(sentence: str, paper_text: str) -> dict[str, str] | None:
    """The sentence_sha256 and short_anchor of `sentence` when it is one sentence of the text, else None."""
    sha = sentence_sha256(sentence)
    anchor = sentence_short_anchor(sentence)
    if not anchor or not check_closed_access_grounding(sha, anchor, paper_text):
        return None
    return {"sentence_sha256": sha, "short_anchor": anchor}


def recompute_p_value(reported_stats: dict) -> tuple[float | None, str | None]:
    """Recompute two-sided p-value from reported test statistic & df (statcheck-style)."""
    test = str(reported_stats.get("test", "")).lower()
    stat_val = reported_stats.get("statistic")
    if stat_val is None:
        return None, None
    stat_val = float(stat_val)
    if test not in {"t", "t-test", "welch_t", "student_t", "z", "wald_z", "f", "anova", "chi2", "chisq"}:
        return None, None
    stats = import_datasets_module("scipy.stats", "recompute_p_value")

    if test in {"t", "t-test", "welch_t", "student_t"}:
        df = reported_stats.get("df")
        if df is None:
            return None, "missing_df"
        p_calc = float(2.0 * stats.t.sf(abs(stat_val), float(df)))
        return p_calc, None
    if test in {"z", "wald_z"}:
        p_calc = float(2.0 * stats.norm.sf(abs(stat_val)))
        return p_calc, None
    if test in {"f", "anova"}:
        df1 = reported_stats.get("df1")
        df2 = reported_stats.get("df2")
        if df1 is None or df2 is None:
            return None, "missing_df"
        p_calc = float(stats.f.sf(stat_val, float(df1), float(df2)))
        return p_calc, None
    if test in {"chi2", "chisq"}:
        df = reported_stats.get("df")
        if df is None:
            return None, "missing_df"
        p_calc = float(stats.chi2.sf(stat_val, float(df)))
        return p_calc, None
    return None, None


def check_stat_consistency(reported_stats: dict) -> list[str]:
    """Check internal math consistency of reported statistics (statcheck + GRIM)."""
    issues: list[str] = []
    if not reported_stats:
        return issues

    p_rep = reported_stats.get("p")
    p_calc, _ = recompute_p_value(reported_stats)
    if p_rep is not None and p_calc is not None:
        p_rep_f = float(p_rep)
        # Flag gross discrepancy (>5x ratio or opposite side of 0.05 by wide margin)
        if abs(p_calc - p_rep_f) > 0.02 and (max(p_calc, 1e-16) / max(p_rep_f, 1e-16) > 3.0 or min(p_calc, p_rep_f) / max(p_calc, p_rep_f) < 0.33):
            issues.append(
                f"statcheck_mismatch: reported p={p_rep_f:.4g} vs recomputed p={p_calc:.4g}"
            )
        elif (p_rep_f < 0.05) != (p_calc < 0.05) and abs(p_calc - p_rep_f) > 0.005:
            issues.append(
                f"statcheck_threshold_flip: reported p={p_rep_f:.4g} vs recomputed p={p_calc:.4g}"
            )

    # GRIM granularity check when integer_scale=True and mean + n + decimals are provided
    if reported_stats.get("integer_scale") and "mean" in reported_stats and "n" in reported_stats:
        n = int(reported_stats["n"])
        decimals = int(reported_stats.get("mean_decimals", 2))
        if n <= 10 ** decimals:
            mean_val = float(reported_stats["mean"])
            nearest_sum = round(mean_val * n)
            reconstructed = round(nearest_sum / n, decimals)
            if not math.isclose(round(mean_val, decimals), reconstructed, abs_tol=10 ** (-(decimals + 1))):
                issues.append(
                    f"grim_inconsistency: mean={mean_val} impossible for integer scale with N={n}"
                )

    return issues
