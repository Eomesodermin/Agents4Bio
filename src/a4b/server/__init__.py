"""Phase 0 server: FastAPI + uvicorn + Starlette StaticFiles serving `site/` and `GET /health`."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys
from typing import Any
import urllib.parse

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send
import uvicorn

from a4b._sqlite import sqlite3

_LOGGER = logging.getLogger(__name__)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def read_health_payload(db_path: Path) -> dict[str, Any]:
    """Read SQLite metadata and counts from `a4b_map.sqlite` in immutable read-only mode."""
    resolved = db_path.resolve(strict=True)
    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM meta").fetchall()
        if len(rows) != 1:
            raise ValueError(f"expected 1 row in meta table, got {len(rows)}")
        row = rows[0]
        claims_cols = conn.execute("PRAGMA table_info(claims)").fetchall()
        if not claims_cols:
            raise ValueError("missing claims table in a4b_map.sqlite")
        if any(str(col[1]).lower() == "quote" for col in claims_cols):
            raise ValueError("claims table must not contain a quote column")
        keys = set(row.keys())
        return {
            "status": "ok",
            "build_commit": str(row["build_commit"]),
            "built_at": str(row["built_at"]),
            "counts": {
                "papers": int(row["paper_count"]),
                "claims": int(row["claim_count"]),
                "nodes": int(row["node_count"]),
                "links": int(row["link_count"]),
                "edges": int(row["edge_count"]) if "edge_count" in keys else 0,
                "single_claim_links": int(row["single_claim_link_count"]) if "single_claim_link_count" in keys else 0,
                "method_performance_claims": (
                    int(row["method_performance_claim_count"]) if "method_performance_claim_count" in keys else 0
                ),
                "open_targets_rows": int(row["open_targets_row_count"]) if "open_targets_row_count" in keys else 0,
            },
        }
    finally:
        conn.close()


def read_deploy_status(status_file: Path | None) -> dict[str, str | None]:
    """Read deploy status fields from `status.json`.

    Missing status file returns `None` fields for local development; present but
    corrupt or symlinked status files fail loudly.
    """
    if status_file is None:
        return {"deployed_at": None, "last_deploy_result": None, "last_deploy_at": None}
    if status_file.is_symlink():
        raise ValueError(f"status file must not be a symlink: {status_file}")
    if not status_file.exists():
        return {"deployed_at": None, "last_deploy_result": None, "last_deploy_at": None}
    if not status_file.is_file():
        raise ValueError(f"status path is not a regular file: {status_file}")

    raw = status_file.read_text(encoding="utf-8")
    doc = json.loads(raw, parse_constant=_reject_json_constant)
    if not isinstance(doc, dict):
        raise ValueError("status.json must be a JSON object")

    result: dict[str, str | None] = {}
    for field in ("deployed_at", "last_deploy_result", "last_deploy_at"):
        val = doc.get(field)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"status.json field {field!r} must be a string or null")
        result[field] = val
    return result


def validate_bundle_dir(bundle_dir: str | Path) -> tuple[Path, Path]:
    """Validate `<bundle>/site/` and `<bundle>/map/a4b_map.sqlite` and return resolved paths."""
    bundle = Path(bundle_dir)
    if not bundle.exists() or not bundle.is_dir():
        raise FileNotFoundError(f"bundle directory not found: {bundle}")

    site_dir = bundle / "site"
    map_dir = bundle / "map"
    if site_dir.is_symlink() or not site_dir.is_dir():
        raise ValueError(f"bundle missing site/ directory (or is symlink): {site_dir}")
    if map_dir.is_symlink() or not map_dir.is_dir():
        raise ValueError(f"bundle missing map/ directory (or is symlink): {map_dir}")

    index_path = site_dir / "index.html"
    if index_path.is_symlink() or not index_path.is_file() or index_path.stat().st_size <= 0:
        raise ValueError(f"bundle missing non-empty regular site/index.html: {index_path}")

    db_path = map_dir / "a4b_map.sqlite"
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError(f"bundle missing regular map/a4b_map.sqlite: {db_path}")

    read_health_payload(db_path)
    return site_dir.resolve(strict=True), db_path.resolve(strict=True)


def _canonical_redirect_location(raw_location: str) -> str:
    """Normalize a same-origin redirect location to a single leading slash."""
    parsed = urllib.parse.urlsplit(raw_location)
    path_part = parsed.path or "/"
    parts = [p for p in urllib.parse.unquote(path_part).split("/") if p]
    canonical_path = "/" + "/".join(urllib.parse.quote(p, safe="") for p in parts)
    if path_part.endswith("/") and canonical_path != "/":
        canonical_path += "/"
    if parsed.query:
        return f"{canonical_path}?{parsed.query}"
    return canonical_path


class _PathAndMethodGuardMiddleware:
    """ASGI middleware enforcing method, path, trailing-slash, and header hygiene."""

    def __init__(self, app: ASGIApp, *, site_dir: Path) -> None:
        self.app = app
        self.site_dir = site_dir

    async def _send_json(
        self,
        send: Send,
        *,
        status: int,
        payload: dict[str, Any],
        head_only: bool = False,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        body = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if head_only else body})

    def _inspect_path(self, scope: Scope) -> tuple[str, str | None]:
        """Validate ASGI `raw_path` and `path`. Returns `(status_tag, redirect_location)`."""
        raw_bytes = scope.get("raw_path")
        raw_target = raw_bytes.decode("latin-1") if isinstance(raw_bytes, (bytes, bytearray)) else ""
        path_str = str(scope.get("path") or "")

        for candidate in (raw_target, path_str):
            if not candidate:
                continue
            parsed = urllib.parse.urlsplit(candidate)
            if (
                parsed.scheme
                or parsed.netloc
                or candidate.startswith("//")
                or parsed.path.startswith("//")
                or "//" in parsed.path
            ):
                return "bad_request", None
            if "\x00" in candidate or "\\" in candidate:
                return "bad_request", None
            unquoted = urllib.parse.unquote(parsed.path)
            if (
                "\x00" in unquoted
                or "\\" in unquoted
                or not unquoted.startswith("/")
                or unquoted.startswith("//")
                or "//" in unquoted
            ):
                return "bad_request", None

        if not path_str.startswith("/"):
            return "bad_request", None

        raw_parts = [p for p in path_str.split("/") if p]
        if any(p in {".", ".."} for p in raw_parts):
            return "forbidden", None

        cur = self.site_dir
        for part in raw_parts:
            cur = cur / part
            if cur.is_symlink():
                return "forbidden", None
            try:
                resolved_cur = cur.resolve(strict=True)
            except OSError:
                return "pass", None
            if resolved_cur == self.site_dir or not resolved_cur.is_relative_to(self.site_dir):
                return "forbidden", None

        if raw_parts and path_str != "/health":
            if cur.is_file() and path_str.endswith("/"):
                return "not_found", None
            if cur.is_dir() and not path_str.endswith("/"):
                idx = cur / "index.html"
                if idx.is_symlink() or not idx.is_file():
                    return "not_found", None
                canonical = "/" + "/".join(urllib.parse.quote(p, safe="") for p in raw_parts) + "/"
                qs_bytes = scope.get("query_string") or b""
                if isinstance(qs_bytes, (bytes, bytearray)) and qs_bytes:
                    qs_str = bytes(qs_bytes).decode("latin-1")
                    if not qs_str.isascii() or "\r" in qs_str or "\n" in qs_str or "\x00" in qs_str:
                        return "bad_request", None
                    canonical = f"{canonical}?{qs_str}"
                return "redirect", canonical

        return "pass", None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "").upper()
        head_only = method == "HEAD"
        if method not in {"GET", "HEAD"}:
            await self._send_json(
                send,
                status=405,
                payload={"error": "method not allowed"},
                extra_headers=[(b"allow", b"GET, HEAD")],
            )
            return

        verdict, redirect_loc = self._inspect_path(scope)
        if verdict == "bad_request":
            await self._send_json(send, status=400, payload={"error": "bad request"}, head_only=head_only)
            return
        if verdict == "forbidden":
            await self._send_json(send, status=403, payload={"error": "forbidden path"}, head_only=head_only)
            return
        if verdict == "not_found":
            await self._send_json(send, status=404, payload={"error": "not found"}, head_only=head_only)
            return
        if verdict == "redirect" and redirect_loc is not None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [
                        (b"location", redirect_loc.encode("ascii")),
                        (b"content-length", b"0"),
                        (b"x-content-type-options", b"nosniff"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        response_started = False

        async def wrapped_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                raw_headers = list(message.get("headers") or [])
                has_nosniff = any(k.lower() == b"x-content-type-options" for k, _ in raw_headers)
                if status_code in {301, 302, 303, 307, 308}:
                    fixed_headers: list[tuple[bytes, bytes]] = []
                    for k, v in raw_headers:
                        if k.lower() == b"location":
                            loc_str = v.decode("latin-1")
                            fixed_loc = _canonical_redirect_location(loc_str)
                            fixed_headers.append((k, fixed_loc.encode("ascii")))
                        else:
                            fixed_headers.append((k, v))
                    raw_headers = fixed_headers
                if not has_nosniff:
                    raw_headers.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": raw_headers}
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        except Exception:
            if not response_started:
                await self._send_json(
                    send,
                    status=500,
                    payload={"error": "internal server error"},
                    head_only=head_only,
                )
            else:
                _LOGGER.exception("unhandled exception after ASGI response started")


def create_app(bundle_dir: str | Path, *, status_file: str | Path | None = None) -> ASGIApp:
    """Validate `bundle_dir` and return the configured FastAPI/Starlette ASGI app."""
    site_dir, db_path = validate_bundle_dir(bundle_dir)
    status_path = Path(status_file) if status_file is not None else None

    fastapi_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @fastapi_app.api_route("/health", methods=["GET", "HEAD"])
    def health() -> JSONResponse:
        try:
            payload = read_health_payload(db_path)
            deploy_info = read_deploy_status(status_path)
        except Exception:
            return JSONResponse(
                status_code=500,
                content={"error": "health check failed"},
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-A4B-Server": "1"},
            )
        return JSONResponse(
            status_code=200,
            content={**payload, **deploy_info},
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-A4B-Server": "1"},
        )

    fastapi_app.mount("/", StaticFiles(directory=site_dir, html=True, follow_symlink=False), name="site")
    return _PathAndMethodGuardMiddleware(fastapi_app, site_dir=site_dir)


ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve a site bundle (site/ and /health) with FastAPI and uvicorn.")
    parser.add_argument("--bundle", required=True, help="Bundle directory containing site/ and map/")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8090, help="Bind port (default: 8090)")
    parser.add_argument("--status-file", default=None, help="Optional path to deploy status.json")
    parser.add_argument(
        "--limit-concurrency",
        type=int,
        default=64,
        help="Maximum concurrent HTTP connections passed to uvicorn (default: 64)",
    )
    args = parser.parse_args(argv)

    try:
        if args.host not in ALLOWED_BIND_HOSTS:
            raise ValueError(
                f"refusing non-loopback --host {args.host!r}; only 127.0.0.1, ::1, or localhost is allowed"
            )
        if not (1 <= args.port <= 65535):
            raise ValueError(f"port must be in 1..65535, got {args.port}")
        if args.limit_concurrency < 1:
            raise ValueError(f"limit-concurrency must be >= 1, got {args.limit_concurrency}")
        app = create_app(args.bundle, status_file=args.status_file)
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            limit_concurrency=args.limit_concurrency,
            access_log=False,
        )
    except Exception as exc:
        print(f"a4b.server error: {exc}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "create_app",
    "main",
    "read_deploy_status",
    "read_health_payload",
    "validate_bundle_dir",
]
