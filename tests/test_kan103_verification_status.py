"""KAN-103: system-set claim verification status, contributor refusal, grounding persistence, and export propagation."""

from __future__ import annotations

import builtins
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from typing import Any

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import paper_check_v02, paper_text, site  # noqa: E402
from a4b.check_paper import main as check_paper_main  # noqa: E402
from a4b.checker import check_paper_dir  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.compiler import compile_edge_views, compile_map  # noqa: E402
from a4b.disease_view import disease_view  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import FIRST_FILING_MERGE_COMMIT, planted_check, review_disagreement, review_tally, review_task  # noqa: E402
from a4b.schema_v02 import validate, validate_entry, validate_entry_docs  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from a4b.verification import (  # noqa: E402
    VERIFICATION_LABELS,
    VERIFICATION_STATUSES,
    derive_claim_verification_status,
    machine_statuses_from_check,
    paper_claim_verdicts,
    read_machine_verifications,
    remove_claim_verifications,
    resolve_papers_verification_statuses,
    write_claim_verifications,
)
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_RAW,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    patch_registry_load,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402
import web.paper_pages as paper_pages  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
V01_ENTRY = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "papers" / "PMC1072" / "PMC10724693"
V01_CORPUS = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.1" / "trusted_corpus"
DISEASE = SYNTH_DISEASE
DISEASE_JSON = f"{SYNTH_DISEASE_RAW}.json"
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(paper_text, "_http_get", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no http")))
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan103_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _bio_claim(
    claim_id: str,
    *,
    gene_id: str = SYNTH_GENE_A,
    gene_label: str = "SYNTH_GENE_A",
    direction: str = "increase",
    rests_on: str = "text",
    quote: str | None = None,
) -> dict[str, Any]:
    loc: dict[str, Any] = {"section": "Results"}
    if rests_on in ("figure", "both"):
        loc["figure_or_table"] = "Figure 1"
    if quote is not None:
        loc["quote"] = quote
    return {
        "claim_id": claim_id,
        "subject": {"kind": "rna", "label": gene_label, "id": gene_id},
        "predicate": "differs_between",
        "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
        "direction": direction,
        "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CTRL"}},
        "context_id": "ctx1",
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": rests_on,
        "locator": loc,
    }


def _method_claim(claim_id: str, quote: str, *, significance: str = "significant") -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "claim_kind": "method_performance",
        "method": {"kind": "method", "label": "FakeMethodA", "version": "1.0"},
        "comparator": {"kind": "method", "label": "FakeBaselineB"},
        "comparison_outcome": "outperforms",
        "task": {
            "label": "synthetic fixture classification",
            "target_entity": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
        },
        "metrics": [
            {
                "name": "auroc",
                "higher_is_better": True,
                "method_value": 0.92,
                "comparator_value": 0.79,
                "delta": 0.13,
            }
        ],
        "significance": significance,
        "evaluation_split": "held_out_external",
        "is_authors_own_method": True,
        "context_id": "ctx1",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": quote},
    }


def _write_v03_entry(
    papers_root: Path,
    paper_id: str,
    claims: list[dict[str, Any]],
    *,
    contributor: str = "fake_author_a",
    access_status: str = "open_access_reuse",
    license_name: str | None = "CC-BY-4.0",
    schema_version: str = "0.4",
) -> Path:
    folder = papers_root / paper_id[:7] / paper_id
    folder.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": schema_version, "paper_id": paper_id}
    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Tests",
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
            "disease_state": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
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
            "design": "cross_sectional",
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
    return folder


def _write_review(
    folder: Path,
    reviewer: str,
    reviewer_id: int,
    verdicts_by_cid: dict[str, dict[str, Any]],
    *,
    default_verdict: str = "agrees",
    planted_verdict: str = "conflicts",
    use_content_hash: bool = True,
) -> Path:
    raw = (folder / "claims.yaml").read_bytes()
    claims = yaml.safe_load(raw)["claims"]
    plant = planted_check(folder.name, reviewer_id, claims)
    verdicts: list[dict[str, Any]] = []
    for cl in review_task(folder.name, reviewer_id, claims):
        cid = cl["claim_id"]
        if plant is not None and cid == plant["claim_id"]:
            item_p: dict[str, Any] = {
                "claim_id": cid,
                "verdict": planted_verdict,
                "quote": "A sentence from the paper.",
                "where": "Results",
            }
            if planted_verdict == "conflicts":
                item_p["note"] = "Planted check flipped."
            verdicts.append(item_p)
            continue
        spec = verdicts_by_cid.get(cid, {"verdict": default_verdict})
        verdict = spec["verdict"]
        item: dict[str, Any] = {"claim_id": cid, "verdict": verdict}
        if verdict == "cannot_check":
            item["note"] = spec.get("note", "Cannot inspect figure panel.")
        else:
            item["quote"] = spec.get("quote", "A sentence from the paper.")
            item["where"] = spec.get("where", "Results")
            if verdict == "conflicts" or spec.get("overclaim") is True or spec.get("data_supports") in ("no", "unclear"):
                item["note"] = spec.get("note", "Reviewer note.")
            if spec.get("overclaim") is not None:
                item["overclaim"] = spec["overclaim"]
            if spec.get("data_supports") is not None:
                item["data_supports"] = spec["data_supports"]
        verdicts.append(item)

    doc: dict[str, Any] = {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": hashlib.sha256(raw).hexdigest(),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "fake-model",
            "reviewed_at": "2026-12-08",
        },
        "verdicts": verdicts,
    }
    if use_content_hash:
        doc["claims_content_sha256"] = claims_content_sha256(raw)
    rpath = folder / "reviews" / f"{reviewer.lower()}.yaml"
    rpath.parent.mkdir(exist_ok=True)
    rpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return rpath


# ------------------------------------------------------------------ 1. Contributor refusal


