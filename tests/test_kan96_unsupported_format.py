"""KAN-96: unsupported-format handback validation, folded RDS outcome, and handback summary CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from jsonschema import Draft202012Validator
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SCHEMA_PATH = REPO_ROOT / "schema" / "v0.1" / "relay_note.schema.json"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b import check_paper, cli  # noqa: E402
from a4b.relay import (  # noqa: E402
    MAX_RELAY_FILE_BYTES,
    UNSUPPORTED_FORMAT_OUTCOME,
    check_relay_note,
    load_relay_file,
    summarize_relay_handbacks,
)


def _make_note(**overrides: object) -> dict[str, object]:
    note: dict[str, object] = {
        "timestamp": "2026-12-10T00:00:00Z",
        "contributor": "alice-bio",
        "stage": "ADAPTER_DRAFT",
        "outcome": UNSUPPORTED_FORMAT_OUTCOME,
        "verified_facts": {
            "file_ext": ".pzfx",
            "repo_domain": "figshare.com",
            "sample_url": "https://figshare.com/articles/dataset/12345",
        },
        "short_diagnostic": "GraphPad Prism file has no supported SDK reader.",
    }
    note.update(overrides)
    return note


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_relay_schema_folds_rds_and_validates_draft202012() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    outcomes = schema["properties"]["outcome"]["enum"]
    assert "UNSUPPORTED_FORMAT_OR_REPO" in outcomes
    assert "NEEDS_R_RDS_CONVERTER" not in outcomes

    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors(_make_note())) == []
    bad_note = _make_note(verified_facts={"file_ext": ".rds", "repo_domain": "zenodo.org"})
    assert list(validator.iter_errors(bad_note)) != []


@pytest.mark.parametrize(
    ("file_ext", "repo_domain", "sample_url"),
    [
        (".pzfx", "figshare.com", "https://figshare.com/articles/dataset/12345"),
        (".rds", "zenodo.org", "https://zenodo.org/records/123456/files/counts.rds"),
        (".mtx.gz", "ftp.ncbi.nlm.nih.gov", "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE1nnn/GSE1000/suppl/GSE1000_matrix.mtx.gz"),
        (".mztab", "www.ebi.ac.uk", "https://www.ebi.ac.uk/metabolights/MTBLS1/files/assay.mztab"),
        (".mtx.gz", "ncbi.nlm.nih.gov", "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE1nnn/GSE1001/suppl/matrix.mtx.gz"),
    ],
)
def test_check_relay_note_accepts_valid_unsupported_format_notes(
    file_ext: str,
    repo_domain: str,
    sample_url: str,
) -> None:
    note = _make_note(
        verified_facts={
            "file_ext": file_ext,
            "repo_domain": repo_domain,
            "sample_url": sample_url,
            "extra_context": "header check passed",
        }
    )
    assert check_relay_note(note, repo_root=REPO_ROOT) == []


def test_check_relay_note_accepts_other_outcomes_without_format_fields() -> None:
    note = {
        "timestamp": "2026-12-10T00:00:00Z",
        "contributor": "alice-bio",
        "stage": "VERIFY",
        "outcome": "COMPLETED",
    }
    assert check_relay_note(note, repo_root=REPO_ROOT) == []


def test_check_relay_note_rejects_folded_rds_outcome_loudly() -> None:
    note = {
        "timestamp": "2026-12-10T00:00:00Z",
        "contributor": "alice-bio",
        "stage": "ADAPTER_DRAFT",
        "outcome": "NEEDS_R_RDS_CONVERTER",
        "short_diagnostic": "RDS object requires R.",
    }
    errs = check_relay_note(note, repo_root=REPO_ROOT)
    assert errs
    assert any("UNSUPPORTED_FORMAT_OR_REPO" in e for e in errs)
    assert any("NEEDS_R_RDS_CONVERTER" in e for e in errs)


@pytest.mark.parametrize("missing_key", ["file_ext", "repo_domain", "sample_url"])
def test_check_relay_note_fails_when_required_verified_fact_missing(missing_key: str) -> None:
    vf = dict(_make_note()["verified_facts"])  # type: ignore[arg-type]
    del vf[missing_key]
    errs = check_relay_note(_make_note(verified_facts=vf), repo_root=REPO_ROOT)
    assert errs
    assert any(missing_key in e for e in errs)


def test_check_relay_note_fails_when_verified_facts_missing_or_wrong_type() -> None:
    note_no_vf = _make_note()
    del note_no_vf["verified_facts"]
    errs_missing = check_relay_note(note_no_vf, repo_root=REPO_ROOT)
    assert errs_missing and any("verified_facts" in e for e in errs_missing)

    errs_bad_type = check_relay_note(_make_note(verified_facts="bad"), repo_root=REPO_ROOT)
    assert errs_bad_type


@pytest.mark.parametrize(
    ("bad_facts", "expected_fragment"),
    [
        ({"file_ext": "", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/1"}, "file_ext"),
        ({"file_ext": "rds", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/1"}, "file_ext"),
        ({"file_ext": "..rds", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/1"}, "file_ext"),
        ({"file_ext": ".rds/bad", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/1"}, "file_ext"),
        ({"file_ext": " .rds", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/1"}, "file_ext"),
        ({"file_ext": ".rds 1", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/1"}, "file_ext"),
        ({"file_ext": ".rds", "repo_domain": "", "sample_url": "https://zenodo.org/1"}, "repo_domain"),
        ({"file_ext": ".rds", "repo_domain": "https://zenodo.org", "sample_url": "https://zenodo.org/1"}, "repo_domain"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org/records/1", "sample_url": "https://zenodo.org/1"}, "repo_domain"),
        ({"file_ext": ".rds", "repo_domain": "zenodo .org", "sample_url": "https://zenodo.org/1"}, "repo_domain"),
        ({"file_ext": ".rds", "repo_domain": "localhost", "sample_url": "https://zenodo.org/1"}, "repo_domain"),
        ({"file_ext": ".rds", "repo_domain": "192.0.2.1", "sample_url": "https://192.0.2.1/1"}, "repo_domain"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": ""}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "zenodo.org/records/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "file:///etc/passwd"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "http://zenodo.org/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "ftp://zenodo.org/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "gopher://zenodo.org/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://user:pw" + "@" + "zenodo.org/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://user" + "@" + "zenodo.org/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://zenodo.org/records/1 2"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://bad_sub.zenodo.org/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://192.0.2.1/1"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://example.net/copy.rds"}, "sample_url"),
        ({"file_ext": ".rds", "repo_domain": "zenodo.org", "sample_url": "https://evilzenodo.org/copy.rds"}, "sample_url"),
    ],
)
def test_check_relay_note_rejects_malformed_verified_facts(
    bad_facts: dict[str, object],
    expected_fragment: str,
) -> None:
    errs = check_relay_note(_make_note(verified_facts=bad_facts), repo_root=REPO_ROOT)
    assert errs
    assert any(expected_fragment in e for e in errs)


def test_load_relay_file_validates_notes_and_check_paper_refuses_relay_jsonl(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    relay_path = tmp_path / "handbacks" / "PMC0000001" / "relay.jsonl"
    _write_jsonl(relay_path, [_make_note()])
    notes, ok_errs = load_relay_file(relay_path, repo_root=REPO_ROOT)
    assert len(notes) == 1 and ok_errs == []

    bad_note = _make_note(
        verified_facts={"file_ext": ".pzfx", "repo_domain": "figshare.com"}
    )
    _write_jsonl(relay_path, [bad_note])
    _, bad_errs = load_relay_file(relay_path, repo_root=REPO_ROOT)
    assert any("sample_url" in e for e in bad_errs)

    relay_path.write_text("", encoding="utf-8")
    _, empty_errs = load_relay_file(relay_path, repo_root=REPO_ROOT)
    assert any("no relay notes" in e for e in empty_errs)

    pdir = tmp_path / "PMC0000001"
    shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry", pdir)
    _write_jsonl(pdir / "relay.jsonl", [_make_note()])
    rc = check_paper.main([str(pdir), "--no-fetch", "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["result"] == "refused"
    assert any("relay.jsonl" in err["message"] for err in payload["errors"])


def test_load_relay_file_refuses_symlinks_and_bad_json(tmp_path: Path) -> None:
    real = tmp_path / "real.jsonl"
    _write_jsonl(real, [_make_note()])
    link = tmp_path / "relay.jsonl"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        load_relay_file(link, repo_root=REPO_ROOT)

    bad_json = tmp_path / "bad.jsonl"
    bad_json.write_text("{not json\n", encoding="utf-8")
    _, errs = load_relay_file(bad_json, repo_root=REPO_ROOT)
    assert errs and any("invalid JSON" in e for e in errs)

    deep_json = tmp_path / "deep.jsonl"
    deep_json.write_text("[" * 100_000 + "]" * 100_000 + "\n", encoding="utf-8")
    _, deep_errs = load_relay_file(deep_json, repo_root=REPO_ROOT)
    assert deep_errs and any("invalid JSON" in e for e in deep_errs)

    huge_file = tmp_path / "huge.jsonl"
    huge_file.write_bytes(b"a" * (MAX_RELAY_FILE_BYTES + 1))
    with pytest.raises(ValueError, match="exceeding"):
        load_relay_file(huge_file, repo_root=REPO_ROOT)


def test_check_relay_note_rejects_schema_bounds_and_extra_fields() -> None:
    assert check_relay_note(_make_note(extra_key="unexpected"), repo_root=REPO_ROOT)
    assert check_relay_note(_make_note(stage="UNKNOWN_STAGE"), repo_root=REPO_ROOT)
    assert check_relay_note(_make_note(short_diagnostic="x" * 281), repo_root=REPO_ROOT)
    assert check_relay_note(_make_note(contributor="y" * 101), repo_root=REPO_ROOT)
    assert check_relay_note(_make_note(timestamp="t" * 65), repo_root=REPO_ROOT)

    vf_big = dict(_make_note()["verified_facts"])  # type: ignore[arg-type]
    vf_big["notes"] = "z" * 257
    assert check_relay_note(_make_note(verified_facts=vf_big), repo_root=REPO_ROOT)

    vf_nested = dict(_make_note()["verified_facts"])  # type: ignore[arg-type]
    vf_nested["nested"] = {"k": "v"}
    assert check_relay_note(_make_note(verified_facts=vf_nested), repo_root=REPO_ROOT)

    vf_many = dict(_make_note()["verified_facts"])  # type: ignore[arg-type]
    for idx in range(14):
        vf_many[f"k{idx}"] = "ok"
    assert check_relay_note(_make_note(verified_facts=vf_many), repo_root=REPO_ROOT)


def test_summarize_relay_handbacks_refuses_symlinked_subdirectory(tmp_path: Path) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    outside = tmp_path / "outside"
    _write_jsonl(outside / "PMC0001001" / "relay.jsonl", [_make_note()])
    (papers_root / "PMC0001").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        summarize_relay_handbacks(papers_root, repo_root=REPO_ROOT)


def test_handback_summary_counts_blocked_papers_and_cli_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    papers_root = tmp_path / "papers"
    # Paper 1: two .pzfx notes on figshare.com (counts as 1 paper per ext/domain) + COMPLETED
    _write_jsonl(
        papers_root / "PMC0001" / "PMC0001001" / "relay.jsonl",
        [
            _make_note(
                stage="SCOUT",
                verified_facts={
                    "file_ext": ".pzfx",
                    "repo_domain": "figshare.com",
                    "sample_url": "https://figshare.com/files/1",
                },
            ),
            _make_note(
                stage="ADAPTER_DRAFT",
                verified_facts={
                    "file_ext": ".pzfx",
                    "repo_domain": "figshare.com",
                    "sample_url": "https://figshare.com/files/2",
                },
            ),
            {
                "timestamp": "2026-12-10T01:00:00Z",
                "contributor": "bob-bio",
                "stage": "EXTRACT",
                "outcome": "COMPLETED",
            },
        ],
    )
    # Paper 2: .RDS (normalized to .rds) on zenodo.org + .mtx.gz on ncbi.nlm.nih.gov
    _write_jsonl(
        papers_root / "PMC0001" / "PMC0001002" / "relay.jsonl",
        [
            _make_note(
                verified_facts={
                    "file_ext": ".RDS",
                    "repo_domain": "Zenodo.org",
                    "sample_url": "https://zenodo.org/records/1/files/obj.RDS",
                }
            ),
            _make_note(
                verified_facts={
                    "file_ext": ".mtx.gz",
                    "repo_domain": "ncbi.nlm.nih.gov",
                    "sample_url": "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE1nnn/GSE1001/suppl/matrix.mtx.gz",
                }
            ),
        ],
    )
    # Paper 3: .rds on zenodo.org
    _write_jsonl(
        papers_root / "PMC0002" / "PMC0002001" / "relay.jsonl",
        [
            _make_note(
                verified_facts={
                    "file_ext": ".rds",
                    "repo_domain": "zenodo.org",
                    "sample_url": "https://zenodo.org/records/2/files/obj.rds",
                }
            ),
        ],
    )
    # Paper 4: non-format handback only (must not inflate format/repo counts)
    _write_jsonl(
        papers_root / "PMC0003" / "PMC0003001" / "relay.jsonl",
        [
            {
                "timestamp": "2026-12-10T02:00:00Z",
                "contributor": "carol-bio",
                "stage": "ADAPTER_RUN",
                "outcome": "NEEDS_HPC_EXECUTION",
            }
        ],
    )

    summary = summarize_relay_handbacks(papers_root, repo_root=REPO_ROOT)
    assert summary["n_relay_files"] == 4
    assert summary["n_notes"] == 7
    assert summary["n_unsupported_notes"] == 5
    assert summary["n_blocked_papers"] == 3
    assert summary["by_file_ext"] == {".rds": 2, ".mtx.gz": 1, ".pzfx": 1}
    assert summary["by_repo_domain"] == {"zenodo.org": 2, "figshare.com": 1, "ncbi.nlm.nih.gov": 1}

    rc_json = cli.main(["handback-summary", "--papers-root", str(papers_root), "--json"])
    assert rc_json == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload == summary

    rc_text = cli.main(["handback-summary", "--papers-root", str(papers_root)])
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert ".rds: 2" in text_out
    assert ".pzfx: 1" in text_out
    assert "zenodo.org: 2" in text_out
    assert "figshare.com: 1" in text_out

    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SRC_DIR)}
    proc = subprocess.run(
        [sys.executable, "-m", "a4b.cli", "handback-summary", "--papers-root", str(papers_root), "--json"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == summary


def test_handback_summary_empty_dir_and_fail_loud_cases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    empty_papers = tmp_path / "empty_papers"
    empty_papers.mkdir()
    assert cli.main(["handback-summary", "--papers-root", str(empty_papers), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["n_relay_files"], payload["n_blocked_papers"], payload["by_file_ext"], payload["by_repo_domain"]) == (
        0,
        0,
        {},
        {},
    )

    missing_dir = tmp_path / "does_not_exist"
    assert cli.main(["handback-summary", "--papers-root", str(missing_dir)]) == 1
    assert "not a directory" in capsys.readouterr().err

    bad_papers = tmp_path / "bad_papers"
    _write_jsonl(
        bad_papers / "PMC0009" / "PMC0009001" / "relay.jsonl",
        [_make_note(verified_facts={"file_ext": ".pzfx", "repo_domain": "figshare.com"})],
    )
    assert cli.main(["handback-summary", "--papers-root", str(bad_papers)]) == 1
    assert "sample_url" in capsys.readouterr().err


def test_playbooks_and_docs_document_unsupported_format_handback() -> None:
    doc_paths = (
        REPO_ROOT / "docs" / "JOIN.md",
        REPO_ROOT / "docs" / "PROCEDURE.md",
        REPO_ROOT / "docs" / "playbooks" / "curate.md",
        REPO_ROOT / "docs" / "playbooks" / "rerun.md",
        REPO_ROOT / ".agents" / "skills" / "agents4bio-curate" / "SKILL.md",
        REPO_ROOT / ".agents" / "skills" / "agents4bio-rerun" / "SKILL.md",
    )
    for path in doc_paths:
        text = path.read_text(encoding="utf-8")
        assert "UNSUPPORTED_FORMAT_OR_REPO" in text, f"missing UNSUPPORTED_FORMAT_OR_REPO in {path}"
        assert "credited" not in text.lower(), f"unexpected credited handback claim in {path}"
        assert "ad-hoc parser" in text or "custom parser" in text, f"missing no-ad-hoc-parser rule in {path}"
        assert "PR" in text or "issue" in text.lower(), f"missing PR/issue handback target in {path}"
