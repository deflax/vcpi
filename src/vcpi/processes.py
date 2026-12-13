"""On-demand OS resource reporting; never queries audio/plugin owners."""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time
from typing import NamedTuple, TYPE_CHECKING

import psutil

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


class _Snapshot(NamedTuple):
    timestamp: float
    cpu: float
    rss: int
    status: str
    name: str
    count: int
    threads: dict[int, float] | None


def _snapshot(process: psutil.Process) -> _Snapshot:
    # is_running checks creation time too, protecting against PID reuse.
    if not process.is_running():
        raise psutil.NoSuchProcess(process.pid)
    with process.oneshot():
        cpu = process.cpu_times()
        memory = process.memory_info().rss
        status = process.status()
        name = process.name()
        count = process.num_threads()
    try:
        threads = {item.id: item.user_time + item.system_time
                   for item in process.threads()}
    except (psutil.AccessDenied, NotImplementedError):
        threads = None
    return _Snapshot(time.monotonic(), cpu.user + cpu.system, memory, status, name, count, threads)


def _clean(text: str) -> str:
    return "".join(char if char.isprintable() else "?" for char in text)


def _thread_name(pid: int, tid: int, local_names: dict[int | None, str]) -> str:
    if pid == os.getpid() and tid in local_names:
        return _clean(local_names[tid])
    try:
        comm = Path(f"/proc/{pid}/task/{tid}/comm")
        return _clean(comm.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return "thread"


def render_processes(host: VcpiCore, *, show_all: bool = False,
                     sort_by: str | None = None) -> str:
    """Sample the daemon tree over 200 ms, with process totals and thread CPU."""
    root = psutil.Process(os.getpid())
    processes = [root, *root.children(recursive=True)]
    roles = {root.pid: "daemon", host.engine.owner_pid: "audio"}
    render_threads = {
        (host.engine.owner_pid, host.engine.output_realtime.get("thread_id")): "output render",
    }
    for index, track in enumerate(host.engine.tracks, 1):
        if track is not None and track.worker_pid:
            roles[track.worker_pid] = f"track {index}"
            render_threads[(track.worker_pid, track.worker_realtime.get("thread_id"))] = f"track {index} render"
    processes.sort(key=lambda process: (process.pid != root.pid, process.pid))
    before = {}
    notes = []
    for process in processes:
        try:
            before[process.pid] = _snapshot(process)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            notes.append(f"PID {process.pid}: access denied")
    time.sleep(0.2)
    local_names = {thread.native_id: thread.name for thread in threading.enumerate()}
    rows = [("PID", "TID", "ROLE / NAME", "STATE", "CPU%", "RSS MiB", "THR")]
    hidden = 0
    samples = []
    for process in processes:
        first = before.get(process.pid)
        if first is None:
            continue
        try:
            last = _snapshot(process)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            notes.append(f"PID {process.pid}: access denied")
            continue
        elapsed = last.timestamp - first.timestamp
        cpu = max(0.0, last.cpu - first.cpu) * 100 / elapsed
        samples.append((process.pid, first, last, elapsed, cpu))
    if sort_by == "cpu":
        samples.sort(key=lambda sample: -sample[4])
    elif sort_by == "mem":
        samples.sort(key=lambda sample: -sample[2].rss)
    for pid, first, last, elapsed, cpu in samples:
        role = roles.get(pid, "child")
        rows.append((str(pid), "-", f"{role}: {_clean(last.name)}",
                     last.status, f"{cpu:.1f}", f"{last.rss / 1048576:.1f}", str(last.count)))
        if last.threads is None:
            notes.append(f"PID {pid}: thread details unavailable")
            continue
        threads = sorted(last.threads.items())
        if sort_by == "cpu":
            threads.sort(key=lambda item: (
                -max(0.0, item[1] - first.threads[item[0]])
                if first.threads is not None and item[0] in first.threads
                else float("inf")))
        for tid, total in threads:
            previous = first.threads.get(tid) if first.threads is not None else None
            usage = (f"{max(0.0, total - previous) * 100 / elapsed:.1f}"
                     if previous is not None else "-")
            name = render_threads.get((pid, tid)) or _thread_name(pid, tid, local_names)
            generic = name in ("thread", "python", "python3", last.name)
            if not show_all and tid != pid and generic and usage == "0.0":
                hidden += 1
                continue
            rows.append((str(pid), str(tid),
                         "  " + name,
                         "-", usage, "-", "-"))
    widths = [max(len(row[column]) for row in rows) for column in range(7)]
    lines = ["vcpi processes and threads (CPU sampled over ~200 ms)"]
    lines.extend("  ".join(value.ljust(widths[index]) if index < 4
                           else value.rjust(widths[index])
                           for index, value in enumerate(row)).rstrip()
                 for row in rows)
    lines.append("CPU: 100% = one core; process totals include threads. RSS is shared by threads.")
    lines.append("'-' = not applicable or no CPU baseline; exited tasks are omitted.")
    if hidden:
        lines.append(f"{hidden} idle unnamed threads hidden; use 'ps --all' to show them. Totals include hidden threads.")
    lines.extend(notes)
    return "\n".join(lines)
