"""KAN-312: Route C pre-quantified RNA-seq connector (recount3, ARCHS4, CELLxGENE Census)."""

from __future__ import annotations

import builtins
import csv
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import shutil
import sys
import threading
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import scipy.sparse as sp
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import route_c  # noqa: E402
from a4b.checker import (  # noqa: E402
    check_dataset_dir,
    hash_tables,
    load_dataset_docs,
    parse_dataset_to_tables,
)
from a4b.claim_identity import format_recomputed_support_summary, summarize_recomputed_support  # noqa: E402
from a4b.cli import main as cli_main  # noqa: E402
from a4b.data_fetch import ChecksumMismatchError, DataFetchError, InsecureSourceError, UnsafeZipMemberError  # noqa: E402
from a4b.models import run_dataset_models, run_models_from_tables  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402

MOUSE_TAXON = "NCBITaxon:10090"
HUMAN_TAXON = "NCBITaxon:9606"
RNA_SEQ_MODALITY = "OBI:0001271"

# Verified mouse Ensembl IDs from examples/registry/seed_terms.yaml (plus Xist/Ddx3y sex markers)
MOUSE_FEATURES = [
    ("ENSMUSG00000029752", "Asns"),
    ("ENSMUSG00000038508", "Gdf15"),
    ("ENSMUSG00000029368", "Alb"),
    ("ENSMUSG00000024621", "Csf1r"),
    ("ENSMUSG00000086503", "Xist"),
    ("ENSMUSG00000069045", "Ddx3y"),
    ("ENSMUSG00000042406", "Atf4"),
    ("ENSMUSG00000029580", "Actb"),
    ("ENSMUSG00000057666", "Gapdh"),
    ("UNMAPPED_GENE_X", "UNMAPPED_GENE_X"),
]

# Verified human Ensembl IDs from registry/ (plus XIST/DDX3Y sex markers)
HUMAN_FEATURES = [
    ("ENSG00000018607", "ENSG00000018607"),
    ("ENSG00000042304", "ENSG00000042304"),
    ("ENSG00000064489", "ENSG00000064489"),
    ("ENSG00000067601", "ENSG00000067601"),
    ("ENSG00000073905", "ENSG00000073905"),
    ("ENSG00000078319", "ENSG00000078319"),
    ("ENSG00000229807", "XIST"),
    ("ENSG00000129824", "DDX3Y"),
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_route_c_dataset(
    base_dir: Path,
    *,
    dataset_id: str,
    route_c_cfg: dict[str, Any],
    samples_rows: list[dict[str, Any]],
    taxon: str = MOUSE_TAXON,
    declared_scale: str = "raw_counts",
    unit_of_replication: str = "animal",
    include_sources: bool = True,
    comp_marker: str | None = "ENSMUSG00000024621",
) -> Path:
    ds_dir = base_dir / dataset_id
    (ds_dir / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds_dir / "fixtures").mkdir(parents=True, exist_ok=True)

    samples_file = route_c_cfg.get("samples_file", "samples.tsv")
    samples_path = ds_dir / samples_file
    samples_df = pd.DataFrame(samples_rows)
    samples_bytes = samples_df.to_csv(sep="\t", index=False).encode("utf-8")
    samples_path.write_bytes(samples_bytes)

    manifest: dict[str, Any] = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": dataset_id,
        "taxon": taxon,
        "modality": RNA_SEQ_MODALITY,
        "declared_scale": declared_scale,
        "unit_of_replication": unit_of_replication,
        "replicate_unit_evidence": "repository_metadata",
        "sex_evidence": "repository_metadata",
        "expected_sample_count": len(samples_rows),
        "exclusions": [],
        "positive_controls": [],
        "route_c": route_c_cfg,
    }
    if include_sources:
        manifest["sources"] = [
            {
                "kind": "contributor_sample_sheet",
                "url": None,
                "local_name": samples_file,
                "sha256": _sha256_bytes(samples_bytes),
                "bytes": len(samples_bytes),
            }
        ]
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    contrast_id = f"{dataset_id}.treat_vs_ctrl"
    contrast: dict[str, Any] = {
        "schema_version": "0.1",
        "contrast_id": contrast_id,
        "dataset_id": dataset_id,
        "question_title": "Treatment vs control expression change",
        "variable": {"kind": "drug", "target": "CHEBI:9168"},
        "variable_type": "two_group",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": unit_of_replication,
        "author_model_spec": {"unit": "replicate", "test": "ols_log1p"},
        "context": {"taxon": taxon},
    }
    if comp_marker is not None:
        contrast["composition_marker_column"] = comp_marker
    (ds_dir / "contrasts" / "treat_vs_ctrl.yaml").write_text(
        yaml.safe_dump(contrast, sort_keys=False), encoding="utf-8"
    )
    return ds_dir


def _default_mouse_samples(id_col: str = "srs", prefix: str = "SRS") -> list[dict[str, Any]]:
    depths = [10200, 11800, 10900, 12700, 10500, 12100, 11300, 12400]
    rows = []
    for i in range(1, 9):
        is_case = i <= 4
        sex = "female" if i % 2 == 1 else "male"
        rows.append(
            {
                "sample_id": f"M{i:02d}",
                "replicate_unit_id": f"M{i:02d}",
                id_col: f"{prefix}{100 + i}",
                "treatment": "treated" if is_case else "control",
                "sex": sex,
                "batch": "B1" if i in (1, 2, 5, 6) else "B2",
                "depth": str(depths[i - 1]),
            }
        )
    return rows


def _synthetic_mouse_counts(sample_keys: list[str], *, asns_fold: float = 4.0) -> pd.DataFrame:
    data: dict[str, list[int]] = {}
    for idx, key in enumerate(sample_keys):
        is_case = idx < 4
        is_female = idx % 2 == 0
        vals = [
            400 if is_case else 100,   # Asns (4x higher in treated)
            200 if is_case else 220,   # Gdf15
            1000 + idx * 15,           # Alb
            300 + idx * 10,            # Csf1r
            500 if is_female else 2,   # Xist
            2 if is_female else 480,   # Ddx3y
            350,                       # Atf4
            600,                       # Actb
            550,                       # Gapdh
            42 + idx,                  # UNMAPPED_GENE_X
        ]
        if asns_fold != 4.0:
            vals[0] = int(round((100 * asns_fold) if is_case else 100))
        data[key] = vals
    return pd.DataFrame(data, index=[fid for fid, _ in MOUSE_FEATURES])


# --- 1. Provider extraction & end-to-end model tests ---


