# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

"""Scanner loops over non-ASCII ``str`` with an explicit ``pos``.

``while pos < len(s): pos = p.match(s, pos).end()`` used to convert ``pos``
to a UTF-8 byte offset by scanning from byte 0 on every call, and to convert
``Match.end()`` back the same way, so the loop was O(n^2) for any non-ASCII
subject.  These tests pin linear scaling and exact span parity with ``re``.
"""

from __future__ import annotations

import random
import re
import sys
import threading
import time

import pytest

import pcre


UNITS = {
    "latin1": "é ",  # 1-byte kind, non-ASCII
    "bmp": "海 ",  # 2-byte kind
    "astral": "😀 ",  # 4-byte kind
}


def _scan(pattern, text, mode):
    """Tokenize ``text`` with an explicit ``pos`` (and maybe ``endpos``)."""
    # A fixed endpos inside the subject: it must not be re-converted from
    # byte 0 (or from pos) on every call either.
    limit = len(text) * 3 // 4 if mode == "match_endpos" else len(text)
    pos = 0
    count = 0
    while pos < limit:
        if mode == "search":
            match = pattern.search(text, pos)
        elif mode == "match_endpos":
            match = pattern.match(text, pos, limit)
        else:
            match = pattern.match(text, pos)
        pos = match.end()
        count += 1
    return count


def _best_time(fn, repeats):
    best = float("inf")
    for _ in range(repeats):
        start = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - start)
    return best


@pytest.mark.parametrize(
    ("kind", "mode"),
    [
        ("latin1", "match"),
        ("bmp", "match"),
        ("astral", "match"),
        ("bmp", "search"),
        ("latin1", "match_endpos"),
        ("astral", "match_endpos"),
    ],
)
def test_pos_scanner_scales_linearly(kind, mode):
    pattern = pcre.compile(r"\S+|\s+")
    small = UNITS[kind] * 10_000
    large = UNITS[kind] * 40_000

    limit = len(small) * 3 // 4 if mode == "match_endpos" else len(small)
    assert _scan(pattern, small, mode) == len(re.findall(r"\S+|\s+", small[:limit]))
    small_time = _best_time(lambda: _scan(pattern, small, mode), repeats=3)
    large_time = _best_time(lambda: _scan(pattern, large, mode), repeats=2)

    # 4x the input: a linear scan takes ~4x as long, the old quadratic scan
    # took ~15x.  The bound leaves 2x headroom for noisy CI machines.
    ratio = large_time / small_time
    assert ratio < 8.0, f"{kind}/{mode}: 4x input took {ratio:.1f}x as long ({small_time:.4f}s -> {large_time:.4f}s)"


@pytest.mark.parametrize("kind", sorted(UNITS))
def test_match_span_cost_does_not_depend_on_pos(kind):
    pattern = pcre.compile(r"(?<=(.))(\S)")

    def span_time(units):
        text = UNITS[kind] * units
        match = pattern.match(text, len(text) - 2)
        assert match is not None
        assert match.regs == re.compile(r"(?<=(.))(\S)").match(text, len(text) - 2).regs

        def read():
            for _ in range(5_000):
                match.span()
                match.span(1)
                match.end(2)

        return _best_time(read, repeats=3)

    small_time = span_time(10_000)
    large_time = span_time(40_000)
    # Spans are counted from the searched-from pos, so they cost the same for
    # a late match in a 4x larger subject.  Previously they scaled with pos.
    assert large_time < small_time * 2.5 + 0.005, (small_time, large_time)


_ALPHABET = (
    "ab \n-"  # ASCII
    "éÿ\xa0"  # Latin-1
    "海Ωж€"  # BMP
    "😀\U0001f600\U00010348"  # astral
)

_PATTERNS = [
    r"[^ ]+| +",
    r"(?<=(.))(.)",
    r"(?<=(..))([^\n]{1,3})",
    r"(a|é|海|😀)+",
    r"(.)(.)?(.)?",
    r"(?<=(\n))(.*)",
    r"x?",
    r"((?:Ω|ж)+)|(\n)",
    r"(?<=([^ ]))( )(?=(.))",
]


def _random_text(rng):
    length = rng.choice([0, 1, 7, 50, 400, 1500, 3000])
    flavour = rng.choice(["ascii", "latin1", "bmp", "astral", "mixed"])
    if flavour == "ascii":
        alphabet = _ALPHABET[:5]
    elif flavour == "latin1":
        alphabet = _ALPHABET[:8]
    elif flavour == "bmp":
        alphabet = _ALPHABET[:12]
    elif flavour == "astral":
        alphabet = _ALPHABET[:5] + _ALPHABET[12:]
    else:
        alphabet = _ALPHABET
    return "".join(rng.choice(alphabet) for _ in range(length))


