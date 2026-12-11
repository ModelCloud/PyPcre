"""Measure the batched :func:`pcre.parallel_map` workload.

Install PyPcre into the interpreter and run from the repository root::

    python3 benchmarks/parallel_map_hotpath.py
    PYPCRE_PARALLEL_SUBJECTS=48 python3.14t benchmarks/parallel_map_hotpath.py --method findall

On macOS, use the same scheduler policy for both A/B runs and use the twelve
performance-tier logical workers exposed by this host, for example::

    taskpolicy -t 1 -l 1 env PYPCRE_PARALLEL_WORKERS=12 python3 benchmarks/parallel_map_hotpath.py

macOS exposes the performance/efficiency cluster counts but not a portable
per-process CPU mask; the benchmark prints both counts so a run cannot be
mistaken for a hard CPU pin.

The subjects are intentionally large enough for PCRE2 to amortize worker
startup and queueing.  This reports the serial baseline, threaded execution,
and the speedup while preserving result order.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from argparse import ArgumentParser
from collections.abc import Callable

import pcre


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
    method = parser.parse_args().method

    pattern = pcre.compile(r"\d+", pcre.Flag.THREADS)
    width = len(str(SUBJECT_COUNT))
    markers = [f"{index:0{width}d}" for index in range(SUBJECT_COUNT)]
    subjects = ["x" * (SUBJECT_SIZE - width) + marker for marker in markers]
    run_one = getattr(pattern, method)
    serial = lambda: [run_one(subject) for subject in subjects]
    parallel = lambda: pattern.parallel_map(
        subjects, method=method, max_workers=WORKERS
    )

    for run in (serial, parallel):
        result = run()
        if method == "search":
            values = [match.group() if match is not None else None for match in result]
            expected = markers
        else:
            values = result
            expected = [[marker] for marker in markers]
        if values != expected:
            raise AssertionError(f"{method} returned unexpected matches or result order")

    serial_ms = _best_ms(serial)
    parallel_ms = _best_ms(parallel)
    print(
        f"{_topology()} method={method} subjects={SUBJECT_COUNT} size={SUBJECT_SIZE} "
        f"workers={WORKERS} runs={RUNS} "
        f"serial={serial_ms:.3f}ms parallel={parallel_ms:.3f}ms "
        f"speedup={serial_ms / parallel_ms:.2f}x"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
