"""Advisory completeness checks for paper entries against the source paper text (KAN-256).

Computes deterministic coverage metrics (main figures, main tables, approximate word count,
quantitative/statistical result sentences, claims per figure, and uncovered figures/tables)
and emits neutral, non-quoting advisory flags when an entry leaves substantial main results
uncovered. Never refuses valid entries or echoes verbatim paper text.
"""

from __future__ import annotations

import re
from typing import Any

from a4b.grounding import _blocks, normalize_text

_MAX_MAIN_NUMBER = 50
_MAX_RANGE_SPAN = 20

_ROMAN_TO_INT = {
    "I": 1, "II": 2, "III": 3, "IV": 4, "V": 5,
    "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10,
    "XI": 11, "XII": 12, "XIII": 13, "XIV": 14, "XV": 15,
    "XVI": 16, "XVII": 17, "XVIII": 18, "XIX": 19, "XX": 20,
}
_ROMAN_PAT = r"XX|X(?:IX|IV|V?I{0,3})|IX|IV|V?I{1,3}|V"

_SUPP_BEFORE_RE = re.compile(
    r"(?i)(?:\b(?:supplementary(?:\s+(?:information|materials?|data|files?(?:\s+\d+)?))?|"
    r"supplemental(?:\s+(?:information|materials?|data|files?(?:\s+\d+)?))?|"
    r"supp\.?|suppl\.?|supporting(?:\s+(?:information|materials?|data|files?))?|"
    r"extended\s+data|appendix|si(?:\s+appendix)?|ev|expanded\s+view|"
    r"additional\s+file(?:\s+\d+)?|online\s+appendix|online\s+resource)\s*(?:[,:\-]\s*)?)$"
)
_SUPP_CONNECTOR_RE = re.compile(
    r"(?:\s*,\s*(?:(?:and|&)\s+)?|\s+(?:and|&)\s+)",
    re.IGNORECASE,
)
_PLOS_SUPP_RE = re.compile(r"(?i)\bS(\d+)\s+(fig\.?|figure|table)\b")
_KW_RE = re.compile(
    rf"(?:^|(?<=[\s(\[/,;:]))("
    rf"(?i:figure|figs?\.|fig|table)(?=\s*(?:\(?[0-9]|S\s*[0-9]))"
    rf"|(?i:figures?|figs?\.?|tables?)(?=\s+(?:\(?\s*(?:[0-9]|S\s*[0-9])|\(?\s*(?:{_ROMAN_PAT})(?![A-Za-z0-9])))"
    rf")"
)
_SUPP_S_ITEM_RE = re.compile(
    r"(?i)\s*(S\s*\d+[A-Za-z0-9]*(?:\s*(?:,|&|and|-)\s*S\s*\d+[A-Za-z0-9]*)*)"
)
_PANEL_OPT = r"(?:[A-Za-z](?:\s*-\s*[A-Za-z])?(?:,\s*[A-Za-z](?![A-Za-z0-9]))*)?"
_ARABIC_NUM = rf"(\d+)(?!\.\d)(?!\s*%){_PANEL_OPT}(?![A-Za-z0-9])"
_ROMAN_NUM = rf"({_ROMAN_PAT})(?![A-Za-z0-9])"
_NUM_BODY = rf"(?:\(\s*(?:{_ARABIC_NUM}|{_ROMAN_NUM})\s*\)|(?:{_ARABIC_NUM}|{_ROMAN_NUM}))"
_FIRST_NUM_RE = re.compile(rf"\s*{_NUM_BODY}")
_NEXT_NUM_RE = re.compile(rf"\s*(?i:(,|&|,?\s+and|-))\s*{_NUM_BODY}")
_ELIFE_SUPP_SUFFIX_RE = re.compile(
    r"(?i)\s*-\s*(?:figure|fig\.?|table)\s+supplement(?:\s+\d+[A-Za-z0-9-]*)?"
)
_LABEL_BRACKET_RE = re.compile(r"^\[([^\[\]\n]+)\]$")