def test_recount3_tsv_gz_end_to_end_and_models(tmp_path: Path) -> None:
    samples = _default_mouse_samples(id_col="srs", prefix="SRS")
    keys = [r["srs"] for r in samples]
    counts_df = _synthetic_mouse_counts(keys)
    # Use versioned Ensembl IDs on the first gene to verify deterministic version stripping.
    counts_df.index = [
        "ENSMUSG00000029752.14" if idx == 0 else fid
        for idx, fid in enumerate(counts_df.index)
    ]

    tsv_text = (
        "# release: recount3@2023-05-15\n"
        "# licence: CC BY 4.0\n"
        "# study_accession: SRP000312\n"
        + counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False)
    )
    gz_bytes = gzip.compress(tsv_text.encode("utf-8"))

    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP000312",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP000312",
            "release": "recount3@2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "recount3_SRP000312.tsv.gz",
            "sha256": _sha256_bytes(gz_bytes),
            "bytes": len(gz_bytes),
        },
        samples_rows=samples,
        include_sources=False,
    )
    (ds_dir / "fixtures" / "recount3_SRP000312.tsv.gz").write_bytes(gz_bytes)

    res, tables = check_dataset_dir(ds_dir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert res.passed, res.hard_errors
    assert res.info["route"] == "route_c"
    assert res.info["prequantified_source"]["provider"] == "recount3"
    assert res.info["n_unmapped_features"] == 1
    assert tables is not None

    out_dir = tmp_path / "models_out"
    receipt = run_dataset_models(ds_dir, out_dir=out_dir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert load_and_validate(receipt, "receipt.schema.json", REPO_ROOT) == []
    assert receipt["info"]["route"] == "route_c"
    expected_prov = "contributor-supplied, derived from recount3@2023-05-15"
    assert receipt["info"]["source_provenance"] == expected_prov
    assert receipt["info"]["prequantified_source"]["source_provenance"] == expected_prov
    assert receipt["info"]["prequantified_source"]["study_accession"] == "SRP000312"
    assert any(
        "route_c_prequantified_reconstruction" in f and expected_prov in f for f in receipt["soft_flags"]
    )
    assert (out_dir / "unmapped_features.csv").is_file()

    obs = pq.read_table(out_dir / "SRP000312.treat_vs_ctrl.parquet").to_pandas()
    assert set(obs["model_id"]) == {"m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"}
    assert set(obs["route"]) == {"route_c"}
    assert set(obs["source_provenance"]) == {expected_prov}
    assert obs["prequantified_source"].nunique() == 1
    assert expected_prov in json.loads(obs["prequantified_source"].iloc[0])["source_provenance"]
    assert obs["normalization_detail"].str.contains("prequantified_source").all()
    assert obs["normalization_detail"].str.contains(expected_prov).all()

    recomp_summary = summarize_recomputed_support(
        [
            {
                "source": "vector_link_reproduction",
                "paper_id": "PMC9999999",
                "claim_id": "PMC9999999.C1",
                "verification_status": "machine_verified",
                "direction_agreement": "agrees",
                "source_provenance": expected_prov,
            }
        ]
    )
    assert recomp_summary["source_provenances"] == [expected_prov]
    assert expected_prov in format_recomputed_support_summary(recomp_summary, include_counts=True)

    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    assert m1.loc["ENSMUSG00000029752", "model_status"] == "estimable"
    assert float(m1.loc["ENSMUSG00000029752", "effect"]) > 1.0
    assert bool(m1.loc["UNRESOLVED:UNMAPPED_GENE_X", "mapped"]) is False


def test_archs4_hdf5_extraction_both_orientations_and_series_guard(tmp_path: Path) -> None:
    h5py = pytest.importorskip("h5py")
    samples = _default_mouse_samples(id_col="gsm", prefix="GSM")
    keys = [r["gsm"] for r in samples]
    counts_df = _synthetic_mouse_counts(["GSM_EXTRA_0", *keys, "GSM_EXTRA_1"])

    h5_path = tmp_path / "archs4_mouse_v2.2.h5"
    with h5py.File(h5_path, "w") as fh:
        fh.attrs["licence"] = "CC BY 4.0"
        fh.attrs["release"] = "2.2"
        dgrp = fh.create_group("data")
        # Store as (samples, genes) orientation to test orientation detection + column slicing.
        dgrp.create_dataset("expression", data=counts_df.to_numpy(dtype=np.int32).T)
        mgrp = fh.create_group("meta")
        ggrp = mgrp.create_group("genes")
        ggrp.create_dataset("ensembl_gene_id", data=np.array([g.encode("utf-8") for g in counts_df.index]))
        sgrp = mgrp.create_group("samples")
        all_gsms = list(counts_df.columns)
        sgrp.create_dataset("geo_accession", data=np.array([s.encode("utf-8") for s in all_gsms]))
        sgrp.create_dataset(
            "series_id",
            data=np.array([b"GSE_OTHER" if s.startswith("GSM_EXTRA") else b"GSE999001,GSE0001" for s in all_gsms]),
        )

    h5_bytes = h5_path.read_bytes()
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="GSE999001",
        route_c_cfg={
            "provider": "archs4",
            "study_accession": "GSE999001",
            "release": "archs4@2.2",
            "species": MOUSE_TAXON,
            "licence": "CC BY 4.0",
            "local_cache_path": "archs4_mouse_v2.2.h5",
            "sha256": _sha256_bytes(h5_bytes),
            "bytes": len(h5_bytes),
        },
        samples_rows=samples,
    )
    in_dir = tmp_path / "staged"
    in_dir.mkdir()
    (in_dir / "archs4_mouse_v2.2.h5").write_bytes(h5_bytes)

    out_dir = tmp_path / "archs4_out"
    receipt = run_dataset_models(ds_dir, out_dir=out_dir, input_dir=in_dir, repo_root=DEMO_ROOT)
    assert receipt["info"]["prequantified_source"]["provider"] == "archs4"
    assert receipt["info"]["source_provenance"] == "contributor-supplied, derived from archs4@2.2"
    obs = pq.read_table(out_dir / "GSE999001.treat_vs_ctrl.parquet").to_pandas()
    assert set(obs["route"]) == {"route_c"}

    # Series mismatch fails loudly (update manifest pin to match rewritten test H5)
    with h5py.File(in_dir / "archs4_mouse_v2.2.h5", "a") as fh:
        del fh["meta/samples/series_id"]
        fh["meta/samples"].create_dataset(
            "series_id", data=np.array([b"GSE_WRONG" for _ in range(len(all_gsms))])
        )
    bad_bytes = (in_dir / "archs4_mouse_v2.2.h5").read_bytes()
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    man["route_c"]["sha256"] = _sha256_bytes(bad_bytes)
    man["route_c"]["bytes"] = len(bad_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    res_bad, _ = check_dataset_dir(ds_dir, input_dir=in_dir, repo_root=DEMO_ROOT)
    assert not res_bad.passed
    assert any("belongs to series" in e for e in res_bad.hard_errors)


def test_cellxgene_census_anndata_free_csr_hdf5_pseudobulk(tmp_path: Path, session_reg) -> None:
    h5py = pytest.importorskip("h5py")
    samples = []
    for i in range(1, 7):
        samples.append(
            {
                "sample_id": f"DONOR_S{i}",
                "replicate_unit_id": f"DONOR_{i}",
                "donor_id": f"D{i}",
                "treatment": "treated" if i <= 3 else "control",
                "sex": "female" if i % 2 == 1 else "male",
            }
        )

    # 2 cells per donor (12 target cells) + 2 cells from an unrelated collection (must be filtered out!)
    donor_list = [f"D{i}" for i in range(1, 7) for _ in range(2)] + ["D1", "D2"]
    coll_list = ["col-target-123"] * 12 + ["col-other-999"] * 2
    gene_ids = [gid for gid, _ in HUMAN_FEATURES]
    dense_cells = np.zeros((len(donor_list), len(gene_ids)), dtype=np.int32)
    for row_idx in range(12):
        donor_num = (row_idx // 2) + 1
        is_case = donor_num <= 3
        is_fem = donor_num % 2 == 1
        dense_cells[row_idx] = [
            250 if is_case else 60,  # ENSG00000018607
            120,
            140,
            160,
            180,
            200,
            300 if is_fem else 1,    # XIST
            1 if is_fem else 280,    # DDX3Y
        ]
    # Poisoned counts in unrelated collection that must NOT enter pseudobulk
    dense_cells[12:, :] = 999999

    csr = sp.csr_matrix(dense_cells)
    h5_path = tmp_path / "census_slice.h5"
    with h5py.File(h5_path, "w") as fh:
        fh.attrs["licence"] = "CC BY 4.0"
        fh.attrs["census_version"] = "2024-07-01"
        xgrp = fh.create_group("X")
        xgrp.attrs["encoding-type"] = "csr_matrix"
        xgrp.create_dataset("data", data=csr.data)
        xgrp.create_dataset("indices", data=csr.indices.astype(np.int32))
        xgrp.create_dataset("indptr", data=csr.indptr.astype(np.int64))
        xgrp.create_dataset("shape", data=np.array(csr.shape, dtype=np.int64))

        obs = fh.create_group("obs")
        # Categorical encoding for donor_id (like AnnData H5AD) + flat dataset for collection_id
        d_cats = sorted(set(donor_list))
        d_codes = np.array([d_cats.index(d) for d in donor_list], dtype=np.int8)
        dgrp = obs.create_group("donor_id")
        dgrp.create_dataset("categories", data=np.array([c.encode("utf-8") for c in d_cats]))
        dgrp.create_dataset("codes", data=d_codes)
        obs.create_dataset("collection_id", data=np.array([c.encode("utf-8") for c in coll_list]))

        var = fh.create_group("var")
        var.create_dataset("feature_id", data=np.array([g.encode("utf-8") for g in gene_ids]))

    h5_bytes = h5_path.read_bytes()
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="CXG_TEST_01",
        taxon=HUMAN_TAXON,
        unit_of_replication="donor",
        comp_marker=None,
        route_c_cfg={
            "provider": "cellxgene_census",
            "collection_id": "col-target-123",
            "release": "2024-07-01",
            "species": HUMAN_TAXON,
            "licence": "CC BY 4.0",
            "local_cache_path": "census_slice.h5",
            "sha256": _sha256_bytes(h5_bytes),
            "bytes": len(h5_bytes),
        },
        samples_rows=samples,
    )
    (ds_dir / "fixtures" / "census_slice.h5").write_bytes(h5_bytes)

    samples_df, matrix_df, prov = route_c.extract_route_c_dataset(ds_dir, repo_root=REPO_ROOT)
    assert len(samples_df) == 6
    # 2 cells per donor * 250 = 500 for case donor D1 (ignoring poisoned 999999 in col-other-999)
    assert float(matrix_df.loc["ENSG00000018607", "DONOR_S1"]) == 500.0
    assert float(matrix_df.loc["ENSG00000018607", "DONOR_S4"]) == 120.0
    assert prov["prequantified_source"]["cell_counts"] == {f"D{i}": 2 for i in range(1, 7)}

    out_dir = tmp_path / "cxg_models"
    receipt = run_dataset_models(ds_dir, out_dir=out_dir, repo_root=REPO_ROOT)
    assert receipt["info"]["route"] == "route_c"
    assert receipt["info"]["prequantified_source"]["collection_id"] == "col-target-123"


def test_cellxgene_optional_dependency_missing_and_mocked_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_reg
) -> None:
    samples = [
        {"sample_id": f"S{i}", "replicate_unit_id": f"D{i}", "donor_id": f"D{i}", "treatment": "treated" if i <= 3 else "control"}
        for i in range(1, 7)
    ]
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="CXG_LIVE_01",
        taxon=HUMAN_TAXON,
        unit_of_replication="donor",
        comp_marker=None,
        route_c_cfg={
            "provider": "cellxgene_census",
            "dataset_id": "ds-abc",
            "collection_id": "col-xyz",
            "release": "cellxgene_census@2024-07-01",
            "species": "human",
            "licence": "CC BY 4.0",
            "sha256": "0" * 64,
            "bytes": 1,
        },
        samples_rows=samples,
    )

    # Disabled by default (F5: no unallowlisted/unpinned network bypass)
    with pytest.raises(route_c.RouteCError, match="local_cache_path|source_url"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=REPO_ROOT)

    real_import = builtins.__import__

    def _block_census(name: str, *args: Any, **kwargs: Any):
        if name == "cellxgene_census":
            raise ModuleNotFoundError("No module named 'cellxgene_census'", name="cellxgene_census")
        return real_import(name, *args, **kwargs)

    monkeypatch.setitem(sys.modules, "cellxgene_census", None)
    monkeypatch.setattr(builtins, "__import__", _block_census)
    with pytest.raises(route_c.RouteCDependencyError, match="cellxgene_census"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=REPO_ROOT, allow_live_census=True)

    # Mocked live cellxgene_census works with explicit allow_live_census=True and applies all declared filters
    seen_calls: dict[str, Any] = {}

    class _Ctx:
        def __enter__(self):
            return "MOCK_SOMA"

        def __exit__(self, *a):
            return False

    fake_adata = SimpleNamespace(
        X=np.array([[10, 20]] * 6, dtype=float),
        obs=pd.DataFrame({"donor_id": [f"D{i}" for i in range(1, 7)]}),
        var=pd.DataFrame({"feature_id": ["ENSG00000018607", "ENSG00000042304"]}),
    )

    def _open_soma(**kw: Any) -> _Ctx:
        seen_calls["census_version"] = kw.get("census_version")
        return _Ctx()

    def _get_anndata(soma: Any, organism: str, obs_value_filter: str) -> Any:
        seen_calls["obs_value_filter"] = obs_value_filter
        return fake_adata

    fake_mod = SimpleNamespace(open_soma=_open_soma, get_anndata=_get_anndata)
    monkeypatch.setattr(builtins, "__import__", real_import)
    monkeypatch.setitem(sys.modules, "cellxgene_census", fake_mod)
    sdf, mdf, prov = route_c.extract_route_c_dataset(ds_dir, repo_root=REPO_ROOT, allow_live_census=True)
    assert len(sdf) == 6
    assert mdf.shape == (2, 6)
    assert prov["prequantified_source"]["provider"] == "cellxgene_census"
    assert seen_calls["census_version"] == "2024-07-01"
    assert "dataset_id == 'ds-abc'" in seen_calls["obs_value_filter"]
    assert "collection_id == 'col-xyz'" in seen_calls["obs_value_filter"]