@pytest.mark.parametrize(
    "bad_value",
    ["unverified", "machine_verified", "reader_verified", "disputed", "custom", None, True],
)
def test_contributor_claims_yaml_refuses_every_verification_status_value(
    tmp_path: Path, reg: Registry, bad_value: Any
) -> None:
    papers = tmp_path / "papers"
    quote = "FAKE_GENE_A RNA was elevated in synthetic fixture condition A."
    bio = _bio_claim("PMC0000801.c01", quote=quote)
    bio["verification_status"] = bad_value
    folder = _write_v03_entry(papers, "PMC0000801", [bio])

    errs = validate_entry(folder, reg=reg)
    assert errs and any("verification_status" in e for e in errs), errs

    out = paper_check_v02.check_entry(folder, fetch=False)
    assert out["result"] == "refused"
    assert any(e["kind"] == "FORMAT" and "verification_status" in e["message"] for e in out["errors"])

    # Also refused on method_performance claims in 0.3
    mp = _method_claim("PMC0000802.m01", "FakeMethodA outperformed FakeBaselineB on held-out data.")
    mp["verification_status"] = bad_value
    folder_mp = _write_v03_entry(papers, "PMC0000802", [mp])
    errs_mp = validate_entry(folder_mp, reg=reg)
    assert errs_mp and any("verification_status" in e for e in errs_mp), errs_mp

    # Also refused on v0.2 document validation
    docs_v02 = {
        "paper": yaml.safe_load((folder / "paper.yaml").read_text(encoding="utf-8")),
        "experiments": yaml.safe_load((folder / "experiments.yaml").read_text(encoding="utf-8")),
        "claims": yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8")),
    }
    for d in docs_v02.values():
        d["schema_version"] = "0.2"
    docs_v02["claims"]["claims"][0]["verification_status"] = bad_value
    errs_v02 = validate_entry_docs(docs_v02, reg=reg)
    assert errs_v02 and any("verification_status" in e for e in errs_v02), errs_v02

    # Also refused on single-document claims validation and top-level claims.yaml
    claims_only = copy.deepcopy(yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8")))
    errs_single = validate(claims_only, "claims")
    assert errs_single and any("verification_status" in e for e in errs_single), errs_single


@pytest.mark.parametrize(
    "bad_key",
    ["verification_status", "verification status", "verification-status", "Verification  Status", "  verification-status  "],
)
def test_contributor_claims_yaml_refuses_qualifier_named_verification_status(
    tmp_path: Path, reg: Registry, bad_key: str
) -> None:
    bio = _bio_claim("PMC0000801.c01", quote="SYNTH_GENE_A RNA was elevated in synthetic fixture condition A.")
    bio["qualifiers"] = {bad_key: "reader_verified"}
    folder = _write_v03_entry(tmp_path / "papers", "PMC0000801", [bio])
    errs = validate_entry(folder, reg=reg)
    assert errs and any(bad_key.strip() in e for e in errs), errs


def test_v01_checker_refuses_contributor_verification_status(tmp_path: Path) -> None:
    folder = tmp_path / "PMC10724693"
    shutil.copytree(V01_ENTRY, folder)
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["verification_status"] = "unverified"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    res = check_paper_dir(folder, repo_root=REPO_ROOT, trusted_text_dir=V01_CORPUS)
    assert not res.passed
    assert any("verification_status" in err for err in res.hard_errors), res.hard_errors


def test_checked_in_papers_never_declare_verification_status() -> None:
    papers_root = REPO_ROOT / "papers"
    offenders: list[str] = []
    for cpath in sorted(papers_root.glob("*/*/claims.yaml")):
        doc = yaml.safe_load(cpath.read_text(encoding="utf-8")) or {}
        if "verification_status" in doc:
            offenders.append(str(cpath.relative_to(REPO_ROOT)))
        for cl in doc.get("claims") or []:
            if isinstance(cl, dict) and "verification_status" in cl:
                offenders.append(f"{cpath.relative_to(REPO_ROOT)}:{cl.get('claim_id')}")
    assert offenders == []


# ------------------------------------------------------------------ 2. Grounding & status derivation


@pytest.mark.parametrize("text_source", ["fetched", "cache"])
def test_open_access_grounding_sets_machine_verified_and_writes_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text_source: str
) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    pmcid = "PMC0000803"
    quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."
    claims = [
        _bio_claim("c01", rests_on="text", quote=quote),
        _bio_claim("c02", rests_on="figure", quote=None),
    ]
    folder = _write_v03_entry(papers, pmcid, claims)
    article_text = f"# Fake Title\n\n## Results\n\n[Figure 1]\n{quote}\n"

    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(article_text, text_source, {"pmcid": pmcid}, "europepmc", [], None),
    )

    rc = check_paper_main([str(folder), "--verifications-dir", str(vdir), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "passed"
    assert out["verification_status"] == {
        f"{pmcid}.c01": "machine_verified",
        f"{pmcid}.c02": "unverified",
    }

    artifact = vdir / f"{pmcid}.claims.json"
    assert artifact.is_file()
    assert not (folder / f"{pmcid}.claims.json").exists()
    assert read_machine_verifications(pmcid, vdir, claims_raw=(folder / "claims.yaml").read_bytes()) == {f"{pmcid}.c01"}

    # Comment-only edit preserves content hash and keeps machine_verified valid
    (folder / "claims.yaml").write_text(
        (folder / "claims.yaml").read_text(encoding="utf-8") + "# harmless comment\n",
        encoding="utf-8",
    )
    assert read_machine_verifications(pmcid, vdir, claims_raw=(folder / "claims.yaml").read_bytes()) == {f"{pmcid}.c01"}

    # Content edit invalidates stale grounding artifact
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["direction"] = "decrease"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    assert read_machine_verifications(pmcid, vdir, claims_raw=(folder / "claims.yaml").read_bytes()) == set()


def test_local_text_file_and_closed_access_do_not_earn_machine_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."
    oa_folder = _write_v03_entry(papers, "PMC0000804", [_bio_claim("c01", rests_on="text", quote=quote)])
    txt = tmp_path / "local.txt"
    txt.write_text(f"## Results\n{quote}\n", encoding="utf-8")

    # --text FILE states no article identifiers, so never machine_verified
    out_file = paper_check_v02.check_entry(oa_folder, text_file=txt, fetch=False, verifications_dir=vdir)
    assert out_file["result"] == "passed"
    assert out_file["verification_status"] == {"PMC0000804.c01": "unverified"}
    assert not (vdir / "PMC0000804.claims.json").exists()

    # Closed access stays unverified even if --no-fetch or --text
    from a4b.grounding import sentence_sha256

    closed_folder = _write_v03_entry(
        papers,
        "PMC0000805",
        [
            {
                **_bio_claim("c01", rests_on="text", quote=None),
                "locator": {
                    "section": "Results",
                    "sentence_sha256": sentence_sha256(quote),
                    "short_anchor": "SYNTH_GENE_A RNA increased",
                },
            }
        ],
        access_status="closed_access",
        license_name=None,
    )
    out_closed_unchecked = paper_check_v02.check_entry(closed_folder, fetch=True, verifications_dir=vdir)
    assert out_closed_unchecked["result"] == "not checked"
    assert out_closed_unchecked["verification_status"] == {"PMC0000805.c01": "unverified"}
    out_closed_local = paper_check_v02.check_entry(closed_folder, text_file=txt, fetch=False, verifications_dir=vdir)
    assert out_closed_local["result"] == "passed"
    assert out_closed_local["verification_status"] == {"PMC0000805.c01": "unverified"}
    assert not (vdir / "PMC0000805.claims.json").exists()

    # free_to_read_no_reuse: fetched/cached grounded hash+short_anchor earns machine_verified;
    # figure-only without text locator stays unverified; --text FILE stays unverified
    nr_pmcid = "PMC0000825"
    nr_quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."
    nr_folder = _write_v03_entry(
        papers,
        nr_pmcid,
        [
            {
                **_bio_claim("c01", rests_on="text", quote=None),
                "locator": {
                    "section": "Results",
                    "sentence_sha256": sentence_sha256(nr_quote),
                    "short_anchor": "SYNTH_GENE_A RNA increased",
                },
            },
            _bio_claim("c02", rests_on="figure", quote=None),
        ],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    out_nr_local = paper_check_v02.check_entry(nr_folder, text_file=txt, fetch=False, verifications_dir=vdir)
    assert out_nr_local["result"] == "passed"
    assert out_nr_local["verification_status"] == {
        f"{nr_pmcid}.c01": "unverified",
        f"{nr_pmcid}.c02": "unverified",
    }
    assert not (vdir / f"{nr_pmcid}.claims.json").exists()

    nr_text = f"## Results\n[Figure 1]\n{nr_quote}\n"
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(nr_text, "fetched", {"pmcid": nr_pmcid}, "europepmc", [], None),
    )
    out_nr_fetched = paper_check_v02.check_entry(nr_folder, verifications_dir=vdir)
    assert out_nr_fetched["result"] == "passed"
    assert out_nr_fetched["verification_status"] == {
        f"{nr_pmcid}.c01": "machine_verified",
        f"{nr_pmcid}.c02": "unverified",
    }
    assert read_machine_verifications(nr_pmcid, vdir, claims_raw=(nr_folder / "claims.yaml").read_bytes()) == {
        f"{nr_pmcid}.c01"
    }


def test_verification_artifact_refuses_symlinks_null_hash_and_unsafe_paper_id(tmp_path: Path) -> None:
    target = tmp_path / "real_target.json"
    target.write_text("{}", encoding="utf-8")
    vdir = tmp_path / "trusted_verifications"
    vdir.mkdir()
    (vdir / "PMC0000806.claims.json").symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        read_machine_verifications("PMC0000806", vdir)

    # Symlinked verifications_dir is refused on read
    real_vdir = tmp_path / "real_vdir"
    real_vdir.mkdir()
    sym_vdir = tmp_path / "sym_vdir"
    sym_vdir.symlink_to(real_vdir, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        read_machine_verifications("PMC0000806", sym_vdir)

    # Symlinked destination artifact is refused on both write and remove (without unlinking target)
    entry_dir = _write_v03_entry(
        tmp_path / "papers",
        "PMC0000806",
        [_bio_claim("c01", quote="SYNTH_GENE_A RNA increased.")],
    )
    with pytest.raises(ValueError, match="symbolic link"):
        write_claim_verifications(
            entry_dir,
            vdir,
            {"PMC0000806.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )
    with pytest.raises(ValueError, match="symbolic link"):
        remove_claim_verifications("PMC0000806", vdir)
    assert (vdir / "PMC0000806.claims.json").is_symlink()
    assert target.is_file()

    # Missing, null, or unhashed artifact fails closed; claims_raw=None also returns empty
    raw_claims = (entry_dir / "claims.yaml").read_bytes()
    for extra in ({"claims_content_sha256": None}, {}):
        bad_doc = {
            "schema_version": "claim-verification-0.1",
            "paper_id": "PMC0000808",
            **extra,
            "claims": {"PMC0000808.c01": {"status": "machine_verified", "grounded_quote": True}},
        }
        (real_vdir / "PMC0000808.claims.json").write_text(json.dumps(bad_doc), encoding="utf-8")
        with pytest.raises(ValueError, match="claims_content_sha256"):
            read_machine_verifications("PMC0000808", real_vdir, claims_raw=raw_claims)

    valid_doc = {
        "schema_version": "claim-verification-0.1",
        "paper_id": "PMC0000809",
        "claims_content_sha256": claims_content_sha256(raw_claims),
        "claims": {"PMC0000809.c01": {"status": "machine_verified", "grounded_quote": True}},
    }
    (real_vdir / "PMC0000809.claims.json").write_text(json.dumps(valid_doc), encoding="utf-8")
    assert read_machine_verifications("PMC0000809", real_vdir, claims_raw=None) == set()

    # Refuses to write when claims.yaml cannot be hashed
    bad_entry = tmp_path / "bad_entry"
    shutil.copytree(entry_dir, bad_entry)
    (bad_entry / "claims.yaml").write_text(":\n  - [unclosed\n", encoding="utf-8")
    with pytest.raises(ValueError):
        write_claim_verifications(
            bad_entry,
            real_vdir,
            {"PMC0000806.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )

    # Unsafe paper_id (path traversal) is refused even when a matching file exists outside vdir
    sub_vdir = tmp_path / "sub" / "trusted_verifications"
    sub_vdir.mkdir(parents=True)
    evil_doc = {
        "schema_version": "claim-verification-0.1",
        "paper_id": "../evil",
        "claims_content_sha256": claims_content_sha256(raw_claims),
        "claims": {"../evil.c01": {"status": "machine_verified", "grounded_quote": True}},
    }
    (tmp_path / "sub" / "evil.claims.json").write_text(json.dumps(evil_doc), encoding="utf-8")
    assert read_machine_verifications("../evil", sub_vdir, claims_raw=raw_claims) == set()


def test_failed_open_access_check_does_not_verify_and_withdraws_old_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    pmcid = "PMC0000810"
    quote = "SYNTH_GENE_A RNA rose in synthetic fixture condition A."
    folder = _write_v03_entry(papers, pmcid, [_bio_claim("c01", quote=quote)])

    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(
            f"## Results\n{quote}\n", "fetched", {"pmcid": pmcid}, "europepmc", [], None
        ),
    )
    first = paper_check_v02.check_entry(folder, verifications_dir=vdir)
    assert first["result"] == "passed"
    assert first["verification_status"] == {f"{pmcid}.c01": "machine_verified"}
    assert (vdir / f"{pmcid}.claims.json").is_file()

    # Re-check against fetched text missing the quote: result != "passed" -> unverified and old artifact withdrawn
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(
            "## Results\nUnrelated synthetic text.\n", "fetched", {"pmcid": pmcid}, "europepmc", [], None
        ),
    )
    failed = paper_check_v02.check_entry(folder, verifications_dir=vdir)
    assert failed["result"] == "refused"
    assert failed["verification_status"] == {f"{pmcid}.c01": "unverified"}
    assert read_machine_verifications(pmcid, vdir, claims_raw=(folder / "claims.yaml").read_bytes()) == set()

    # Format/schema failure on re-check also withdraws an earlier valid artifact
    assert paper_check_v02.check_entry(folder, verifications_dir=vdir)["result"] != "passed"
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(
            f"## Results\n{quote}\n", "fetched", {"pmcid": pmcid}, "europepmc", [], None
        ),
    )
    assert paper_check_v02.check_entry(folder, verifications_dir=vdir)["result"] == "passed"
    assert (vdir / f"{pmcid}.claims.json").is_file()
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["verification_status"] = "reader_verified"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    fmt_failed = paper_check_v02.check_entry(folder, verifications_dir=vdir)
    assert fmt_failed["result"] == "refused"
    assert any(e["kind"] == "FORMAT" for e in fmt_failed["errors"])
    assert not (vdir / f"{pmcid}.claims.json").exists()


def test_nonreuse_missing_or_blank_short_anchor_never_earns_machine_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from a4b.grounding import sentence_sha256

    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    pmcid = "PMC0000828"
    quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A donors."
    sha = sentence_sha256(quote)

    for bad_locator in (
        {"section": "Results", "sentence_sha256": sha},
        {"section": "Results", "sentence_sha256": sha, "short_anchor": None},
        {"section": "Results", "sentence_sha256": sha, "short_anchor": "   "},
    ):
        entry = {
            "paper": {"paper_id": pmcid, "access_status": "free_to_read_no_reuse"},
            "claims": {"claims": [{"claim_id": "c01", "locator": bad_locator}]},
        }
        assert machine_statuses_from_check(entry, {"result": "passed", "text_source": "fetched"}) == {
            f"{pmcid}.c01": "unverified"
        }

    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            {
                **_bio_claim("c01", rests_on="text", quote=None),
                "locator": {"section": "Results", "sentence_sha256": sha, "short_anchor": None},
            }
        ],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(
            f"## Results\n{quote}\n", "fetched", {"pmcid": pmcid}, "europepmc", [], None
        ),
    )
    out = paper_check_v02.check_entry(folder, verifications_dir=vdir)
    assert out["result"] == "passed"
    assert out["verification_status"] == {f"{pmcid}.c01": "unverified"}
    assert read_machine_verifications(pmcid, vdir, claims_raw=(folder / "claims.yaml").read_bytes()) == set()


def test_derivation_precedence_and_review_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Unit matrix for derive_claim_verification_status
    assert derive_claim_verification_status(machine_verified=False, verdicts=[]) == "unverified"
    assert derive_claim_verification_status(machine_verified=False, verdicts=[{"verdict": "cannot_check"}]) == "unverified"
    assert derive_claim_verification_status(machine_verified=True, verdicts=[]) == "machine_verified"
    assert derive_claim_verification_status(machine_verified=True, verdicts=[{"verdict": "cannot_check"}]) == "machine_verified"
    assert derive_claim_verification_status(machine_verified=False, verdicts=[{"verdict": "agrees"}]) == "reader_verified"
    assert derive_claim_verification_status(machine_verified=True, verdicts=[{"verdict": "different_form"}]) == "reader_verified"
    assert (
        derive_claim_verification_status(
            machine_verified=True,
            verdicts=[{"verdict": "agrees"}, {"verdict": "cannot_check"}],
        )
        == "reader_verified"
    )
    assert (
        derive_claim_verification_status(
            machine_verified=True,
            verdicts=[{"verdict": "agrees"}, {"verdict": "conflicts"}],
        )
        == "disputed"
    )
    assert derive_claim_verification_status(machine_verified=False, verdicts=[{"verdict": "conflicts"}]) == "disputed"
    assert (
        derive_claim_verification_status(
            machine_verified=True,
            verdicts=[{"verdict": "different_form", "overclaim": True}],
        )
        == "disputed"
    )
    assert (
        derive_claim_verification_status(
            machine_verified=True,
            verdicts=[{"verdict": "agrees", "data_supports": "no"}],
        )
        == "disputed"
    )

    # Integration with reviews on disk inside a git repository: stale/invalid/self reviews are handled properly
    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=fake", "-c", "user.email=fake", "-c", "commit.gpgsign=false", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    pmcid = "PMC0000807"
    q1 = "SYNTH_GENE_A increased in synthetic fixture condition A."
    q2 = "SYNTH_GENE_A decreased in synthetic fixture condition A."
    q3 = "SYNTH_GENE_B increased in synthetic fixture condition A."
    q5 = "SYNTH_GENE_B decreased in synthetic fixture condition A."
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _bio_claim("c01", direction="increase", quote=q1),
            _bio_claim("c02", direction="decrease", quote=q2),
            _bio_claim("c03", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="increase", quote=q3),
            _bio_claim("c04", rests_on="figure", quote=None),
            _bio_claim("c05", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="decrease", quote=q5),
        ],
        contributor="fake-author-a",
    )
    txt = f"## Results\n[Figure 1]\n{q1}\n{q2}\n{q3}\n{q5}\n"
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(txt, "fetched", {"pmcid": pmcid}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(folder, verifications_dir=vdir)["result"] == "passed"
    _git("init", "-q")
    _git("add", "-A")
    _git("commit", "-q", "-m", "initial entry")

    # Self-review by login (valid GitHub handle) must be refused by self-review rule, not schema
    _write_review(folder, "fake-author-a", 101, {"c01": {"verdict": "agrees"}, "c04": {"verdict": "agrees"}})
    invalids: list[dict[str, str]] = []
    assert paper_claim_verdicts(papers, invalid_reviews=invalids) == {}
    assert any("is the paper's contributor" in item["reason"] for item in invalids), invalids
    statuses_self_only = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses_self_only == {
        f"{pmcid}.c01": "machine_verified",
        f"{pmcid}.c02": "machine_verified",
        f"{pmcid}.c03": "machine_verified",
        f"{pmcid}.c04": "unverified",
        f"{pmcid}.c05": "machine_verified",
    }
    (folder / "reviews" / "fake-author-a.yaml").unlink()

    # Self-review by numeric contributor_id from data.yaml (different handle) must also be refused
    (folder / "data.yaml").write_text(
        yaml.safe_dump(
            {"schema_version": "0.3", "paper_id": pmcid, "provenance": {"contributor_id": 909}, "tables": []},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _write_review(folder, "fake-other-handle", 909, {"c01": {"verdict": "agrees"}, "c04": {"verdict": "agrees"}})
    invalids_id: list[dict[str, str]] = []
    assert paper_claim_verdicts(papers, invalid_reviews=invalids_id) == {}
    assert any("reviewer_id 909 is the paper's contributor" in item["reason"] for item in invalids_id), invalids_id
    assert resolve_papers_verification_statuses(papers, verifications_dir=vdir) == statuses_self_only
    (folder / "reviews" / "fake-other-handle.yaml").unlink()
    (folder / "data.yaml").unlink()

    # Two independent reviewers: c01 agrees+different_form (reader_verified), c02 agrees+conflicts (disputed),
    # c03 cannot_check (stays machine_verified), c04 cannot_check (stays unverified), c05 agrees+agrees (reader_verified)
    _write_review(
        folder,
        "fake-rev-one",
        201,
        {
            "c01": {"verdict": "agrees"},
            "c02": {"verdict": "agrees"},
            "c03": {"verdict": "cannot_check"},
            "c04": {"verdict": "cannot_check"},
            "c05": {"verdict": "agrees"},
        },
    )
    _write_review(
        folder,
        "fake-rev-two",
        202,
        {
            "c01": {"verdict": "different_form"},
            "c02": {"verdict": "conflicts"},
            "c03": {"verdict": "cannot_check"},
            "c04": {"verdict": "cannot_check"},
            "c05": {"verdict": "agrees"},
        },
    )
    _git("add", "-A")
    _git("commit", "-q", "-m", "reviews")
    statuses = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses == {
        f"{pmcid}.c01": "reader_verified",
        f"{pmcid}.c02": "disputed",
        f"{pmcid}.c03": "machine_verified",
        f"{pmcid}.c04": "unverified",
        f"{pmcid}.c05": "reader_verified",
    }

    # Case (i): Stale review in git history after editing c01 only:
    # unchanged disputed c02 remains disputed; edited c01 and unchanged reader_verified c05 drop to unverified
    cdoc = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "edited claim content after review"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git("add", "-A")
    _git("commit", "-q", "-m", "edit c01")
    statuses_after_edit = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses_after_edit == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "disputed",
        f"{pmcid}.c03": "unverified",
        f"{pmcid}.c04": "unverified",
        f"{pmcid}.c05": "unverified",
    }

    # Unchanged disputed c02 stays disputed even if a current plant-catching review agrees on c02
    rev_unchanged = _write_review(
        folder,
        "fake-rev-unchanged",
        205,
        {
            "c01": {"verdict": "cannot_check"},
            "c02": {"verdict": "agrees"},
            "c03": {"verdict": "cannot_check"},
            "c04": {"verdict": "cannot_check"},
            "c05": {"verdict": "cannot_check"},
        },
    )
    assert resolve_papers_verification_statuses(papers, verifications_dir=vdir)[f"{pmcid}.c02"] == "disputed"
    rev_unchanged.unlink()

    # Case (ii): Disputed claim c02 itself edited with no new review yet -> stays disputed
    cdoc["claims"][1]["notes"] = "edited disputed claim"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    _git("add", "-A")
    _git("commit", "-q", "-m", "edit c02")
    assert resolve_papers_verification_statuses(papers, verifications_dir=vdir)[f"{pmcid}.c02"] == "disputed"

    # Case (iv): Disputed claim c02 edited + current missed-plant review agrees -> stays disputed (cannot clear)
    missed_rev = _write_review(
        folder,
        "fake-missed-plant",
        203,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}},
        planted_verdict="agrees",
    )
    _git("add", "-A")
    _git("commit", "-q", "-m", "missed-plant review")
    statuses_missed = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses_missed[f"{pmcid}.c01"] == "unverified"
    assert statuses_missed[f"{pmcid}.c02"] == "disputed"

    # Case (iii): Disputed claim c02 edited + current plant-catching review agrees -> clears stale dispute to reader_verified
    _write_review(
        folder,
        "fake-rev-three",
        204,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "agrees"}, "c03": {"verdict": "cannot_check"}, "c04": {"verdict": "cannot_check"}, "c05": {"verdict": "cannot_check"}},
    )
    _git("add", "-A")
    _git("commit", "-q", "-m", "plant-catching review after edit")
    statuses_cleared = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses_cleared[f"{pmcid}.c02"] == "reader_verified"
    assert statuses_cleared[f"{pmcid}.c01"] == "reader_verified"


