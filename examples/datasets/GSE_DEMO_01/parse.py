"""Pure, sandbox-safe adapter for GSE_DEMO_01 using a4b.sdk."""

from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "sample_sheet.tsv")
    counts_raw = sdk.read_tsv(input_dir, "raw_counts.tsv")

    mapping, _ = sdk.map_features(counts_raw["gene_symbol"], taxon="NCBITaxon:10090")
    counts_raw = counts_raw[counts_raw["gene_symbol"].isin(mapping)].copy()
    counts_raw["feature_id"] = counts_raw["gene_symbol"].map(mapping)
    matrix_df = counts_raw.drop(columns=["gene_symbol"]).set_index("feature_id")

    return samples_df, matrix_df
