"""Trusted process supervisor for running `_adapter_runner.py` with full process-tree containment."""

from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import platform
try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX
    resource = None  # type: ignore[assignment]
import signal
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable

_PR_SET_CHILD_SUBREAPER = 36
_PR_SET_NO_NEW_PRIVS = 38
_PR_CAPBSET_DROP = 24
_PR_CAP_AMBIENT = 47
_PR_CAP_AMBIENT_CLEAR_ALL = 4
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2
_LINUX_CAPABILITY_VERSION_3 = 0x20080522


def _mount_private_devshm(max_memory_bytes: int) -> None:
    """Cap `/dev/shm` with a private tmpfs mount when inside a user+mount namespace."""
    if not sys.platform.startswith("linux") or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    shm_path = Path("/dev/shm")
    if not shm_path.exists():
        return
    target = os.path.realpath(shm_path).encode("utf-8")
    opts = f"size={max_memory_bytes},mode=1777".encode("ascii")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p]
        libc.mount.restype = ctypes.c_int
        rc = libc.mount(b"tmpfs", target, b"tmpfs", 0, opts)
    except (AttributeError, OSError) as exc:
        raise RuntimeError(f"Failed to mount private /dev/shm cap: {exc}") from exc
    if rc != 0:
        err_no = ctypes.get_errno()
        raise RuntimeError(f"Failed to mount private /dev/shm cap: {os.strerror(err_no)} (errno {err_no})")


def _is_private_devshm_capped(max_memory_bytes: int) -> bool:
    """Return True if `/dev/shm` exists and its filesystem capacity does not exceed `max_memory_bytes`."""
    if not sys.platform.startswith("linux") or not hasattr(os, "statvfs"):
        return False
    shm_path = Path("/dev/shm")
    if not shm_path.exists():
        return False
    try:
        st = os.statvfs(shm_path)
    except OSError:
        return False
    return (st.f_frsize * st.f_blocks) <= max_memory_bytes


def _build_mount_unshare_seccomp() -> tuple[Any, Any] | None:
    """Build a seccomp-BPF filter blocking mount, unshare, setns, namespace clone flags, and non-native/x32 arch syscalls."""
    mach = platform.machine().lower()
    if mach in ("x86_64", "amd64"):
        audit_arch = 0xC000003E
        blocked = (165, 166, 272, 428, 429, 430, 431, 432, 433, 442, 308)
        clone_nr = 56
        clone3_nr = 435
    elif mach in ("aarch64", "arm64"):
        audit_arch = 0xC00000B7
        blocked = (39, 40, 97, 428, 429, 430, 431, 432, 433, 442, 268)
        clone_nr = 220
        clone3_nr = 435
    else:
        return None

    bpf_ld_w_abs = 0x20
    bpf_jmp_jeq_k = 0x15
    bpf_jmp_jge_k = 0x35
    bpf_jmp_jset_k = 0x45
    bpf_ret_k = 0x06
    ret_kill = 0x00000000
    ret_allow = 0x7FFF0000
    ret_eperm = 0x00050000 | errno.EPERM
    ret_enosys = 0x00050000 | errno.ENOSYS
    clone_ns_mask = 0x7E020000

    insns: list[tuple[int, int, int, int]] = [
        (bpf_ld_w_abs, 0, 0, 4),
        (bpf_jmp_jeq_k, 1, 0, audit_arch),
        (bpf_ret_k, 0, 0, ret_kill),
        (bpf_ld_w_abs, 0, 0, 0),
        (bpf_jmp_jge_k, 0, 1, 0x40000000),
        (bpf_ret_k, 0, 0, ret_kill),  # kill x32 ABI syscalls sharing AUDIT_ARCH_X86_64
    ]
    for nr in blocked:
        insns.append((bpf_jmp_jeq_k, 0, 1, nr))
        insns.append((bpf_ret_k, 0, 0, ret_eperm))
    insns.append((bpf_jmp_jeq_k, 0, 1, clone3_nr))
    insns.append((bpf_ret_k, 0, 0, ret_enosys))
    insns.append((bpf_jmp_jeq_k, 0, 3, clone_nr))
    insns.append((bpf_ld_w_abs, 0, 0, 16))
    insns.append((bpf_jmp_jset_k, 0, 1, clone_ns_mask))
    insns.append((bpf_ret_k, 0, 0, ret_eperm))
    insns.append((bpf_ret_k, 0, 0, ret_allow))

    bpf_bytes = b"".join(struct.pack("=HBBI", c, jt, jf, k) for c, jt, jf, k in insns)
    bpf_buf = ctypes.create_string_buffer(bpf_bytes)

    class _SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    prog = _SockFprog(len(insns), ctypes.addressof(bpf_buf))
    return prog, bpf_buf