_LEADING_SECTION_NUM_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[IVXLC]+\.)\s+")
_REFERENCES_HEADING_RE = re.compile(r"(?i)^(?:references?|bibliography|literature\s+cited|works\s+cited)$")
_SUPP_HEADING_RE = re.compile(
    r"(?i)^(?:supporting(?:\s+(?:information|materials?|data|files?))?|"
    r"supplementary(?:\s+(?:information|materials?|data|files?))?|"
    r"extended\s+data|appendix(?:\s+[a-z0-9]+)?)$"
)
_ABSTRACT_HEADING_RE = re.compile(r"(?i)^(?:abstract|summary)$")
_RESULTS_HEADING_RE = re.compile(r"(?i)\b(?:results?|findings?)\b")
_PLAIN_RESULTS_HEADING_RE = re.compile(
    r"(?i)^(?:main\s+)?(?:results?|findings?)(?:\s+(?:and|&)\s+discussion)?$"
)
_EXCLUDED_HEADING_RE = re.compile(
    r"(?i)^(?:"
    r"references?|bibliography|literature\s+cited|works\s+cited|"
    r"(?:materials?\s+and\s+|patients?\s+and\s+)?methods?|experimental\s+procedures?|"
    r"star\s+methods?|online\s+methods?|statistical\s+analysis|"
    r"acknowledg(?:e)?ments?|funding|authors?'?\s+contributions?|"
    r"competing\s+interests?|conflicts?\s+of\s+interest|"
    r"ethics(?:\s+statement)?|data\s+availability|code\s+availability|"
    r"supporting(?:\s+(?:information|materials?|data|files?))?|"
    r"supplementary\s+(?:information|materials?|data|files?)|"
    r"abbreviations?"
    r")$"
)
_INTRO_HEADING_RE = re.compile(r"(?i)^(?:abstract|summary|introduction|background)$")
_BODY_INTRO_RE = re.compile(r"(?i)^introduction$")
_BODY_MAIN_RE = re.compile(r"(?i)^main(?:\s+text)?$")
_CONCLUSIONS_HEADING_RE = re.compile(
    r"(?i)^(?:conclusions?(?:\s+(?:and|&)\s+(?:future\s+directions?|outlook|perspectives?))?|concluding\s+remarks?)$"
)
_RESULTS_SUB_SKIP_RE = re.compile(r"(?i)^(?:statistical\s+analysis|summary|background)$")
_CAPTION_TITLE_PREFIX_RE = re.compile(
    r"(?i)^(?:figures?|figs?\.?|tables?|supplementary\s+(?:fig(?:ure)?|table)|extended\s+data\s+(?:fig(?:ure)?|table))\s*(?:\d+|[IVXLC]+|S\d+)\b"
)
_FLOAT_LABEL_HINT_RE = re.compile(
    r"(?i)(?:\b(?:fig(?:ure)?s?|tables?)\b|^(?:extended\s+data|supplementary|appendix|key\s+resources|graphical\s+abstract))"
)
_DISCUSSION_HEADING_RE = re.compile(
    r"(?i)^(?:discussion(?:\s+(?:and|&)\s+conclusions?)?|"
    r"conclusions?(?:\s+(?:and|&)\s+(?:future\s+directions?|outlook|perspectives?))?|"
    r"concluding\s+remarks?|figure\s+legends?|tables?)$"
)

_STAT_PATTERNS = (
    re.compile(
        r"(?i)\b(?:p|p[-_ ]?val(?:ue)?|p[-_ ]?adj(?:usted)?|padj|q[-_ ]?val(?:ue)?|fdr)\s*[<>=≤≥]\s*"
        r"(?:0?\.\d+|\d+(?:\.\d+)?\s*(?:e[+-]?\d+|[×x]\s*10\s*[−-]?\s*\d+))"
    ),
    re.compile(
        r"(?i)(?:\b\d+(?:\.\d+)?\s*-?\s*fold\b|\bfold[- ]change\b|\blog2\s*fc\b|"
        r"\b(?:or|hr|rr|auc|r2|r²)\s*=\s*\d+(?:\.\d+)?|\br\s*=\s*-?0?\.\d+)"
    ),
    re.compile(r"(?i)\bn\s*=\s*\d+\b"),
    re.compile(
        r"(?i)(?:\b\d+(?:\.\d+)?\s*%|\b95%\s*(?:ci|confidence\s+interval)\b|"
        r"\b(?:t|f)\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\)\s*=|"
        r"\b(?:anova|t[- ]test|mann[- ]whitney|wilcoxon|kruskal[- ]wallis|"
        r"fisher'?s?\s+exact|chi[- ]square|pearson|spearman|log[- ]rank|kaplan[- ]meier)\b|"
        r"\bsignificant(?:ly)?\s+(?:higher|lower|increased|decreased|elevated|reduced|"
        r"associated|correlated|enriched|depleted|different)\b)"
    ),
)


