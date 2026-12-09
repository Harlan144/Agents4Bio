"""KAN-261: author-stated open_question claims (schema v0.4), points, map aggregation, disease views, and site copy."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import disease_view as dv  # noqa: E402
from a4b import paper_check_v02, paper_text, site  # noqa: E402
from a4b.cli import main as cli_main  # noqa: E402
from a4b.compiler import compile_edge_views, dataset_ids_seen, normal_claim_rows  # noqa: E402
from a4b.grounding import sentence_locator  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.normaliser import load_entry, normalise_claim, read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import planted_check  # noqa: E402
from a4b.schema_v02 import entry_marks, upgrade_v03_to_v04, validate, validate_entry, validate_entry_docs  # noqa: E402
from ot_synth_fixture import HUMAN, SYNTH_DISEASE, patch_registry_load, with_synth_ot_registry  # noqa: E402
from web import build as web_build  # noqa: E402
from web import gamification as web_gamification  # noqa: E402
from web import map_network as web_map_network  # noqa: E402
from web import paper_pages as web_paper_pages  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
GENE_TP53 = "ENSG00000141510"
GENE_APOE = "ENSG00000130203"
DISEASE_ID = "MONDO:0004975"
V03_FIX = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers" / "PMC0000" / "PMC0000003"
V04_FIX = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.4" / "papers" / "PMC0000" / "PMC0000004"

EXPECTED_HERO_SUBTITLE = (
    "Send your AI agent to pull findings and unsolved problems from biology papers on any disease or topic you care "
    "about. Then add them to an open knowledge map of biology!"
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("network call not expected in KAN-261 tests")

    monkeypatch.setattr(paper_text, "fetch_open_access_article", refuse)
    monkeypatch.setattr(paper_text, "fetch_open_access_record", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


def _make_v04_entry(
    root: Path,
    *,
    pmcid: str = "PMC9910001",
    year: int = 2020,
    contributor: str = "alice-bio",
    access_status: str = "open_access_reuse",
    licence: str = "CC-BY-4.0",
    dataset_id: str | None = "GSE99101",
    claims: list[dict[str, Any]],
    paper_text_body: str,
    disease_id: str | None = DISEASE_ID,
) -> tuple[Path, Path]:
    pdir = root / pmcid[:7] / pmcid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "paper_id": pmcid,
                "kind": "research",
                "pmcid": pmcid,
                "title": f"Synthetic study {pmcid}",
                "year": year,
                "journal": "Fixture Journal",
                "access_status": access_status,
                "license": licence,
                "retracted": False,
                "provenance": {"contributor": contributor, "agent": "a4b", "model": "none"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ctx: dict[str, Any] = {
        "context_id": "ctx1",
        "taxon": HUMAN,
        "anatomy": [],
        "cell_type": [],
        "model_system": "human_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if disease_id is not None:
        ctx["disease_state"] = {"kind": "disease", "id": disease_id, "label": "synthetic fixture condition A"}
    else:
        ctx["disease_state"] = "not_recorded"
    exp: dict[str, Any] = {
        "experiment_id": f"{pmcid}.e01",
        "locator": "Methods",
        "assay": "UNRESOLVED:fixture assay",
        "design": "cross_sectional",
        "context_id": "ctx1",
        "reported_n": 10,
        "reported_unit": "donor",
    }
    if dataset_id is not None:
        exp["data_availability"] = {"kind": "deposited_accession", "accession_or_file": dataset_id}
    else:
        exp["data_availability"] = {"kind": "not_stated"}
    (pdir / "experiments.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": pmcid,
                "models": [],
                "contexts": [ctx],
                "experiments": [exp],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.4", "paper_id": pmcid, "claims": claims}, sort_keys=False),
        encoding="utf-8",
    )
    txt = pdir.parent / f"{pmcid}.txt"
    txt.write_text(paper_text_body, encoding="utf-8")
    return pdir, txt


def _oq_claim(
    claim_id: str,
    quote: str,
    *,
    predicate: str = "increases",
    direction: str = "not_stated",
    subject: dict[str, Any] | None = None,
    obj: dict[str, Any] | None = None,
    notes: str | None = "Authors ask whether this gene alters disease progression.",
    locator: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "claim_id": claim_id,
        "subject": subject or {"kind": "gene", "id": GENE_TP53, "label": "TP53"},
        "predicate": predicate,
        "object": obj or {"kind": "disease", "id": DISEASE_ID, "label": "disease"},
        "direction": direction,
        "context_id": "ctx1",
        "claim_type": "open_question",
        "asserted_strength": "causal" if predicate in ("increases", "decreases") else "associational",
        "author_certainty": "speculated",
        "backed_by": [f"{claim_id.split('.', 1)[0]}.e01"],
        "rests_on": "text",
        "locator": locator if locator is not None else {"section": "Discussion", "quote": quote},
    }
    if notes is not None:
        out["notes"] = notes
    return out


def _finding_claim(
    claim_id: str,
    quote: str,
    *,
    predicate: str = "increases",
    direction: str = "increase",
    subject: dict[str, Any] | None = None,
    obj: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "subject": subject or {"action": "overexpression", "entity": {"kind": "gene", "id": GENE_TP53, "label": "TP53"}},
        "predicate": predicate,
        "object": obj or {"kind": "disease", "id": DISEASE_ID, "label": "disease"},
        "direction": direction,
        "context_id": "ctx1",
        "significance": "significant",
        "comparison": {"type": "two_group", "comparator": {"label": "control donors"}},
        "claim_type": "qualitative_result",
        "asserted_strength": "causal",
        "author_certainty": "demonstrated",
        "backed_by": [f"{claim_id.split('.', 1)[0]}.e01"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": quote},
    }


# ---------------------------------------------------------------- 1. Schema v0.4 & validation


def test_open_question_validates_in_v04_across_predicates_and_perturbation_subjects(
    tmp_path: Path, reg: Registry
) -> None:
    q1 = "Whether TP53 increases disease susceptibility remains unclear."
    q2 = "It is unknown whether APOE is associated with TP53 in patient cortex."
    q3 = "Whether overexpression of TP53 is required for disease progression remains to be tested."
    pdir, txt = _make_v04_entry(
        tmp_path,
        claims=[
            _oq_claim("PMC9910001.c01", q1, predicate="increases"),
            _oq_claim(
                "PMC9910001.c02",
                q2,
                predicate="associated_with",
                subject={"kind": "gene", "id": GENE_APOE, "label": "APOE"},
                obj={"kind": "gene", "id": GENE_TP53, "label": "TP53"},
            ),
            _oq_claim(
                "PMC9910001.c03",
                q3,
                predicate="required_for",
                subject={"action": "overexpression", "entity": {"kind": "gene", "id": GENE_TP53, "label": "TP53"}},
            ),
        ],
        paper_text_body=f"## Discussion\n{q1}\n{q2}\n{q3}\n",
    )
    assert validate_entry(pdir, REPO_ROOT, reg=reg) == []
    entry = read_entry(pdir, reg=reg, repo_root=REPO_ROOT)
    assert entry_marks(
        {
            "paper": entry["paper"],
            "experiments": {"contexts": list(entry["contexts"].values()), "experiments": entry["experiments"]},
            "claims": {"claims": [c["stored"] for c in entry["claims"]]},
        },
        REPO_ROOT,
    ) == []
    chk = paper_check_v02.check_entry(pdir, text_file=txt, fetch=False)
    assert (chk["result"], chk["errors"], chk["marks"]) == ("passed", [], [])


def test_open_question_refuses_non_not_stated_direction_and_unidentified_entities(tmp_path: Path, reg: Registry) -> None:
    q = "Whether TP53 increases disease risk remains an open question."
    for bad_dir in ("increase", "decrease", "null", "bidirectional", "present", "absent"):
        pdir, _ = _make_v04_entry(
            tmp_path / f"dir_{bad_dir}",
            claims=[_oq_claim("PMC9910001.c01", q, direction=bad_dir)],
            paper_text_body=q,
        )
        errs = validate_entry(pdir, REPO_ROOT, reg=reg)
        assert errs, f"expected direction {bad_dir!r} on open_question to be refused"

    # Unidentified subject (no id)
    pdir_no_subj, _ = _make_v04_entry(
        tmp_path / "no_subj",
        claims=[_oq_claim("PMC9910001.c01", q, subject={"kind": "gene", "label": "TP53"})],
        paper_text_body=q,
    )
    assert validate_entry(pdir_no_subj, REPO_ROOT, reg=reg)

    # Unidentified object (kind: other has no catalogue id)
    pdir_no_obj, _ = _make_v04_entry(
        tmp_path / "no_obj",
        claims=[
            _oq_claim(
                "PMC9910001.c01",
                q,
                obj={"kind": "other", "label": "vague clinical progression", "description": "filler"},
            )
        ],
        paper_text_body=q,
    )
    assert validate_entry(pdir_no_obj, REPO_ROOT, reg=reg)

    # Perturbation subject without entity.id must also fail
    pdir_pert_no_id, _ = _make_v04_entry(
        tmp_path / "pert_no_id",
        claims=[
            _oq_claim(
                "PMC9910001.c01",
                q,
                subject={"action": "knockout", "entity": {"kind": "gene", "label": "TP53"}},
            )
        ],
        paper_text_body=q,
    )
    assert validate_entry(pdir_pert_no_id, REPO_ROOT, reg=reg)


def test_open_question_is_gated_to_v04_and_refused_in_v02_and_v03(tmp_path: Path, reg: Registry) -> None:
    q = "Whether TP53 increases disease risk remains an open question."
    for ver in ("0.2", "0.3"):
        pdir, txt = _make_v04_entry(
            tmp_path / f"v_{ver}",
            claims=[_oq_claim("PMC9910001.c01", q)],
            paper_text_body=q,
        )
        for name in ("paper", "experiments", "claims"):
            p = pdir / f"{name}.yaml"
            doc = yaml.safe_load(p.read_text(encoding="utf-8"))
            doc["schema_version"] = ver
            p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

        assert validate_entry(pdir, REPO_ROOT, reg=reg), f"v{ver} must refuse open_question"
        with pytest.raises(ValueError):
            load_entry(pdir, reg=reg, repo_root=REPO_ROOT)
        chk = paper_check_v02.check_entry(pdir, text_file=txt, fetch=False, allow_older_v02=True)
        assert chk["result"] == "refused"

    # Stored 0.3 fixture without open_question upgrades cleanly in memory without mutating disk
    v03_dir = tmp_path / "v03_compat"
    shutil.copytree(V03_FIX, v03_dir)
    before_claims = (v03_dir / "claims.yaml").read_text(encoding="utf-8")
    assert validate_entry(v03_dir, REPO_ROOT, reg=reg) == []
    assert (v03_dir / "claims.yaml").read_text(encoding="utf-8") == before_claims
    docs_in_mem = {n: yaml.safe_load((v03_dir / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    upgraded = upgrade_v03_to_v04(docs_in_mem)
    assert all(upgraded[n]["schema_version"] == "0.4" for n in ("paper", "experiments", "claims"))
    assert validate_entry_docs(upgraded, REPO_ROOT, reg=reg) == []


# ---------------------------------------------------------------- 2. Non-reuse grounding & zero quote leaks


def test_open_question_enforces_nonreuse_grounding_and_zero_verbatim_leaks(tmp_path: Path) -> None:
    sentence = "Whether TP53 activation increases late neurodegeneration in human cortex remains an unsolved problem."
    body = f"## Discussion\n{sentence}\n"
    loc = sentence_locator(sentence, body)
    assert loc is not None

    # Clean non-reuse entry with paraphrased notes passes
    clean_dir, clean_txt = _make_v04_entry(
        tmp_path / "clean",
        access_status="free_to_read_no_reuse",
        licence="CC-BY-NC-4.0",
        claims=[
            _oq_claim(
                "PMC9910001.c01",
                sentence,
                notes="Authors ask whether TP53 activity elevates cortical neurodegeneration.",
                locator={"section": "Discussion", **loc},
            )
        ],
        paper_text_body=body,
    )
    clean_out = paper_check_v02.check_entry(clean_dir, text_file=clean_txt, fetch=False)
    assert (clean_out["result"], clean_out["errors"]) == ("passed", [])

    # Verbatim 9+ consecutive paper words leaked into notes is refused
    leak_dir, leak_txt = _make_v04_entry(
        tmp_path / "leak",
        access_status="free_to_read_no_reuse",
        licence="CC-BY-NC-4.0",
        claims=[
            _oq_claim(
                "PMC9910001.c01",
                sentence,
                notes="TP53 activation increases late neurodegeneration in human cortex remains an unsolved problem.",
                locator={"section": "Discussion", **loc},
            )
        ],
        paper_text_body=body,
    )
    leak_out = paper_check_v02.check_entry(leak_dir, text_file=leak_txt, fetch=False)
    assert leak_out["result"] == "refused"
    assert any("consecutive words" in err["message"] for err in leak_out["errors"])

    # _strip_real_paper_quotes also strips quotes from open_questions
    stripped = web_build._strip_real_paper_quotes(
        {
            "claims": [],
            "open_questions": [{"claim_id": "PMC9910001.c01", "sentence": "Q?", "quote": sentence}],
        }
    )
    assert "quote" not in stripped["open_questions"][0]


# ---------------------------------------------------------------- 3. Reviews & CLI


def test_review_template_sample_and_planted_check_handle_open_question(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    q = "Whether TP53 increases disease progression remains an open question."
    pdir, _ = _make_v04_entry(
        tmp_path / "papers",
        claims=[_oq_claim("PMC9910001.c01", q)],
        paper_text_body=q,
    )
    assert planted_check("PMC9910001", 222, yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))["claims"]) is None

    assert cli_main(["review-sample", str(pdir), "--reviewer-id", "222"]) == 0
    sample_out = capsys.readouterr().out
    assert '"claim_type":"open_question"' in sample_out
    assert '"notes":' in sample_out

    assert cli_main(["review-template", str(pdir), "--reviewer", "Fake-Reviewer", "--reviewer-id", "222", "--model", "m"]) == 0
    tmpl = (pdir / "reviews" / "fake-reviewer.yaml").read_text(encoding="utf-8")
    assert "open_question: verify the paper itself poses the question as open (author-stated, not inferred)." in tmpl


# ---------------------------------------------------------------- 4. Points, map aggregation, disease views & site copy


def test_open_questions_points_map_later_papers_disease_view_and_site_copy(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_registry_load(monkeypatch)
    tables_dir = tmp_path / "tables"
    views_dir = tmp_path / "views"
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])

    # P1 (2018): 1 open_question + 1 unrelated finding -> 11 pts (0 pts for open_question!)
    q_2018 = "Whether overexpression of TP53 increases synthetic fixture condition A remains an open question."
    f_2018 = "Overexpression of APOE increases synthetic fixture condition A in patients."
    _make_v04_entry(
        papers_root,
        pmcid="PMC9910011",
        year=2018,
        contributor="alice-bio",
        dataset_id="GSE99111",
        disease_id=SYNTH_DISEASE,
        claims=[
            _oq_claim(
                "PMC9910011.c01",
                q_2018,
                predicate="increases",
                subject={"action": "overexpression", "entity": {"kind": "gene", "id": GENE_TP53, "label": "TP53"}},
                obj={"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
            ),
            _finding_claim(
                "PMC9910011.c02",
                f_2018,
                predicate="increases",
                direction="increase",
                subject={"action": "overexpression", "entity": {"kind": "gene", "id": GENE_APOE, "label": "APOE"}},
                obj={"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
            ),
        ],
        paper_text_body=f"## Results\n{f_2018}\n## Discussion\n{q_2018}\n",
    )

    # P2 (2020) and P3 (2022): findings on the SAME TP53 -> disease edge (after 2018)
    for pid, yr, ds_id in (("PMC9910012", 2020, "GSE99112"), ("PMC9910013", 2022, "GSE99113")):
        f_txt = "Overexpression of TP53 increases synthetic fixture condition A in patients."
        _make_v04_entry(
            papers_root,
            pmcid=pid,
            year=yr,
            contributor="bob-bio",
            dataset_id=ds_id,
            disease_id=SYNTH_DISEASE,
            claims=[
                _finding_claim(
                    f"{pid}.c01",
                    f_txt,
                    predicate="increases",
                    direction="increase",
                    subject={"action": "overexpression", "entity": {"kind": "gene", "id": GENE_TP53, "label": "TP53"}},
                    obj={"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
                )
            ],
            paper_text_body=f"## Results\n{f_txt}\n",
        )

    # P4 (2015): earlier finding on same TP53 -> disease edge (not later than 2018), AND P5 (2019): open_question-only paper -> 0 pts
    f_2015 = "Overexpression of TP53 increases synthetic fixture condition A in patients."
    _make_v04_entry(
        papers_root,
        pmcid="PMC9910014",
        year=2015,
        contributor="carol-bio",
        dataset_id="GSE99114",
        disease_id=SYNTH_DISEASE,
        claims=[
            _finding_claim(
                "PMC9910014.c01",
                f_2015,
                predicate="increases",
                direction="increase",
                subject={"action": "overexpression", "entity": {"kind": "gene", "id": GENE_TP53, "label": "TP53"}},
                obj={"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
            )
        ],
        paper_text_body=f"## Results\n{f_2015}\n",
    )

    q_only = "Whether APOE is expressed in brain tissue during synthetic fixture condition A remains unresolved."
    _make_v04_entry(
        papers_root,
        pmcid="PMC9910015",
        year=2019,
        contributor="dave-oq-only",
        dataset_id="GSE99115",
        disease_id=SYNTH_DISEASE,
        claims=[
            _oq_claim(
                "PMC9910015.c01",
                q_only,
                predicate="expressed_in",
                subject={"kind": "gene", "id": GENE_APOE, "label": "APOE"},
                obj={"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
            )
        ],
        paper_text_body=f"## Discussion\n{q_only}\n",
    )

    # 1 finding + 1 open_question test: P6 + P7 on isolated gene-gene edge -> MUST stay status="claim" (not "edge" / not corroborated!)
    f_iso = "TP53 is associated with APOE in synthetic fixture condition A."
    q_iso = "Whether TP53 is associated with APOE in synthetic fixture condition A remains open."
    for pid, yr, ds_id, cl_list, txt in (
        (
            "PMC9910016",
            2017,
            "GSE99116",
            [
                {
                    "claim_id": "PMC9910016.c01",
                    "subject": {"kind": "gene", "id": GENE_APOE, "label": "APOE"},
                    "predicate": "associated_with",
                    "object": {"kind": "gene", "id": GENE_TP53, "label": "TP53"},
                    "direction": "not_stated",
                    "context_id": "ctx1",
                    "significance": "significant",
                    "comparison": {"type": "continuous"},
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["PMC9910016.e01"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": f_iso},
                }
            ],
            f_iso,
        ),
        (
            "PMC9910017",
            2021,
            "GSE99117",
            [
                _oq_claim(
                    "PMC9910017.c01",
                    q_iso,
                    predicate="associated_with",
                    subject={"kind": "gene", "id": GENE_APOE, "label": "APOE"},
                    obj={"kind": "gene", "id": GENE_TP53, "label": "TP53"},
                )
            ],
            q_iso,
        ),
    ):
        _make_v04_entry(
            papers_root,
            pmcid=pid,
            year=yr,
            contributor="eve-iso",
            dataset_id=ds_id,
            disease_id=SYNTH_DISEASE,
            claims=cl_list,
            paper_text_body=txt,
        )

    # Check disease_view
    dview = dv.disease_view(SYNTH_DISEASE, papers_root, views_dir, "open_core", reg)
    oq_ids = {oq["claim_id"] for oq in dview["open_questions"]}
    assert oq_ids == {"PMC9910011.c01", "PMC9910015.c01", "PMC9910017.c01"}
    reg_claim_ids = {cid for row in dview["parts"]["genes_regulating"]["rows"] for cid in row["claim_ids"]}
    assert not (oq_ids & reg_claim_ids)
    assert not (oq_ids & {c["claim_id"] for c in dview["claims_not_linked"]})
    assert not (oq_ids & {cid for lk in dview["links"] for cid in lk.get("claim_ids", [])})
    rendered_dv = dv.render_disease_view(dview)
    assert "OPEN QUESTIONS (3)" in rendered_dv

    # Export site data + SQLite release + build static site
    rel_dir = tmp_path / "release"
    site.export_site_data(
        [SYNTH_DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg, release_dir=rel_dir
    )
    pts_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    pts_by_user = {r["contributor"]: r for r in pts_doc["rows"]}
    assert pts_by_user["alice-bio"]["points"] == 11  # 10 paper + 1 finding + 0 for open_question
    assert pts_by_user["alice-bio"]["papers"] == 1
    assert pts_by_user["alice-bio"]["claims"] == 1
    assert pts_by_user["alice-bio"]["open_questions"] == 1
    assert pts_by_user["dave-oq-only"]["points"] == 0  # open_question-only paper earns 0 points
    assert pts_by_user["dave-oq-only"]["papers"] == 0
    assert pts_by_user["dave-oq-only"]["claims"] == 0
    assert pts_by_user["dave-oq-only"]["open_questions"] == 1

    # Check exported disease open_questions sentence format and SQLite claim_type
    d_export = json.loads((exp_dir / f"{SYNTH_DISEASE.replace(':', '_')}.json").read_text(encoding="utf-8"))
    assert d_export["open_questions"]
    for d_oq in d_export["open_questions"]:
        assert d_oq["sentence"].startswith("The authors ask whether ") and d_oq["sentence"].endswith("?")
    from a4b._sqlite import sqlite3 as a4b_sqlite3

    con = a4b_sqlite3.connect(rel_dir / "a4b_map.sqlite")
    sql_cols = [r[1] for r in con.execute("PRAGMA table_info(claims)")]
    assert "claim_type" in sql_cols
    sql_oq = dict(zip(sql_cols, con.execute("SELECT * FROM claims WHERE claim_id = 'PMC9910011.c01'").fetchone()))
    assert sql_oq["claim_type"] == "open_question"
    con.close()

    # Check claims_map aggregation (P1 open_question without comparison still sees later P2/P3 findings on same edge!)
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    tp53_links = [lk for lk in cm_doc["links"] if lk["source"] == f"perturbation:overexpression gene:{GENE_TP53}"]
    assert len(tp53_links) == 2
    oq_lk = next(lk for lk in tp53_links if lk.get("open_question_count"))
    finding_lk = next(lk for lk in tp53_links if not lk.get("open_question_count"))
    assert oq_lk["status"] == "claim"
    assert oq_lk["directions"] == ["not_stated"]
    assert oq_lk["directions_agree"] is True
    assert oq_lk["open_question_count"] == 1
    # P2 (2020) and P3 (2022) are strictly after P1 (2018); P4 (2015) is earlier
    assert oq_lk["later_papers_with_claims"] == 2
    assert finding_lk["status"] == "edge"
    assert finding_lk["directions"] == ["increase"]
    assert finding_lk["directions_agree"] is True

    # 1 finding + 1 open_question on the SAME link key -> MUST remain "claim" and NOT cause direction disagreement!
    # Make P7 share comparison={"type": "continuous"} with P6 to test exact same-link behavior too.
    # Here P6 has comparison={"type": "continuous"} and P7 has None, so also test a same-link pair on APOE -> disease:
    iso_links = [
        lk
        for lk in cm_doc["links"]
        if {lk["source"], lk["target"]} == {f"gene:{GENE_APOE}", f"gene:{GENE_TP53}"}
    ]
    assert len(iso_links) == 2
    iso_oq = next(lk for lk in iso_links if lk.get("open_question_count"))
    assert iso_oq["status"] == "claim"
    assert iso_oq["open_question_count"] == 1
    assert iso_oq["later_papers_with_claims"] == 0

    # Check gamification cross-paper insights do NOT inflate 1 finding + 1 open_question to corroborated/tension
    insights = web_gamification.compute_cross_paper_insights(
        {
            "claims_map": cm_doc,
            "contributors": json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8")),
        }
    )
    corrob_keys = {it["key"] for it in insights["global"]["corroborated"]}
    tension_keys = {it["key"] for it in insights["global"]["tensions"]}
    assert iso_oq["key"] not in corrob_keys | tension_keys
    assert insights["global"]["corroborated_count"] == 1  # only tp53_links (P2, P3, P4 findings)
    assert insights["global"]["tension_count"] == 0

    # Rolling leaderboard reflects 0 points for open_question-only paper
    rolling = web_gamification.compute_rolling_leaderboard_rows(
        json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8")),
        {f"papers/{p[:7]}/{p}": 1_000_000 for p in ("PMC9910011", "PMC9910015")},
        reference_ts=1_000_000,
        window_days=30,
    )
    rolling_by_user = {r["contributor"]: r for r in rolling}
    assert rolling_by_user["alice-bio"]["points"] == 11
    assert rolling_by_user["alice-bio"]["papers"] == 1
    assert rolling_by_user["alice-bio"]["claims"] == 1
    assert "dave-oq-only" not in rolling_by_user

    # Check static site build & rendering
    summary = web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers_root)
    assert summary["counts"]["contributors_with_points"] == 5

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    about_html = (site_dir / "about" / "index.html").read_text(encoding="utf-8")
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    join_txt = (site_dir / "join.txt").read_text(encoding="utf-8")

    assert EXPECTED_HERO_SUBTITLE in home_html
    assert 'id="disease-open-questions"' not in home_html
    assert "Open questions by disease" not in home_html
    assert "open problems can direct future research directions" not in home_html
    assert "open problems can direct future research directions" in join_html
    assert "open problems can direct future research directions" in join_txt
    assert "open problems can direct future research directions" in about_html

    assert "Later papers with claims on this edge: 2" in map_html
    assert 'id="disease-open-questions"' in map_html
    assert "answered" not in map_html.split('id="disease-open-questions"', 1)[1].split("</section>", 1)[0].lower()
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    assert "Later papers with claims on this edge: " in app_js
    assert "Answered by later papers" not in app_js

    links_payload = json.loads((site_dir / "map" / "links.json").read_text(encoding="utf-8"))
    web_map_network.validate_map_links_payload(links_payload)
    tp53_rec = next(r for r in links_payload["links"] if r.get("lpc") == 2)
    assert tp53_rec["oq"] == 1

    # Check paper shard renders open_question as a question
    shard_path = site_dir / "papers" / "shards" / f"{web_paper_pages.paper_shard_key('PMC9910011')}.json"
    shard = json.loads(shard_path.read_text(encoding="utf-8"))
    oq_shard_claim = next(c for c in shard["papers"]["PMC9910011"]["claims"] if c["id"] == "PMC9910011.c01")
    assert oq_shard_claim["claim_type"] == "open_question"
    assert oq_shard_claim["sentence"].startswith("The authors ask whether ")
    assert oq_shard_claim["sentence"].endswith("?")


def test_same_link_finding_plus_open_question_never_forms_edge_or_disagreement(reg: Registry) -> None:
    """When an open_question and a directional finding share the exact same claims_map link key,
    status stays 'claim', directions_agree reflects findings alone, and later_papers_with_claims counts."""
    subj_json = json.dumps({"kind": "gene", "id": GENE_TP53, "label": "TP53"}, sort_keys=True)
    obj_json = json.dumps({"kind": "disease", "id": DISEASE_ID, "label": "Alzheimer disease"}, sort_keys=True)
    sig_json = json.dumps(
        {
            "anatomy": [],
            "cell_line": None,
            "cell_type": [],
            "delivery": [None, [], None, []],
            "disease": [DISEASE_ID],
            "host_taxon": None,
            "model": None,
            "taxon": HUMAN,
        },
        sort_keys=True,
    )
    shared_key = json.dumps(["effect_on", [subj_json, obj_json], sig_json, None, []], sort_keys=True)
    rows = [
        {
            "claim_id": "PMC9920001.c01",
            "paper_id": "PMC9920001",
            "claim_key": shared_key,
            "subject_json": subj_json,
            "object_json": obj_json,
            "predicate": "increases",
            "direction": "not_stated",
            "significance": None,
            "claim_type": "open_question",
            "dataset_ids": '["GSE1"]',
            "named_dataset_ids": '["GSE1"]',
            "entry_dataset_ids": '["GSE1"]',
        },
        {
            "claim_id": "PMC9920002.c01",
            "paper_id": "PMC9920002",
            "claim_key": shared_key,
            "subject_json": subj_json,
            "object_json": obj_json,
            "predicate": "increases",
            "direction": "increase",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "dataset_ids": '["GSE2"]',
            "named_dataset_ids": '["GSE2"]',
            "entry_dataset_ids": '["GSE2"]',
        },
    ]
    cmap = site.claims_map(rows, {"PMC9920001": 2019, "PMC9920002": 2023}, [], reg)
    [lk] = cmap["links"]
    assert lk["status"] == "claim"
    assert lk["directions"] == ["increase"]
    assert lk["directions_agree"] is True
    assert lk["n_claims"] == 1
    assert lk["n_papers"] == 1
    assert lk["open_question_count"] == 1
    assert lk["later_papers_with_claims"] == 1

    # Same-link cross-paper insights MUST NOT count the open question toward corroboration/tension (kills m14)
    insights = web_gamification.compute_cross_paper_insights({"claims_map": cmap})
    assert insights["global"]["corroborated_count"] == 0
    assert insights["global"]["tension_count"] == 0

    # Two open_question claims from different papers on the same link MUST stay status="claim" and NOT move independence_rule (kills m13, B4)
    q1 = dict(rows[0], claim_id="PMC9920003.c01", paper_id="PMC9920003", dataset_ids='["GSE3"]', named_dataset_ids='["GSE3"]', entry_dataset_ids='["GSE3"]')
    q2 = dict(rows[0], claim_id="PMC9920004.c01", paper_id="PMC9920004", dataset_ids='["GSE4"]', named_dataset_ids='["GSE4"]', entry_dataset_ids='["GSE4"]')
    cmap_oqs = site.claims_map([q1, q2], {"PMC9920003": 2018, "PMC9920004": 2021}, [], reg)
    [lk_oqs] = cmap_oqs["links"]
    assert lk_oqs["status"] == "claim"
    assert lk_oqs["n_claims"] == 0
    assert lk_oqs["n_papers"] == 0
    assert lk_oqs["open_question_count"] == 2
    assert lk_oqs["later_papers_with_claims"] == 0

    # Independence fallback on finding without datasets must ignore open_question datasets (B4)
    f_no_ds = dict(rows[1], dataset_ids=None, named_dataset_ids="[]", entry_dataset_ids="[]")
    cmap_fb = site.claims_map([rows[0], f_no_ds], {"PMC9920001": 2019, "PMC9920002": 2023}, [], reg)
    assert cmap_fb["links"][0]["independence_rule"] == "different_paper_ids"


def test_r2_schema_grounding_later_counts_disease_scope_and_gate_rules(
    tmp_path: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 regression tests covering F1, F2, F3, F4, predicts normaliser (m15), later year edges (m16-18),
    disease scoping (m19), and PR gate v0.3 refusal (m02)."""
    from scripts import ci_paper_gate

    q_txt = "Whether TP53 activation is associated with disease remains an open question."
    text_body = f"## Discussion\n{q_txt}\n"

    # F1: result fields forbidden on open_question
    for field, val in (
        ("significance", "significant"),
        ("reported_stats", {"p_value": 0.01}),
        ("magnitude", "2-fold"),
        ("comparison", {"type": "two_group", "comparator": {"label": "controls"}}),
    ):
        bad_oq = _oq_claim("PMC9910030.c01", q_txt, predicate="increases")
        bad_oq[field] = val
        pdir, txt = _make_v04_entry(tmp_path / f"f1_{field}", pmcid="PMC9910030", claims=[bad_oq], paper_text_body=text_body)
        assert validate_entry(pdir, REPO_ROOT, reg=reg), f"open_question must refuse {field}"
        assert paper_check_v02.check_entry(pdir, text_file=txt, fetch=False)["result"] == "refused"

    # F2: placeholder IDs for gene_set and unknown taxon for organism refused on open_question
    for label, subj, obj in (
        ("gene_set_tbd", {"kind": "gene_set", "label": "some genes", "source": "TBD", "id": "TBD"}, None),
        ("organism_fake", None, {"kind": "organism", "label": "unknown", "id": "NCBITaxon:999999999"}),
    ):
        bad_ent = _oq_claim("PMC9910031.c01", q_txt, predicate="expressed_in", subject=subj, obj=obj)
        pdir, txt = _make_v04_entry(tmp_path / f"f2_{label}", pmcid="PMC9910031", claims=[bad_ent], paper_text_body=text_body)
        assert validate_entry(pdir, REPO_ROOT, reg=reg), f"expected refusal for {label}"
        assert paper_check_v02.check_entry(pdir, text_file=txt, fetch=False)["result"] == "refused"

    # F3 (kills m07): rests_on: figure without quote or sentence_sha256 refused on open_question
    fig_oq = _oq_claim("PMC9910032.c01", q_txt, predicate="increases", locator={"section": "Discussion", "figure_or_table": "Figure 1"})
    fig_oq["rests_on"] = "figure"
    pdir_fig, txt_fig = _make_v04_entry(tmp_path / "f3_fig", pmcid="PMC9910032", claims=[fig_oq], paper_text_body=text_body)
    assert validate_entry(pdir_fig, REPO_ROOT, reg=reg)
    assert paper_check_v02.check_entry(pdir_fig, text_file=txt_fig, fetch=False)["result"] == "refused"

    # m15: open_question with predicate='predicts' and direction='not_stated' passes normaliser cleanly
    pred_oq = _oq_claim("PMC9910033.c01", q_txt, predicate="predicts")
    pdir_pred, txt_pred = _make_v04_entry(tmp_path / "m15_predicts", pmcid="PMC9910033", claims=[pred_oq], paper_text_body=text_body)
    assert validate_entry(pdir_pred, REPO_ROOT, reg=reg) == []
    read_pred = read_entry(pdir_pred, reg=reg, repo_root=REPO_ROOT)
    assert read_pred["claims"][0]["normal"]["direction"] == "not_stated"
    norm_oq, _ = normalise_claim({**pred_oq, "reported_stats": {"auc": 0.9}})
    assert norm_oq["direction"] == "not_stated"

    # m19: disease_view excludes open_questions from unrelated diseases
    other_disease = "MONDO:0005148"
    other_pdir, _ = _make_v04_entry(
        tmp_path / "m19_other",
        pmcid="PMC9910034",
        disease_id=other_disease,
        claims=[_oq_claim("PMC9910034.c01", q_txt, obj={"kind": "disease", "id": other_disease, "label": "type 2 diabetes"})],
        paper_text_body=text_body,
    )
    dview_other = dv.disease_view(SYNTH_DISEASE, tmp_path / "m19_other" / "papers", tmp_path / "m19_other" / "views", "open_core", reg) if False else None
    assert dview_other is None
    tables_m19 = tmp_path / "m19_tables"
    views_m19 = tmp_path / "m19_views"
    build_open_targets_tables(REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw", tables_m19)
    compile_edge_views(tables_m19, views_m19, combine=["open_core"])
    dv_res = dv.disease_view(SYNTH_DISEASE, other_pdir.parent.parent, views_m19, "open_core", reg)
    assert dv_res["open_questions"] == []

    # F4 + m16 + m17 + m18: later_papers_with_claims rules
    subj_json = json.dumps({"kind": "gene", "id": GENE_TP53, "label": "TP53"}, sort_keys=True)
    obj_json = json.dumps({"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"}, sort_keys=True)
    sig_json = json.dumps({"anatomy": [], "cell_line": None, "cell_type": [], "delivery": [None, [], None, []], "disease": [SYNTH_DISEASE], "host_taxon": None, "model": None, "taxon": HUMAN}, sort_keys=True)
    key = json.dumps(["effect_on", [subj_json, obj_json], sig_json, None, []], sort_keys=True)

    def _row(pid: str, ctype: str, direction: str, *, retracted: bool = False, vstat: str = "unverified") -> dict[str, Any]:
        r: dict[str, Any] = {
            "claim_id": f"{pid}.c01", "paper_id": pid, "claim_key": key,
            "subject_json": subj_json, "object_json": obj_json, "predicate": "increases",
            "direction": direction, "significance": None if ctype == "open_question" else "significant",
            "claim_type": ctype, "dataset_ids": None, "named_dataset_ids": "[]", "entry_dataset_ids": "[]",
            "verification_status": vstat,
        }
        if retracted:
            r["paper_retracted"] = True
        return r

    rows_later = [
        _row("PMC9930010", "open_question", "not_stated"),  # 2018 earliest OQ
        _row("PMC9930011", "open_question", "not_stated"),  # 2022 later OQ (kills m17, m18)
        _row("PMC9930012", "qualitative_result", "increase"),  # 2018 same-year finding (kills m16)
        _row("PMC9930013", "qualitative_result", "increase"),  # 2020 strictly later finding -> counted (1)
        _row("PMC9930014", "qualitative_result", "increase", retracted=True),  # 2021 retracted (F4)
        _row("PMC9930015", "qualitative_result", "increase", vstat="disputed"),  # 2021 disputed (F4)
    ]
    years_later = {
        "PMC9930010": 2018, "PMC9930011": 2022, "PMC9930012": 2018,
        "PMC9930013": 2020, "PMC9930014": 2021, "PMC9930015": 2021,
    }
    [lk_later] = site.claims_map(rows_later, years_later, [], reg)["links"]
    assert lk_later["later_papers_with_claims"] == 1

    # m02: gate rejects new schema_version 0.3 entry inside run_check (including paper.yaml='0.3' alone)
    import test_kan187_paper_gate as k187

    repo_gate = k187._init_repo_with_main(tmp_path / "gate_repo")
    blobs_v03 = k187._sample_yaml_blobs(pmcid="PMC9910099", schema_version="0.4")
    blobs_v03["paper.yaml"] = blobs_v03["paper.yaml"].replace(b'schema_version: "0.4"', b'schema_version: "0.3"', 1)
    files_v03 = {f"papers/PMC9910/PMC9910099/{k}": v for k, v in blobs_v03.items()}
    remote, head_sha, blob_shas = k187._make_bare_pr_remote(tmp_path / "gate_rem", repo_gate, 99, files_v03)
    api = k187.FakeGitHubAPI(
        pr={
            "number": 99,
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": head_sha},
            "title": "Add PMC9910099",
            "user": {"login": "alice-bio", "id": 1},
            "changed_files": len(files_v03),
            "body": "Paper: PMC9910099\nBlocked: none\n",
        },
        files=[{"filename": rel, "status": "added", "sha": blob_shas[rel]} for rel in files_v03],
    )
    monkeypatch.setattr(
        ci_paper_gate,
        "_stage_and_check_entry",
        lambda *a, **kw: ({"result": "passed", "paper_source": "epmc", "licence": "matched", "text_source": "fetched"}, []),
    )
    gate_out = ci_paper_gate.run_check(
        api, repo_gate, 99, "pull_request_target", expected_sha=head_sha, remote_url=remote, allow_local_remote=True
    )
    gate_summary = ci_paper_gate.decode_summary(gate_out["summary_b64"])
    assert gate_out["verdict"] == "fail"
    assert any("0.4" in r for r in gate_summary["reasons"]), gate_summary
