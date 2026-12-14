"""Isolated subprocess entrypoint for executing declarative `dataset_spec.yaml` specs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import traceback
from typing import Any


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: _spec_runner.py <src_dir> <spec_input_json> <ipc_dir>", file=sys.stderr)
        return 2

    src_dir, spec_input_str, ipc_dir_str = argv[1:4]
    sys.argv = [argv[0]]
    if src_dir and src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    from a4b._adapter_runner import _serialize_frame, _write_meta

    ipc_dir = Path(ipc_dir_str)
    try:
        ipc_st = os.lstat(ipc_dir)
    except OSError as exc:
        print(f"Invalid IPC directory {ipc_dir}: {exc}", file=sys.stderr)
        return 2
    if stat.S_ISLNK(ipc_st.st_mode) or not stat.S_ISDIR(ipc_st.st_mode):
        print(f"Invalid IPC directory: {ipc_dir}", file=sys.stderr)
        return 2

    try:
        import pandas as pd
        import pyarrow as pa
        import pyarrow.parquet as pq
    except (MemoryError, ImportError) as exc:
        import importlib.util

        tb = traceback.format_exc()
        is_oom = (
            isinstance(exc, MemoryError)
            or any(m in tb for m in ("MemoryError", "Cannot allocate memory", "failed to map segment", "bad_alloc"))
            or (
                importlib.util.find_spec("pandas") is not None
                and importlib.util.find_spec("pyarrow") is not None
            )
        )
        err_type = "oom" if is_oom else "startup_error"
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": err_type, "error": f"{type(exc).__name__}: {exc}"})
        except (OSError, MemoryError):
            pass
        print(tb, file=sys.stderr, end="")
        return 1

    try:
        payload = json.loads(Path(spec_input_str).read_text(encoding="utf-8"))
        from a4b.dataset_spec import DatasetSpecError, _execute_dataset_spec_in_process

        os.environ["_A4B_INSIDE_SPEC_RUNNER"] = "1"
        samples_df, matrix_df, exclusions = _execute_dataset_spec_in_process(
            payload["dataset_dir"],
            payload["input_dir"],
            payload["manifest"],
            repo_root=Path(payload["repo_root"]) if payload.get("repo_root") else None,
            max_raw_bytes=payload.get("max_raw_bytes"),
            max_decompressed_bytes=int(payload["max_decompressed_bytes"]),
        )
        samples_meta = _serialize_frame(samples_df, ipc_dir / "samples.parquet", "_a4b_s_idx", pq, pa, pd)
        matrix_meta = _serialize_frame(matrix_df, ipc_dir / "matrix.parquet", "_a4b_m_idx", pq, pa, pd)
        excl_tmp = ipc_dir / "exclusions.json.tmp"
        excl_final = ipc_dir / "exclusions.json"
        excl_tmp.write_text(json.dumps(exclusions), encoding="utf-8")
        os.replace(excl_tmp, excl_final)
        _write_meta(
            ipc_dir,
            {
                "ok": True,
                "samples": samples_meta,
                "matrix": matrix_meta,
                "exclusions_file": "exclusions.json",
            },
        )
        return 0
    except MemoryError as exc:
        tb = traceback.format_exc()
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": "oom", "error": f"MemoryError: {exc}"})
        except (OSError, MemoryError):
            pass
        print(tb, file=sys.stderr, end="")
        return 1
    except DatasetSpecError as exc:
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": "dataset_spec", "error": str(exc)})
        except OSError:
            pass
        return 1
    except Exception as exc:
        tb = traceback.format_exc()
        err_type = "oom" if any(m in tb for m in ("MemoryError", "Cannot allocate memory", "std::bad_alloc")) else "exit_error"
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": err_type, "error": f"{type(exc).__name__}: {exc}"})
        except (OSError, MemoryError):
            pass
        print(tb, file=sys.stderr, end="")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
