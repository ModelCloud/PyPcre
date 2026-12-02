# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import time

import pcre


def test_finditer_unicode_does_not_rescan_from_zero() -> None:
    """Regression: the byte->index cache was reset on equality.

    ``finditer`` asks for the index of each match start, which is exactly the
    previous match end.  Resetting the forward cache on ``<=`` made every
    non-ASCII match rescan from byte 0, so a linear scan became O(n^2).
    ``findall`` never used that path, which is why the two APIs diverged by
    hundreds of times on the same subject.
    """

    pattern = pcre.compile(r"\p{L}+|\s+|.")
    text = ("café naïve résumé " * 6000)[:100_000]

    start = time.perf_counter()
    iterated = sum(1 for _ in pattern.finditer(text))
    iter_elapsed = time.perf_counter() - start

    start = time.perf_counter()
    found = len(pattern.findall(text))
    findall_elapsed = time.perf_counter() - start

    assert iterated == found
    # The unfixed path took ~0.86s for this subject; the fixed path takes
    # ~3ms.  The margin is intentionally wide for shared CI machines.
    assert iter_elapsed < max(0.25, findall_elapsed * 20)
