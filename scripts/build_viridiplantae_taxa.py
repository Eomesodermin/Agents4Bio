"""Deterministically build registry/viridiplantae_taxa.tsv.gz from cached NCBI taxdmp.zip.

Walks the parent graph in nodes.dmp (cycle-safe) to collect every active NCBI Taxonomy ID
whose lineage reaches NCBITaxon:33090 (Viridiplantae, inclusive), plus any retired IDs in
merged.dmp redirected into Viridiplantae, and writes sorted disjoint closed integer ranges.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import zipfile

import yaml

REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / "registry" / "viridiplantae_taxa.tsv.gz"
DEFAULT_MANIFEST = REPO / "registry" / "registry_v1_sources.yaml"
VIRIDIPLANTAE_TAXID = 33090


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _pinned_taxonomy_source(manifest_path: Path) -> tuple[str, str]:
    if manifest_path.is_symlink():
        raise RuntimeError(f"{manifest_path} is a symlink; refusing to read it")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"{manifest_path} is missing")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    sources = manifest.get("sources") if isinstance(manifest, dict) else None
    if not isinstance(sources, list):
        raise RuntimeError(f"{manifest_path.name} has no sources list")
    for src in sources:
        if isinstance(src, dict) and src.get("key") == "ncbi_taxonomy":
            filename = src.get("file")
            sha = src.get("sha256")
            if isinstance(filename, str) and filename and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha):
                return filename, sha
            break
    raise RuntimeError(f"{manifest_path.name} has no valid file/sha256 for source 'ncbi_taxonomy'")


def _find_default_taxdmp(repo_root: Path, filename: str) -> Path:
    candidates = (
        repo_root.parent / "registry_sources" / "raw" / filename,
        repo_root.parent.parent / "registry_sources" / "raw" / filename,
    )
    for cand in candidates:
        if cand.exists() or cand.is_symlink():
            return cand
    raise FileNotFoundError(
        f"Could not locate {filename} under ../registry_sources/raw/ or ../../registry_sources/raw/; pass --taxdmp"
    )


def _collapse_ranges(sorted_ids: list[int]) -> list[tuple[int, int]]:
    if not sorted_ids:
        return []
    ranges: list[tuple[int, int]] = []
    start = prev = sorted_ids[0]
    for tid in sorted_ids[1:]:
        if tid == prev + 1:
            prev = tid
        else:
            ranges.append((start, prev))
            start = prev = tid
    ranges.append((start, prev))
    return ranges


def build_viridiplantae_taxa(
    taxdmp_path: Path,
    out_path: Path,
    *,
    expected_taxdmp_sha256: str | None = None,
    root_taxid: int = VIRIDIPLANTAE_TAXID,
) -> dict[str, Any]:
    """Extract sorted disjoint closed integer ranges of Viridiplantae taxids and write deterministic .tsv.gz."""
    if taxdmp_path.is_symlink():
        raise RuntimeError(f"{taxdmp_path} is a symlink; refusing to read it")
    if not taxdmp_path.is_file():
        raise FileNotFoundError(f"{taxdmp_path} is missing")
    taxdmp_sha = sha256_file(taxdmp_path)
    if expected_taxdmp_sha256 is not None and taxdmp_sha != expected_taxdmp_sha256:
        raise RuntimeError(
            f"{taxdmp_path.name} has sha256 {taxdmp_sha}, expected {expected_taxdmp_sha256}"
        )

    parents: dict[int, int] = {}
    with zipfile.ZipFile(taxdmp_path) as zf:
        with io.TextIOWrapper(zf.open("nodes.dmp"), encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                cols = line.split("\t|\t", 3)
                if len(cols) < 2:
                    raise RuntimeError(f"nodes.dmp:{lineno} is malformed: {line!r}")
                parents[int(cols[0])] = int(cols[1])

        if root_taxid not in parents:
            raise RuntimeError(f"root taxid {root_taxid} is absent from nodes.dmp")

        memo: dict[int, bool] = {root_taxid: True}

        def _is_descendant(tid: int) -> bool:
            if tid in memo:
                return memo[tid]
            path: list[int] = []
            seen: set[int] = set()
            cur = tid
            result = False
            while True:
                if cur in memo:
                    result = memo[cur]
                    break
                if cur in seen or cur not in parents:
                    result = False
                    break
                seen.add(cur)
                path.append(cur)
                nxt = parents[cur]
                if nxt == cur:
                    result = False
                    break
                cur = nxt
            for node in path:
                memo[node] = result
            return result

        active_virid = {tid for tid in parents if _is_descendant(tid)}

        merged_virid: set[int] = set()
        if "merged.dmp" in zf.namelist():
            with io.TextIOWrapper(zf.open("merged.dmp"), encoding="utf-8") as f:
                for lineno, line in enumerate(f, start=1):
                    cols = line.split("\t|\t")
                    if len(cols) < 2:
                        raise RuntimeError(f"merged.dmp:{lineno} is malformed: {line!r}")
                    old_tid = int(cols[0].strip())
                    new_tid = int(cols[1].rstrip("\t|\r\n "))
                    if new_tid in active_virid:
                        if old_tid in parents and old_tid not in active_virid:
                            raise RuntimeError(
                                f"merged.dmp:{lineno} maps active non-Viridiplantae taxid {old_tid} to {new_tid}"
                            )
                        merged_virid.add(old_tid)

    all_ids = sorted(active_virid | merged_virid)
    ranges = _collapse_ranges(all_ids)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, suffix=".tmp")
    os.close(fd)
    try:
        with open(tmp_name, "wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0
        ) as gz:
            gz.write(b"start_id\tend_id\n")
            for start_id, end_id in ranges:
                gz.write(f"{start_id}\t{end_id}\n".encode("utf-8"))
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, out_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    return {
        "file": out_path.name,
        "sha256": sha256_file(out_path),
        "bytes": out_path.stat().st_size,
        "ranges": len(ranges),
        "taxa": len(all_ids),
        "active_taxa": len(active_virid),
        "merged_taxa": len(merged_virid - active_virid),
        "root_taxon": f"NCBITaxon:{root_taxid}",
        "source": "ncbi_taxonomy",
        "source_sha256": taxdmp_sha,
    }


def _update_manifest(manifest_path: Path, summary: dict[str, Any]) -> None:
    if manifest_path.is_symlink():
        raise RuntimeError(f"{manifest_path} is a symlink; refusing to modify it")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise RuntimeError(f"{manifest_path} did not parse as a YAML mapping")
    manifest["viridiplantae_taxa"] = {
        "file": summary["file"],
        "sha256": summary["sha256"],
        "bytes": summary["bytes"],
        "ranges": summary["ranges"],
        "taxa": summary["taxa"],
        "active_taxa": summary["active_taxa"],
        "merged_taxa": summary["merged_taxa"],
        "root_taxon": summary["root_taxon"],
        "builder": "scripts/build_viridiplantae_taxa.py",
        "source": summary["source"],
        "source_sha256": summary["source_sha256"],
    }
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Build registry/viridiplantae_taxa.tsv.gz from NCBI Taxonomy taxdmp.zip."
    )
    ap.add_argument(
        "--taxdmp",
        type=Path,
        default=None,
        help="Path to taxdmp_*.zip (default: cached registry_sources/raw/<pinned file>)",
    )
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output .tsv.gz path")
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST, help="Registry manifest YAML")
    ap.add_argument(
        "--skip-taxdmp-sha-check",
        action="store_true",
        help="Skip verifying taxdmp zip SHA-256 against manifest",
    )
    ap.add_argument(
        "--update-manifest",
        action="store_true",
        help="Write viridiplantae_taxa metadata into manifest",
    )
    args = ap.parse_args()

    expected_sha: str | None = None
    if args.taxdmp is not None:
        taxdmp_path = args.taxdmp
        if not args.skip_taxdmp_sha_check:
            _, expected_sha = _pinned_taxonomy_source(args.manifest)
    else:
        filename, pinned_sha = _pinned_taxonomy_source(args.manifest)
        taxdmp_path = _find_default_taxdmp(REPO, filename)
        if not args.skip_taxdmp_sha_check:
            expected_sha = pinned_sha

    summary = build_viridiplantae_taxa(taxdmp_path, args.out, expected_taxdmp_sha256=expected_sha)
    if args.update_manifest:
        _update_manifest(args.manifest, summary)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