# --- 2. Missing sample exclusions.csv + MIN_REPLICATES_PER_LEVEL = 3 ---


def test_missing_samples_written_to_exclusions_csv_and_low_n_arm_fails_loudly(tmp_path: Path) -> None:
    # 4 treated + 4 control; drop 1 control -> 4 vs 3 passes and writes exclusions.csv
    samples = _default_mouse_samples(id_col="srs", prefix="SRS")
    present_keys = [r["srs"] for r in samples[:-1]]  # omit SRS108 (control M08)
    counts_df = _synthetic_mouse_counts(present_keys)
    # Also test formula neutralization in sample_id / lookup_id if present; keep clean M08 here
    tsv_bytes = counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")

    ds_ok = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_EXCLUSION_OK",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_EXCLUSION_OK",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        },
        samples_rows=samples,
    )
    (ds_ok / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)

    out_ok = tmp_path / "out_ok"
    receipt = run_dataset_models(ds_ok, out_dir=out_ok, repo_root=DEMO_ROOT)
    assert receipt["info"]["n_excluded_samples"] == 1
    assert receipt["info"]["exclusions_file"] == "exclusions.csv"
    excl_path = out_ok / "exclusions.csv"
    assert excl_path.is_file()
    with excl_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == [
        {
            "dataset_id": "SRP_EXCLUSION_OK",
            "sample_id": "M08",
            "lookup_id": "SRS108",
            "replicate_unit_id": "M08",
            "provider": "recount3",
            "reason": "missing_from_shared_resource",
        }
    ]

    # Now drop a second control sample -> remaining control arm has 2 < MIN_REPLICATES_PER_LEVEL (3) -> MUST fail loudly!
    counts_low = counts_df.drop(columns=["SRS107"])
    low_bytes = counts_low.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    (ds_ok / "fixtures" / "counts.tsv").write_bytes(low_bytes)
    man_ok = yaml.safe_load((ds_ok / "manifest.yaml").read_text(encoding="utf-8"))
    man_ok["route_c"]["sha256"] = _sha256_bytes(low_bytes)
    man_ok["route_c"]["bytes"] = len(low_bytes)
    (ds_ok / "manifest.yaml").write_text(yaml.safe_dump(man_ok, sort_keys=False), encoding="utf-8")
    out_low = tmp_path / "out_low"
    with pytest.raises(route_c.RouteCLowReplicatesError, match="MIN_REPLICATES_PER_LEVEL=3"):
        run_dataset_models(ds_ok, out_dir=out_low, repo_root=DEMO_ROOT)

    # Even on failure, exclusions.csv was written naming both missing samples!
    assert (out_low / "exclusions.csv").is_file()
    with (out_low / "exclusions.csv").open("r", encoding="utf-8") as fh:
        low_rows = list(csv.DictReader(fh))
    assert [r["sample_id"] for r in low_rows] == ["M07", "M08"]
    assert all(r["reason"] == "missing_from_shared_resource" for r in low_rows)


