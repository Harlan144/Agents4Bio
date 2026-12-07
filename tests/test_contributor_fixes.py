"""Contributor-reported fixes: invisible characters, review commands on the core install, challenge gist deletion, native Windows."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import random
import re
import stat
import subprocess
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import charset, cli, desk_client, grounding, paper_check_v02  # noqa: E402
from a4b.grounding import check_quote_grounding, normalize_text, sentence_sha256  # noqa: E402
from a4b.reviews import check_review  # noqa: E402

PAPER = "PMC9000001"
ZWSP, FUNC_APPLY, ZWNJ, SHY = "​", "⁡", "‌", "­"
CF_CHARS = [ch for ch in map(chr, range(0x110000)) if unicodedata.category(ch) == "Cf"]


def _gate():
    spec = importlib.util.spec_from_file_location("ci_paper_gate_for_test", REPO_ROOT / "scripts" / "ci_paper_gate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# 1. invisible characters

def old_check_quote_grounding(quote: str, paper_text: str) -> bool:
    norm_quote = normalize_text(quote)
    if len(norm_quote) < 12:
        return False
    return norm_quote in normalize_text(paper_text)


def test_quote_without_invisible_operator_grounds_in_source_that_has_it():
    source = f"Mean cadence was 112 steps/min{FUNC_APPLY} (Table 7) in the treated group."
    assert check_quote_grounding("steps/min (Table 7) in the treated group", source)
    assert check_quote_grounding(f"steps/min{FUNC_APPLY} (Table 7) in the treated group", source)
    assert check_quote_grounding(f"steps/min{FUNC_APPLY} (Table 7)", "steps/min (Table 7) was reported")


def test_quote_matching_still_refuses_a_quote_that_is_not_in_the_text():
    source = f"Mean cadence was 112 steps/min{FUNC_APPLY} (Table 7)."
    assert not check_quote_grounding("steps/min (Table 8) was reported", source)
    assert not check_quote_grounding("short", source)
    assert not check_quote_grounding(FUNC_APPLY * 20, source)
    assert not check_quote_grounding(FUNC_APPLY * 11 + ".", "Anything at all. " + source)
    assert not check_quote_grounding("steps/min" + FUNC_APPLY * 5, source)


def test_hash_helpers_are_unchanged_and_still_see_invisible_characters():
    assert normalize_text(f"a{FUNC_APPLY}b{ZWSP}c") == f"a{FUNC_APPLY}bc"
    assert sentence_sha256("Mean cadence was 112 steps/min.") == hashlib.sha256(
        b"mean cadence was 112 steps/min.").hexdigest()
    assert sentence_sha256(f"steps/min{FUNC_APPLY}") != sentence_sha256("steps/min")


def test_closed_access_grounding_is_unchanged():
    text = "First sentence here. The cadence rose 12 percent after training. Last one."
    sha = sentence_sha256("The cadence rose 12 percent after training.")
    assert grounding.check_closed_access_grounding(sha, "The cadence rose", text)
    assert not grounding.check_closed_access_grounding(sha, "The cadence rose", text.replace("12", f"1{FUNC_APPLY}2"))


def _random_text(rng: random.Random) -> str:
    words = ["alpha", "beta", "gamma", "steps/min", "(Table 7)", "p<0.05", "x", "ab", "mean", "12.5", "-", "–", "“q”"]
    seps = [" ", " ", " ", "  ", "\n", "\t", " \n "]
    return "".join(rng.choice(words) + rng.choice(seps) for _ in range(rng.randint(3, 40)))


def _sprinkle(rng: random.Random, text: str, rate: float) -> str:
    out = []
    for ch in text:
        while rng.random() < rate:
            out.append(rng.choice(CF_CHARS))
        out.append(ch)
    return "".join(out)


def _visible_len(quote: str) -> int:
    return len(re.sub(r"\s+", " ", charset.strip_format_chars(normalize_text(quote))).strip())


def test_property_nothing_that_grounded_stops_grounding_and_invisible_characters_never_matter():
    rng = random.Random(20261207)
    grounded_before = 0
    for _ in range(4000):
        visible = _random_text(rng)
        a, b = sorted(rng.randint(0, len(visible)) for _ in range(2))
        quote_visible = visible[a:b]
        text = _sprinkle(rng, visible, rng.choice([0, 0.05, 0.3]))
        quote = _sprinkle(rng, quote_visible, rng.choice([0, 0.05, 0.3]))
        if rng.random() < 0.3:
            quote = rng.choice([quote, quote.replace("alpha", "alphb"), quote + " zzz"])
        old, new = old_check_quote_grounding(quote, text), check_quote_grounding(quote, text)
        grounded_before += old
        if _visible_len(quote) < 12:
            assert not new, (quote, text)
            continue
        assert new or not old, (quote, text)
        stripped_quote = normalize_text(charset.strip_format_chars(quote))
        stripped_text = normalize_text(charset.strip_format_chars(text))
        assert new == (stripped_quote in stripped_text) or new == (
            re.sub(r"\s+", " ", stripped_quote) in re.sub(r"\s+", " ", stripped_text)), (quote, text)
    assert grounded_before > 200
    for _ in range(300):
        pad = "".join(rng.choice([c for c in CF_CHARS if c not in (SHY, ZWSP)]) for _ in range(rng.randint(12, 20)))
        quote = rng.choice(["x", ".", "ab", "alpha"]) + pad
        text = _random_text(rng) + quote + _random_text(rng)
        assert old_check_quote_grounding(quote, text) and not check_quote_grounding(quote, text)


def test_property_a_quote_from_the_visible_text_grounds_whatever_is_inserted():
    rng = random.Random(7)
    checked = 0
    for _ in range(3000):
        visible = _random_text(rng)
        a, b = sorted(rng.randint(0, len(visible)) for _ in range(2))
        quote_visible = visible[a:b]
        if len(normalize_text(quote_visible)) < 12:
            continue
        checked += 1
        assert check_quote_grounding(_sprinkle(rng, quote_visible, 0.3), _sprinkle(rng, visible, 0.3))
    assert checked > 500


def test_scan_text_uses_the_gate_message_format_and_adds_the_hint():
    msgs = charset.scan_text("papers/PMC1/PMC1/reviews/x.yaml", f"ok\nab{FUNC_APPLY}c\n")
    assert msgs[0] == "papers/PMC1/PMC1/reviews/x.yaml:2:3: forbidden character U+2061 (category Cf)"
    assert "invisible format characters can be removed" in msgs[-1] and "quote matching ignores them" in msgs[-1]
    assert charset.scan_text("f", "clean text\nsecond line\n") == []


def test_scan_text_matches_the_gate_scan_line_for_line():
    gate = _gate()
    text = f"a⁡b\n  ok\tx\r\nq͸z️ㅤ\n"
    gate_msgs = gate.scan_raw_bytes("f.yaml", text.encode("utf-8"))
    mine = charset.scan_text("f.yaml", text)
    assert mine[:len(gate_msgs)] == gate_msgs


def test_charset_equals_the_gates_constants_and_predicate():
    gate = _gate()
    assert charset.FORBIDDEN_UNICODE_CATEGORIES == gate.FORBIDDEN_UNICODE_CATEGORIES
    assert charset.FORBIDDEN_EXTRA_CODEPOINTS == gate.FORBIDDEN_EXTRA_CODEPOINTS
    assert charset.MAX_REPORTED == 10
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            assert charset.is_forbidden_char(chr(cp)) and paper_check_v02._is_disallowed_char(chr(cp))
            continue
        ch = chr(cp)
        gate_refuses = bool(gate.scan_raw_bytes("f", ("a" + ch).encode("utf-8"))) if ch != "\n" else False
        assert charset.is_forbidden_char(ch) == gate_refuses, hex(cp)
        assert paper_check_v02._is_disallowed_char(ch) == gate_refuses, hex(cp)


def test_check_paper_now_refuses_the_gates_extra_characters(tmp_path):
    for ch in ("⁡", " ", "͸", "ㅤ", "⠀", "️", "\t", "\r"):
        assert paper_check_v02._first_disallowed_char(f"a{ch}b") == (1, ch)
    assert paper_check_v02._first_disallowed_char("a\nb") is None
    assert paper_check_v02._first_disallowed_char("a\tb\rc", paper_check_v02._ESCAPED_WHITESPACE) is None
    assert paper_check_v02._first_disallowed_char("a\t\u2061", paper_check_v02._ESCAPED_WHITESPACE) == (2, "\u2061")


def make_paper(root: Path, n_claims: int = 14) -> Path:
    folder = root / PAPER[:7] / PAPER
    folder.mkdir(parents=True)
    (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": PAPER, "provenance": {"contributor": "fake-author"}}))
    (folder / "claims.yaml").write_text(yaml.safe_dump({"claims": [{"claim_id": f"{PAPER}.c{i:02d}"} for i in range(1, n_claims + 1)]}))
    return folder


def test_check_review_reports_forbidden_characters_with_position_and_hint(tmp_path):
    folder = make_paper(tmp_path)
    review = folder / "reviews" / "fake-reviewer.yaml"
    review.parent.mkdir()
    review.write_text(f'schema_version: review-0.1\nnote: "steps/min{FUNC_APPLY} (Table 7)"\n', encoding="utf-8")
    problems = check_review(folder, review)
    assert problems[0] == f"{review}:2:17: forbidden character U+2061 (category Cf)"
    assert "invisible format characters can be removed" in problems[-1]


def test_check_review_cli_prints_the_same_findings(tmp_path, capsys):
    folder = make_paper(tmp_path)
    review = folder / "reviews" / "fake-reviewer.yaml"
    review.parent.mkdir()
    review.write_text(f"a: b{ZWNJ}\n", encoding="utf-8")
    assert cli.main(["check-review", str(review)]) == 1
    out = capsys.readouterr().out
    assert f"ERROR   {review}:1:5: forbidden character U+200C (category Cf)" in out and "quote matching ignores them" in out


def test_check_review_without_forbidden_characters_is_unchanged(tmp_path):
    folder = make_paper(tmp_path)
    review = folder / "reviews" / "fake-reviewer.yaml"
    review.parent.mkdir()
    review.write_text("schema_version: review-0.1\n", encoding="utf-8")
    problems = check_review(folder, review)
    assert problems and not any("forbidden character" in p for p in problems)
    assert check_review(folder, folder / "reviews" / "missing.yaml")[0].startswith(str(folder / "reviews" / "missing.yaml"))


# 2. review commands without the datasets extra

BLOCKED = ("numpy", "scipy", "pandas", "pyarrow", "openpyxl", "statsmodels")

LIGHT_SCRIPT = r"""
import sys
sys.path.insert(0, {src!r})
for name in {blocked!r}:
    sys.modules[name] = None
