"""KAN-351: site build scaling optimizations and 100% deterministic output parity checks."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT))

from _paper_gate import validation as gate_validation  # noqa: E402
from a4b import claims_hash, data_tables, map_postprocess, map_sqlite, normaliser, schema_v02, schema_validator, site, yaml_bounds  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.verification import resolve_papers_verification_statuses  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, SYNTH_GENE_B, patch_registry_load  # noqa: E402
import web.build as web_build  # noqa: E402
from conftest import REAL_CORPUS_PINNED_PAPERS, select_corpus_sample, write_paper_entry  # noqa: E402


pytestmark = pytest.mark.usefixtures("no_network")


@pytest.fixture(autouse=True)
def _patch_reg(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_registry_load(monkeypatch)


def _legacy_bounded_sha256(raw: bytes, *, sort: bool = True) -> str:
    doc = yaml.load(raw.decode("utf-8"), Loader=yaml_bounds.BoundedSafeLoader)
    ordered = claims_hash._claims_sorted(doc) if sort else doc
    return hashlib.sha256(claims_hash._canonical(ordered).encode("utf-8")).hexdigest()


def test_bounded_csafeloader_claims_hash_parity_and_safety() -> None:
    papers_root = REPO_ROOT / "papers"
    claims_files = select_corpus_sample(
        sorted(papers_root.rglob("claims.yaml")),
        pinned_keys=REAL_CORPUS_PINNED_PAPERS,
        key=lambda p: p.parent.relative_to(papers_root).as_posix(),
    )
    assert len(claims_files) >= 17

    for path in claims_files:
        raw = path.read_bytes()
        for sort_flag in (True, False):
            want = _legacy_bounded_sha256(raw, sort=sort_flag)
            assert claims_hash.claims_content_sha256(raw, sort=sort_flag) == want
            # Cached second call must match and not cross-contaminate sort=True vs sort=False.
            assert claims_hash.claims_content_sha256(raw, sort=sort_flag) == want
        assert claims_hash.claims_content_sha256(raw) == gate_validation.claims_content_sha256(raw)

    # F5: BOMs (line-start in flow, start-of-line, trailing) and '?' in flow must match gate pure loader.
    bom_flow = "claims:\n- claim_id: c1\n  ids: [x,\n\ufeffy]\n".encode("utf-8")
    assert claims_hash.claims_content_sha256(bom_flow) == gate_validation.claims_content_sha256(bom_flow)

    bom_start = "\ufeffclaims: []\n".encode("utf-8")
    assert claims_hash.claims_content_sha256(bom_start) == gate_validation.claims_content_sha256(bom_start)

    trailing_bom_inline = "claims: [a\ufeff]\n".encode("utf-8")
    assert claims_hash.claims_content_sha256(trailing_bom_inline) == gate_validation.claims_content_sha256(
        trailing_bom_inline
    )

    qflow_seq = b"claims:\n- claim_id: c1\n  vals: [1, ? 2]\n"
    assert claims_hash.claims_content_sha256(qflow_seq) == gate_validation.claims_content_sha256(qflow_seq)

    with pytest.raises(gate_validation.GateError):
        gate_validation.claims_content_sha256("claims: [1]\n\ufeff".encode("utf-8"))
    with pytest.raises(claims_hash.ClaimsHashError):
        claims_hash.claims_content_sha256("claims: [1]\n\ufeff".encode("utf-8"))

    tabbed = b"claims:\n- claim_id: c1\n  note: 'a\tb'\n"
    assert claims_hash.claims_content_sha256(tabbed) == _legacy_bounded_sha256(tabbed)

    # Short alias document <= MAX_YAML_DEPTH must still fail via node-walk alias check.
    with pytest.raises(yaml_bounds.AliasUsed):
        yaml_bounds.bounded_load("[&a 1,*a]")
    with pytest.raises(yaml_bounds.AliasUsed):
        yaml_bounds.strict_bounded_load("[&a 1,*a]")

    # Prescan parse errors must fall back cleanly to SafeLoader formatting instead of escaping.
    with pytest.raises(yaml.YAMLError):
        yaml_bounds.bounded_load("bad: [1, 2\n" * 3)

    # F1: safe_yaml_load must catch deep '? ' explicit keys before Cython recursion segfaults.
    with pytest.raises(RecursionError):
        schema_v02.safe_yaml_load("? " * 60000 + "x")

    # F2: data_tables._safe_load_no_aliases must reject YAML merge keys like _StrictDataYamlLoader.
    for merge_yaml in (
        "a: 1\n<<: {b: 2}\n",
        "a: 1\n!!merge <<: {b: 2}\n",
    ):
        with pytest.raises(yaml.YAMLError):
            data_tables._safe_load_no_aliases(merge_yaml)

    for bad_raw in (
        b"a: &x [1]\nb: *x\n",
        b"[" * 20 + b"]" * 20,
        b"[" * 50000 + b"]" * 50000,
        b"- " * 500 + b"1",
        b"a: 0x" + b"f" * 500 + b"\n",
        b"a: 1\na: 2\n",
        b"[1, 2]: 3\n",
        b"title:\t1\n",
    ):
        with pytest.raises(claims_hash.ClaimsHashError):
            claims_hash.claims_content_sha256(bad_raw)


def test_compiled_fast_schema_check_parity_on_valid_and_invalid_entries() -> None:
    schema_dir = schema_v02._schema_dir(REPO_ROOT)
    entry_validator = schema_v02._validators(schema_dir)["entry"]
    fast_entry = schema_v02._fast_validators(schema_dir)["entry"]

    papers_root = REPO_ROOT / "papers"
    paper_dirs = select_corpus_sample(
        sorted({p.parent for p in papers_root.rglob("paper.yaml")}),
        pinned_keys=REAL_CORPUS_PINNED_PAPERS,
        key=lambda p: p.relative_to(papers_root).as_posix(),
    )
    assert len(paper_dirs) >= 17
    sample_doc: dict[str, Any] | None = None
    for pdir in paper_dirs:
        docs: dict[str, Any] = {}
        for name in schema_v02.ENTRY_FILES:
            fpath = pdir / f"{name}.yaml"
            if fpath.is_file():
                docs[name] = schema_v02.safe_yaml_load(fpath.read_text(encoding="utf-8"))
        if docs["paper"].get("schema_version") == "0.2":
            docs = schema_v02.upgrade_v02_to_v03(docs)
        if docs["paper"].get("schema_version") == "0.3":
            docs = schema_v02.upgrade_v03_to_v04(docs)
        if sample_doc is None:
            sample_doc = docs
        assert fast_entry(docs) is True
        assert entry_validator.is_valid(docs) is True
        assert schema_v02._schema_errors(docs, "entry", REPO_ROOT) == []

    assert sample_doc is not None
    mutations = [
        lambda d: d["paper"].pop("title"),
        lambda d: d["paper"].__setitem__("unexpected_extra_key", 123),
        lambda d: d["paper"].__setitem__("year", float("nan")),
        lambda d: d["claims"]["claims"][0]["subject"].__setitem__("id", "UNRESOLVED:bad"),
        lambda d: d["claims"].__setitem__("claims", []),  # research entry with 0 claims
        lambda d: d["claims"]["claims"][0].__setitem__("qualifiers", ["in_vitro", "in_vitro"]),  # uniqueItems
    ]
    for mutate in mutations:
        bad = copy.deepcopy(sample_doc)
        mutate(bad)
        assert fast_entry(bad) is False
        assert entry_validator.is_valid(bad) is False
        errs = schema_v02._schema_errors(bad, "entry", REPO_ROOT)
        assert errs, "expected schema errors on mutated entry"

    # Also check site_export.schema.json (including unevaluatedProperties on geneOnlyClaim)
    export_val, fast_export = web_build._cached_export_validator_pair(
        str((REPO_ROOT / "src" / "a4b" / "site_export.schema.json").resolve())
    )
    assert fast_export({}) is False
    assert export_val.is_valid({}) is False
    errs_fast = web_build._fast_schema_iter_errors(export_val, fast_export, {})
    assert errs_fast and [e.message for e in errs_fast] == [
        e.message for e in sorted(export_val.iter_errors({}), key=lambda err: list(err.absolute_path))
    ]

    # F4: compile_fast_schema_check must agree with Draft202012Validator under not/if/oneOf & uniqueItems.
    neg_cases = [
        ({"not": {"type": "integer"}}, 1.0),
        ({"if": {"type": "integer"}, "then": False}, 1.0),
        ({"oneOf": [{"type": "integer"}, {"type": "number"}]}, 1.0),
        ({"not": {"minimum": 1}}, float("nan")),
        ({"properties": {"n": {"not": {"type": "integer"}}}}, {"n": 2.0}),
        ({"not": {"type": "number"}}, float("nan")),
        ({"oneOf": [{"required": ["a"]}, {"required": ["b"]}]}, {"a": 1, "b": 2}),
        ({"type": "array", "uniqueItems": True}, ["x", "x"]),
        ({"type": "array", "uniqueItems": True}, [1, 1.0]),
        ({"type": "array", "uniqueItems": True}, [{"a": 1}, {"a": 1}]),
    ]
    for sch, val in neg_cases:
        v = Draft202012Validator(sch)
        for fin_flag in (False, True):
            fc = schema_validator.compile_fast_schema_check(v, finite_numbers=fin_flag)
            assert fc(val) is v.is_valid(val), (sch, val, fin_flag)


def test_load_json_strict_rejects_literals_and_overflow(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text('{"a": [1.5, -2.25, 0]}', encoding="utf-8")
    assert web_build._load_json_strict(good) == {"a": [1.5, -2.25, 0]}

    for idx, bad_payload in enumerate(('{"a": NaN}', '{"a": Infinity}', '{"a": [1e999, -1e400]}')):
        bad = tmp_path / f"bad_{idx}.json"
        bad.write_text(bad_payload, encoding="utf-8")
        with pytest.raises(ValueError, match="is not a finite number"):
            web_build._load_json_strict(bad)


def test_private_string_checker_cache_parity_and_rejection() -> None:
    matcher = map_sqlite._load_leak_matcher(REPO_ROOT)
    fake_user = "secretuser"
    fake_custom_path = "/" + "opt/custom_work/" + fake_user
    fake_mac = "/" + "Users/" + "alice/project"
    checker = map_sqlite._PrivateStringChecker([fake_user, fake_custom_path], matcher)
    checker.check_row(("PMC1234567", "ENSG00000165699", "open_core"), "test[0]")
    checker.check_row(("PMC1234567", "ENSG00000165699", "open_core"), "test[1]")
    assert "PMC1234567" in checker.safe_cache

    with pytest.raises(ValueError, match="private filesystem path or identifier"):
        checker.check_row(("ok", fake_mac), "bad[0]")
    with pytest.raises(ValueError, match="local account/host identifier"):
        checker.check_row(("ok", f"built by {fake_user}"), "bad[1]")
    with pytest.raises(ValueError, match="local home path leaked"):
        checker.check_row(("ok", f"{fake_custom_path}/nested/file"), "bad[2]")
    # Must never cache failing strings; repeating the check must still raise.
    with pytest.raises(ValueError, match="local account/host identifier"):
        checker.check_text(f"built by {fake_user}", "bad[3]")
    # Nested containers in row must also be walked and rejected.
    with pytest.raises(ValueError, match="private filesystem path or identifier"):
        checker.check_row((1, ["ok", fake_mac]), "bad[4]")


def test_postprocess_claims_map_single_and_multi_bundle_parity(synth_reg: Registry) -> None:
    claim_key_a = json.dumps(
        ["increases", [json.dumps({"node": f"gene:{SYNTH_GENE_A}"}, sort_keys=True), json.dumps({"node": f"disease:{SYNTH_DISEASE}"}, sort_keys=True)], {"taxon": "NCBITaxon:9606"}, "two_group", []],
        sort_keys=True,
    )
    claim_key_b = json.dumps(
        [
            "associated_with",
            [
                json.dumps({"node": f"gene:{SYNTH_GENE_A}", "form": {"modifications": ["phosphorylated"]}}, sort_keys=True),
                json.dumps({"node": f"gene:{SYNTH_GENE_B}"}, sort_keys=True),
            ],
            {"taxon": "NCBITaxon:9606"},
            "continuous",
            [],
        ],
        sort_keys=True,
    )
    claim_key_b_noform = json.dumps(
        [
            "associated_with",
            [
                json.dumps({"node": f"gene:{SYNTH_GENE_A}"}, sort_keys=True),
                json.dumps({"node": f"gene:{SYNTH_GENE_B}"}, sort_keys=True),
            ],
            {"taxon": "NCBITaxon:9606"},
            "continuous",
            [],
        ],
        sort_keys=True,
    )
    claim_key_c = json.dumps(
        [
            "associated_with",
            [
                json.dumps({"node": f"gene:{SYNTH_GENE_B}"}, sort_keys=True),
                json.dumps({"node": f"gene:{SYNTH_GENE_A}"}, sort_keys=True),
            ],
            {"taxon": "NCBITaxon:10090"},
            "continuous",
            [],
        ],
        sort_keys=True,
    )

    cm = {
        "nodes": [
            {"id": f"gene:{SYNTH_GENE_A}", "key": SYNTH_GENE_A, "label": "FAKE_GENE_1", "kind": "gene", "kind_label": "Gene", "has_registry_id": True, "n_claims": 2, "n_papers": 2},
            {"id": f"gene:{SYNTH_GENE_B}", "key": SYNTH_GENE_B, "label": "FAKE_GENE_2", "kind": "gene", "kind_label": "Gene", "has_registry_id": True, "n_claims": 2, "n_papers": 2},
            {"id": f"disease:{SYNTH_DISEASE}", "key": SYNTH_DISEASE, "label": "tuberous sclerosis", "kind": "disease", "kind_label": "Disease", "has_registry_id": True, "n_claims": 1, "n_papers": 1},
        ],
        "links": [
            {
                "key": claim_key_a,
                "source": f"gene:{SYNTH_GENE_A}",
                "target": f"disease:{SYNTH_DISEASE}",
                "directed": True,
                "predicate_family": "increases",
                "predicate_family_label": "Increases",
                "context": {"taxon": "NCBITaxon:9606"},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [{"paper_id": "PMC9900001", "year": 2024, "dataset_ids": [], "claims": [{"claim_id": "PMC9900001.c01", "direction": "increase", "significance": "significant", "significance_label": "Significant"}]}],
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
            {
                "key": claim_key_b,
                "source": f"gene:{SYNTH_GENE_A}",
                "target": f"gene:{SYNTH_GENE_B}",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "Associated with",
                "context": {"taxon": "NCBITaxon:9606"},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [{"paper_id": "PMC9900001", "year": 2024, "dataset_ids": [], "claims": [{"claim_id": "PMC9900001.c02", "direction": "increase", "significance": "significant", "significance_label": "Significant"}]}],
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
            {
                "key": claim_key_b_noform,
                "source": f"gene:{SYNTH_GENE_A}",
                "target": f"gene:{SYNTH_GENE_B}",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "Associated with",
                "context": {"taxon": "NCBITaxon:9606"},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [{"paper_id": "PMC9900003", "year": 2025, "dataset_ids": [], "claims": [{"claim_id": "PMC9900003.c01", "direction": "decrease", "significance": "significant", "significance_label": "Significant"}]}],
                "directions": ["decrease"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
            {
                "key": claim_key_c,
                "source": f"gene:{SYNTH_GENE_B}",
                "target": f"gene:{SYNTH_GENE_A}",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "Associated with",
                "context": {"taxon": "NCBITaxon:10090"},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [{"paper_id": "PMC9900002", "year": 2025, "dataset_ids": [], "claims": [{"claim_id": "PMC9900002.c01", "direction": "decrease", "significance": "significant", "significance_label": "Significant"}]}],
                "directions": ["decrease"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
        ],
    }

    res1 = map_postprocess.postprocess_claims_map(cm, reg=synth_reg, repo_root=REPO_ROOT)
    res2 = map_postprocess.postprocess_claims_map(cm, reg=synth_reg, repo_root=REPO_ROOT)
    assert res1 == res2

    l2_bundles = res1["layers"]["L2"]["link_bundles"]
    multi = [b for b in l2_bundles if b["predicate_family"] == "associated_with"]
    assert len(multi) == 1
    assert multi[0]["strict_link_count"] == 3
    assert multi[0]["context_agreement"] == "context_divergent"
    cdiff = json.loads(multi[0]["context_diff_json"])
    assert "taxon" in cdiff["differing_fields"]

    # L1 form vs noform sibling discordant pairing (kills mp_noform_skip).
    l1_assoc = [b for b in res1["layers"]["L1"]["link_bundles"] if b["predicate_family"] == "associated_with"]
    assert sum(1 for b in l1_assoc if json.loads(b["context_diff_json"]).get("form_discordant") is True) == 2

    # Single-row context diff must drop empty fields from shared (kills mp_single_row_empty_shared).
    single_diff = map_postprocess._build_context_diff(
        [
            {
                "link": {
                    "key": claim_key_a,
                    "directed": True,
                    "predicate_family": "increases",
                    "predicate_family_label": "Increases",
                    "context": {},
                    "papers": [{"paper_id": "PMC9900001", "claims": [{"claim_id": "PMC9900001.c01"}]}],
                    "directions": ["increase"],
                    "status": "claim",
                },
                "key_parts": ("increases", [{}, {}], {}, "", []),
                "modality_pair": ("gene", "disease"),
                "species_set": set(),
            }
        ],
        labels_by_id={},
    )
    assert "taxon" not in single_diff["shared"]
    assert "disease" not in single_diff["shared"]
    assert "conditions" not in single_diff["shared"]
    assert single_diff["shared"] == {"modality": "gene \u2192 disease", "form": "total"}


def test_normaliser_load_entry_preserves_preloaded_paper_doc(tmp_path: Path, synth_reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    pdir = write_paper_entry(papers_root, "PMC9900021", schema_version="0.2", contributor="alice_synth")
    preloaded = schema_v02.safe_yaml_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    snapshot = copy.deepcopy(preloaded)
    loaded = normaliser.load_entry(pdir, reg=synth_reg, repo_root=REPO_ROOT, paper_doc=preloaded, skip_validation=True)
    assert loaded["paper"]["schema_version"] == "0.4"
    assert preloaded == snapshot


def test_end_to_end_export_sqlite_and_site_build_determinism(
    tmp_path: Path, views_dir_uncombined: Path, synth_reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    write_paper_entry(papers_root, "PMC9900011", contributor="alice_synth", disease_label="tuberous sclerosis")
    write_paper_entry(papers_root, "PMC9900012", contributor="bob_synth", disease_label="tuberous sclerosis")

    # Add a trusted verification file for PMC9900011 to exercise shared verification cache.
    verif_dir = tmp_path / "trusted_verifications"
    verif_dir.mkdir(parents=True, exist_ok=True)
    raw_claims = (papers_root / "PMC9900" / "PMC9900011" / "claims.yaml").read_bytes()
    content_sha = claims_hash.claims_content_sha256(raw_claims)
    (verif_dir / "PMC9900011.claims.json").write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": "PMC9900011",
                "claims_content_sha256": content_sha,
                "access_status": "open_access_reuse",
                "text_source": "fetched",
                "claims": {"c01": {"status": "machine_verified"}},
                "completeness": {
                    "status": "checked",
                    "n_figures": 1,
                    "n_tables": 0,
                    "n_uncovered_figures": 0,
                    "n_uncovered_tables": 0,
                    "all_main_figures_tables_covered": True,
                },
            }
        ),
        encoding="utf-8",
    )

    # Verify resolve_papers_verification_statuses deduplicates repeated entries cleanly
    # without conflating distinct access_status or pdir for the same paper_id.
    loaded_entries = site._load_site_entries(papers_root, synth_reg)
    cache_out: dict[tuple[str, str, str, str | None], dict[str, Any] | None] = {}
    statuses = resolve_papers_verification_statuses(
        papers_root,
        loaded_entries["view_entries"] + loaded_entries["v02_entries"],
        verifications_dir=verif_dir,
        repo_root=REPO_ROOT,
        access_statuses=site._paper_access_statuses(loaded_entries["paper_docs"]),
        loaded_verifications_out=cache_out,
    )
    assert statuses["PMC9900011.c01"] == "machine_verified"
    assert len(cache_out) == 2

    alt_dir = tmp_path / "alt_papers"
    write_paper_entry(alt_dir, "PMC9900011", contributor="alice_synth", access_status="restricted", disease_label="tuberous sclerosis")
    alt_entry_open = {
        "paper_id": "PMC9900011",
        "dir": str(papers_root / "PMC9900" / "PMC9900011"),
        "paper": {"paper_id": "PMC9900011", "access_status": "open_access_reuse"},
        "claims": [{"claim_id": "c01"}],
    }
    alt_entry_restricted = {
        "paper_id": "PMC9900011",
        "dir": str(alt_dir / "PMC9900" / "PMC9900011"),
        "paper": {"paper_id": "PMC9900011", "access_status": "restricted"},
        "claims": [{"claim_id": "c02"}],
    }
    split_cache: dict[tuple[str, str, str, str | None], dict[str, Any] | None] = {}
    restricted_first = resolve_papers_verification_statuses(
        None,
        [alt_entry_restricted, alt_entry_open],
        verifications_dir=verif_dir,
        repo_root=REPO_ROOT,
        loaded_verifications_out=split_cache,
    )
    assert restricted_first["PMC9900011.c01"] == "machine_verified"
    assert restricted_first["PMC9900011.c02"] == "unverified"
    assert len(split_cache) == 2

    alt_entry_restricted_c01 = {
        **alt_entry_restricted,
        "claims": [{"claim_id": "c01"}],
    }
    alt_entry_open_c02 = {
        **alt_entry_open,
        "claims": [{"claim_id": "c02"}],
    }
    split_cache2: dict[tuple[str, str, str, str | None], dict[str, Any] | None] = {}
    mixed = resolve_papers_verification_statuses(
        None,
        [alt_entry_open_c02, alt_entry_restricted_c01],
        verifications_dir=verif_dir,
        repo_root=REPO_ROOT,
        loaded_verifications_out=split_cache2,
    )
    assert mixed["PMC9900011.c01"] == "unverified"
    assert mixed["PMC9900011.c02"] == "unverified"
    assert len(split_cache2) == 2

    def _run_build(tag: str) -> tuple[Path, Path, Path]:
        exp = tmp_path / f"export_{tag}"
        rel = tmp_path / f"release_{tag}"
        dist = tmp_path / f"dist_{tag}"
        site.export_site_data(
            [SYNTH_DISEASE],
            papers_root,
            views_dir_uncombined,
            exp,
            reg=synth_reg,
            release_dir=rel,
            repo_root=REPO_ROOT,
            skip_git_history=True,
            verifications_dir=verif_dir,
        )
        web_build.build_first_slice(
            export_dir=exp,
            out_dir=dist,
            repo_root=REPO_ROOT,
            built_at="2026-12-15 00:00 UTC",
            site_url="https://agents4bio.com",
            github_repo="Harlan144/Agents4Bio",
            map_release_meta=rel / "map_release_meta.json",
            papers_root=papers_root,
            skip_git_history=True,
        )
        return exp, rel, dist

    exp_a, rel_a, dist_a = _run_build("a")
    exp_b, rel_b, dist_b = _run_build("b")

    disease_json = f"{SYNTH_DISEASE.replace(':', '_')}.json"
    for fname in ("claims_map.json", "points.json", "contributors.json", "reviews.json", "quests.json", "index.json", disease_json):
        assert (exp_a / fname).read_text(encoding="utf-8") == (exp_b / fname).read_text(encoding="utf-8"), fname

    pts = json.loads((exp_a / "points.json").read_text(encoding="utf-8"))
    by_contrib = {r["contributor"]: r for r in pts["rows"]}
    assert by_contrib["alice_synth"]["full_coverage_papers"] == 1
    assert by_contrib["bob_synth"]["full_coverage_papers"] == 0

    for rel_file in ("feeds/all.xml", "map/graph.json", "map/graph_gene.json", "map/graph_bundles.json", "map/links.json", "papers/shards/manifest.json"):
        assert (dist_a / rel_file).read_text(encoding="utf-8") == (dist_b / rel_file).read_text(encoding="utf-8"), rel_file

    with sqlite3.connect(rel_a / "a4b_map.sqlite") as ca, sqlite3.connect(rel_b / "a4b_map.sqlite") as cb:
        assert ca.execute("SELECT paper_id, title, claim_count FROM papers ORDER BY paper_id").fetchall() == cb.execute(
            "SELECT paper_id, title, claim_count FROM papers ORDER BY paper_id"
        ).fetchall()
        assert ca.execute("SELECT claim_id, verification_status FROM claims ORDER BY claim_id").fetchall() == cb.execute(
            "SELECT claim_id, verification_status FROM claims ORDER BY claim_id"
        ).fetchall()
