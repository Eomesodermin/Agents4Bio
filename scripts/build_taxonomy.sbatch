#!/bin/bash
#SBATCH -J a4b_taxonomy
#SBATCH -p short
#SBATCH -c 1
#SBATCH -t 00:20:00
#SBATCH --mem=3G
#SBATCH -o logs/%x_%j.out
# Builds registry_v1_taxonomy.jsonl.gz alone from the pinned archive (fetched if absent) into a folder outside the
# repository, and fails unless it matches the sha256 in registry/registry_v1_sources.yaml. Then point
# A4B_TAXONOMY_DIR at that folder.
# Memory: the job peaked at 2.3 GB (time -v); 3G is 1.3 times that, rounded up.
# Usage, from the repo root, with A4B_PYTHON set to a Python that has the dependencies of this project:
#   sbatch scripts/build_taxonomy.sbatch /path/to/registry_sources /path/to/taxonomy_dir
set -euo pipefail
SOURCES_DIR="$1"
OUT_DIR="$2"
PY="${A4B_PYTHON:?set A4B_PYTHON to a Python that has the dependencies of this project}"
/usr/bin/time -v $PY scripts/build_registry_v1.py taxonomy --sources-dir "$SOURCES_DIR" --out-dir "$OUT_DIR"