def _parse_num_from_match(match: re.Match[str], *, start_group: int, kw_raw: str) -> int | None:
    arabic = match.group(start_group) or match.group(start_group + 2)
    if arabic is not None:
        if len(arabic) > 4:
            return None
        return int(arabic)
    roman = match.group(start_group + 1) or match.group(start_group + 3)
    if roman is None:
        return None
    if roman == "I" and not kw_raw[0].isupper():
        return None
    return _ROMAN_TO_INT.get(roman)


def _extract_mentions_from_line(
    norm: str,
    main_figs: set[int],
    main_tabs: set[int],
    supp_figs: set[str],
    supp_tabs: set[str],
) -> None:
    """Extract canonical main figure/table integers and supplementary labels from one normalized text line."""
    for pm in _PLOS_SUPP_RE.finditer(norm):
        target = supp_tabs if pm.group(2).lower().startswith("table") else supp_figs
        target.add(f"S{pm.group(1)}")

    last_end = 0
    pos = 0
    prev_supp_prefix = False
    while True:
        m = _KW_RE.search(norm, pos)
        if m is None:
            break
        kw_raw = m.group(1)
        kw = kw_raw.lower()
        is_table = kw.startswith("table")
        gap_len = m.start() - last_end
        supp_start = max(last_end, m.start() - 120)
        is_supp_prefix = bool(_SUPP_BEFORE_RE.search(norm, supp_start, m.start())) or (
            prev_supp_prefix and gap_len <= 20 and bool(_SUPP_CONNECTOR_RE.fullmatch(norm, last_end, m.start()))
        )
        kw_end = m.end()

        sm = _SUPP_S_ITEM_RE.match(norm, kw_end)
        if sm:
            target_supp = supp_tabs if is_table else supp_figs
            for snum in re.findall(r"(?i)S\s*\d+", sm.group(1)):
                target_supp.add(re.sub(r"\s+", "", snum.upper()))
            last_end = sm.end()
            pos = last_end
            prev_supp_prefix = is_supp_prefix
            continue

        fm = _FIRST_NUM_RE.match(norm, kw_end)
        if not fm:
            pos = kw_end
            prev_supp_prefix = False
            continue

        first_num = _parse_num_from_match(fm, start_group=1, kw_raw=kw_raw)
        if first_num is None:
            pos = fm.end()
            prev_supp_prefix = False
            continue
        nums = [first_num]
        prev_num = first_num
        cur = fm.end()
        while True:
            nm = _NEXT_NUM_RE.match(norm, cur)
            if not nm:
                break
            conn = nm.group(1).strip()
            nxt_num = _parse_num_from_match(nm, start_group=2, kw_raw=kw_raw)
            if nxt_num is None:
                break
            if conn == "-" and prev_num < nxt_num and nxt_num - prev_num <= _MAX_RANGE_SPAN:
                nums.extend(range(prev_num + 1, nxt_num + 1))
            else:
                nums.append(nxt_num)
            prev_num = nxt_num
            cur = nm.end()

        es = _ELIFE_SUPP_SUFFIX_RE.match(norm, cur)
        if es:
            cur = es.end()
            target_supp = supp_tabs if is_table else supp_figs
            target_supp.add(f"{first_num}-supp")
            last_end = cur
            pos = cur
            prev_supp_prefix = is_supp_prefix
            continue

        valid_nums = [n for n in nums if 1 <= n <= _MAX_MAIN_NUMBER]
        if is_supp_prefix:
            target_supp = supp_tabs if is_table else supp_figs
            for n in valid_nums:
                target_supp.add(f"supp-{n}")
        else:
            target_main = main_tabs if is_table else main_figs
            target_main.update(valid_nums)

        last_end = cur
        pos = cur
        prev_supp_prefix = is_supp_prefix


