"""Pure, sandbox-safe adapter for GSE_DEMO_01 using a4b.sdk."""

from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "sample_sheet.tsv")
    counts_raw = sdk.read_tsv(input_dir, "raw_counts.tsv")

    raw_ids = counts_raw["gene_symbol"].where(counts_raw["gene_symbol"].notna(), "").astype(str).str.strip()
    mapping, _ = sdk.map_features(raw_ids, taxon="NCBITaxon:10090")
    counts_raw = counts_raw.copy()
    counts_raw["feature_id"] = raw_ids.map(mapping)
    matrix_df = counts_raw.drop(columns=["gene_symbol"]).set_index("feature_id")

    return samples_df, matrix_df
