# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

import mmap
import os
import threading
import time
import unittest
from concurrent.futures import Future
from array import array
from unittest import mock

import pcre
from pcre import Flag
from pcre import threads as thread_utils


class TestThreadedBackend(unittest.TestCase):
    def setUp(self):
        pcre.clear_cache()
        pcre.configure_threads(enabled=True, threshold=60_000)

    def _skip_if_thread_barred(self) -> None:
        if not thread_utils.threading_supported():
            self.skipTest("threaded backend requires >=8 CPU cores")

    def test_parallel_map_disabled_via_flag(self):
        pattern = pcre.compile(r"requires-flag", Flag.NO_THREADS)
        subjects = ["alpha", "beta"]
        with self.assertRaises(RuntimeError):
            pcre.parallel_map(pattern, subjects)

    def test_parallel_map_auto_default_runs_sequential_below_threshold(self):
        pattern = pcre.compile(r"seq")
        subjects = ["a" * 1000 for _ in range(3)]

        with mock.patch("pcre.pcre.ensure_thread_pool") as ensure_mock:
            results = pcre.parallel_map(pattern, subjects)

        ensure_mock.assert_not_called()
        self.assertEqual(results, [None, None, None])
        self.assertEqual(pattern.thread_mode, "auto")

    def test_parallel_map_auto_default_threads_above_threshold(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(r"seq")
        subjects = ["a" * 70_000, "b" * 70_000]

        with mock.patch("pcre.pcre.ensure_thread_pool") as ensure_mock:
            ensure_mock.side_effect = lambda *args, **kwargs: (
                thread_utils.ensure_thread_pool(*args, **kwargs)
            )
            results = pcre.parallel_map(pattern, subjects)

        self.assertTrue(ensure_mock.called)
        self.assertEqual(results, [None, None])
        self.assertEqual(pattern.thread_mode, "auto")

    def test_parallel_map_auto_rejects_non_text_subjects(self):
        pattern = pcre.compile(r"seq")
        with self.assertRaises(TypeError):
            pcre.parallel_map(pattern, [12345])

    def test_parallel_map_accepts_contiguous_buffers_in_auto_mode(self):
        pattern = pcre.compile(br"[a-z]+")
        with mmap.mmap(-1, 3) as mapped:
            mapped[:] = b"map"
            subjects = [array("B", b"array"), mapped]
            self.assertEqual(
                pattern.parallel_map(subjects, method="findall"),
                [[b"array"], [b"map"]],
            )

    def test_parallel_map_auto_threshold_uses_buffer_byte_length(self):
        self._skip_if_thread_barred()
        pcre.configure_threads(enabled=True, threshold=4)
        data = array("H")
        data.frombytes(b"word")
        with memoryview(data) as view:
            with mock.patch(
                "pcre.pcre.ensure_thread_pool", wraps=thread_utils.ensure_thread_pool
            ) as ensure_pool:
                matches = pcre.parallel_map(br"\w+", [view, b"x"], method="findall")
        ensure_pool.assert_called_once()
        self.assertEqual(matches, [[b"word"], [b"x"]])

    def test_parallel_map_diagnostic_explains_compile_time_threading_policy(self):
        pcre.configure_threads(enabled=False)
        pattern = pcre.compile("word")
        pcre.configure_threads(enabled=True)
        for execute in (
            pattern.parallel_map,
            lambda values: pcre.parallel_map(pattern, values),
        ):
            with self.assertRaisesRegex(RuntimeError, "before compiling the pattern"):
                execute(["word"])
        self.assertEqual(
            pcre.parallel_map("word", ["word"], method="findall"), [["word"]]
        )

    def test_parallel_map_with_flag(self):
        subjects = ["alpha", "beta", "gamma"]
        pattern = pcre.compile(r"\w+", Flag.THREADS)
        results = pcre.parallel_map(pattern, subjects, method="search")
        self.assertEqual([match.group(0) for match in results], subjects)
        self.assertTrue(pattern.use_threads)

    def test_parallel_map_batches_work_without_changing_order(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(r"\w+", Flag.THREADS)
        subjects = [word * 2_000 for word in ("alpha", "beta", "gamma", "delta", "epsilon")]
        executor = thread_utils.ensure_thread_pool(2)
        with mock.patch.object(executor, "submit", wraps=executor.submit) as submit:
            results = pcre.parallel_map(pattern, subjects, method="search", max_workers=2)

        self.assertEqual([match.group(0) for match in results], subjects)
        # Five inputs on two workers are split into three ordered batches.
        self.assertEqual(submit.call_count, 3)

    def test_parallel_map_dispatches_tiny_and_single_worker_maps_inline(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(r"\d+", Flag.THREADS)
        cases = (
            ([f"row{index:02d}" for index in range(16)], 4),
            ([f"row{index:02d}" + " " * 8000 for index in range(16)], 1),
        )
        for subjects, workers in cases:
            with self.subTest(workers=workers):
                with mock.patch("pcre.pcre.ensure_thread_pool") as ensure_pool:
                    with mock.patch(
                        "pcre.pcre.submit_thread_pool_tasks",
                        side_effect=AssertionError("unexpected executor submission"),
                    ) as submit:
                        matches = pattern.parallel_map(
                            subjects, max_workers=workers, pos=3, endpos=5
                        )
                ensure_pool.assert_not_called()
                submit.assert_not_called()
                self.assertEqual([match.group() for match in matches],
                                 [f"{index:02d}" for index in range(16)])
                self.assertTrue(all(match.re is pattern for match in matches))

    def test_parallel_map_calls_instance_method_overrides(self):
        self._skip_if_thread_barred()

        class Instrumented(pcre.Pattern):
            pass

        pattern = Instrumented(pcre.compile(r"\d+")._pattern)
        pattern.enable_threads()
        calls = []

        def custom_search(subject, **kwargs):
            calls.append(subject)
            return None

        pattern.search = custom_search
        subjects = [f"row{index:02d}" for index in range(16)]
        results = pattern.parallel_map(subjects, max_workers=2)

        self.assertEqual(results, [None] * len(subjects))
        self.assertCountEqual(calls, subjects)

    def test_parallel_map_sizes_text_subclasses_without_calling_overrides(self):
        class Text(str):
            def __len__(self):
                raise AssertionError("application length hook")

        rows = [Text("row00"), Text("row01")]
        pattern = pcre.compile(r"\d+")
        self.assertEqual(pattern.thread_mode, "auto")
        self.assertEqual([pattern.search(row).group() for row in rows], ["00", "01"])
        self.assertEqual([m.group() for m in pattern.parallel_map(rows)], ["00", "01"])

    def test_parallel_map_one_worker_keeps_buffer_lookups_inline(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(rb"\d+", Flag.THREADS)
        subjects = [memoryview(f"row{index:02d}".encode()) for index in range(16)]
        expected = [pattern.search(subject).group() for subject in subjects]
        with mock.patch("pcre.pcre.ensure_thread_pool") as ensure_pool:
            matches = pattern.parallel_map(subjects, max_workers=1)
        ensure_pool.assert_not_called()
        self.assertEqual([match.group() for match in matches], expected)


    def test_parallel_map_runs_tiny_bounded_buffer_batches_inline(self):
        pattern = pcre.compile(rb"\d+", Flag.THREADS)
        subjects = [
            (memoryview if index % 2 else bytearray)(f"row{index:02d} tail".encode())
            for index in range(24)
        ]
        with mock.patch("pcre.pcre.ensure_thread_pool") as ensure_pool:
            matches = pattern.parallel_map(subjects, max_workers=4, pos=3, endpos=5)
        ensure_pool.assert_not_called()
        self.assertEqual(
            [match.group() for match in matches],
            [f"{index:02d}".encode() for index in range(24)],
        )
        for match, subject in zip(matches, subjects):
            self.assertIs(match.string, subject)

    def test_parallel_map_counts_bytes_of_multibyte_views_for_tiny_limit(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(b"a", Flag.THREADS)
        with memoryview(array("H", [0x6161] * 64)) as view:
            subjects = [view] * 40
            with mock.patch(
                "pcre.pcre.ensure_thread_pool", wraps=thread_utils.ensure_thread_pool
            ) as ensure_pool:
                matches = pattern.parallel_map(subjects, max_workers=2, endpos=1)
        ensure_pool.assert_called_once()
        self.assertEqual([match.group() for match in matches], [b"a"] * 40)

    def test_parallel_map_keeps_shared_memoryview_live(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(b"a", Flag.THREADS)
        with memoryview(array("H", [0x6161] * 64)) as view:
            subjects = [view] * 40
            for _ in range(100):
                matches = pattern.parallel_map(subjects, max_workers=2, endpos=1)
                self.assertTrue(view.c_contiguous)
                self.assertTrue(all(match.string is view for match in matches))
        self.assertEqual([match.group() for match in matches], [b"a"] * 40)

    def test_parallel_findall_uses_literal_specializations(self):
        self._skip_if_thread_barred()
        subjects = ["token-id," * 1000 + str(index) for index in range(12)]
        for source in ("token", "(token)", "(token)(-)(id)"):
            with self.subTest(source=source):
                pattern = pcre.compile(source, Flag.THREADS)
                expected = [pattern.findall(subject) for subject in subjects]
                with mock.patch(
                    "pcre.pcre.ensure_thread_pool", wraps=thread_utils.ensure_thread_pool
                ) as ensure_pool:
                    results = pattern.parallel_map(subjects, method="findall", max_workers=2)
                ensure_pool.assert_called_once()
                self.assertEqual(results, expected)
                for row in results:
                    self.assertEqual(len({id(value) for value in row}), 1)

    def test_parallel_map_distributes_clustered_long_subjects(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(r"\d+", Flag.THREADS | Flag.NO_JIT)
        subjects = ["é " * 12000 + str(index) if index < 8 else str(index)
                    for index in range(64)]
        work_per_task = []

        def record_tasks(tasks, *, max_workers):
            futures = []
            for task in tasks:
                results = task()
                work_per_task.append(sum(len(match.string) >= 24000 for match in results))
                future = Future()
                future.set_result(results)
                futures.append(future)
            return futures, max_workers

        with mock.patch("pcre.pcre.submit_thread_pool_tasks", record_tasks):
            matches = pattern.parallel_map(subjects, max_workers=4)
        self.assertEqual([match.group() for match in matches], [str(i) for i in range(64)])
        self.assertLessEqual(len(work_per_task), 8)
        self.assertLessEqual(max(work_per_task), 2)

    def test_parallel_map_balances_bounded_and_buffered_searches(self):
        self._skip_if_thread_barred()
        pattern = pcre.compile(rb"[0-9]+", Flag.THREADS | Flag.NO_JIT)

        class BytesWithoutLength(bytes):
            def __len__(self):
                raise AssertionError("scheduling called an overridden length")

        cases = (
            (8, memoryview, {}, 2),
            (8, bytearray, {}, 2),
            (8, BytesWithoutLength, {}, 2),
            (8, bytes, {"pos": 1, "endpos": 30_000}, 2),
            (31, bytes, {}, 4),
        )
        for long_count, subject_type, bounds, max_long_rows in cases:
            with self.subTest(long_count=long_count, subject_type=subject_type, bounds=bounds):
                subjects = [
                    b"a " * (12_000 if index < long_count else 2) + str(index).encode()
                    for index in range(64)
                ]
                subjects[long_count] = subject_type(subjects[long_count])
                long_rows_per_task = []

                def record_tasks(tasks, *, max_workers):
                    futures = []
                    for task in tasks:
                        results = task()
                        long_rows_per_task.append(
                            sum(int(match.group()) < long_count for match in results)
                        )
                        future = Future()
                        future.set_result(results)
                        futures.append(future)
                    return futures, max_workers

                with mock.patch("pcre.pcre.submit_thread_pool_tasks", record_tasks):
                    matches = pattern.parallel_map(subjects, max_workers=4, **bounds)
                self.assertEqual([int(match.group()) for match in matches], list(range(64)))
                self.assertIs(matches[long_count].string, subjects[long_count])
                self.assertLessEqual(len(long_rows_per_task), 8)
                self.assertLessEqual(max(long_rows_per_task), max_long_rows)

    def test_pattern_parallel_map(self):
        pattern = pcre.compile(r"\d+", Flag.THREADS)
        subjects = ["1", "22", "nope", "4444", "5", "66", "nope", "7777", "8"]
        results = pattern.parallel_map(subjects, method="findall")
        self.assertEqual(
            results,
            [["1"], ["22"], [], ["4444"], ["5"], ["66"], [], ["7777"], ["8"]],
        )

    def test_compile_existing_pattern_toggle(self):
        pattern = pcre.compile(r"foo")
        self.assertFalse(pattern.use_threads)
        self.assertEqual(pattern.thread_mode, "auto")
        toggled = pcre.compile(pattern, Flag.THREADS)
        self.assertIs(toggled, pattern)
        self.assertTrue(pattern.use_threads)

    def test_parallel_map_flags_argument(self):
        subjects = ["abc", "xyz"]
        results = pcre.parallel_map(r"\w+", subjects, flags=Flag.THREADS)
        self.assertEqual([match.group(0) for match in results], subjects)

    def test_parallel_map_unsupported_method(self):
        pattern = pcre.compile(r"foo", Flag.THREADS)
        with self.assertRaises(ValueError):
            pcre.parallel_map(pattern, ["foo"], method="sub")

    def test_benchmark_non_threaded_baseline(self):
        subjects = ["bench"] * 32
        sequential_pattern = pcre.compile(r"bench")
        start_seq = time.perf_counter()
        sequential_results = [
            sequential_pattern.search(subject) for subject in subjects
        ]
        seq_elapsed = time.perf_counter() - start_seq

        threaded_pattern = pcre.compile(r"bench", Flag.THREADS)
        start_par = time.perf_counter()
        threaded_results = pcre.parallel_map(
            threaded_pattern,
            subjects,
            method="search",
        )
        par_elapsed = time.perf_counter() - start_par

        self.assertEqual(
            [bool(result) for result in sequential_results],
            [bool(result) for result in threaded_results],
        )
        self.assertGreaterEqual(seq_elapsed, 0.0)
        self.assertGreaterEqual(par_elapsed, 0.0)

    def test_parallel_cross_over_lengths(self):
        self._skip_if_thread_barred()
        base_delay = 1e-05
        thread_penalty = 0.005
        tolerance = 0.003
        base_lengths = [1024, 4096, 16384]
        incremental_lengths = list(range(16 * 1024, 1024 * 1024 + 1, 16 * 1024))
        lengths = sorted(set(base_lengths + incremental_lengths))
        subject_count = 2
        pattern_cls = type(pcre.compile(r"baseline"))

        for method in ("match", "search", "fullmatch", "findall"):
            original = getattr(pattern_cls, method)

            def instrumented(self, subject, *, pos=0, endpos=None, options=0):
                chunks = max(1, len(subject) // 1024)
                delay = chunks * base_delay
                if threading.current_thread().name.startswith("pcre-worker"):
                    time.sleep(delay + thread_penalty)
                else:
                    time.sleep(delay)
                return original(self, subject, pos=pos, endpos=endpos, options=options)

            with mock.patch.object(pattern_cls, method, instrumented):
                pcre.clear_cache()
                pattern = pcre.compile(r"\w+", Flag.THREADS)

                slower_lengths: list[int] = []
                faster_lengths: list[int] = []
                parity_lengths: list[int] = []
                timings: list[tuple[int, float, float]] = []

                for length in lengths:
                    subjects = ["x" * length for _ in range(subject_count)]

                    start_seq = time.perf_counter()
                    sequential_results = [
                        getattr(pattern, method)(subject) for subject in subjects
                    ]
                    seq_elapsed = time.perf_counter() - start_seq

                    start_par = time.perf_counter()
                    parallel_results = pattern.parallel_map(subjects, method=method)
                    par_elapsed = time.perf_counter() - start_par

                    timings.append((length, seq_elapsed, par_elapsed))

                    if method == "findall":
                        self.assertEqual(sequential_results, parallel_results)
                    else:
                        sequential_groups = [
                            result.group(0) if result is not None else None
                            for result in sequential_results
                        ]
                        parallel_groups = [
                            result.group(0) if result is not None else None
                            for result in parallel_results
                        ]
                        self.assertEqual(sequential_groups, parallel_groups)

                    if par_elapsed + tolerance < seq_elapsed:
                        faster_lengths.append(length)
                    elif seq_elapsed + tolerance < par_elapsed:
                        slower_lengths.append(length)
                    else:
                        parity_lengths.append(length)

                self.assertTrue(
                    slower_lengths,
                    msg=f"{method} had no lengths where parallel execution was slower",
                )
                if not faster_lengths:
                    cpu_cores = os.cpu_count() or 0
                    print(
                        f"threaded backend warning: {method} saw no faster lengths; "
                        f"detected {cpu_cores} CPU cores"
                    )

                self.assertTrue(
                    faster_lengths,
                    msg=f"{method} had no lengths where parallel execution was faster",
                )

                crossover = min(faster_lengths)
                slower_cap = max(slower_lengths)

                print(
                    f"thread crossover {method}: slower ≤ {slower_cap} bytes, "
                    f"faster ≥ {crossover} bytes, parity={parity_lengths}"
                )
                for length, seq_elapsed, par_elapsed in sorted(timings):
                    delta = seq_elapsed - par_elapsed
                    ratio = (seq_elapsed / par_elapsed) if par_elapsed else float("inf")
                    if par_elapsed + tolerance < seq_elapsed:
                        trend = "threaded faster"
                    elif seq_elapsed + tolerance < par_elapsed:
                        trend = "threaded slower"
                    else:
                        trend = "parity"
                    print(
                        f"  {method:8} len={length:7}B seq={seq_elapsed:.4f}s par={par_elapsed:.4f}s "
                        f"Δ={delta:+.4f}s ratio={ratio:.2f}x -> {trend}"
                    )

                self.assertLess(
                    min(slower_lengths),
                    min(faster_lengths),
                    msg=(
                        f"Expected a crossover for {method}, but slower lengths {slower_lengths} "
                        f"do not precede faster lengths {faster_lengths}"
                    ),
                )


if __name__ == "__main__":
    unittest.main()