def extract_paper_figures_and_tables(text: str) -> dict[str, Any]:
    """Extract canonical main figure/table integers and supplementary counts from paper text."""
    bracket_main_figs: set[int] = set()
    bracket_main_tabs: set[int] = set()
    prose_main_figs: set[int] = set()
    prose_main_tabs: set[int] = set()
    supp_figs: set[str] = set()
    supp_tabs: set[str] = set()
    in_references = False
    supp_level: int | None = None

    for raw_block in _blocks(text):
        heading_kind = _classify_heading(raw_block)
        if heading_kind is not None:
            level = _heading_level(raw_block)
            norm_hd = _normalized_heading_text(raw_block)
            if heading_kind == "references":
                in_references = True
                supp_level = None
                continue
            if supp_level is not None and supp_level > 0 and (level == 0 or level > supp_level):
                in_references = False
            else:
                in_references = False
                if _SUPP_HEADING_RE.fullmatch(norm_hd):
                    supp_level = level
                elif heading_kind != "sub" or (supp_level is not None and level <= supp_level):
                    supp_level = None
        if in_references or "\t" in raw_block:
            continue
        norm = normalize_text(raw_block)
        if not norm:
            continue
        bracket = _LABEL_BRACKET_RE.fullmatch(norm)
        target = bracket.group(1) if bracket else norm
        if supp_level is not None:
            tmp_figs: set[int] = set()
            tmp_tabs: set[int] = set()
            tmp_supp_figs: set[str] = set()
            tmp_supp_tabs: set[str] = set()
            _extract_mentions_from_line(target, tmp_figs, tmp_tabs, tmp_supp_figs, tmp_supp_tabs)
            if bracket and (tmp_figs or tmp_tabs) and not tmp_supp_figs and not tmp_supp_tabs:
                supp_level = None
                bracket_main_figs.update(tmp_figs)
                bracket_main_tabs.update(tmp_tabs)
            else:
                supp_figs.update(tmp_supp_figs)
                supp_tabs.update(tmp_supp_tabs)
                supp_figs.update(f"supp-{n}" for n in tmp_figs)
                supp_tabs.update(f"supp-{n}" for n in tmp_tabs)
        elif bracket:
            _extract_mentions_from_line(target, bracket_main_figs, bracket_main_tabs, supp_figs, supp_tabs)
        else:
            _extract_mentions_from_line(target, prose_main_figs, prose_main_tabs, supp_figs, supp_tabs)

    if bracket_main_figs or bracket_main_tabs:
        main_figs = bracket_main_figs
        main_tabs = bracket_main_tabs
    else:
        main_figs = prose_main_figs
        main_tabs = prose_main_tabs

    return {
        "main_figures": sorted(main_figs),
        "main_tables": sorted(main_tabs),
        "supp_figures": sorted(supp_figs),
        "supp_tables": sorted(supp_tabs),
    }


def parse_claim_fig_table_refs(figure_or_table: str | None) -> tuple[set[int], set[int]]:
    """Parse a claim's locator.figure_or_table string into (main_figure_nums, main_table_nums)."""
    if not isinstance(figure_or_table, str) or not figure_or_table.strip():
        return set(), set()
    main_figs: set[int] = set()
    main_tabs: set[int] = set()
    supp_figs: set[str] = set()
    supp_tabs: set[str] = set()
    for clause in re.split(r"[;]", figure_or_table):
        norm = normalize_text(clause)
        if norm:
            _extract_mentions_from_line(norm, main_figs, main_tabs, supp_figs, supp_tabs)
    return main_figs, main_tabs


def _heading_level(block: str) -> int:
    stripped = block.lstrip()
    level = 0
    while level < len(stripped) and stripped[level] == "#":
        level += 1
    return level


def _normalized_heading_text(block: str) -> str:
    clean = re.sub(r"^#+\s*", "", block.strip()).strip().rstrip(":")
    norm_clean = normalize_text(clean)
    return _LEADING_SECTION_NUM_RE.sub("", norm_clean).strip()


def _classify_heading(block: str) -> str | None:
    """Return heading category or None if not a heading."""
    stripped = block.strip()
    is_md = stripped.startswith("#")
    clean = re.sub(r"^#+\s*", "", stripped).strip().rstrip(":")
    if not clean:
        return "intro" if is_md else None
    norm_clean = _normalized_heading_text(block)
    if not norm_clean:
        return "sub" if is_md else None
    if _REFERENCES_HEADING_RE.fullmatch(norm_clean):
        return "references"
    if _EXCLUDED_HEADING_RE.fullmatch(norm_clean):
        return "excluded"
    stripped_emph = norm_clean.lstrip("*_ ").strip()
    if _CAPTION_TITLE_PREFIX_RE.match(stripped_emph):
        return "sub" if is_md else None
    if _PLAIN_RESULTS_HEADING_RE.fullmatch(norm_clean) or (is_md and _RESULTS_HEADING_RE.search(norm_clean)):
        return "results"
    if _INTRO_HEADING_RE.fullmatch(norm_clean):
        return "intro"
    if _DISCUSSION_HEADING_RE.fullmatch(norm_clean):
        return "discussion"
    if is_md:
        return "sub"
    return None


