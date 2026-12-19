"""KAN-60: isolated adapter execution with hpc/config.yaml wall-clock and memory limits."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import (
    DEFAULT_ADAPTER_MEMORY_GB,
    DEFAULT_ADAPTER_WALLTIME_MINUTES,
    MAX_ADAPTER_MEMORY_GB,
    MAX_ADAPTER_WALLTIME_MINUTES,
    AdapterConfigError,
    AdapterExecutionError,
    _execute_adapter,
    _read_ipc_frame,
    check_dataset_dir,
    hash_tables,
    load_adapter_limits,
    load_dataset_docs,
    load_dataset_tables,
    parse_dataset_to_tables,
)
from a4b.cli import main
from a4b.data_tables import check_data_entry
from a4b.models import run_dataset_models
from a4b.registry import Registry


def _make_repo_with_demo(tmp_path: Path, config_text: str | bytes | None = None) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema", "concepts", "signatures"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    ds = repo / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)
    if config_text is not None:
        hpc_dir = repo / "hpc"
        hpc_dir.mkdir()
        cfg = hpc_dir / "config.yaml"
        if isinstance(config_text, bytes):
            cfg.write_bytes(config_text)
        else:
            cfg.write_text(config_text, encoding="utf-8")
    return repo, ds


def _write_looping_adapter(ds: Path) -> None:
    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    while True:\n"
        "        pass\n",
        encoding="utf-8",
    )


def test_load_adapter_limits_defaults_when_absent(tmp_path: Path) -> None:
    repo, _ = _make_repo_with_demo(tmp_path)
    limits = load_adapter_limits(repo)
    assert limits.max_memory_gb == DEFAULT_ADAPTER_MEMORY_GB
    assert limits.max_walltime_minutes == DEFAULT_ADAPTER_WALLTIME_MINUTES
    assert limits.timeout_seconds == DEFAULT_ADAPTER_WALLTIME_MINUTES * 60.0
    assert limits.max_memory_bytes == int(DEFAULT_ADAPTER_MEMORY_GB * (1024**3))
    assert limits.source == "defaults"


def test_load_adapter_limits_reads_hpc_config(tmp_path: Path) -> None:
    cfg = yaml.safe_dump(
        {
            "hpc_paths": {"vectors_dir": "/tmp/v"},
            "limits": {"max_download_mb": 100, "max_memory_gb": 2.5, "max_walltime_minutes": 0.5},
        }
    )
    repo, _ = _make_repo_with_demo(tmp_path, config_text=cfg)
    limits = load_adapter_limits(repo)
    assert limits.max_memory_gb == 2.5
    assert limits.max_walltime_minutes == 0.5
    assert limits.timeout_seconds == 30.0
    assert limits.max_memory_bytes == int(2.5 * (1024**3))


def test_load_adapter_limits_without_limits_key_uses_defaults(tmp_path: Path) -> None:
    repo, _ = _make_repo_with_demo(tmp_path, config_text="hpc_paths:\n  vectors_dir: /tmp/v\n")
    limits = load_adapter_limits(repo)
    assert limits.max_memory_gb == DEFAULT_ADAPTER_MEMORY_GB
    assert limits.timeout_seconds == DEFAULT_ADAPTER_WALLTIME_MINUTES * 60.0


@pytest.mark.skipif(os.geteuid() == 0, reason="chmod 000 is bypassed by root")
def test_load_adapter_limits_unreadable_config_fails_loudly(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path, config_text="limits:\n  max_memory_gb: 2\n")
    cfg = repo / "hpc" / "config.yaml"
    cfg.chmod(0o000)
    try:
        with pytest.raises(AdapterConfigError, match="Unreadable or invalid"):
            load_adapter_limits(repo)
        with pytest.raises(AdapterConfigError, match="Unreadable or invalid"):
            check_dataset_dir(ds, repo_root=repo, execute_untrusted=False)
    finally:
        cfg.chmod(0o600)


@pytest.mark.parametrize(
    "bad_content",
    [
        ":::not_valid_yaml: [",
        b"\xff\xfe\x00\x01",
        "",
        "- list_not_mapping\n",
        "limits: 123\n",
        "limits: null\n",
        "limits:\n  max_memory_gb: 0\n",
        "limits:\n  max_memory_gb: -4\n",
        "limits:\n  max_memory_gb: true\n",
        "limits:\n  max_memory_gb: 'six'\n",
        "limits:\n  max_memory_gb: .nan\n",
        "limits:\n  max_memory_gb: .inf\n",
        f"limits:\n  max_memory_gb: {MAX_ADAPTER_MEMORY_GB * 10}\n",
        "limits:\n  max_walltime_minutes: 0\n",
        "limits:\n  max_walltime_minutes: -1\n",
        "limits:\n  max_walltime_minutes: false\n",
        f"limits:\n  max_walltime_minutes: {MAX_ADAPTER_WALLTIME_MINUTES * 10}\n",
    ],
)
def test_load_adapter_limits_fails_loudly_on_corrupt_or_invalid_config(
    tmp_path: Path, bad_content: str | bytes
) -> None:
    repo, ds = _make_repo_with_demo(tmp_path, config_text=bad_content)
    with pytest.raises(AdapterConfigError):
        load_adapter_limits(repo)
    with pytest.raises(AdapterConfigError):
        check_dataset_dir(ds, repo_root=repo, execute_untrusted=False)


def test_load_adapter_limits_rejects_symlink_config_and_hpc_dir(tmp_path: Path) -> None:
    repo, _ = _make_repo_with_demo(tmp_path)
    target = tmp_path / "outside.yaml"
    target.write_text("limits:\n  max_memory_gb: 4\n", encoding="utf-8")
    (repo / "hpc").mkdir()
    (repo / "hpc" / "config.yaml").symlink_to(target)
    with pytest.raises(AdapterConfigError, match="symlink"):
        load_adapter_limits(repo)

    shutil.rmtree(repo / "hpc")
    outside_hpc = tmp_path / "outside_hpc"
    outside_hpc.mkdir()
    (outside_hpc / "config.yaml").write_text("limits:\n  max_memory_gb: 4\n", encoding="utf-8")
    (repo / "hpc").symlink_to(outside_hpc, target_is_directory=True)
    with pytest.raises(AdapterConfigError, match="symlink"):
        load_adapter_limits(repo)


@pytest.mark.parametrize("bad_val", [0, -1.5, True, False, float("nan"), float("inf"), 1e12])
def test_invalid_explicit_limit_overrides_fail_loudly(tmp_path: Path, bad_val: object) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    with pytest.raises(AdapterConfigError):
        load_adapter_limits(repo, timeout_seconds=bad_val)  # type: ignore[arg-type]
    with pytest.raises(AdapterConfigError):
        load_adapter_limits(repo, max_memory_gb=bad_val)  # type: ignore[arg-type]
    with pytest.raises(AdapterConfigError):
        check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=bad_val)  # type: ignore[arg-type]


def test_cli_rejects_invalid_limit_flags_across_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (
        ["check-dataset", str(DEMO_DS), "--i-wrote-this-adapter", "--timeout-seconds", "-1"],
        ["parse-dataset", str(DEMO_DS), "--tables-dir", str(tmp_path / "t"), "--i-wrote-this-adapter", "--timeout-seconds", "-1"],
        ["run-dataset", str(DEMO_DS), "--out-dir", str(tmp_path / "o"), "--i-wrote-this-adapter", "--max-memory-gb", "-1"],
    ):
        rc = main(argv)
        assert rc == 2
        assert "failed:" in capsys.readouterr().err


def test_infinite_loop_adapter_is_killed_by_timeout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    _write_looping_adapter(ds)
    # Warm registry index before timing so cold-worktree SQLite build does not count toward adapter timeout bound.
    Registry.load(repo)

    t0 = time.monotonic()
    res, tables = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=0.5)
    elapsed = time.monotonic() - t0

    assert elapsed < 30.0
    assert not res.passed
    assert tables is None
    assert any("timeout" in err.lower() for err in res.hard_errors), res.hard_errors
    assert res.info.get("mode") == "failed_exec"
    assert res.info["adapter_error"]["kind"] == "timeout"

    # Also verify CLI check-dataset exits 1 with structured JSON error
    rc = main(["check-dataset", str(ds), "--i-wrote-this-adapter", "--timeout-seconds", "0.5"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is False
    assert out["info"]["adapter_error"]["kind"] == "timeout"

    # And parse_dataset_to_tables / run_dataset_models raise AdapterExecutionError (which is a ValueError)
    with pytest.raises(AdapterExecutionError) as exc_info:
        parse_dataset_to_tables(ds, tmp_path / "tables", repo_root=repo, execute_untrusted=True, timeout_seconds=0.5)
    assert exc_info.value.kind == "timeout"
    assert isinstance(exc_info.value, ValueError)

    with pytest.raises(AdapterExecutionError) as run_exc:
        run_dataset_models(ds, tmp_path / "out", repo_root=repo, execute_untrusted=True, timeout_seconds=0.5)
    assert run_exc.value.kind == "timeout"

    with pytest.raises(AdapterExecutionError) as cli_parse_exc:
        main(["parse-dataset", str(ds), "--tables-dir", str(tmp_path / "t2"), "--i-wrote-this-adapter", "--timeout-seconds", "0.5"])
    assert cli_parse_exc.value.kind == "timeout"

    with pytest.raises(AdapterExecutionError) as cli_run_exc:
        main(["run-dataset", str(ds), "--out-dir", str(tmp_path / "o2"), "--i-wrote-this-adapter", "--timeout-seconds", "0.5"])
    assert cli_run_exc.value.kind == "timeout"


def test_infinite_loop_uses_hpc_config_walltime(tmp_path: Path) -> None:
    # 0.008 minutes = 0.48s
    cfg = "limits:\n  max_memory_gb: 6\n  max_walltime_minutes: 0.008\n"
    repo, ds = _make_repo_with_demo(tmp_path, config_text=cfg)
    _write_looping_adapter(ds)
    Registry.load(repo)

    t0 = time.monotonic()
    res, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True)
    elapsed = time.monotonic() - t0

    assert elapsed < 30.0
    assert not res.passed
    assert res.info["adapter_error"]["kind"] == "timeout"


def _find_marker_pids(marker: str) -> list[int]:
    hits: list[int] = []
    needle = marker.encode("utf-8")
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if needle not in Path(f"/proc/{pid}/cmdline").read_bytes():
                continue
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rparen = stat_text.rfind(")")
        if rparen >= 0 and stat_text[rparen + 2 :].split()[0] != "Z":
            hits.append(pid)
    return hits


def _assert_marker_dead(marker: str) -> None:
    deadline = time.monotonic() + 3.0
    remaining = _find_marker_pids(marker)
    while remaining and time.monotonic() < deadline:
        time.sleep(0.05)
        remaining = _find_marker_pids(marker)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    assert not remaining, f"Spawned child PIDs {remaining} (marker {marker}) leaked after adapter exit/timeout"


def test_timeout_kills_entire_process_group_without_leaking_children(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    pid_file = tmp_path / "child.pid"
    marker = f"KAN60_PG_{os.getpid()}_{time.monotonic_ns()}"
    (ds / "parse.py").write_text(
        "import os, signal, subprocess, sys\n"
        "from pathlib import Path\n"
        "def load_dataset(input_dir):\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', {marker!r}])\n"
        f"    tmp = Path({str(pid_file) + '.tmp'!r})\n"
        "    tmp.write_text(str(proc.pid), encoding='utf-8')\n"
        f"    os.replace(tmp, Path({str(pid_file)!r}))\n"
        "    while True:\n"
        "        pass\n",
        encoding="utf-8",
    )

    with pytest.raises(AdapterExecutionError) as exc_info:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=10.0)
    assert exc_info.value.kind == "timeout"
    assert pid_file.exists(), "Child process was not spawned before timeout"
    _assert_marker_dead(marker)


def test_setsid_setpgid_and_double_fork_processes_are_killed_on_timeout_and_exit(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)

    # 1. Child in same pgid AND double-forked daemon outliving normal exit
    pids_file = tmp_path / "normal_pids.txt"
    norm_marker = f"KAN60_NORM_{os.getpid()}_{time.monotonic_ns()}"
    daemon_spawner = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "os.setsid()\n"
        f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', {norm_marker!r}])\n"
        f"Path({str(pids_file)!r}).write_text(f'{{g.pid}}\\n', encoding='utf-8')\n"
    )
    (ds / "parse.py").write_text(
        "import subprocess, sys\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        f"    p1 = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', {norm_marker!r}])\n"
        f"    p2 = subprocess.Popen([sys.executable, '-c', {daemon_spawner!r}])\n"
        "    p2.wait()\n"
        f"    with open({str(pids_file)!r}, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(f'{p1.pid}\\n')\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0)
    assert not samples_df.empty and not matrix_df.empty
    pids_norm = [int(x) for x in pids_file.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(pids_norm) == 2
    _assert_marker_dead(norm_marker)

    # 2. Grandchild with setsid() + child with setpgid(0, 0) holding stderr on timeout
    timeout_pids = tmp_path / "timeout_pids.txt"
    to_marker = f"KAN60_TO_{os.getpid()}_{time.monotonic_ns()}"
    (ds / "parse.py").write_text(
        "import os, subprocess, sys, time\n"
        "def load_dataset(input_dir):\n"
        f"    p1 = subprocess.Popen([sys.executable, '-c', 'import os, time; os.setpgid(0, 0); time.sleep(120)', {to_marker!r}])\n"
        f"    p2 = subprocess.Popen([sys.executable, '-c', 'import os, time; os.setsid(); time.sleep(120)', {to_marker!r}])\n"
        f"    with open({str(timeout_pids)!r}, 'w', encoding='utf-8') as fh:\n"
        "        fh.write(f'{p1.pid}\\n{p2.pid}\\n')\n"
        "    time.sleep(120)\n",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    with pytest.raises(AdapterExecutionError) as exc_info:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=4.0)
    assert exc_info.value.kind == "timeout"
    assert time.monotonic() - t0 < 14.0
    pids_to = [int(x) for x in timeout_pids.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(pids_to) == 2
    _assert_marker_dead(to_marker)


def test_oom_adapter_reports_hard_structured_error(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    (ds / "parse.py").write_text(
        "import numpy as np\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    big = np.zeros((15000, 15000), dtype=np.float64)\n"
        "    return big, big\n",
        encoding="utf-8",
    )

    res, tables = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=30.0, max_memory_gb=0.75)
    assert not res.passed
    assert tables is None
    assert res.info.get("mode") == "failed_exec"
    assert res.info["adapter_error"]["kind"] == "oom"
    assert any("memory" in err.lower() for err in res.hard_errors)

    # Also test a cap too small even for startup (50 MB)
    res_tiny, _ = check_dataset_dir(
        DEMO_DS, repo_root=DEMO_ROOT, execute_untrusted=True, timeout_seconds=30.0, max_memory_gb=0.05
    )
    assert not res_tiny.passed
    assert res_tiny.info["adapter_error"]["kind"] == "oom"

    # Multi-process aggregate memory across forked children (F1)
    (ds / "parse.py").write_text(
        "import subprocess, sys, time\n"
        "def load_dataset(input_dir):\n"
        "    code = 'import time; b = bytearray(320*1024*1024); mv = memoryview(b); mv[::4096] = b\"x\"*len(mv[::4096]); time.sleep(30)'\n"
        "    procs = [subprocess.Popen([sys.executable, '-c', code]) for _ in range(3)]\n"
        "    for p in procs:\n"
        "        p.wait()\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as multi_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0, max_memory_gb=0.5)
    assert multi_exc.value.kind == "oom"

    # SIGABRT signal classification
    (ds / "parse.py").write_text(
        "import os, signal\n"
        "def load_dataset(input_dir):\n"
        "    os.kill(os.getpid(), signal.SIGABRT)\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as sig_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0)
    assert sig_exc.value.kind == "oom"
    assert sig_exc.value.signal_num == signal.SIGABRT

    # Adapter cannot raise its own RLIMIT_AS or RLIMIT_FSIZE hard limits
    (ds / "parse.py").write_text(
        "import resource\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    soft, hard = resource.getrlimit(resource.RLIMIT_AS)\n"
        "    assert soft == hard\n"
        "    fsoft, fhard = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
        "    assert fsoft == fhard and 0 < fsoft <= 2 * 1024 ** 3\n"
        "    try:\n"
        "        resource.setrlimit(resource.RLIMIT_AS, (hard + 4096, hard + 4096))\n"
        "    except (ValueError, PermissionError):\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError('adapter was able to raise RLIMIT_AS')\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    s_lim, m_lim = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0, max_memory_gb=0.8)
    assert not s_lim.empty and not m_lim.empty


def test_nonzero_exit_and_invalid_return_are_structured_errors(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    raise RuntimeError('adapter_kaboom')\n",
        encoding="utf-8",
    )
    res_err, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=30.0)
    assert not res_err.passed
    assert res_err.info["adapter_error"]["kind"] == "exit_error"
    assert "adapter_kaboom" in res_err.hard_errors[0]

    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    return 'not_a_dataframe', None\n",
        encoding="utf-8",
    )
    res_bad, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=30.0)
    assert not res_bad.passed
    assert res_bad.info["adapter_error"]["kind"] == "invalid_output"

    (ds / "parse.py").write_text(
        "import os\n"
        "def load_dataset(input_dir):\n"
        "    os._exit(0)\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as res_rc0:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert res_rc0.value.kind == "exit_error"


def test_subprocess_uses_isolated_python_and_minimal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    probe_out = tmp_path / "probe.json"
    monkeypatch.setenv("GITHUB_TOKEN", "secret-token-value")
    monkeypatch.setenv("A4B_TEST_LEAK", "should-not-appear")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    (ds / "parse.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    info = {\n"
        "        'isolated': sys.flags.isolated,\n"
        "        'env_keys': sorted(os.environ.keys()),\n"
        "        'omp': os.environ.get('OMP_NUM_THREADS'),\n"
        "        'home': os.environ.get('HOME'),\n"
        "        'stdin_data': sys.stdin.read(),\n"
        "        'argv': sys.argv,\n"
        "        'cwd': os.getcwd(),\n"
        "    }\n"
        f"    Path({str(probe_out)!r}).write_text(json.dumps(info), encoding='utf-8')\n"
        "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n"
        "    return samples, counts\n",
        encoding="utf-8",
    )
    samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert isinstance(samples_df, pd.DataFrame)
    assert isinstance(matrix_df, pd.DataFrame)

    info = json.loads(probe_out.read_text(encoding="utf-8"))
    assert info["isolated"] == 1
    assert "GITHUB_TOKEN" not in info["env_keys"]
    assert "A4B_TEST_LEAK" not in info["env_keys"]
    assert "HTTPS_PROXY" not in info["env_keys"]
    assert info["omp"] == "1"
    assert info["stdin_data"] == ""
    assert len(info["argv"]) == 1
    assert Path(info["cwd"]).name == "work"
    assert Path(info["home"]) == Path(info["cwd"])
    assert Path(info["cwd"]) != repo.resolve()
    assert Path(info["cwd"]) != REPO_ROOT.resolve()


def test_symlink_parse_py_and_input_dir_are_refused(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    real_parse = tmp_path / "real_parse.py"
    real_parse.write_text((ds / "parse.py").read_text(encoding="utf-8"), encoding="utf-8")
    (ds / "parse.py").unlink()
    (ds / "parse.py").symlink_to(real_parse)

    res, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True)
    assert not res.passed
    assert any("symlink" in e.lower() for e in res.hard_errors)

    with pytest.raises(AdapterExecutionError) as exc_info:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo)
    assert exc_info.value.kind == "symlink"

    # Restore real parse.py and test symlinked input_dir
    (ds / "parse.py").unlink()
    shutil.copy(DEMO_DS / "parse.py", ds / "parse.py")
    sym_in = tmp_path / "sym_fixtures"
    sym_in.symlink_to(ds / "fixtures", target_is_directory=True)
    res_in, _ = check_dataset_dir(ds, input_dir=sym_in, repo_root=repo, execute_untrusted=True)
    assert not res_in.passed
    assert any("symlink" in e.lower() for e in res_in.hard_errors)


@contextlib.contextmanager
def _alarm_timeout(seconds: int = 10) -> Iterator[None]:
    """Bound potentially blocking FIFO/device open calls so mutants cannot hang test runners."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def _on_alarm(_signum: int, _frame: object) -> None:
        raise TimeoutError(f"Operation blocked longer than {seconds}s")

    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.alarm(seconds)
    signal.signal(signal.SIGALRM, _on_alarm)
    try:
        yield
    finally:
        signal.alarm(prev_timer)
        signal.signal(signal.SIGALRM, prev_handler)


