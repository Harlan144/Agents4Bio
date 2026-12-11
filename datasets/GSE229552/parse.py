"""Adapter for GSE229552: bulk RNA-seq of cultured V-SVZ neural stem cells, Tsc2 wild type against Tsc2 mutant.

Feature mapping summary against registry_version 2026.12.ensembl-verified-v0.2:
- Total data rows in WTWT_vs_FLFL.genes.deseq.counts (A2:G24973): 24,972
- Kept: 24,788 (99.26%): 24,477 uniquely mapped (98.02%) and 311 retained as UNRESOLVED:<symbol> (1.25%).
- Dropped: 184 (0.74%): 26 gene_cell_not_text (Excel date conversions), 158 shared_feature_id
  (79 pairs resolving to the same registry feature ID).
- Full named list of all 184 dropped rows with reasons and 6-sample mean counts:
  docs/trial_tuberous_sclerosis/gse229552_dropped_features.tsv
"""

import pandas as pd

from a4b import sdk

TAXON = "NCBITaxon:10090"

# Table column -> (header cell text, GEO sample, genotype). Matched to GEO by the sample description
# (e.g. "12580WTWTNSC_S14"); genotype from the GEO characteristic and the WTWT/FLFL tag in the header.
# The deposit's mutant columns run 2, 1, 3. Column C reads "22582..." where GEO's description reads
# "225582..."; it is the only remaining wild-type column.
COLUMNS = {
    "B": ("12580WTWTNSCtrimmed", "GSM7165393", "Tsc2_wt_wt"),
    "C": ("22582WTWTNSCtrimmed", "GSM7165394", "Tsc2_wt_wt"),
    "D": ("42585WTWTNSCtrimmed", "GSM7165395", "Tsc2_wt_wt"),
    "E": ("2TSC2FLFLNSCtrimmed", "GSM7165397", "Tsc2_mut_mut"),
    "F": ("1TSC2FLFLNSCtrimmed", "GSM7165396", "Tsc2_mut_mut"),
    "G": ("3TSC2FLFLNSCtrimmed", "GSM7165398", "Tsc2_mut_mut"),
}

# Rows dropped against registry_version 2026.12.ensembl-verified-v0.2: 184 of 24,972 data rows
# (0.74%; 24,788 kept = 99.26%, comprising 24,477 mapped + 311 UNRESOLVED:<symbol>). Full named
# list of dropped rows with reasons in docs/trial_tuberous_sclerosis/gse229552_dropped_features.tsv.
# A different count means the workbook or the registry changed, and the documented exclusions no
# longer hold.
EXPECTED_DROPS = {"gene_cell_not_text": 26, "unmapped_symbol": 0, "shared_feature_id": 158}
EXPECTED_UNRESOLVED = 311

# Y-linked sex markers (Ddx3y, Eif2s3y, Kdm5d, Uty) used to infer sample sex from expression.
# Thresholds were chosen after inspecting values; Xist is not consulted here (one wild-type
# sample, GSM7165393, also has high Xist = 1106.7).
Y_SEX_MARKERS = (
    "ENSMUSG00000069045",
    "ENSMUSG00000069049",
    "ENSMUSG00000056673",
    "ENSMUSG00000068457",
)
Y_MALE_MIN = 200.0
Y_FEMALE_MAX = 100.0


def _infer_sex(matrix_df, sample_ids):
    missing = [gid for gid in Y_SEX_MARKERS if gid not in matrix_df.index]
    if missing:
        raise ValueError(f"Missing Y-linked sex markers required for sex inference: {missing}")
    labels = []
    for sid in sample_ids:
        vals = matrix_df.loc[list(Y_SEX_MARKERS), sid]
        if (vals >= Y_MALE_MIN).all():
            labels.append("male")
        elif (vals <= Y_FEMALE_MAX).all():
            labels.append("female")
        else:
            labels.append("ambiguous")
    return labels


def load_dataset(input_dir):
    # header=False keeps Excel row numbers as the index and returns the header row as stored, so the
    # column-to-sample assignment can be checked cell by cell (A1 is blank).
    block = sdk.read_excel(
        input_dir, "GSE229552_NSC_bulk_transcriptome.xlsx", "WTWT_vs_FLFL.genes.deseq.counts", "A1:G24973", header=False
    )

    header = block.loc[1]
    if header["A"] is not None:
        raise ValueError(f"Expected a blank A1, found {header['A']!r}")
    for col, (text, _, _) in COLUMNS.items():
        if header[col] != text:
            raise ValueError(f"Header cell {col}1 is {header[col]!r}, expected {text!r}")

    body = block.loc[2:]
    values = {}
    for col, (_, gsm, _) in COLUMNS.items():
        numbers, failures = sdk.coerce_numeric(body[col])
        if len(failures) or numbers.isna().any():
            raise ValueError(f"Column {col}: {len(failures)} non-numeric and {int(numbers.isna().sum())} empty cells")
        values[gsm] = numbers

    # Gene cells that Excel stored as dates (e.g. Sept/March genes) cannot be traced back to one symbol.
    is_text = body["A"].map(lambda v: isinstance(v, str))
    symbols = body.loc[is_text, "A"].str.strip()

    mapping, _ = sdk.map_features(symbols, taxon=TAXON)
    feature_ids = symbols.map(mapping)
    if feature_ids.isna().any():
        raise ValueError(f"{int(feature_ids.isna().sum())} text gene cells have empty feature IDs")
    # Rows whose symbols resolve to the same registry gene; which row is that gene cannot be told here.
    shared = feature_ids.duplicated(keep=False)
    kept = feature_ids[~shared]
    n_unresolved = int(kept.str.startswith("UNRESOLVED:").sum())

    drops = {
        "gene_cell_not_text": int((~is_text).sum()),
        "unmapped_symbol": 0,
        "shared_feature_id": int(shared.sum()),
    }
    if drops != EXPECTED_DROPS:
        raise ValueError(f"Dropped rows {drops} differ from the documented {EXPECTED_DROPS}")
    if n_unresolved != EXPECTED_UNRESOLVED:
        raise ValueError(f"Unresolved rows {n_unresolved} differ from the documented {EXPECTED_UNRESOLVED}")

    matrix_df = pd.DataFrame(values).loc[kept.index]
    matrix_df.index = list(kept)

    sample_ids = [gsm for _, gsm, _ in COLUMNS.values()]
    samples_df = pd.DataFrame(
        {
            "sample_id": sample_ids,
            "replicate_unit_id": sample_ids,
            "genotype": [genotype for _, _, genotype in COLUMNS.values()],
            "sex": _infer_sex(matrix_df, sample_ids),
            "table_header": [text for text, _, _ in COLUMNS.values()],
        }
    )
    return samples_df, matrix_df
