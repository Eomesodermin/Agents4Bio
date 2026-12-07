"""The content hash of a claims.yaml: sha256 of the canonical form of its parsed value.

Comments, whitespace, quoting and mapping key order do not change it; types, values and list order do. It decides when a
review of the claims is out of date. The merge gate (scripts/ci_paper_gate.py) keeps its own copy, and a test holds the
two equal. This module imports only PyYAML so that the desk feed can use it."""

from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any

import yaml

from a4b.yaml_bounds import BoundedSafeLoader


class ClaimsHashError(ValueError):
    """The claims.yaml bytes do not parse to a value that can be hashed."""


def _canonical(obj: Any) -> str:
    """A deterministic text for a parsed YAML value: types are kept apart (1, 1.0, "1" and true all differ), mapping keys
    are sorted, and list order counts."""
    if obj is None:
        return "n"
    if isinstance(obj, bool):
        return f"b{int(obj)}"
    if isinstance(obj, int):
        return f"i{obj:x}"
    if isinstance(obj, float):
        return f"f{obj!r}"
    if isinstance(obj, str):
        return "s" + json.dumps(obj, ensure_ascii=True)
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return f"t{type(obj).__name__}:{obj.isoformat()}"
    if isinstance(obj, bytes):
        return "x" + obj.hex()
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_canonical(v) for v in obj) + "]"
    if isinstance(obj, (set, frozenset)):
        return "<" + ",".join(sorted(_canonical(v) for v in obj)) + ">"
    if isinstance(obj, dict):
        return "{" + ",".join(sorted(f"{_canonical(k)}:{_canonical(v)}" for k, v in obj.items())) + "}"
    raise ClaimsHashError(f"cannot canonicalise a {type(obj).__name__}")


def claims_content_sha256(raw: bytes) -> str:
    """The content hash of claims.yaml bytes. Raises ClaimsHashError when they do not parse."""
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
        return hashlib.sha256(_canonical(doc).encode("utf-8")).hexdigest()
    except ClaimsHashError:
        raise
    except Exception as exc:
        raise ClaimsHashError(f"claims.yaml cannot be parsed for its content hash: {type(exc).__name__}: {exc}") from exc