def test_planted_check_gate_blocks_reader_verified_but_keeps_disputes(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    vdir.mkdir()
    pmcid = "PMC0000826"
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _bio_claim("c01", direction="increase"),
            _bio_claim("c02", direction="decrease"),
            _bio_claim("c03", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="increase"),
            _bio_claim("c04", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="fake-author-b",
    )
    # (a) Missed-plant review grants zero reader_verified, while (c) its own conflicts/overclaim still produce disputed
    _write_review(
        folder,
        "fake-rubber-stamp",
        401,
        {
            "c01": {"verdict": "agrees"},
            "c02": {"verdict": "different_form"},
            "c03": {"verdict": "conflicts"},
            "c04": {"verdict": "different_form", "overclaim": True},
        },
        planted_verdict="agrees",
    )
    invalids: list[dict[str, str]] = []
    paper_claim_verdicts(papers, invalid_reviews=invalids)
    assert invalids == []
    statuses = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "unverified",
        f"{pmcid}.c03": "disputed",
        f"{pmcid}.c04": "disputed",
    }


def test_planted_check_gate_uses_first_filing_matching_review_tally(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vdir.mkdir(parents=True)
    pmcid = "PMC0000827"
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _bio_claim("c01", direction="increase"),
            _bio_claim("c02", direction="decrease"),
            _bio_claim("c03", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="increase"),
        ],
        contributor="fake-author-c",
    )

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=fake", "-c", "user.email=fake", "-c", "commit.gpgsign=false", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    _git("init", "-q")
    _git("add", "-A")
    _git("commit", "-q", "-m", "entry")

    # First filing misses the planted check; a later amendment changes the planted verdict to conflicts.
    _write_review(
        folder,
        "fake-amended-rev",
        402,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "conflicts"}, "c03": {"verdict": "agrees"}},
        planted_verdict="agrees",
    )
    _git("add", "-A")
    _git("commit", "-q", "-m", "first filing misses plant")

    _write_review(
        folder,
        "fake-amended-rev",
        402,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "conflicts"}, "c03": {"verdict": "agrees"}},
        planted_verdict="conflicts",
    )
    _git("add", "-A")
    _git("commit", "-q", "-m", "amend planted claim to conflicts")

    tally = review_tally(papers)
    assert tally["fake-amended-rev"]["planted"] == 1
    assert tally["fake-amended-rev"]["caught"] == 0
    assert tally["fake-amended-rev"]["reviews"] == 0

    statuses = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "disputed",
        f"{pmcid}.c03": "unverified",
    }


