"""
Head-to-head ``split`` benchmark of PyPcre vs stdlib ``re`` and the ``regex`` package.

Run with:
    python3 benchmarks/split_bench.py

Each workload splits 100,000 space-separated tokens. The result is the median
of three batches, using the fastest of seven runs in each batch. Compiled
patterns are reused and PyPcre JIT is enabled by default where applicable.
"""

from __future__ import annotations

import re as stdlib_re
import statistics
import sys
import time
from typing import Any

try:
    import regex
except ImportError:  # pragma: no cover - optional competitor
    regex = None  # type: ignore[assignment]

import pcre


def _median_best_ms(fn: Any, runs: int = 7, batches: int = 3) -> float:
    best_times: list[float] = []
    for _ in range(batches):
        times: list[float] = []
        for _ in range(runs):
            start = time.perf_counter()
            fn()
            times.append((time.perf_counter() - start) * 1000.0)
        best_times.append(min(times))
    return statistics.median(best_times)


def _bench_split(label: str, pattern: Any, text: Any) -> dict[str, float | None]:
    re_pat = stdlib_re.compile(pattern)
    re_time = _median_best_ms(lambda: re_pat.split(text))

    regex_time: float | None = None
    if regex is not None:
        regex_pat = regex.compile(pattern)
        regex_time = _median_best_ms(lambda: regex_pat.split(text))

    pc_pat = pcre.compile(pattern)
    pc_time = _median_best_ms(lambda: pc_pat.split(text))

    return {
        "label": label,
        "re": re_time,
        "regex": regex_time,
        "pcre": pc_time,
    }


def main() -> int:
    text = " ".join(f"w{i}" for i in range(100_000))

    rows: list[dict[str, Any]] = [
        _bench_split("Delimiter no group", r"\s+", text),
        _bench_split("Delimiter with group", r"(\s+)", text),
        _bench_split("Single char", r" ", text),
        _bench_split("Single char with group", r"( )", text),
        _bench_split("Empty pattern", r"", text),
    ]

    print("\n| Workload | re (ms) | regex (ms) | PyPcre (ms) | edge vs re | edge vs regex |")
    print("| --- | ---: | ---: | ---: | ---: | ---: |")
    for row in rows:
        re_t = row["re"]
        regex_t = row["regex"]
        pc_t = row["pcre"]
        vs_re = f"{re_t / pc_t:.2f}x" if pc_t else "n/a"
        vs_regex = f"{regex_t / pc_t:.2f}x" if regex_t and pc_t else "n/a"
        regex_cell = f"{regex_t:.3f}" if regex_t is not None else "-"
        print(
            f"| {row['label']} | {re_t:.3f} | {regex_cell} | "
            f"{pc_t:.3f} | {vs_re} | {vs_regex} |"
        )

    winners = [
        r
        for r in rows
        if r["pcre"]
        and (r["re"] / r["pcre"] > 2.0 or (r["regex"] and r["regex"] / r["pcre"] > 2.0))
    ]
    print(f"\nPyPcre is >2x faster on {len(winners)} of {len(rows)} workloads.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