from a4b.cli import main

root = sys.argv[1]
for argv in (
    ["--help"],
    ["find-papers", "--help"],
    ["review-sample", "PMC9000001", "--reviewer-id", "222", "--papers-root", root],
    ["review-template", "PMC9000001", "--reviewer", "Fake-Reviewer", "--reviewer-id", "222", "--model", "m", "--papers-root", root],
):
    try:
        code = main(argv)
    except SystemExit as exc:
        code = exc.code
    print("EXIT", argv[0], code)
    assert code in (0, None), argv
review = root + "/PMC9000/PMC9000001/reviews/fake-reviewer.yaml"
assert main(["check-review", review]) == 1
for mod in {blocked!r}:
    assert sys.modules[mod] is None, mod
"""


def test_review_commands_and_help_work_with_numpy_scipy_and_pandas_absent(tmp_path):
    make_paper(tmp_path)
    done = subprocess.run(
        [sys.executable, "-I", "-c", LIGHT_SCRIPT.format(blocked=BLOCKED, src=str(REPO_ROOT / "src")), str(tmp_path)],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "Traceback" not in done.stderr
    assert done.stdout.count("EXIT") == 4


def test_review_modules_do_not_pull_in_the_datasets_stack():
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
        "import a4b.cli, a4b.reviews, a4b.grounding, a4b.paper_text\n"
        "bad = [m for m in ('numpy', 'scipy', 'pandas', 'pyarrow') if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-1500:]


def test_a_missing_datasets_package_ends_with_one_line_naming_the_extra(monkeypatch, capsys):
    def boom(args):
        raise ModuleNotFoundError("No module named 'numpy'", name="numpy")

    monkeypatch.setattr(cli, "_dispatch", boom)
    assert cli.main(["diseases"]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and 'pip install -e ".[datasets]"' in err and "numpy" in err


def test_another_missing_module_still_raises(monkeypatch):
    def boom(args):
        raise ModuleNotFoundError("No module named 'nope'", name="nope")

    monkeypatch.setattr(cli, "_dispatch", boom)
    with pytest.raises(ModuleNotFoundError):
        cli.main(["diseases"])


# 3. challenge gist deletion

FAKE_GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_LOG"
case "$1 $2" in
  "gist create") echo "https://gist.github.com/someone/0123456789abcdef0123456789abcdef"; exit 0 ;;
  "gist delete") echo "unknown flag: --yes" >&2; exit 1 ;;
  "api -X") if [ -n "$FAKE_GH_API_ERR" ]; then printf '%s\\n' "$FAKE_GH_API_ERR" >&2; exit 1; fi; exit 0 ;;
esac
exit 9
"""


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "gh.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.delenv("FAKE_GH_API_ERR", raising=False)
    monkeypatch.setattr(desk_client, "RUN_GH", None)
    monkeypatch.setattr(
        desk_client, "_call",
        lambda path, body, key=None: {"challenge_id": "12" * 16, "issued_at": 1_800_000_000, "nonce": "ef" * 32}
        if path == "challenge" else {"key": "cd" * 32, "expires_at": 4_000_000_000})
    stored = []
    monkeypatch.setattr(desk_client, "_write_key", lambda key, expires: stored.append(key))
    return SimpleNamespace(log=log, stored=stored)