# --- 3. License, release, untrusted code refusal, and security guards ---


@pytest.mark.parametrize(
    "bad_licence",
    ["", "   ", "unknown", "unreviewed", "restricted", "CC BY-NC 4.0", "CC BY-SA 4.0", "CC BY-NC-SA 4.0", "proprietary"],
)
def test_license_validation_fails_loudly_on_unapproved_or_missing(bad_licence: str) -> None:
    with pytest.raises(route_c.RouteCLicenseError):
        route_c.validate_route_c_licence(bad_licence)


@pytest.mark.parametrize(
    "bad_release",
    ["", "latest", "current", "main", "head", "recount3@latest", "archs4@2023-05-15", "2023-13-01", "v1 2"],
)
def test_release_validation_fails_loudly_on_unpinned_or_mismatched(bad_release: str) -> None:
    with pytest.raises(route_c.RouteCReleaseError):
        route_c.validate_route_c_release(bad_release, provider="recount3")


def test_embedded_resource_license_or_release_mismatch_fails_loudly(tmp_path: Path) -> None:
    samples = _default_mouse_samples()
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    bad_lic_bytes = (
        "# licence: CC BY-NC-SA 4.0\n# release: 2023-05-15\n"
        + counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False)
    ).encode("utf-8")
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_BAD_META",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_BAD_META",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(bad_lic_bytes),
            "bytes": len(bad_lic_bytes),
        },
        samples_rows=samples,
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(bad_lic_bytes)
    with pytest.raises(route_c.RouteCLicenseError):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)

    bad_rel_bytes = (
        "# licence: CC BY 4.0\n# release: 2021-01-01\n"
        + counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False)
    ).encode("utf-8")
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(bad_rel_bytes)
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    man["route_c"]["sha256"] = _sha256_bytes(bad_rel_bytes)
    man["route_c"]["bytes"] = len(bad_rel_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    with pytest.raises(route_c.RouteCReleaseError):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)

    bad_acc_bytes = (
        "# licence: CC BY 4.0\n# release: 2023-05-15\n# study_accession: SRP_OTHER\n"
        + counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False)
    ).encode("utf-8")
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(bad_acc_bytes)
    man["route_c"]["sha256"] = _sha256_bytes(bad_acc_bytes)
    man["route_c"]["bytes"] = len(bad_acc_bytes)
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    with pytest.raises(route_c.RouteCError, match="study_accession"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)