def test_planted_check_gate_blocks_disqualified_first_filing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vdir.mkdir(parents=True)
    pmcid = "PMC0000829"
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _bio_claim("c01", direction="increase"),
            _bio_claim("c02", direction="decrease"),
            _bio_claim("c03", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="increase"),
        ],
        contributor="fake-author-d",
    )

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=fake", "-c", "user.email=fake", "-c", "commit.gpgsign=false", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    _git("init", "-q", "-b", "main")
    _git("add", "-A")
    _git("commit", "-q", "-m", "entry")

    # Add a review on a side branch and merge with --no-ff so its first filing lands in a merge commit
    _git("checkout", "-q", "-b", "rev-branch")
    _write_review(
        folder,
        "fake-merge-rev",
        403,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "conflicts"}, "c03": {"verdict": "agrees"}},
        planted_verdict="conflicts",
    )
    _git("add", "-A")
    _git("commit", "-q", "-m", "review on branch")
    _git("checkout", "-q", "main")
    _git("merge", "--no-ff", "--no-edit", "-q", "rev-branch")

    unscored: list[dict[str, str]] = []
    tally = review_tally(papers, stale_reviews=unscored)
    assert tally == {}
    assert any(item["reason"] == FIRST_FILING_MERGE_COMMIT for item in unscored), unscored

    statuses = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "disputed",
        f"{pmcid}.c03": "unverified",
    }