def _enable_child_subreaper() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except OSError:
        return False


def _count_uid_tasks() -> int | None:
    """Return total active Linux tasks/threads currently owned by this real UID, or None if unavailable."""
    if not sys.platform.startswith("linux") or not Path("/proc").is_dir():
        return None
    uid_str = str(os.getuid())
    total = 0
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/status", "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        owner_uid: str | None = None
        threads = 1
        for line in text.splitlines():
            if line.startswith("Uid:"):
                parts = line.split()
                if len(parts) >= 2:
                    owner_uid = parts[1]
            elif line.startswith("Threads:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    threads = int(parts[1])
        if owner_uid == uid_str:
            total += threads
    return total


def _drop_process_capabilities(
    libc: Any,
    cap_hdr: Any,
    cap_data: Any,
    *,
    set_no_new_privs: bool = False,
    seccomp_filter: tuple[Any, Any] | None = None,
) -> None:
    """Clear ambient, bounding, and effective/permitted/inheritable capabilities for the current process."""
    if libc is None:
        return
    libc.prctl(_PR_CAP_AMBIENT, _PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0)
    for cap in range(64):
        if libc.prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0) != 0 and ctypes.get_errno() in (errno.EINVAL, errno.EPERM):
            break
    if cap_hdr is not None and cap_data is not None:
        if libc.capset(ctypes.byref(cap_hdr), cap_data) != 0:
            raise OSError(ctypes.get_errno(), "capset failed")
    if set_no_new_privs and libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
    if seccomp_filter is not None:
        prog, _buf = seccomp_filter
        if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP failed")


def _new_cap_structs() -> tuple[Any, Any, Any] | tuple[None, None, None]:
    if not sys.platform.startswith("linux"):
        return None, None, None
    try:
        libc = ctypes.CDLL(None, use_errno=True)

        class _CapHeader(ctypes.Structure):
            _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

        class _CapData(ctypes.Structure):
            _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]

        return libc, _CapHeader(_LINUX_CAPABILITY_VERSION_3, 0), (_CapData * 2)()
    except OSError:
        return None, None, None


def _make_rlimit_preexec(
    max_memory_bytes: int,
    max_fsize_bytes: int,
    max_nofile: int = 2048,
    max_nproc: int | None = None,
) -> Callable[[], None] | None:
    if resource is None or not hasattr(resource, "RLIMIT_AS"):
        return None

    libc, cap_hdr, cap_data = _new_cap_structs()
    seccomp_filter = _build_mount_unshare_seccomp() if libc is not None else None

    def _apply_limits() -> None:
        for limit_name in ("RLIMIT_AS", "RLIMIT_DATA"):
            rlim = getattr(resource, limit_name, None)
            if rlim is None:
                continue
            _, cur_hard = resource.getrlimit(rlim)
            target = max_memory_bytes if cur_hard == resource.RLIM_INFINITY else min(max_memory_bytes, cur_hard)
            resource.setrlimit(rlim, (target, target))

        if hasattr(resource, "RLIMIT_CORE"):
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        if hasattr(resource, "RLIMIT_FSIZE"):
            _, cur_hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            target = max_fsize_bytes if cur_hard == resource.RLIM_INFINITY else min(max_fsize_bytes, cur_hard)
            resource.setrlimit(resource.RLIMIT_FSIZE, (target, target))

        if hasattr(resource, "RLIMIT_NOFILE"):
            cur_soft, cur_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            target_hard = max_nofile if cur_hard == resource.RLIM_INFINITY else min(max_nofile, cur_hard)
            target_soft = min(cur_soft, target_hard)
            resource.setrlimit(resource.RLIMIT_NOFILE, (target_soft, target_hard))

        if max_nproc is not None and hasattr(resource, "RLIMIT_NPROC"):
            _, cur_hard = resource.getrlimit(resource.RLIMIT_NPROC)
            target = max_nproc if cur_hard == resource.RLIM_INFINITY else min(max_nproc, cur_hard)
            resource.setrlimit(resource.RLIMIT_NPROC, (target, target))

        _drop_process_capabilities(
            libc,
            cap_hdr,
            cap_data,
            set_no_new_privs=True,
            seccomp_filter=seccomp_filter,
        )

    return _apply_limits


