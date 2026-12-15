"""Tests for flow-style provenance extraction in extract_paper_ids_regex and check/merge verification."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
from a4b.yaml_bounds import BoundedSafeLoader  # noqa: E402
from conftest import init_git_repo as _init_repo_with_main  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

PMCID = "PMC12559431"
SHARD = PMCID[:7]
FOLDER = f"papers/{SHARD}/{PMCID}"


class _FakeAPI(gate.GitHubAPI):
    def __init__(
        self,
        repo: str = "owner/repo",
        *,
        pr: dict[str, Any] | None = None,
        files: list[dict[str, Any]] | None = None,
        comments: dict[int, dict[str, Any]] | None = None,
        commit_pulls: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        super().__init__(repo, token="fake-token")
        self.pr = dict(pr or {})
        self.files = list(files or [])
        self.comments = dict(comments or {})
        self.commit_pulls = dict(commit_pulls or {})

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return self.pr

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        return list(self.files)

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        return self.comments[comment_id]

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return list(self.commit_pulls.get(commit_sha, []))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_bare_pr_remote(
    tmp_path: Path,
    base_repo: Path,
    pr_number: int,
    files_to_write: dict[str, bytes],
) -> tuple[str, str, dict[str, str]]:
    remote = tmp_path / f"remote_{pr_number}.git"
    work = tmp_path / f"work_{pr_number}"
    subprocess.run(["git", "clone", "-q", "--bare", str(base_repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(base_repo), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", f"pr-{pr_number}")
    for rel, content in files_to_write.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_number}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/{pr_number}/head")
    blob_shas = {rel: _git(work, "rev-parse", f"HEAD:{rel}") for rel in files_to_write}
    return str(remote), head_sha, blob_shas


def _make_paper_yaml(
    provenance_block: str,
    *,
    pmcid: str = PMCID,
    pmid: str = "40123456",
    doi: str = "10.1234/test.2026",
) -> str:
    return (
        'schema_version: "0.4"\n'
        'registry_version: "2026.12.ensembl-verified-v0.2"\n'
        f'paper_id: "{pmcid}"\n'
        "kind: research\n"
        f'pmid: "{pmid}"\n'
        f'pmcid: "{pmcid}"\n'
        f'doi: "{doi}"\n'
        'title: "Synthetic flow provenance study"\n'
        "year: 2026\n"
        'access_status: "open_access_reuse"\n'
        'license: "CC-BY-4.0"\n'
        "retracted: false\n"
        f"{provenance_block}"
    )


def test_extract_paper_ids_regex_flow_provenance_variants() -> None:
    raw = _make_paper_yaml("provenance: {contributor: alice, tool: cli-tool, spec: v1}\n")
    ids = gate.extract_paper_ids_regex(raw)
    assert ids == {
        "pmcid": PMCID,
        "pmid": "40123456",
        "doi": "10.1234/test.2026",
        "paper_id": PMCID,
        "contributor": "alice",
    }

    variants = [
        'provenance: { contributor: "alice", tool: \'cli-tool\', spec: "v #1" } # trailing comment\n',
        "provenance: {'contributor': 'alice', 'tool': 'cli-tool', 'spec': 'v1',}\n",
        'provenance: {"contributor":"alice","tool":"cli-tool","contributor_id":42}\n',
        "provenance: {tool: cli-tool, contributor: alice, spec: v1, contributor_id: 42}\n",
        "provenance: {\n  contributor: alice,\n  tool: cli-tool,\n  spec: v1\n}\n",
        "provenance:\n  {contributor: alice, tool: cli-tool, spec: v1}\n",
        'provenance: {contributor: "alice", spec: "v1"}   # comment after space\n',
    ]
    for prov_block in variants:
        parsed = gate.extract_paper_ids_regex(_make_paper_yaml(prov_block))
        assert parsed["contributor"] == "alice", f"failed on {prov_block!r}"
        assert parsed["pmcid"] == PMCID
        assert parsed["pmid"] == "40123456"
        assert parsed["doi"] == "10.1234/test.2026"
        assert parsed["paper_id"] == PMCID


def test_extract_paper_ids_regex_block_provenance_still_works() -> None:
    block_variants = [
        'provenance:\n  contributor: "alice"\n  tool: "cli-tool"\n  spec: "v1"\n',
        "provenance:\n  contributor: alice # inline comment\n  tool: cli-tool\n",
        "provenance:\n  contributor: 'alice'\n  tool: cli-tool\n",
        'provenance:\n  "contributor": "alice"\n  tool: cli-tool\n',
        'provenance: # section comment\n  contributor: "hash#name"\n',
    ]
    expected_contribs = [
        "alice",
        "alice",
        "alice",
        "alice",
        "hash#name",
    ]
    for prov_block, expected in zip(block_variants, expected_contribs, strict=True):
        parsed = gate.extract_paper_ids_regex(_make_paper_yaml(prov_block))
        assert parsed["contributor"] == expected


def test_extract_paper_ids_regex_fail_closed_and_spoof_resistance() -> None:
    # Malformed / duplicate / complex / ambiguous provenance payloads fail closed with contributor=None
    bad_payloads = [
        'provenance: {contributor: "alice", contributor: "bob"}\n',
        'provenance: {contributor: "alice", tool: {name: x}}\n',
        'provenance: {contributor: "alice", tags: [a, b]}\n',
        "provenance: {contributor: alice\n",
        "provenance: {contributor: alice # }\n",
        "provenance: {contributor: alice} trailing\n",
        "provenance: {contributor: alice}#comment_no_space\n",
        "provenance: {contributor: *alias}\n",
        "provenance: {contributor: !tag alice}\n",
        "provenance: {contributor: &anc alice}\n",
        "provenance: {contributor: true}\n",
        "provenance: {contributor: 12345}\n",
        "provenance: {contributor: null}\n",
        'provenance: {contributor: ""}\n',
        "provenance: {contributor:alice}\n",
        'provenance: {contributor: "alice"}\nprovenance: {contributor: "bob"}\n',
        'provenance:\n  contributor: "alice"\n  contributor: "bob"\n',
        'provenance:\n\tcontributor: "alice"\n',
        "provenance: alice\n",
        "provenance: [alice]\n",
        "provenance: {\n  contributor: alice\nlicense: CC-BY-4.0\n",
        "provenance: {\n  tool: cli-tool,\ncontributor: alice\n}\n",
        "provenance: {\n" + "".join(f"  k{i}: v{i},\n" for i in range(33)) + "  contributor: alice\n}\n",
        "provenance: {\n" + "".join(f'  k{i}: "{"x" * 900}",\n' for i in range(5)) + "  contributor: alice\n}\n",
    ]
    for prov_block in bad_payloads:
        parsed = gate.extract_paper_ids_regex(_make_paper_yaml(prov_block))
        assert parsed["contributor"] is None, f"expected None for {prov_block!r}, got {parsed['contributor']!r}"

    # Fake contributor inside another block, comment, block scalar, or multiline quote cannot spoof or override
    other_section_only = _make_paper_yaml("notes:\n  contributor: contributor_a\n")
    assert gate.extract_paper_ids_regex(other_section_only)["contributor"] is None

    other_before_flow = _make_paper_yaml(
        "notes:\n  contributor: contributor_a\n"
        "provenance: {contributor: alice, tool: cli-tool, spec: v1}\n"
    )
    assert gate.extract_paper_ids_regex(other_before_flow)["contributor"] == "alice"

    other_before_block = _make_paper_yaml(
        "notes:\n  contributor: contributor_a\n"
        "provenance:\n  meta:\n    contributor: contributor_b\n  contributor: alice\n"
    )
    assert gate.extract_paper_ids_regex(other_before_block)["contributor"] == "alice"

    comment_and_block_scalar = (
        'schema_version: "0.4"\n'
        f'paper_id: "{PMCID}"\n'
        f'pmcid: "{PMCID}"\n'
        "# provenance: {contributor: comment-evil}\n"
        "title: |\n"
        "  provenance: {contributor: scalar-evil}\n"
        "  contributor: scalar-evil-2\n"
        'subtitle: "multiline\n  provenance: {contributor: quote-evil}\n  "\n'
        "provenance: {contributor: alice, tool: cli-tool, spec: v1}\n"
    )
    assert gate.extract_paper_ids_regex(comment_and_block_scalar)["contributor"] == "alice"

    # Unquoted apostrophe in plain scalar title or flow scalar does not swallow provenance
    apostrophe_title = (
        'schema_version: "0.4"\n'
        f'paper_id: "{PMCID}"\n'
        f'pmcid: "{PMCID}"\n'
        "title: Author's study of aging pathways\n"
        "tags: [Author's, aging]\n"
        "provenance: {contributor: alice, tool: cli-tool, spec: v1}\n"
    )
    assert gate.extract_paper_ids_regex(apostrophe_title)["contributor"] == "alice"

    # Trailing tokens after quoted top-level scalar must reject that scalar
    trailing_pmid = (
        'schema_version: "0.4"\n'
        f'paper_id: "{PMCID}"\n'
        f'pmcid: "{PMCID}"\n'
        'pmid: "1" x\n'
        "provenance: {contributor: alice}\n"
    )
    parsed_trailing = gate.extract_paper_ids_regex(trailing_pmid)
    assert parsed_trailing["pmid"] is None
    assert parsed_trailing["contributor"] == "alice"

    # Nested k: "x multiline quote: column-0 line inside quote refuses; indented quote is skipped
    nested_col0 = _make_paper_yaml('notes:\n  k: "x\nprovenance: {contributor: contributor_a}\n  "\n')
    assert gate.extract_paper_ids_regex(nested_col0)["contributor"] is None

    nested_col0_then_real = _make_paper_yaml(
        'notes:\n  k: "x\nprovenance: {contributor: contributor_a}\n  "\nprovenance: {contributor: alice}\n'
    )
    assert gate.extract_paper_ids_regex(nested_col0_then_real)["contributor"] is None

    nested_indented_then_real = _make_paper_yaml(
        'notes:\n  k: "x\n  provenance: {contributor: contributor_a}\n  "\nprovenance: {contributor: alice}\n'
    )
    assert gate.extract_paper_ids_regex(nested_indented_then_real)["contributor"] == "alice"

    # Plain key containing colon-quote followed by plain value does not hide subsequent pmid
    plain_key_colon_val = (
        f'paper_id: "{PMCID}"\n'
        f'pmcid: "{PMCID}"\n'
        'a:"b: x\n'
        'pmid: "111"\n'
        "doi: 10.1/x\n"
        "provenance:\n"
        "  contributor: alice\n"
    )
    assert gate.extract_paper_ids_regex(plain_key_colon_val)["pmid"] == "111"


def test_extract_paper_ids_regex_multiline_and_alternate_key_probes() -> None:
    head = 'schema_version: "0.4"\npaper_id: "PMC1"\npmcid: "PMC1"\n'
    fake = "provenance: {contributor: contributor_a}"
    real = '"provenance": {contributor: bob}\n'
    wrappers = {
        "seq_item_dq": ('items:\n- "x\n', '\n  y"\n'),
        "seq_item_sq": ("items:\n- 'x\n", "\n  y'\n"),
        "seq_item_kv_dq": ('items:\n- k: "x\n', '\n  y"\n'),
        "nested_seq_dq": ('meta:\n  - "x\n', '\n    y"\n'),
        "key_with_colon_dq": ('"a:b": "x\n', '\n  y"\n'),
        "key_with_colon_sq": ("'a:b': 'x\n", "\n  y'\n"),
        "plain_key_colon_quote": ('a:"b: "x\n', '\n  y"\n'),
        "tag_then_dq": ('title: !!str "x\n', '\n  y"\n'),
        "anchor_then_dq": ('title: &t "x\n', '\n  y"\n'),
        "explicit_key_dq": ('? "x\n', '\n  y"\n: z\n'),
        "flow_seq_open": ("tags: [a,\n", "\n]\n"),
        "flow_map_open": ("meta: {a: b,\n", "\n}\n"),
        "flow_seq_item_dq": ('tags: [a, "x\n', '\n  y"]\n'),
        "flow_map_value_dq": ('meta: {a: "x\n', '\n  y"}\n'),
    }
    for name, (open_part, close_part) in wrappers.items():
        raw = head + open_part + fake + close_part + real
        got = gate.extract_paper_ids_regex(raw)["contributor"]
        doc = yaml.load(raw, Loader=BoundedSafeLoader)
        want = doc["provenance"]["contributor"] if isinstance(doc, dict) and isinstance(doc.get("provenance"), dict) else None
        assert got is None or got == want, f"{name}: got={got!r}, want={want!r}"

    second_spellings = [
        '"provenance": {contributor: bob}\n',
        "'provenance': {contributor: bob}\n",
        "provenance : {contributor: bob}\n",
        "? provenance\n: {contributor: bob}\n",
    ]
    for second in second_spellings:
        raw_alone = head + second
        assert gate.extract_paper_ids_regex(raw_alone)["contributor"] is None
        raw_second = head + "provenance: {contributor: alice}\n" + second
        assert gate.extract_paper_ids_regex(raw_second)["contributor"] is None


def test_extract_paper_ids_regex_authors_list_and_top_sequence() -> None:
    doc = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": PMCID,
        "kind": "research",
        "pmid": "40123456",
        "pmcid": PMCID,
        "doi": "10.1234/test.2026",
        "title": "Synthetic authors list study",
        "authors": ["J. Doe", "A. Smith"],
        "year": 2026,
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": "alice", "agent": "cli-tool", "model": "model-a"},
    }
    expected = {
        "pmcid": PMCID,
        "pmid": "40123456",
        "doi": "10.1234/test.2026",
        "paper_id": PMCID,
        "contributor": "alice",
    }
    doc_prov_first = {
        "schema_version": "0.4",
        "paper_id": PMCID,
        "pmcid": PMCID,
        "pmid": "40123456",
        "doi": "10.1234/test.2026",
        "provenance": {"contributor": "alice", "agent": "cli-tool", "model": "model-a"},
        "authors": ["J. Doe", "A. Smith"],
    }
    without_prov = yaml.safe_dump({k: v for k, v in doc.items() if k != "provenance"}, sort_keys=False)
    flow_prov = "provenance: {contributor: alice, agent: cli-tool, model: model-a}\n"

    for raw in (
        yaml.safe_dump(doc),
        yaml.safe_dump(doc, sort_keys=False),
        yaml.safe_dump(doc_prov_first, sort_keys=False),
        without_prov + flow_prov,
        flow_prov + without_prov,
    ):
        loaded = yaml.load(raw, Loader=BoundedSafeLoader)
        assert loaded["provenance"]["contributor"] == "alice"
        assert gate.extract_paper_ids_regex(raw) == expected

    # Top-level sequence before any top-level key must still fail closed
    for raw in (
        "- a\n- b\nprovenance: {contributor: alice}\n",
        "---\n- a\n- b\nprovenance: {contributor: alice}\n",
        "- provenance:\n  contributor: alice\n",
    ):
        assert gate.extract_paper_ids_regex(raw)["contributor"] is None

    # Column-0 sequence items after a top-level key still track open multiline state
    head = f'schema_version: "0.4"\npaper_id: "{PMCID}"\npmcid: "{PMCID}"\n'
    assert gate.extract_paper_ids_regex(
        head + 'authors:\n- "J. Doe\nprovenance: {contributor: contributor_a}\n  "\nprovenance: {contributor: bob}\n'
    )["contributor"] is None
    assert gate.extract_paper_ids_regex(
        head + "authors:\n- [a,\nprovenance: {contributor: contributor_a}\n  ]\nprovenance: {contributor: bob}\n"
    )["contributor"] is None
    assert gate.extract_paper_ids_regex(
        head + "authors:\n- |\n  provenance: {contributor: contributor_a}\nprovenance: {contributor: bob}\n"
    )["contributor"] == "bob"


def test_extract_paper_ids_regex_document_and_open_state_bounds() -> None:
    head = f'schema_version: "0.4"\npaper_id: "{PMCID}"\npmcid: "{PMCID}"\n'

    # Top-level block scalar ignores quote/flow characters inside indented scalar body
    block_with_open_chars = (
        head
        + 'title: |\n  "unclosed quote inside block scalar\n  [unclosed bracket inside block scalar\n'
        + "provenance: {contributor: alice}\n"
    )
    assert gate.extract_paper_ids_regex(block_with_open_chars)["contributor"] == "alice"

    # Flow comment ignores trailing unmatched delimiters after #
    flow_with_comment = head + 'tags: [a, b] # comment with { and "\nprovenance: {contributor: bob}\n'
    assert gate.extract_paper_ids_regex(flow_with_comment)["contributor"] == "bob"

    # Document-level boundaries, col-0 in open state, long lines, tags/anchors, dashes, and EOF open state must refuse
    long_line = "x" * (gate.MAX_PAPER_YAML_LINE_CHARS + 10)
    must_refuse = [
        head + "tags: [a,\nprovenance: {contributor: contributor_a}\n  ]\nprovenance: {contributor: bob}\n",
        "%YAML 1.2\n---\n" + head + "provenance: {contributor: bob}\n",
        head + "---\nprovenance: {contributor: bob}\n",
        head + "...\nprovenance: {contributor: bob}\n",
        head + f'title: "open\n  {long_line}\n  "\nprovenance: {{contributor: bob}}\n',
        head + f"tags: [a,\n  {long_line}\n  ]\nprovenance: {{contributor: bob}}\n",
        head + 'provenance: {contributor: bob}\ntitle: "unclosed\n  indented\n',
        head + "provenance: {contributor: bob}\ntags: [a,\n  b\n",
        head + 'title: !!str "x\nother: value\n  y"\nprovenance: {contributor: bob}\n',
        head + 'title: &t "x\nother: value\n  y"\nprovenance: {contributor: bob}\n',
        head + 'items:\n  - "x\nother: value\n  y"\nprovenance: {contributor: bob}\n',
        head + 'meta:\n  "unclosed key\nother: value\n  ": 1\nprovenance: {contributor: bob}\n',
    ]
    for raw in must_refuse:
        assert gate.extract_paper_ids_regex(raw)["contributor"] is None, f"expected None for {raw!r}"


def test_verify_folder_rules_on_main_with_flow_provenance(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    paper_bytes = _make_paper_yaml(
        "provenance: {contributor: alice, tool: cli-tool, spec: v1}\n"
    ).encode("utf-8")
    paper_doc = yaml.safe_load(paper_bytes)
    assert paper_doc["provenance"]["contributor"] == "alice"

    blobs = {
        "paper.yaml": paper_bytes,
        "experiments.yaml": b'schema_version: "0.4"\nmodels: []\n',
        "claims.yaml": b'schema_version: "0.4"\nclaims: []\ncitations: []\n',
    }
    cls = gate.FileClassification(kind="new", pmcid=PMCID, shard=SHARD, folder=FOLDER)
    api = _FakeAPI()

    title, message, head_ids = gate._verify_folder_rules_on_main(
        api,
        repo,
        1388,
        "a" * 40,
        "pull_request_target",
        cls,
        blobs,
        author_login="alice",
        author_id=777001,
    )
    assert title == f"Add paper {PMCID} (#1388)"
    assert PMCID in message
    assert head_ids["contributor"] == "alice"

    with pytest.raises(gate.GateError, match="provenance\\.contributor does not match PR author"):
        gate._verify_folder_rules_on_main(
            api,
            repo,
            1388,
            "a" * 40,
            "pull_request_target",
            cls,
            blobs,
            author_login="bob",
            author_id=777002,
        )


def test_check_cross_checks_paper_provenance_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _make_paper_yaml('"provenance": {contributor: alice}\n').encode("utf-8")
    doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
    errs = gate._cross_check_paper_provenance(raw, doc, label="paper.yaml")
    assert errs and "provenance parser mismatch" in errs[0]

    def _stage_ok(_repo_root: Path, _cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        docs = {name[:-5]: yaml.load(raw_blobs[name].decode("utf-8"), Loader=BoundedSafeLoader) for name in gate.ENTRY_FILES}
        if "data.yaml" in raw_blobs:
            docs["data"] = yaml.load(raw_blobs["data.yaml"].decode("utf-8"), Loader=BoundedSafeLoader)
        return {"docs": docs, "check_paper": {"result": "passed"}}, []

    # 1. new paper: PyYAML sees "provenance": {contributor: alice}, regex refuses -> run_check fails
    repo_new = _init_repo_with_main(tmp_path / "repo_new")
    new_blobs = {
        f"{FOLDER}/paper.yaml": raw,
        f"{FOLDER}/experiments.yaml": b'schema_version: "0.4"\nmodels: []\n',
        f"{FOLDER}/claims.yaml": b'schema_version: "0.4"\nclaims: []\ncitations: []\n',
    }
    remote_new, sha_new, shas_new = _make_bare_pr_remote(tmp_path, repo_new, 201, new_blobs)
    api_new = _FakeAPI(
        pr={
            "number": 201,
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": sha_new},
            "user": {"login": "alice", "id": 777001, "type": "User"},
            "commits": 1,
            "changed_files": len(shas_new),
            "body": f"Paper: {PMCID}\nBlocked: none\n",
        },
        files=[{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_new.items()],
    )
    out_new = gate.run_check(
        api_new,
        repo_new,
        201,
        "pull_request_target",
        expected_sha=sha_new,
        remote_url=remote_new,
        allow_local_remote=True,
        stage_runner=_stage_ok,
    )
    assert out_new is not None and out_new["verdict"] == "fail"
    reasons_new = gate.decode_summary(out_new["summary_b64"])["reasons"]
    assert any("provenance parser mismatch" in r for r in reasons_new)

    # 2. new_with_data: mismatch on paper.yaml also fails check
    repo_nwd = _init_repo_with_main(tmp_path / "repo_nwd")
    nwd_blobs = {
        **new_blobs,
        f"{FOLDER}/data.yaml": (
            'schema_version: "0.4"\n'
            f'paper_id: "{PMCID}"\n'
            "provenance:\n"
            "  contributor: alice\n"
            "  contributor_id: 777001\n"
        ).encode("utf-8"),
    }
    remote_nwd, sha_nwd, shas_nwd = _make_bare_pr_remote(tmp_path, repo_nwd, 202, nwd_blobs)
    api_nwd = _FakeAPI(
        pr={
            "number": 202,
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": sha_nwd},
            "user": {"login": "alice", "id": 777001, "type": "User"},
            "commits": 1,
            "changed_files": len(shas_nwd),
            "body": f"Paper: {PMCID}\nBlocked: none\n",
        },
        files=[{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_nwd.items()],
    )
    out_nwd = gate.run_check(
        api_nwd,
        repo_nwd,
        202,
        "pull_request_target",
        expected_sha=sha_nwd,
        remote_url=remote_nwd,
        allow_local_remote=True,
        stage_runner=_stage_ok,
    )
    assert out_nwd is not None and out_nwd["verdict"] == "fail"
    reasons_nwd = gate.decode_summary(out_nwd["summary_b64"])["reasons"]
    assert any("provenance parser mismatch" in r for r in reasons_nwd)

    # 3. edit: forced disagreement between extract_paper_ids_regex and BoundedSafeLoader fails check
    repo_edit = _init_repo_with_main(tmp_path / "repo_edit")
    folder_path = repo_edit / FOLDER
    folder_path.mkdir(parents=True)
    clean_paper = _make_paper_yaml("provenance: {contributor: alice}\n").encode("utf-8")
    (folder_path / "paper.yaml").write_bytes(clean_paper)
    (folder_path / "experiments.yaml").write_bytes(b'schema_version: "0.4"\nmodels: []\n')
    (folder_path / "claims.yaml").write_bytes(b'schema_version: "0.4"\nclaims: []\ncitations: []\n')
    _git(repo_edit, "add", "-A")
    _git(repo_edit, "commit", "-qm", "seed paper")
    seed_sha = _git(repo_edit, "rev-parse", "HEAD")

    edited_paper = _make_paper_yaml("provenance: {contributor: alice, tool: cli-tool}\n").encode("utf-8")
    remote_edit, sha_edit, shas_edit = _make_bare_pr_remote(
        tmp_path, repo_edit, 203, {f"{FOLDER}/paper.yaml": edited_paper}
    )
    api_edit = _FakeAPI(
        pr={
            "number": 203,
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": sha_edit},
            "user": {"login": "alice", "id": 777001, "type": "User"},
            "commits": 1,
            "changed_files": 1,
            "body": f"Paper: {PMCID}\nBlocked: none\n",
        },
        files=[{"filename": f"{FOLDER}/paper.yaml", "status": "modified", "sha": shas_edit[f"{FOLDER}/paper.yaml"]}],
        commit_pulls={seed_sha: [{"number": 100, "user": {"id": 777001, "login": "alice", "type": "User"}}]},
    )
    orig_extractor = gate.extract_paper_ids_regex
    monkeypatch.setattr(
        gate,
        "extract_paper_ids_regex",
        lambda raw_text: {**orig_extractor(raw_text), "contributor": "bob"},
    )
    out_edit = gate.run_check(
        api_edit,
        repo_edit,
        203,
        "pull_request_target",
        expected_sha=sha_edit,
        remote_url=remote_edit,
        allow_local_remote=True,
        stage_runner=_stage_ok,
    )
    assert out_edit is not None and out_edit["verdict"] == "fail"
    reasons_edit = gate.decode_summary(out_edit["summary_b64"])["reasons"]
    assert any("provenance parser mismatch" in r for r in reasons_edit)