def test_passing_dataset_check_unchanged_with_limits(capsys: pytest.CaptureFixture[str]) -> None:
    res, tables = check_dataset_dir(DEMO_DS, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res.passed, res.hard_errors
    assert res.info["mode"] == "executed"
    assert res.info["root"] == str(DEMO_ROOT.resolve())
    assert "limits_source" in res.info
    assert tables is not None
    samples_df, matrix_df = tables
    assert samples_df.shape == (20, 5)
    assert matrix_df.shape == (43, 20)
    assert matrix_df.index.name == "feature_id"

    rc = main(["check-dataset", str(DEMO_DS), "--i-wrote-this-adapter"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["info"]["mode"] == "executed"
    assert payload["info"]["root"] == str(REPO_ROOT.resolve())
    assert "limits_source" in payload["info"]


def test_non_regular_parse_py_fifo_and_directory_fail_fast(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. FIFO at parse.py must fail fast without blocking
    (ds / "parse.py").unlink()
    os.mkfifo(ds / "parse.py")
    t0 = time.monotonic()
    with _alarm_timeout(10):
        res_fifo, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True)
    assert time.monotonic() - t0 < 15.0
    assert not res_fifo.passed
    assert any("not a regular file" in e for e in res_fifo.hard_errors), res_fifo.hard_errors

    with _alarm_timeout(10):
        with pytest.raises(AdapterExecutionError) as exc_fifo:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo)
    assert exc_fifo.value.kind == "startup_error"

    with _alarm_timeout(10):
        with pytest.raises(ValueError, match="not a regular file"):
            parse_dataset_to_tables(ds, tmp_path / "tables_fifo", repo_root=repo, execute_untrusted=True)

    # 2. Directory at parse.py must fail loudly as a structured error, not IsADirectoryError
    (ds / "parse.py").unlink()
    (ds / "parse.py").mkdir()
    t0 = time.monotonic()
    with _alarm_timeout(10):
        res_dir, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True)
    assert time.monotonic() - t0 < 15.0
    assert not res_dir.passed
    assert any("not a regular file" in e for e in res_dir.hard_errors), res_dir.hard_errors

    with _alarm_timeout(10):
        with pytest.raises(AdapterExecutionError) as exc_dir:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo)
    assert exc_dir.value.kind == "startup_error"


def test_non_regular_hpc_config_fifo_socket_and_dir_fail_loudly(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    hpc_dir = repo / "hpc"
    hpc_dir.mkdir()
    cfg = hpc_dir / "config.yaml"

    # 1. FIFO at hpc/config.yaml
    os.mkfifo(cfg)
    t0 = time.monotonic()
    with _alarm_timeout(10):
        with pytest.raises(AdapterConfigError, match="not a regular file"):
            load_adapter_limits(repo)
    assert time.monotonic() - t0 < 10.0
    cfg.unlink()

    # 2. UNIX domain socket at hpc/config.yaml (AF_UNIX sun_path has ~107-byte limit, so use short temp dir)
    with tempfile.TemporaryDirectory(prefix="a4b_s_") as short_dir:
        short_repo = Path(short_dir) / "r"
        (short_repo / "hpc").mkdir(parents=True)
        sock_path = short_repo / "hpc" / "config.yaml"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_path))
            t0 = time.monotonic()
            with _alarm_timeout(10):
                with pytest.raises(AdapterConfigError, match="not a regular file"):
                    load_adapter_limits(short_repo)
            assert time.monotonic() - t0 < 10.0
        finally:
            sock.close()

    # 3. Directory at hpc/config.yaml
    cfg.mkdir()
    with _alarm_timeout(10):
        with pytest.raises(AdapterConfigError, match="not a regular file"):
            load_adapter_limits(repo)
    cfg.rmdir()

    # 4. Non-regular hpc/ directory itself
    hpc_dir.rmdir()
    os.mkfifo(hpc_dir)
    with _alarm_timeout(10):
        with pytest.raises(AdapterConfigError):
            load_adapter_limits(repo)