def _direct_children_fast(pid: int) -> list[int] | None:
    """Return direct child PIDs via `/proc/<pid>/task/*/children`, or None if unsupported."""
    task_dir = f"/proc/{pid}/task"
    try:
        tids = os.listdir(task_dir)
    except OSError:
        return None
    out: list[int] = []
    saw_children_file = False
    for tid in tids:
        cpath = f"{task_dir}/{tid}/children"
        try:
            with open(cpath, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
            saw_children_file = True
        except OSError:
            continue
        for tok in raw.split():
            try:
                out.append(int(tok))
            except ValueError:
                continue
    return out if saw_children_file else None


def _is_live_proc(pid: int, state: str) -> bool:
    """Return True if process is non-zombie or is a zombie leader with live worker threads."""
    if state != "Z":
        return True
    try:
        return len(os.listdir(f"/proc/{pid}/task")) > 1
    except PermissionError:
        return True
    except OSError:
        return False


def _scan_proc_descendants(root_pid: int) -> list[int]:
    """Return all non-zombie descendant PIDs of `root_pid` from Linux `/proc`."""
    children: dict[int, list[int]] = {}
    states: dict[int, str] = {}
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                line = fh.read()
        except OSError:
            continue
        rparen = line.rfind(")")
        if rparen < 0:
            continue
        parts = line[rparen + 2 :].split()
        if len(parts) < 2:
            continue
        try:
            ppid = int(parts[1])
        except ValueError:
            continue
        states[pid] = parts[0]
        children.setdefault(ppid, []).append(pid)

    descendants: list[int] = []
    queue = list(children.get(root_pid, ()))
    seen = {root_pid}
    while queue:
        pid = queue.pop()
        if pid in seen:
            continue
        seen.add(pid)
        state = states.get(pid, "")
        if state and _is_live_proc(pid, state):
            descendants.append(pid)
        queue.extend(children.get(pid, ()))
    return descendants


def _parse_proc_status_rss_kb(path: str) -> tuple[int | None, int, int]:
    """Read (RssAnon, RssShmem, VmRSS) in KiB from a `/proc/.../status` file."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    rss_anon_kb: int | None = None
    rss_shmem_kb = 0
    vm_rss_kb = 0
    for line in text.splitlines():
        if line.startswith("RssAnon:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_anon_kb = int(parts[1])
        elif line.startswith("RssShmem:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_shmem_kb = int(parts[1])
        elif line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                vm_rss_kb = int(parts[1])
    return rss_anon_kb, rss_shmem_kb, vm_rss_kb


def _open_proc_fd_scandir(pid: int) -> Any | None:
    """Open `/proc/<pid>/fd`, falling back to a live thread's `/task/<tid>/fd` for zombie leaders."""
    try:
        return os.scandir(f"/proc/{pid}/fd")
    except OSError:
        pass
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return None
    for tid in tids:
        try:
            return os.scandir(f"/proc/{pid}/task/{tid}/fd")
        except OSError:
            continue
    return None


def _descendant_rss_bytes(root_pid: int) -> int:
    """Sum anonymous + shmem RSS and unmapped memfd/shm fd bytes across descendants of `root_pid`."""
    anon_total = 0
    shmem_rss_total = 0
    fd_shmem_total = 0
    seen_inodes: set[tuple[int, int]] = set()
    for pid in _scan_proc_descendants(root_pid):
        try:
            rss_anon_kb, rss_shmem_kb, vm_rss_kb = _parse_proc_status_rss_kb(f"/proc/{pid}/status")
        except OSError:
            continue
        if rss_anon_kb is None and vm_rss_kb == 0:
            try:
                tids = os.listdir(f"/proc/{pid}/task")
            except OSError:
                tids = []
            for tid in tids:
                if tid == str(pid):
                    continue
                try:
                    t_anon, t_shmem, t_vm = _parse_proc_status_rss_kb(f"/proc/{pid}/task/{tid}/status")
                except OSError:
                    continue
                if t_anon is not None or t_vm > 0:
                    rss_anon_kb, rss_shmem_kb, vm_rss_kb = t_anon, t_shmem, t_vm
                    break
        if rss_anon_kb is not None:
            anon_total += rss_anon_kb * 1024
            shmem_rss_total += rss_shmem_kb * 1024
        else:
            anon_total += vm_rss_kb * 1024

        fd_entries = _open_proc_fd_scandir(pid)
        if fd_entries is None:
            continue
        with fd_entries:
            for entry in fd_entries:
                try:
                    target = os.readlink(entry.path)
                except OSError:
                    continue
                if not (target.startswith("/memfd:") or target.startswith("/dev/shm/")):
                    continue
                try:
                    st = os.stat(entry.path)
                except OSError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen_inodes:
                    continue
                seen_inodes.add(key)
                fd_shmem_total += st.st_blocks * 512
    return anon_total + max(shmem_rss_total, fd_shmem_total)


def _reap_children(runner_proc: subprocess.Popen[bytes] | None = None) -> None:
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid <= 0:
            return
        if runner_proc is not None and pid == runner_proc.pid:
            runner_proc.returncode = -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)


