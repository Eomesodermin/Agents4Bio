"""KAN-86: validate docs/MIGRATION.md structure, referenced paths, and workflow invariants."""

from __future__ import annotations

from pathlib import Path
import re

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MIGRATION_DOC = REPO_ROOT / "docs" / "MIGRATION.md"


def test_migration_doc_has_required_sections_and_valid_paths() -> None:
    text = MIGRATION_DOC.read_text(encoding="utf-8")

    # Hosting stages + 4 core sections required by KAN-86
    for heading in (
        "## Hosting Stages",
        "## 1. What Runs Where and Trust Boundaries",
        "## 2. Reproducing the GitHub, Pages, and Desk Setup",
        "## 3. Dedicated Lab Server Setup and Cutover Checklist",
        "## 4. Open Questions for the Lab Server",
    ):
        assert heading in text, f"missing heading: {heading}"

    # Every workflow and desk/script path referenced in the checklist must exist in the repo
    workflows = set(re.findall(r"\.github/workflows/[A-Za-z0-9_.-]+\.yml", text))
    expected_wfs = {
        ".github/workflows/ci.yml",
        ".github/workflows/paper_gate.yml",
        ".github/workflows/paper_gate_sweep.yml",
        ".github/workflows/pages.yml",
        ".github/workflows/registry_index.yml",
        ".github/workflows/refresh_ot_slice.yml",
        ".github/workflows/health_check.yml",
        ".github/workflows/desk_deploy.yml",
        ".github/workflows/desk_feed.yml",
    }
    assert expected_wfs <= workflows
    for rel in sorted(workflows):
        assert (REPO_ROOT / rel).is_file(), f"missing workflow referenced in MIGRATION.md: {rel}"

    for rel in (
        "desk/schema.sql",
        "desk/statements.sql",
        "desk/worker/README.md",
        "desk/worker/wrangler.toml",
        "desk/worker/src/index.js",
        "scripts/check_path_leaks.py",
        "src/a4b/desk_client.py",
        "src/a4b/desk_feed.py",
        ".github/CODEOWNERS",
        "LICENSE",
        "LICENSE-DATA.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
    ):
        assert rel in text, f"expected path reference missing: {rel}"
        assert (REPO_ROOT / rel).is_file(), f"referenced repo file missing: {rel}"


def test_migration_doc_matches_workflow_permissions_environments_and_step_order() -> None:
    text = MIGRATION_DOC.read_text(encoding="utf-8")

    # Verify CI permissions and PR execution note match ci.yml
    ci_wf = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    assert ci_wf["permissions"] == {"contents": "read"}
    assert "contents: read" in text
    assert "`parse.py` is never executed" in text

    # Verify Desk environment and secret bindings match desk_deploy.yml and desk_feed.yml
    deploy_wf = yaml.safe_load((WORKFLOWS / "desk_deploy.yml").read_text(encoding="utf-8"))
    deploy_raw = (WORKFLOWS / "desk_deploy.yml").read_text(encoding="utf-8")
    assert deploy_wf["jobs"]["deploy"]["environment"] == "desk-deploy"
    assert "CLOUDFLARE_API_TOKEN" in deploy_raw and "CLOUDFLARE_ACCOUNT_ID" in deploy_raw
    assert "desk-deploy" in text and "CLOUDFLARE_API_TOKEN" in text and "CLOUDFLARE_ACCOUNT_ID" in text

    feed_wf = yaml.safe_load((WORKFLOWS / "desk_feed.yml").read_text(encoding="utf-8"))
    feed_raw = (WORKFLOWS / "desk_feed.yml").read_text(encoding="utf-8")
    assert feed_wf["jobs"]["feed"]["environment"] == "desk-feed"
    assert "DESK_FEED_SECRET" in feed_raw and "DESK_ORIGIN" in feed_raw
    assert "desk-feed" in text and "DESK_FEED_SECRET" in text and "DESK_ORIGIN" in text

    # Verify step order: Cloudflare token creation appears before pasting into desk-deploy environment
    token_pos = text.index("Create a scoped Cloudflare API token first")
    env_pos = text.index("Create GitHub Environments")
    assert token_pos < env_pos

    # Verify mirror section dynamically covers EVERY workflow containing the repository guard
    mirror_sec = text.split("### Independent Mirror Changes", 1)[1].split("### Repository", 1)[0]
    guarded_wfs = [
        p.name for p in sorted(WORKFLOWS.glob("*.yml"))
        if "github.repository == 'Harlan144/Agents4Bio'" in p.read_text(encoding="utf-8")
    ]
    assert guarded_wfs
    for name in guarded_wfs:
        assert name in mirror_sec, f"{name} has repository guard but is missing from Independent Mirror Changes"
    assert "CORS" in text and "SITE_ORIGIN" in text

    # Verify every write-holding workflow job across .github/workflows/*.yml is named in the trust table
    trust_sec = text.split("## 1. What Runs Where", 1)[1].split("## 2. Reproducing", 1)[0]
    for wf_path in sorted(WORKFLOWS.glob("*.yml")):
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        for jname, job in (wf.get("jobs") or {}).items():
            perms = job.get("permissions") or {}
            if any(v == "write" for v in perms.values()):
                assert wf_path.name in trust_sec and jname in trust_sec, (
                    f"write-holding job {wf_path.name}:{jname} missing from MIGRATION.md trust table"
                )
