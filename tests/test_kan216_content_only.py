"""KAN-216: only a real content change to claims.yaml counts. Claim order is not content, and a review made before a
comment-only edit stays valid."""

from __future__ import annotations

import hashlib
import random
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import claims_hash, desk_feed, reviews  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, _git  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    DAVE,
    _check,
    _main_repo,
    _merge,
    _merge_review_to_main,
    _open_review_pr,
    _review_bytes,
    _summary,
    switches_on_and_no_network,
)
from test_kan216_s1_content_freshness import (  # noqa: E402
    NAMES,
    _comment,
    _dump,
    _edit_main,
    _list_reordered,
    _value_changed,
)


def _both(raw: bytes) -> str:
    """The content hash, equal in both copies."""
    a, b = gate.claims_content_sha256(raw), claims_hash.claims_content_sha256(raw)
    assert a == b
    return a


def _shuffled(raw: bytes, seed: int) -> bytes:
    doc = yaml.safe_load(raw)
    random.Random(seed).shuffle(doc["claims"])
    return _dump(doc, sort_keys=False)


# ------------------------------------------------------------------ F3: claim order is not content


def test_reordering_the_claims_keeps_the_hash_in_both_copies() -> None:
    raw = _main_claims()
    assert len(yaml.safe_load(raw)["claims"]) > 2
    base = _both(raw)
    for seed in range(20):
        assert _both(_shuffled(raw, seed)) == base
    assert _both(_list_reordered(raw)) == base


def test_the_order_of_a_nested_list_still_counts() -> None:
    a = b"claims:\n- claim_id: a\n  tags: [x, y]\n"
    b = b"claims:\n- claim_id: a\n  tags: [y, x]\n"
    assert _both(a) != _both(b)
    assert _both(b"claims:\n- claim_id: a\n- claim_id: b\nother: [1, 2]\n") != _both(b"claims:\n- claim_id: a\n- claim_id: b\nother: [2, 1]\n")


def test_a_real_change_to_a_claim_still_changes_the_hash() -> None:
    raw = _main_claims()
    assert _both(_value_changed(raw)) != _both(raw)


def _main_claims() -> bytes:
    from test_kan216_gate_reviews import _claims_bytes

    return _claims_bytes()


def test_the_cross_copy_agreement_holds_on_shuffled_claim_lists() -> None:
    raw = _main_claims()
    ids = [c["claim_id"] for c in yaml.safe_load(raw)["claims"]]
    for seed in range(30):
        doc = yaml.safe_load(raw)
        rng = random.Random(seed)
        rng.shuffle(doc["claims"])
        if seed % 3 == 0:
            doc["claims"].append({"claim_id": ids[0], "text": "a repeated id"})
        if seed % 5 == 0:
            doc["claims"].insert(rng.randrange(len(doc["claims"])), rng.choice([1, None, "x", [1], {"no": "id"}, True]))
        blob = _dump(doc, sort_keys=False)
        assert _both(blob) == _both(_shuffled(blob, seed + 100))


# ------------------------------------------------------------------ the edge cases, one rule in both copies
#
# The sort key is text: the canonical form of the claim_id, then of the whole entry. An entry that is not a mapping or has
# no claim_id sorts last. No shape raises, so none needs refusing, and every shape hashes the same under any order.

EDGES = {
    "claims missing": b"other: 1\n",
    "claims null": b"claims:\n",
    "claims a string": b"claims: hello\n",
    "claims a mapping": b"claims: {claim_id: a}\n",
    "claims empty": b"claims: []\n",
    "top level a list": b"- claim_id: a\n- claim_id: b\n",
    "top level a scalar": b"7\n",
    "entry a string": b"claims: [x, {claim_id: a}]\n",
    "entry an int": b"claims: [3, {claim_id: a}, null, true, [1, 2], 1.5]\n",
    "claim_id missing": b"claims: [{id: a}, {claim_id: b}, {id: c}]\n",
    "claim_id int": b"claims: [{claim_id: 1}, {claim_id: 'a'}, {claim_id: 2}]\n",
    "claim_id bool": b"claims: [{claim_id: true}, {claim_id: 'a'}, {claim_id: false}]\n",
    "claim_id null": b"claims: [{claim_id: null}, {claim_id: 'a'}, {claim_id: ~}]\n",
    "claim_id list": b"claims: [{claim_id: [1]}, {claim_id: 'a'}, {claim_id: [a, b]}]\n",
    "claim_id float and date": b"claims: [{claim_id: 1.5}, {claim_id: 2026-12-07}, {claim_id: 'a'}]\n",
    "claim_id duplicated": b"claims: [{claim_id: a, v: 1}, {claim_id: a, v: 2}, {claim_id: b}]\n",
    "claim_id duplicated identically": b"claims: [{claim_id: a}, {claim_id: a}]\n",
}


