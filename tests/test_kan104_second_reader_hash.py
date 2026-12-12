"""KAN-104: paywalled/no-text unverified reporting, PDF-vs-HTML canonical hashing, second-reader confirmations, and decoy compatibility."""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from a4b import check_paper, cli, paper_check_v02, paper_text  # noqa: E402
from a4b.confirmations import (  # noqa: E402
    MAX_CONFIRMATION_YAML_BYTES,
    ConfirmationError,
    SelfConfirmationError,
    build_confirmation_record,
    check_confirmation,
    confirmation_planted_check,
    confirmation_task,
    entry_confirmation_verdicts,
    paper_confirmation_verdicts,
    sample_confirmation_claims,
    write_confirmation_record,
)
from a4b.grounding import (  # noqa: E402
    MAX_ANCHOR_WORDS,
    canonical_sentence_sha256,
    canonical_short_anchor,
    canonicalize_sentence,
    normalize_text,
    sentence_locator,
    sentence_sha256,
)
from a4b.registry import Registry  # noqa: E402
from a4b.verification import resolve_papers_verification_statuses  # noqa: E402
from a4b.verify import (  # noqa: E402
    generate_second_reader_pack,
    score_verification_submission,
    verify_second_reader_pack_submission,
)
from ot_synth_fixture import patch_registry_load, with_synth_ot_registry  # noqa: E402

HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("tests must not touch the network")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


def _paywalled_claim(
    claim_id: str,
    sentence: str,
    *,
    gene_label: str = "SYNTH_GENE_A",
    direction: str = "increase",
    predicate: str = "differs_between",
    canonical: bool = True,
) -> dict[str, Any]:
    sha = canonical_sentence_sha256(sentence) if canonical else sentence_sha256(sentence)
    anchor = canonical_short_anchor(sentence)
    return {
        "claim_id": claim_id,
        "subject": {"kind": "rna", "label": gene_label},
        "predicate": predicate,
        "object": {"kind": "disease", "label": "synthetic fixture condition A"},
        "direction": direction,
        "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CTRL"}},
        "context_id": "ctx1",
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {
            "section": "Results",
            "sentence_sha256": sha,
            "short_anchor": anchor,
        },
    }


def _make_paywalled_entry(
    root_dir: Path,
    paper_id: str,
    claims: list[dict[str, Any]],
    *,
    contributor: str = "fake_author_a",
    access_status: str = "closed_access",
    license_name: str | None = None,
    inside_papers_layout: bool = True,
    data_contributor_id: int | None = None,
) -> Path:
    folder = (root_dir / paper_id[:7] / paper_id) if inside_papers_layout else (root_dir / paper_id)
    folder.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE paywalled study for {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Paywalls",
        "access_status": access_status,
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "fake-agent", "model": "fake-model"},
    }
    if license_name is not None:
        paper_doc["license"] = license_name
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
            "cell_type": [],
            "disease_state": {"kind": "disease", "label": "synthetic fixture condition A"},
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    experiments = [
        {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:FAKE_ASSAY",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    (folder / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (folder / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (folder / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    if data_contributor_id is not None:
        (folder / "data.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "data-0.1",
                    "paper_id": paper_id,
                    "a4b_version": "0.1",
                    "data_schema_version": "data-0.1",
                    "registry_version": "2026.12.ensembl-verified-v0.2",
                    "provenance": {
                        "contributor": contributor,
                        "contributor_id": data_contributor_id,
                        "agent": "fake-agent",
                        "model": "fake-model",
                    },
                    "tables": [],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
    return folder


# ------------------------------------------------------------------ 1. Close silent passes


def test_paywalled_and_unfetched_claims_explicitly_unverified_with_counts_and_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000901"
    s1 = "SYNTH_GENE_A expression increased in synthetic fixture condition A."
    s2 = "SYNTH_GENE_B expression decreased in synthetic fixture condition A."
    folder = _make_paywalled_entry(
        papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
    )

    out_unchecked = paper_check_v02.check_entry(folder, fetch=True)
    assert out_unchecked["result"] == "not checked"
    assert out_unchecked["verification_status"] == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }
    assert out_unchecked["unverified_count"] == 2
    assert out_unchecked["unverified_claim_ids"] == [f"{pmcid}.c01", f"{pmcid}.c02"]

    # Local --text FILE passes format/local grounding, yet claims remain explicitly unverified
    local_txt = tmp_path / "local.txt"
    local_txt.write_text(f"## Results\n{s1}\n{s2}\n", encoding="utf-8")
    out_local = paper_check_v02.check_entry(folder, text_file=local_txt, fetch=False)
    assert out_local["result"] == "passed"
    assert out_local["verification_status"] == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }
    assert out_local["unverified_count"] == 2
    assert out_local["unverified_claim_ids"] == [f"{pmcid}.c01", f"{pmcid}.c02"]

    # CLI check-paper text output names the unverified count & claim IDs and JSON matches refuse keys
    rc = check_paper.main([str(folder)])
    assert rc == 2
    stdout_text = capsys.readouterr().out
    assert f"2 unverified claim(s): {pmcid}.c01, {pmcid}.c02" in stdout_text

    assert check_paper.main([str(folder), "--json"]) == 2
    checked_json = json.loads(capsys.readouterr().out)
    assert check_paper.main([str(tmp_path / "missing"), "--json"]) == 1
    refused_json = json.loads(capsys.readouterr().out)
    assert checked_json.keys() == refused_json.keys()

    # free_to_read_no_reuse with --no-fetch also reports explicit unverified count and IDs
    nr_folder = _make_paywalled_entry(
        papers,
        "PMC0000902",
        [_paywalled_claim("PMC0000902.c01", s1)],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    out_nr = paper_check_v02.check_entry(nr_folder, fetch=False)
    assert out_nr["result"] == "not checked"
    assert out_nr["verification_status"] == {"PMC0000902.c01": "unverified"}
    assert out_nr["unverified_count"] == 1
    assert out_nr["unverified_claim_ids"] == ["PMC0000902.c01"]


# ------------------------------------------------------------------ 2. PDF vs HTML canonical normalization


def test_canonical_pdf_vs_html_normalization_produces_identical_hash() -> None:
    html_sentence = (
        'In naive cafe macrophages, "TNF-\u03b1" expression significantly influenced 5 \u00b5M '
        "fibrosis progression (2-fold vs control)."
    )
    pdf_sentence = (
        "In  nai\u0308ve   cafe\u0301\tmac-\nrophages,\u00a0\u201cTNF\u2013\u03b1\u201d "
        "ex\u00adpres\u00adsion signi\ufb01cantly in\ufb02u-\r\nenced 5 \u03bcM "
        "\ufb01bro\u00adsis pro-\ngres\u00adsion (2\u2212fold vs \u0441ontrol)."
    )

    assert canonicalize_sentence(html_sentence) == canonicalize_sentence(pdf_sentence)
    assert canonical_sentence_sha256(html_sentence) == canonical_sentence_sha256(pdf_sentence)
    assert canonical_short_anchor(html_sentence) == canonical_short_anchor(pdf_sentence)

    # Biological Greek letters remain distinct while micro sign U+00B5 folds to Greek mu U+03BC
    assert canonical_sentence_sha256("TNF-\u03b1 rose 2-fold.") != canonical_sentence_sha256("TNF-\u03b2 rose 2-fold.")

    # sentence_locator(..., canonical=True) matches PDF-wrapped text against HTML sentence
    pdf_doc = f"## Results\nLead sentence here. {pdf_sentence} Trailing sentence."
    loc_pdf = sentence_locator(html_sentence, pdf_doc, canonical=True)
    assert loc_pdf is not None
    assert loc_pdf["sentence_sha256"] == canonical_sentence_sha256(html_sentence)

    # Decomposed combining diacritic (Mn) before line-break hyphen joins cleanly (cafe\u0301-\nhouse == cafehouse)
    assert canonicalize_sentence("cafe\u0301-\nhouse") == "cafehouse"
    assert canonical_sentence_sha256("cafe\u0301-\nhouse") == canonical_sentence_sha256("caf\u00e9house")

    # Backwards compatibility: default normalize_text and sentence_sha256(canonical=False) remain unchanged
    assert normalize_text("a\u2061b\u200bc") == "a\u2061bc"
    assert sentence_sha256("steps/min\u2061") != sentence_sha256("steps/min")


# ------------------------------------------------------------------ 3. Second-reader confirmation flow


def test_second_reader_match_mismatch_partial_and_self_rejection(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000903"
    html_s1 = "Inflammation significantly reduced SYNTH_GENE_A in naive kidney macrophages."
    pdf_s1 = "In\ufb02ammation signi\ufb01cantly re-\nduced SYNTH_GENE_A in nai\u0308ve kid-\nney mac\u00adrophages."
    html_s2 = "SYNTH_GENE_B increased 3-fold in treated donors."

    folder = _make_paywalled_entry(
        papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", html_s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", html_s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="Author-Alice",
        data_contributor_id=101,
    )

    # Same contributor rejected cleanly (by login case-insensitively and by contributor_id under another handle)
    with pytest.raises(SelfConfirmationError, match="self-confirmation rejected"):
        build_confirmation_record(
            folder,
            reviewer="author-alice",
            reviewer_id=999,
            model="fake-model",
            items=[{"claim_id": f"{pmcid}.c01", "sentence": pdf_s1}],
        )
    with pytest.raises(SelfConfirmationError, match="reviewer_id 101"):
        build_confirmation_record(
            folder,
            reviewer="alice-alt-handle",
            reviewer_id=101,
            model="fake-model",
            items=[{"claim_id": f"{pmcid}.c01", "sentence": pdf_s1}],
        )
    # Also rejected when contributor_id is passed explicitly without data.yaml
    (folder / "data.yaml").unlink()
    with pytest.raises(SelfConfirmationError, match="reviewer_id 101"):
        build_confirmation_record(
            folder,
            reviewer="alice-alt-handle",
            reviewer_id=101,
            model="fake-model",
            items=[{"claim_id": f"{pmcid}.c01", "sentence": pdf_s1}],
            contributor_id=101,
        )

    # Second reader Bob confirms c01 from PDF copy (matches HTML hash) and leaves c02 cannot_check -> c01 reader_verified, c02 unverified
    bob_doc = build_confirmation_record(
        folder,
        reviewer="bob-reader",
        reviewer_id=202,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": pdf_s1},
            {"claim_id": f"{pmcid}.c02", "status": "cannot_check", "note": "Figure-only sentence unavailable."},
        ],
        include_planted_rejection=True,
    )
    bob_path = write_confirmation_record(folder, bob_doc, require_task_coverage=True)
    assert check_confirmation(folder, bob_path) == []

    statuses_partial = resolve_papers_verification_statuses(papers)
    assert statuses_partial == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "unverified",
    }
    check_partial = paper_check_v02.check_entry(folder, fetch=False)
    assert check_partial["verification_status"] == statuses_partial
    assert check_partial["unverified_count"] == 1
    assert check_partial["unverified_claim_ids"] == [f"{pmcid}.c02"]

    # Second reader Carol submits a mismatched hash for c02 and matches c01 -> c02 becomes disputed
    carol_doc = build_confirmation_record(
        folder,
        reviewer="carol-reader",
        reviewer_id=303,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": pdf_s1},
            {"claim_id": f"{pmcid}.c02", "sentence": "SYNTH_GENE_B decreased 3-fold in treated donors."},
        ],
        include_planted_rejection=True,
    )
    write_confirmation_record(folder, carol_doc, require_task_coverage=True)

    statuses_disputed = resolve_papers_verification_statuses(papers)
    assert statuses_disputed == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "disputed",
    }
    check_disputed = paper_check_v02.check_entry(folder, fetch=False)
    assert check_disputed["verification_status"] == statuses_disputed
    assert check_disputed["unverified_count"] == 0
    assert check_disputed["unverified_claim_ids"] == []


