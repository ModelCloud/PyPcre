"""
Head-to-head ``finditer`` benchmark of PyPcre vs stdlib ``re`` and the ``regex`` package.

Run with:
    python3 benchmarks/finditer_bench.py

Each workload iterates over 100,000 matches (or lines/tokens). Times are the best
of several runs; lower is better. Compiled patterns are reused and PyPcre JIT is
enabled by default where applicable.
"""

from __future__ import annotations

import re as stdlib_re
import sys
import time
from typing import Any

try:
    import regex
except ImportError:  # pragma: no cover - optional competitor
    regex = None  # type: ignore[assignment]

import pcre


def _best_ms(fn: Any, runs: int = 7) -> float:
    times: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        times.append((time.perf_counter() - start) * 1000.0)
    return min(times)


def _make_text(kind: str, n: int) -> str:
    if kind == "log":
        levels = ["INFO", "DEBUG", "WARN", "ERROR"]
        lines = [
            f"{levels[i % 4]} 2025-01-01 12:00:00 message {i} details here"
            for i in range(n)
        ]
        return "\n".join(lines) + "\n"
    if kind == "names":
        lines = [f"Alice Johnson <email{i}@example.com>" for i in range(n)]
        return "\n".join(lines) + "\n"
    if kind == "lookaround":
        return " ".join(
            ["foobar" if i % 3 == 0 else "baz" if i % 3 == 1 else "other" for i in range(n)]
        )
    if kind == "unicode":
        return ("café naïve résumé Straße " * n)[: 200_000]
    raise ValueError(kind)


def _bench_finditer(
    label: str, pattern: str, text: str, flags: int = 0, pcre_flags: int = 0,
    *, expected_count: int | None = None, stdlib_supported: bool = True,
) -> dict[str, float | str | None]:
    re_time = None
    if stdlib_supported:
        re_pat = stdlib_re.compile(pattern, flags)
        if expected_count is not None:
            assert len(list(re_pat.finditer(text))) == expected_count, label
        re_time = _best_ms(lambda: list(re_pat.finditer(text)))

    regex_time: float | None = None
    if regex is not None:
        regex_pat = regex.compile(pattern, flags)
        if expected_count is not None:
            assert len(list(regex_pat.finditer(text))) == expected_count, label
        regex_time = _best_ms(lambda: list(regex_pat.finditer(text)))

    pc_pat = pcre.compile(pattern, pcre_flags)
    if expected_count is not None:
        assert len(list(pc_pat.finditer(text))) == expected_count, label
    pc_time = _best_ms(lambda: list(pc_pat.finditer(text)))

    return {
        "label": label,
        "re": re_time,
        "regex": regex_time,
        "pcre": pc_time,
    }


def main() -> int:
    log_text = _make_text("log", 100_000)
    name_text = _make_text("names", 100_000)
    look_text = _make_text("lookaround", 100_000)
    unicode_text = _make_text("unicode", 100_000)

    rows: list[dict[str, Any]] = [
        _bench_finditer(
            "Extract WARN/ERROR lines",
            r"^(?:WARN|ERROR).*?$",
            log_text,
            expected_count=50_000,
            flags=stdlib_re.MULTILINE,
            pcre_flags=pcre.Flag.MULTILINE,
        ),
        _bench_finditer(
            "Per-line full-name extraction",
            r"^[A-Z][a-z]+ [A-Z][a-z]+",
            name_text,
            expected_count=100_000,
            flags=stdlib_re.MULTILINE,
            pcre_flags=pcre.Flag.MULTILINE,
        ),
        _bench_finditer(
            "Lookbehind + negative lookahead",
            r"(?:(?<=foo)bar|baz)(?!qux)",
            look_text,
            expected_count=66_667,
        ),
        _bench_finditer(
            "Unicode word/space scan",
            r"\p{L}+|\s+|.",
            unicode_text,
            stdlib_supported=False,
        ),
    ]

    print("\n| Workload | re (ms) | regex (ms) | PyPcre (ms) | edge vs re | edge vs regex |")
    print("| --- | ---: | ---: | ---: | ---: | ---: |")
    for row in rows:
        re_t = row["re"]
        regex_t = row["regex"]
        pc_t = row["pcre"]
        vs_re = f"{re_t / pc_t:.2f}x" if re_t and pc_t else "n/a"
        vs_regex = f"{regex_t / pc_t:.2f}x" if regex_t and pc_t else "n/a"
        re_cell = f"{re_t:.3f}" if re_t is not None else "-"
        regex_cell = f"{regex_t:.3f}" if regex_t is not None else "-"
        print(
            f"| {row['label']} | {re_cell} | {regex_cell} | "
            f"{pc_t:.3f} | {vs_re} | {vs_regex} |"
        )

    winners = [
        r
        for r in rows
        if r["pcre"]
        and ((r["re"] and r["re"] / r["pcre"] > 2.0) or (r["regex"] and r["regex"] / r["pcre"] > 2.0))
    ]
    print(f"\nPyPcre is >2x faster on {len(winners)} of {len(rows)} workloads.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
