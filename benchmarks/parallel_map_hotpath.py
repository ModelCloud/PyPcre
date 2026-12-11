"""Measure the batched :func:`pcre.parallel_map` workload.

Install PyPcre into the interpreter and run from the repository root::

    python3 benchmarks/parallel_map_hotpath.py --jit off
    PYPCRE_PARALLEL_SUBJECTS=48 python3.14t benchmarks/parallel_map_hotpath.py --method findall

On macOS, use the same scheduler policy for both A/B runs and use the twelve
performance-tier logical workers exposed by this host, for example::

    taskpolicy -t 1 -l 1 env PYPCRE_PARALLEL_WORKERS=12 python3 benchmarks/parallel_map_hotpath.py

macOS exposes the performance/efficiency cluster counts but not a portable
per-process CPU mask; the benchmark prints both counts so a run cannot be
mistaken for a hard CPU pin.

The subjects are intentionally large enough for PCRE2 to amortize worker
startup and queueing.  This reports the serial baseline, threaded execution,
and the speedup while preserving result order. The untimed correctness run
also records whether the API submitted work, the executor capacity, and the
number of tasks. The executor may run fewer tasks simultaneously.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from argparse import ArgumentParser
from collections.abc import Callable
from unittest.mock import patch

import pcre
import pcre_ext_c
from pcre import pcre as core


SUBJECT_COUNT = int(os.getenv("PYPCRE_PARALLEL_SUBJECTS", "16"))
SUBJECT_SIZE = int(os.getenv("PYPCRE_PARALLEL_SIZE", str(1024 * 1024)))
RUNS = int(os.getenv("PYPCRE_PARALLEL_RUNS", "5"))
WORKERS = int(os.getenv("PYPCRE_PARALLEL_WORKERS", "12"))


def _topology() -> str:
    if sys.platform != "darwin":
        return "topology=non-darwin"
    values: list[str] = []
    for name in ("hw.perflevel0.logicalcpu", "hw.perflevel1.logicalcpu"):
        try:
            value = subprocess.check_output(
                ["sysctl", "-n", name], text=True, stderr=subprocess.DEVNULL
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            value = "unknown"
        values.append(value)
    return f"performance_logical={values[0]} efficiency_logical={values[1]}"


def _best_ms(fn: Callable[[], object]) -> float:
    callable_fn = fn  # Keep the timed call outside the loop's attribute lookup.
    best = float("inf")
    for _ in range(RUNS):
        started = time.perf_counter()
        callable_fn()
        best = min(best, (time.perf_counter() - started) * 1000.0)
    return best


def main() -> int:
    parser = ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--method", choices=("search", "findall"), default="search")
    parser.add_argument("--jit", choices=("auto", "on", "off"), default="auto")
    args = parser.parse_args()
    method = args.method
    flags = {"auto": 0, "on": pcre.Flag.JIT, "off": pcre.Flag.NO_JIT}[args.jit]

    pattern = pcre.compile(r"\d+", pcre.Flag.THREADS | flags)
    width = len(str(SUBJECT_COUNT))
    markers = [f"{index:0{width}d}" for index in range(SUBJECT_COUNT)]
    subjects = ["x" * (SUBJECT_SIZE - width) + marker for marker in markers]
    run_one = getattr(pattern, method)
    serial = lambda: [run_one(subject) for subject in subjects]
    parallel = lambda: pattern.parallel_map(
        subjects, method=method, max_workers=WORKERS
    )

    dispatch = "inline"
    pool_capacity = 0
    task_count = 0
    original_submit = core.submit_thread_pool_tasks

    def record_submission(tasks, *, max_workers=None):
        nonlocal dispatch, pool_capacity, task_count
        futures, pool_capacity = original_submit(tasks, max_workers=max_workers)
        dispatch = "pool"
        task_count = len(tasks)
        return futures, pool_capacity

    def verify(result):
        if method == "search":
            values = [match.group() if match is not None else None for match in result]
            expected = markers
        else:
            values = result
            expected = [[marker] for marker in markers]
        if values != expected:
            raise AssertionError(f"{method} returned unexpected matches or result order")

    verify(serial())
    with patch.object(core, "submit_thread_pool_tasks", record_submission):
        verify(parallel())

    serial_ms = _best_ms(serial)
    parallel_ms = _best_ms(parallel)
    print(
        f"{_topology()} method={method} subjects={SUBJECT_COUNT} size={SUBJECT_SIZE} "
        f"workers_requested={WORKERS} dispatch={dispatch} "
        f"pool_capacity={pool_capacity} tasks={task_count} runs={RUNS} "
        f"python={sys.version.split()[0]} "
        f"pcre2={pcre_ext_c.get_library_version().split()[0]} jit={pattern.jit} "
        f"gil_enabled={getattr(sys, '_is_gil_enabled', lambda: True)()} "
        f"serial={serial_ms:.3f}ms parallel_map={parallel_ms:.3f}ms "
        f"speedup={serial_ms / parallel_ms:.2f}x"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