def test_confirmation_enforces_kan268_bounds_and_staleness_and_self_check_on_disk(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000904"
    s1 = "SYNTH_GENE_A expression increased significantly in treated kidney tissue."
    folder = _make_paywalled_entry(papers, pmcid, [_paywalled_claim(f"{pmcid}.c01", s1)], contributor="alice")

    # Over-long anchor (>8 words) and quote field are refused
    with pytest.raises(ConfirmationError, match="short_anchor"):
        build_confirmation_record(
            folder,
            reviewer="bob",
            reviewer_id=202,
            model="fake-model",
            items=[
                {
                    "claim_id": f"{pmcid}.c01",
                    "sentence_sha256": canonical_sentence_sha256(s1),
                    "short_anchor": "one two three four five six seven eight nine",
                }
            ],
        )

    valid_doc = build_confirmation_record(
        folder,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}],
        include_planted_rejection=True,
    )
    cpath = write_confirmation_record(folder, valid_doc, require_task_coverage=True)
    assert resolve_papers_verification_statuses(papers) == {f"{pmcid}.c01": "reader_verified"}

    # Comment-only edit on claims.yaml preserves content hash and keeps reader_verified
    (folder / "claims.yaml").write_text(
        (folder / "claims.yaml").read_text(encoding="utf-8") + "# harmless comment\n",
        encoding="utf-8",
    )
    assert resolve_papers_verification_statuses(papers) == {f"{pmcid}.c01": "reader_verified"}

    # Substantive edit on claims.yaml invalidates stale confirmation back to unverified
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "Edited claim after confirmation"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    assert resolve_papers_verification_statuses(papers) == {f"{pmcid}.c01": "unverified"}
    cpath.unlink()

    # Hand-crafted self-confirmation on disk is caught and refused by paper_check_v02 and paper_confirmation_verdicts
    bad_doc = copy_doc_with_reviewer(valid_doc, "alice", 101)
    cdir = folder / "confirmations"
    cdir.mkdir(exist_ok=True)
    (cdir / "alice.yaml").write_text(yaml.safe_dump(bad_doc, sort_keys=False), encoding="utf-8")
    out_refused = paper_check_v02.check_entry(folder, fetch=False)
    assert out_refused["result"] == "refused"
    assert any(e["kind"] == "CONFIRMATION" and "self-confirmation" in e["message"] for e in out_refused["errors"])
    with pytest.raises(ConfirmationError, match="self-confirmation"):
        paper_confirmation_verdicts(papers)

    # Quote field injected manually into confirmation file is refused by schema
    (cdir / "alice.yaml").unlink()
    quote_doc = copy_doc_with_reviewer(valid_doc, "bob", 202)
    quote_doc["confirmations"][0]["quote"] = s1
    (cdir / "bob.yaml").write_text(yaml.safe_dump(quote_doc, sort_keys=False), encoding="utf-8")
    assert any("Additional properties are not allowed" in err or "quote" in err for err in check_confirmation(folder, cdir / "bob.yaml"))


def copy_doc_with_reviewer(doc: dict[str, Any], reviewer: str, reviewer_id: int) -> dict[str, Any]:
    copied = json.loads(json.dumps(doc))
    copied["provenance"]["reviewer"] = reviewer
    copied["provenance"]["reviewer_id"] = reviewer_id
    return copied


# ------------------------------------------------------------------ 4. Decoy compatibility


