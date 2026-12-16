#!/usr/bin/env python3
"""Scheduled sweep that re-dispatches paper_gate.yml for open non-draft paper PRs lacking a current verdict (KAN-218).

Uses Python stdlib only and reads pull request numbers and head SHAs solely from the GitHub REST API listing.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from _paper_gate.telemetry import RateLimitTracker, flush_tracker_outputs  # noqa: E402

DEFAULT_REPO = "Harlan144/Agents4Bio"
DEFAULT_MAX_DISPATCHES_ACTIVE = 4
DEFAULT_MAX_DISPATCHES_IDLE = 8
MAX_CONCURRENT_GATES_PER_AUTHOR = 8
SWEEP_MIN_INTERVAL_S = 0
SWEEP_INTERVAL_PER_PR_S = 0
SWEEP_MAX_INTERVAL_S = 0
SWEEP_RATE_LIMIT_RESERVE = 1_500
SWEEP_RUNS_PER_PAGE = 100
SWEEP_WORKFLOW_FILE = "paper_gate_sweep.yml"
GATE_JOB_TIMEOUT_S = 30 * 60
TIMED_OUT_MIN_DURATION_S = GATE_JOB_TIMEOUT_S - 60
MAX_RERUNS_PER_KEY = 2
MAX_RERUNS_PER_SHA = 5
CAP_WINDOW_HOURS = 24
MAX_PR_PAGES = 10
MAX_RUN_PAGES = 5
MAX_DISPATCH_PAGES = 10
MAX_COMMENT_LAST_PAGE = 200
API_TIMEOUT_S = 30

WORKFLOW_FILE = "paper_gate.yml"
STICKY_MARKER = "<!-- a4b-paper-gate -->"
GITHUB_ACTIONS_BOT_ID = 41898282
GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"
APP_BOT_ID = 368426817
APP_BOT_LOGIN = "a4b-gate-merger[bot]"
SUBMIT_BATCH_BRANCH_PREFIX = "bot/batch-merge-submit-"
SUBMIT_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
MERGE_STATUS_403 = "behind_main_403"
MERGE_STATUS_STALE = "stale_checker"
MERGE_STATUS_BACKPRESSURE = "backpressure"
RETRY_STATUS_REASONS = {
    "merge_cancelled": "previous merge job cancelled",
    "merge_failed": "previous merge job failed",
    "not_checked": "previous run had not_checked",
}
NO_AUTHOR_KEY = "none"
QUEUED_LABEL = "gate-queued"
NEEDS_OWNER_LABEL = "needs-owner"
FAILED_LABEL = "paper-gate-failed"
BACKPRESSURE_LABEL = "backpressure"
MAX_OPEN_FAILING_OR_DRAFT_PRS = 20
STATE_VERSION = 1
MAX_STATE_BYTES = 10 * 1024 * 1024
CACHEABLE_OUTCOMES = frozenset({"up_to_date", "waiting_403", "tooling"})
OUTCOME_REASONS = {
    "up_to_date": "up to date",
    "waiting_403": "waiting on contributor (merge 403)",
    "tooling": "tooling PR (no papers/ paths)",
}

ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
UNCOUNTED_CONCLUSIONS = frozenset({"cancelled"})

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BODY_HASH_RE = re.compile(r"^[0-9a-f]{12}$")
AUTHOR_KEY_RE = re.compile(r"^(?:id-[0-9]{1,20}|login-[a-z0-9-]{1,39}|none)$")
STICKY_FOOTER_RE = re.compile(
    r"(?:\A|\n)_mode: ([a-z_]+) · sha: ([0-9a-f]{40})(?: · body: ([0-9a-f]{12}))?(?: · status: ([a-z0-9_]+))?_\Z"
)
STALE_MAIN_MARKER_RE = re.compile(r"<!--\s*a4b-stale-main:\s*([0-9a-f]{40})\s*-->")
RUN_TITLE_RE = re.compile(
    r"^Paper gate #([1-9][0-9]*)(?: @?([0-9a-f]{12,40})(?: ([0-9a-f]{12})(?: ((?:id-[0-9]{1,20}|login-[a-z0-9-]{1,39}|none)))?)?)?$"
)


class SweepError(RuntimeError):
    """Operational failure while sweeping open pull requests."""


class ActiveRunCapReached(SweepError):
    """The active gate run listing filled its page cap, so the number of active gates is unknown."""


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise SweepError(f"invalid repository name: {repo!r}")
    return repo


def validate_sha(sha: str) -> str:
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise SweepError(f"invalid 40-hex SHA: {sha!r}")
    return sha


def validate_body_hash(body_hash: str) -> str:
    if not isinstance(body_hash, str) or not BODY_HASH_RE.fullmatch(body_hash):
        raise SweepError(f"invalid 12-hex body hash: {body_hash!r}")
    return body_hash


def validate_author_key(author_key: str) -> str:
    if not isinstance(author_key, str) or not AUTHOR_KEY_RE.fullmatch(author_key):
        raise SweepError(f"invalid author key: {author_key!r}")
    return author_key


def validate_positive_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise SweepError(f"{label} must be a positive integer")
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise SweepError(f"{label} must be a positive integer, got {raw!r}") from exc
    if val <= 0:
        raise SweepError(f"{label} must be > 0, got {val}")
    return val


def compute_body_hash(body: str | None) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:12]


def parse_iso8601(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_trusted_bot(user: Any) -> bool:
    if not isinstance(user, dict) or user.get("type") != "Bot":
        return False
    uid = user.get("id")
    login = user.get("login")
    if isinstance(uid, bool) or not isinstance(uid, int):
        return False
    return (
        (uid == GITHUB_ACTIONS_BOT_ID and login == GITHUB_ACTIONS_BOT_LOGIN)
        or (uid == APP_BOT_ID and login == APP_BOT_LOGIN)
    )


def find_sticky_comment(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the newest trusted github-actions[bot] sticky gate comment, if present."""
    matches: list[tuple[datetime, int, dict[str, Any]]] = []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for idx, comment in enumerate(comments):
        if not isinstance(comment, dict):
            continue
        if not _is_trusted_bot(comment.get("user")):
            continue
        body = comment.get("body")
        if not isinstance(body, str) or STICKY_MARKER not in body:
            continue
        ts = parse_iso8601(comment.get("updated_at") or comment.get("created_at")) or epoch
        matches.append((ts, idx, comment))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1]))
    return matches[-1][2]


def parse_sticky_footer(body: str) -> dict[str, str | None] | None:
    """Parse the anchored final-line footer of a trusted sticky gate comment."""
    if not isinstance(body, str):
        return None
    m = STICKY_FOOTER_RE.search(body.rstrip("\r\n"))
    if not m:
        return None
    return {
        "mode": m.group(1),
        "sha": m.group(2),
        "body_hash": m.group(3),
        "status": m.group(4),
    }