def _kill_process_group(pgid: int) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass


def _kill_all_descendants(
    sup_pid: int, runner_pgid: int | None, runner_proc: subprocess.Popen[bytes] | None = None
) -> list[int]:
    """Kill the runner process group and all Linux `/proc` descendants; return any surviving PIDs."""
    if runner_pgid is not None:
        _kill_process_group(runner_pgid)
    sup_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None

    if not sys.platform.startswith("linux") or not Path("/proc").is_dir():
        return []

    for _ in range(200):
        _reap_children(runner_proc)
        fast_children = _direct_children_fast(sup_pid)
        if fast_children is not None:
            # Stop each discovered child before recursing so fast fork-and-exit chains cannot outrun the walk.
            queue = list(fast_children)
            seen = {sup_pid}
            targets: list[int] = []
            pgids: set[int] = set()
            while queue:
                pid = queue.pop()
                if pid in seen:
                    continue
                seen.add(pid)
                try:
                    os.kill(pid, signal.SIGSTOP)
                except OSError:
                    pass
                targets.append(pid)
                if hasattr(os, "getpgid"):
                    try:
                        pgid = os.getpgid(pid)
                        if pgid > 1 and pgid != sup_pgid:
                            pgids.add(pgid)
                    except OSError:
                        pass
                sub = _direct_children_fast(pid)
                if sub:
                    queue.extend(sub)
            if runner_pgid is not None:
                _kill_process_group(runner_pgid)
            for pgid in pgids:
                _kill_process_group(pgid)
            for pid in targets:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            _reap_children(runner_proc)
            if not _direct_children_fast(sup_pid) and not _scan_proc_descendants(sup_pid):
                break
            time.sleep(0.005 if targets else 0.01)
            continue

        pids = _scan_proc_descendants(sup_pid)
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, signal.SIGSTOP)
            except OSError:
                pass
        pids = list(dict.fromkeys([*pids, *_scan_proc_descendants(sup_pid)]))
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        _reap_children(runner_proc)
        if not _scan_proc_descendants(sup_pid):
            break
        time.sleep(0.02)
    _reap_children(runner_proc)
    return _scan_proc_descendants(sup_pid)


def _write_sup_meta_fd(fd: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload).encode("utf-8")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()