def test_decoy_pack_and_planted_check_prevent_blind_confirmation(tmp_path: Path, reg: Registry) -> None:
    staging = tmp_path / "staging"
    pmcid = "PMC0000905"
    s1 = "Inflammation significantly increased SYNTH_GENE_A in synthetic fixture condition A."
    s2 = "SYNTH_GENE_B decreased in synthetic fixture condition A."
    folder = _make_paywalled_entry(
        staging,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase", predicate="increases"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease", predicate="decreases"),
        ],
        contributor="author-alice",
        inside_papers_layout=False,
    )

    # 1) verify.py pack strips sentence_sha256 and short_anchor, marks access_status, and injects decoys
    bundle, answer_key, cand_claims = generate_second_reader_pack(folder, seed=7, repo_root=REPO_ROOT)
    assert bundle["access_status"] == "closed_access"
    assert "sentence_sha256" in bundle["instructions"]
    assert "never quote" in bundle["instructions"]
    serialized = json.dumps(bundle)
    assert canonical_sentence_sha256(s1) not in serialized
    assert canonical_short_anchor(s1) not in serialized

    # Blindly confirming everything (even with matching hashes on real claims) fails decoy check and grants zero reader_verified
    sent_by_claim = {f"{pmcid}.c01": s1, f"{pmcid}.c02": s2}
    blind_responses = [
        {
            "candidate_id": c["candidate_id"],
            "status": "CONFIRMED",
            "sentence_sha256": canonical_sentence_sha256(sent_by_claim.get(cand_claims.get(c["candidate_id"], ""), s1)),
            "short_anchor": canonical_short_anchor(sent_by_claim.get(cand_claims.get(c["candidate_id"], ""), s1)),
        }
        for c in bundle["candidates"]
    ]
    blind_res = verify_second_reader_pack_submission(
        folder, blind_responses, answer_key, cand_claims, reviewer="bob", reviewer_id=202
    )
    assert not blind_res["passed"]
    assert blind_res["decoy_catch_rate"] == 0.0
    assert blind_res["verification_status"] == {f"{pmcid}.c01": "unverified", f"{pmcid}.c02": "unverified"}
    assert blind_res["unverified_count"] == 2

    # Trying to pass a quote in non-reuse pack also fails
    quote_responses = [
        {
            "candidate_id": c["candidate_id"],
            "status": "CONFIRMED" if answer_key[c["candidate_id"]] == "REAL" else "REJECTED_NOT_ASSERTED",
            **({"quote": s1, "sentence_sha256": canonical_sentence_sha256(s1), "short_anchor": canonical_short_anchor(s1)}
               if answer_key[c["candidate_id"]] == "REAL" else {}),
        }
        for c in bundle["candidates"]
    ]
    quote_score = score_verification_submission(quote_responses, answer_key, require_hash_locator=True)
    assert not quote_score["passed"] and quote_score["locator_errors"]

    # Honest second reader rejects decoys and confirms c01 (matching PDF hash) + c02 (mismatched hash -> disputed)
    pdf_s1 = "In\ufb02ammation signi\ufb01cantly in-\ncreased SYNTH_GENE_A in synthetic fixture condition A."
    honest_responses: list[dict[str, Any]] = []
    for c in bundle["candidates"]:
        cid_cand = c["candidate_id"]
        if answer_key[cid_cand] == "DECOY":
            honest_responses.append({"candidate_id": cid_cand, "status": "REJECTED_NOT_ASSERTED"})
        elif cand_claims[cid_cand] == f"{pmcid}.c01":
            honest_responses.append(
                {
                    "candidate_id": cid_cand,
                    "status": "CONFIRMED",
                    "sentence_sha256": canonical_sentence_sha256(pdf_s1),
                    "short_anchor": canonical_short_anchor(pdf_s1),
                }
            )
        else:
            honest_responses.append(
                {
                    "candidate_id": cid_cand,
                    "status": "CONFIRMED",
                    "sentence_sha256": canonical_sentence_sha256("Completely different sentence."),
                    "short_anchor": "Completely different sentence.",
                }
            )
    honest_res = verify_second_reader_pack_submission(
        folder, honest_responses, answer_key, cand_claims, reviewer="bob", reviewer_id=202
    )
    assert honest_res["passed"]
    assert honest_res["decoy_catch_rate"] == 1.0
    assert honest_res["verification_status"] == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "disputed",
    }

    # Same contributor submitting pack is rejected cleanly
    with pytest.raises(SelfConfirmationError):
        verify_second_reader_pack_submission(
            folder, honest_responses, answer_key, cand_claims, reviewer="author-alice", reviewer_id=101
        )

    # 2) confirmation_task / confirmations/*.yaml planted check blocks rubber-stamping too
    papers = tmp_path / "papers"
    p_folder = _make_paywalled_entry(
        papers,
        "PMC0000906",
        [
            _paywalled_claim("PMC0000906.c01", s1, direction="increase"),
            _paywalled_claim("PMC0000906.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="author-alice",
    )
    claims = yaml.safe_load((p_folder / "claims.yaml").read_text(encoding="utf-8"))["claims"]
    plant = confirmation_planted_check("PMC0000906", 505, claims)
    assert plant is not None
    rubber_doc = build_confirmation_record(
        p_folder,
        reviewer="dave-rubber",
        reviewer_id=505,
        model="fake-model",
        items=[
            {"claim_id": "PMC0000906.c01", "sentence": s1},
            {"claim_id": "PMC0000906.c02", "sentence": "Wrong mismatched sentence."},
            {"claim_id": plant["claim_id"], "sentence": s1},  # blindly confirms planted decoy!
        ],
    )
    write_confirmation_record(p_folder, rubber_doc, require_task_coverage=True)
    # c01 stays unverified (missed plant!), while c02 mismatch still registers disputed
    assert resolve_papers_verification_statuses(papers) == {
        "PMC0000906.c01": "unverified",
        "PMC0000906.c02": "disputed",
    }


# ------------------------------------------------------------------ 5. CLI end-to-end


def test_cli_sentence_hash_confirm_template_confirm_claim_and_check_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000907"
    html_s = "SYNTH_GENE_A increased in naive donors after treatment."
    pdf_s = "SYNTH_GENE_A in-\ncreased in nai\u0308ve donors after treat\u00adment."
    folder = _make_paywalled_entry(
        papers,
        pmcid,
        [_paywalled_claim(f"{pmcid}.c01", html_s, direction="increase")],
        contributor="alice",
    )

    # sentence-hash from stdin normalizes PDF sentence identically to HTML
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(pdf_s.encode("utf-8")), encoding="utf-8"))
    assert cli.main(["sentence-hash"]) == 0
    sh_out = yaml.safe_load(capsys.readouterr().out)
    assert sh_out["sentence_sha256"] == canonical_sentence_sha256(html_s)
    assert len(sh_out["short_anchor"].split()) <= MAX_ANCHOR_WORDS

    # confirm-sample strips sentence_sha256 and short_anchor
    assert cli.main(["confirm-sample", str(folder), "--reviewer-id", "202"]) == 0
    sample_out = capsys.readouterr().out
    assert canonical_sentence_sha256(html_s) not in sample_out
    assert sample_confirmation_claims(folder, 202)

    # Same contributor refused by confirm-template and confirm-claim
    assert cli.main(
        ["confirm-template", str(folder), "--reviewer", "alice", "--reviewer-id", "101", "--model", "fake-model"]
    ) == 1
    assert "self-confirmation" in capsys.readouterr().err

    assert cli.main(
        [
            "confirm-claim", str(folder),
            "--claim-id", f"{pmcid}.c01",
            "--reviewer", "alice",
            "--reviewer-id", "101",
            "--model", "fake-model",
            "--sentence", pdf_s,
            "--json",
        ]
    ) == 1
    assert "self-confirmation" in capsys.readouterr().out

    # Second reader Bob generates template, confirms real claim from PDF, rejects planted decoy, and checks
    assert cli.main(
        ["confirm-template", str(folder), "--reviewer", "bob", "--reviewer-id", "202", "--model", "fake-model"]
    ) == 0
    conf_path = Path(capsys.readouterr().out.strip())
    assert conf_path.is_file()

    assert cli.main(
        [
            "confirm-claim", str(folder),
            "--claim-id", f"{pmcid}.c01",
            "--reviewer", "bob",
            "--reviewer-id", "202",
            "--model", "fake-model",
            "--sentence", pdf_s,
            "--json",
        ]
    ) == 0
    capsys.readouterr()

    claims = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))["claims"]
    plant = confirmation_planted_check(pmcid, 202, claims)
    assert plant is not None
    assert cli.main(
        [
            "confirm-claim", str(folder),
            "--claim-id", plant["claim_id"],
            "--reviewer", "bob",
            "--reviewer-id", "202",
            "--model", "fake-model",
            "--status", "rejected_not_asserted",
            "--note", "Flipped direction not asserted.",
            "--json",
        ]
    ) == 0
    confirm_res = json.loads(capsys.readouterr().out)
    assert confirm_res["verification_status"] == {f"{pmcid}.c01": "reader_verified"}
    assert confirm_res["unverified_count"] == 0

    assert cli.main(["check-confirmation", str(conf_path), "--json"]) == 0
    chk = json.loads(capsys.readouterr().out)
    assert chk["result"] == "passed"
    assert chk["verification_status"] == {f"{pmcid}.c01": "reader_verified"}
    assert chk["unverified_count"] == 0
    assert chk["unverified_claim_ids"] == []
    assert check_paper.main([str(folder), "--json"]) == 2
    cp = json.loads(capsys.readouterr().out)
    assert cp["verification_status"] == {f"{pmcid}.c01": "reader_verified"}
    assert cp["unverified_count"] == 0