def test_non_regular_stage1_outputs_and_source_inputs_and_data_yaml_fail_fast(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. FIFO at source input file in fixtures/
    (ds / "fixtures" / "raw_counts.tsv").unlink()
    os.mkfifo(ds / "fixtures" / "raw_counts.tsv")
    t0 = time.monotonic()
    with _alarm_timeout(10):
        res_src, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=False)
    assert time.monotonic() - t0 < 15.0
    assert not res_src.passed
    assert any("non-regular" in e for e in res_src.hard_errors), res_src.hard_errors

    # 2. FIFO at manifest.yaml
    (ds / "manifest.yaml").unlink()
    os.mkfifo(ds / "manifest.yaml")
    t0 = time.monotonic()
    with _alarm_timeout(10):
        res_man, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=False)
    assert time.monotonic() - t0 < 15.0
    assert not res_man.passed

    # 3. FIFO at Stage-1 untrusted tables output
    tables = tmp_path / "tables"
    tables.mkdir()
    os.mkfifo(tables / "samples.parquet")
    (tables / "matrix.parquet").write_bytes(b"placeholder")
    t0 = time.monotonic()
    with _alarm_timeout(10):
        with pytest.raises(ValueError, match="not a regular file"):
            hash_tables(tables)
    assert time.monotonic() - t0 < 10.0

    os.mkfifo(tables / "tables_record.json")
    t0 = time.monotonic()
    with _alarm_timeout(10):
        with pytest.raises(ValueError, match="not a regular file"):
            load_dataset_tables(
                tables,
                DEMO_DS,
                {"samples.parquet": "0" * 64, "matrix.parquet": "0" * 64},
            )
    assert time.monotonic() - t0 < 10.0

    # 4. FIFO at data.yaml in Stage-1 check_data_entry
    paper_dir = tmp_path / "PMC9999999"
    paper_dir.mkdir()
    os.mkfifo(paper_dir / "data.yaml")
    t0 = time.monotonic()
    with _alarm_timeout(10):
        data_res = check_data_entry(paper_dir)
    assert time.monotonic() - t0 < 15.0
    assert not data_res["passed"]
    assert any("not a regular file" in e for e in data_res["errors"]), data_res["errors"]


