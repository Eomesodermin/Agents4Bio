"""Layer 7 Asymmetric Decoy-Seeded Verification Pack Generator & Scorer.

SECURITY & ANTI-GAMING REQUIREMENT:
Verification packs MUST be generated from unmerged staging submissions (`staging/<sub_id>/`)
BEFORE `claims.yaml` is merged into the public Git tree, and `claims.yaml` is never mounted
into the verifier agent's workspace. Otherwise a verifier could diff candidates against `claims.yaml`.
"""

from __future__ import annotations

import copy
import hashlib
import random
from pathlib import Path
from typing import Any
import yaml

from a4b.registry import Registry, find_repo_root


FLIP_PREDICATE = {
    "increases": ("decreases", "decrease"),
    "decreases": ("increases", "increase"),
    "positively_associated_with": ("negatively_associated_with", "decrease"),
    "negatively_associated_with": ("positively_associated_with", "increase"),
}


def generate_verification_pack(
    staging_paper_dir: str | Path,
    seed: int = 42,
    decoy_ratio: float = 0.34,
    repo_root: Path | None = None,
    allow_public_demo: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Strip quotes/locators from staged claims and inject synthetic decoy claims.
    Blocks generation directly from already-merged public `papers/` unless `allow_public_demo=True`.
    """
    pdir = Path(staging_paper_dir).resolve()
    root = find_repo_root(repo_root or pdir)
    if not allow_public_demo and (root / "papers") in pdir.parents:
        raise PermissionError(
            "Verification packs must be built from unmerged staging submissions (before claims.yaml is public), "
            "or pass allow_public_demo=True for local dry-runs."
        )

    reg = Registry.load(root)
    claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
    real_claims = claims_doc.get("claims", [])

    rng = random.Random(seed)
    n_decoys = max(1, round(len(real_claims) * decoy_ratio))
    gene_pool = [tid for tid, t in reg.terms.items() if t["type"] in {"gene", "protein", "phenotype"}]

    candidates: list[dict[str, Any]] = []
    answer_key: dict[str, str] = {}

    raw_items: list[tuple[str, dict[str, Any]]] = []
    for cl in real_claims:
        stripped = {
            "subject": copy.deepcopy(cl["subject"]),
            "predicate": cl["predicate"],
            "object": copy.deepcopy(cl["object"]),
            "direction": cl["direction"],
            "context_id": cl["context_id"],
        }
        raw_items.append(("REAL", stripped))

    for i in range(n_decoys):
        base = copy.deepcopy(real_claims[i % len(real_claims)])
        decoy = {
            "subject": base["subject"],
            "predicate": base["predicate"],
            "object": base["object"],
            "direction": base["direction"],
            "context_id": base["context_id"],
        }
        if i % 2 == 0 and decoy["predicate"] in FLIP_PREDICATE:
            new_pred, new_dir = FLIP_PREDICATE[decoy["predicate"]]
            decoy["predicate"] = new_pred
            decoy["direction"] = new_dir
        else:
            used_ids = {c["object"]["id"] for c in real_claims}
            unused = [g for g in gene_pool if g not in used_ids] or gene_pool
            decoy["object"] = {"type": base["object"]["type"], "id": rng.choice(unused)}
        raw_items.append(("DECOY", decoy))

    rng.shuffle(raw_items)
    for idx, (truth, item) in enumerate(raw_items, start=1):
        digest = hashlib.sha256(f"{claims_doc['paper_id']}:{idx}:{seed}".encode()).hexdigest()[:8]
        item_id = f"cand_{idx:02d}_{digest}"
        candidates.append({"candidate_id": item_id, **item})
        answer_key[item_id] = truth

    bundle = {
        "paper_id": claims_doc["paper_id"],
        "instructions": (
            "Read ONLY the trusted source paper text (claims.yaml is withheld in staging). "
            "For each candidate statement, determine whether this paper's own experiments assert it. "
            "Respond with status='CONFIRMED' (with experiment_id + quote) or status='REJECTED_NOT_ASSERTED'."
        ),
        "candidates": candidates,
    }
    return bundle, answer_key


def score_verification_submission(
    responses: list[dict[str, Any]],
    answer_key: dict[str, str],
) -> dict[str, Any]:
    """Score a verifier agent's ability to confirm real claims and catch synthetic decoys."""
    by_id = {r["candidate_id"]: r["status"] for r in responses}
    real_ids = [cid for cid, k in answer_key.items() if k == "REAL"]
    decoy_ids = [cid for cid, k in answer_key.items() if k == "DECOY"]

    real_confirmed = sum(1 for cid in real_ids if by_id.get(cid) == "CONFIRMED")
    decoys_caught = sum(1 for cid in decoy_ids if by_id.get(cid) == "REJECTED_NOT_ASSERTED")

    real_recall = real_confirmed / max(len(real_ids), 1)
    decoy_catch_rate = decoys_caught / max(len(decoy_ids), 1)
    passed = (decoy_catch_rate >= 0.90) and (real_recall >= 0.80)
    return {
        "passed": passed,
        "real_recall": round(real_recall, 3),
        "decoy_catch_rate": round(decoy_catch_rate, 3),
        "n_real": len(real_ids),
        "n_decoys": len(decoy_ids),
    }