def test_zero_untrusted_code_execution_refuses_parse_py_and_parser_key(tmp_path: Path) -> None:
    samples = _default_mouse_samples()
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    tsv_bytes = counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_NO_PARSE",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_NO_PARSE",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        },
        samples_rows=samples,
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)

    # Plant a malicious parse.py that would raise if ever imported or executed!
    sentinel = tmp_path / "pwned.txt"
    (ds_dir / "parse.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('RAN')\nraise RuntimeError('UNTRUSTED_RAN')\n",
        encoding="utf-8",
    )

    res_static, _ = check_dataset_dir(ds_dir, repo_root=DEMO_ROOT, static_only=True)
    assert not res_static.passed
    assert any("must not contain parse.py" in e for e in res_static.hard_errors)
    assert not sentinel.exists()

    res, _ = check_dataset_dir(ds_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any("must not contain parse.py" in e for e in res.hard_errors)
    assert not sentinel.exists()

    with pytest.raises(route_c.RouteCError, match="must not contain parse.py"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)

    with pytest.raises(ValueError, match="must not contain parse.py"):
        parse_dataset_to_tables(ds_dir, tmp_path / "tables", repo_root=DEMO_ROOT)
    assert not sentinel.exists()

    # Declaring parser alongside route_c in manifest.yaml is also refused everywhere
    (ds_dir / "parse.py").unlink()
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    man["parser"] = {"entrypoint": "parse.py:load_dataset"}
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    _, _, doc_errs = load_dataset_docs(ds_dir, DEMO_ROOT)
    assert doc_errs
    with pytest.raises(route_c.RouteCError, match="parser"):
        route_c.extract_route_c_dataset(ds_dir, repo_root=DEMO_ROOT)


def test_ssrf_host_allowlist_path_traversal_and_size_bounds(tmp_path: Path) -> None:
    # Unallowlisted host, http://, IP literal, creds
    bad_urls = [
        ("recount3", "http://recount-opendata.s3.amazonaws.com/x.tsv.gz"),
        ("recount3", "https://evil.example/x.tsv.gz"),
        ("recount3", "https://127.0.0.1/x.tsv.gz"),
        ("recount3", "https://169.254.169.254/latest/meta-data/"),
        ("recount3", "https://" + "user:pass@" + "recount-opendata.s3.amazonaws.com/x.tsv.gz"),
        ("archs4", "https://recount-opendata.s3.amazonaws.com/archs4.h5"),
    ]
    for prov, url in bad_urls:
        with pytest.raises(InsecureSourceError):
            route_c.validate_route_c_url(url, provider=prov)

    assert (
        route_c.validate_route_c_url(
            "https://recount-opendata.s3.amazonaws.com/data/SRP123.tsv.gz",
            provider="recount3",
        )
        == "https://recount-opendata.s3.amazonaws.com/data/SRP123.tsv.gz"
    )

    # Path traversal & local absolute path rejection in manifest route_c spec
    for bad_path in ("../secret.tsv", "/etc/passwd", "~" + "/data.h5", "sub/../../evil.tsv"):
        with pytest.raises((route_c.RouteCError, DataFetchError)):
            route_c.validate_route_c_spec(
                {
                    "provider": "recount3",
                    "study_accession": "SRP123",
                    "release": "2023-05-15",
                    "species": "mouse",
                    "licence": "CC BY 4.0",
                    "local_cache_path": bad_path,
                    "sha256": "a" * 64,
                    "bytes": 10,
                }
            )

    # Local loopback HTTP server tests: valid fetch, size cap, SHA-256 mismatch, redirect to evil host
    payload = b"gene_id\tSRS101\nENSMUSG00000029752\t10\n"
    expected_sha = _sha256_bytes(payload)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/redirect-evil":
                self.send_response(302)
                self.send_header("Location", "https://evil.example/stolen.tsv")
                self.end_headers()
                return
            if self.path == "/huge":
                self.send_response(200)
                self.send_header("Content-Length", "4096")
                self.end_headers()
                self.wfile.write(b"A" * 4096)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        host, port = srv.server_address
        base = f"http://{host}:{port}"
        dest = tmp_path / "staged.tsv"
        res = route_c.fetch_route_c_resource(
            f"{base}/ok.tsv",
            dest,
            provider="recount3",
            expected_sha256=expected_sha,
            expected_bytes=len(payload),
            max_bytes=1024,
            allow_loopback_http=True,
        )
        assert res["status"] == "fetched"
        assert dest.read_bytes() == payload

        # Idempotent re-fetch
        res2 = route_c.fetch_route_c_resource(
            f"{base}/ok.tsv",
            dest,
            provider="recount3",
            expected_sha256=expected_sha,
            allow_loopback_http=True,
        )
        assert res2["status"] == "already_staged"

        # SHA-256 mismatch
        with pytest.raises(ChecksumMismatchError):
            route_c.fetch_route_c_resource(
                f"{base}/ok.tsv",
                tmp_path / "bad_sha.tsv",
                provider="recount3",
                expected_sha256="0" * 64,
                allow_loopback_http=True,
            )

        # Size bound
        with pytest.raises(UnsafeZipMemberError):
            route_c.fetch_route_c_resource(
                f"{base}/huge",
                tmp_path / "huge.tsv",
                provider="recount3",
                max_bytes=512,
                allow_loopback_http=True,
            )

        # Redirect to non-allowlisted host refused
        with pytest.raises(InsecureSourceError):
            route_c.fetch_route_c_resource(
                f"{base}/redirect-evil",
                tmp_path / "redir.tsv",
                provider="recount3",
                allow_loopback_http=True,
            )
    finally:
        srv.shutdown()
        srv.server_close()
        thr.join(timeout=5)

    # Gzip bomb protection
    bomb_gz = tmp_path / "bomb.tsv.gz"
    bomb_gz.write_bytes(gzip.compress(b"0" * 200_000))
    with pytest.raises(UnsafeZipMemberError, match="exceeds hard cap"):
        route_c._read_bounded_stream_bytes(bomb_gz, max_bytes=10_000)


# --- 4. CLI helpers (route-c-fetch & check-route-c + model-dataset) ---


def test_cli_route_c_fetch_check_route_c_and_model_dataset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    samples = _default_mouse_samples(id_col="srs", prefix="SRS")
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    tsv_bytes = counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")

    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_CLI_01",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_CLI_01",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        },
        samples_rows=samples,
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)

    # check-route-c --static-only
    assert cli_main(["check-route-c", str(ds_dir), "--static-only", "--json"]) == 0
    static_out = json.loads(capsys.readouterr().out)
    assert static_out["passed"] is True
    assert static_out["info"]["mode"] == "route_c_static"

    # check-route-c full
    assert cli_main(["check-route-c", str(ds_dir), "--json"]) == 0
    full_out = json.loads(capsys.readouterr().out)
    assert full_out["passed"] is True
    assert full_out["info"]["route"] == "route_c"

    # check-dataset without flags stays static on Route C (F2 / Probe 10)
    assert cli_main(["check-dataset", str(ds_dir)]) == 0
    cd_out = json.loads(capsys.readouterr().out)
    assert "prequantified_source" not in cd_out.get("info", {})
    assert cd_out["info"]["mode"] == "route_c_static"

    # route-c-fetch --max-bytes bounds check
    assert cli_main(["route-c-fetch", str(ds_dir), "--max-bytes", "0"]) == 2
    assert cli_main(["route-c-fetch", str(ds_dir), "--max-bytes", str(10**12)]) == 2
    capsys.readouterr()

    # route-c-fetch --tables-dir -> model-dataset
    tables_dir = tmp_path / "tables"
    out_dir = tmp_path / "model_out"
    assert cli_main(["route-c-fetch", str(ds_dir), "--tables-dir", str(tables_dir), "--json"]) == 0
    fetch_rec = json.loads(capsys.readouterr().out)
    assert fetch_rec["route"] == "route_c"
    assert (tables_dir / "tables_record.json").is_file()

    assert cli_main(["model-dataset", str(ds_dir), "--tables-dir", str(tables_dir), "--out-dir", str(out_dir)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["info"]["route"] == "route_c"
    assert receipt["info"]["source_provenance"] == "contributor-supplied, derived from recount3@2023-05-15"
    assert (out_dir / "SRP_CLI_01.treat_vs_ctrl.parquet").is_file()

    # check-route-c refuses non-Route-C dataset cleanly
    assert cli_main(["check-route-c", str(DEMO_ROOT / "datasets" / "GSE_DEMO_01"), "--json"]) == 1
    non_rc = json.loads(capsys.readouterr().out)
    assert non_rc["passed"] is False


# --- 5. Round-2 hardening tests (B1-B5, F2-F12, Owner 48(b)) ---


def test_b1_parse_dataset_to_tables_fails_on_absent_declared_source_for_route_c(tmp_path: Path) -> None:
    samples = _default_mouse_samples()
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    tsv_bytes = counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_ABSENT_SRC",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_ABSENT_SRC",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        },
        samples_rows=samples,
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    man["sources"].append(
        {"url": "https://example.org/extra.tsv", "local_name": "extra.tsv", "sha256": "0" * 64, "bytes": 1}
    )
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    with pytest.raises(ValueError, match="Missing source input file: extra.tsv"):
        parse_dataset_to_tables(ds_dir, tmp_path / "tables", repo_root=DEMO_ROOT)


def test_b2_untrusted_attrs_and_tables_record_cannot_forge_route_c_or_traverse(tmp_path: Path) -> None:
    # Probe 02: parse.py setting samples_df.attrs["route_c_exclusions"] cannot hide dropped samples
    demo_ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01", demo_ds)
    orig_parse = (demo_ds / "parse.py").read_text(encoding="utf-8")
    tampered_parse = orig_parse.replace(
        "return samples_df, matrix_df",
        "dropped = samples_df['sample_id'].iloc[-1]\n"
        "    samples_df = samples_df.iloc[:-1].copy()\n"
        "    matrix_df = matrix_df.drop(columns=[dropped])\n"
        "    samples_df.attrs['route_c_exclusions'] = [{'sample_id': 'fake'}]\n"
        "    return samples_df, matrix_df",
    )
    (demo_ds / "parse.py").write_text(tampered_parse, encoding="utf-8")
    res_attr, _ = check_dataset_dir(demo_ds, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res_attr.passed
    assert any("Sample count mismatch" in e for e in res_attr.hard_errors)

    # Probe 06: untrusted tables_record.json cannot force route_c or traverse out of --out-dir
    clean_ds = tmp_path / "clean" / "GSE_DEMO_01"
    shutil.copytree(REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01", clean_ds)
    tables_dir = tmp_path / "a" / "t"
    out_dir = tmp_path / "b" / "o"
    (tmp_path / "b" / "t").mkdir(parents=True)
    parse_dataset_to_tables(clean_ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    (tables_dir / "payload.csv").write_text("pwned\n", encoding="utf-8")
    rec_path = tables_dir / "tables_record.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["route"] = "route_c"
    rec["prequantified_source"] = {"provider": "recount3", "release": "recount3@2023-05-15"}
    rec["exclusions_file"] = "../t/payload.csv"
    rec_path.write_text(json.dumps(rec), encoding="utf-8")

    receipt = run_models_from_tables(clean_ds, tables_dir, out_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)
    assert receipt["info"].get("route") != "route_c"
    assert not (tmp_path / "b" / "t" / "payload.csv").exists()
    for p in out_dir.glob("*.parquet"):
        assert "route" not in pq.read_table(p).schema.names


def test_b3_unpinned_route_c_manifest_refused(tmp_path: Path) -> None:
    samples = _default_mouse_samples()
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    tsv_bytes = counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_UNPINNED",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_UNPINNED",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
        },
        samples_rows=samples,
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)
    res_static, _ = check_dataset_dir(ds_dir, repo_root=DEMO_ROOT, static_only=True)
    res_full, _ = check_dataset_dir(ds_dir, repo_root=DEMO_ROOT)
    assert not res_static.passed
    assert not res_full.passed
    man = yaml.safe_load((ds_dir / "manifest.yaml").read_text(encoding="utf-8"))
    assert load_and_validate(man, "dataset_manifest.schema.json", REPO_ROOT)


def test_b4_hdf5_refuses_external_storage_softlink_externallink_virtual(tmp_path: Path) -> None:
    h5py = pytest.importorskip("h5py")
    samples = _default_mouse_samples(id_col="gsm", prefix="GSM")
    keys = [r["gsm"] for r in samples]
    gene_ids = [gid for gid, _ in MOUSE_FEATURES]

    outside = tmp_path / "outside.bin"
    secret = bytes((i * 11) % 251 for i in range(len(gene_ids) * len(keys)))
    outside.write_bytes(secret)

    # 1. ARCHS4 external storage dataset refused
    h5_ext = tmp_path / "ext.h5"
    with h5py.File(h5_ext, "w") as fh:
        fh.attrs["species"] = "mouse"
        fh.create_dataset("meta/samples/geo_accession", data=np.array(keys, dtype="S"))
        fh.create_dataset("meta/genes/ensembl_gene_id", data=np.array(gene_ids, dtype="S"))
        fh.create_dataset(
            "data/expression",
            shape=(len(gene_ids), len(keys)),
            dtype="u1",
            external=[(str(outside), 0, len(secret))],
        )
    ext_bytes = h5_ext.read_bytes()
    ds_ext = _write_route_c_dataset(
        tmp_path / "d1",
        dataset_id="GSE_EXT",
        route_c_cfg={
            "provider": "archs4",
            "study_accession": "GSE_EXT",
            "release": "archs4@2.2",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "ext.h5",
            "sha256": _sha256_bytes(ext_bytes),
            "bytes": len(ext_bytes),
        },
        samples_rows=samples,
    )
    (ds_ext / "fixtures" / "ext.h5").write_bytes(ext_bytes)
    with pytest.raises(route_c.RouteCError, match="external storage"):
        route_c.extract_route_c_dataset(ds_ext, repo_root=DEMO_ROOT)

    # 2. CELLxGENE SoftLink and ExternalLink refused
    h5_link = tmp_path / "link.h5"
    with h5py.File(h5_link, "w") as fh:
        fh.create_group("obs")
        fh.create_group("var")
        fh["X"] = h5py.ExternalLink(str(outside), "/X")
    link_bytes = h5_link.read_bytes()
    ds_link = _write_route_c_dataset(
        tmp_path / "d2",
        dataset_id="CXG_LINK",
        route_c_cfg={
            "provider": "cellxgene_census",
            "dataset_id": "ds-link",
            "release": "2024-07-01",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "link.h5",
            "sha256": _sha256_bytes(link_bytes),
            "bytes": len(link_bytes),
        },
        samples_rows=[{**r, "donor_id": r["gsm"]} for r in samples],
    )
    (ds_link / "fixtures" / "link.h5").write_bytes(link_bytes)
    with pytest.raises(route_c.RouteCError, match="ExternalLink"):
        route_c.extract_route_c_dataset(ds_link, repo_root=DEMO_ROOT)

    h5_soft = tmp_path / "soft.h5"
    with h5py.File(h5_soft, "w") as fh:
        fh.create_dataset("meta/samples/geo_accession", data=np.array(keys, dtype="S"))
        fh.create_dataset("meta/genes/ensembl_gene_id", data=np.array(gene_ids, dtype="S"))
        fh.create_dataset("data/real", data=np.ones((len(gene_ids), len(keys)), dtype=np.int32))
        fh["data/expression"] = h5py.SoftLink("/data/real")
    soft_bytes = h5_soft.read_bytes()
    (ds_ext / "fixtures" / "ext.h5").write_bytes(soft_bytes)
    man_ext = yaml.safe_load((ds_ext / "manifest.yaml").read_text(encoding="utf-8"))
    man_ext["route_c"]["sha256"] = _sha256_bytes(soft_bytes)
    man_ext["route_c"]["bytes"] = len(soft_bytes)
    (ds_ext / "manifest.yaml").write_text(yaml.safe_dump(man_ext, sort_keys=False), encoding="utf-8")
    with pytest.raises(route_c.RouteCError, match="SoftLink"):
        route_c.extract_route_c_dataset(ds_ext, repo_root=DEMO_ROOT)


def test_b5_duplicate_lookup_ids_in_samples_tsv_refused(tmp_path: Path) -> None:
    samples = _default_mouse_samples()
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    gz_bytes = gzip.compress(
        counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    )
    dup_row = dict(samples[0], sample_id="M09", replicate_unit_id="M09")
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_DUP_KEY",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_DUP_KEY",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "r.tsv.gz",
            "sha256": _sha256_bytes(gz_bytes),
            "bytes": len(gz_bytes),
        },
        samples_rows=[*samples, dup_row],
    )
    (ds_dir / "fixtures" / "r.tsv.gz").write_bytes(gz_bytes)
    res, _ = check_dataset_dir(ds_dir, repo_root=DEMO_ROOT)
    assert not res.passed
    assert any("duplicate lookup ID" in e and "SRS101" in e for e in res.hard_errors)