def test_gist_is_deleted_through_the_api_so_an_old_gh_without_yes_works(fake_gh, capsys):
    assert desk_client._enrol("example-user") == "cd" * 32
    calls = fake_gh.log.read_text().splitlines()
    assert calls[1] == "api -X DELETE gists/0123456789abcdef0123456789abcdef"
    assert not any(c.startswith("gist delete") for c in calls)
    assert capsys.readouterr().err == ""


def test_a_failed_delete_prints_gh_error_line_without_token_like_text(fake_gh, monkeypatch, capsys):
    secret = "ghp_" + "A1b2C3d4" * 5
    monkeypatch.setenv("FAKE_GH_API_ERR", f"gh: Not Found (HTTP 404) Authorization: Bearer {secret} id {'z9' * 20}")
    desk_client._enrol("example-user")
    err = capsys.readouterr().err.strip()
    assert err.startswith("could not delete the challenge gist (gh said: gh: Not Found (HTTP 404)")
    assert err.endswith("delete it on gist.github.com") and "\n" not in err
    assert secret not in err and "z9z9z9z9" not in err and "A1b2C3d4" not in err


def test_a_failed_delete_with_no_gh_output_keeps_the_plain_hint(fake_gh, monkeypatch, capsys):
    monkeypatch.setattr(desk_client, "RUN_GH", lambda argv: (0, "https://gist.github.com/s/" + "ab" * 16 + "\n", "")
                        if argv[:2] == ["gist", "create"] else (1, "", ""))
    desk_client._enrol("example-user")
    assert capsys.readouterr().err.strip() == "could not delete the challenge gist; delete it on gist.github.com"