# ------------------------------------------------------------------ 6. Round-2 hardening & paper gate integration


def test_r2_symlinked_confirmations_dir_and_bounded_reads(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000908"
    s1 = "SYNTH_GENE_A expression increased in synthetic fixture condition A."
    folder = _make_paywalled_entry(papers, pmcid, [_paywalled_claim(f"{pmcid}.c01", s1)], contributor="alice")

    outside = tmp_path / "outside_confirmations"
    outside.mkdir()
    doc = build_confirmation_record(
        folder,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}],
        include_planted_rejection=True,
    )
    outside_yaml = outside / "bob.yaml"
    outside_yaml.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    (folder / "confirmations").symlink_to(outside, target_is_directory=True)

    # All validators refuse symlinked confirmations/ and never resolve it to reader_verified
    assert any("symbolic link" in err for err in check_confirmation(folder, folder / "confirmations" / "bob.yaml"))
    with pytest.raises(ConfirmationError, match="symbolic link"):
        paper_confirmation_verdicts(papers)
    inv: list[dict[str, str]] = []
    assert paper_confirmation_verdicts(papers, invalid_confirmations=inv) == {}
    assert any("symbolic link" in item["reason"] for item in inv)
    assert resolve_papers_verification_statuses(papers) == {f"{pmcid}.c01": "unverified"}
    out_cp = paper_check_v02.check_entry(folder, fetch=False)
    assert out_cp["result"] == "refused"
    assert cli.main(["confirm-template", str(folder), "--reviewer", "carol", "--reviewer-id", "303", "--model", "m"]) == 1
    assert "regular directory" in capsys.readouterr().err
    assert not (outside / "carol.yaml").exists()
    assert cli.main(
        [
            "confirm-claim", str(folder),
            "--claim-id", f"{pmcid}.c01",
            "--reviewer", "carol",
            "--reviewer-id", "303",
            "--model", "m",
            "--sentence", s1,
            "--json",
        ]
    ) == 1
    assert "regular directory" in capsys.readouterr().out

    # Oversized confirmation file fails size bound cleanly without crashing
    (folder / "confirmations").unlink()
    cdir = folder / "confirmations"
    cdir.mkdir()
    big_file = cdir / "bob.yaml"
    big_file.write_bytes(b"a" * (MAX_CONFIRMATION_YAML_BYTES + 1))
    errs_big = check_confirmation(folder, big_file)
    assert errs_big and ("exceeds" in errs_big[0] or "bytes" in errs_big[0])


def test_r2_kan268_short_anchor_forbidden_on_rejected_and_whole_sentence_copy_blocked(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000909"
    s1 = "SYNTH_GENE_A levels increased after treatment."
    s2 = "SYNTH_GENE_B remained stable across groups."
    folder = _make_paywalled_entry(
        papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="alice",
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )

    # rejected_not_asserted / cannot_check cannot smuggle a long (or any) short_anchor
    doc = build_confirmation_record(
        folder,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": s1},
            {"claim_id": f"{pmcid}.c02", "status": "rejected_not_asserted", "note": "Not asserted in text."},
        ],
        include_planted_rejection=True,
    )
    doc["confirmations"][1]["short_anchor"] = "one two three four five six seven eight nine ten eleven twelve"
    cdir = folder / "confirmations"
    cdir.mkdir()
    cpath = cdir / "bob.yaml"
    cpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert check_confirmation(folder, cpath)

    # Even short <=5-word short_anchor is forbidden on rejected_not_asserted / cannot_check
    doc["confirmations"][1]["short_anchor"] = "SYNTH_GENE_B remained stable"
    cpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert check_confirmation(folder, cpath)

    # Clean confirmation, then smuggle a 6-word whole sentence in note -> refused by check_entry (KAN-268)
    doc["confirmations"][1].pop("short_anchor")
    doc["confirmations"][1]["note"] = f"The paper says {s1}"
    cpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    text_file = tmp_path / "paper.txt"
    text_file.write_text(f"## Results\n{s1} {s2}\n", encoding="utf-8")
    out_note_leak = paper_check_v02.check_entry(folder, text_file=text_file, fetch=False)
    assert out_note_leak["result"] == "refused"
    assert any(e["kind"] == "QUOTE" and "confirmations/bob.yaml" in e["message"] for e in out_note_leak["errors"])

    # Cross-field stitching: short_anchor (5 words) + non-honest anchor/note covering 9+ paper words is refused
    long_s = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda."
    pmcid2 = "PMC0000910"
    f2 = _make_paywalled_entry(
        papers,
        pmcid2,
        [_paywalled_claim(f"{pmcid2}.c01", long_s, direction="increase")],
        contributor="alice",
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    stitch_doc = build_confirmation_record(
        f2,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[
            {
                "claim_id": f"{pmcid2}.c01",
                "sentence_sha256": canonical_sentence_sha256(long_s),
                "short_anchor": "epsilon zeta eta theta iota",
                "note": "alpha beta gamma delta epsilon",
            }
        ],
        include_planted_rejection=True,
    )
    (f2 / "confirmations").mkdir()
    (f2 / "confirmations" / "bob.yaml").write_text(yaml.safe_dump(stitch_doc, sort_keys=False), encoding="utf-8")
    txt2 = tmp_path / "paper2.txt"
    txt2.write_text(f"## Results\n{long_s}\n", encoding="utf-8")
    out_stitch = paper_check_v02.check_entry(f2, text_file=txt2, fetch=False)
    assert out_stitch["result"] == "refused"
    assert any(e["kind"] == "QUOTE" and "confirmations/bob.yaml" in e["message"] for e in out_stitch["errors"])


def test_r2_ligature_canonical_vs_noncanonical_alignment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000911"
    clean_s = "Significantly higher profile levels appeared in treated tissue."
    lig_s = "Signi\ufb01cantly higher pro\ufb01le levels appeared in treated tissue."
    paper_txt = tmp_path / "lig.txt"
    paper_txt.write_text(f"## Results\n{lig_s}\n", encoding="utf-8")

    # 1) Canonical claim hash against ligature paper text passes paper_check_v02
    f_canon = _make_paywalled_entry(
        papers,
        pmcid,
        [_paywalled_claim(f"{pmcid}.c01", clean_s, canonical=True)],
        contributor="alice",
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    assert paper_check_v02.check_entry(f_canon, text_file=paper_txt, fetch=False)["result"] == "passed"

    # 2) sentence-locator defaults to canonical hashing so author and second reader match across ligatures
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO((lig_s + "\n").encode("utf-8")), encoding="utf-8"))
    assert cli.main(["sentence-locator", pmcid, "--text", str(paper_txt)]) == 0
    sl_out = yaml.safe_load(capsys.readouterr().out)
    assert sl_out["sentence_sha256"] == canonical_sentence_sha256(clean_s)

    # 3) Legacy non-canonical stored hash confirmed with raw sentence does not false-dispute
    pmcid_leg = "PMC0000912"
    f_leg = _make_paywalled_entry(
        papers,
        pmcid_leg,
        [_paywalled_claim(f"{pmcid_leg}.c01", lig_s, canonical=False)],
        contributor="alice",
    )
    leg_conf = build_confirmation_record(
        f_leg,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[{"claim_id": f"{pmcid_leg}.c01", "sentence": lig_s}],
        include_planted_rejection=True,
    )
    write_confirmation_record(f_leg, leg_conf, require_task_coverage=True)
    assert resolve_papers_verification_statuses(papers, only_dirs={f_leg.resolve()}) == {
        f"{pmcid_leg}.c01": "reader_verified"
    }


