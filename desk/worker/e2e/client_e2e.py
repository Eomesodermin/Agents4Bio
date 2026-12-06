"""Drives the Worker under `wrangler dev --local` (real workerd, local D1) with the real Python desk client.

Run from desk/worker with Node on PATH and the repository's src on PYTHONPATH:
    PYTHONPATH=../../src python e2e/client_e2e.py
Nothing here reaches Cloudflare or GitHub. The enrolment calls (challenge, verify) need GitHub and are covered by
the vitest suite; here a key is seeded straight into the local database.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from types import SimpleNamespace

from a4b import desk_client

WORKER = Path(__file__).resolve().parents[1]
KEY = "ab" * 32
NOW = int(time.time())


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wrangler(env, *args, **kw):
    return subprocess.run(["npx", "--no-install", "wrangler", *args], cwd=WORKER, env=env, check=True,
                          capture_output=True, text=True, timeout=180, **kw)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        env = {**os.environ, "XDG_CONFIG_HOME": str(tmp / "cfg"), "WRANGLER_SEND_METRICS": "false", "CI": "1",
               "WRANGLER_LOG_PATH": str(tmp / "logs")}
        state = ["--persist-to", str(tmp / "state")]
        wrangler(env, "d1", "migrations", "apply", "a4b-desk", "--local", *state)
        key_hash = hashlib.sha256(KEY.encode()).hexdigest()
        seed = tmp / "seed.sql"
        seed.write_text(
            f"INSERT INTO accounts VALUES (1, 'tester', {NOW - 400 * 86400}, 0);\n"
            f"INSERT INTO keys VALUES ('{key_hash}', 1, 'lease', {NOW}, {NOW + 86400});\n"
            "INSERT INTO papers VALUES ('PMC9000001', 'A first paper', 'general', NULL, 'starter', 1, 'queued');\n"
            "INSERT INTO papers VALUES ('PMC9000002', 'A second paper', 'general', NULL, 'starter', 2, 'queued');\n")
        wrangler(env, "d1", "execute", "a4b-desk", "--local", *state, "--file", str(seed))
        port = free_port()
        server = subprocess.Popen(
            ["npx", "--no-install", "wrangler", "dev", "--local", "--port", str(port), "--ip", "127.0.0.1", *state,
             "--var", "CHALLENGE_SECRET:" + "e2e-secret-" * 4, "--var", "GITHUB_READ_TOKEN:e2e-token",
             "--var", "GITHUB_REPO:owner/repo"],
            cwd=WORKER, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            origin = f"http://127.0.0.1:{port}"
            for _ in range(120):
                try:
                    urllib.request.urlopen(f"{origin}/v1/stats", timeout=2).read()
                    break
                except OSError:
                    time.sleep(1)
            else:
                raise RuntimeError("wrangler dev did not start")
            desk_client.DESK_ORIGIN = origin
            desk_client._ALLOWED_SCHEMES = ("http",)
            desk_client.KEY_FILE = tmp / "desk_key"
            desk_client._write_key(KEY, NOW + 86400)

            sets = {"starter": {}}
            first = desk_client.validate_next(desk_client._call("next", {"set": "starter"}, KEY), sets)
            assert first["paper"] == "PMC9000001" and first["set"] == "starter", first
            second = desk_client.validate_next(desk_client._call("next", {"set": "starter", "paper": "PMC9000002"}, KEY), sets)
            assert second["paper"] == "PMC9000002", second

            def run(command, **fields):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    assert command(SimpleNamespace(**fields)) == 0
                return out.getvalue()

            beat = run(desk_client.beat, lease_id=first["lease_id"], pr=None)
            assert "lease kept until" in beat and "pull request confirmed: no" in beat, beat
            assert run(desk_client.release, lease_id=first["lease_id"], reason="blocked") == "lease released\n"
            again = run(desk_client.beat, lease_id=first["lease_id"], pr=None)
            assert "not affected" in again, again
        finally:
            server.terminate()
            server.wait(timeout=30)
    print("client e2e: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