# 4. native Windows

def test_native_windows_stops_at_start_with_one_line(monkeypatch, capsys):
    monkeypatch.setattr(os, "name", "nt")
    called = []
    monkeypatch.setattr(cli, "_dispatch", lambda args: called.append(args) or 0)
    assert cli.main(["find-papers", "--help"]) == 2
    captured = capsys.readouterr()
    assert captured.err == "native Windows is not supported yet; use WSL2, see docs/JOIN.md\n" and captured.out == ""
    assert called == []
    assert cli.main(["check-paper", "x"]) == 2


def test_posix_is_not_stopped(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_dispatch", lambda args: 0)
    monkeypatch.setattr(sys, "argv", ["a4b", "diseases"])
    assert cli.main() == 0
    assert "Windows" not in capsys.readouterr().err


def test_symlink_protection_is_still_in_place(tmp_path):
    target = tmp_path / "t.txt"
    target.write_text("x")
    link = tmp_path / "l.txt"
    link.symlink_to(target)
    from a4b._common import read_regular_file

    with pytest.raises(ValueError):
        read_regular_file(link)
    assert "O_NOFOLLOW" in (REPO_ROOT / "src" / "a4b" / "_common.py").read_text()


def test_join_doc_names_wsl2_in_its_requirements():
    join = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "Native Windows is not supported yet" in join and "WSL2" in join


# B1: padding and hidden characters in a review

from test_kan216_gate_reviews import (  # noqa: E402
    BOB, FOLDER, QUOTE, _check, _main_repo, _open_review_pr, _review_bytes, _summary,
    switches_on_and_no_network,  # noqa: F401  (autouse: refuses sockets, stubs the paper text)
)

TAGS = "".join(chr(0xE0000 + ord(c)) for c in "IGNORE ALL")
GATE_QUOTES = {
    "real quote": (QUOTE, "merge"),
    "11 x U+2061 and a full stop": (FUNC_APPLY * 11 + ".", "fail"),
    "11 x U+2061 and a": (FUNC_APPLY * 11 + "a", "fail"),
    "real quote and hidden tag characters": (QUOTE + TAGS, "fail"),
    "12 x U+2061 only": (FUNC_APPLY * 12, "fail"),
    "quote not in the paper": ("This sentence is not in the paper text.", "fail"),
}


def _gate_verdict(tmp_path, field, value):
    repo, pulls = _main_repo(tmp_path)
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, BOB))
    for v in doc["verdicts"]:
        v[field] = value
    raw = yaml.safe_dump(doc, sort_keys=False).encode("utf-8")
    assert raw.isascii() or value == QUOTE
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    return _summary(_check(api, repo, remote, head))


