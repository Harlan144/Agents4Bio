"""Adapter for GSE229549: 8-mouse (4 Tsc2 WT, 4 Tsc2 mutant) V-SVZ 10x snRNA-seq pseudobulked per animal.

Library-to-animal mapping source:
- NCBI GEO GSE229549 sample records (GSM7165379-GSM7165386) and supplementary filenames
  `<GSM>_<mouse_id>_<WTWT|FLFL>_{matrix.mtx,features.tsv,barcodes.tsv}.gz`
  (WTWT = Tsc2wt/wt mice 2488, 2491, 2492, 2493; FLFL = Nestin-CreERT2 tamoxifen-recombined
  Tsc2mut/mut mice 2476, 2478, 2484, 2486).
- PMC10724693 (PMID:38107199, Figure 4A-D and STAR Methods): P90 V-SVZ dissected from 4 Tsc2wt/wt
  and 4 Tsc2mut/mut biological replicate mice (1 10x library per mouse).

Feature mapping summary against registry_version 2026.12.ensembl-verified-v0.2:
- Total Gene Expression features per library: 32,285 (0 dropped at reader level across all 8 libraries).
- Kept: 32,285 (100%): 31,722 uniquely mapped (98.26%) and 563 retained as UNRESOLVED:<ensembl_id> (1.74%).
- Dropped: 0 (unmapped_ensembl_id: 0, shared_feature_id: 0).
"""

import pandas as pd

from a4b import sdk

TAXON = "NCBITaxon:10090"
EXPECTED_FEATURES_TOTAL = 32285
EXPECTED_CELLS_TOTAL = 60000
EXPECTED_DROPS = {"unmapped_ensembl_id": 0, "shared_feature_id": 0}
EXPECTED_UNRESOLVED = 563


def load_dataset(input_dir):
    samples_df = pd.DataFrame(
        [
            {"sample_id": "GSM7165379", "replicate_unit_id": "mouse_2488", "genotype": "Tsc2_wt_wt"},
            {"sample_id": "GSM7165380", "replicate_unit_id": "mouse_2491", "genotype": "Tsc2_wt_wt"},
            {"sample_id": "GSM7165381", "replicate_unit_id": "mouse_2492", "genotype": "Tsc2_wt_wt"},
            {"sample_id": "GSM7165382", "replicate_unit_id": "mouse_2493", "genotype": "Tsc2_wt_wt"},
            {"sample_id": "GSM7165383", "replicate_unit_id": "mouse_2476", "genotype": "Tsc2_mut_mut"},
            {"sample_id": "GSM7165384", "replicate_unit_id": "mouse_2478", "genotype": "Tsc2_mut_mut"},
            {"sample_id": "GSM7165385", "replicate_unit_id": "mouse_2484", "genotype": "Tsc2_mut_mut"},
            {"sample_id": "GSM7165386", "replicate_unit_id": "mouse_2486", "genotype": "Tsc2_mut_mut"},
        ]
    )

    raw_reads = {
        "GSM7165379": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165379_2488_WTWT_matrix.mtx.gz",
            "GSM7165379_2488_WTWT_features.tsv.gz",
            "GSM7165379_2488_WTWT_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165380": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165380_2491_WTWT_matrix.mtx.gz",
            "GSM7165380_2491_WTWT_features.tsv.gz",
            "GSM7165380_2491_WTWT_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165381": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165381_2492_WTWT_matrix.mtx.gz",
            "GSM7165381_2492_WTWT_features.tsv.gz",
            "GSM7165381_2492_WTWT_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165382": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165382_2493_WTWT_matrix.mtx.gz",
            "GSM7165382_2493_WTWT_features.tsv.gz",
            "GSM7165382_2493_WTWT_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165383": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165383_2476_FLFL_matrix.mtx.gz",
            "GSM7165383_2476_FLFL_features.tsv.gz",
            "GSM7165383_2476_FLFL_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165384": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165384_2478_FLFL_matrix.mtx.gz",
            "GSM7165384_2478_FLFL_features.tsv.gz",
            "GSM7165384_2478_FLFL_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165385": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165385_2484_FLFL_matrix.mtx.gz",
            "GSM7165385_2484_FLFL_features.tsv.gz",
            "GSM7165385_2484_FLFL_barcodes.tsv.gz",
            return_report=True,
        ),
        "GSM7165386": sdk.read_10x_mtx_pseudobulk(
            input_dir,
            "GSM7165386_2486_FLFL_matrix.mtx.gz",
            "GSM7165386_2486_FLFL_features.tsv.gz",
            "GSM7165386_2486_FLFL_barcodes.tsv.gz",
            return_report=True,
        ),
    }

    cols = {}
    ref_index = None
    for sid, (series, report) in raw_reads.items():
        if report["n_features_total"] != EXPECTED_FEATURES_TOTAL or report["n_features_dropped"] != 0:
            raise ValueError(
                f"{sid}: unexpected feature counts total={report['n_features_total']}, dropped={report['n_features_dropped']}"
            )
        if report["n_cells_total"] != EXPECTED_CELLS_TOTAL or report["n_cells_dropped"] != 0:
            raise ValueError(
                f"{sid}: unexpected cell counts total={report['n_cells_total']}, dropped={report['n_cells_dropped']}"
            )
        if ref_index is None:
            ref_index = series.index
        elif not series.index.equals(ref_index):
            raise ValueError(f"{sid}: feature index differs from first library")
        cols[sid] = series

    pb = pd.DataFrame(cols, index=ref_index)
    if pb.isna().any().any():
        raise ValueError("Pseudobulk count table contains unexpected missing values")

    mapping, _ = sdk.map_features(ref_index, taxon=TAXON)
    feature_ids = pd.Series(ref_index, index=ref_index).map(mapping)
    if feature_ids.isna().any():
        raise ValueError(f"{int(feature_ids.isna().sum())} feature IDs failed mapping")
    shared = feature_ids.duplicated(keep=False)
    kept = feature_ids[~shared]
    n_unresolved = int(kept.str.startswith("UNRESOLVED:").sum())

    drops = {
        "unmapped_ensembl_id": 0,
        "shared_feature_id": int(shared.sum()),
    }
    if drops != EXPECTED_DROPS:
        raise ValueError(f"Dropped features {drops} differ from documented {EXPECTED_DROPS}")
    if n_unresolved != EXPECTED_UNRESOLVED:
        raise ValueError(f"Unresolved features {n_unresolved} differ from documented {EXPECTED_UNRESOLVED}")

    matrix_df = pb.loc[kept.index].copy()
    matrix_df.index = pd.Index(list(kept), name="feature_id")
    return samples_df, matrix_df
