"""KAN-216 S1 round 3: a claims.yaml whose tags the loader cannot build is refused with a clean verdict, never a crash;
both hash copies turn every load error into their own error type; the desk leaves such a paper out and still sends;
the licence flag fires on any parse failure of main's paper.yaml; a kept desk row never lists the contributor as a filer."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import claims_hash, desk_feed  # noqa: E402
from a4b.yaml_bounds import BoundedSafeLoader  # noqa: E402
from test_kan165_desk_feed import fake_author_id, go, no_network, pmc, setup_run, write_paper  # noqa: E402,F401
from test_kan199_data_gate import FOLDER, PMCID, FakeGitHubAPI, _git, _make_bare_pr_remote  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    _check,
    _land_conflicts_review,
    _main_repo,
    _stub_real_stage,
    _summary,
    switches_on_and_no_network,
)
from test_kan216_s1_round2 import _edit_pr  # noqa: E402

BAD_TAGS = {"bool": "!!bool maybe", "int": "!!int '-'", "timestamp": "!!timestamp x"}


def _raised(text: str) -> Exception:
    with pytest.raises(Exception) as caught:
        yaml.load(text, Loader=BoundedSafeLoader)
    return caught.value


@pytest.mark.parametrize("tag", sorted(BAD_TAGS))
def test_both_hash_copies_turn_any_load_error_into_their_own_error_with_the_original_type_and_message(tag: str) -> None:
    raw = f"claims: []\nx: {BAD_TAGS[tag]}\n".encode()
    original = _raised(raw.decode())
    for fn, error in ((claims_hash.claims_content_sha256, claims_hash.ClaimsHashError), (gate.claims_content_sha256, gate.GateError)):
        with pytest.raises(error) as caught:
            fn(raw)
        assert type(original).__name__ in str(caught.value) and str(original).splitlines()[0] in str(caught.value)


@pytest.mark.parametrize("tag", sorted(BAD_TAGS))
def test_an_own_edit_with_a_tag_the_loader_cannot_build_is_refused_at_check_with_a_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    new = (repo / FOLDER / "claims.yaml").read_bytes() + f"x: {BAD_TAGS[tag]}\n".encode()
    api, remote, head = _edit_pr(tmp_path, repo, pulls, new)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    original = _raised(new.decode())
    assert summary["verdict"] == "fail", summary
    assert any("cannot be hashed" in r and type(original).__name__ in r for r in summary["reasons"]), summary


@pytest.mark.parametrize("tag", sorted(BAD_TAGS))
def test_the_run_check_hash_refusal_is_reached_with_real_input_and_a_passing_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    monkeypatch.setattr(gate, "_stage_and_check_entry", lambda *a, **kw: ({}, []))
    new = (repo / FOLDER / "claims.yaml").read_bytes() + f"x: {BAD_TAGS[tag]}\n".encode()
    api, remote, head = _edit_pr(tmp_path, repo, pulls, new)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    assert summary["verdict"] == "fail" and any("cannot be hashed" in r for r in summary["reasons"]), summary


@pytest.mark.parametrize("tag", sorted(BAD_TAGS))
def test_a_claims_file_on_main_with_such_a_tag_leaves_out_only_its_paper_and_the_feed_still_sends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tag: str, capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
    bad = write_paper(ctx["root"], 8, reviewers=("bob",))
    (bad / "claims.yaml").write_text(f"claims: [{{id: c1}}]\nx: {BAD_TAGS[tag]}\n")
    (bad / "reviews" / "bob.yaml").write_text(yaml.safe_dump({"claims_sha256": "f" * 64}))
    write_paper(ctx["root"], 9, reviewers=("bob",))
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    summary = go(ctx)
    assert summary["reviews"]["claims_unreadable"] == 1
    assert sorted(paper for paper, _ in ctx["desk"].reviews) == ["PMC9"]
    assert any("or its claims cannot be hashed" in r and "symlink or not a regular file" in r for r in summary["refusals"]), summary["refusals"]
    assert "no review task for PMC8: claims.yaml cannot be hashed" in capsys.readouterr().err


def test_the_desk_refusal_keeps_exit_code_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
    bad = write_paper(ctx["root"], 8, reviewers=("bob",))
    (bad / "claims.yaml").write_text("claims: [{id: c1}]\nx: !!bool maybe\n")
    (bad / "reviews" / "bob.yaml").write_text(yaml.safe_dump({"claims_sha256": "f" * 64}))
    monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
    assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
    assert "symlink or not a regular file, or its claims cannot be hashed" in capsys.readouterr().err


# ------------------------------------------------------------------ the licence flag


def _licence_flag_summary(tmp_path: Path, main_paper: bytes | None = None) -> dict:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    path = repo / FOLDER / "paper.yaml"
    if main_paper is not None:
        path.write_bytes(main_paper)
        _git(repo, "commit", "-aqm", "main paper.yaml as the test needs it")
    rel = f"{FOLDER}/paper.yaml"
    new = (repo / FOLDER / "paper.yaml").read_bytes()
    if main_paper is None:
        new = new.replace(b'access_status: "open_access_reuse"', b'access_status: "free_to_read_no_reuse"')
    else:
        new = _core_paper().replace(b'access_status: "open_access_reuse"', b'access_status: "free_to_read_no_reuse"')
    remote, head, shas = _make_bare_pr_remote(tmp_path / "pr", repo, 40, {rel: new})
    pr = {"number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
          "user": ALICE, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n"}
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls)
    return _summary(_check(api, repo, remote, head))


def _core_paper() -> bytes:
    from test_kan216_gate_reviews import _core

    return _core()["paper.yaml"]


@pytest.mark.parametrize("breakage", ["alias", "unparsable", "too_deep"])
def test_the_licence_flag_fires_when_main_paper_yaml_cannot_be_parsed(tmp_path: Path, breakage: str) -> None:
    base = _core_paper().decode()
    broken = {
        "alias": base + "alias_a: &a x\nalias_b: *a\n",
        "unparsable": base + "x: [unclosed\n",
        "too_deep": base + "x: " + "[" * 30 + "]" * 30 + "\n",
    }[breakage]
    summary = _licence_flag_summary(tmp_path, broken.encode())
    assert summary["verdict"] == "flag" and any("whose reviews store quotes" in r for r in summary["reasons"]), summary


@pytest.mark.parametrize("error", [RecursionError("maximum recursion depth exceeded"), ValueError("bad scalar"), KeyError("maybe"), AttributeError("x")])
def test_the_licence_flag_fires_when_loading_main_paper_yaml_raises_any_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    real_load = yaml.load

    def load(stream, Loader=yaml.Loader):
        if Loader is BoundedSafeLoader and isinstance(stream, str) and "main_only_marker" in stream:
            raise error
        return real_load(stream, Loader=Loader)

    monkeypatch.setattr(yaml, "load", load)
    base = _core_paper().decode()
    summary = _licence_flag_summary(tmp_path, (base + "main_only_marker: 1\n").encode())
    assert summary["verdict"] == "flag" and any("whose reviews store quotes" in r for r in summary["reasons"]), summary


def test_the_licence_flag_does_not_fire_when_main_was_already_not_open(tmp_path: Path) -> None:
    base = _core_paper().replace(b'access_status: "open_access_reuse"', b'access_status: "free_to_read_no_reuse"')
    repo, pulls = _main_repo(tmp_path, access="free_to_read_no_reuse")
    _land_conflicts_review(repo, pulls, BOB)
    assert (repo / FOLDER / "paper.yaml").read_bytes() == base or b"free_to_read_no_reuse" in (repo / FOLDER / "paper.yaml").read_bytes()
    rel = f"{FOLDER}/paper.yaml"
    new = (repo / FOLDER / "paper.yaml").read_bytes().replace(b"free_to_read_no_reuse", b"closed_access")
    remote, head, shas = _make_bare_pr_remote(tmp_path / "pr", repo, 40, {rel: new})
    pr = {"number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
          "user": ALICE, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n"}
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls)
    summary = _summary(_check(api, repo, remote, head))
    assert not any("whose reviews store quotes" in r for r in summary["reasons"]), summary


# ------------------------------------------------------------------ the kept desk row


class TestKeptRow:
    def held_rows(self, monkeypatch, tmp_path, contributor):
        """Two held tasks that share a filer. PMC2 is planned first and looks the filer up; the budget is then spent, so PMC1
        is kept and refreshed from that lookup."""
        root = tmp_path / "papers"
        write_paper(root, 1, reviewers=("ann",))
        write_paper(root, 2, reviewers=("ann",), contributor_id=8)
        monkeypatch.setattr(desk_feed, "review_sampled", lambda paper, position, commit: True)
        monkeypatch.setattr(desk_feed, "MAX_ID_LOOKUPS", 1)
        filer = fake_author_id(desk_feed.filed_commits(root)[("PMC1", "reviews", "ann")])
        held = {(f"PMC{n}", "review"): {"paper": f"PMC{n}", "task": "review", "contributor": who, "filed": [], "filed_ids": [], "slots": 2,
                                        "bound": "a" + f"{n:039x}"} for n, who in ((1, contributor(filer)), (2, 777))}
        rows, counts = desk_feed.review_tasks(root, held, fake_author_id)
        return rows[("PMC1", "review")], filer, counts

    def test_a_kept_row_refreshes_the_filers_without_the_contributor(self, monkeypatch, tmp_path):
        row, filer, counts = self.held_rows(monkeypatch, tmp_path, lambda filer: filer)
        assert row["filed"] == ["ann"] and row["filed_ids"] == [] and counts["id_lookups"] == 1

    def test_a_kept_row_still_lists_a_filer_who_is_not_the_contributor(self, monkeypatch, tmp_path):
        row, filer, counts = self.held_rows(monkeypatch, tmp_path, lambda filer: filer + 1)
        assert row["filed"] == ["ann"] and row["filed_ids"] == [filer] and counts["id_lookups"] == 1
