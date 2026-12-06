"""KAN-165 part 3: the desk deploy and feed workflows keep their security properties."""

from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DEPLOY, FEED = WORKFLOWS / "desk_deploy.yml", WORKFLOWS / "desk_feed.yml"
DESK_SECRETS = {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "DESK_FEED_SECRET"}
ENVIRONMENT_OF = {DEPLOY: "desk-deploy", FEED: "desk-feed"}
SECRETS_OF = {DEPLOY: {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"}, FEED: {"DESK_FEED_SECRET"}}
USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)\s*(?:#\s*(\S+))?\s*$")
SECRET_REF = re.compile(r"secrets\.([A-Za-z0-9_]+)")
MAIN = "github.ref == 'refs/heads/main'"


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(wf):
    return wf["on"] if "on" in wf else wf[True]


@pytest.fixture(params=[DEPLOY, FEED], ids=["deploy", "feed"])
def path(request):
    return request.param


def only_job(path):
    jobs = load(path)["jobs"]
    assert len(jobs) == 1
    return next(iter(jobs.values()))


def test_triggers():
    assert set(triggers(load(DEPLOY))) == {"workflow_dispatch"}
    feed = triggers(load(FEED))
    assert set(feed) == {"schedule", "workflow_dispatch"}
    assert len(feed["schedule"]) == 1 and feed["schedule"][0]["cron"].split()[1] == "*/6"


def test_no_pull_request_or_comment_triggers(path):
    assert not set(triggers(load(path))) & {"pull_request", "pull_request_target", "issue_comment", "push", "workflow_run"}
    assert not re.search(r"pull_request|issue_comment|github\.event\.(pull_request|issue|comment)", path.read_text())


def test_permissions_are_read_only_and_stated_once():
    assert load(DEPLOY)["permissions"] == {"contents": "read"}
    assert load(FEED)["permissions"] == {"contents": "read", "pull-requests": "read"}
    for p in (DEPLOY, FEED):
        assert "permissions" not in only_job(p)


def test_environment_main_guard_concurrency_and_timeout(path):
    job = only_job(path)
    assert job["environment"] == ENVIRONMENT_OF[path]
    assert job["if"] == MAIN
    assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] <= 30
    wf = load(path)
    assert wf["concurrency"]["group"] == ENVIRONMENT_OF[path] and wf["concurrency"]["cancel-in-progress"] is False


def test_every_action_is_pinned_to_a_full_commit_with_a_version_comment(path):
    uses = [m for line in path.read_text().splitlines() if (m := USES.match(line))]
    assert uses
    for m in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", m[1]), m[1]
        assert re.fullmatch(r"v\d+(\.\d+)*", m[2] or ""), m[1]


def test_shared_actions_use_the_same_commits_as_the_other_workflows():
    others = {}
    for wf in WORKFLOWS.glob("*.yml"):
        if wf in (DEPLOY, FEED):
            continue
        for line in wf.read_text().splitlines():
            if m := USES.match(line):
                others.setdefault(m[1].split("@")[0], set()).add(m[1].split("@")[1])
    for p in (DEPLOY, FEED):
        for line in p.read_text().splitlines():
            if (m := USES.match(line)) and m[1].split("@")[0] in others:
                assert m[1].split("@")[1] in others[m[1].split("@")[0]], m[1]


def test_checkout_keeps_no_credentials_and_no_cache_is_used(path):
    steps = only_job(path)["steps"]
    for step in steps:
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False
        assert "cache" not in step.get("with", {})
    text = path.read_text()
    assert "actions/cache" not in text and "upload-artifact" not in text and "download-artifact" not in text


def test_desk_secrets_live_only_in_their_own_workflow_and_only_in_step_env(path):
    for other in WORKFLOWS.glob("*.yml"):
        found = set(SECRET_REF.findall(other.read_text())) & DESK_SECRETS
        assert found == (SECRETS_OF[other] if other in SECRETS_OF else set()), other.name
    wf, job = load(path), only_job(path)
    assert "env" not in wf and "env" not in job
    for step in job["steps"]:
        text = str(step)
        names = set(SECRET_REF.findall(text))
        assert names <= SECRETS_OF[path]
        if names:
            assert all(k in step["env"] for k in names) and "secrets." not in str(step.get("run", "")) + str(step.get("with", ""))
    assert {n for s in job["steps"] for n in SECRET_REF.findall(str(s))} == SECRETS_OF[path]
    assert not set(re.findall(r"secrets\.\w+", path.read_text())) - {f"secrets.{n}" for n in SECRETS_OF[path]} - {"secrets.GITHUB_TOKEN"}


def test_deploy_steps_in_order_with_locked_tools_only():
    steps = only_job(DEPLOY)["steps"]
    runs = [s["run"] for s in steps if "run" in s]
    order = [next(i for i, r in enumerate(runs) if needle in r) for needle in
             ("npm ci --ignore-scripts", "npm test", "REPLACE", "migrations apply", "wrangler deploy")]
    assert order == sorted(order)
    assert "--remote" in runs[order[3]]
    for r in runs:
        for line in r.splitlines():
            if "wrangler" in line and "echo" not in line and "grep" not in line:
                assert line.startswith("npx --no-install wrangler "), line
    assert all(s.get("working-directory") is None for s in steps)
    assert only_job(DEPLOY)["defaults"]["run"]["working-directory"] == "desk/worker"
    assert [s["name"] for s in steps if "env" in s] == ["Apply D1 migrations", "Deploy the Worker"]
    assert any(s.get("uses", "").startswith("actions/setup-node@") and s["with"]["node-version"] == "22" for s in steps)


def test_feed_does_nothing_while_the_origin_is_unset():
    steps = only_job(FEED)["steps"]
    assert steps[0]["if"] == "${{ vars.DESK_ORIGIN == '' }}" and "nothing to feed" in steps[0]["run"]
    for step in steps[1:]:
        assert step["if"] == "${{ vars.DESK_ORIGIN != '' }}"
    feed = steps[-1]
    assert feed["run"] == "python -I -m a4b.desk_feed"
    assert feed["env"] == {"DESK_ORIGIN": "${{ vars.DESK_ORIGIN }}", "DESK_FEED_SECRET": "${{ secrets.DESK_FEED_SECRET }}", "GH_TOKEN": "${{ github.token }}"}
    assert not any("secrets." in str(s) for s in steps[:-1])


def test_feed_checks_out_the_full_history_for_merge_times():
    checkout = next(s for s in only_job(FEED)["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