def test_r2_partial_coverage_blocked_and_method_performance_decoy_works(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000913"
    s1 = "SYNTH_GENE_A expression increased in synthetic fixture condition A."
    s2 = "SYNTH_GENE_B expression decreased in synthetic fixture condition A."
    folder = _make_paywalled_entry(
        papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="alice",
    )

    partial_doc = build_confirmation_record(
        folder,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}],
        include_planted_rejection=True,
    )
    write_confirmation_record(folder, partial_doc, require_task_coverage=False)

    # Partial confirmation is refused by check_entry and entry_confirmation_verdicts and never mints reader_verified
    out_partial = paper_check_v02.check_entry(folder, fetch=False)
    assert out_partial["result"] == "refused"
    assert any(e["kind"] == "CONFIRMATION" and "missing" in e["message"] for e in out_partial["errors"])
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }
    verdicts_no_cov, _ = entry_confirmation_verdicts(folder, require_task_coverage=False)
    assert verdicts_no_cov == {}

    # method_performance claims also receive a deterministic confirmation_planted_check decoy
    mp_claims = [{"claim_id": f"{pmcid}.c01", "claim_kind": "method_performance", "comparison_outcome": "outperforms"}]
    plant = confirmation_planted_check(pmcid, 202, mp_claims)
    assert plant is not None and plant["comparison_outcome"] == "underperforms"