def _is_stat_sentence(sentence: str) -> bool:
    return any(pat.search(sentence) for pat in _STAT_PATTERNS)


def count_paper_words_and_result_stats(text: str) -> tuple[int, int]:
    """Return (approximate_word_count, result_stat_sentences) from paper text."""
    word_count = 0
    all_stat_sents = 0
    results_stat_sents = 0
    has_results_heading = False
    section_state = "body"  # 'body' | 'results' | 'excluded' | 'references' | 'intro' | 'discussion'
    abstract_level: int | None = None
    results_level: int | None = None
    after_float_label = False
    saw_abstract = False
    seen_body_start = False
    saw_conclusions_after_results = False

    for raw_block in _blocks(text):
        norm = normalize_text(raw_block)
        if not norm:
            continue
        heading_kind = _classify_heading(raw_block)
        if heading_kind is not None:
            level = _heading_level(raw_block)
            norm_hd = _normalized_heading_text(raw_block)
            is_caption_title = after_float_label and (
                heading_kind == "sub"
                or (
                    heading_kind == "results"
                    and (not _PLAIN_RESULTS_HEADING_RE.fullmatch(norm_hd) or section_state == "discussion")
                )
            )
            after_float_label = False

            if not is_caption_title:
                if abstract_level is not None and (level == 0 or level > abstract_level):
                    section_state = "intro"
                else:
                    abstract_level = level if (level > 0 and _ABSTRACT_HEADING_RE.fullmatch(norm_hd)) else None
                    if _ABSTRACT_HEADING_RE.fullmatch(norm_hd):
                        saw_abstract = True

                    in_nested_results = results_level is not None and (level == 0 or level > results_level)
                    if not in_nested_results and not seen_body_start and (
                        _BODY_INTRO_RE.fullmatch(norm_hd)
                        or (
                            section_state != "excluded"
                            and (saw_abstract or saw_conclusions_after_results)
                            and _BODY_MAIN_RE.fullmatch(norm_hd)
                        )
                    ):
                        results_stat_sents = 0
                        all_stat_sents = 0
                        has_results_heading = False
                        results_level = None
                        seen_body_start = True
                        saw_conclusions_after_results = False
                        section_state = "intro" if _BODY_INTRO_RE.fullmatch(norm_hd) else "body"
                    elif heading_kind == "references":
                        results_level = None
                        section_state = "references"
                    elif in_nested_results:
                        if heading_kind in ("excluded", "intro", "discussion"):
                            section_state = heading_kind
                        else:
                            section_state = "results"
                    elif results_level is not None and _RESULTS_SUB_SKIP_RE.fullmatch(norm_hd):
                        section_state = heading_kind
                    elif results_level is not None and heading_kind == "sub":
                        section_state = "results"
                    elif heading_kind == "results":
                        if not seen_body_start and saw_conclusions_after_results:
                            results_stat_sents = 0
                            all_stat_sents = 0
                            saw_conclusions_after_results = False
                        has_results_heading = True
                        results_level = level
                        section_state = "results"
                    elif heading_kind in ("excluded", "intro", "discussion"):
                        if has_results_heading and not seen_body_start and _CONCLUSIONS_HEADING_RE.fullmatch(norm_hd):
                            saw_conclusions_after_results = True
                        results_level = None
                        section_state = heading_kind
                    elif heading_kind == "sub" and section_state == "intro":
                        section_state = "body"
                        seen_body_start = True

            if section_state != "references":
                clean_hd = re.sub(r"^#+\s*", "", norm).strip()
                if clean_hd:
                    word_count += len(clean_hd.split())
            continue

        bracket = _LABEL_BRACKET_RE.fullmatch(norm)
        after_float_label = bool(bracket and _FLOAT_LABEL_HINT_RE.search(bracket.group(1)))

        if section_state == "references":
            continue

        word_count += len(norm.split())
        if "\t" in raw_block or section_state in ("excluded", "intro", "discussion"):
            continue

        for sent in re.split(r"(?<=[.!?])\s+", norm):
            if _is_stat_sentence(sent):
                if section_state == "results":
                    results_stat_sents += 1
                else:
                    all_stat_sents += 1

    stat_count = results_stat_sents if has_results_heading else (results_stat_sents + all_stat_sents)
    return word_count, stat_count