def test_no_plant_candidate_review_never_earns_reader_verified_and_keeps_tally(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    vdir.mkdir()
    pmcid = "PMC0000972"
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _method_claim("m01", "FakeMethodA outperformed FakeBaselineB on dataset one.", significance="not_reported"),
            _method_claim("m02", "FakeMethodA outperformed FakeBaselineB on dataset two.", significance="not_reported"),
        ],
        contributor="fake-author-no-plant",
    )
    claims = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))["claims"]
    assert planted_check(pmcid, 405, claims) is None

    _write_review(folder, "fake-no-plant-rev", 405, {}, default_verdict="agrees")
    statuses = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses == {
        f"{pmcid}.m01": "unverified",
        f"{pmcid}.m02": "unverified",
    }
    assert review_tally(papers) == {
        "fake-no-plant-rev": {"login": "fake-no-plant-rev", "reviews": 1, "planted": 0, "caught": 0}
    }

    _write_review(folder, "fake-no-plant-dispute", 406, {"m02": {"verdict": "conflicts"}}, default_verdict="agrees")
    statuses_disputed = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert statuses_disputed == {
        f"{pmcid}.m01": "unverified",
        f"{pmcid}.m02": "disputed",
    }


def test_missed_plant_review_never_earns_reader_verified_in_export(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema", "src"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    (repo / "scripts").mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vdir.mkdir()
    pmcid = "PMC0000830"
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _bio_claim("c01", direction="increase", quote="SYNTH_GENE_A RNA increased."),
            _bio_claim("c02", direction="decrease", quote="SYNTH_GENE_A RNA decreased."),
        ],
        contributor="fake-author-e",
    )
    _write_review(
        folder,
        "fake-missed-export-rev",
        404,
        {"c01": {"verdict": "agrees"}, "c02": {"verdict": "conflicts"}},
        planted_verdict="agrees",
    )

    verdicts_out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    review_disagreement(papers, verdicts_out=verdicts_out)
    assert resolve_papers_verification_statuses(papers, verifications_dir=vdir, verdicts_by_paper=verdicts_out) == {
        f"{pmcid}.c01": "unverified",
        f"{pmcid}.c02": "disputed",
    }

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1796774400")
    monkeypatch.setenv("GITHUB_SHA", "abcdef1")
    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data([DISEASE], papers, views, exp_dir, reg=reg, release_dir=rel_dir, repo_root=repo)

    disease_doc = json.loads((exp_dir / DISEASE_JSON).read_text(encoding="utf-8"))
    by_claim_disease = {c["claim_id"]: c["status"] for c in disease_doc["claims"]}
    assert by_claim_disease[f"{pmcid}.c01"] == "unverified"
    assert by_claim_disease[f"{pmcid}.c02"] == "disputed"

    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    by_claim_cmap = {
        c["claim_id"]: c["verification_status"]
        for lk in cm_doc["links"]
        for p in lk["papers"]
        for c in p["claims"]
    }
    assert by_claim_cmap == {f"{pmcid}.c01": "unverified", f"{pmcid}.c02": "disputed"}


