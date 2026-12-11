"""Regression tests for memory safety around PCRE error paths."""

from __future__ import annotations

import gc
import os
import subprocess
import sys
import textwrap
import tracemalloc
import weakref

import pcre
import pcre_ext_c as raw
import pytest
from pcre import Flag


_BAD_OPTION_SENTINEL = 0xFFFFFFFF


@pytest.fixture(autouse=True)
def _reset_backends():
    """Ensure caches do not leak state between tests."""

    pcre.clear_cache()
    try:
        yield
    finally:
        pcre.clear_cache()


@pytest.fixture(params=[Flag.NO_JIT, Flag.JIT], ids=["no_jit", "jit"])
def flags(request):
    if request.param == Flag.JIT:
        request.getfixturevalue("require_jit_backend")
    return request.param


def test_compile_error_loop_keeps_compiler_stable(flags: Flag) -> None:
    failing_pattern = "("
    expected_error = getattr(pcre, "PcreErrorMissingClosingParenthesis", pcre.PcreError)

    for _ in range(32):
        with pytest.raises(expected_error) as info:
            pcre.compile(failing_pattern, flags=flags)
        assert info.value.args and info.value.args[0] == "compile"

    compiled = pcre.compile("a+", flags=flags)
    match = compiled.match("aaa")
    assert match is not None
    assert match.group(0) == "aaa"


def test_jit_compile_error_does_not_poison_future_compiles(require_jit_backend) -> None:
    # Bytes + explicit UTF keeps exercising PCRE2's JIT rejection without
    # relying on unsafe raw-code-unit matching for Python text patterns.
    failing_pattern = b"\\C"
    jit_flags = Flag.JIT | Flag.UTF

    first_error: pcre.PcreError | None = None
    try:
        pcre.compile(failing_pattern, flags=jit_flags)
    except pcre.PcreError as exc:  # capture the first failure to pin expectations
        first_error = exc
    else:
        pytest.skip("backend accepted \\C with JIT enabled; cannot exercise jit error path")

    assert first_error is not None
    expected_type = type(first_error)
    expected_macro = getattr(first_error, "macro", None)
    assert first_error.args and first_error.args[0] == "jit_compile"

    # Access captured error after a GC cycle to ensure it owns valid backing memory.
    macro_snapshot = expected_macro
    gc.collect()
    assert getattr(first_error, "macro", None) == macro_snapshot

    for _ in range(8):
        with pytest.raises(expected_type) as info:
            pcre.compile(failing_pattern, flags=jit_flags)
        assert info.value.args and info.value.args[0] == "jit_compile"
        assert getattr(info.value, "macro", None) == expected_macro

    compiled_no_jit = pcre.compile(failing_pattern, flags=Flag.NO_JIT | Flag.UTF)
    assert compiled_no_jit.match(b"A") is not None

    healthy = pcre.compile("a+", flags=Flag.JIT)
    assert healthy.jit is True
    assert healthy.match("aaa") is not None


def _call_with_bad_options(pattern, method):
    if method == "finditer":
        return list(pattern.finditer("aaa", options=_BAD_OPTION_SENTINEL))
    return getattr(pattern, method)("aaa", options=_BAD_OPTION_SENTINEL)


def _call_normally(pattern, method):
    if method == "finditer":
        return list(pattern.finditer("aaa"))
    return getattr(pattern, method)("aaa")


@pytest.mark.parametrize("method", ["match", "search", "fullmatch", "findall", "finditer"])
def test_execution_error_leaves_pattern_operational(method: str, flags: Flag) -> None:
    pattern = pcre.compile("a+", flags=flags)

    observed_macro = None
    for _ in range(16):
        with pytest.raises(pcre.PcreError) as info:
            _call_with_bad_options(pattern, method)
        assert info.value.args and info.value.args[0] == "match"
        macro = getattr(info.value, "macro", None)
        if observed_macro is None:
            observed_macro = macro
        else:
            assert macro == observed_macro

    result = _call_normally(pattern, method)
    assert result

    pcre.clear_cache()
    refresher = pcre.compile("a+", flags=flags)
    again = refresher.match("aaa")
    assert again is not None
    assert again.group(0) == "aaa"

    if flags == Flag.JIT:
        alt = pcre.compile("b+", flags=flags)
        assert alt.jit is True
        assert alt.match("bbb") is not None


@pytest.fixture(scope="module", autouse=True)
def _tracemalloc():
    tracemalloc.start()
    yield
    tracemalloc.stop()


