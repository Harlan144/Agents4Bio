"""KAN-194: claim_id collisions after paper_id qualification ('c01' and '<PMCID>.c01') are refused by schema_v02 and
`a4b check-paper` before normaliser, disease_view, or export_site_data can read them, while existing dotted claim_ids
in stored v0.2 seed papers and frozen 0.2 fixtures continue to pass.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import socket
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import paper_text  # noqa: E402
from a4b.cli import main  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import LAYERS, build_open_targets_tables  # noqa: E402
from a4b.normaliser import (  # noqa: E402
    entry_version, load_entry, qualified_id, read_entry, view_entry,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import (  # noqa: E402
    check_unique_claim_ids, validate, validate_entry, validate_entry_docs,
)
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, patch_registry_load, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
V02_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.2" / "papers" / "PMC0000" / "PMC0000001"
DISEASE = SYNTH_DISEASE
PID = "PMC0000194"
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("tests must not touch the network")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan194_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=list(LAYERS))
    return out / "views"


def _make_entry(root: Path, claim_ids: list[str], paper_id: str = PID) -> Path:
    entry = root / paper_id
    entry.mkdir(parents=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "title": f"FAKE paper {paper_id}",
        "year": 2026,
        "journal": None,
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": "kan194_test", "agent": "a4b", "model": "none"},
    }
    experiments = {
        **head,
        "models": [],
        "contexts": [
            {
                "context_id": "ctx_cohort",
                "taxon": HUMAN,
                "anatomy": [{"kind": "anatomy", "label": "FAKE tissue"}],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
                "disease_state": {"kind": "disease", "id": DISEASE, "label": "FAKE disease"},
            }
        ],
        "experiments": [
            {
                "experiment_id": "e01",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:FAKE assay",
                "design": "cross_sectional",
                "context_id": "ctx_cohort",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    claims = {
        **head,
        "claims": [
            {
                "claim_id": cid,
                "subject": {"kind": "rna", "label": f"FAKE_GENE_{i}"},
                "predicate": "differs_between",
                "object": {"kind": "disease", "label": "FAKE disease A"},
                "direction": "increase",
                "context_id": "ctx_cohort",
                "comparison": {"type": "two_group", "comparator": {"label": "FAKE healthy donors"}},
                "significance": "not_reported",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["e01"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": f"FAKE_GENE_{i} differed in FAKE disease A."},
            }
            for i, cid in enumerate(claim_ids)
        ],
        "citations": [],
    }
    for name, doc in (("paper", paper), ("experiments", experiments), ("claims", claims)):
        (entry / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return entry


def _stored_v02_papers() -> list[Path]:
    return [p.parent for p in sorted((REPO_ROOT / "papers").rglob("paper.yaml")) if entry_version(p.parent) in ("0.2", "0.3", "0.4")]


@pytest.mark.parametrize("pair", [["c01", f"{PID}.c01"], [f"{PID}.c01", "c01"]])
def test_colliding_claim_ids_refused_by_validate_entry_and_schema_v02(
    tmp_path: Path, reg: Registry, pair: list[str]
) -> None:
    entry_dir = _make_entry(tmp_path, pair)
    docs = {n: yaml.safe_load((entry_dir / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}

    direct = check_unique_claim_ids(docs["claims"])
    assert len(direct) == 1 and "claims[1].claim_id" in direct[0] and "duplicate claim_id" in direct[0]

    for errs in (
        validate_entry(entry_dir, REPO_ROOT, reg=reg),
        validate_entry_docs(docs, REPO_ROOT, reg=reg),
        validate(docs["claims"], "claims", REPO_ROOT, reg=reg),
        validate(docs, "entry", REPO_ROOT, reg=reg),
    ):
        assert len(errs) == 1, errs
        assert "claims[1].claim_id" in errs[0] and "duplicate claim_id" in errs[0], errs


@pytest.mark.parametrize("pair", [["c01", f"{PID}.c01"], [f"{PID}.c01", "c01"]])
def test_colliding_claim_ids_refused_by_check_paper_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pair: list[str]
) -> None:
    entry_dir = _make_entry(tmp_path, pair)
    code = main(["check-paper", str(entry_dir), "--no-fetch"])
    out = capsys.readouterr().out
    assert code == 1
    assert out.splitlines()[0].startswith("FORMAT ")
    assert "duplicate claim_id" in out

    code_json = main(["check-paper", str(entry_dir), "--no-fetch", "--json"])
    out_json = json.loads(capsys.readouterr().out)
    assert code_json == 1
    assert out_json["result"] == "refused"
    assert [e["kind"] for e in out_json["errors"]] == ["FORMAT"]
    assert "duplicate claim_id" in out_json["errors"][0]["message"]


def test_normaliser_and_export_site_data_stay_safe_on_colliding_claim_ids(
    tmp_path: Path, reg: Registry, views: Path
) -> None:
    papers_root = tmp_path / "papers"
    entry_dir = _make_entry(papers_root, ["c01", f"{PID}.c01"])

    assert qualified_id(PID, "c01") == qualified_id(PID, f"{PID}.c01") == f"{PID}.c01"

    for fn in (load_entry, read_entry, view_entry):
        with pytest.raises(ValueError, match="duplicate claim_id"):
            fn(entry_dir, reg, REPO_ROOT)

    with pytest.raises(ValueError, match="duplicate claim_id"):
        export_site_data([DISEASE], papers_root, views, tmp_path / "site", reg=reg)


def test_non_colliding_dotted_claim_ids_remain_valid(tmp_path: Path, reg: Registry) -> None:
    entry_dir = _make_entry(tmp_path, ["c01", "OTHER.c01", f"{PID}.c02"])
    assert validate_entry(entry_dir, REPO_ROOT, reg=reg) == []
    read = read_entry(entry_dir, reg, REPO_ROOT)
    assert [c["claim_id"] for c in read["claims"]] == [f"{PID}.c01", f"{PID}.OTHER.c01", f"{PID}.c02"]


def test_stored_seed_papers_and_frozen_v02_fixture_pass(reg: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    stored = _stored_v02_papers()
    assert len(stored) >= 12
    for entry_dir in stored:
        assert validate_entry(entry_dir, REPO_ROOT, reg=reg) == [], entry_dir

    assert validate_entry(V02_FIXTURE, REPO_ROOT, reg=reg) == []
    # Also verify a copied v0.4 fixture passes `a4b check-paper --no-fetch` (exit 2 = format clean, text not fetched)
    copied = tmp_path / "PMC0000001"
    shutil.copytree(V02_FIXTURE, copied)
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        p = copied / fname
        p.write_text(p.read_text(encoding="utf-8").replace('schema_version: "0.2"', 'schema_version: "0.4"'), encoding="utf-8")
    code = main(["check-paper", str(copied), "--no-fetch"])
    out = capsys.readouterr().out
    assert code == 2, out
    assert "FORMAT" not in out