# ------------------------------------------------------------------ 3. End-to-end compilation & export propagation


@pytest.mark.slow
def test_verification_status_propagates_to_exports_sqlite_compiler_and_paper_shards(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema", "src"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    (repo / "scripts").mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    # Paper 1: open_access_reuse, passes machine grounding + receives reviews covering reader_verified, disputed,
    # machine_verified (via cannot_check), and unverified (figure-only without quote), plus a method_performance claim
    p1 = "PMC0000811"
    q_p1_c1 = "SYNTH_GENE_A RNA was elevated in synthetic fixture condition A."
    q_p1_c2 = "SYNTH_GENE_B RNA was elevated in synthetic fixture condition A."
    q_p1_m1 = "FakeMethodA outperformed FakeBaselineB on synthetic fixture classification."
    f1 = _write_v03_entry(
        papers,
        p1,
        [
            _bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q_p1_c1),
            _bio_claim("c02", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote=q_p1_c2),
            _bio_claim("c03", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", rests_on="figure", quote=None),
            _method_claim("m01", q_p1_m1),
        ],
        contributor="fake_contrib_one",
    )
    txt1 = f"## Results\n[Figure 1]\n{q_p1_c1}\n{q_p1_c2}\n{q_p1_m1}\n"
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(txt1, "fetched", {"pmcid": p1}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(f1, verifications_dir=vdir)["result"] == "passed"
    assert validate_entry(f1, reg=reg) == []

    # Review: c01 -> agrees (reader_verified), c02 -> conflicts (disputed), c03 -> cannot_check (unverified), m01 -> cannot_check (machine_verified)
    _write_review(
        f1,
        "fake-reader-alpha",
        301,
        {
            "c01": {"verdict": "agrees"},
            "c02": {"verdict": "conflicts"},
            "c03": {"verdict": "cannot_check"},
            "m01": {"verdict": "cannot_check"},
        },
    )

    # Paper 2: open_access_reuse without review or machine grounding artifact -> unverified,
    # and a second claim in another paper with machine grounding only -> machine_verified
    p2 = "PMC0000812"
    q_p2_c1 = "SYNTH_GENE_A RNA was also elevated in an independent synthetic cohort."
    f2 = _write_v03_entry(
        papers,
        p2,
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q_p2_c1)],
        contributor="fake_contrib_two",
    )
    assert validate_entry(f2, reg=reg) == []

    p3 = "PMC0000813"
    q_p3_c1 = "SYNTH_GENE_B RNA was elevated in a third synthetic cohort."
    f3 = _write_v03_entry(
        papers,
        p3,
        [_bio_claim("c01", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote=q_p3_c1)],
        contributor="fake_contrib_three",
    )
    txt3 = f"## Results\n{q_p3_c1}\n"
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(txt3, "fetched", {"pmcid": p3}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(f3, verifications_dir=vdir)["result"] == "passed"

    expected_statuses = {
        f"{p1}.c01": "reader_verified",
        f"{p1}.c02": "disputed",
        f"{p1}.c03": "unverified",
        f"{p1}.m01": "machine_verified",
        f"{p2}.c01": "unverified",
        f"{p3}.c01": "machine_verified",
    }

    # 1. export_site_data + map_sqlite
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1796774400")
    monkeypatch.setenv("GITHUB_SHA", "abcdef1")
    exp_dir = tmp_path / "export"
    rel_dir = tmp_path / "release"
    export_site_data(
        [DISEASE],
        papers,
        views,
        exp_dir,
        reg=reg,
        release_dir=rel_dir,
        repo_root=repo,
    )

    disease_doc = json.loads((exp_dir / DISEASE_JSON).read_text(encoding="utf-8"))
    schema = json.loads(site.SCHEMA_FILE.read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(disease_doc)) == []

    by_claim_disease = {c["claim_id"]: c for c in disease_doc["claims"]}
    for cid in (f"{p1}.c01", f"{p1}.c02", f"{p1}.c03", f"{p2}.c01", f"{p3}.c01"):
        assert by_claim_disease[cid]["status"] == expected_statuses[cid]
        assert by_claim_disease[cid]["status_label"] == VERIFICATION_LABELS[expected_statuses[cid]]

    # 2. claims_map.json
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    cm_schema = {"$defs": schema["$defs"], "$ref": "#/$defs/claimsMap"}
    assert list(jsonschema.Draft202012Validator(cm_schema).iter_errors(cm_doc)) == []
    assert list(web_build._sub_schema_validator(REPO_ROOT, "claimsMap").iter_errors(cm_doc)) == []

    by_claim_cmap = {
        c["claim_id"]: c
        for lk in cm_doc["links"]
        for p in lk["papers"]
        for c in p["claims"]
    }
    assert set(by_claim_cmap) == {f"{p1}.c01", f"{p1}.c02", f"{p1}.c03", f"{p2}.c01", f"{p3}.c01"}
    for cid, cobj in by_claim_cmap.items():
        assert cobj["verification_status"] == expected_statuses[cid]
        assert cobj["verification_status_label"] == VERIFICATION_LABELS[expected_statuses[cid]]

    # 3. a4b_map.sqlite
    conn = sqlite3.connect(rel_dir / MAP_SQLITE_FILENAME)
    try:
        sql_bio = {
            cid: (st, lbl)
            for cid, st, lbl in conn.execute(
                "SELECT claim_id, verification_status, verification_status_label FROM claims"
            )
        }
        assert sql_bio == {
            cid: (expected_statuses[cid], VERIFICATION_LABELS[expected_statuses[cid]])
            for cid in (f"{p1}.c01", f"{p1}.c02", f"{p1}.c03", f"{p2}.c01", f"{p3}.c01")
        }
        sql_mp = {
            cid: (st, lbl)
            for cid, st, lbl in conn.execute(
                "SELECT claim_id, verification_status, verification_status_label FROM method_performance_claims"
            )
        }
        assert sql_mp == {
            f"{p1}.m01": ("machine_verified", VERIFICATION_LABELS["machine_verified"]),
        }
        assert all(st in VERIFICATION_STATUSES for st, _ in (*sql_bio.values(), *sql_mp.values()))
    finally:
        conn.close()

    # 4. compile_map SQLite
    (tmp_path / "vectors").mkdir()
    compile_db = tmp_path / "a4b.sqlite"
    compile_map(tmp_path / "vectors", compile_db, repo_root=repo)
    c_conn = sqlite3.connect(compile_db)
    try:
        comp_claims = dict(c_conn.execute("SELECT claim_id, verification_status FROM claims"))
        comp_normal = dict(c_conn.execute("SELECT claim_id, verification_status FROM claims_normalised"))
        comp_mp = dict(c_conn.execute("SELECT claim_id, verification_status FROM method_performance_claims"))
        assert comp_claims == {cid: expected_statuses[cid] for cid in comp_claims}
        assert comp_normal == {cid: expected_statuses[cid] for cid in comp_normal}
        assert comp_mp == {f"{p1}.m01": "machine_verified"}
    finally:
        c_conn.close()

    # 5. disease_view
    dv = disease_view(DISEASE, papers, views, "open_core", reg)
    dv_statuses = {lk["claim_id"]: lk["claim_verification"] for lk in dv["links"]}
    assert dv_statuses == {
        f"{p1}.c01": "reader_verified",
        f"{p1}.c02": "disputed",
        f"{p1}.c03": "unverified",
        f"{p2}.c01": "unverified",
        f"{p3}.c01": "machine_verified",
    }

    # 6. Static site build + paper_pages shards
    site_out = tmp_path / "site_dist"
    web_build.build_first_slice(exp_dir, site_out, papers_root=papers, repo_root=REPO_ROOT)
    manifest = json.loads((site_out / paper_pages.MANIFEST_PATH).read_text(encoding="utf-8"))
    assert manifest["paper_count"] == 3
    shard_claims: dict[str, str] = {}
    for pid in (p1, p2, p3):
        sfile = site_out / "papers" / "shards" / f"{paper_pages.paper_shard_key(pid)}.json"
        sdoc = json.loads(sfile.read_text(encoding="utf-8"))
        for cl in sdoc["papers"][pid]["claims"]:
            cid = cl["id"] if cl["id"].startswith(pid + ".") else f"{pid}.{cl['id']}"
            shard_claims[cid] = cl["verification_status"]
    assert shard_claims == expected_statuses

    # 7. Shard validator refuses unknown verification_status, and shards never bleed another paper's status by raw claim_id
    bad_sfile = site_out / "papers" / "shards" / f"{paper_pages.paper_shard_key(p1)}.json"
    bad_shards = {
        key: (site_out / key).read_text(encoding="utf-8")
        for key in (
            paper_pages.MANIFEST_PATH,
            *(f"papers/shards/{paper_pages.paper_shard_key(pid)}.json" for pid in (p1, p2, p3)),
        )
    }
    bad_doc = json.loads(bad_sfile.read_text(encoding="utf-8"))
    bad_doc["papers"][p1]["claims"][0]["verification_status"] = "bogus_status"
    bad_shards[f"papers/shards/{paper_pages.paper_shard_key(p1)}.json"] = json.dumps(bad_doc)
    with pytest.raises(ValueError, match="verification_status"):
        paper_pages.validate_paper_shards(bad_shards)

    bleed_papers = tmp_path / "bleed_papers"
    p_a, p_b = "PMC0000821", "PMC0000822"
    _write_v03_entry(bleed_papers, p_a, [_bio_claim("c01", quote=q_p1_c1)], contributor="fake-contrib-a")
    _write_v03_entry(
        bleed_papers,
        p_b,
        [_bio_claim("c01", quote=q_p2_c1), _method_claim(f"{p_a}.c01", q_p1_m1)],
        contributor="fake-contrib-b",
    )
    bleed_export = {
        "papers": [
            {"paper_id": p_a, "entry_rel": f"papers/{p_a[:7]}/{p_a}", "title": "a", "contributor": "fake-contrib-a"},
            {"paper_id": p_b, "entry_rel": f"papers/{p_b[:7]}/{p_b}", "title": "b", "contributor": "fake-contrib-b"},
        ],
        "claims_map": {
            "links": [
                {
                    "papers": [
                        {"paper_id": p_a, "claims": [{"claim_id": f"{p_a}.c01", "verification_status": "reader_verified"}]},
                        {"paper_id": p_b, "claims": [{"claim_id": f"{p_b}.c01", "verification_status": "unverified"}]},
                    ]
                }
            ]
        },
    }
    bleed_shards = paper_pages.build_paper_shards(bleed_export, bleed_papers, github_repo="", papers_meta={})
    b_doc = json.loads(bleed_shards[f"papers/shards/{paper_pages.paper_shard_key(p_b)}.json"])
    b_statuses = {cl["id"]: cl["verification_status"] for cl in b_doc["papers"][p_b]["claims"]}
    assert b_statuses[f"{p_a}.c01"] == "unverified"


def test_build_paper_shards_raises_loudly_when_verification_import_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    _write_v03_entry(papers, "PMC0000831", [_bio_claim("c01", quote="SYNTH_GENE_A RNA increased.")])
    real_import = builtins.__import__

    def fake_import(name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        if name == "a4b.verification":
            raise ImportError("synthetic missing a4b.verification")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError, match="a4b.verification"):
        paper_pages.build_paper_shards({"papers": [], "claims_map": {"links": []}}, papers, github_repo="", papers_meta={})


def test_gate_refuses_edit_clearing_disputed_status_across_id_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import a4b.compiler as compiler_mod
    import a4b.normaliser as norm_mod
    import a4b.reviews as reviews_mod
    import a4b.site as site_mod

    repo = tmp_path / "repo"
    papers = repo / "papers"
    pmcid = "PMC0000941"
    rel_folder = f"papers/{pmcid[:7]}/{pmcid}"
    folder = _write_v03_entry(
        papers,
        pmcid,
        [
            _bio_claim("c01", direction="increase"),
            _bio_claim("c02", direction="decrease"),
            _bio_claim("c03", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="increase"),
            _bio_claim("c04", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", direction="decrease"),
        ],
        contributor="fake-author-gate",
    )
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True, exist_ok=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-c", "user.name=fake", "-c", "user.email=fake", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial entry")
    _write_review(folder, "fake-rev-earlier", 500, {"c01": {"verdict": "agrees"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "earlier review")
    cdoc_main = yaml.safe_load((folder / "claims.yaml").read_text(encoding="utf-8"))
    cdoc_main["claims"][0]["notes"] = "main edit making earlier review stale"
    (folder / "claims.yaml").write_text(yaml.safe_dump(cdoc_main, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "make earlier review stale on main")
    _write_review(folder, "fake-rev-gate", 501, {"c02": {"verdict": "conflicts"}})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "disputing review")
    for idx in (1, 2):
        (folder / "claims.yaml").write_text(
            (folder / "claims.yaml").read_text(encoding="utf-8") + f"# comment {idx}\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"comment edit {idx}")
    monkeypatch.setattr(reviews_mod, "MAX_HISTORY_VERSIONS", 1)

    assert resolve_papers_verification_statuses(papers, repo_root=repo).get(f"{pmcid}.c02") == "disputed"

    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "git":
            return real_run(cmd, **kwargs)
        if "check-paper" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "result": "passed",
                        "text_source": "fetched",
                        "identity": "checked against the article's own identifiers",
                        "licence": "checked against Europe PMC",
                    }
                ),
                stderr="",
            )
        n = sum(1 for t in cmd if str(t).endswith(".yaml"))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"scanned_count": n, "skipped_count": 0, "hits": []}), stderr=""
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "claims_map_input", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(site_mod, "claims_map", lambda *a, **kw: {})
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: {"invalid_reviews": []})
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)

    base_blobs = {
        "paper.yaml": (folder / "paper.yaml").read_bytes(),
        "experiments.yaml": (folder / "experiments.yaml").read_bytes(),
        "claims.yaml": (folder / "claims.yaml").read_bytes(),
        "reviews/fake-rev-earlier.yaml": (folder / "reviews" / "fake-rev-earlier.yaml").read_bytes(),
        "reviews/fake-rev-gate.yaml": (folder / "reviews" / "fake-rev-gate.yaml").read_bytes(),
    }
    base_claims_doc = yaml.safe_load(base_blobs["claims.yaml"].decode("utf-8"))
    edit_cls = gate.FileClassification(
        "edit", pmcid, pmcid[:7], rel_folder, {"claims.yaml": {"filename": f"{rel_folder}/claims.yaml"}}
    )

    # 1) Rename c02 -> c09; 2) delete+re-add c02 -> c10; 3) split c02 -> c02a/c02b; 4) plain deletion
    rename_doc = copy.deepcopy(base_claims_doc)
    rename_doc["claims"][1]["claim_id"] = "c09"

    readd_doc = copy.deepcopy(base_claims_doc)
    c02_copy = copy.deepcopy(readd_doc["claims"].pop(1))
    c02_copy["claim_id"] = "c10"
    readd_doc["claims"].append(c02_copy)

    split_doc = copy.deepcopy(base_claims_doc)
    c02_orig = split_doc["claims"].pop(1)
    c02a, c02b = copy.deepcopy(c02_orig), copy.deepcopy(c02_orig)
    c02a["claim_id"] = "c02a"
    c02b["claim_id"] = "c02b"
    split_doc["claims"].extend([c02a, c02b])

    delete_doc = copy.deepcopy(base_claims_doc)
    delete_doc["claims"].pop(1)

    for variant_doc in (rename_doc, readd_doc, split_doc, delete_doc):
        blobs = {**base_blobs, "claims.yaml": yaml.safe_dump(variant_doc, sort_keys=False).encode("utf-8")}
        out, errs = gate._stage_and_check_entry(repo, edit_cls, blobs)
        assert out is None
        assert any(f"edit would clear disputed status on {pmcid}.c02" in e for e in errs), errs

    # In-place edit keeping c02 remains disputed and passes staging
    inplace_doc = copy.deepcopy(base_claims_doc)
    inplace_doc["claims"][1]["notes"] = "clarified wording while keeping claim id"
    inplace_blobs = {**base_blobs, "claims.yaml": yaml.safe_dump(inplace_doc, sort_keys=False).encode("utf-8")}
    out_ok, errs_ok = gate._stage_and_check_entry(repo, edit_cls, inplace_blobs)
    assert errs_ok == [] and out_ok is not None

    # A review_add PR on the same disputed paper is unaffected
    _write_review(folder, "fake-rev-two-gate", 502, {"c01": {"verdict": "agrees"}})
    rev2_bytes = (folder / "reviews" / "fake-rev-two-gate.yaml").read_bytes()
    (folder / "reviews" / "fake-rev-two-gate.yaml").unlink()
    rev_cls = gate.FileClassification(
        "review_add",
        pmcid,
        pmcid[:7],
        rel_folder,
        {"reviews/fake-rev-two-gate.yaml": {"filename": f"{rel_folder}/reviews/fake-rev-two-gate.yaml"}},
    )
    out_rev, errs_rev = gate._stage_and_check_entry(
        repo, rev_cls, {**base_blobs, "reviews/fake-rev-two-gate.yaml": rev2_bytes}
    )
    assert errs_rev == [] and out_rev is not None

    # End-to-end run_check refuses the rename PR for the original contributor
    pr_work = tmp_path / "pr_work"
    shutil.copytree(repo, pr_work)
    (pr_work / rel_folder / "claims.yaml").write_text(
        yaml.safe_dump(rename_doc, sort_keys=False), encoding="utf-8"
    )
    _git(pr_work, "add", "-A")
    _git(pr_work, "commit", "-q", "-m", "rename c02 to c09")
    head_sha = _git(pr_work, "rev-parse", "HEAD")
    claims_blob_sha = _git(pr_work, "rev-parse", f"{head_sha}:{rel_folder}/claims.yaml")
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare_remote)], check=True)
    _git(pr_work, "push", "-q", str(bare_remote), f"{head_sha}:refs/pull/77/head")

    class _MiniAPI:
        repo = "fake-owner/fake-repo"

        def get_pr(self, _n: int) -> dict[str, Any]:
            return {
                "number": 77,
                "state": "open",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": head_sha},
                "user": {"login": "fake-author-gate", "id": 701},
                "commits": 1,
                "changed_files": 1,
                "body": f"Paper: {pmcid}\nBlocked: none\n",
            }

        def list_pr_files(self, _n: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
            return [{"filename": f"{rel_folder}/claims.yaml", "status": "modified", "sha": claims_blob_sha}]

        def list_commit_pulls(self, _sha: str) -> list[dict[str, Any]]:
            return [
                {
                    "number": 1,
                    "merged_at": "2026-12-01T00:00:00Z",
                    "merge_commit_sha": _git(repo, "rev-list", "--max-parents=0", "HEAD"),
                    "user": {"login": "fake-author-gate", "id": 701},
                }
            ]

    check_out = gate.run_check(
        _MiniAPI(), repo, 77, "pull_request_target", expected_sha=head_sha, remote_url=str(bare_remote), allow_local_remote=True
    )
    assert check_out is not None
    summary = gate.decode_summary(check_out["summary_b64"])
    assert summary["verdict"] == "fail"
    assert any(f"edit would clear disputed status on {pmcid}.c02" in r for r in summary["reasons"]), summary["reasons"]


def test_write_claim_verifications_refuses_symlink_fifo_and_oversized_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pmcid = "PMC0000899"
    entry_dir = _write_v03_entry(
        tmp_path / "papers",
        pmcid,
        [_bio_claim("c01", quote="SYNTH_GENE_A RNA increased.")],
    )
    vdir = tmp_path / "trusted_verifications"

    # 1. Symlinked paper.yaml is refused by is_symlink and O_NOFOLLOW
    sym_entry = tmp_path / "sym_entry"
    shutil.copytree(entry_dir, sym_entry)
    real_paper = tmp_path / "real_paper.yaml"
    real_paper.write_text((entry_dir / "paper.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (sym_entry / "paper.yaml").unlink()
    (sym_entry / "paper.yaml").symlink_to(real_paper)
    with pytest.raises(ValueError, match="symlink"):
        write_claim_verifications(
            sym_entry,
            vdir,
            {f"{pmcid}.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )
    with monkeypatch.context() as mp:
        mp.setattr(Path, "is_symlink", lambda _self: False)
        with pytest.raises(OSError) as exc_info:
            write_claim_verifications(
                sym_entry,
                vdir,
                {f"{pmcid}.c01": "machine_verified"},
                text_source="fetched",
                paper_source="europepmc",
                identity="checked",
            )
        assert exc_info.value.errno == errno.ELOOP

    # 2. FIFO (non-regular file) is refused immediately without blocking
    fifo_entry = tmp_path / "fifo_entry"
    shutil.copytree(entry_dir, fifo_entry)
    (fifo_entry / "claims.yaml").unlink()
    os.mkfifo(fifo_entry / "claims.yaml")
    with pytest.raises(ValueError, match="not a regular file"):
        write_claim_verifications(
            fifo_entry,
            vdir,
            {f"{pmcid}.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )

    # 3. Oversized paper.yaml (> 1_000_000 bytes) and claims.yaml (> 5_000_000 bytes) are rejected
    big_paper_entry = tmp_path / "big_paper_entry"
    shutil.copytree(entry_dir, big_paper_entry)
    with open(big_paper_entry / "paper.yaml", "ab") as fh:
        fh.truncate(1_000_001)
    with pytest.raises(ValueError, match="exceeds maximum size"):
        write_claim_verifications(
            big_paper_entry,
            vdir,
            {f"{pmcid}.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )

    big_claims_entry = tmp_path / "big_claims_entry"
    shutil.copytree(entry_dir, big_claims_entry)
    with open(big_claims_entry / "claims.yaml", "ab") as fh:
        fh.truncate(5_000_001)
    with pytest.raises(ValueError, match="exceeds maximum size"):
        write_claim_verifications(
            big_claims_entry,
            vdir,
            {f"{pmcid}.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )


