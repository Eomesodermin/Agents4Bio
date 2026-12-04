"""Build the paper catalogue for one disease from its imported Open Targets tables.

    python scripts/build_paper_catalogue.py --tables-dir <tables folder> --out-dir <new folder> \\
        [--add-ids ids.txt] [--statuses statuses.csv] [--cache-dir <earlier cache>] \\
        [--previous-dir <earlier catalogue folder>] [--refetch ID ...]

--tables-dir must hold assertions.parquet, evidence.parquet and build_summary.json. --out-dir receives papers.csv, one ranked
file per licence view, the paper-to-source links, exclusions.csv, preprint_pairs.csv, summary.md, summary.json and a
cache of the metadata responses (without abstracts or text); it refuses to overwrite existing outputs. --cache-dir
and --previous-dir are only read. --add-ids is a text file of PubMed, PMC or preprint IDs, one per line, for
papers on no imported edge. --statuses is a CSV with columns id, status, note.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from a4b._common import MissingDatasetsDependencyError
from a4b.catalogue import build_catalogue, read_id_list, read_statuses


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tables-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--add-ids")
    parser.add_argument("--statuses")
    parser.add_argument("--cache-dir")
    parser.add_argument("--previous-dir")
    parser.add_argument("--refetch", nargs="*", default=[])
    args = parser.parse_args()
    try:
        summary = build_catalogue(
            args.tables_dir, args.out_dir,
            added_ids=read_id_list(args.add_ids) if args.add_ids else None,
            statuses=read_statuses(args.statuses) if args.statuses else None,
            cache_dir=args.cache_dir, previous_dir=args.previous_dir, refetch=args.refetch,
        )
    except MissingDatasetsDependencyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"{summary['papers_in_catalogue']} papers, {summary['ids_unresolved']} unresolved; wrote {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