def main(argv: list[str]) -> int:
    if len(argv) < 8:
        print("usage: _adapter_supervisor.py <sup_meta_fd> <timeout_s> <mem_bytes> <fsize_bytes> <stderr_log> <cwd> <cmd...>", file=sys.stderr)
        return 2

    try:
        sup_meta_fd = int(argv[1])
    except ValueError:
        print(f"invalid supervisor telemetry fd: {argv[1]!r}", file=sys.stderr)
        return 2
    if sup_meta_fd < 3:
        print(f"invalid supervisor telemetry fd (<3): {sup_meta_fd}", file=sys.stderr)
        return 2

    timeout_seconds = float(argv[2])
    max_memory_bytes = int(argv[3])
    max_fsize_bytes = int(argv[4])
    stderr_log_path = Path(argv[5])
    runner_cwd = argv[6]
    runner_cmd = argv[7:]

    subreaper_active = _enable_child_subreaper()
    is_linux = sys.platform.startswith("linux") and Path("/proc").is_dir()
    sup_pid = os.getpid()

    if not is_linux or not subreaper_active:
        _write_sup_meta_fd(
            sup_meta_fd,
            {
                "timed_out": False,
                "tree_oom": False,
                "tree_rss_bytes": 0,
                "returncode": None,
                "subreaper_active": subreaper_active,
                "containment_error": (
                    "Process-tree containment unavailable "
                    "(requires Linux /proc and PR_SET_CHILD_SUBREAPER)"
                ),
            },
        )
        return 0

    _mount_private_devshm(max_memory_bytes)
    sup_libc, sup_cap_hdr, sup_cap_data = _new_cap_structs()
    _drop_process_capabilities(sup_libc, sup_cap_hdr, sup_cap_data)
    user_mount_ns_active = bool(
        os.environ.pop("A4B_SUP_USERNS", None) == "1"
        and hasattr(os, "geteuid")
        and os.geteuid() == 0
    )
    private_devshm_active = _is_private_devshm_capped(max_memory_bytes)
    env_max_nproc = os.environ.pop("A4B_SUP_MAX_NPROC", None)
    if env_max_nproc is not None and env_max_nproc.isdigit():
        max_nproc = int(env_max_nproc)
    else:
        cur_tasks = _count_uid_tasks()
        max_nproc = max(cur_tasks + 256, 256) if cur_tasks is not None else 512

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(1)

    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm) if is_main_thread else None

    try:
        with open(stderr_log_path, "wb") as err_fh:
            proc = subprocess.Popen(
                runner_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                cwd=runner_cwd,
                start_new_session=True,
                close_fds=True,
                preexec_fn=_make_rlimit_preexec(max_memory_bytes, max_fsize_bytes, max_nproc=max_nproc),
            )

        runner_pgid: int | None = proc.pid
        timed_out = False
        tree_oom = False
        tree_rss_bytes = 0
        rc: int | None = None
        remaining: list[int] = []
        deadline = time.monotonic() + timeout_seconds
        tick = 0

        try:
            while True:
                _reap_children(proc)
                rc = proc.poll()
                if rc is not None:
                    break
                if is_linux and (tick % 2 == 0):
                    tree_rss_bytes = _descendant_rss_bytes(sup_pid)
                    if tree_rss_bytes > max_memory_bytes:
                        tree_oom = True
                        break
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    break
                tick += 1
                time.sleep(min(0.02, max(0.005, deadline - now)))
        finally:
            _kill_all_descendants(sup_pid, runner_pgid, proc)
            if rc is None:
                try:
                    rc = proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    _kill_all_descendants(sup_pid, runner_pgid, proc)
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    rc = proc.wait()
            remaining = _kill_all_descendants(sup_pid, runner_pgid, proc)
            if remaining:
                time.sleep(0.05)
                remaining = _kill_all_descendants(sup_pid, runner_pgid, proc)

        containment_error: str | None = None
        if remaining:
            containment_error = f"Adapter descendant processes remained alive after containment cleanup: {remaining}"

        _write_sup_meta_fd(
            sup_meta_fd,
            {
                "timed_out": timed_out,
                "tree_oom": tree_oom,
                "tree_rss_bytes": tree_rss_bytes,
                "returncode": rc,
                "subreaper_active": subreaper_active,
                "user_mount_ns": user_mount_ns_active,
                "private_devshm": private_devshm_active,
                "containment_error": containment_error,
            },
        )
        return 0
    finally:
        if is_main_thread and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