@pytest.mark.parametrize("name", sorted(EDGES))
def test_every_edge_shape_hashes_alike_in_both_copies_and_never_raises(name: str) -> None:
    raw = EDGES[name]
    assert _both(raw) == _both(raw)
    doc = yaml.safe_load(raw)
    if isinstance(doc, dict) and isinstance(doc.get("claims"), list):
        for seed in range(10):
            doc["claims"] = random.Random(seed).sample(doc["claims"], len(doc["claims"]))
            assert _both(_dump(doc, sort_keys=False)) == _both(raw)


@pytest.mark.parametrize("name", sorted(EDGES))
def test_no_edge_shape_is_refused_by_the_hash_check_because_none_raises(name: str) -> None:
    assert gate._claims_hash_problem(EDGES[name]) is None


def test_a_claims_list_that_is_not_ordered_still_differs_from_one_with_other_content() -> None:
    assert _both(EDGES["claim_id int"]) != _both(b"claims: [{claim_id: 1}, {claim_id: 'a'}, {claim_id: 3}]\n")
    assert _both(EDGES["claim_id duplicated"]) != _both(b"claims: [{claim_id: a, v: 1}, {claim_id: a, v: 3}, {claim_id: b}]\n")
    assert _both(b"claims: [{claim_id: 1}]\n") != _both(b"claims: [{claim_id: '1'}]\n")


def test_a_shape_that_still_raises_is_refused_at_add_and_edit_and_counted_by_the_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = b"claims: [{claim_id: a, magnitude: 0x" + b"f" * 5000 + b"}]\n"
    with pytest.raises(gate.GateError):
        gate.claims_content_sha256(bad)
    with pytest.raises(claims_hash.ClaimsHashError):
        claims_hash.claims_content_sha256(bad)
    assert "cannot be hashed" in (gate._claims_hash_problem(bad) or "")
    repo, pulls = _main_repo(tmp_path)
    monkeypatch.setattr(gate, "_stage_and_check_entry", lambda *a, **kw: ({}, []))
    from test_kan216_s1_round3 import _edit_pr

    new = (repo / FOLDER / "claims.yaml").read_bytes() + b"x: 0x" + b"f" * 5000 + b"\n"
    api, remote, head = _edit_pr(tmp_path, repo, pulls, new)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    assert summary["verdict"] == "fail" and any("cannot be hashed" in r for r in summary["reasons"]), summary


# ------------------------------------------------------------------ a reorder frees no slot and fails no review


def test_a_reorder_reopens_no_slot_and_a_review_made_before_it_is_accepted(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    inflight = _review_bytes(repo / FOLDER, CAROL)
    after = _edit_main(repo, _list_reordered)
    assert gate._fresh_review_count(repo / FOLDER) == 1
    assert len(desk_feed._fresh_names(repo / FOLDER, NAMES, after)) == 1
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, CAROL, raw=inflight)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    path = repo / FOLDER / "reviews" / "carol-reviewer.yaml"
    path.write_bytes(inflight)
    assert reviews.check_review(repo / FOLDER, path, contributor_id=ALICE["id"]) == []


