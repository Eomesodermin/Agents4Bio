"""KAN-316: non-blocking staged file hashing refuses FIFOs, symlinks, and non-regular files."""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import sys
import time

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import data_fetch  # noqa: E402
from a4b.data_fetch import (  # noqa: E402
    DataFetchError,
    UnsafeZipMemberError,
    _sha256_regular_file,
    fetch_manifest_archive_members,
)


def _open_fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_sha256_regular_file_refuses_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "staged.tsv"
    os.mkfifo(fifo)

    fd_before = _open_fd_count()
    t0 = time.monotonic()
    with pytest.raises(UnsafeZipMemberError, match="non-regular") as exc_info:
        _sha256_regular_file(fifo)
    elapsed = time.monotonic() - t0
    assert isinstance(exc_info.value, DataFetchError)
    assert elapsed < 0.5
    assert _open_fd_count() == fd_before


def test_fetch_manifest_archive_members_refuses_staged_fifo_fast(tmp_path: Path) -> None:
    ds = tmp_path / "ds"
    ds.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()

    payload = b"col1\tcol2\n1\t2\n"
    manifest = {
        "sources": [
            {
                "kind": "remote_archive_member",
                "url": "https://example.org/archive.zip",
                "archive_member": "m.tsv",
                "local_name": "m.tsv",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "bytes": len(payload),
            }
        ]
    }
    (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    staged_fifo = staging / "m.tsv"
    os.mkfifo(staged_fifo)

    fd_before = _open_fd_count()
    t0 = time.monotonic()
    with pytest.raises(UnsafeZipMemberError, match="non-regular") as exc_info:
        fetch_manifest_archive_members(ds, staging)
    elapsed = time.monotonic() - t0
    assert isinstance(exc_info.value, DataFetchError)
    assert elapsed < 0.5
    assert _open_fd_count() == fd_before


def test_sha256_regular_file_open_flags_include_nonblock_and_nofollow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(b"abc")
    seen_flags: list[int] = []
    real_open = os.open

    def spy_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        seen_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(data_fetch.os, "open", spy_open)
    digest, nbytes = _sha256_regular_file(target)
    assert digest == hashlib.sha256(b"abc").hexdigest()
    assert nbytes == 3
    assert len(seen_flags) == 1
    expected_mask = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    assert (seen_flags[0] & expected_mask) == expected_mask


def test_sha256_regular_file_refuses_symlinks_dirs_missing_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_file = tmp_path / "real.tsv"
    real_file.write_bytes(b"hello\n")

    sym_file = tmp_path / "sym.tsv"
    sym_file.symlink_to(real_file)
    with pytest.raises(UnsafeZipMemberError, match="symlink"):
        _sha256_regular_file(sym_file)

    dangling = tmp_path / "dangling.tsv"
    dangling.symlink_to(tmp_path / "absent.tsv")
    with pytest.raises(UnsafeZipMemberError, match="symlink"):
        _sha256_regular_file(dangling)

    def raise_eloop(*_args: object, **_kwargs: object) -> int:
        raise OSError(errno.ELOOP, "Too many levels of symbolic links")

    monkeypatch.setattr(data_fetch.os, "open", raise_eloop)
    with pytest.raises(UnsafeZipMemberError, match="symlink"):
        _sha256_regular_file(real_file)
    monkeypatch.undo()

    subdir = tmp_path / "subdir"
    subdir.mkdir()
    fd_before = _open_fd_count()
    with pytest.raises(UnsafeZipMemberError, match="non-regular"):
        _sha256_regular_file(subdir)
    assert _open_fd_count() == fd_before

    missing = tmp_path / "does_not_exist.tsv"
    with pytest.raises(DataFetchError, match="Cannot open staged file"):
        _sha256_regular_file(missing)

    oversized = tmp_path / "big.tsv"
    oversized.write_bytes(b"X" * 64)
    fd_before = _open_fd_count()
    with pytest.raises(UnsafeZipMemberError, match="exceeds cap"):
        _sha256_regular_file(oversized, max_bytes=32)
    assert _open_fd_count() == fd_before


def test_sha256_regular_file_hashes_normal_files_identically(tmp_path: Path) -> None:
    for idx, payload in enumerate((b"", b"gene\tcount\nA\t1\n", b"Z" * (1_500_000 + 17))):
        fpath = tmp_path / f"file_{idx}.bin"
        fpath.write_bytes(payload)
        fd_before = _open_fd_count()
        digest, nbytes = _sha256_regular_file(fpath)
        assert digest == hashlib.sha256(payload).hexdigest()
        assert nbytes == len(payload)
        assert _open_fd_count() == fd_before

    ds = tmp_path / "ds_ok"
    ds.mkdir()
    staging = tmp_path / "staging_ok"
    staging.mkdir()
    staged_payload = b"id\tval\nG1\t42\n"
    (staging / "ok.tsv").write_bytes(staged_payload)
    manifest = {
        "sources": [
            {
                "kind": "remote_archive_member",
                "url": "https://example.org/archive.zip",
                "archive_member": "ok.tsv",
                "local_name": "ok.tsv",
                "sha256": hashlib.sha256(staged_payload).hexdigest(),
                "bytes": len(staged_payload),
            }
        ]
    }
    (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    rows = fetch_manifest_archive_members(ds, staging)
    assert len(rows) == 1
    assert rows[0]["status"] == "already_staged"
    assert rows[0]["sha256"] == hashlib.sha256(staged_payload).hexdigest()
    assert rows[0]["bytes"] == len(staged_payload)