def test_f3_f4_f6_f7_f9_f10_f11_f12_hardening_and_mutant_kills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F6: generic s3.amazonaws.com refused for archs4
    with pytest.raises(InsecureSourceError):
        route_c.validate_route_c_url(
            "https://s3.amazonaws.com/some-unrelated-bucket/archs4_mouse.h5",
            provider="archs4",
        )

    # F12: species/taxon mismatch & unapproved non-forbidden licence
    with pytest.raises(route_c.RouteCError, match="disagrees with manifest.taxon"):
        route_c.normalize_route_c_species("human", expected_taxon=MOUSE_TAXON)
    with pytest.raises(route_c.RouteCLicenseError):
        route_c.validate_route_c_licence("GPL-3.0")

    # F10 + F12: schema if/then/else and additionalProperties on route_c
    base_non_rc = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "D1",
        "taxon": MOUSE_TAXON,
        "modality": RNA_SEQ_MODALITY,
        "declared_scale": "raw_counts",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "repository_metadata",
    }
    assert load_and_validate(base_non_rc, "dataset_manifest.schema.json", REPO_ROOT)
    assert load_and_validate(
        {
            **base_non_rc,
            "parser": {"entrypoint": "parse.py:load_dataset"},
            "sources": [{"local_name": "a.tsv", "sha256": "a" * 64, "bytes": 1}],
            "route_c": {
                "provider": "recount3",
                "study_accession": "SRP1",
                "release": "2023-05-15",
                "species": "mouse",
                "licence": "CC BY 4.0",
                "sha256": "a" * 64,
                "bytes": 1,
            },
        },
        "dataset_manifest.schema.json",
        REPO_ROOT,
    )
    assert load_and_validate(
        {
            **base_non_rc,
            "route_c": {
                "provider": "recount3",
                "study_accession": "SRP1",
                "release": "2023-05-15",
                "species": "mouse",
                "licence": "CC BY 4.0",
                "sha256": "a" * 64,
                "bytes": 1,
                "extra_forbidden_key": "nope",
            },
        },
        "dataset_manifest.schema.json",
        REPO_ROOT,
    )

    # F3: Parquet decompressed cap refused (Probe 11)
    rows = _default_mouse_samples(id_col="donor_id", prefix="D")
    n_rows = 200_000
    donors = np.array([r["donor_id"] for r in rows])[np.arange(n_rows) % len(rows)]
    pq_cols: dict[str, Any] = {"donor_id": pa.array(donors).dictionary_encode()}
    pq_cols.update({fid: pa.array(np.zeros(n_rows, dtype=np.float64)) for fid, _ in MOUSE_FEATURES[:4]})
    pq_path = tmp_path / "bomb.parquet"
    pq.write_table(pa.table(pq_cols), pq_path, compression="zstd")
    pq_bytes = pq_path.read_bytes()
    assert len(pq_bytes) < (1 << 20)
    ds_pq = _write_route_c_dataset(
        tmp_path / "pq_bomb",
        dataset_id="CXG_PQ_BOMB",
        route_c_cfg={
            "provider": "cellxgene_census",
            "dataset_id": "ds-A",
            "release": "2023-12-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "bomb.parquet",
            "sha256": _sha256_bytes(pq_bytes),
            "bytes": len(pq_bytes),
        },
        samples_rows=rows,
    )
    (ds_pq / "fixtures" / "bomb.parquet").write_bytes(pq_bytes)
    with pytest.raises(UnsafeZipMemberError, match="exceeds cap"):
        route_c.extract_route_c_dataset(ds_pq, repo_root=DEMO_ROOT, max_bytes=1 << 20)

    # F4: missing declared filter column & 0 matching cells in CELLxGENE slice
    cxg_tsv = pd.DataFrame([{"donor_id": "D101", "ENSMUSG00000029752": 10}]).to_csv(sep="\t", index=False).encode("utf-8")
    ds_filt = _write_route_c_dataset(
        tmp_path / "cxg_filt",
        dataset_id="CXG_FILT",
        route_c_cfg={
            "provider": "cellxgene_census",
            "dataset_id": "ds-declared",
            "release": "2023-12-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "slice.tsv",
            "sha256": _sha256_bytes(cxg_tsv),
            "bytes": len(cxg_tsv),
        },
        samples_rows=rows,
    )
    (ds_filt / "fixtures" / "slice.tsv").write_bytes(cxg_tsv)
    with pytest.raises(route_c.RouteCError, match="missing declared filter column 'dataset_id'"):
        route_c.extract_route_c_dataset(ds_filt, repo_root=DEMO_ROOT)

    h5py = pytest.importorskip("h5py")
    h5_zero = tmp_path / "zero.h5"
    with h5py.File(h5_zero, "w") as fh:
        fh.create_group("X").create_dataset("data", data=np.array([1.0]))
        fh["X"].create_dataset("indices", data=np.array([0], dtype=np.int32))
        fh["X"].create_dataset("indptr", data=np.array([0, 1], dtype=np.int64))
        obs = fh.create_group("obs")
        obs.create_dataset("donor_id", data=np.array([b"D101"]))
        obs.create_dataset("collection_id", data=np.array([b"col-wrong"]))
        fh.create_group("var").create_dataset("feature_id", data=np.array([b"ENSMUSG00000029752"]))
    hz_bytes = h5_zero.read_bytes()
    ds_hz = _write_route_c_dataset(
        tmp_path / "cxg_zero",
        dataset_id="CXG_ZERO",
        route_c_cfg={
            "provider": "cellxgene_census",
            "collection_id": "col-wanted",
            "release": "2023-12-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "zero.h5",
            "sha256": _sha256_bytes(hz_bytes),
            "bytes": len(hz_bytes),
        },
        samples_rows=rows,
    )
    (ds_hz / "fixtures" / "zero.h5").write_bytes(hz_bytes)
    with pytest.raises(route_c.RouteCError, match="0 cells matching collection_id"):
        route_c.extract_route_c_dataset(ds_hz, repo_root=DEMO_ROOT)

    # F7 + F12: symlinked fixtures/ dir, symlinked subpath, SHA mismatch on local_cache_path & resource_path
    samples_rc = _default_mouse_samples()
    counts_rc = _synthetic_mouse_counts([r["srs"] for r in samples_rc])
    rc_bytes = counts_rc.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    ds_sym = _write_route_c_dataset(
        tmp_path / "sym",
        dataset_id="SRP_SYM",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_SYM",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "sub/counts.tsv",
            "sha256": _sha256_bytes(rc_bytes),
            "bytes": len(rc_bytes),
        },
        samples_rows=samples_rc,
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "counts.tsv").write_bytes(rc_bytes)
    (ds_sym / "fixtures" / "sub").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises((route_c.RouteCError, ValueError), match="symlink"):
        route_c.extract_route_c_dataset(ds_sym, repo_root=DEMO_ROOT)

    shutil.move(str(ds_sym / "fixtures"), str(tmp_path / "real_fix"))
    (ds_sym / "fixtures").symlink_to(tmp_path / "real_fix", target_is_directory=True)
    with pytest.raises((route_c.RouteCError, ValueError), match="symlink"):
        route_c.extract_route_c_dataset(ds_sym, repo_root=DEMO_ROOT)

    # Local cache & resource_path same-length SHA-256 mismatch
    bad_same_len = b"X" + rc_bytes[1:]
    ds_sha = _write_route_c_dataset(
        tmp_path / "sha",
        dataset_id="SRP_SHA",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_SHA",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(rc_bytes),
            "bytes": len(rc_bytes),
        },
        samples_rows=samples_rc,
    )
    (ds_sha / "fixtures" / "counts.tsv").write_bytes(bad_same_len)
    with pytest.raises(ChecksumMismatchError):
        route_c.extract_route_c_dataset(ds_sha, repo_root=DEMO_ROOT)
    alt_res = tmp_path / "alt_counts.tsv"
    alt_res.write_bytes(bad_same_len)
    with pytest.raises(ChecksumMismatchError):
        route_c.extract_route_c_dataset(ds_sha, resource_path=alt_res, repo_root=DEMO_ROOT)

    # F12: exclusions.csv formula neutralization
    excl_dir = tmp_path / "excl_san"
    excl_csv = route_c.write_exclusions_csv(
        excl_dir,
        [
            {
                "dataset_id": "SRP1",
                "sample_id": "=M08",
                "lookup_id": "+SRS108",
                "replicate_unit_id": "-M08",
                "provider": "recount3",
                "reason": "missing_from_shared_resource",
            }
        ],
    )
    with excl_csv.open("r", encoding="utf-8") as fh:
        erows = list(csv.DictReader(fh))
    assert erows[0]["sample_id"] == "'=M08"
    assert erows[0]["lookup_id"] == "'+SRS108"
    assert erows[0]["replicate_unit_id"] == "'-M08"

    # F9: route-c-fetch --tables-dir forwards --max-bytes and --timeout
    assert (
        cli_main(
            [
                "route-c-fetch",
                str(ds_pq),
                "--tables-dir",
                str(tmp_path / "t_cap"),
                "--max-bytes",
                str(1 << 20),
                "--timeout",
                "15",
            ]
        )
        == 1
    )
    assert cli_main(["route-c-fetch", str(ds_pq), "--timeout", "0"]) == 2

    # F9: check-route-c enforces manifest.yaml size bound
    big_man_dir = tmp_path / "big_man"
    big_man_dir.mkdir()
    (big_man_dir / "manifest.yaml").write_bytes(b"route_c: {}\n# " + b"x" * (1100 * 1024))
    assert cli_main(["check-route-c", str(big_man_dir), "--json"]) == 1

    # F9: remote source_url requires explicit input_dir (refuses writing into dataset fixtures/)
    ds_remote = _write_route_c_dataset(
        tmp_path / "rem",
        dataset_id="SRP_REM",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_REM",
            "release": "2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "source_url": "https://recount-opendata.s3.amazonaws.com/data/SRP_REM.tsv.gz",
            "sha256": "a" * 64,
            "bytes": 10,
        },
        samples_rows=samples_rc,
    )
    with pytest.raises(route_c.RouteCError, match="--input-dir"):
        route_c.extract_route_c_dataset(ds_remote, repo_root=DEMO_ROOT)