def evaluate_pr(pr: dict[str, Any], comments: list[dict[str, Any]]) -> tuple[bool, str]:
    """Return (needs_gate, reason) from PR metadata and its issue comments."""
    if pr.get("state") != "open":
        return False, "not open"
    if pr.get("draft"):
        return False, "draft"
    base = pr.get("base")
    if isinstance(base, dict) and base.get("ref") not in (None, "main"):
        return False, "base is not main"

    pr_number = pr.get("number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        return False, "invalid PR number"

    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return False, "invalid head SHA"

    sticky = find_sticky_comment(comments)
    if sticky is None:
        return True, "missing sticky comment"

    sticky_body = sticky.get("body") or ""
    footer = parse_sticky_footer(sticky_body)
    if footer is None or footer["sha"] != head_sha:
        return True, "sticky comment SHA mismatch"

    if footer["status"] == MERGE_STATUS_403:
        return False, "waiting on contributor (merge 403)"
    if footer["status"] == "behind_main":
        return False, "waiting on contributor (branch behind main)"
    if footer["status"] == MERGE_STATUS_BACKPRESSURE:
        return True, "backpressure"

    if footer["status"] in (MERGE_STATUS_STALE, "stale_base", "no_passed_verdict"):
        if STALE_MAIN_MARKER_RE.search(sticky_body):
            return False, "up to date"
        return True, "checker stale on main" if footer["status"] == MERGE_STATUS_STALE else str(footer["status"])

    if footer["body_hash"] is None:
        return True, "sticky comment has no body hash"

    if footer["body_hash"] != compute_body_hash(pr.get("body")):
        return True, "PR description changed"

    if footer["status"] in RETRY_STATUS_REASONS:
        return True, RETRY_STATUS_REASONS[footer["status"]]

    return False, "up to date"


def parse_run_title(run: dict[str, Any]) -> tuple[int, str | None, str | None, str | None] | None:
    """Parse (pr_number, sha, body_hash, author_key), each but the number optional, from a workflow run title."""
    for field in ("display_title", "name"):
        title = run.get(field)
        if not isinstance(title, str):
            continue
        m = RUN_TITLE_RE.fullmatch(title.strip())
        if m:
            return int(m.group(1)), m.group(2), m.group(3), m.group(4)
    return None


def _sha_matches(run_sha: str | None, head_sha: str) -> bool:
    if run_sha is None:
        return True
    if len(run_sha) == 40:
        return run_sha == head_sha
    if len(run_sha) == 12:
        return head_sha.startswith(run_sha)
    return False


def _validate_runs_payload(data: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(data, dict) or "workflow_runs" not in data:
        raise SweepError(f"malformed {label} payload: missing workflow_runs object")
    runs = data["workflow_runs"]
    if not isinstance(runs, list):
        raise SweepError(f"malformed {label} payload: workflow_runs is not a list")
    for idx, item in enumerate(runs):
        if not isinstance(item, dict):
            raise SweepError(f"malformed {label} payload: workflow_runs[{idx}] is not an object")
    return runs


class SweepGitHubAPI:
    def __init__(
        self,
        repo: str,
        token: str | None = None,
        base_url: str = "https://api.github.com",
        tracker: RateLimitTracker | None = None,
        read_token: str | None = None,
    ) -> None:
        self.repo = validate_repo(repo)
        self.token = token
        self.read_token = read_token or token
        self.base_url = base_url.rstrip("/")
        self.tracker = tracker if tracker is not None else RateLimitTracker(job_name="sweep")
        self._paper_id: str | None = None

    def set_paper_context(self, paper_id: str | None) -> None:
        self._paper_id = paper_id
        if paper_id:
            self.tracker.record_paper(paper_id)

    def _request_with_headers(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Python-urllib/3",
        }
        is_read = method.upper() in ("GET", "HEAD")
        auth_token = self.read_token if is_read else self.token
        separate_write_token = (not is_read) and bool(self.read_token) and (self.read_token != self.token)
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_S) as resp:
                self.tracker.record_http_call(
                    method,
                    None if separate_write_token else resp.headers,
                    status_code=resp.status,
                    paper_id=self._paper_id,
                )
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else None
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, parsed, resp_headers
        except urllib.error.HTTPError as exc:
            self.tracker.record_http_call(
                method,
                None if separate_write_token else exc.headers,
                status_code=exc.code,
                paper_id=self._paper_id,
            )
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (403, 429) and "rate limit" in err_body.lower():
                raise SweepError(f"GitHub API rate limit exceeded on {method} {path}: {exc.code}") from exc
            raise SweepError(f"GitHub API {method} {path} failed with HTTP {exc.code}: {err_body[:400]}") from exc
        except OSError as exc:
            raise SweepError(f"GitHub API {method} {path} network error: {exc}") from exc

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        status, parsed, _ = self._request_with_headers(method, path, body=body)
        return status, parsed

    def _parse_last_comment_page(self, link_header: str, pr_number: int) -> int | None:
        if not link_header:
            return None
        base_parts = urllib.parse.urlsplit(self.base_url)
        expected_path = f"{base_parts.path.rstrip('/')}/repos/{self.repo}/issues/{pr_number}/comments"
        for segment in link_header.split(","):
            m = re.match(r'\s*<([^>]+)>\s*(?:;(.*))?$', segment)
            if not m:
                continue
            params = m.group(2) or ""
            if not re.search(r'(?:^|;)\s*rel=(?:"[^"]*\blast\b[^"]*"|last\b)', params):
                continue
            target = urllib.parse.urlsplit(m.group(1).strip())
            if target.scheme != base_parts.scheme or target.netloc != base_parts.netloc:
                continue
            if target.path != expected_path:
                continue
            page_vals = urllib.parse.parse_qs(target.query).get("page")
            if not page_vals or not (page_vals[0].isascii() and page_vals[0].isdigit()):
                continue
            page = int(page_vals[0])
            if 2 <= page <= MAX_COMMENT_LAST_PAGE:
                return page
        return None

    def list_open_prs(self, max_pages: int = MAX_PR_PAGES) -> list[dict[str, Any]]:
        """List open PRs targeting main, oldest-updated first, paginating up to max_pages."""
        prs: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            _, batch = self.request(
                "GET",
                f"/repos/{self.repo}/pulls?state=open&base=main&sort=updated&direction=asc&per_page=100&page={page}",
            )
            if not isinstance(batch, list):
                raise SweepError("unexpected pull requests listing response")
            prs.extend(batch)
            if len(batch) < 100:
                return prs
        print(
            f"::warning::open PR listing hit page cap ({max_pages} pages); remaining PRs deferred to next sweep",
            file=sys.stderr,
        )
        return prs

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        """Page 1 (oldest 100) plus the last page if page 1 is full and Link rel='last' exists."""
        page1_path = f"/repos/{self.repo}/issues/{pr_number}/comments?per_page=100&page=1"
        _, batch, resp_headers = self._request_with_headers("GET", page1_path)
        if not isinstance(batch, list):
            raise SweepError(f"unexpected issue comments response for PR #{pr_number}")
        if len(batch) < 100:
            return batch
        last_page = self._parse_last_comment_page(resp_headers.get("link", ""), pr_number)
        if last_page is None:
            return batch
        _, last_batch = self.request("GET", f"/repos/{self.repo}/issues/{pr_number}/comments?per_page=100&page={last_page}")
        if not isinstance(last_batch, list):
            raise SweepError(f"unexpected issue comments response for PR #{pr_number} page {last_page}")
        seen_ids = {c.get("id") for c in batch if isinstance(c, dict) and c.get("id") is not None}
        merged = list(batch)
        for comment in last_batch:
            cid = comment.get("id") if isinstance(comment, dict) else None
            if cid is not None and cid in seen_ids:
                continue
            if cid is not None:
                seen_ids.add(cid)
            merged.append(comment)
        return merged

    def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
        _, data = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}/files?per_page=100&page=1")
        if not isinstance(data, list):
            raise SweepError(f"unexpected pull request files response for PR #{pr_number}")
        return data

    def list_active_workflow_runs(self, max_pages: int = MAX_RUN_PAGES) -> list[dict[str, Any]]:
        """Return currently active paper_gate.yml runs across all triggering events, asked for by status."""
        active: list[dict[str, Any]] = []
        for status in sorted(ACTIVE_RUN_STATUSES):
            for page in range(1, max_pages + 1):
                _, data = self.request(
                    "GET",
                    f"/repos/{self.repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                    f"?status={status}&per_page=100&page={page}",
                )
                runs = _validate_runs_payload(data, "active workflow runs")
                active.extend(r for r in runs if r.get("status") in ACTIVE_RUN_STATUSES)
                if len(runs) < 100:
                    break
                if page == max_pages:
                    raise ActiveRunCapReached(f"{status} workflow runs fill {max_pages} pages; cannot count active gates")
        return active

    def list_dispatch_workflow_runs(self, since: datetime, max_pages: int = MAX_DISPATCH_PAGES) -> list[dict[str, Any]]:
        """Return workflow_dispatch runs for paper_gate.yml created at or after `since`."""
        since_str = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        created_q = urllib.parse.quote(f">={since_str}", safe="")
        collected: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            _, data = self.request(
                "GET",
                f"/repos/{self.repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                f"?event=workflow_dispatch&created={created_q}&per_page=100&page={page}",
            )
            runs = _validate_runs_payload(data, "dispatch workflow runs")
            collected.extend(runs)
            if len(runs) < 100:
                return collected
        raise SweepError(f"dispatch workflow runs fill {max_pages} pages; cannot apply the rerun caps")

    def list_sweep_runs(self, per_page: int = SWEEP_RUNS_PER_PAGE) -> list[dict[str, Any]]:
        """The newest runs of the sweep workflow itself, one page. A full page may hide older runs."""
        _, data = self.request(
            "GET", f"/repos/{self.repo}/actions/workflows/{SWEEP_WORKFLOW_FILE}/runs?per_page={per_page}"
        )
        return _validate_runs_payload(data, "sweep workflow runs")

    def get_main_sha(self) -> str | None:
        """Return the current 40-hex SHA of refs/heads/main."""
        _, data = self.request("GET", f"/repos/{self.repo}/git/ref/heads/main")
        obj = data.get("object") if isinstance(data, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if isinstance(sha, str) and SHA_RE.fullmatch(sha):
            return sha
        return None

    def dispatch_paper_gate(
        self,
        pr_number: int,
        head_sha: str,
        body_hash: str = "",
        ref: str = "main",
        author_key: str = "",
    ) -> None:
        num = validate_positive_int(pr_number, "pr_number")
        sha = validate_sha(head_sha)
        inputs: dict[str, str] = {"pr_number": str(num), "head_sha": sha}
        if body_hash:
            inputs["body_hash"] = validate_body_hash(body_hash)
            if author_key:
                inputs["author_key"] = validate_author_key(author_key)
        self.request(
            "POST",
            f"/repos/{self.repo}/actions/workflows/{WORKFLOW_FILE}/dispatches",
            {"ref": ref, "inputs": inputs},
        )


def _ran_to_the_job_limit(run: dict[str, Any]) -> bool:
    """A cancelled run that lasted about as long as the gate job's time limit hit that limit; it still did the work."""
    started = parse_iso8601(run.get("run_started_at") or run.get("created_at"))
    ended = parse_iso8601(run.get("updated_at"))
    if started is None or ended is None:
        return False
    return (ended - started).total_seconds() >= TIMED_OUT_MIN_DURATION_S


def _pr_run_guard(
    pr_number: int,
    head_sha: str,
    body_hash: str,
    active_runs: list[dict[str, Any]],
    dispatch_runs: list[dict[str, Any]],
    *,
    now: datetime,
    max_reruns_per_key: int = MAX_RERUNS_PER_KEY,
    max_reruns_per_sha: int = MAX_RERUNS_PER_SHA,
    window_hours: int = CAP_WINDOW_HOURS,
    ignore_rerun_caps: bool = False,
    stale_dispatch_credit: int = 0,
) -> str | None:
    """Return skip reason if an active run exists or either 24h rerun cap was reached."""
    for run in active_runs + dispatch_runs:
        if run.get("status") not in ACTIVE_RUN_STATUSES or run.get("event") == "issue_comment":
            continue
        parsed = parse_run_title(run)
        if parsed is not None and parsed[0] == pr_number:
            return "gate run already active"

    if ignore_rerun_caps:
        return None

    cutoff = now - timedelta(hours=window_hours)
    key_count = 0
    sha_count = 0
    for run in dispatch_runs:
        if run.get("event") != "workflow_dispatch":
            continue
        if run.get("status") != "completed":
            continue
        if run.get("conclusion") in UNCOUNTED_CONCLUSIONS and not _ran_to_the_job_limit(run):
            continue
        created_at = parse_iso8601(run.get("created_at"))
        if created_at is None or created_at < cutoff:
            continue
        parsed = parse_run_title(run)
        if parsed is None:
            continue
        run_pr, run_sha, run_body_hash, _ = parsed
        if run_pr != pr_number or not _sha_matches(run_sha, head_sha):
            continue
        sha_count += 1
        if run_body_hash is None or run_body_hash == body_hash:
            key_count += 1

    credit = max(0, stale_dispatch_credit)
    key_count = max(0, key_count - credit)
    sha_count = max(0, sha_count - credit)

    if key_count >= max_reruns_per_key:
        return f"rerun cap reached for (pr, sha, body) ({key_count}/{max_reruns_per_key} in {window_hours}h)"
    if sha_count >= max_reruns_per_sha:
        return f"total rerun cap reached for (pr, sha) ({sha_count}/{max_reruns_per_sha} in {window_hours}h)"
    return None


def _ensure_runs_list(runs: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(runs, list) or any(not isinstance(r, dict) for r in runs):
        raise SweepError(f"malformed {label}: expected list of run objects")
    return runs


def _author_key(pr: dict[str, Any]) -> str:
    """Return a stable per-author key: numeric user.id, else casefolded login, else one shared key."""
    user = pr.get("user")
    if not isinstance(user, dict):
        return NO_AUTHOR_KEY
    uid = user.get("id")
    if isinstance(uid, int) and not isinstance(uid, bool) and uid >= 0:
        return f"id-{uid}"
    login = user.get("login")
    if isinstance(login, str):
        key = f"login-{login.strip().casefold()}"
        if AUTHOR_KEY_RE.fullmatch(key):
            return key
    return NO_AUTHOR_KEY


def _last_dispatch(dispatch_runs: list[dict[str, Any]]) -> tuple[dict[int, datetime], dict[str, datetime]]:
    """Return the latest dispatch time per PR number and per author key.

    Every dispatch counts, whatever its status or conclusion: an author can cancel
    their own dispatched run, so a cancelled run must still count as a turn taken.
    """
    by_pr: dict[int, datetime] = {}
    by_author: dict[str, datetime] = {}
    for run in dispatch_runs:
        if run.get("event") != "workflow_dispatch":
            continue
        parsed = parse_run_title(run)
        created_at = parse_iso8601(run.get("created_at"))
        if parsed is None or created_at is None:
            continue
        by_pr[parsed[0]] = max(created_at, by_pr.get(parsed[0], created_at))
        if parsed[3] is not None:
            by_author[parsed[3]] = max(created_at, by_author.get(parsed[3], created_at))
    return by_pr, by_author


def sweep_interval_s(open_non_draft_prs: int) -> int:
    """Minimum gap between sweeps (0 s now that sweep reads use the 5,000 req/h Read App)."""
    return min(SWEEP_MAX_INTERVAL_S, max(SWEEP_MIN_INTERVAL_S, SWEEP_INTERVAL_PER_PR_S * open_non_draft_prs))


def count_open_non_draft(prs: list[dict[str, Any]]) -> int:
    return sum(1 for pr in prs if isinstance(pr, dict) and pr.get("state") == "open" and not pr.get("draft"))


def _has_needs_owner_label(pr: dict[str, Any]) -> bool:
    return any(name.casefold() == NEEDS_OWNER_LABEL for name in _pr_labels(pr))


def _is_warm_cached_needs_owner_pr(pr: dict[str, Any], prs_state: dict[str, dict[str, Any]]) -> bool:
    if not _has_needs_owner_label(pr) or not prs_state:
        return False
    pr_number = pr.get("number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        return False
    base = pr.get("base")
    if isinstance(base, dict) and base.get("ref") not in (None, "main"):
        return False
    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return False
    body_hash = compute_body_hash(pr.get("body"))
    labels = _pr_labels(pr)
    return _cached_skip_reason(prs_state, pr_number, head_sha, body_hash, labels) is not None


def count_sweep_backoff_prs(prs: list[dict[str, Any]], state: dict[str, Any] | None = None) -> int:
    """Count open non-draft PRs the sweep will read (excluding warm-cached `needs-owner` PRs)."""
    prs_state = _normalize_sweep_state(state)["prs"] if state is not None else {}
    return sum(
        1
        for pr in prs
        if isinstance(pr, dict)
        and pr.get("state") == "open"
        and not pr.get("draft")
        and not _is_warm_cached_needs_owner_pr(pr, prs_state)
    )


def seconds_until_next_sweep(
    runs: list[dict[str, Any]],
    own_run_id: int,
    now: datetime,
    min_interval_s: int = SWEEP_MIN_INTERVAL_S,
    page_size: int = SWEEP_RUNS_PER_PAGE,
) -> float:
    """Seconds this sweep must wait so its work starts at least min_interval_s after the previous sweep run ended.

    The sweep concurrency group keeps one run at a time, so the previous run has ended when this one starts; a run
    with no end time yet is measured from its start. Cancelled runs (replaced kicks) are skipped. If the page is full
    and holds no earlier non-cancelled run, the previous sweep may be off the page, so wait the whole interval."""
    previous: datetime | None = None
    for run in runs:
        rid = run.get("id")
        if isinstance(rid, bool) or not isinstance(rid, int) or rid >= own_run_id or run.get("conclusion") == "cancelled":
            continue
        ended = parse_iso8601(run.get("updated_at")) if run.get("status") == "completed" else None
        started = ended or parse_iso8601(run.get("run_started_at") or run.get("created_at"))
        if started is not None and (previous is None or started > previous):
            previous = started
    if previous is None:
        return float(min_interval_s) if len(runs) >= page_size else 0.0
    return max(0.0, (previous + timedelta(seconds=min_interval_s) - now).total_seconds())


def wait_for_min_interval(
    api: Any, own_run_id: int, *, sleep: Any, now_fn: Any, min_interval_s: int = SWEEP_MIN_INTERVAL_S
) -> float:
    waited = seconds_until_next_sweep(api.list_sweep_runs(), own_run_id, now_fn(), min_interval_s)
    if waited > 0:
        sleep(waited)
    return waited


def _author_by_pr(prs: list[dict[str, Any]]) -> dict[int, str]:
    return {pr["number"]: _author_key(pr) for pr in prs if isinstance(pr, dict) and isinstance(pr.get("number"), int)}


def _author_by_login(prs: list[dict[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pr in prs:
        user = pr.get("user") if isinstance(pr, dict) else None
        login = user.get("login") if isinstance(user, dict) else None
        if isinstance(login, str):
            out[login.strip().casefold()] = _author_key(pr)
    return out


def _active_gates_by_author(
    active_runs: list[dict[str, Any]], author_of: dict[int, str], author_of_login: dict[str, str] | None = None
) -> dict[str, int]:
    """Active gate runs per author key. A run whose PR is no longer open still counts: it is mapped through the
    author key in its dispatch title, else through its actor's login when that account has an open PR."""
    counts: dict[str, int] = {}
    for run in active_runs:
        if run.get("status") not in ACTIVE_RUN_STATUSES or run.get("event") not in ("pull_request_target", "workflow_dispatch"):
            continue
        parsed = parse_run_title(run)
        if parsed is None:
            continue
        author = author_of.get(parsed[0]) or parsed[3]
        if author is None and author_of_login:
            actor = run.get("actor") if isinstance(run.get("actor"), dict) else {}
            login = actor.get("login") or (run.get("triggering_actor") or {}).get("login")
            if isinstance(login, str):
                author = author_of_login.get(login.strip().casefold())
        if author is not None:
            counts[author] = counts.get(author, 0) + 1
    return counts


def _failing_or_draft_prs_by_author(prs: list[dict[str, Any]], repo: str | None) -> dict[str, set[int]]:
    """Map author_key -> set of open failing (`paper-gate-failed`) or draft PR numbers targeting main."""
    by_author: dict[str, set[int]] = {}
    for pr in prs:
        if not isinstance(pr, dict) or pr.get("state") != "open":
            continue
        base = pr.get("base")
        if isinstance(base, dict) and base.get("ref") not in (None, "main"):
            continue
        if _is_batch_merge_bot_pr(pr, repo) or _is_submit_batch_pr(pr, repo):
            continue
        num = pr.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            continue
        labels = {lb.casefold() for lb in _pr_labels(pr)}
        if pr.get("draft") is True or FAILED_LABEL in labels:
            by_author.setdefault(_author_key(pr), set()).add(num)
    return by_author


def _pr_labels(pr: dict[str, Any]) -> list[str]:
    raw = pr.get("labels")
    if not isinstance(raw, list):
        return []
    names = {
        str(lb.get("name"))
        for lb in raw
        if isinstance(lb, dict) and isinstance(lb.get("name"), str) and lb.get("name")
    }
    return sorted(names)


def _is_submit_batch_pr(pr: Any, repo: str | None) -> bool:
    """Return True if PR is a same-repo incoming submit-batch PR opened by APP_BOT_ID."""
    if not isinstance(pr, dict) or not isinstance(repo, str) or not repo:
        return False
    user = pr.get("user")
    head = pr.get("head")
    if not isinstance(user, dict) or not isinstance(head, dict):
        return False
    head_repo = head.get("repo")
    head_ref = head.get("ref")
    uid = user.get("id")
    if (
        not isinstance(head_repo, dict)
        or head_repo.get("full_name") != repo
        or not isinstance(head_ref, str)
        or not head_ref.startswith(SUBMIT_BATCH_BRANCH_PREFIX)
        or isinstance(uid, bool)
        or uid != APP_BOT_ID
        or user.get("type") != "Bot"
    ):
        return False
    batch_id = head_ref[len(SUBMIT_BATCH_BRANCH_PREFIX) :]
    return "-pm-" not in head_ref and SUBMIT_BATCH_ID_RE.fullmatch(batch_id) is not None


def _is_batch_merge_bot_pr(pr: Any, repo: str | None) -> bool:
    """Return True if PR is a same-repo Design B or `-pm-` child batch-merge PR opened by APP_BOT_ID."""
    if not isinstance(pr, dict) or not isinstance(repo, str) or not repo:
        return False
    if _is_submit_batch_pr(pr, repo):
        return False
    user = pr.get("user")
    head = pr.get("head")
    if not isinstance(user, dict) or not isinstance(head, dict):
        return False
    head_repo = head.get("repo")
    head_ref = head.get("ref")
    uid = user.get("id")
    return (
        isinstance(head_repo, dict)
        and head_repo.get("full_name") == repo
        and isinstance(head_ref, str)
        and head_ref.startswith("bot/batch-merge-")
        and not isinstance(uid, bool)
        and uid == APP_BOT_ID
        and user.get("type") == "Bot"
    )


def _empty_sweep_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "prs": {}}


def _normalize_sweep_state(raw: Any) -> dict[str, Any]:
    """Validate and normalize a sweep state mapping; drop malformed PR entries safely."""
    if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
        return _empty_sweep_state()
    raw_prs = raw.get("prs")
    if not isinstance(raw_prs, dict):
        return _empty_sweep_state()
    clean_prs: dict[str, dict[str, Any]] = {}
    for key, entry in raw_prs.items():
        if not isinstance(key, str) or not (key.isascii() and key.isdigit()):
            continue
        pr_num = int(key)
        if pr_num <= 0 or not isinstance(entry, dict):
            continue
        sha = entry.get("head_sha")
        body_hash = entry.get("body_hash")
        outcome = entry.get("outcome")
        labels = entry.get("labels")
        if (
            not isinstance(sha, str)
            or not SHA_RE.fullmatch(sha)
            or not isinstance(body_hash, str)
            or not BODY_HASH_RE.fullmatch(body_hash)
            or outcome not in CACHEABLE_OUTCOMES
            or not isinstance(labels, list)
            or any(not isinstance(lb, str) for lb in labels)
        ):
            continue
        clean_prs[str(pr_num)] = {
            "head_sha": sha,
            "body_hash": body_hash,
            "labels": sorted(set(labels)),
            "outcome": outcome,
        }
    out: dict[str, Any] = {"version": STATE_VERSION, "prs": clean_prs}
    raw_stale = raw.get("stale_main")
    if isinstance(raw_stale, dict):
        clean_stale: dict[str, dict[str, Any]] = {}
        for key, entry in raw_stale.items():
            if not isinstance(key, str) or not (key.isascii() and key.isdigit()) or int(key) <= 0:
                continue
            if not isinstance(entry, dict):
                continue
            head_sha = entry.get("head_sha")
            last_main = entry.get("last_stale_main_sha")
            if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
                continue
            if not isinstance(last_main, str) or not SHA_RE.fullmatch(last_main):
                continue
            ts_list = [
                ts for ts in (entry.get("stale_dispatch_timestamps") or [])
                if isinstance(ts, str) and parse_iso8601(ts) is not None
            ][-20:]
            clean_stale[str(int(key))] = {
                "head_sha": head_sha,
                "last_stale_main_sha": last_main,
                "stale_dispatch_timestamps": ts_list,
            }
        if clean_stale:
            out["stale_main"] = clean_stale
    return out


def load_sweep_state(path: Path) -> dict[str, Any]:
    """Load persisted sweep state from JSON, returning an empty state on missing or corrupt files."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return _empty_sweep_state()
    except OSError as exc:
        print(f"::warning::could not stat sweep state {path}: {exc}", file=sys.stderr)
        return _empty_sweep_state()
    if size > MAX_STATE_BYTES:
        print(f"::warning::sweep state {path} exceeds {MAX_STATE_BYTES} bytes; rebuilding", file=sys.stderr)
        return _empty_sweep_state()
    if size == 0:
        return _empty_sweep_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"::warning::could not parse sweep state {path}: {exc}; rebuilding", file=sys.stderr)
        return _empty_sweep_state()
    normalized = _normalize_sweep_state(raw)
    if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION or not isinstance(raw.get("prs"), dict):
        print(f"::warning::unexpected sweep state format in {path}; rebuilding", file=sys.stderr)
    return normalized


def save_sweep_state(path: Path, state: dict[str, Any]) -> None:
    """Atomically write normalized sweep state JSON to `path`."""
    normalized = _normalize_sweep_state(state)
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sweep_state_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cached_skip_reason(
    prs_state: dict[str, dict[str, Any]],
    pr_number: int,
    head_sha: str,
    body_hash: str,
    labels: list[str],
) -> str | None:
    """Return skip reason if cached state proves this PR is already settled, else None."""
    if QUEUED_LABEL in labels:
        return None
    entry = prs_state.get(str(pr_number))
    if not isinstance(entry, dict):
        return None
    outcome = entry.get("outcome")
    if outcome not in CACHEABLE_OUTCOMES:
        return None
    if entry.get("head_sha") != head_sha or entry.get("labels") != labels:
        return None
    if outcome == "up_to_date" and entry.get("body_hash") != body_hash:
        return None
    return OUTCOME_REASONS[outcome]


def _core_rate_limit_remaining(api: Any) -> int | None:
    """Return the latest tracked GitHub REST core X-RateLimit-Remaining value, if known."""
    tracker = getattr(api, "tracker", None)
    resources = getattr(tracker, "resources", None)
    if not isinstance(resources, dict):
        return None
    core = resources.get("core")
    if not isinstance(core, dict):
        return None
    last = core.get("last")
    if not isinstance(last, dict):
        return None
    remaining = last.get("remaining")
    if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
        return None
    return remaining


def _below_rate_limit_reserve(api: Any, reserve: int = SWEEP_RATE_LIMIT_RESERVE) -> int | None:
    """Return remaining core quota if explicitly known and below reserve, else None."""
    if reserve <= 0:
        return None
    remaining = _core_rate_limit_remaining(api)
    if remaining is not None and remaining < reserve:
        return remaining
    return None


def _skip_for_rate_limit_reserve(
    remaining: int,
    reserve: int,
    *,
    stage: str,
    inspected: int = 0,
    skipped: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
    cache_hits: int = 0,
    cache_misses: int = 0,
    state_changed: bool = False,
) -> dict[str, Any]:
    print(
        f"::warning::core rate-limit remaining ({remaining}) is below sweep reserve ({reserve}) {stage}; skipping remaining sweep work",
        file=sys.stderr,
    )
    return {
        "inspected": inspected,
        "dispatched": [],
        "skipped": list(skipped) if skipped else [],
        "errors": list(errors) if errors else [],
        "dispatch_capped": False,
        "effective_max_dispatches": 0,
        "skipped_rate_limit_reserve": True,
        "rate_limit_remaining": remaining,
        "rate_limit_reserve": reserve,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "state_changed": state_changed,
    }


def _commit_sweep_state(
    working_state: dict[str, Any],
    stale_main_state: dict[str, dict[str, Any]],
    initial_snapshot: str,
    state: dict[str, Any] | None,
    *,
    dry_run: bool,
) -> bool:
    if stale_main_state:
        working_state["stale_main"] = stale_main_state
    else:
        working_state.pop("stale_main", None)
    final_snapshot = json.dumps(working_state, sort_keys=True, separators=(",", ":"))
    state_changed = (not dry_run) and (final_snapshot != initial_snapshot)
    if state is not None and not dry_run:
        state.clear()
        state.update(working_state)
    return state_changed


def run_sweep(
    api: Any,
    *,
    max_dispatches: int | None = None,
    max_reruns_per_key: int = MAX_RERUNS_PER_KEY,
    max_reruns_per_sha: int = MAX_RERUNS_PER_SHA,
    window_hours: int = CAP_WINDOW_HOURS,
    dry_run: bool = False,
    now: datetime | None = None,
    max_concurrent_per_author: int = MAX_CONCURRENT_GATES_PER_AUTHOR,
    prs: list[dict[str, Any]] | None = None,
    state: dict[str, Any] | None = None,
    rate_limit_reserve: int = SWEEP_RATE_LIMIT_RESERVE,
) -> dict[str, Any]:
    """Inspect open PRs and dispatch paper_gate.yml fairly (author last served first, then PR last served, 1 slot per author).

    `prs` is the open PR listing when the caller already read it (main reads it first to size the wait)."""
    current_time = now or datetime.now(timezone.utc)
    if prs is None:
        if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
            return _skip_for_rate_limit_reserve(remaining, rate_limit_reserve, stage="before listing open PRs")
        prs = api.list_open_prs()
    if not isinstance(prs, list):
        raise SweepError("unexpected pull requests listing response")

    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(count_open_non_draft(prs))

    if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
        return _skip_for_rate_limit_reserve(
            remaining, rate_limit_reserve, stage="after listing open PRs", inspected=len(prs)
        )

    working_state = _empty_sweep_state() if state is None else _normalize_sweep_state(state)
    initial_snapshot = json.dumps(working_state, sort_keys=True, separators=(",", ":"))
    prs_state: dict[str, dict[str, Any]] = working_state["prs"]
    stale_main_state: dict[str, dict[str, Any]] = dict(working_state.get("stale_main") or {})

    dispatched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    effective_max_dispatches: int | None = max_dispatches
    dispatch_capped = False
    open_pr_numbers: set[int] = set()
    cache_hits = 0
    cache_misses = 0

    for pr in prs:
        if not isinstance(pr, dict):
            continue
        pr_number = pr.get("number")
        valid_number = not isinstance(pr_number, bool) and isinstance(pr_number, int) and pr_number > 0
        if valid_number:
            open_pr_numbers.add(pr_number)
        if pr.get("state") != "open":
            if valid_number:
                prs_state.pop(str(pr_number), None)
            skipped.append({"pr_number": pr_number, "reason": "not open"})
            continue
        if pr.get("draft"):
            if valid_number:
                prs_state.pop(str(pr_number), None)
            skipped.append({"pr_number": pr_number, "reason": "draft"})
            continue
        base = pr.get("base")
        if isinstance(base, dict) and base.get("ref") not in (None, "main"):
            if valid_number:
                prs_state.pop(str(pr_number), None)
            skipped.append({"pr_number": pr_number, "reason": "base is not main"})
            continue
        if _is_batch_merge_bot_pr(pr, getattr(api, "repo", None)):
            if valid_number:
                prs_state.pop(str(pr_number), None)
                stale_main_state.pop(str(pr_number), None)
            skipped.append({"pr_number": pr_number, "reason": "bot batch merge PR"})
            continue
        if not valid_number:
            skipped.append({"pr_number": pr_number, "reason": "invalid PR number"})
            continue
        head_sha = (pr.get("head") or {}).get("sha")
        if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
            prs_state.pop(str(pr_number), None)
            skipped.append({"pr_number": pr_number, "reason": "invalid head SHA"})
            continue

        body_hash = compute_body_hash(pr.get("body"))
        labels = _pr_labels(pr)
        cached_reason = _cached_skip_reason(prs_state, pr_number, head_sha, body_hash, labels)
        if cached_reason is not None:
            cache_hits += 1
            skipped.append({"pr_number": pr_number, "reason": cached_reason})
            continue
        cache_misses += 1

        if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
            state_changed = _commit_sweep_state(
                working_state, stale_main_state, initial_snapshot, state, dry_run=dry_run
            )
            return _skip_for_rate_limit_reserve(
                remaining,
                rate_limit_reserve,
                stage=f"before reading PR #{pr_number}",
                inspected=len(prs),
                skipped=skipped,
                errors=errors,
                cache_hits=cache_hits,
                cache_misses=cache_misses,
                state_changed=state_changed,
            )

        try:
            if hasattr(api, "set_paper_context"):
                api.set_paper_context(f"PR#{pr_number}")
            comments = api.list_issue_comments(pr_number)
            needs_gate, reason = evaluate_pr(pr, comments)
            if not needs_gate:
                outcome = "waiting_403" if reason == "waiting on contributor (merge 403)" else "up_to_date"
                prs_state[str(pr_number)] = {
                    "head_sha": head_sha,
                    "body_hash": body_hash,
                    "labels": labels,
                    "outcome": outcome,
                }
                skipped.append({"pr_number": pr_number, "reason": reason})
                continue

            if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
                state_changed = _commit_sweep_state(
                    working_state, stale_main_state, initial_snapshot, state, dry_run=dry_run
                )
                return _skip_for_rate_limit_reserve(
                    remaining,
                    rate_limit_reserve,
                    stage=f"before reading PR #{pr_number} files",
                    inspected=len(prs),
                    skipped=skipped,
                    errors=errors,
                    cache_hits=cache_hits,
                    cache_misses=cache_misses,
                    state_changed=state_changed,
                )

            files = api.list_pr_files(pr_number)
            if files and len(files) < 100 and not any(str(f.get("filename") or "").startswith("papers/") for f in files):
                prs_state[str(pr_number)] = {
                    "head_sha": head_sha,
                    "body_hash": body_hash,
                    "labels": labels,
                    "outcome": "tooling",
                }
                skipped.append({"pr_number": pr_number, "reason": "tooling PR (no papers/ paths)"})
                continue
        except SweepError as exc:
            prs_state.pop(str(pr_number), None)
            print(f"::warning::PR #{pr_number}: {exc}", file=sys.stderr)
            errors.append({"pr_number": pr_number, "error": str(exc)})
            skipped.append({"pr_number": pr_number, "reason": f"error: {exc}"})
            continue
        finally:
            if hasattr(api, "set_paper_context"):
                api.set_paper_context(None)

        prs_state.pop(str(pr_number), None)
        candidates.append(
            {
                "pr_number": pr_number,
                "head_sha": head_sha,
                "body_hash": body_hash,
                "reason": reason,
                "author_key": _author_key(pr),
                "labels": labels,
            }
        )

    if len(prs) < MAX_PR_PAGES * 100:
        for key in list(prs_state):
            if int(key) not in open_pr_numbers:
                del prs_state[key]
        for key in list(stale_main_state):
            if int(key) not in open_pr_numbers:
                del stale_main_state[key]

    state_changed = _commit_sweep_state(
        working_state, stale_main_state, initial_snapshot, state, dry_run=dry_run
    )

    if candidates:
        if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
            return _skip_for_rate_limit_reserve(
                remaining,
                rate_limit_reserve,
                stage="before checking active gate runs",
                inspected=len(prs),
                skipped=skipped,
                errors=errors,
                cache_hits=cache_hits,
                cache_misses=cache_misses,
                state_changed=state_changed,
            )

        current_main_sha: str | None = None
        if any(c["reason"] == "checker stale on main" for c in candidates):
            try:
                if hasattr(api, "get_main_sha"):
                    cand_sha = api.get_main_sha()
                    if isinstance(cand_sha, str) and SHA_RE.fullmatch(cand_sha):
                        current_main_sha = cand_sha
                elif hasattr(api, "get_ref"):
                    ref_obj = (api.get_ref("heads/main") or {}).get("object") or {}
                    cand_sha = ref_obj.get("sha")
                    if isinstance(cand_sha, str) and SHA_RE.fullmatch(cand_sha):
                        current_main_sha = cand_sha
                else:
                    cand_sha = getattr(api, "main_sha", None)
                    if isinstance(cand_sha, str) and SHA_RE.fullmatch(cand_sha):
                        current_main_sha = cand_sha
            except SweepError as exc:
                print(f"::warning::could not resolve current main SHA for stale_checker cap: {exc}", file=sys.stderr)

        try:
            active_runs = _ensure_runs_list(api.list_active_workflow_runs(), "active workflow runs")
        except ActiveRunCapReached as exc:
            print(f"::warning::{exc}; dispatching nothing in this sweep", file=sys.stderr)
            return {
                "inspected": len(prs),
                "dispatched": [],
                "skipped": skipped,
                "errors": errors,
                "dispatch_capped": True,
                "effective_max_dispatches": 0,
                "active_run_cap_reached": True,
                "cache_hits": cache_hits,
                "cache_misses": cache_misses,
                "state_changed": state_changed,
            }
        if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
            return _skip_for_rate_limit_reserve(
                remaining,
                rate_limit_reserve,
                stage="after checking active gate runs",
                inspected=len(prs),
                skipped=skipped,
                errors=errors,
                cache_hits=cache_hits,
                cache_misses=cache_misses,
                state_changed=state_changed,
            )
        cutoff = current_time - timedelta(hours=window_hours)
        dispatch_runs = _ensure_runs_list(api.list_dispatch_workflow_runs(cutoff), "dispatch workflow runs")
        if (remaining := _below_rate_limit_reserve(api, rate_limit_reserve)) is not None:
            return _skip_for_rate_limit_reserve(
                remaining,
                rate_limit_reserve,
                stage="before dispatching gate runs",
                inspected=len(prs),
                skipped=skipped,
                errors=errors,
                cache_hits=cache_hits,
                cache_misses=cache_misses,
                state_changed=state_changed,
            )
        if effective_max_dispatches is None:
            effective_max_dispatches = (
                DEFAULT_MAX_DISPATCHES_IDLE if not active_runs else DEFAULT_MAX_DISPATCHES_ACTIVE
            )

        pr_last, author_last = _last_dispatch(dispatch_runs)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        candidates.sort(
            key=lambda c: (
                author_last.get(c["author_key"], epoch),
                pr_last.get(c["pr_number"], epoch),
                c["pr_number"],
            )
        )

        active_by_author = _active_gates_by_author(active_runs, _author_by_pr(prs), _author_by_login(prs))
        failing_or_draft_by_author = _failing_or_draft_prs_by_author(prs, getattr(api, "repo", None))
        dispatched_by_author: dict[str, int] = {}
        deferred: list[dict[str, Any]] = []

        def _dispatch(cand: dict[str, Any]) -> bool:
            try:
                if hasattr(api, "set_paper_context"):
                    api.set_paper_context(f"PR#{cand['pr_number']}")
                if not dry_run:
                    api.dispatch_paper_gate(
                        cand["pr_number"], cand["head_sha"], cand["body_hash"], author_key=cand["author_key"]
                    )
            except SweepError as exc:
                print(f"::warning::PR #{cand['pr_number']}: {exc}", file=sys.stderr)
                errors.append({"pr_number": cand["pr_number"], "error": str(exc)})
                skipped.append({"pr_number": cand["pr_number"], "reason": f"error: {exc}"})
                return False
            finally:
                if hasattr(api, "set_paper_context"):
                    api.set_paper_context(None)
            if cand["reason"] == "checker stale on main" and not dry_run:
                pr_key = str(cand["pr_number"])
                prev_stale = stale_main_state.get(pr_key)
                prev_ts = (
                    list(prev_stale.get("stale_dispatch_timestamps") or [])
                    if isinstance(prev_stale, dict) and prev_stale.get("head_sha") == cand["head_sha"]
                    else []
                )
                recent_ts = [
                    ts for ts in prev_ts
                    if (parsed_ts := parse_iso8601(ts)) is not None and parsed_ts >= cutoff
                ]
                recent_ts.append(current_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                stale_main_state[pr_key] = {
                    "head_sha": cand["head_sha"],
                    "last_stale_main_sha": current_main_sha or ("0" * 40),
                    "stale_dispatch_timestamps": recent_ts[-20:],
                }
            author = cand["author_key"]
            dispatched_by_author[author] = dispatched_by_author.get(author, 0) + 1
            dispatched.append(
                {
                    "pr_number": cand["pr_number"],
                    "head_sha": cand["head_sha"],
                    "body_hash": cand["body_hash"],
                    "author_key": author,
                    "reason": cand["reason"],
                    "dry_run": dry_run,
                }
            )
            return True

        def _holds(author: str) -> int:
            return active_by_author.get(author, 0) + dispatched_by_author.get(author, 0)

        for cand in candidates:
            is_stale_cand = cand["reason"] == "checker stale on main"
            stale_entry = stale_main_state.get(str(cand["pr_number"]))
            stale_credit = 0
            if isinstance(stale_entry, dict) and stale_entry.get("head_sha") == cand["head_sha"]:
                if is_stale_cand:
                    if current_main_sha is None or stale_entry.get("last_stale_main_sha") == current_main_sha:
                        skipped.append(
                            {
                                "pr_number": cand["pr_number"],
                                "reason": f"stale_checker already re-gated for main {(current_main_sha or stale_entry['last_stale_main_sha'])[:12]}",
                            }
                        )
                        continue
                else:
                    stale_credit = sum(
                        1
                        for ts in (stale_entry.get("stale_dispatch_timestamps") or [])
                        if (parsed_ts := parse_iso8601(ts)) is not None and parsed_ts >= cutoff
                    )

            guard_reason = _pr_run_guard(
                cand["pr_number"],
                cand["head_sha"],
                cand["body_hash"],
                active_runs,
                dispatch_runs,
                now=current_time,
                max_reruns_per_key=max_reruns_per_key,
                max_reruns_per_sha=max_reruns_per_sha,
                window_hours=window_hours,
                ignore_rerun_caps=is_stale_cand,
                stale_dispatch_credit=stale_credit,
            )
            if guard_reason is not None:
                skipped.append({"pr_number": cand["pr_number"], "reason": guard_reason})
                continue

            if len(dispatched) >= effective_max_dispatches:
                dispatch_capped = True
                skipped.append({"pr_number": cand["pr_number"], "reason": "dispatch cap reached"})
                continue

            if _holds(cand["author_key"]) >= max_concurrent_per_author:
                skipped.append({"pr_number": cand["pr_number"], "reason": "author at concurrent gate cap"})
                continue

            if cand["reason"] == "backpressure" or BACKPRESSURE_LABEL in {lb.casefold() for lb in cand.get("labels") or ()}:
                other_failing = failing_or_draft_by_author.get(cand["author_key"], set()) - {cand["pr_number"]}
                if len(other_failing) >= MAX_OPEN_FAILING_OR_DRAFT_PRS:
                    skipped.append({"pr_number": cand["pr_number"], "reason": "author at open failing/draft PR cap"})
                    continue

            if dispatched_by_author.get(cand["author_key"]):
                skipped.append({"pr_number": cand["pr_number"], "reason": "author already dispatched this sweep"})
                deferred.append(cand)
                continue

            _dispatch(cand)

        # Second pass: every author has had a first slot, so spare global slots go to authors still under their cap.
        for cand in deferred:
            if len(dispatched) >= effective_max_dispatches:
                break
            if cand["author_key"] == NO_AUTHOR_KEY or _holds(cand["author_key"]) >= max_concurrent_per_author:
                continue
            if _dispatch(cand):
                skipped.remove({"pr_number": cand["pr_number"], "reason": "author already dispatched this sweep"})

        state_changed = _commit_sweep_state(
            working_state, stale_main_state, initial_snapshot, state, dry_run=dry_run
        )

    return {
        "inspected": len(prs),
        "dispatched": dispatched,
        "skipped": skipped,
        "errors": errors,
        "dispatch_capped": dispatch_capped,
        "effective_max_dispatches": effective_max_dispatches,
        "skipped_rate_limit_reserve": False,
        "rate_limit_remaining": _core_rate_limit_remaining(api),
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "state_changed": state_changed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sweep_paper_gate.py")
    parser.add_argument("--repo", default=os.environ.get("GH_REPO") or DEFAULT_REPO)
    parser.add_argument("--max-dispatches", type=int, default=None)
    parser.add_argument("--max-reruns-per-key", type=int, default=MAX_RERUNS_PER_KEY)
    parser.add_argument("--max-reruns-per-sha", type=int, default=MAX_RERUNS_PER_SHA)
    parser.add_argument("--window-hours", type=int, default=CAP_WINDOW_HOURS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--github-output", default=None)
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN")
    read_token = os.environ.get("GITHUB_READ_TOKEN") or None
    api: Any = None
    state_path = Path(args.state_file) if args.state_file else None
    state = load_sweep_state(state_path) if state_path is not None else None
    try:
        api = (
            SweepGitHubAPI(args.repo, token=token, read_token=read_token)
            if read_token
            else SweepGitHubAPI(args.repo, token=token)
        )
        prs = None if _below_rate_limit_reserve(api) is not None else api.list_open_prs()
        run_id = os.environ.get("GITHUB_RUN_ID")
        if run_id and prs is not None and _below_rate_limit_reserve(api) is None:
            min_interval_s = sweep_interval_s(count_sweep_backoff_prs(prs, state))
            if min_interval_s > 0:
                waited = wait_for_min_interval(
                    api, validate_positive_int(run_id, "GITHUB_RUN_ID"),
                    sleep=time.sleep, now_fn=lambda: datetime.now(timezone.utc),
                    min_interval_s=min_interval_s,
                )
                if waited > 0 and _below_rate_limit_reserve(api) is None:
                    prs = api.list_open_prs()
        max_disp = validate_positive_int(args.max_dispatches, "max_dispatches") if args.max_dispatches is not None else None
        summary = run_sweep(
            api,
            max_dispatches=max_disp,
            max_reruns_per_key=validate_positive_int(args.max_reruns_per_key, "max_reruns_per_key"),
            max_reruns_per_sha=validate_positive_int(args.max_reruns_per_sha, "max_reruns_per_sha"),
            window_hours=validate_positive_int(args.window_hours, "window_hours"),
            dry_run=args.dry_run,
            prs=prs,
            state=state,
        )
    except SweepError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    finally:
        tracker = getattr(api, "tracker", None) if api is not None else None
        if tracker is not None and (args.metrics_out or os.environ.get("GITHUB_STEP_SUMMARY")):
            flush_tracker_outputs(tracker, metrics_out=args.metrics_out)

    state_changed = bool(summary.get("state_changed")) and not args.dry_run
    if state_path is not None and state is not None and state_changed:
        save_sweep_state(state_path, state)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"state_changed={'true' if state_changed else 'false'}\n")

    print(json.dumps(summary, indent=2))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
