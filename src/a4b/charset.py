"""The characters entry and review files may not hold, and the format characters quote matching ignores.

`scripts/ci_paper_gate.py` is stdlib-only and keeps its own copy of the constants below;
tests/test_contributor_fixes.py checks that the two agree.
"""

from __future__ import annotations

import functools
import unicodedata

FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})
FORBIDDEN_EXTRA_CODEPOINTS = frozenset({0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800})
MAX_REPORTED = 10

HINT = (
    "invisible format characters can be removed from a quote or text; quote matching ignores them"
)


def is_variation_selector(ch: str) -> bool:
    cp = ord(ch)
    return 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF


def forbidden_kind(ch: str) -> str | None:
    """Why `ch` is refused (a short label), or None when it is allowed. A newline is allowed."""
    if ch == "\n":
        return None
    if is_variation_selector(ch):
        return "variation selector"
    if ord(ch) in FORBIDDEN_EXTRA_CODEPOINTS:
        return "invisible filler"
    cat = unicodedata.category(ch)
    return f"category {cat}" if cat in FORBIDDEN_UNICODE_CATEGORIES else None


def is_forbidden_char(ch: str) -> bool:
    return forbidden_kind(ch) is not None


def scan_text(filename: str, text: str) -> list[str]:
    """One `file:line:col: forbidden character U+XXXX (kind)` message per refused character, as the gate words it,
    at most MAX_REPORTED, followed by the hint when anything was found."""
    problems: list[str] = []
    line, col = 1, 0
    for ch in text:
        if ch == "\n":
            line += 1
            col = 0
            continue
        col += 1
        kind = forbidden_kind(ch)
        if kind is not None:
            problems.append(f"{filename}:{line}:{col}: forbidden character U+{ord(ch):04X} ({kind})")
            if len(problems) >= MAX_REPORTED:
                problems.append(f"{filename}: further forbidden characters omitted")
                break
    if problems:
        problems.append(f"{filename}: {HINT}")
    return problems


def scan_bytes(filename: str, raw: bytes) -> list[str]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{filename}: invalid UTF-8 at byte {exc.start} ({exc.reason})"]
    return scan_text(filename, text)


@functools.cache
def _format_char_table() -> dict[int, None]:
    """Cf code points. Only planes 0-2 and the tag block (plane 14) hold any; a test scans every code point."""
    return {cp: None for cp in (*range(0x30000), *range(0xE0000, 0xE1000)) if unicodedata.category(chr(cp)) == "Cf"}


ESCAPED_WHITESPACE = "\t\r"


def strip_format_chars(text: str) -> str:
    """`text` without its Unicode category Cf characters (zero-width and invisible math operators among them)."""
    return text.translate(_format_char_table())


def scan_parsed_values(doc: object, label: str) -> list[str]:
    """One message per string (value or key) of a parsed document that holds a forbidden character, by field path,
    at most MAX_REPORTED, plus the hint. A tab or carriage return is allowed here: it can only come from a YAML
    escape, which the raw-byte scan never sees."""
    problems: list[str] = []
    stack: list[tuple[object, str]] = [(doc, "$")]
    while stack and len(problems) < MAX_REPORTED:
        val, path = stack.pop()
        if isinstance(val, str):
            bad = next((ch for ch in val if ch not in ESCAPED_WHITESPACE and is_forbidden_char(ch)), None)
            if bad is not None:
                problems.append(
                    f"{label}: {path} holds forbidden character U+{ord(bad):04X} ({forbidden_kind(bad)})")
        elif isinstance(val, dict):
            for key, item in reversed(list(val.items())):
                stack.append((item, f"{path}.{key}"))
                stack.append((key, f"{path} key"))
        elif isinstance(val, list):
            stack.extend((item, f"{path}[{i}]") for i, item in reversed(list(enumerate(val))))
    if problems:
        problems.append(f"{label}: {HINT}")
    return problems