def test_a_real_value_edit_makes_the_review_stale_and_reopens_the_slots(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    inflight = _review_bytes(repo / FOLDER, DAVE)
    after = _edit_main(repo, _value_changed)
    assert gate._fresh_review_count(repo / FOLDER) == 0
    assert desk_feed._fresh_names(repo / FOLDER, NAMES, after) == []
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE, raw=inflight)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail" and any("claims_content_sha256 does not match" in r for r in summary["reasons"]), summary
    with pytest.raises(gate.GateError):
        _merge(api, repo, remote, head)
    path = repo / FOLDER / "reviews" / "dave-reviewer.yaml"
    path.write_bytes(inflight)
    assert any("claims_content_sha256" in p for p in reviews.check_review(repo / FOLDER, path, contributor_id=ALICE["id"]))


# ------------------------------------------------------------------ F4: a comment-only edit does not fail a review in flight


def test_a_review_made_before_a_comment_edit_is_accepted_at_check_and_at_merge(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    before = (repo / FOLDER / "claims.yaml").read_bytes()
    inflight = _review_bytes(repo / FOLDER, BOB)
    after = _edit_main(repo, _comment)
    assert hashlib.sha256(after).hexdigest() != hashlib.sha256(before).hexdigest()
    assert yaml.safe_load(inflight)["claims_sha256"] == hashlib.sha256(before).hexdigest()
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=inflight)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    merged = _merge(api, repo, remote, head)
    assert merged["merged"] == "true", merged
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(inflight)
    assert reviews.check_review(repo / FOLDER, path, contributor_id=ALICE["id"]) == []


def test_the_merge_job_accepts_the_same_review_with_the_check_jobs_hint(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    inflight = _review_bytes(repo / FOLDER, BOB)
    after = _edit_main(repo, _comment)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=inflight)
    out = _check(api, repo, remote, head)
    assert out is not None and out["claims_hash"] == f"{hashlib.sha256(after).hexdigest()}:{_both(after)}"
    gate.set_checked_claims(out["claims_hash"])
    try:
        assert _merge(api, repo, remote, head)["merged"] == "true"
    finally:
        gate.set_checked_claims(None)


def test_a_malformed_claims_sha256_is_still_refused_when_the_content_hash_matches(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    for n, bad in enumerate(("not-hex", "A" * 64, "0" * 63), start=60):
        raw = _review_bytes(repo / FOLDER, BOB, claims_sha=bad)
        api, remote, head = _open_review_pr(tmp_path / str(n), repo, pulls, BOB, number=n, raw=raw)
        summary = _summary(_check(api, repo, remote, head, number=n))
        assert summary["verdict"] == "fail", (bad, summary)


def test_a_review_without_the_content_hash_is_still_refused_at_the_gate(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, BOB))
    del doc["claims_content_sha256"]
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=_dump(doc, sort_keys=False))
    assert _summary(_check(api, repo, remote, head))["verdict"] == "fail"


def test_a_hint_binds_only_to_the_bytes_it_was_computed_for(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    other = _comment(raw)
    forged = "f" * 64
    gate.set_checked_claims(f"{hashlib.sha256(raw).hexdigest()}:{forged}")
    try:
        assert gate._main_content_sha(raw) == forged
        assert gate._main_content_sha(other) == _both(other) != forged
    finally:
        gate.set_checked_claims(None)


def test_a_comment_edit_on_main_after_the_check_does_not_make_the_merge_use_the_old_hint(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    inflight = _review_bytes(repo / FOLDER, BOB)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=inflight)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge"
    _edit_main(repo, _value_changed)
    gate.set_checked_claims(out["claims_hash"])
    try:
        with pytest.raises(gate.GateError):
            _merge(api, repo, remote, head)
    finally:
        gate.set_checked_claims(None)


def test_a_malformed_claims_sha256_is_refused_at_merge_with_no_prior_check(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    for n, bad in enumerate(("not-hex", "A" * 64, "0" * 63, "0" * 65), start=70):
        raw = _review_bytes(repo / FOLDER, BOB, claims_sha=bad)
        api, remote, head = _open_review_pr(tmp_path / str(n), repo, pulls, BOB, number=n, raw=raw)
        with pytest.raises(gate.GateError, match="merge refused"):
            _merge(api, repo, remote, head, number=n)
