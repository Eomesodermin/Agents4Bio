#!/usr/bin/env bash
# Outbound HPC Slurm worker for running AST-linted dataset adapters inside
# a network-isolated, rootless Apptainer container (--containall --network=none).
#
# IMPORTANT INSTITUTIONAL POLICY NOTE:
# Before running outside contributors' untrusted adapters on a shared university cluster
# (e.g., a Slurm HPC cluster), confirm policy with Research Computing — or run this
# Stage-2 container step on an isolated disposable cloud VM and sync only the verified
# Parquet vectors back to HPC storage. Never execute contributor code on an HPC login node.

#SBATCH --job-name=a4b-runner
#SBATCH --cpus-per-task=2
#SBATCH --mem=6G
#SBATCH --time=00:20:00
#SBATCH --output=slurm-%A_%a.out
#SBATCH --error=slurm-%A_%a.err

set -euo pipefail

DATASET_DIR="${1:?Usage: sbatch hpc/slurm_worker.sh datasets/<DATASET_ID> [RAW_CACHE_DIR] [OUT_VECTORS_DIR]}"
RAW_CACHE_DIR="${2:-/scratch/$USER/a4b/raw_cache}"
OUT_VECTORS_DIR="${3:-/scratch/$USER/a4b/vectors}"
SIF_IMAGE="${A4B_SIF:-/scratch/$USER/a4b/a4b_sandbox.sif}"

DATASET_ID="$(basename "$DATASET_DIR")"
WORK_TMP="$(mktemp -d "${TMPDIR:-/tmp}/a4b_${DATASET_ID}_XXXXXX")"
trap 'rm -rf "$WORK_TMP"' EXIT

mkdir -p "$OUT_VECTORS_DIR/$DATASET_ID"

echo "[1/3] Stage 1: Running static JSON Schema & Python AST check (zero untrusted execution)..."
# Note: DATASET_DIR and --input-dir ($RAW_CACHE_DIR/$DATASET_ID) must be real directories, not symlinks.
python3 -m a4b.cli check-dataset "$DATASET_DIR" --input-dir "$RAW_CACHE_DIR/$DATASET_ID" --static-only

echo "[2/3] Stage 2: Executing untrusted parser inside isolated Apptainer (-B src:dest:ro, --network=none)..."
apptainer run \
    --containall \
    --cleanenv \
    --net --network=none \
    --bind "$PWD/$DATASET_DIR:/dataset:ro" \
    --bind "$RAW_CACHE_DIR/$DATASET_ID:/raw_input:ro" \
    --bind "$WORK_TMP:/out" \
    "$SIF_IMAGE" \
    run-dataset /dataset --input-dir /raw_input --out-dir /out --inside-container

echo "[3/3] Copying verified float32 effect vectors & receipt..."
cp -f "$WORK_TMP/"*.parquet "$WORK_TMP/receipt.json" "$OUT_VECTORS_DIR/$DATASET_ID/"
echo "Done: $OUT_VECTORS_DIR/$DATASET_ID"