def _random_bound(rng, length):
    return rng.choice(
        [
            0,
            length,
            length + rng.randint(1, 5),
            -rng.randint(1, 5),
            rng.randint(0, max(length, 0)),
            rng.randint(0, max(length, 0)),
        ]
    )


def _describe(match):
    if match is None:
        return None
    return (match.regs, match.groups(), match.group(0), match.pos, match.endpos)


def test_pos_endpos_spans_match_stdlib_differential():
    rng = random.Random(0x5EED)
    compiled = [(pcre.compile(source), re.compile(source)) for source in _PATTERNS]
    calls = 0
    for _ in range(60):
        text = _random_text(rng)
        # Many calls per subject in random order so checkpoints are reused
        # forwards, backwards and across subjects.
        for _ in range(60):
            ours, theirs = rng.choice(compiled)
            pos = _random_bound(rng, len(text))
            use_endpos = rng.random() < 0.5
            endpos = _random_bound(rng, len(text))
            for method in ("match", "search", "fullmatch"):
                args = (text, pos, endpos) if use_endpos else (text, pos)
                got = getattr(ours, method)(*args)
                want = getattr(theirs, method)(*args)
                assert _describe(got) == _describe(want), (ours.pattern, method, pos, endpos if use_endpos else None, text)
                if got is not None:
                    for group in range(ours.groups + 1):
                        assert got.span(group) == want.span(group)
                        assert (got.start(group), got.end(group)) == want.span(group)
                calls += 1
    assert calls > 10_000


def test_checkpoint_is_per_subject():
    pattern = pcre.compile(r"(.)")
    # Same length and kind, different byte layout: a stale checkpoint from
    # one subject would give the wrong offset for the other.
    first = "é" * 3000 + "a" * 3000
    second = "a" * 3000 + "é" * 3000
    for pos in (10, 2999, 3000, 4500, 5999, 1):
        for text in (first, second, first):
            assert pattern.match(text, pos).span() == (pos, pos + 1)
            assert pattern.match(text, pos).group(1) == text[pos]


def test_checkpoint_survives_freed_subject_address_reuse():
    pattern = pcre.compile(r"(.)")
    for round_number in range(50):
        prefix = "é" if round_number % 2 else "a"
        text = (prefix * 2000 + "海" * 2000)[:]
        pos = 1000 + round_number
        assert pattern.match(text, pos).group(1) == text[pos]
        del text


def test_checkpoint_reference_released_on_thread_exit_and_on_new_subject():
    pattern = pcre.compile(r".")
    subject = "".join(["海"] * 5000)
    other = "".join(["é"] * 5000)
    baseline = sys.getrefcount(subject)

    def work():
        assert pattern.match(subject, 100) is not None

    worker = threading.Thread(target=work)
    worker.start()
    worker.join()
    assert sys.getrefcount(subject) == baseline

    assert pattern.match(subject, 100) is not None
    assert pattern.match(other, 100) is not None
    assert sys.getrefcount(subject) == baseline


def test_concurrent_scanners_share_and_separate_subjects():
    tokenizer = pcre.compile(r"(?<=(.))?(\S+|\s+)")
    reference = re.compile(r"(?<=(.))?(\S+|\s+)")
    subjects = [
        ("é 海 😀 ab " * 900),
        ("海海 ée 😀😀 " * 700),
        ("a😀 " * 1500),
    ]
    expected = [[m.regs for m in reference.finditer(s)] for s in subjects]
    threads = 8
    barrier = threading.Barrier(threads)
    failures = []

    def worker(index):
        rng = random.Random(index)
        barrier.wait()
        for round_number in range(6):
            # Half the threads share subject 0; the rest rotate subjects.
            which = 0 if index % 2 == 0 else (index + round_number) % len(subjects)
            text = subjects[which]
            pos = 0
            regs = []
            while pos < len(text):
                if rng.random() < 0.5:
                    match = tokenizer.match(text, pos)
                else:
                    match = tokenizer.search(text, pos, len(text))
                regs.append(match.regs)
                pos = match.end()
            if regs != expected[which]:
                failures.append((index, which))

    pool = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    assert failures == []