def _iter_entry_claims(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect biological and method_performance claims from either raw or normalised entry dicts."""
    items: list[dict[str, Any]] = []
    claims_section = entry.get("claims")
    if isinstance(claims_section, dict):
        for key in ("claims", "method_performance_claims"):
            seq = claims_section.get(key)
            if isinstance(seq, list):
                items.extend(c for c in seq if isinstance(c, dict))
    elif isinstance(claims_section, list):
        items.extend(c for c in claims_section if isinstance(c, dict))
    top_mp = entry.get("method_performance_claims")
    if isinstance(top_mp, list):
        items.extend(c for c in top_mp if isinstance(c, dict))
    return items


def _format_num_list(nums: list[int]) -> str:
    return ", ".join(str(n) for n in nums)


def check_completeness(entry: dict[str, Any], text: str | None) -> dict[str, Any]:
    """Compute completeness metrics and advisory sparse_flag for an entry against paper text."""
    if text is None or not isinstance(text, str) or not text.strip():
        return {"status": "not_checked"}

    extracted = extract_paper_figures_and_tables(text)
    main_figures: list[int] = extracted["main_figures"]
    main_tables: list[int] = extracted["main_tables"]
    supp_figures: list[str] = extracted["supp_figures"]
    supp_tables: list[str] = extracted["supp_tables"]

    word_count, result_stat_sentences = count_paper_words_and_result_stats(text)

    claims = _iter_entry_claims(entry)
    n_claims = len(claims)
    covered_figs: set[int] = set()
    covered_tabs: set[int] = set()
    for claim in claims:
        source = claim.get("stored") if ("locator" not in claim and isinstance(claim.get("stored"), dict)) else claim
        locator = source.get("locator") if isinstance(source, dict) else None
        fot = locator.get("figure_or_table") if isinstance(locator, dict) else None
        c_figs, c_tabs = parse_claim_fig_table_refs(fot)
        covered_figs.update(c_figs)
        covered_tabs.update(c_tabs)

    n_figures = len(main_figures)
    n_tables = len(main_tables)
    uncovered_figures = [n for n in main_figures if n not in covered_figs]
    uncovered_tables = [n for n in main_tables if n not in covered_tabs]
    claims_per_figure = round(n_claims / n_figures, 2) if n_figures > 0 else None

    reasons: list[str] = []
    if n_figures >= 3 and (2 * n_claims) < (3 * n_figures):
        reasons.append(
            f"entry reports {n_claims} claim(s) across {n_figures} main figure(s) "
            f"({claims_per_figure:.2f} claims/figure, below 1.50)"
        )
    if word_count >= 4000 and n_claims < 4:
        reasons.append(
            f"entry reports only {n_claims} claim(s) for an approximately {word_count}-word paper"
        )
    if (n_figures + n_tables) >= 5 and n_claims < 4:
        reasons.append(
            f"entry reports only {n_claims} claim(s) for {n_figures} main figure(s) and {n_tables} main table(s)"
        )
    if result_stat_sentences >= 20 and n_claims < 4:
        reasons.append(
            f"entry reports only {n_claims} claim(s) across {result_stat_sentences} quantitative/statistical result sentence(s)"
        )

    sparse_flag = bool(reasons)
    if sparse_flag:
        if uncovered_figures:
            reasons.append(f"uncovered main figure(s): {_format_num_list(uncovered_figures)}")
        if uncovered_tables:
            reasons.append(f"uncovered main table(s): {_format_num_list(uncovered_tables)}")

    severe_sparse_flag = (
        n_figures >= 3
        and claims_per_figure is not None
        and claims_per_figure < 1.0
        and word_count >= 2500
        and len(uncovered_figures) >= 1
    )

    return {
        "status": "checked",
        "n_claims": n_claims,
        "n_figures": n_figures,
        "n_tables": n_tables,
        "n_supplementary_figures": len(supp_figures),
        "n_supplementary_tables": len(supp_tables),
        "main_figures": main_figures,
        "main_tables": main_tables,
        "covered_figures": sorted(covered_figs),
        "covered_tables": sorted(covered_tabs),
        "uncovered_figures": uncovered_figures,
        "uncovered_tables": uncovered_tables,
        "claims_per_figure": claims_per_figure,
        "word_count": word_count,
        "result_stat_sentences": result_stat_sentences,
        "sparse_flag": sparse_flag,
        "severe_sparse_flag": severe_sparse_flag,
        "reasons": reasons,
    }