@pytest.mark.parametrize(
    "method",
    ["match", "search", "fullmatch", "finditer", "findall", "split", "sub", "subn"],
)
def test_repeated_operation_releases_memory(method: str, flags: Flag) -> None:
    subject = "the quick brown fox jumps over the lazy dog"
    pattern = pcre.compile(r"(\w+)", flags=flags)
    replacement = r"[\1]"

    def _operation():
        if method == "finditer":
            list(pattern.finditer(subject))
        elif method in {"sub", "subn"}:
            getattr(pattern, method)(replacement, subject)
        else:
            getattr(pattern, method)(subject)

    # Warm caches and free transient objects before measurement.
    for _ in range(10):
        _operation()
    gc.collect()

    before = tracemalloc.get_traced_memory()[0]
    for _ in range(1000):
        _operation()
    gc.collect()
    after = tracemalloc.get_traced_memory()[0]

    leaked = after - before
    assert leaked <= 16384, f"{method} leaked {leaked} bytes over 1000 iterations"


class _TextSubject(str):
    pass


class _BufferSubject(bytearray):
    pass


def _assert_collected(ref: weakref.ReferenceType[object]) -> None:
    for _ in range(5):
        gc.collect()
        if ref() is None:
            return
    assert ref() is None


@pytest.mark.parametrize("subject_factory", [_TextSubject, _BufferSubject])
@pytest.mark.parametrize("operation", ["match", "finditer"])
def test_match_and_finditer_ownership_cycles_are_collectable(
    subject_factory: type[str] | type[bytearray],
    operation: str,
) -> None:
    is_text = subject_factory is _TextSubject
    subject = subject_factory("abc" if is_text else b"abc")
    pattern = raw.compile("(a)" if is_text else b"(a)", jit=False)
    result = getattr(pattern, operation)(subject)
    subject.owner = result
    ref = weakref.ref(subject)

    del result, pattern, subject
    raw.clear_pattern_cache()
    _assert_collected(ref)


def test_pattern_source_ownership_cycle_is_collectable() -> None:
    subject = _TextSubject("(a)")
    pattern = raw.compile(subject, jit=False)
    subject.owner = pattern
    ref = weakref.ref(subject)

    del pattern, subject
    raw.clear_pattern_cache()
    _assert_collected(ref)


@pytest.mark.parametrize("operation", ["success", "miss", "reversed"])
def test_public_finditer_releases_subject_at_exhaustion(operation: str) -> None:
    subject = memoryview(b"aba")
    after_release = []
    ref = weakref.ref(subject, lambda _: after_release.append(next(iterator, None)))
    if operation == "success":
        iterator = pcre.finditer(b"a", subject)
    elif operation == "miss":
        iterator = pcre.finditer(b"z", subject)
    else:
        iterator = pcre.compile(b"a").finditer(subject, pos=2, endpos=1)
    del subject

    assert len(list(iterator)) == (2 if operation == "success" else 0)
    assert ref() is None
    assert after_release == [None]
    assert next(iterator, None) is None


def test_public_finditer_releases_pattern_at_exhaustion() -> None:
    class WeakPattern(pcre.Pattern):
        pass

    pattern = WeakPattern(raw.compile(b"a", jit=False))
    ref = weakref.ref(pattern)
    iterator = pattern.finditer(b"aba")
    del pattern

    assert len(list(iterator)) == 2
    assert ref() is None


def test_public_finditer_partial_error_exhausts_but_preserves_prior_match() -> None:
    subject = memoryview(b"aba")
    ref = weakref.ref(subject)
    pattern = pcre.compile(rb"(?P<part>ab)", pcre.Flag.NO_JIT)
    iterator = pattern.finditer(subject, options=pcre.Flag.PARTIAL_SOFT)
    match = next(iterator)
    del subject

    with pytest.raises(pcre.PcreErrorPartial):
        next(iterator)
    assert next(iterator, None) is None
    assert match.string is ref()
    assert match.group("part") == b"ab"
    assert match.lastgroup == "part"
    del match
    assert ref() is None