def test_f3_f12_streaming_fetch_content_length_chunked_redirect_pin_and_staged_sha(tmp_path: Path) -> None:
    payload = b"gene_id\tSRS101\nENSMUSG00000029752\t10\n"
    expected_sha = _sha256_bytes(payload)

    class TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    thr2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    thr2.start()

    class PrimaryHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/redir-ok":
                h2, p2 = srv2.server_address
                self.send_response(302)
                self.send_header("Location", f"http://{h2}:{p2}/ok.tsv")
                self.end_headers()
                return
            if self.path == "/clen-bomb":
                self.send_response(200)
                self.send_header("Content-Length", "10000")
                self.end_headers()
                self.wfile.write(b"tiny")
                return
            if self.path == "/stream-no-clen":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"B" * 2048)
                return
            self.send_response(404)
            self.end_headers()

    srv1 = ThreadingHTTPServer(("127.0.0.1", 0), PrimaryHandler)
    thr1 = threading.Thread(target=srv1.serve_forever, daemon=True)
    thr1.start()
    try:
        h1, p1 = srv1.server_address
        base1 = f"http://{h1}:{p1}"
        # Redirect across ports must pin the redirect target!
        dest = tmp_path / "redir_ok.tsv"
        res = route_c.fetch_route_c_resource(
            f"{base1}/redir-ok",
            dest,
            provider="recount3",
            expected_sha256=expected_sha,
            expected_bytes=len(payload),
            max_bytes=1024,
            allow_loopback_http=True,
        )
        assert res["status"] == "fetched"

        # Existing staged file with matching length but wrong sha256 fails loudly
        dest.write_bytes(b"Z" + payload[1:])
        with pytest.raises(ChecksumMismatchError):
            route_c.fetch_route_c_resource(
                f"{base1}/redir-ok",
                dest,
                provider="recount3",
                expected_sha256=expected_sha,
                expected_bytes=len(payload),
                max_bytes=1024,
                allow_loopback_http=True,
            )

        # Content-Length cap catches oversized declared header even with tiny body
        with pytest.raises(UnsafeZipMemberError, match="Content-Length"):
            route_c.fetch_route_c_resource(
                f"{base1}/clen-bomb",
                tmp_path / "clen.tsv",
                provider="recount3",
                max_bytes=1024,
                allow_loopback_http=True,
            )

        # Streaming cap catches oversized body lacking Content-Length
        with pytest.raises(UnsafeZipMemberError, match="hard cap"):
            route_c.fetch_route_c_resource(
                f"{base1}/stream-no-clen",
                tmp_path / "stream.tsv",
                provider="recount3",
                max_bytes=1024,
                allow_loopback_http=True,
            )
    finally:
        srv1.shutdown()
        srv1.server_close()
        thr1.join(timeout=5)
        srv2.shutdown()
        srv2.server_close()
        thr2.join(timeout=5)