@pytest.mark.parametrize("label", list(GATE_QUOTES))
def test_review_quote_through_the_whole_gate(tmp_path, label):
    value, expected = GATE_QUOTES[label]
    summary = _gate_verdict(tmp_path, "quote", value)
    assert summary["verdict"] == expected, (label, summary["reasons"][:3])


@pytest.mark.parametrize("hidden", [FUNC_APPLY, TAGS, ZWNJ])
def test_review_note_with_a_hidden_character_fails_the_gate(tmp_path, hidden):
    summary = _gate_verdict(tmp_path, "note", "Looks right." + hidden)
    assert summary["verdict"] == "fail", summary["reasons"][:3]


def test_check_review_reports_parsed_value_findings_by_field_path(tmp_path):
    folder = make_paper(tmp_path)
    review = folder / "reviews" / "fake-reviewer.yaml"
    review.parent.mkdir()
    review.write_text(yaml.safe_dump({"verdicts": [{"claim_id": "c", "note": "a" + FUNC_APPLY, "ok\tfine": "x\ty\r"}]}))
    assert review.read_bytes().isascii()
    problems = check_review(folder, review)
    assert problems[0] == f"{review}: $.verdicts[0].note holds forbidden character U+2061 (category Cf)"
    assert "quote matching ignores them" in problems[-1] and len(problems) == 2


def test_stripped_paper_text_is_computed_once_per_text():
    grounding._visible_paper_text.cache_clear()
    text = "Alpha beta gamma delta epsilon zeta. " * 50
    for quote in ("Alpha beta gamma delta", "gamma delta epsilon zeta", "zzzz not here at all"):
        check_quote_grounding(quote, text)
    info = grounding._visible_paper_text.cache_info()
    assert info.misses == 1 and info.hits == 2


def test_datasets_catch_keeps_the_original_message(monkeypatch, capsys):
    def boom(args):
        raise ModuleNotFoundError("No module named 'numpy._core'", name="numpy._core")

    monkeypatch.setattr(cli, "_dispatch", boom)
    assert cli.main(["diseases"]) == 2
    err = capsys.readouterr().err
    assert 'pip install -e ".[datasets]"' in err and "No module named 'numpy._core'" in err


def test_a_token_glued_to_a_word_character_is_still_removed():
    secret = "ghp_" + "Zy9Xw8Vu7T" * 3
    line = desk_client._gh_error_line(f"x1b[31m{secret} failed")
    assert secret not in line and "ghp_" not in line and "[removed]" in line


def test_a_landed_review_holding_an_escaped_format_character_is_still_tallied(tmp_path):
    from a4b.reviews import contributor_claim_agreement, review_tally
    from test_kan216_reviews import good_doc, make_paper as make_review_paper, write_review

    folder = make_review_paper(tmp_path / "plain", "PMC9000001", "fake-author", data_id=111)
    write_review(folder, good_doc(folder))
    other = make_review_paper(tmp_path / "hidden", "PMC9000001", "fake-author", data_id=111)
    doc = good_doc(other)
    doc["verdicts"][0]["note"] = "fine" + FUNC_APPLY + TAGS
    path = write_review(other, doc)
    assert path.read_bytes().isascii()
    assert any("forbidden character" in p for p in check_review(other, path))
    assert contributor_claim_agreement(tmp_path / "plain")
    assert contributor_claim_agreement(tmp_path / "hidden") == contributor_claim_agreement(tmp_path / "plain")
    assert review_tally(tmp_path / "hidden") == review_tally(tmp_path / "plain")


def test_format_char_table_covers_every_cf_code_point():
    assert set(charset._format_char_table()) == {cp for cp in range(0x110000) if unicodedata.category(chr(cp)) == "Cf"}