@pytest.mark.parametrize("scope", ["thread-local", "global"])
def test_match_data_cache_releases_large_interpreter_frames(scope: str) -> None:
    script = textwrap.dedent(r"""
        import pcre
        import pcre_ext_c as raw

        raw.set_match_data_cache_size(1)
        raw.clear_match_data_cache()
        expression = pcre.compile(rb"(*NO_JIT)(?:[a-z],?)*END")
        long_subject = b"a," * 50_000 + b"END"
        match = expression.search(long_subject)
        assert match.span() == (0, len(long_subject))
        assert raw.get_match_data_cache_count() == 0

        iterator = expression.finditer(long_subject)
        assert next(iterator).span() == (0, len(long_subject))
        assert raw.get_match_data_cache_count() == 0
        assert next(iterator, None) is None
        del iterator
        # Exhaustion can cache the small buffer used by the final miss.
        assert raw.get_match_data_cache_count() == 1

        assert expression.search(b"a,END").span() == (0, 5)
        assert raw.get_match_data_cache_count() == 1
    """)
    env = os.environ.copy()
    env.pop("PYPCRE_CACHE_PATTERN_GLOBAL", None)
    if scope == "global":
        env["PYPCRE_CACHE_PATTERN_GLOBAL"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scope", ["thread-local", "global"])
def test_paused_finditer_releases_large_interpreter_frames(scope: str) -> None:
    script = textwrap.dedent(r"""
        import ctypes
        import sys
        import pcre

        def live_malloc_bytes():
            if sys.platform != "darwin":
                return 0

            class MallocStats(ctypes.Structure):
                _fields_ = [
                    ("blocks_in_use", ctypes.c_uint),
                    ("size_in_use", ctypes.c_size_t),
                    ("max_size_in_use", ctypes.c_size_t),
                    ("size_allocated", ctypes.c_size_t),
                ]

            stats = MallocStats()
            malloc_zone_statistics = ctypes.CDLL(None).malloc_zone_statistics
            malloc_zone_statistics.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(MallocStats),
            ]
            malloc_zone_statistics.restype = None
            malloc_zone_statistics(None, ctypes.byref(stats))
            return stats.size_in_use

        pattern = pcre.compile(rb"(?:[a-z],?)*END|[0-9]+", pcre.Flag.NO_JIT)
        pcre.configure_match_limits(match_limit=5_000_000)
        docs = [b"a," * 30_000 + b"END id=" + str(i).encode() + b" tail 99"
                for i in range(4)]
        before = live_malloc_bytes()
        pending = [pattern.finditer(row, endpos=len(row) - 3) for row in docs]
        first_hits = [next(iterator) for iterator in pending]
        assert [match.span() for match in first_hits] == [(0, 60_003)] * len(docs)
        assert live_malloc_bytes() - before < 4 * 1024 * 1024

        # Changing the default after acquiring scratch must leave live
        # contexts on the iterator's original match limits.
        pcre.configure_match_limits(match_limit=1)
        assert [next(iterator).group() for iterator in pending] == [
            str(i).encode() for i in range(len(docs))
        ]
        assert all(list(iterator) == [] for iterator in pending)
        assert all(match.group().endswith(b"END") for match in first_hits)
    """)
    env = os.environ.copy()
    env["PYPCRE_CACHE_PATTERN_GLOBAL"] = "1" if scope == "global" else "0"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _measure_traced_peak(operation):
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        result = operation()
        return result, tracemalloc.get_traced_memory()[1] - before
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_search_keeps_bytes_backed_view_without_copying_the_subject():
    payload = b"prefix:HEAD" + b"x" * (2 * 1024 * 1024)
    view = memoryview(payload)[7:]
    pattern = pcre.compile(rb"^HEAD", Flag.NO_JIT)
    match, peak = _measure_traced_peak(lambda: pattern.search(view))
    assert peak < len(payload) // 2
    assert match.string is view
    view.release()
    assert match.group() == b"HEAD"
    assert match.span() == (0, 4)


def test_search_snapshots_a_readonly_view_of_mutable_data():
    source = bytearray(b"prefix:HEAD")
    view = memoryview(source)[7:].toreadonly()
    match = pcre.compile(rb"^HEAD", Flag.NO_JIT).search(view)
    source[7:] = b"TAIL"
    assert match.string is view
    assert match.group() == b"HEAD"


def test_utf_bytes_search_validates_ascii_without_allocating_a_decoded_subject():
    payload = b"HEAD" + b"x" * (2 * 1024 * 1024)
    pattern = pcre.compile(rb"^HEAD", Flag.UTF | Flag.NO_JIT)
    match, peak = _measure_traced_peak(lambda: pattern.search(payload))
    assert match.group() == b"HEAD"
    assert peak < len(payload) // 2
    assert pattern.search("HEAD café 世".encode()).group() == b"HEAD"


def test_map_size_estimate_does_not_allocate_one_length_per_row():
    from pcre.pcre import _parallel_chunk_ranges

    subjects = [b"a" * 512] * 120_000
    ranges, peak = _measure_traced_peak(
        lambda: _parallel_chunk_ranges(
            subjects, 8, balance_by_length=True, exact_text=True, pos=0, endpos=None
        )
    )

    assert ranges == [(start, start + 15_000) for start in range(0, len(subjects), 15_000)]
    assert peak < 256 * 1024
