#!/usr/bin/env python3
"""Classify the files a pull request changes as content, tooling, empty or a failure.

Reads paths from stdin (newline separated, or NUL separated with --null). Exit 0 for
content, tooling and empty; exit 1 for a failure. With --github-output FILE the result
is appended in GitHub Actions output format.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TOOLING_NOTE = "tooling, needs owner review"


@dataclass
class Result:
    kind: str
    reasons: list[str] = field(default_factory=list)
    papers: list[str] = field(default_factory=list)
    datasets: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.kind == "fail"


def _parts(path: str) -> list[str]:
    if not path or path.startswith("/") or "\\" in path:
        raise ValueError(f"unusable path {path!r}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unusable path {path!r}")
    return parts


def classify(paths: list[str]) -> Result:
    if not paths:
        return Result("empty", ["no changed files"])
    papers: set[str] = set()
    datasets: set[str] = set()
    tooling: list[str] = []
    problems: list[str] = []
    for path in paths:
        try:
            parts = _parts(path)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if parts[0] == "papers" and len(parts) >= 4:
            if not all(NAME.match(p) for p in parts[1:3]):
                problems.append(f"{path}: shard or paper id has characters outside A-Za-z0-9._-")
            else:
                papers.add("/".join(parts[:3]))
        elif parts[0] == "datasets" and len(parts) >= 3:
            if not NAME.match(parts[1]):
                problems.append(f"{path}: dataset id has characters outside A-Za-z0-9._-")
            else:
                datasets.add("/".join(parts[:2]))
        else:
            tooling.append(path)
    if len(papers) > 1:
        problems.append("touches more than one paper folder: " + ", ".join(sorted(papers)))
    if (papers or datasets) and tooling:
        problems.append("mixes content with tooling paths: " + ", ".join(tooling))
    if problems:
        return Result("fail", problems, sorted(papers), sorted(datasets))
    if papers or datasets:
        return Result("content", [], sorted(papers), sorted(datasets))
    return Result("tooling", [TOOLING_NOTE])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--null", action="store_true", help="paths on stdin are NUL separated")
    ap.add_argument("--github-output", help="append kind, papers and datasets to this file")
    args = ap.parse_args(argv)
    raw = sys.stdin.read()
    paths = [p for p in raw.split("\0" if args.null else "\n") if p]
    res = classify(paths)
    print(f"path guard: {res.kind} ({len(paths)} changed files)")
    for reason in res.reasons:
        print(f"  {reason}")
    for p in res.papers + res.datasets:
        print(f"  content folder: {p}")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"kind={res.kind}\npapers={' '.join(res.papers)}\ndatasets={' '.join(res.datasets)}\n")
    return 1 if res.failed else 0


if __name__ == "__main__":
    sys.exit(main())