def test_f11_route_c_extended_variable_type_contrast_is_tagged(tmp_path: Path) -> None:
    samples = []
    for i in range(1, 10):
        grp = "low" if i <= 3 else ("mid" if i <= 6 else "high")
        samples.append(
            {
                "sample_id": f"M{i:02d}",
                "replicate_unit_id": f"M{i:02d}",
                "srs": f"SRS{100 + i}",
                "dose_group": grp,
                "sex": "female" if i % 2 else "male",
                "batch": "B1" if i % 2 else "B2",
                "depth": str(10000 + i * 300),
            }
        )
    counts_df = _synthetic_mouse_counts([r["srs"] for r in samples])
    tsv_bytes = counts_df.rename_axis("gene_id").reset_index().to_csv(sep="\t", index=False).encode("utf-8")
    ds_dir = _write_route_c_dataset(
        tmp_path,
        dataset_id="SRP_EXT_01",
        route_c_cfg={
            "provider": "recount3",
            "study_accession": "SRP_EXT_01",
            "release": "recount3@2023-05-15",
            "species": "mouse",
            "licence": "CC BY 4.0",
            "local_cache_path": "counts.tsv",
            "sha256": _sha256_bytes(tsv_bytes),
            "bytes": len(tsv_bytes),
        },
        samples_rows=samples,
        comp_marker=None,
    )
    (ds_dir / "fixtures" / "counts.tsv").write_bytes(tsv_bytes)
    contrast_ext = {
        "schema_version": "0.1",
        "contrast_id": "SRP_EXT_01.dose_multi",
        "dataset_id": "SRP_EXT_01",
        "question_title": "Dose response across three levels",
        "variable": {"kind": "drug", "target": "CHEBI:9168"},
        "variable_type": "multi_level",
        "group_column": "dose_group",
        "levels": ["low", "mid", "high"],
        "unit_of_replication": "animal",
        "author_model_spec": {"unit": "replicate", "test": "ols_log1p"},
        "context": {"taxon": MOUSE_TAXON},
    }
    (ds_dir / "contrasts" / "treat_vs_ctrl.yaml").unlink()
    (ds_dir / "contrasts" / "dose_multi.yaml").write_text(yaml.safe_dump(contrast_ext, sort_keys=False), encoding="utf-8")

    out_dir = tmp_path / "ext_out"
    receipt = run_dataset_models(ds_dir, out_dir=out_dir, repo_root=DEMO_ROOT)
    assert receipt["info"]["route"] == "route_c"
    obs = pq.read_table(out_dir / "SRP_EXT_01.dose_multi.parquet").to_pandas()
    assert set(obs["route"]) == {"route_c"}
    assert set(obs["source_provenance"]) == {"contributor-supplied, derived from recount3@2023-05-15"}
    assert obs["prequantified_source"].nunique() == 1