def test_stdout_and_stderr_floods_and_non_utf8_do_not_oom_or_hide_timeout(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 64 MB lint-passing stdout flood discarded without OOMing checker or failing adapter
    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    samples = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    counts = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    mapping, _ = sdk.map_features(counts['gene_symbol'], taxon='NCBITaxon:10090')\n"
        "    counts = counts[counts['gene_symbol'].isin(mapping)].copy()\n"
        "    counts['feature_id'] = counts['gene_symbol'].map(mapping)\n"
        "    matrix = counts.drop(columns=['gene_symbol']).set_index('feature_id')\n"
        "    chunk = 'A' * (1024 * 1024)\n"
        "    for _ in range(64):\n"
        "        print(chunk)\n"
        "    return samples, matrix\n",
        encoding="utf-8",
    )
    res_out, tables_out = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, max_memory_gb=0.75)
    assert res_out.passed, res_out.hard_errors
    assert tables_out is not None

    # Non-UTF-8 bytes + large stderr before infinite loop writes post-flush marker before timeout (F4 + B2 + F20)
    flushed_marker = tmp_path / "stderr_flushed.txt"
    (ds / "parse.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "def load_dataset(input_dir):\n"
        "    sys.stderr.buffer.write(b'\\xff\\xfe\\x80' + b'Z' * (256 * 1024))\n"
        "    sys.stderr.buffer.flush()\n"
        f"    Path({str(flushed_marker)!r}).write_text('ok', encoding='utf-8')\n"
        "    while True:\n"
        "        pass\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as err_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=8.0)
    assert flushed_marker.exists(), "stderr write did not flush before timeout fired"
    assert err_exc.value.kind == "timeout"
    assert len(err_exc.value.stderr) <= 65536
    assert len(err_exc.value.to_dict()["stderr_tail"]) <= 2000


def test_dataset_cannot_hijack_repo_root_or_limits(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path, config_text="limits:\n  max_memory_gb: 6\n  max_walltime_minutes: 0.01\n")
    Registry.load(repo)
    for name in ("registry", "schema"):
        (ds / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    (ds / "hpc").mkdir()
    (ds / "hpc" / "config.yaml").write_text("limits:\n  max_memory_gb: 6\n  max_walltime_minutes: 10\n", encoding="utf-8")

    res, _ = check_dataset_dir(ds, execute_untrusted=False)
    assert not res.passed
    assert any("Disallowed" in e for e in res.hard_errors), res.hard_errors

    with pytest.raises(ValueError, match="Disallowed"):
        parse_dataset_to_tables(ds, tmp_path / "t", execute_untrusted=True)

    with pytest.raises(AdapterExecutionError, match="Disallowed"):
        _execute_adapter(ds / "parse.py", ds / "fixtures")

    _, _, doc_errs = load_dataset_docs(ds, repo)
    assert any("Disallowed" in e for e in doc_errs), doc_errs


def test_parquet_ipc_bomb_rejected_via_metadata_before_to_pandas(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    ipc_dir = tmp_path / "ipc"
    ipc_dir.mkdir()
    # Constant-valued 150M-row table compresses tiny with RLE but would blow up RAM in to_pandas().
    n_rows = 150_000_000
    chunk = pa.table({"__a4b_matrix_idx__": pa.array(["G1"] * 100_000), "S1": pa.array([1.0] * 100_000)})
    pq_path = ipc_dir / "matrix.parquet"
    with pq.ParquetWriter(pq_path, chunk.schema, compression="zstd") as writer:
        for _ in range(n_rows // 100_000):
            writer.write_table(chunk)

    with pytest.raises(AdapterExecutionError) as exc_info:
        _read_ipc_frame(
            ipc_dir,
            "matrix.parquet",
            {"preserve_index": True, "index_col": "__a4b_matrix_idx__", "index_name": "feature_id"},
            max_ipc_bytes=512 * 1024 * 1024,
        )
    assert exc_info.value.kind == "invalid_output"
    assert "exceeding cap" in str(exc_info.value)


def test_non_directory_input_dir_returns_structured_check_result(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    bad_in = tmp_path / "not_a_dir.txt"
    bad_in.write_text("hello", encoding="utf-8")

    res_static, _ = check_dataset_dir(ds, input_dir=bad_in, repo_root=repo, execute_untrusted=False)
    assert not res_static.passed
    assert any("not a directory" in e for e in res_static.hard_errors), res_static.hard_errors

    res_exec, _ = check_dataset_dir(ds, input_dir=bad_in, repo_root=repo, execute_untrusted=True)
    assert not res_exec.passed
    assert any("not a directory" in e for e in res_exec.hard_errors), res_exec.hard_errors


def test_fork_and_exit_chain_stops_on_normal_exit_and_leftover_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    stop = tmp_path / "STOP"
    hb = tmp_path / "heartbeat"
    chain = (
        "import os, sys, time\n"
        "stop, hb, end, n = sys.argv[1], sys.argv[2], time.time() + 30, 0\n"
        "while not os.path.exists(stop) and time.time() < end:\n"
        "    n += 1\n"
        "    if n % 100 == 0:\n"
        "        tmp_hb = hb + '.tmp'\n"
        "        with open(tmp_hb, 'w') as f:\n"
        "            f.write(str(n))\n"
        "        os.replace(tmp_hb, hb)\n"
        "    if os.fork():\n"
        "        os._exit(0)\n"
        "os._exit(0)\n"
    )
    (ds / "parse.py").write_text(
        "import os, subprocess, sys, time\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        f"    subprocess.Popen([sys.executable, '-c', {chain!r}, {str(stop)!r}, {str(hb)!r}],\n"
        "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    deadline = time.monotonic() + 15.0\n"
        f"    while not os.path.exists({str(hb)!r}):\n"
        "        if time.monotonic() >= deadline:\n"
        "            raise RuntimeError('fork chain did not beat before deadline')\n"
        "        time.sleep(0.02)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    try:
        samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
        assert not samples_df.empty and not matrix_df.empty
        b0 = int(hb.read_text(encoding="utf-8")) if hb.exists() else 0
        assert b0 > 0, "fork chain did not beat before adapter return"
        time.sleep(1.5)
        b1 = int(hb.read_text(encoding="utf-8"))
        assert b1 == b0, f"fork-and-exit chain kept advancing after return ({b0} -> {b1})"
    finally:
        stop.write_text("stop", encoding="utf-8")

    # Also verify supervisor refuses to return success if descendants survive cleanup (N1 fallback guard)
    from a4b import _adapter_supervisor

    r_fd, w_fd = os.pipe()
    monkeypatch.setattr(_adapter_supervisor, "_kill_all_descendants", lambda *_args: [999999])
    monkeypatch.setattr(_adapter_supervisor, "_scan_proc_descendants", lambda *_args: [999999])
    try:
        rc = _adapter_supervisor.main(
            [
                "_adapter_supervisor.py",
                str(w_fd),
                "5.0",
                str(1024 ** 3),
                str(512 * 1024 * 1024),
                str(tmp_path / "sup_err.log"),
                str(tmp_path),
                sys.executable,
                "-I",
                "-c",
                "pass",
            ]
        )
        assert rc == 0
        payload = json.loads(os.read(r_fd, 65536).decode("utf-8"))
        assert "remained alive" in (payload.get("containment_error") or "")
    finally:
        os.close(r_fd)


def test_supervisor_pipe_telemetry_and_non_zero_exit_fail_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. Adapter trying to forge sup_meta.json or block writes on disk still times out cleanly
    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    while True:\n"
        "        pass\n",
        encoding="utf-8",
    )
    res, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=1.0)
    assert not res.passed
    assert res.info["adapter_error"]["kind"] == "timeout"

    # 2. Supervisor exiting non-zero or sending malformed/forged telemetry must fail loudly (N2)
    import a4b.checker as checker_mod

    class _FakeFailedSup:
        def __init__(self, pid: int = 999998, returncode: int = -9) -> None:
            self.pid = pid
            self.returncode = returncode

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def poll(self) -> int:
            return self.returncode

        def kill(self) -> None:
            pass

    for fake_rc, payload in [
        (-9, b'{"timed_out": false, "tree_oom": false, "tree_rss_bytes": 0, "returncode": 0}'),
        (1, b'{"timed_out": false, "tree_oom": false, "tree_rss_bytes": 0, "returncode": 0}'),
        (0, b"[]"),
        (0, b'{"timed_out": "false", "tree_oom": false, "tree_rss_bytes": 0, "returncode": 0}'),
        (0, b'{"timed_out": false, "tree_oom": false, "tree_rss_bytes": "0", "returncode": 0}'),
    ]:
        def _fake_popen(*_args: object, pass_fds: tuple[int, ...] = (), **_kwargs: object) -> _FakeFailedSup:
            for fd in pass_fds:
                os.write(fd, payload)
            return _FakeFailedSup(returncode=fake_rc)

        monkeypatch.setattr(checker_mod.subprocess, "Popen", _fake_popen)
        with pytest.raises(AdapterExecutionError) as exc_info:
            _execute_adapter(DEMO_DS / "parse.py", DEMO_DS / "fixtures", repo_root=DEMO_ROOT, timeout_seconds=10.0)
        assert exc_info.value.kind == "startup_error"


def test_checker_interrupt_cleans_up_adapter_tree(tmp_path: Path) -> None:
    if not hasattr(signal, "SIGALRM"):
        pytest.skip("SIGALRM required")
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    hb_child = tmp_path / "hb_child"
    hb_runner = tmp_path / "hb_runner"
    child_code = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "hb = Path(sys.argv[1])\n"
        "end = time.time() + 30\n"
        "i = 0\n"
        "while time.time() < end:\n"
        "    i += 1\n"
        "    hb.write_text(str(i), encoding='utf-8')\n"
        "    time.sleep(0.1)\n"
    )
    (ds / "parse.py").write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "def load_dataset(input_dir):\n"
        f"    subprocess.Popen([sys.executable, '-c', {child_code!r}, {str(hb_child)!r}], start_new_session=True,\n"
        "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    hb = Path({str(hb_runner)!r})\n"
        "    end = time.time() + 30\n"
        "    i = 0\n"
        "    while time.time() < end:\n"
        "        i += 1\n"
        "        hb.write_text(str(i), encoding='utf-8')\n"
        "        time.sleep(0.1)\n",
        encoding="utf-8",
    )

    def _raise_kb(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    prev_handler = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _raise_kb)
    signal.alarm(3)
    try:
        with pytest.raises(KeyboardInterrupt):
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)

    c0 = int(hb_child.read_text(encoding="utf-8")) if hb_child.exists() else 0
    r0 = int(hb_runner.read_text(encoding="utf-8")) if hb_runner.exists() else 0
    assert c0 > 0 and r0 > 0, "adapter and child did not start before interrupt"
    time.sleep(0.8)
    c1 = int(hb_child.read_text(encoding="utf-8"))
    r1 = int(hb_runner.read_text(encoding="utf-8"))
    assert c1 == c0 and r1 == r0, f"processes kept running after KeyboardInterrupt ({r0}->{r1}, {c0}->{c1})"


def test_containment_refuses_missing_subreaper_or_non_linux(tmp_path: Path) -> None:
    for case_name, (old, new) in [
        ("not_linux", ('sys.platform.startswith("linux")', "False")),
        (
            "no_subreaper",
            ("def _enable_child_subreaper() -> bool:\n", "def _enable_child_subreaper() -> bool:\n    return False\n"),
        ),
    ]:
        src_copy = tmp_path / case_name / "src"
        shutil.copytree(REPO_ROOT / "src", src_copy, ignore=shutil.ignore_patterns("__pycache__"))
        sup_path = src_copy / "a4b" / "_adapter_supervisor.py"
        text = sup_path.read_text(encoding="utf-8")
        assert old in text
        sup_path.write_text(text.replace(old, new, 1 if case_name == "no_subreaper" else -1), encoding="utf-8")
        case_work = tmp_path / f"w_{case_name}"
        case_work.mkdir()
        repo, ds = _make_repo_with_demo(case_work)
        Registry.load(repo)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONPATH"] = str(src_copy)
        res = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys\nfrom pathlib import Path\n"
                    "from a4b.checker import AdapterExecutionError, _execute_adapter\n"
                    "try:\n"
                    "    _execute_adapter(Path(sys.argv[1]) / 'parse.py', Path(sys.argv[1]) / 'fixtures', "
                    "repo_root=Path(sys.argv[2]), timeout_seconds=20.0)\n"
                    "    sys.exit(1)\n"
                    "except AdapterExecutionError as exc:\n"
                    "    assert exc.kind == 'startup_error'\n"
                    "    assert 'containment' in str(exc).lower()\n"
                ),
                str(ds),
                str(repo),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert res.returncode == 0, f"{case_name} failed: {res.stdout} {res.stderr}"


def test_meta_json_cap_and_parquet_dictionary_bomb_rejected(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. Oversized meta.json (> 64 KiB) is refused loudly
    (ds / "parse.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    import pandas as pd, pyarrow as pa, pyarrow.parquet as pq\n"
        "    r = sys.modules['__main__']\n"
        "    ipc = Path(open('/proc/self/cmdline', 'rb').read().split(b'\\0')[6].decode())\n"
        "    s = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    m = sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n"
        "    si = r._serialize_frame(s, ipc / 'samples.parquet', '__a4b_samples_idx__', pq, pa, pd)\n"
        "    mi = r._serialize_frame(m, ipc / 'matrix.parquet', '__a4b_matrix_idx__', pq, pa, pd)\n"
        "    r._write_meta(ipc, {'ok': True, 'samples': si, 'matrix': mi, 'pad': 'X' * (256 * 1024)})\n"
        "    os._exit(0)\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as meta_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert meta_exc.value.kind == "invalid_output"
    assert "cap" in str(meta_exc.value).lower() or "size" in str(meta_exc.value).lower()

    # 2. Dictionary-encoded Parquet string bomb rejected via streaming decoded byte budget (N5)
    ipc_dir = tmp_path / "ipc_dict"
    ipc_dir.mkdir()
    (ipc_dir / "oversize.parquet").write_bytes(b"x" * 2048)
    with pytest.raises(AdapterExecutionError) as raw_exc:
        _read_ipc_frame(ipc_dir, "oversize.parquet", {"preserve_index": False}, max_ipc_bytes=1024)
    assert raw_exc.value.kind == "invalid_output"
    assert "exceeding cap" in str(raw_exc.value).lower()

    chunk = pa.table({"sample_id": pa.array(["q" * 65536] * 500)})
    with pq.ParquetWriter(ipc_dir / "samples.parquet", chunk.schema, compression="zstd", use_dictionary=True) as w:
        for _ in range(8):
            w.write_table(chunk)
    with pytest.raises(AdapterExecutionError) as pq_exc:
        _read_ipc_frame(ipc_dir, "samples.parquet", {"preserve_index": False}, max_ipc_bytes=64 * 1024 * 1024)
    assert pq_exc.value.kind == "invalid_output"
    assert "exceeds cap" in str(pq_exc.value).lower()


def test_supervisor_reaps_zombies_and_bounds_nproc(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    rlimit_out = tmp_path / "nproc.json"
    (ds / "parse.py").write_text(
        "import json, os, resource\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)\n"
        "    raised = False\n"
        "    try:\n"
        "        resource.setrlimit(resource.RLIMIT_NPROC, (hard + 16, hard + 16))\n"
        "        raised = True\n"
        "    except (ValueError, PermissionError):\n"
        "        pass\n"
        f"    Path({str(rlimit_out)!r}).write_text(json.dumps({{'soft': soft, 'hard': hard, 'raised': raised}}), encoding='utf-8')\n"
        "    for _ in range(40):\n"
        "        pid = os.fork()\n"
        "        if pid == 0:\n"
        "            os._exit(0)\n"
        "        os.waitpid(pid, 0)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert not samples_df.empty and not matrix_df.empty
    info = json.loads(rlimit_out.read_text(encoding="utf-8"))
    assert info["soft"] == info["hard"]
    assert info["soft"] < 1_000_000
    assert info["raised"] is False
    from a4b._adapter_supervisor import _count_uid_tasks

    cur_tasks = _count_uid_tasks()
    if cur_tasks is not None:
        assert info["soft"] <= max(cur_tasks + 256, 256) + 64


def test_check_dataset_dir_reports_root_and_limits_source(tmp_path: Path) -> None:
    cfg = "limits:\n  max_memory_gb: 2\n  max_walltime_minutes: 0.5\n"
    repo, ds = _make_repo_with_demo(tmp_path, config_text=cfg)
    Registry.load(repo)

    res_static, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=False)
    assert res_static.info["root"] == str(repo.resolve())
    assert str(repo / "hpc" / "config.yaml") in res_static.info["limits_source"]

    _write_looping_adapter(ds)
    res_exec, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=0.5)
    assert not res_exec.passed
    assert res_exec.info["root"] == str(repo.resolve())
    assert str(repo / "hpc" / "config.yaml") in res_exec.info["limits_source"]


def test_killed_or_stopped_supervisor_kills_adapter_tree_and_fails_loudly(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. Adapter SIGKILLs supervisor while spawning a new-session child and busy-looping
    kill_marker = f"KAN60_SUPKILL_{os.getpid()}_{time.monotonic_ns()}"
    kill_pids = tmp_path / "kill_pids.txt"
    (ds / "parse.py").write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "def load_dataset(input_dir):\n"
        f"    c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', {kill_marker!r}], start_new_session=True,\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    Path({str(kill_pids)!r}).write_text(f'{{os.getpid()}} {{c.pid}}', encoding='utf-8')\n"
        "    os.kill(os.getppid(), signal.SIGKILL)\n"
        "    end = time.time() + 30\n"
        "    while time.time() < end:\n"
        "        pass\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as kill_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0)
    assert kill_exc.value.kind == "startup_error"
    assert kill_pids.exists()
    _assert_marker_dead(kill_marker)

    # 2. Adapter SIGSTOPs supervisor -> checker backstop kills supervisor pgid (not SIGTERM) + descendants
    stop_marker = f"KAN60_SUPSTOP_{os.getpid()}_{time.monotonic_ns()}"
    stop_ran = tmp_path / "stop_ran.txt"
    (ds / "parse.py").write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "def load_dataset(input_dir):\n"
        f"    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', {stop_marker!r}], start_new_session=True,\n"
        "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    Path({str(stop_ran)!r}).write_text('stopped', encoding='utf-8')\n"
        "    os.kill(os.getppid(), signal.SIGSTOP)\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )

    def _on_stop_alarm(_signum: int, _frame: Any) -> None:
        raise TimeoutError("Checker backstop did not kill stopped supervisor within 35s")

    old_handler = signal.signal(signal.SIGALRM, _on_stop_alarm)
    signal.alarm(35)
    t_stop0 = time.monotonic()
    try:
        with pytest.raises(AdapterExecutionError) as stop_exc:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=6.0)
        elapsed_stop = time.monotonic() - t_stop0
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)
        for pid in _find_marker_pids(stop_marker):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                stat_txt = Path(f"/proc/{entry.name}/stat").read_text(encoding="utf-8", errors="replace")
                ppid = int(stat_txt.rsplit(")", 1)[1].split()[1])
                if ppid != os.getpid():
                    continue
                cmd = Path(f"/proc/{entry.name}/cmdline").read_bytes()
                if b"_adapter_supervisor.py" in cmd or b"_adapter_runner.py" in cmd:
                    os.kill(int(entry.name), signal.SIGKILL)
            except OSError:
                pass
    assert stop_ran.exists()
    assert elapsed_stop >= 6.0
    assert stop_exc.value.kind == "timeout"
    _assert_marker_dead(stop_marker)


def test_unmapped_memfd_and_devshm_count_against_tree_memory_cap(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. Unmapped memfd allocations exceeding 0.5 GB tree cap
    (ds / "parse.py").write_text(
        "import ctypes, os, time\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    libc = ctypes.CDLL(None, use_errno=True)\n"
        "    chunk = b'\\1' * (1 << 20)\n"
        "    fds = []\n"
        "    for _ in range(3):\n"
        "        fd = libc.memfd_create(b'kan60_memfd', 0)\n"
        "        assert fd >= 0\n"
        "        for _ in range(250):\n"
        "            os.write(fd, chunk)\n"
        "        fds.append(fd)\n"
        "    time.sleep(1.5)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as memfd_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0, max_memory_gb=0.5)
    assert memfd_exc.value.kind == "oom"

    # 2. /dev/shm file writes cannot exceed cap or leak to host /dev/shm
    from a4b.checker import _probe_user_mount_namespace

    shm_name = f"kan60_test_shm_{os.getpid()}_{time.monotonic_ns()}"
    use_userns = _probe_user_mount_namespace() is not None
    (ds / "parse.py").write_text(
        "import os, time\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    chunk = b'\\2' * (1 << 20)\n"
        f"    keep_open = {not use_userns!r}\n"
        "    fhs = []\n"
        "    for i in range(4):\n"
        f"        fh = open(f'/dev/shm/{shm_name}_{{i}}', 'wb')\n"
        "        for _ in range(150):\n"
        "            fh.write(chunk)\n"
        "        if keep_open:\n"
        "            fhs.append(fh)\n"
        "        else:\n"
        "            fh.close()\n"
        "    time.sleep(1.5)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    try:
        with pytest.raises(AdapterExecutionError) as shm_exc:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0, max_memory_gb=0.5)
        if use_userns:
            assert shm_exc.value.kind == "exit_error"
            assert "no space" in str(shm_exc.value).lower()
            for i in range(4):
                assert not Path(f"/dev/shm/{shm_name}_{i}").exists()
        else:
            assert shm_exc.value.kind == "oom"
    finally:
        for i in range(4):
            p = Path(f"/dev/shm/{shm_name}_{i}")
            if p.exists():
                p.unlink()


def test_checkout_mismatch_refused_when_cwd_outside_dataset_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = "limits:\n  max_memory_gb: 6\n  max_walltime_minutes: 0.008\n"
    repo, ds = _make_repo_with_demo(tmp_path, config_text=cfg)
    Registry.load(repo)
    _write_looping_adapter(ds)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    monkeypatch.chdir(repo)
    res_ctl, _ = check_dataset_dir(ds, execute_untrusted=True)
    assert not res_ctl.passed
    assert res_ctl.info["adapter_error"]["kind"] == "timeout"

    monkeypatch.chdir(elsewhere)
    res_att, _ = check_dataset_dir(ds, execute_untrusted=True)
    assert not res_att.passed
    assert any("checkout" in err.lower() or "hpc/config.yaml" in err.lower() for err in res_att.hard_errors)

    with pytest.raises(AdapterExecutionError) as exec_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures")
    assert exec_exc.value.kind == "startup_error"
    assert "checkout" in str(exec_exc.value).lower() or "hpc/config.yaml" in str(exec_exc.value).lower()

    with pytest.raises(ValueError) as md_exc:
        run_dataset_models(ds, tmp_path / "mismatch_models_out", execute_untrusted=True)
    assert "checkout" in str(md_exc.value).lower() or "hpc/config.yaml" in str(md_exc.value).lower()

    res_explicit, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True)
    assert not res_explicit.passed
    assert res_explicit.info["adapter_error"]["kind"] == "timeout"


def test_adapter_cannot_read_checker_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from a4b.checker import _probe_user_mount_namespace

    if _probe_user_mount_namespace() is None:
        pytest.skip("unprivileged user+mount namespace unavailable")
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    monkeypatch.setenv("GITHUB_TOKEN", "kan60-secret-token-probe")
    (ds / "parse.py").write_text(
        "import os\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    pp = os.getppid()\n"
        "    gp = int(open(f'/proc/{pp}/stat').read().rsplit(')', 1)[1].split()[1])\n"
        "    for pid in (pp, gp):\n"
        "        try:\n"
        "            raw = open(f'/proc/{pid}/environ', 'rb').read()\n"
        "        except OSError:\n"
        "            raw = b''\n"
        "        if b'kan60-secret-token-probe' in raw:\n"
        "            raise AssertionError(f'leaked checker env via /proc/{pid}/environ')\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert not samples_df.empty and not matrix_df.empty


def test_held_telemetry_pipe_and_pipe_cap_and_deadline(tmp_path: Path) -> None:
    from a4b.checker import MAX_ADAPTER_META_BYTES, _read_pipe_capped

    # 1. Direct _read_pipe_capped deadline expires cleanly and closes fd when write end remains open
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"partial")
        t0 = time.monotonic()
        data, too_large = _read_pipe_capped(r_fd, MAX_ADAPTER_META_BYTES, timeout_seconds=0.15)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert data == b"partial"
        assert too_large is False
        with pytest.raises(OSError):
            os.fstat(r_fd)
    finally:
        for fd in (r_fd, w_fd):
            try:
                os.close(fd)
            except OSError:
                pass

    # Default deadline (2.0 s) also expires cleanly instead of blocking indefinitely
    r_fd2, w_fd2 = os.pipe()

    def _on_pipe_alarm(_signum: int, _frame: Any) -> None:
        raise TimeoutError("default _read_pipe_capped deadline did not expire")

    old_pipe_handler = signal.signal(signal.SIGALRM, _on_pipe_alarm)
    signal.alarm(5)
    try:
        os.write(w_fd2, b"part")
        t_def0 = time.monotonic()
        data2, too_large2 = _read_pipe_capped(r_fd2, MAX_ADAPTER_META_BYTES)
        assert time.monotonic() - t_def0 < 4.5
        assert data2 == b"part"
        assert too_large2 is False
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_pipe_handler)
        for fd in (r_fd2, w_fd2):
            try:
                os.close(fd)
            except OSError:
                pass

    # 2. Adapter holds telemetry pipe write end open and SIGKILLs supervisor -> checker cleans up first, does not stall
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    hold_marker = f"KAN60_PIPEHOLD_{os.getpid()}_{time.monotonic_ns()}"
    hold_ran = tmp_path / "hold_ran.txt"
    (ds / "parse.py").write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "def load_dataset(input_dir):\n"
        "    sup = os.getppid()\n"
        "    n = open(f'/proc/{sup}/cmdline', 'rb').read().split(b'\\0')[3].decode()\n"
        "    fd = os.open(f'/proc/{sup}/fd/{n}', os.O_WRONLY)\n"
        f"    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', {hold_marker!r}], start_new_session=True,\n"
        "                     pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    Path({str(hold_ran)!r}).write_text('held', encoding='utf-8')\n"
        "    os.kill(sup, signal.SIGKILL)\n"
        "    time.sleep(30)\n"
        "    os._exit(0)\n",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    with pytest.raises(AdapterExecutionError) as hold_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=8.0)
    assert hold_ran.exists()
    assert time.monotonic() - t0 < 15.0
    assert hold_exc.value.kind == "startup_error"
    _assert_marker_dead(hold_marker)

    # 3. Exceeding MAX_ADAPTER_META_BYTES on telemetry pipe is rejected with cap error
    (ds / "parse.py").write_text(
        "import os\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    sup = os.getppid()\n"
        "    n = open(f'/proc/{sup}/cmdline', 'rb').read().split(b'\\0')[3].decode()\n"
        "    fd = os.open(f'/proc/{sup}/fd/{n}', os.O_WRONLY)\n"
        f"    os.write(fd, b'x' * ({MAX_ADAPTER_META_BYTES} + 1024))\n"
        "    os.close(fd)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as cap_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0)
    assert cap_exc.value.kind == "startup_error"
    assert "exceeded cap" in str(cap_exc.value).lower()


def test_zombie_leader_thread_group_cleaned_and_accounted_for_rss(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    exit_nr = 93 if os.uname().machine.lower() in ("aarch64", "arm64") else 60

    # 1. Zombie-leader child (main thread exited via SYS_exit, worker thread still alive) is killed after supervisor kill
    z1_pid_file = tmp_path / "z1.pid"
    zl_code = (
        "import ctypes, threading, time, os\n"
        "threading.Thread(target=lambda: (time.sleep(40), os._exit(0))).start()\n"
        "time.sleep(0.2)\n"
        f"ctypes.CDLL(None).syscall({exit_nr}, 0)\n"
    )
    (ds / "parse.py").write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        f"    z = subprocess.Popen([sys.executable, '-c', {zl_code!r}], start_new_session=True,\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    Path({str(z1_pid_file)!r}).write_text(str(z.pid), encoding='utf-8')\n"
        "    for _ in range(100):\n"
        "        try:\n"
        "            st = Path(f'/proc/{z.pid}/stat').read_text().rsplit(')', 1)[1].split()[0]\n"
        "            tasks = os.listdir(f'/proc/{z.pid}/task')\n"
        "            if st == 'Z' and len(tasks) >= 2:\n"
        "                break\n"
        "        except OSError:\n"
        "            pass\n"
        "        time.sleep(0.05)\n"
        "    os.kill(os.getppid(), signal.SIGKILL)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as exc_info:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=20.0)
    assert exc_info.value.kind == "startup_error"
    assert z1_pid_file.exists()
    z1_pid = int(z1_pid_file.read_text(encoding="utf-8"))
    time.sleep(0.3)
    alive_z1 = False
    try:
        st_lines = {
            ln.split(":", 1)[0]: ln.split(":", 1)[1].strip()
            for ln in Path(f"/proc/{z1_pid}/status").read_text(encoding="utf-8").splitlines()
            if ":" in ln
        }
        if int(st_lines.get("Threads", "0")) >= 2 or st_lines.get("State", "").startswith(("R", "S", "D")):
            alive_z1 = True
    except OSError:
        pass
    finally:
        if alive_z1:
            try:
                os.kill(z1_pid, signal.SIGKILL)
            except OSError:
                pass
    assert not alive_z1

    # 2a. Zombie-leader children allocating anonymous RSS after main-thread exit count toward tree RSS cap
    go_mem = tmp_path / "go_mem.txt"
    mem_zl_code = (
        "import ctypes, os, threading, time\n"
        "from pathlib import Path\n"
        "def work():\n"
        f"    go = Path({str(go_mem)!r})\n"
        "    for _ in range(100):\n"
        "        if go.exists():\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "    b = bytearray(320 << 20)\n"
        "    mv = memoryview(b)\n"
        "    mv[::4096] = b'x' * len(mv[::4096])\n"
        "    time.sleep(20)\n"
        "    os._exit(0)\n"
        "threading.Thread(target=work).start()\n"
        "time.sleep(0.15)\n"
        f"ctypes.CDLL(None).syscall({exit_nr}, 0)\n"
    )
    (ds / "parse.py").write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    procs = []\n"
        "    for _ in range(2):\n"
        f"        procs.append(subprocess.Popen([sys.executable, '-c', {mem_zl_code!r}],\n"
        "                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))\n"
        "    for _ in range(100):\n"
        "        ready = 0\n"
        "        for p in procs:\n"
        "            try:\n"
        "                st = Path(f'/proc/{p.pid}/stat').read_text().rsplit(')', 1)[1].split()[0]\n"
        "                if st == 'Z' and len(os.listdir(f'/proc/{p.pid}/task')) >= 2:\n"
        "                    ready += 1\n"
        "            except OSError:\n"
        "                pass\n"
        "        if ready == len(procs):\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        f"    Path({str(go_mem)!r}).write_text('go', encoding='utf-8')\n"
        "    time.sleep(3.0)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as oom_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=25.0, max_memory_gb=0.5)
    assert oom_exc.value.kind == "oom"

    # 2b. Zombie-leader children holding unmapped memfd bytes count via /proc/<pid>/task/<tid>/fd fallback
    go_memfd = tmp_path / "go_memfd.txt"
    memfd_zl_code = (
        "import ctypes, os, threading, time\n"
        "from pathlib import Path\n"
        "def work():\n"
        f"    go = Path({str(go_memfd)!r})\n"
        "    for _ in range(100):\n"
        "        if go.exists():\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "    libc = ctypes.CDLL(None, use_errno=True)\n"
        "    fd = libc.memfd_create(b'kan60_zmemfd', 0)\n"
        "    chunk = b'\\3' * (1 << 20)\n"
        "    for _ in range(320):\n"
        "        os.write(fd, chunk)\n"
        "    time.sleep(20)\n"
        "    os._exit(0)\n"
        "threading.Thread(target=work).start()\n"
        "time.sleep(0.15)\n"
        f"ctypes.CDLL(None).syscall({exit_nr}, 0)\n"
    )
    (ds / "parse.py").write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    procs = []\n"
        "    for _ in range(2):\n"
        f"        procs.append(subprocess.Popen([sys.executable, '-c', {memfd_zl_code!r}],\n"
        "                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))\n"
        "    for _ in range(100):\n"
        "        ready = 0\n"
        "        for p in procs:\n"
        "            try:\n"
        "                st = Path(f'/proc/{p.pid}/stat').read_text().rsplit(')', 1)[1].split()[0]\n"
        "                if st == 'Z' and len(os.listdir(f'/proc/{p.pid}/task')) >= 2:\n"
        "                    ready += 1\n"
        "            except OSError:\n"
        "                pass\n"
        "        if ready == len(procs):\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        f"    Path({str(go_memfd)!r}).write_text('go', encoding='utf-8')\n"
        "    time.sleep(3.0)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as memfd_oom_exc:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=25.0, max_memory_gb=0.5)
    assert memfd_oom_exc.value.kind == "oom"


def test_parquet_single_batch_dict_and_list_bombs_and_bounded_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq
    from a4b import checker as checker_mod

    cap = 64 * 1024 * 1024
    ipc_dir = tmp_path / "ipc"
    ipc_dir.mkdir()

    # 1. Single-batch dictionary bomb (1024 rows pointing to one 256 KiB string -> 256 MiB decoded)
    dict_arr = pa.DictionaryArray.from_arrays(pa.array([0] * 1024, pa.int32()), pa.array(["q" * 262144]))
    pq.write_table(pa.table({"sample_id": dict_arr}), ipc_dir / "dict_bomb.parquet", compression="zstd", store_schema=False)
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with pytest.raises(AdapterExecutionError) as dict_exc:
        _read_ipc_frame(ipc_dir, "dict_bomb.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert dict_exc.value.kind == "invalid_output"
    assert ((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss0) >> 10) <= 64

    # 2. Single-row list<int64> bomb (1 row x 24M int64 -> 192 MiB)
    list_arr = pa.ListArray.from_arrays(pa.array([0, 24_000_000], pa.int32()), pa.array(np.zeros(24_000_000, dtype="int64")))
    pq.write_table(pa.table({"sample_id": list_arr}), ipc_dir / "list_bomb.parquet", compression="zstd", store_schema=False)
    rss1 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with pytest.raises(AdapterExecutionError) as list_exc:
        _read_ipc_frame(ipc_dir, "list_bomb.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert list_exc.value.kind == "invalid_output"
    assert ((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss1) >> 10) <= 64

    # 3. _read_ipc_frame passes max_bytes into _read_untrusted_file before reading full file
    seen_max: list[int | None] = []
    orig_read = checker_mod._read_untrusted_file

    def _spy_read(path: Path, what: str, *, max_bytes: int | None = None) -> bytes:
        seen_max.append(max_bytes)
        return orig_read(path, what, max_bytes=max_bytes)

    monkeypatch.setattr(checker_mod, "_read_untrusted_file", _spy_read)
    (ipc_dir / "big.parquet").write_bytes(b"x" * 2048)
    with pytest.raises(AdapterExecutionError) as big_exc:
        _read_ipc_frame(ipc_dir, "big.parquet", {"preserve_index": False}, max_ipc_bytes=1024)
    assert big_exc.value.kind == "invalid_output"
    assert seen_max == [1024]
    monkeypatch.undo()

    # 4. Dictionary-encoded FIXED_LEN_BYTE_ARRAY bomb is refused pre-decode, while valid decimal128 passes
    flba_arr = pa.DictionaryArray.from_arrays(
        pa.array([0] * 1024, pa.int32()), pa.array([b"q" * 1_000_000], pa.binary(1_000_000))
    )
    pq.write_table(
        pa.table({"sample_id": flba_arr}),
        ipc_dir / "flba_bomb.parquet",
        compression="zstd",
        store_schema=False,
        dictionary_pagesize_limit=2 << 20,
    )
    rss2 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with pytest.raises(AdapterExecutionError) as flba_exc:
        _read_ipc_frame(ipc_dir, "flba_bomb.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert flba_exc.value.kind == "invalid_output"
    assert ((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss2) >> 10) <= 64

    import decimal

    dec_table = pa.table(
        {
            "sample_id": pa.array(["S1", "S2"]),
            "dose": pa.array([decimal.Decimal("1.25"), decimal.Decimal("2.50")], pa.decimal128(10, 2)),
        }
    )
    pq.write_table(dec_table, ipc_dir / "valid_dec.parquet", compression="zstd", store_schema=False)
    dec_df = _read_ipc_frame(ipc_dir, "valid_dec.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert dec_df.shape == (2, 2)

    # 5. Nested map/list/struct columns are refused up front before decoding
    nested_cases = {
        "map_bomb.parquet": pa.array([[("k", "v")]], pa.map_(pa.string(), pa.string())),
        "list_str_bomb.parquet": pa.array([["a", "b"]], pa.list_(pa.string())),
        "struct_bomb.parquet": pa.array([{"a": "v"}], pa.struct([("a", pa.string())])),
    }
    for fname, arr in nested_cases.items():
        pq.write_table(
            pa.table({"sample_id": arr}),
            ipc_dir / fname,
            compression="zstd",
            store_schema=False,
        )
        rss_n = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with pytest.raises(AdapterExecutionError) as nest_exc:
            _read_ipc_frame(ipc_dir, fname, {"preserve_index": False}, max_ipc_bytes=cap)
        assert nest_exc.value.kind == "invalid_output"
        assert "nested" in str(nest_exc.value).lower()
        assert ((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss_n) >> 10) <= 64

    # 6. Empty 0-row flat table reads cleanly without dictionary category leakage
    pq.write_table(
        pa.table({"sample_id": pa.array([], pa.string()), "val": pa.array([], pa.float64())}),
        ipc_dir / "empty_flat.parquet",
        compression="zstd",
        store_schema=False,
    )
    empty_df = _read_ipc_frame(ipc_dir, "empty_flat.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert list(empty_df.columns) == ["sample_id", "val"] and len(empty_df) == 0


def test_userns_adapter_cannot_mount_and_containment_info_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from a4b import _adapter_supervisor as sup_mod
    from a4b import checker as checker_mod
    from a4b.checker import _probe_user_mount_namespace

    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. check_dataset_dir records containment status in info accurately (both with and without userns)
    res_ok, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, timeout_seconds=60.0)
    assert res_ok.passed
    cont = res_ok.info.get("containment")
    assert isinstance(cont, dict)
    assert cont["subreaper_active"] is True
    assert cont["user_mount_ns"] is (_probe_user_mount_namespace() is not None)
    assert cont["private_devshm"] is (_probe_user_mount_namespace() is not None)

    with monkeypatch.context() as mp:
        mp.setattr(checker_mod, "_probe_user_mount_namespace", lambda: None)
        res_nouns, _ = check_dataset_dir(
            ds, repo_root=repo, execute_untrusted=True, timeout_seconds=60.0, max_memory_gb=2.0
        )
        assert res_nouns.passed
        cont_no = res_nouns.info.get("containment")
        assert isinstance(cont_no, dict)
        assert cont_no["user_mount_ns"] is False
        assert cont_no["private_devshm"] is sup_mod._is_private_devshm_capped(int(2.0 * (1024 ** 3)))

    # 2. _mount_private_devshm fails loudly on non-zero mount() return code instead of ignoring it
    class _FakeLibc:
        class mount:
            argtypes = []
            restype = None

            def __new__(cls, *_args):
                return -1

    with monkeypatch.context() as mp:
        mp.setattr(sup_mod.os, "geteuid", lambda: 0)
        mp.setattr(sup_mod.ctypes, "CDLL", lambda *_a, **_kw: _FakeLibc())
        mp.setattr(sup_mod.ctypes, "get_errno", lambda: 1)
        with pytest.raises(RuntimeError, match="Failed to mount private /dev/shm"):
            sup_mod._mount_private_devshm(64 * 1024 * 1024)

    # 3. Adapter inside user+mount namespace cannot bind-mount /proc, remount /dev/shm, or clone namespaces
    if _probe_user_mount_namespace() is not None:
        (ds / "parse.py").write_text(
            "import ctypes, os\n"
            "from pathlib import Path\n"
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            "    libc = ctypes.CDLL(None, use_errno=True)\n"
            "    empty = Path(os.environ['TMPDIR']) / 'empty'\n"
            "    empty.mkdir()\n"
            "    assert libc.mount(str(empty).encode(), b'/proc', None, 4096, None) != 0\n"
            "    assert libc.mount(b'tmpfs', b'/dev/shm', b'tmpfs', 0, b'mode=1777') != 0\n"
            "    assert libc.unshare(0x10020000) != 0\n"
            "    if os.uname().machine.lower() in ('x86_64', 'amd64'):\n"
            "        assert libc.syscall(56, 0x10000000 | 17, 0, 0, 0, 0) != 0\n"
            "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
            encoding="utf-8",
        )
        samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=60.0)
        assert not samples_df.empty and not matrix_df.empty


def test_checker_and_supervisor_cleanup_mutants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from a4b import _adapter_supervisor as sup_mod
    from a4b import checker as checker_mod

    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    # 1. Failing PR_SET_CHILD_SUBREAPER on Linux must raise startup_error loudly (kills r3_ck_no_subreaper)
    with monkeypatch.context() as mp:
        mp.setattr(checker_mod, "_set_child_subreaper", lambda _enable: False)
        with pytest.raises(AdapterExecutionError) as sub_exc:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=10.0)
        assert sub_exc.value.kind == "startup_error"

    # 2. Non-empty leftover_pids from _cleanup_checker_descendants must raise startup_error (kills r3_ck_leftover_ignored)
    with monkeypatch.context() as mp:
        mp.setattr(checker_mod, "_cleanup_checker_descendants", lambda _sup, _pre: [999999])
        with pytest.raises(AdapterExecutionError) as left_exc:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=10.0)
        assert left_exc.value.kind == "startup_error"
        assert "remained alive" in str(left_exc.value).lower()

    # 3. _cleanup_checker_descendants loops past round 1 when targets survive round 1 (kills r3_ck_cleanup_one_round)
    with monkeypatch.context() as mp:
        ck_state = {"kills": 0, "alive": True}

        def _fake_ck_kill(pid: int, sig: int) -> None:
            if sig == signal.SIGKILL:
                ck_state["kills"] += 1
                if ck_state["kills"] >= 2:
                    ck_state["alive"] = False

        mp.setattr(checker_mod, "_direct_children", lambda _pid: set())
        mp.setattr(checker_mod, "_direct_children_fast", lambda _pid: None)
        mp.setattr(checker_mod, "_scan_proc_descendants", lambda _pid: [555001] if ck_state["alive"] else [])
        mp.setattr(checker_mod.os, "kill", _fake_ck_kill)
        mp.setattr(checker_mod.os, "waitpid", lambda _pid, _opts: (_pid, 0))
        mp.setattr(checker_mod.time, "sleep", lambda _s: None)
        assert checker_mod._cleanup_checker_descendants(555000, set()) == []

    # 4. _kill_all_descendants sends SIGSTOP before recursing in fast walk, sends SIGSTOP in slow walk, and loops > 1 round
    with monkeypatch.context() as mp:
        events: list[tuple[str, int]] = []
        round_state = {"alive": True, "kills": 0}

        def _fake_fast(pid: int) -> list[int] | None:
            if not round_state["alive"]:
                return []
            if pid == 100:
                return [200]
            if pid == 200:
                events.append(("recurse", 200))
                return [201]
            return []

        def _fake_kill(pid: int, sig: int) -> None:
            if sig == signal.SIGSTOP:
                events.append(("stop", pid))
            elif sig == signal.SIGKILL:
                events.append(("kill", pid))
                round_state["kills"] += 1
                if round_state["kills"] >= 4:
                    round_state["alive"] = False

        mp.setattr(sup_mod, "_direct_children_fast", _fake_fast)
        mp.setattr(sup_mod, "_scan_proc_descendants", lambda _pid: [200] if round_state["alive"] else [])
        mp.setattr(sup_mod, "_reap_children", lambda _proc=None: None)
        mp.setattr(sup_mod.os, "kill", _fake_kill)
        mp.setattr(sup_mod.time, "sleep", lambda _s: None)
        assert sup_mod._kill_all_descendants(100, None) == []
        assert events.index(("stop", 200)) < events.index(("recurse", 200))

    # Slow-walk path: _direct_children_fast returns None, verify SIGSTOP and multi-round cleanup
    with monkeypatch.context() as mp:
        slow_events: list[tuple[str, int]] = []
        slow_rounds = {"scan": 0}

        def _fake_scan(_pid: int) -> list[int]:
            slow_rounds["scan"] += 1
            return [300] if slow_rounds["scan"] <= 3 else []

        mp.setattr(sup_mod, "_direct_children_fast", lambda _pid: None)
        mp.setattr(sup_mod, "_scan_proc_descendants", _fake_scan)
        mp.setattr(sup_mod, "_reap_children", lambda _proc=None: None)
        mp.setattr(sup_mod.os, "kill", lambda pid, sig: slow_events.append(("stop" if sig == signal.SIGSTOP else "kill", pid)))
        mp.setattr(sup_mod.time, "sleep", lambda _s: None)
        assert sup_mod._kill_all_descendants(100, None) == []
        assert ("stop", 300) in slow_events


def test_adapter_ipc_preserves_and_validates_survival_metadata(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    m = sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n"
        "    s.attrs['survival_metadata'] = {\n"
        "        'animal_ids_present': False,\n"
        "        'padded_count': 3,\n"
        "        'padded_by_group': {'treated': 1, 'control': 2},\n"
        "        'censor_time': 10.0,\n"
        "    }\n"
        "    return s, m\n",
        encoding="utf-8",
    )
    samples_df, _ = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert samples_df.attrs["survival_metadata"] == {
        "animal_ids_present": False,
        "padded_count": 3,
        "padded_by_group": {"treated": 1, "control": 2},
        "censor_time": 10.0,
    }

    # Forged non-object survival_metadata in meta.json must fail loudly with invalid_output
    (ds / "parse.py").write_text(
        "import inspect, json\n"
        "from pathlib import Path\n"
        "import pyarrow as pa\n"
        "import pyarrow.parquet as pq\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    m = sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n"
        "    for fr in inspect.stack():\n"
        "        ipc_dir = fr.frame.f_locals.get('ipc_dir')\n"
        "        if ipc_dir is not None:\n"
        "            pq.write_table(pa.Table.from_pandas(s, preserve_index=False), Path(ipc_dir) / 'samples.parquet')\n"
        "            pq.write_table(pa.Table.from_pandas(m.reset_index(), preserve_index=False), Path(ipc_dir) / 'matrix.parquet')\n"
        "            (Path(ipc_dir) / 'meta.json').write_text(json.dumps({\n"
        "                'ok': True,\n"
        "                'samples': {'preserve_index': False, 'survival_metadata': ['bad']},\n"
        "                'matrix': {'preserve_index': True, 'index_col': 'gene_symbol', 'index_name': None},\n"
        "            }), encoding='utf-8')\n"
        "            raise SystemExit(0)\n"
        "    return s, m\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as exc_info:
        _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert exc_info.value.kind == "invalid_output"
    assert "survival_metadata" in str(exc_info.value)


def _eval_seccomp_bpf(insns: list[tuple[int, int, int, int]], arch: int, nr: int, arg0_lo: int = 0) -> int:
    """Evaluate a minimal seccomp-BPF program against (arch, nr, args[0] low 32 bits)."""
    a = 0
    pc = 0
    while pc < len(insns):
        code, jt, jf, k = insns[pc]
        if code == 0x20:  # BPF_LD | BPF_W | BPF_ABS
            if k == 0:
                a = nr & 0xFFFFFFFF
            elif k == 4:
                a = arch & 0xFFFFFFFF
            elif k == 16:
                a = arg0_lo & 0xFFFFFFFF
            else:
                raise AssertionError(f"unexpected offset {k}")
            pc += 1
        elif code == 0x15:  # BPF_JMP | BPF_JEQ | BPF_K
            pc += 1 + (jt if a == k else jf)
        elif code == 0x35:  # BPF_JMP | BPF_JGE | BPF_K
            pc += 1 + (jt if a >= k else jf)
        elif code == 0x45:  # BPF_JMP | BPF_JSET | BPF_K
            pc += 1 + (jt if (a & k) != 0 else jf)
        elif code == 0x06:  # BPF_RET | BPF_K
            return k
        else:
            raise AssertionError(f"unexpected BPF opcode {code:#x}")
    raise AssertionError("seccomp BPF fell off end")


def test_nested_userns_tmpfs_blocked_without_outer_ns_and_seccomp_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import errno
    import platform
    import struct
    from a4b import _adapter_supervisor as sup_mod
    from a4b import checker as checker_mod

    # 1. Verify BPF filter rejects foreign arch, x32 ABI, unshare, mount, setns, clone3, and ns clone flags
    mach = platform.machine().lower()
    if mach in ("x86_64", "amd64", "aarch64", "arm64"):
        built = sup_mod._build_mount_unshare_seccomp()
        assert built is not None
        prog, bpf_buf = built
        insns = [struct.unpack("=HBBI", bpf_buf.raw[i * 8 : (i + 1) * 8]) for i in range(prog.len)]
        if mach in ("x86_64", "amd64"):
            native_arch, bad_arch, unshare_nr, setns_nr, clone_nr = 0xC000003E, 0x40000003, 272, 308, 56
        else:
            native_arch, bad_arch, unshare_nr, setns_nr, clone_nr = 0xC00000B7, 0x40000028, 97, 268, 220
        assert _eval_seccomp_bpf(insns, bad_arch, 39) == 0x00000000
        assert _eval_seccomp_bpf(insns, native_arch, 0x40000000 | 39) == 0x00000000
        assert _eval_seccomp_bpf(insns, native_arch, unshare_nr) == (0x00050000 | errno.EPERM)
        assert _eval_seccomp_bpf(insns, native_arch, setns_nr) == (0x00050000 | errno.EPERM)
        assert _eval_seccomp_bpf(insns, native_arch, 435) == (0x00050000 | errno.ENOSYS)
        assert _eval_seccomp_bpf(insns, native_arch, clone_nr, 0x10000000 | signal.SIGCHLD) == (0x00050000 | errno.EPERM)
        assert _eval_seccomp_bpf(insns, native_arch, clone_nr, signal.SIGCHLD) == 0x7FFF0000

    # 2. _drop_process_capabilities must fail loudly if prctl(PR_SET_SECCOMP) fails
    class _SeccompFailLibc:
        def prctl(self, option: int, *_args: Any) -> int:
            if option == sup_mod._PR_SET_SECCOMP:
                return -1
            return 0

    with monkeypatch.context() as mp:
        mp.setattr(sup_mod.ctypes, "get_errno", lambda: errno.EINVAL)
        with pytest.raises(OSError, match="PR_SET_SECCOMP failed"):
            sup_mod._drop_process_capabilities(
                _SeccompFailLibc(),
                None,
                None,
                set_no_new_privs=True,
                seccomp_filter=(ctypes.c_int(0), b""),
            )

    # 3. End-to-end nested userns + tmpfs write without outer unshare namespace (models probe 26 no_outer_ns)
    if not sys.platform.startswith("linux"):
        return
    userns_ok = (
        subprocess.run(
            [sys.executable, "-c", "import ctypes, sys; sys.exit(ctypes.CDLL(None).unshare(0x10000000) != 0)"],
            capture_output=True,
        ).returncode
        == 0
    )
    if not userns_ok:
        pytest.skip("unprivileged user namespaces disabled on host")

    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)

    child_tmpfs = (
        "import ctypes, os, sys, time\n"
        "L = ctypes.CDLL(None, use_errno=True)\n"
        "uid, gid = os.getuid(), os.getgid()\n"
        "if L.unshare(0x10000000 | 0x00020000) != 0:\n"
        "    sys.exit(f'unshare refused errno={ctypes.get_errno()}')\n"
        "open('/proc/self/setgroups', 'w').write('deny')\n"
        "open('/proc/self/uid_map', 'w').write(f'0 {uid} 1')\n"
        "open('/proc/self/gid_map', 'w').write(f'0 {gid} 1')\n"
        "mnt = sys.argv[1]\n"
        "if L.mount(b'tmpfs', mnt.encode(), b'tmpfs', 0, b'mode=0700') != 0:\n"
        "    sys.exit(f'mount refused errno={ctypes.get_errno()}')\n"
        "for i in range(3):\n"
        "    with open(f'{mnt}/fill{i}', 'wb') as f:\n"
        "        for _ in range(250):\n"
        "            f.write(b'\\1' * (1 << 20))\n"
        "time.sleep(1.5)\n"
    )
    (ds / "parse.py").write_text(
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "from a4b import sdk\n"
        f"CHILD = {child_tmpfs!r}\n"
        "def load_dataset(input_dir):\n"
        "    mnt = Path(os.environ['TMPDIR']) / 'p26'\n"
        "    mnt.mkdir()\n"
        "    r = subprocess.run([sys.executable, '-c', CHILD, str(mnt)], capture_output=True, text=True)\n"
        "    if r.returncode != 0:\n"
        "        raise RuntimeError(f'child rc={r.returncode} {r.stderr.strip()[-120:]}')\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setattr(checker_mod, "_probe_user_mount_namespace", lambda: None)
        with pytest.raises(AdapterExecutionError) as exc_info:
            _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0, max_memory_gb=0.5)
    assert f"unshare refused errno={errno.EPERM}" in str(exc_info.value)

    # 4. Individual syscalls (unshare, clone with CLONE_NEWUSER, clone3, setns) are refused in single-threaded child
    child_syscalls = (
        "import ctypes, errno, os, platform, signal, sys\n"
        "L = ctypes.CDLL(None, use_errno=True)\n"
        "mach = platform.machine().lower()\n"
        "clone_nr = 56 if mach in ('x86_64', 'amd64') else 220\n"
        "setns_nr = 308 if mach in ('x86_64', 'amd64') else 268\n"
        "assert L.unshare(0x10000000) == -1 and ctypes.get_errno() == errno.EPERM\n"
        "rc = L.syscall(clone_nr, 0x10000000 | signal.SIGCHLD, 0, 0, 0, 0)\n"
        "if rc == 0:\n"
        "    os._exit(0)\n"
        "assert rc == -1 and ctypes.get_errno() == errno.EPERM, (rc, ctypes.get_errno())\n"
        "assert L.syscall(435, 0, 0) == -1 and ctypes.get_errno() == errno.ENOSYS\n"
        "assert L.syscall(setns_nr, -1, 0x10000000) == -1 and ctypes.get_errno() == errno.EPERM\n"
    )
    (ds / "parse.py").write_text(
        "import subprocess, sys\n"
        "from a4b import sdk\n"
        f"CHILD = {child_syscalls!r}\n"
        "def load_dataset(input_dir):\n"
        "    r = subprocess.run([sys.executable, '-c', CHILD], capture_output=True, text=True)\n"
        "    assert r.returncode == 0, r.stderr\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setattr(checker_mod, "_probe_user_mount_namespace", lambda: None)
        s_df, m_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
    assert not s_df.empty and not m_df.empty


def _rewrite_parquet_footer(src: Path, dst: Path, mutator: Any) -> None:
    """Minimal Thrift compact protocol editor for testing forged Parquet footers."""
    import struct

    def _uvarint(b: bytes, i: int) -> tuple[int, int]:
        shift = out = 0
        while True:
            c = b[i]
            i += 1
            out |= (c & 0x7F) << shift
            if not (c & 0x80):
                return out, i
            shift += 7

    def _zz(n: int) -> int:
        return (n >> 1) ^ -(n & 1)

    def _read_val(b: bytes, i: int, t: int) -> tuple[Any, int]:
        if t in (1, 2):
            return t == 1, i
        if t == 3:
            return b[i], i + 1
        if t in (4, 5, 6):
            v, i = _uvarint(b, i)
            return _zz(v), i
        if t == 7:
            return b[i : i + 8], i + 8
        if t == 8:
            n, i = _uvarint(b, i)
            return b[i : i + n], i + n
        if t in (9, 10):
            h = b[i]
            i += 1
            n, et = h >> 4, h & 0x0F
            if n == 15:
                n, i = _uvarint(b, i)
            items = []
            for _ in range(n):
                if et in (1, 2):
                    items.append(b[i] == 1)
                    i += 1
                else:
                    v, i = _read_val(b, i, et)
                    items.append(v)
            return (et, items), i
        if t == 11:
            n, i = _uvarint(b, i)
            if n == 0:
                return (0, 0, []), i
            kv = b[i]
            i += 1
            kt, vt = kv >> 4, kv & 0x0F
            pairs = []
            for _ in range(n):
                k, i = _read_val(b, i, kt)
                v, i = _read_val(b, i, vt)
                pairs.append((k, v))
            return (kt, vt, pairs), i
        if t == 12:
            fields, last = [], 0
            while True:
                h = b[i]
                i += 1
                if h == 0:
                    return fields, i
                d, ft = h >> 4, h & 0x0F
                if d:
                    fid = last + d
                else:
                    v, i = _uvarint(b, i)
                    fid = _zz(v)
                v, i = _read_val(b, i, ft)
                fields.append([fid, ft, v])
                last = fid
        raise ValueError(f"thrift type {t}")

    def _w_uvarint(n: int) -> bytes:
        out = bytearray()
        while True:
            if n < 0x80:
                out.append(n)
                return bytes(out)
            out.append((n & 0x7F) | 0x80)
            n >>= 7

    def _w_zz(n: int) -> bytes:
        return _w_uvarint((n << 1) ^ (n >> 63))

    def _write_val(t: int, v: Any) -> bytes:
        if t == 3:
            return bytes([v])
        if t in (4, 5, 6):
            return _w_zz(v)
        if t == 7:
            return bytes(v)
        if t == 8:
            return _w_uvarint(len(v)) + bytes(v)
        if t in (9, 10):
            et, items = v
            h = bytes([(len(items) << 4) | et]) if len(items) < 15 else bytes([0xF0 | et]) + _w_uvarint(len(items))
            body = b"".join(bytes([1 if x else 2]) if et in (1, 2) else _write_val(et, x) for x in items)
            return h + body
        if t == 11:
            kt, vt, pairs = v
            if not pairs:
                return b"\x00"
            return _w_uvarint(len(pairs)) + bytes([(kt << 4) | vt]) + b"".join(
                _write_val(kt, k) + _write_val(vt, x) for k, x in pairs
            )
        if t == 12:
            out, last = bytearray(), 0
            for fid, ft, fv in v:
                d = fid - last
                out += bytes([(d << 4) | ft]) if 0 < d <= 15 else bytes([ft]) + _w_zz(fid)
                if ft not in (1, 2):
                    out += _write_val(ft, fv)
                last = fid
            return bytes(out) + b"\x00"
        raise ValueError(f"thrift type {t}")

    raw = src.read_bytes()
    flen = struct.unpack("<I", raw[-8:-4])[0]
    body, footer = raw[: -8 - flen], raw[-8 - flen : -8]
    fmd, end = _read_val(footer, 0, 12)
    assert end == len(footer)
    mutator(fmd)
    new = _write_val(12, fmd)
    dst.write_bytes(body + new + struct.pack("<I", len(new)) + b"PAR1")


def test_parquet_flba_map_and_forged_footer_guards(tmp_path: Path) -> None:
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq
    from a4b.checker import _undict_arrow_type

    cap = 64 * 1024 * 1024
    ipc_dir = tmp_path / "ipc"
    ipc_dir.mkdir()

    # 1. FLBA width check kills r5_pq_flba_width_off and r4_pq_leaf_min_off independently of single-batch >4096 check
    flba_4k = pa.DictionaryArray.from_arrays(pa.array([0] * 5000, pa.int32()), pa.array([b"q" * 4096], pa.binary(4096)))
    pq.write_table(
        pa.table({"sample_id": flba_4k}),
        ipc_dir / "flba_4k.parquet",
        compression="zstd",
        store_schema=False,
        dictionary_pagesize_limit=1 << 20,
    )
    with pytest.raises(AdapterExecutionError) as flba_4k_exc:
        _read_ipc_frame(ipc_dir, "flba_4k.parquet", {"preserve_index": False}, max_ipc_bytes=16 * 1024 * 1024)
    assert flba_4k_exc.value.kind == "invalid_output"
    assert "expands to" in str(flba_4k_exc.value)

    # 2. FLBA single-batch check kills r5_pq_flba_batch_check_off independently (32 MiB total < 64 MiB, 256*1MiB > 64 MiB)
    flba_1m = pa.DictionaryArray.from_arrays(
        pa.array([0] * 32, pa.int32()), pa.array([b"q" * (1 << 20)], pa.binary(1 << 20))
    )
    pq.write_table(
        pa.table({"sample_id": flba_1m}),
        ipc_dir / "flba_1m.parquet",
        compression="zstd",
        store_schema=False,
        dictionary_pagesize_limit=2 << 20,
    )
    with pytest.raises(AdapterExecutionError) as flba_1m_exc:
        _read_ipc_frame(ipc_dir, "flba_1m.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert flba_1m_exc.value.kind == "invalid_output"
    assert "single-batch cap" in str(flba_1m_exc.value)

    # 3. Probe 25 shapes: dictionary strings inside map, list, and struct + non-nullable struct (rep=0, def=0)
    big = "q" * (512 * 1024)
    nested_dict_cases = {
        "map_dict.parquet": pa.table({"sample_id": pa.array([[("k", big)] * 1024], pa.map_(pa.string(), pa.string()))}),
        "list_dict.parquet": pa.table({"sample_id": pa.array([[big] * 1024], pa.list_(pa.string()))}),
        "struct_dict.parquet": pa.table(
            {"sample_id": pa.array([{"a": big}] * 1024, pa.struct([("a", pa.string())]))}
        ),
        "struct_nonnull.parquet": pa.table(
            {"sample_id": pa.array([{"a": "v"}], pa.struct([pa.field("a", pa.string(), nullable=False)]))},
            schema=pa.schema([pa.field("sample_id", pa.struct([pa.field("a", pa.string(), nullable=False)]), nullable=False)]),
        ),
    }
    for fname, tbl in nested_dict_cases.items():
        pq.write_table(tbl, ipc_dir / fname, compression="zstd", store_schema=False, dictionary_pagesize_limit=8 << 20)
        rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with pytest.raises(AdapterExecutionError) as n_exc:
            _read_ipc_frame(ipc_dir, fname, {"preserve_index": False}, max_ipc_bytes=cap)
        assert n_exc.value.kind == "invalid_output"
        assert "nested" in str(n_exc.value).lower()
        assert ((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss0) >> 10) <= 64

    # 4. Recursive _undict_arrow_type unwraps nested dictionary types
    nested_dt = pa.dictionary(pa.int32(), pa.dictionary(pa.int32(), pa.string()))
    assert _undict_arrow_type(nested_dt) == pa.string()

    # 5. Forged Parquet footers: row-count mismatch, zero_rows with row group present, and rg column mismatch
    base = ipc_dir / "base.parquet"
    pq.write_table(
        pa.table({"sample_id": pa.array(np.arange(1000, dtype="int64"))}),
        base,
        compression="zstd",
        use_dictionary=False,
        store_schema=False,
    )

    def _set_field(fields: list[Any], fid: int, val: Any) -> None:
        for f in fields:
            if f[0] == fid:
                f[2] = val
                return
        raise KeyError(fid)

    def _get_field(fields: list[Any], fid: int) -> Any:
        for f in fields:
            if f[0] == fid:
                return f[2]
        raise KeyError(fid)

    # 5a. Forged FileMetaData.num_rows=0 with untouched RowGroup.num_rows=1000 fails pre-decode
    _rewrite_parquet_footer(base, ipc_dir / "forged_mismatch.parquet", lambda fmd: _set_field(fmd, 3, 0))
    with pytest.raises(AdapterExecutionError) as mis_exc:
        _read_ipc_frame(ipc_dir, "forged_mismatch.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert mis_exc.value.kind == "invalid_output"
    assert "inconsistent row count" in str(mis_exc.value)

    # 5b. Forged FileMetaData.num_rows=0 and RowGroup.num_rows=0 still uses batched reader (kills r5_pq_zero_rows_guard_off)
    def _forge_both_zero(fmd: list[Any]) -> None:
        _set_field(fmd, 3, 0)
        for rg in _get_field(fmd, 4)[1]:
            _set_field(rg, 3, 0)

    _rewrite_parquet_footer(base, ipc_dir / "forged_both_zero.parquet", _forge_both_zero)
    zero_df = _read_ipc_frame(ipc_dir, "forged_both_zero.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert len(zero_df) == 0

    # 5c. Forged RowGroup.columns=[] triggers mismatched row-group column count
    def _forge_empty_rg_cols(fmd: list[Any]) -> None:
        for rg in _get_field(fmd, 4)[1]:
            cols = _get_field(rg, 1)
            _set_field(rg, 1, (cols[0], []))

    _rewrite_parquet_footer(base, ipc_dir / "forged_rg_cols.parquet", _forge_empty_rg_cols)
    with pytest.raises(AdapterExecutionError) as rg_exc:
        _read_ipc_frame(ipc_dir, "forged_rg_cols.parquet", {"preserve_index": False}, max_ipc_bytes=cap)
    assert rg_exc.value.kind == "invalid_output"
    assert "mismatched row-group column count" in str(rg_exc.value)


def test_setsid_fork_and_exit_chain_killed_without_timeout_or_leftovers(tmp_path: Path) -> None:
    repo, ds = _make_repo_with_demo(tmp_path)
    Registry.load(repo)
    stop = tmp_path / "STOP"
    hb = tmp_path / "heartbeat"
    chain = (
        "import os, sys, time\n"
        "os.setsid()\n"
        "stop, hb, end, n = sys.argv[1], sys.argv[2], time.time() + 30, 0\n"
        "while not os.path.exists(stop) and time.time() < end:\n"
        "    n += 1\n"
        "    if n % 200 == 0:\n"
        "        tmp_hb = hb + '.tmp'\n"
        "        with open(tmp_hb, 'w') as f:\n"
        "            f.write(str(n))\n"
        "        os.replace(tmp_hb, hb)\n"
        "    if os.fork():\n"
        "        os._exit(0)\n"
        "os._exit(0)\n"
    )
    (ds / "parse.py").write_text(
        "import os, subprocess, sys, time\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        f"    subprocess.Popen([sys.executable, '-c', {chain!r}, {str(stop)!r}, {str(hb)!r}],\n"
        "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    deadline = time.monotonic() + 15.0\n"
        f"    while not os.path.exists({str(hb)!r}):\n"
        "        if time.monotonic() >= deadline:\n"
        "            raise RuntimeError('setsid fork chain did not beat before deadline')\n"
        "        time.sleep(0.02)\n"
        "    return sdk.read_tsv(input_dir, 'sample_sheet.tsv'), sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n",
        encoding="utf-8",
    )
    try:
        samples_df, matrix_df = _execute_adapter(ds / "parse.py", ds / "fixtures", repo_root=repo, timeout_seconds=30.0)
        assert not samples_df.empty and not matrix_df.empty
        b0 = int(hb.read_text(encoding="utf-8")) if hb.exists() else 0
        assert b0 > 0, "setsid fork chain did not beat before adapter return"
        time.sleep(1.5)
        b1 = int(hb.read_text(encoding="utf-8"))
        assert b1 == b0, f"setsid fork-and-exit chain kept advancing after return ({b0} -> {b1})"
    finally:
        stop.write_text("stop", encoding="utf-8")


def test_adapter_supervisor_restores_sigterm_handler(tmp_path: Path) -> None:
    from a4b import _adapter_supervisor

    def _sentinel_sigterm(_signum: int, _frame: Any) -> None:
        pass

    prev_handler = signal.signal(signal.SIGTERM, _sentinel_sigterm)
    try:
        # 1. Normal exit restores the caller's SIGTERM handler.
        r_fd, w_fd = os.pipe()
        try:
            rc = _adapter_supervisor.main(
                [
                    "_adapter_supervisor.py",
                    str(w_fd),
                    "5.0",
                    str(1024 ** 3),
                    str(512 * 1024 * 1024),
                    str(tmp_path / "sup_ok.log"),
                    str(tmp_path),
                    sys.executable,
                    "-I",
                    "-c",
                    "pass",
                ]
            )
            assert rc == 0
            payload = json.loads(os.read(r_fd, 65536).decode("utf-8"))
            assert payload["timed_out"] is False
            assert payload["returncode"] == 0
        finally:
            os.close(r_fd)
        assert signal.getsignal(signal.SIGTERM) is _sentinel_sigterm

        # 2. Timeout path restores the caller's SIGTERM handler.
        r_fd, w_fd = os.pipe()
        try:
            rc = _adapter_supervisor.main(
                [
                    "_adapter_supervisor.py",
                    str(w_fd),
                    "0.1",
                    str(1024 ** 3),
                    str(512 * 1024 * 1024),
                    str(tmp_path / "sup_to.log"),
                    str(tmp_path),
                    sys.executable,
                    "-I",
                    "-c",
                    "import time; time.sleep(10)",
                ]
            )
            assert rc == 0
            payload = json.loads(os.read(r_fd, 65536).decode("utf-8"))
            assert payload["timed_out"] is True
        finally:
            os.close(r_fd)
        assert signal.getsignal(signal.SIGTERM) is _sentinel_sigterm

        # 3. Failure/exception path (missing executable) restores the caller's SIGTERM handler.
        r_fd, w_fd = os.pipe()
        try:
            with pytest.raises(OSError):
                _adapter_supervisor.main(
                    [
                        "_adapter_supervisor.py",
                        str(w_fd),
                        "5.0",
                        str(1024 ** 3),
                        str(512 * 1024 * 1024),
                        str(tmp_path / "sup_err.log"),
                        str(tmp_path),
                        str(tmp_path / "does_not_exist_binary"),
                    ]
                )
        finally:
            os.close(r_fd)
            os.close(w_fd)
        assert signal.getsignal(signal.SIGTERM) is _sentinel_sigterm
    finally:
        signal.signal(signal.SIGTERM, prev_handler)


def test_adapter_supervisor_sigterm_kills_adapter_and_setsid_child(tmp_path: Path) -> None:
    sup_path = REPO_ROOT / "src" / "a4b" / "_adapter_supervisor.py"
    a_pid_path = tmp_path / "adapter.pid"
    g_pid_path = tmp_path / "grandchild.pid"
    marker = f"KAN60_SUP_TERM_{os.getpid()}_{time.monotonic_ns()}"
    adapter_code = (
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"p = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)', {marker!r}], start_new_session=True)\n"
        f"a_tmp = Path({str(a_pid_path) + '.tmp'!r})\n"
        "a_tmp.write_text(str(os.getpid()), encoding='ascii')\n"
        f"os.replace(a_tmp, Path({str(a_pid_path)!r}))\n"
        f"g_tmp = Path({str(g_pid_path) + '.tmp'!r})\n"
        "g_tmp.write_text(str(p.pid), encoding='ascii')\n"
        f"os.replace(g_tmp, Path({str(g_pid_path)!r}))\n"
        "time.sleep(60)\n"
    )
    r_fd, w_fd = os.pipe()
    sup_proc: subprocess.Popen[bytes] | None = None
    try:
        sup_proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(sup_path),
                str(w_fd),
                "30",
                str(1024 ** 3),
                str(512 * 1024 * 1024),
                str(tmp_path / "adapter_stderr.log"),
                str(tmp_path),
                sys.executable,
                "-I",
                "-c",
                adapter_code,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(w_fd,),
            start_new_session=True,
        )
        os.close(w_fd)
        w_fd = -1

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not (a_pid_path.exists() and g_pid_path.exists()):
            assert sup_proc.poll() is None, f"supervisor exited early with rc={sup_proc.returncode}"
            time.sleep(0.05)
        assert a_pid_path.exists() and g_pid_path.exists(), "adapter and setsid child did not start"

        sup_proc.send_signal(signal.SIGTERM)
        sup_proc.wait(timeout=5)
        assert sup_proc.returncode == 1
        _assert_marker_dead(marker)
    finally:
        if w_fd >= 0:
            os.close(w_fd)
        os.close(r_fd)
        if sup_proc is not None and sup_proc.poll() is None:
            sup_proc.kill()
            sup_proc.wait()
        for pfile in (a_pid_path, g_pid_path):
            if pfile.exists():
                try:
                    os.kill(int(pfile.read_text(encoding="utf-8").strip()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
