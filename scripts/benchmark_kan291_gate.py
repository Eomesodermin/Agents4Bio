#!/usr/bin/env python3
"""Benchmark incremental paper-gate dry-run scaling from 100 to 10,000 synthetic papers (KAN-291).

Generates N valid synthetic format-0.4 papers in a local git repository under a temporary directory,
builds the pre-computed CorpusIndex for `main`, and times `_stage_and_check_entry` on 1 incoming PR
paper (with `a4b check-paper` and `check_path_leaks.py` subprocesses mocked) to prove dry-run cost
stays flat (<= 2x) from 100 to 10,000 papers.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import benchmark_scale as scale  # noqa: E402
import ci_paper_gate as gate  # noqa: E402
from a4b.gate_index import CorpusIndex  # noqa: E402
from a4b.registry import Registry  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _build_synthetic_repo(work_dir: Path, n_papers: int, pool: dict[str, Any]) -> tuple[Path, dict[str, bytes], Any]:
    repo = work_dir / f"repo_{n_papers}"
    repo.mkdir(parents=True, exist_ok=True)
    for rel in ("imports", "schema"):
        shutil.copytree(REPO_ROOT / rel, repo / rel)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "scripts" / "check_path_leaks.py", repo / "scripts" / "check_path_leaks.py")
    shutil.copy2(REPO_ROOT / "LICENSE-DATA.md", repo / "LICENSE-DATA.md")
    (repo / "registry").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "registry" / "seed_terms.yaml", repo / "registry" / "seed_terms.yaml")

    texts_dir = work_dir / f"texts_{n_papers}"
    scale.generate_synthetic_papers(repo / "papers", texts_dir, n_papers, pool, seed=291)

    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Benchmark")
    _git(repo, "config", "user.email", "benchmark")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"Seed {n_papers} synthetic papers")

    # Generate 1 incoming PR paper (not committed to main) sharing genes/diseases with main links.
    pr_tmp = work_dir / f"pr_tmp_{n_papers}"
    scale.generate_synthetic_papers(pr_tmp / "papers", pr_tmp / "texts", 1, pool, seed=991)
    src_pr_dir = next((pr_tmp / "papers").glob("*/*"))
    pr_pmcid = "PMC9999999"
    pr_shard = pr_pmcid[:7]
    pr_folder = f"papers/{pr_shard}/{pr_pmcid}"

    paper_doc = yaml.safe_load((src_pr_dir / "paper.yaml").read_text(encoding="utf-8"))
    paper_doc["paper_id"] = pr_pmcid
    paper_doc["pmcid"] = pr_pmcid
    paper_doc["pmid"] = "49999999"
    paper_doc["doi"] = "10.5555/a4b.bench.pr9999999"
    exp_doc = yaml.safe_load((src_pr_dir / "experiments.yaml").read_text(encoding="utf-8"))
    exp_doc["paper_id"] = pr_pmcid
    for exp in exp_doc["experiments"]:
        exp["experiment_id"] = exp["experiment_id"].replace(src_pr_dir.name, pr_pmcid)
    claims_doc = yaml.safe_load((src_pr_dir / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["paper_id"] = pr_pmcid
    for cl in claims_doc["claims"]:
        cl["backed_by"] = [b.replace(src_pr_dir.name, pr_pmcid) for b in cl["backed_by"]]
    # Flip first shared claim direction to exercise cross-paper link merging & disagreement handling.
    claims_doc["claims"][0]["direction"] = "decrease"

    raw_blobs = {
        "paper.yaml": yaml.safe_dump(paper_doc, sort_keys=False).encode("utf-8"),
        "experiments.yaml": yaml.safe_dump(exp_doc, sort_keys=False).encode("utf-8"),
        "claims.yaml": yaml.safe_dump(claims_doc, sort_keys=False).encode("utf-8"),
    }
    cls = gate.FileClassification(
        kind="new",
        pmcid=pr_pmcid,
        shard=pr_shard,
        folder=pr_folder,
        files_by_name={name: {"filename": f"{pr_folder}/{name}", "status": "added"} for name in raw_blobs},
    )
    return repo, raw_blobs, cls


def benchmark_size(
    n_papers: int,
    *,
    repeats: int,
    reg: Registry,
    pool: dict[str, Any],
    base_dir: Path,
) -> dict[str, Any]:
    work_dir = base_dir / f"run_{n_papers}"
    work_dir.mkdir(parents=True, exist_ok=True)
    repo, raw_blobs, cls = _build_synthetic_repo(work_dir, n_papers, pool)

    # Pre-compute CorpusIndex once (mirrors restored main cache in CI).
    t_idx0 = time.perf_counter()
    idx = CorpusIndex.open_or_build(repo, reg)
    idx.close()
    index_build_s = time.perf_counter() - t_idx0
    idx_path = repo / "registry" / "build" / "gate_corpus_index.sqlite"
    index_bytes = idx_path.stat().st_size if idx_path.is_file() else 0

    orig_subproc_run = gate.subprocess.run
    orig_reg_load = Registry.load

    def stub_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "git":
            return orig_subproc_run(cmd, **kwargs)
        joined = " ".join(str(x) for x in cmd)
        if "check-paper" in joined:
            payload = {
                "result": "passed",
                "text_source": "fetched",
                "identity": "checked against the article's own identifiers",
                "licence": "checked against Europe PMC",
                "errors": [],
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "check_path_leaks.py" in joined:
            payload = {"scanned_count": len(raw_blobs), "skipped_count": 0, "hits": []}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        return orig_subproc_run(cmd, **kwargs)

    gate.subprocess.run = stub_subprocess_run
    Registry.load = classmethod(lambda cls_, *a, **kw: reg)
    try:
        timings: list[float] = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
            dt = time.perf_counter() - t0
            if out is None or errs:
                raise RuntimeError(f"_stage_and_check_entry failed at N={n_papers}: {errs}")
            timings.append(dt)
    finally:
        gate.subprocess.run = orig_subproc_run
        Registry.load = orig_reg_load
        shutil.rmtree(work_dir, ignore_errors=True)

    return {
        "n_papers": n_papers,
        "index_build_s": round(index_build_s, 4),
        "index_size_bytes": index_bytes,
        "repeats": repeats,
        "timings_s": [round(t, 4) for t in timings],
        "median_s": round(statistics.median(timings), 4),
        "min_s": round(min(timings), 4),
        "max_s": round(max(timings), 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark KAN-291 incremental paper-gate dry run.")
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 10000])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--max-ratio", type=float, default=2.0)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    os.environ.setdefault("SOURCE_DATE_EPOCH", "1765065600")
    os.environ.setdefault("GITHUB_SHA", "0" * 40)

    pool = scale._load_term_pool(REPO_ROOT)
    reg = Registry.load(REPO_ROOT)
    results: list[dict[str, Any]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="kan291_bench_") as tmp:
            base_dir = Path(tmp)
            for n in args.sizes:
                res = benchmark_size(n, repeats=args.repeats, reg=reg, pool=pool, base_dir=base_dir)
                results.append(res)
                print(
                    f"N={res['n_papers']:>5d} | median={res['median_s']:.4f}s "
                    f"(min={res['min_s']:.4f}s, max={res['max_s']:.4f}s) | "
                    f"index_build={res['index_build_s']:.2f}s ({res['index_size_bytes'] / (1024*1024):.2f} MiB)",
                    flush=True,
                )
    finally:
        reg.close()

    ratio = results[-1]["median_s"] / results[0]["median_s"] if results and results[0]["median_s"] > 0 else 0.0
    summary = {"results": results, "ratio_last_to_first": round(ratio, 4), "max_ratio": args.max_ratio}
    print(f"Ratio ({results[-1]['n_papers']} / {results[0]['n_papers']}): {ratio:.3f}x (limit <= {args.max_ratio:.2f}x)")
    if args.json_out is not None:
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if ratio > args.max_ratio:
        print(f"FAIL: scaling ratio {ratio:.3f}x exceeds {args.max_ratio:.2f}x", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