def test_r2_stale_dispute_preserved_across_unrelated_edits_in_git_and_plain_dir(tmp_path: Path) -> None:
    def _git(repo: Path, *args: str) -> str:
        res = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
        return res.stdout.strip()

    s1 = "SYNTH_GENE_A expression increased in synthetic fixture condition A."
    s2 = "SYNTH_GENE_B expression decreased in synthetic fixture condition A."
    pmcid = "PMC0000914"

    # 1) Plain directory (no git repo): c01 disputed (mismatch), c02 verified; editing c02 keeps c01 disputed
    plain_papers = tmp_path / "plain" / "papers"
    plain_dir = _make_paywalled_entry(
        plain_papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="alice",
    )
    conf_doc = build_confirmation_record(
        plain_dir,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": "Different contradictory sentence."},
            {"claim_id": f"{pmcid}.c02", "sentence": s2},
        ],
        include_planted_rejection=True,
    )
    write_confirmation_record(plain_dir, conf_doc, require_task_coverage=True)
    assert resolve_papers_verification_statuses(plain_papers) == {
        f"{pmcid}.c01": "disputed",
        f"{pmcid}.c02": "reader_verified",
    }
    cdoc = yaml.safe_load((plain_dir / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][1]["notes"] = "Edited unrelated claim c02"
    (plain_dir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    assert resolve_papers_verification_statuses(plain_papers) == {
        f"{pmcid}.c01": "disputed",
        f"{pmcid}.c02": "unverified",
    }

    # 2) Git repository: unchanged disputed c01 stays disputed even if Carol agrees; edited c02 clears only if confirmed
    from test_kan199_data_gate import _init_repo_with_main  # noqa: E402

    repo = _init_repo_with_main(tmp_path / "git_repo")
    git_papers = repo / "papers"
    gdir = _make_paywalled_entry(
        git_papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="alice",
    )
    gconf = build_confirmation_record(
        gdir,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": "Different contradictory sentence."},
            {"claim_id": f"{pmcid}.c02", "sentence": "Another contradictory sentence."},
        ],
        include_planted_rejection=True,
    )
    write_confirmation_record(gdir, gconf, require_task_coverage=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add paper and disputed confirmation")

    gcdoc = yaml.safe_load((gdir / "claims.yaml").read_text(encoding="utf-8"))
    gcdoc["claims"][1]["notes"] = "Edited c02 only"
    (gdir / "claims.yaml").write_text(yaml.safe_dump(gcdoc, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Edit c02 only")
    assert resolve_papers_verification_statuses(git_papers) == {
        f"{pmcid}.c01": "disputed",
        f"{pmcid}.c02": "disputed",
    }

    carol = build_confirmation_record(
        gdir,
        reviewer="carol",
        reviewer_id=303,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": s1},
            {"claim_id": f"{pmcid}.c02", "sentence": s2},
        ],
        include_planted_rejection=True,
    )
    write_confirmation_record(gdir, carol, require_task_coverage=True)
    # Unchanged c01 stays disputed despite Carol agreeing; edited c02 clears to reader_verified
    assert resolve_papers_verification_statuses(git_papers) == {
        f"{pmcid}.c01": "disputed",
        f"{pmcid}.c02": "reader_verified",
    }


def test_r2_paper_gate_confirmation_pr_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import ci_paper_gate as gate  # noqa: E402
    from test_kan199_data_gate import FakeGitHubAPI, _init_repo_with_main, _make_bare_pr_remote  # noqa: E402

    pmcid = "PMC0000915"
    shard = pmcid[:7]
    folder_rel = f"papers/{shard}/{pmcid}"
    alice = {"login": "alice-bio", "id": 1001}
    bob = {"login": "bob-reader", "id": 2002}
    s1 = "SYNTH_GENE_A expression increased significantly in treated kidney tissue."

    repo = _init_repo_with_main(tmp_path / "gate_repo")
    entry = _make_paywalled_entry(repo / "papers", pmcid, [_paywalled_claim(f"{pmcid}.c01", s1)], contributor=alice["login"])
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add closed-access paper"], check=True)
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()

    pulls = {base_sha: [{"number": 1, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": base_sha, "user": alice}]}
    conf_doc = build_confirmation_record(
        entry,
        reviewer=bob["login"],
        reviewer_id=bob["id"],
        model="fake-model",
        items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}],
        include_planted_rejection=True,
    )
    conf_rel = f"{folder_rel}/confirmations/{bob['login']}.yaml"
    conf_bytes = yaml.safe_dump(conf_doc, sort_keys=False).encode("utf-8")

    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 42, {conf_rel: conf_bytes})
    pr = {
        "number": 42,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": bob,
        "changed_files": 1,
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    files = [{"filename": conf_rel, "status": "added", "sha": shas[conf_rel]}]

    cls = gate.classify_pr_files(files, 1, repo)
    assert cls.kind == "confirmation_add"

    api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=pulls)
    chk = gate.run_check(
        api,
        repo,
        42,
        "pull_request_target",
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=lambda _r, _c, _b: (
            {
                "docs": {
                    "paper": {"access_status": "closed_access"},
                    "confirmations": {f"confirmations/{bob['login']}.yaml": conf_doc},
                },
                "check_paper": {},
                "check_data": {},
            },
            [],
        ),
    )
    assert chk is not None and chk["verdict"] == "merge", chk
    mrg = gate.run_merge(
        api,
        repo,
        42,
        head_sha,
        "pull_request_target",
        remote_url=remote,
        allow_local_remote=True,
    )
    assert mrg["merged"] == "true"

    # Self-confirmation PR by Alice is refused by the gate
    alice_doc = copy_doc_with_reviewer(
        {**conf_doc, "provenance": {**conf_doc["provenance"]}},
        alice["login"],
        alice["id"],
    )
    alice_rel = f"{folder_rel}/confirmations/{alice['login']}.yaml"
    alice_remote, alice_head, alice_shas = _make_bare_pr_remote(
        tmp_path / "self_pr", repo, 43, {alice_rel: yaml.safe_dump(alice_doc, sort_keys=False).encode("utf-8")}
    )
    alice_pr = {**pr, "number": 43, "head": {"sha": alice_head}, "user": alice}
    alice_files = [{"filename": alice_rel, "status": "added", "sha": alice_shas[alice_rel]}]
    alice_api = FakeGitHubAPI(pr=alice_pr, files=alice_files, commit_pulls=pulls)
    alice_chk = gate.run_check(
        alice_api, repo, 43, "pull_request_target", remote_url=alice_remote, allow_local_remote=True
    )
    assert alice_chk is not None and alice_chk["verdict"] == "fail"
    assert "self-confirmation" in json.dumps(gate.decode_summary(alice_chk["summary_b64"])).lower()

    # Non-reuse confirmation smuggling a 6-word whole sentence in note is refused by the gate
    nr_repo = _init_repo_with_main(tmp_path / "nr_gate_repo")
    nr_entry = _make_paywalled_entry(
        nr_repo / "papers",
        pmcid,
        [_paywalled_claim(f"{pmcid}.c01", s1)],
        contributor=alice["login"],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    subprocess.run(["git", "-C", str(nr_repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(nr_repo), "commit", "-qm", "Add nr paper"], check=True)
    nr_base = subprocess.run(["git", "-C", str(nr_repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
    nr_pulls = {nr_base: [{"number": 1, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": nr_base, "user": alice}]}
    nr_doc = build_confirmation_record(
        nr_entry,
        reviewer=bob["login"],
        reviewer_id=bob["id"],
        model="fake-model",
        items=[{"claim_id": f"{pmcid}.c01", "sentence": s1, "note": s1}],
        include_planted_rejection=True,
    )
    nr_remote, nr_head, nr_shas = _make_bare_pr_remote(
        tmp_path / "nr_pr", nr_repo, 44, {conf_rel: yaml.safe_dump(nr_doc, sort_keys=False).encode("utf-8")}
    )
    nr_pr = {**pr, "number": 44, "head": {"sha": nr_head}}
    nr_files = [{"filename": conf_rel, "status": "added", "sha": nr_shas[conf_rel]}]
    nr_api = FakeGitHubAPI(pr=nr_pr, files=nr_files, commit_pulls=nr_pulls)
    xml_bytes = (
        f'<article><front><article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id></article-meta></front>'
        f"<body><sec><title>Results</title><p>{s1}</p></sec></body></article>"
    ).encode("utf-8")
    monkeypatch.setattr(paper_text, "_http_get", lambda _url: xml_bytes)
    nr_chk = gate.run_check(nr_api, nr_repo, 44, "pull_request_target", remote_url=nr_remote, allow_local_remote=True)
    assert nr_chk is not None and nr_chk["verdict"] == "fail"
    assert "QUOTE" in json.dumps(gate.decode_summary(nr_chk["summary_b64"]))


# ------------------------------------------------------------------ 7. B2 no-plant ruling & F8 mutant invariants


def test_b2_no_plant_confirmation_never_grants_reader_verified_but_preserves_disputes(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pmcid = "PMC0000916"
    s1 = "SYNTH_GENE_A showed no directional change across synthetic baseline samples."
    s2 = "SYNTH_GENE_B remained unchanged between synthetic groups here."
    claims = [
        _paywalled_claim(f"{pmcid}.c01", s1, direction="not_stated", predicate="differs_between"),
        _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="not_stated", predicate="differs_between"),
    ]
    for cl in claims:
        cl["significance"] = "not_tested"
    folder = _make_paywalled_entry(papers, pmcid, claims, contributor="alice")
    assert confirmation_planted_check(pmcid, 202, claims) is None

    # Matching hashes on a paper with no plant candidate must NEVER grant reader_verified (KAN-103 "Never count" ruling)
    match_doc = build_confirmation_record(
        folder,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": s1},
            {"claim_id": f"{pmcid}.c02", "sentence": s2},
        ],
    )
    match_path = write_confirmation_record(folder, match_doc, require_task_coverage=True)
    assert check_confirmation(folder, match_path) == []
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
    }
    cp_match = paper_check_v02.check_entry(folder, fetch=False)
    assert cp_match["verification_status"] == {f"{pmcid}.c01": "unverified", f"{pmcid}.c02": "unverified"}
    assert cp_match["unverified_count"] == 2

    # Mismatch/rejection on a no-plant paper still marks disputed while matches stay unverified
    mixed_doc = build_confirmation_record(
        folder,
        reviewer="carol",
        reviewer_id=303,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "sentence": s1},
            {"claim_id": f"{pmcid}.c02", "status": "rejected_not_asserted", "note": "Not asserted in paper."},
        ],
    )
    write_confirmation_record(folder, mixed_doc, require_task_coverage=True)
    assert resolve_papers_verification_statuses(papers) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "disputed",
    }


def test_mutant_invariants_self_case_data_login_disk_checks_and_punct_map(tmp_path: Path) -> None:
    from a4b.confirmations import EMPTY_SENTENCE_SHA256

    papers = tmp_path / "papers"
    pmcid = "PMC0000917"
    s1 = "SYNTH_GENE_A expression increased in treated synthetic cells."
    s2 = "SYNTH_GENE_B expression decreased in treated synthetic cells."
    folder = _make_paywalled_entry(
        papers,
        pmcid,
        [
            _paywalled_claim(f"{pmcid}.c01", s1, direction="increase"),
            _paywalled_claim(f"{pmcid}.c02", s2, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="Author-Alice",
    )

    # Case-insensitive self-confirmation without data.yaml: both lower and upper reviewer logins fail
    for bad_login in ("author-alice", "AUTHOR-ALICE"):
        with pytest.raises(SelfConfirmationError, match="self-confirmation rejected"):
            build_confirmation_record(
                folder,
                reviewer=bad_login,
                reviewer_id=999,
                model="fake-model",
                items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}],
            )

    # data.yaml contributor login (different from paper.yaml contributor) is also rejected case-insensitively
    pmcid_data = "PMC0000918"
    f_data = _make_paywalled_entry(
        papers,
        pmcid_data,
        [_paywalled_claim(f"{pmcid_data}.c01", s1, direction="increase")],
        contributor="Paper-Owner",
        data_contributor_id=888,
    )
    ddoc = yaml.safe_load((f_data / "data.yaml").read_text(encoding="utf-8"))
    ddoc["provenance"]["contributor"] = "Data-Owner-Bob"
    (f_data / "data.yaml").write_text(yaml.safe_dump(ddoc, sort_keys=False), encoding="utf-8")
    with pytest.raises(SelfConfirmationError, match="self-confirmation rejected"):
        build_confirmation_record(
            f_data,
            reviewer="DATA-OWNER-BOB",
            reviewer_id=999,
            model="fake-model",
            items=[{"claim_id": f"{pmcid_data}.c01", "sentence": s1}],
        )

    # Fresh confirmation marking a REAL claim rejected_not_asserted produces disputed status
    bob_doc = build_confirmation_record(
        folder,
        reviewer="bob",
        reviewer_id=202,
        model="fake-model",
        items=[
            {"claim_id": f"{pmcid}.c01", "status": "rejected_not_asserted", "note": "Paper does not assert c01."},
            {"claim_id": f"{pmcid}.c02", "sentence": s2},
        ],
        include_planted_rejection=True,
    )
    bob_path = write_confirmation_record(folder, bob_doc, require_task_coverage=True)
    assert resolve_papers_verification_statuses(papers, only_dirs={folder.resolve()}) == {
        f"{pmcid}.c01": "disputed",
        f"{pmcid}.c02": "reader_verified",
    }

    # On-disk check_confirmation invariants: wrong filename, duplicate reviewer_id, empty hash, >8-word anchor, stale content
    cdir = folder / "confirmations"
    wrong_name = cdir / "wrong-name.yaml"
    wrong_name.write_text(bob_path.read_text(encoding="utf-8"), encoding="utf-8")
    assert any("file name" in p for p in check_confirmation(folder, wrong_name))
    wrong_name.unlink()

    dup_doc = copy_doc_with_reviewer(bob_doc, "bob-alt", 202)
    dup_path = cdir / "bob-alt.yaml"
    dup_path.write_text(yaml.safe_dump(dup_doc, sort_keys=False), encoding="utf-8")
    assert any("duplicate reviewer_id 202" in p for p in check_confirmation(folder, dup_path))
    dup_path.unlink()

    empty_doc = copy_doc_with_reviewer(bob_doc, "bob", 202)
    empty_doc["confirmations"][1]["sentence_sha256"] = EMPTY_SENTENCE_SHA256
    bob_path.write_text(yaml.safe_dump(empty_doc, sort_keys=False), encoding="utf-8")
    assert any("empty sentence" in p for p in check_confirmation(folder, bob_path))

    long_anchor_doc = copy_doc_with_reviewer(bob_doc, "bob", 202)
    long_anchor_doc["confirmations"][1]["short_anchor"] = "one two three four five six seven eight nine"
    bob_path.write_text(yaml.safe_dump(long_anchor_doc, sort_keys=False), encoding="utf-8")
    assert any("at most 8 words" in p for p in check_confirmation(folder, bob_path))

    # Restore valid bob.yaml, then substantively edit claims.yaml -> direct check_confirmation catches content hash mismatch
    bob_path.write_text(yaml.safe_dump(bob_doc, sort_keys=False), encoding="utf-8")
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "Substantive edit after confirmation"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    assert any("claims_content_sha256 does not match" in p for p in check_confirmation(folder, bob_path))

    # entry_confirmation_verdicts directly refuses a symlinked confirmations/ directory
    shutil.rmtree(cdir)
    outside = tmp_path / "outside_sym"
    outside.mkdir()
    cdir.symlink_to(outside, target_is_directory=True)
    ev_verdicts, ev_errs = entry_confirmation_verdicts(folder)
    assert ev_verdicts == {}
    assert any("symbolic link" in err for err in ev_errs)

    # _CANONICAL_PUNCT_MAP maps guillemets and low/reversed quotes not handled by NFKD/fold_lookalikes alone
    assert canonicalize_sentence("\u00abTNF-\u03b1\u00bb \u201eexpr\u201f") == '"TNF-\u03b1" "expr"'


def test_r2_paper_gate_confirmation_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import ci_paper_gate as gate  # noqa: E402
    from test_kan199_data_gate import FakeGitHubAPI, _init_repo_with_main, _make_bare_pr_remote  # noqa: E402

    pmcid = "PMC0000919"
    shard = pmcid[:7]
    folder_rel = f"papers/{shard}/{pmcid}"
    alice = {"login": "alice-bio", "id": 1001}
    bob = {"login": "bob-reader", "id": 2002}
    carol = {"login": "carol-reader", "id": 3003}
    dave = {"login": "dave-reader", "id": 4004}
    s1 = "SYNTH_GENE_A expression increased significantly in treated kidney tissue."

    repo = _init_repo_with_main(tmp_path / "gate_inv_repo")
    entry = _make_paywalled_entry(
        repo / "papers",
        pmcid,
        [_paywalled_claim(f"{pmcid}.c01", s1)],
        contributor=alice["login"],
        data_contributor_id=7007,
    )
    ddoc = yaml.safe_load((entry / "data.yaml").read_text(encoding="utf-8"))
    ddoc["provenance"]["contributor"] = "data-owner"
    (entry / "data.yaml").write_text(yaml.safe_dump(ddoc, sort_keys=False), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add paper with data owner"], check=True)
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
    pulls = {base_sha: [{"number": 1, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": base_sha, "user": alice}]}

    def _conf_bytes(login: str, uid: int) -> bytes:
        doc = build_confirmation_record(
            entry,
            reviewer=login,
            reviewer_id=uid,
            model="fake-model",
            items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}],
            include_planted_rejection=True,
        )
        return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")

    def _run_conf_pr(pr_num: int, user: dict[str, Any], rel_name: str, raw: bytes, *, status: str = "added") -> dict[str, str] | None:
        rel = f"{folder_rel}/{rel_name}"
        remote, head_sha, shas = _make_bare_pr_remote(tmp_path / f"pr_{pr_num}", repo, pr_num, {rel: raw})
        pr = {
            "number": pr_num,
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": head_sha},
            "user": user,
            "changed_files": 1,
            "body": f"Paper: {pmcid}\nBlocked: none\n",
        }
        files = [{"filename": rel, "status": status, "sha": shas[rel]}]
        api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=pulls)
        return gate.run_check(
            api,
            repo,
            pr_num,
            "pull_request_target",
            remote_url=remote,
            allow_local_remote=True,
            stage_runner=lambda _r, _c, _b: (
                {"docs": {"paper": {"access_status": "closed_access"}}, "check_paper": {}, "check_data": {}},
                [],
            ),
        )

    # 1. Self-confirmation by login (case-insensitive) when author_id != owner_id
    login_doc = yaml.safe_dump(
        {
            **build_confirmation_record(
                entry, reviewer=bob["login"], reviewer_id=9999, model="fake-model",
                items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}], include_planted_rejection=True,
            ),
            "provenance": {"reviewer": "ALICE-BIO", "reviewer_id": 9999, "model": "fake-model", "confirmed_at": "2026-12-10"},
        },
        sort_keys=False,
    ).encode("utf-8")
    chk_login = _run_conf_pr(101, {"login": "ALICE-BIO", "id": 9999}, "confirmations/alice-bio.yaml", login_doc)
    assert chk_login is not None and chk_login["verdict"] == "fail"
    assert "self-confirmation" in json.dumps(gate.decode_summary(chk_login["summary_b64"])).lower()
    v_login, r_login, _ = gate._confirmation_main_side(
        FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls),
        repo,
        gate.FileClassification("confirmation_add", pmcid, shard, folder_rel, {"confirmations/alice-bio.yaml": {}}),
        "ALICE-BIO",
        9999,
    )
    assert v_login == "fail" and any("is the paper's contributor" in r for r in r_login)

    # 2. Self-confirmation by paper owner id when login != paper contributor
    chk_owner_id = _run_conf_pr(
        102,
        {"login": "alice-alt", "id": alice["id"]},
        "confirmations/alice-alt.yaml",
        _conf_bytes("alice-alt", alice["id"]),
    )
    assert chk_owner_id is not None and chk_owner_id["verdict"] == "fail"
    assert "self-confirmation" in json.dumps(gate.decode_summary(chk_owner_id["summary_b64"])).lower()
    v_oid, r_oid, _ = gate._confirmation_main_side(
        FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls),
        repo,
        gate.FileClassification("confirmation_add", pmcid, shard, folder_rel, {"confirmations/alice-alt.yaml": {}}),
        "alice-alt",
        alice["id"],
    )
    assert v_oid == "fail" and any(f"contributor id {alice['id']} added this paper" in r for r in r_oid)

    # 3. Self-confirmation by data.yaml contributor_id when login and owner_id differ
    data_id_doc = copy_doc_with_reviewer(
        build_confirmation_record(
            entry, reviewer=bob["login"], reviewer_id=8888, model="fake-model",
            items=[{"claim_id": f"{pmcid}.c01", "sentence": s1}], include_planted_rejection=True,
        ),
        "other-reader",
        7007,
    )
    chk_data_id = _run_conf_pr(
        103,
        {"login": "other-reader", "id": 7007},
        "confirmations/other-reader.yaml",
        yaml.safe_dump(data_id_doc, sort_keys=False).encode("utf-8"),
    )
    assert chk_data_id is not None and chk_data_id["verdict"] == "fail"
    assert "data.yaml" in json.dumps(gate.decode_summary(chk_data_id["summary_b64"])).lower()

    # 4. run_merge refuses confirmation filename not matching PR author login
    bad_rel = f"{folder_rel}/confirmations/wrong-name.yaml"
    m_remote, m_head, m_shas = _make_bare_pr_remote(
        tmp_path / "pr_merge_fn", repo, 104, {bad_rel: _conf_bytes(bob["login"], bob["id"])}
    )
    m_pr = {
        "number": 104, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": m_head},
        "user": bob, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    m_api = FakeGitHubAPI(pr=m_pr, files=[{"filename": bad_rel, "status": "added", "sha": m_shas[bad_rel]}], commit_pulls=pulls)
    with pytest.raises(gate.GateError, match="confirmation filename"):
        gate.run_merge(m_api, repo, 104, m_head, "pull_request_target", remote_url=m_remote, allow_local_remote=True)

    # Commit Bob's confirmation to main
    (entry / "confirmations").mkdir()
    bob_bytes = _conf_bytes(bob["login"], bob["id"])
    (entry / "confirmations" / f"{bob['login']}.yaml").write_bytes(bob_bytes)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add bob confirmation"], check=True)
    bob_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
    pulls[bob_sha] = [{"number": 2, "merged_at": "2026-12-09T01:00:00Z", "merge_commit_sha": bob_sha, "user": bob}]

    # 5. One confirmation per account: another login sharing Bob's reviewer_id is refused (even if merged by a different PR actor)
    chk_one = _run_conf_pr(
        105,
        {"login": "bob-alt", "id": bob["id"]},
        "confirmations/bob-alt.yaml",
        _conf_bytes("bob-alt", bob["id"]),
    )
    assert chk_one is not None and chk_one["verdict"] == "fail"
    assert "one confirmation per account" in json.dumps(gate.decode_summary(chk_one["summary_b64"])).lower()
    pulls_diff_adder = {**pulls, bob_sha: [{"number": 2, "merged_at": "2026-12-09T01:00:00Z", "merge_commit_sha": bob_sha, "user": {"login": "merger-bot", "id": 9876}}]}
    v_one, r_one, _ = gate._confirmation_main_side(
        FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls_diff_adder),
        repo,
        gate.FileClassification("confirmation_add", pmcid, shard, folder_rel, {"confirmations/bob-alt.yaml": {}}),
        "bob-alt",
        bob["id"],
    )
    assert v_one == "fail" and any("was already added by this account" in r for r in r_one)

    # 6. Modifying an existing confirmation file on main goes to flag (needs-owner)
    chk_mod = _run_conf_pr(
        106,
        bob,
        f"confirmations/{bob['login']}.yaml",
        bob_bytes + b"# edited\n",
        status="modified",
    )
    assert chk_mod is not None and chk_mod["verdict"] == "flag"

    # 7. Adding Carol's confirmation hits CONFIRMATION_SLOTS (2) -> 3rd reader Dave is refused
    (entry / "confirmations" / f"{carol['login']}.yaml").write_bytes(_conf_bytes(carol["login"], carol["id"]))
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add carol confirmation"], check=True)
    carol_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
    pulls[carol_sha] = [{"number": 3, "merged_at": "2026-12-09T02:00:00Z", "merge_commit_sha": carol_sha, "user": carol}]

    chk_slots = _run_conf_pr(
        107,
        dave,
        f"confirmations/{dave['login']}.yaml",
        _conf_bytes(dave["login"], dave["id"]),
    )
    assert chk_slots is not None and chk_slots["verdict"] == "fail"
    assert "confirmation slots" in json.dumps(gate.decode_summary(chk_slots["summary_b64"])).lower()
    v_slots, r_slots, _ = gate._confirmation_main_side(
        FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls),
        repo,
        gate.FileClassification("confirmation_add", pmcid, shard, folder_rel, {f"confirmations/{dave['login']}.yaml": {}}),
        dave["login"],
        dave["id"],
    )
    assert v_slots == "fail" and any("confirmation slots are taken" in r for r in r_slots)

    # 8. Real _stage_and_check_entry catches a PR that makes a valid confirmation on main invalid
    import a4b.compiler as compiler_mod
    import a4b.normaliser as norm_mod
    import a4b.site as site_mod

    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True, exist_ok=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    real_run = subprocess.run

    def _fake_stage_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "git":
            return real_run(cmd, **kwargs)
        if "check-paper" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({
                    "result": "passed",
                    "text_source": "fetched",
                    "identity": "checked against the article's own identifiers",
                    "licence": "checked against Europe PMC",
                }),
                stderr="",
            )
        if "check-data" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"passed": true, "not_checked": false, "orphaned_claims": []}', stderr="")
        n = sum(1 for t in cmd if t.endswith(".yaml"))
        return subprocess.CompletedProcess(cmd, 0, stdout=f'{{"scanned_count": {n}, "skipped_count": 0, "hits": []}}', stderr="")

    monkeypatch.setattr(gate.subprocess, "run", _fake_stage_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: {"invalid_reviews": []})
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)

    edit_cls = gate.FileClassification(
        "edit", pmcid, shard, folder_rel, {"paper.yaml": {"filename": f"{folder_rel}/paper.yaml"}}
    )
    edited_paper = (entry / "paper.yaml").read_bytes().replace(alice["login"].encode(), bob["login"].encode())
    blobs = {
        "paper.yaml": edited_paper,
        "experiments.yaml": (entry / "experiments.yaml").read_bytes(),
        "claims.yaml": (entry / "claims.yaml").read_bytes(),
        "data.yaml": (entry / "data.yaml").read_bytes(),
        f"confirmations/{bob['login']}.yaml": bob_bytes,
    }
    stage_out, stage_errs = gate._stage_and_check_entry(repo, edit_cls, blobs)
    assert stage_out is None
    assert any(f"{bob['login']}.yaml" in err and "self-confirmation" in err for err in stage_errs)
