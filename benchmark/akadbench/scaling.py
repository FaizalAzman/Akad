"""Runtime scaling: one clean batch per book size, every tool, repeated runs.

    uv run python -m akadbench.scaling --sizes 10000 20000 50000 100000 --reps 3

Each measurement starts a fresh adapter process on one batch. Recorded:
`runtime_s` as reported by the adapter (load + validate, no interpreter
start-up), the wall time of the whole process, and the peak working set of
the adapter process (Windows; child processes of the adapter are not included).
The first run per (tool, size) is a warm-up and is not recorded.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

import pandas as pd

from akadbench import batchio, gen
from akadbench.harness import ROOT, RUNS, tool_python

SCALING = RUNS / "scaling"


class _Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def _peak_mb(proc: subprocess.Popen) -> float | None:
    """Peak working set of the launched process only.

    On Windows a virtual-environment python.exe is a small launcher that starts the
    real interpreter as a child, so this number is the launcher's (a few MB). It is
    kept for the record; use the job-object numbers below for memory.
    """
    if sys.platform != "win32":
        return None
    counters = _Counters()
    counters.cb = ctypes.sizeof(counters)
    get = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    get.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
    ok = get(int(proc._handle), ctypes.byref(counters), counters.cb)  # noqa: SLF001
    return counters.PeakWorkingSetSize / 2**20 if ok else None


# ── Windows job object: memory of the whole process tree of one measurement ──
class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in
                ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                 "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.QueryInformationJobObject.restype = wintypes.BOOL
    k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                              wintypes.LPVOID]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


def _job_start(proc: subprocess.Popen):
    """Put the process into a new job, so that its children are accounted with it."""
    if sys.platform != "win32":
        return None
    k32 = _kernel32()
    job = k32.CreateJobObjectW(None, None)
    if not job or not k32.AssignProcessToJobObject(job, int(proc._handle)):  # noqa: SLF001
        return None
    return job


def _job_peak(job) -> dict:
    """Peak committed memory of the job (all processes together, and the largest single
    process) in MB, and the number of processes the job has seen."""
    if not job:
        return {"tree_peak_mb": None, "largest_process_peak_mb": None, "processes": None}
    k32 = _kernel32()
    ext, acc = _ExtendedLimit(), _Accounting()
    ok1 = k32.QueryInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext), None)
    ok2 = k32.QueryInformationJobObject(job, 1, ctypes.byref(acc), ctypes.sizeof(acc), None)
    k32.CloseHandle(job)
    return {"tree_peak_mb": ext.PeakJobMemoryUsed / 2**20 if ok1 else None,
            "largest_process_peak_mb": ext.PeakProcessMemoryUsed / 2**20 if ok1 else None,
            "processes": int(acc.TotalProcesses) if ok2 else None}


def book(n_fac: int) -> Path:
    folder = SCALING / f"n{n_fac}"
    if not (folder / "meta.json").exists():
        b = gen.batch(gen.generate(gen.GenConfig(n_fac=n_fac, seed=301, label="S1")), gen.month_index("2024-12"))
        batchio.write(b, folder, {"batch_id": folder.name, "kind": "scaling", "n_fac": n_fac,
                                  "rows": {k: len(v) for k, v in b.items()}})
    return folder


def once(tool: str, folder: Path, adapter: str = "adapter.py", extra: list[str] | None = None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        started = time.perf_counter()
        proc = subprocess.Popen(  # noqa: S603
            [tool_python(tool), str(ROOT / "tools" / tool / adapter), "--out", tmp, *(extra or []), str(folder)],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        job = _job_start(proc)
        _, err = proc.communicate()
        wall = time.perf_counter() - started
        peak = _peak_mb(proc)
        tree = _job_peak(job)
        if proc.returncode:
            raise RuntimeError(f"{tool} failed on {folder.name}: {err[-1500:]}")
        result = json.loads((Path(tmp) / f"{folder.name}.json").read_text(encoding="utf-8"))
    alarms = sorted(r for r, e in result["rules"].items() if e["status"] != "PASS")
    return {"runtime_s": result["runtime_s"], "process_s": wall, "peak_mb": peak, "alarms": " ".join(alarms), **tree}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[10_000, 20_000, 50_000, 100_000])
    parser.add_argument("--tools", nargs="+", default=["dbt", "gx", "pandera", "akad"])
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--memory", action="store_true",
                        help="one run per tool and size, written to memory_raw.csv (peak memory of the process tree)")
    args = parser.parse_args()
    if args.memory:
        out = RUNS / "tables" / "memory_raw.csv"
        # keep the rows of other tools and sizes: a later pass for one tool adds to the file
        again = {(tool, n_fac) for tool in args.tools for n_fac in args.sizes}
        rows = [r for r in (pd.read_csv(out).to_dict("records") if out.exists() else [])
                if (r["tool"], r["n_fac"]) not in again]
        for n_fac in args.sizes:
            folder = book(n_fac)
            meta = batchio.meta(folder)
            for tool in args.tools:
                rows.append({"tool": tool, "n_fac": n_fac, "snapshot_rows": meta["rows"]["snapshot"],
                             **once(tool, folder)})
                print(rows[-1], flush=True)
                pd.DataFrame(rows).to_csv(out, index=False)
        return 0
    out = RUNS / "tables" / "scaling_raw.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = pd.read_csv(out).to_dict("records") if out.exists() else []
    done = {(r["tool"], r["n_fac"]) for r in rows}
    for n_fac in args.sizes:
        folder = book(n_fac)
        meta = batchio.meta(folder)
        for tool in args.tools:
            if (tool, n_fac) in done:
                continue
            once(tool, folder)                                   # warm-up
            for rep in range(args.reps):
                rows.append({"tool": tool, "n_fac": n_fac, "snapshot_rows": meta["rows"]["snapshot"], "rep": rep,
                             **once(tool, folder)})
                print(rows[-1], flush=True)
            pd.DataFrame(rows).to_csv(out, index=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
