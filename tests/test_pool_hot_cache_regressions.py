# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import multiprocessing
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pcre
import pytest
from pcre import pcre as core
from pcre import threads


@pytest.mark.parametrize("size", [0, 1, 8, 9])
def test_parallel_worker_count_validation_is_independent_of_batch_size(size):
    pattern = pcre.compile("a", pcre.Flag.THREADS)
    with pytest.raises(ValueError, match="max_workers"):
        pcre.parallel_map(pattern, ["a"] * size, max_workers=0)


@pytest.mark.skipif(not threads.threading_supported(), reason="requires a thread pool")
def test_parallel_map_override_preserves_configured_worker_count():
    original = threads.get_thread_pool_size()
    configured = pcre.configure_thread_pool(max_workers=2)
    if configured <= 1:
        pcre.configure_thread_pool(max_workers=original)
        pytest.skip("requires at least two available pool workers")
    try:
        pattern = pcre.compile("a", pcre.Flag.THREADS)
        assert len(pcre.parallel_map(pattern, ["a"] * 32, max_workers=1)) == 32
        assert threads.get_thread_pool_size() == configured
    finally:
        pcre.configure_thread_pool(max_workers=original)


@pytest.mark.skipif(
    not threads.threading_supported() or "fork" not in multiprocessing.get_all_start_methods(),
    reason="requires fork and a thread pool",
)
def test_parallel_map_recreates_a_warmed_executor_in_fork_child():
    source = """
import multiprocessing
import pcre

def run():
    assert len(pcre.parallel_map(pattern, ["a" * 5000] * 32)) == 32

pcre.configure_thread_pool(max_workers=2)
pattern = pcre.compile("a", pcre.Flag.THREADS)
run()
process = multiprocessing.get_context("fork").Process(target=run)
process.start()
process.join(5)
if process.is_alive():
    process.terminate()
    process.join()
    raise RuntimeError("fork child inherited the parent's executor")
assert process.exitcode == 0
"""
    completed = subprocess.run(
        [sys.executable, "-c", source], text=True, capture_output=True, timeout=15
    )
    assert completed.returncode == 0, completed.stderr


def test_inflight_compile_does_not_publish_hot_entry_for_new_thread_policy(monkeypatch):
    original_policy = threads.get_thread_default()
    pcre.configure_threads(enabled=False)
    source = "hot-cache-thread-config-transition"
    paused, resume = Event(), Event()
    original_compile = core._cached_module_pattern

    def pause_after_first_compile(*args, **kwargs):
        compiled = original_compile(*args, **kwargs)
        if not paused.is_set():
            paused.set()
            assert resume.wait(5)
        return compiled

    def compile_twice():
        return pcre.compile(source).thread_mode, pcre.compile(source).thread_mode

    monkeypatch.setattr(core, "_cached_module_pattern", pause_after_first_compile)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(compile_twice)
            assert paused.wait(5)
            try:
                pcre.configure_threads(enabled=True)
            finally:
                resume.set()
            assert future.result(timeout=5) == ("disabled", "auto")
    finally:
        pcre.configure_threads(enabled=original_policy)


@pytest.mark.parametrize("entry_point", ["module", "pattern"])
def test_disabled_parallel_map_leaves_subject_iterator_untouched(entry_point):
    pattern = pcre.compile("a", pcre.Flag.NO_THREADS)
    calls = []

    def subjects():
        calls.append("consumed")
        yield "a"

    with pytest.raises(RuntimeError, match="not enabled"):
        if entry_point == "module":
            pcre.parallel_map(pattern, subjects())
        else:
            pattern.parallel_map(subjects())
    assert calls == []


@pytest.mark.parametrize("value", [1.2, float("inf"), "2"])
def test_parallel_worker_count_rejects_non_integer_values(value):
    pattern = pcre.compile("a", pcre.Flag.THREADS)
    with pytest.raises(TypeError, match="max_workers"):
        pcre.parallel_map(pattern, ["a"], max_workers=value)


@pytest.mark.skipif(not threads.threading_supported(), reason="requires a thread pool")
def test_default_and_override_executors_are_reused(monkeypatch):
    original = threads.get_thread_pool_size()
    configured = pcre.configure_thread_pool(max_workers=3, preload=True)
    try:
        if configured < 3:
            pytest.skip("requires at least three available pool workers")
        constructed = []
        make_executor = threads.ThreadPoolExecutor

        def record_executor(*args, **kwargs):
            constructed.append(kwargs["max_workers"])
            return make_executor(*args, **kwargs)

        monkeypatch.setattr(threads, "ThreadPoolExecutor", record_executor)
        pattern = pcre.compile("a", pcre.Flag.THREADS)
        for override in (None, 2, None, 2, None):
            assert len(pattern.parallel_map(["a" * 5000] * 9, max_workers=override)) == 9
        assert constructed == [2]
    finally:
        pcre.configure_thread_pool(max_workers=original)


@pytest.mark.skipif(not threads.threading_supported(), reason="requires a thread pool")
@pytest.mark.parametrize("operation", ["configure", "shutdown"])
def test_pool_worker_can_retire_its_executor(operation):
    original = threads.get_thread_pool_size()
    configured = pcre.configure_thread_pool(max_workers=2)
    try:
        if configured < 2:
            pytest.skip("requires at least two available pool workers")
        pcre.configure_thread_pool(max_workers=1)

        class RetiringPattern(pcre.Pattern):
            def search(self, subject, **kwargs):
                if operation == "configure":
                    pcre.configure_thread_pool(max_workers=2)
                else:
                    pcre.shutdown_thread_pool()
                return super().search(subject, **kwargs)

        pattern = RetiringPattern(pcre.compile("a")._pattern)
        pattern.enable_threads()
        matches = pattern.parallel_map(["a"] * 9)
        assert [m.group() for m in matches] == ["a"] * 9
    finally:
        pcre.shutdown_thread_pool()
        pcre.configure_thread_pool(max_workers=original)


@pytest.mark.skipif(not threads.threading_supported(), reason="requires a thread pool")
def test_identical_config_retains_default_and_override_executors():
    original = threads.get_thread_pool_size()
    configured = pcre.configure_thread_pool(max_workers=2, preload=True)
    try:
        if configured < 2:
            pytest.skip("requires at least two available pool workers")
        default = threads.ensure_thread_pool()
        override = threads.ensure_thread_pool(1)
        pcre.configure_thread_pool(max_workers=2, preload=True)
        assert threads.ensure_thread_pool() is default
        assert threads.ensure_thread_pool(1) is override
    finally:
        pcre.shutdown_thread_pool()
        pcre.configure_thread_pool(max_workers=original)


@pytest.mark.skipif(not threads.threading_supported(), reason="requires a thread pool")
def test_direct_executor_task_runs_nested_map_inline(monkeypatch):
    original = threads.get_thread_pool_size()
    workers = pcre.configure_thread_pool(max_workers=2)
    try:
        if workers < 2:
            pytest.skip("requires at least two available pool workers")
        executor = threads.ensure_thread_pool()
        pattern = pcre.compile("a", pcre.Flag.THREADS)
        subjects = ["a" * 8192] * 16

        def unexpected_submission(*args, **kwargs):
            raise AssertionError("a shared pool worker submitted a nested batch")

        monkeypatch.setattr(core, "submit_thread_pool_tasks", unexpected_submission)
        matches = executor.submit(pattern.parallel_map, subjects).result(timeout=5)
        assert [match.group() for match in matches] == ["a"] * 16
    finally:
        pcre.shutdown_thread_pool()
        pcre.configure_thread_pool(max_workers=original)


def test_thread_configuration_query_and_threshold_change_preserve_warm_compile(monkeypatch):
    pcre.clear_cache()
    source = "warm-thread-configuration"
    compiled = pcre.compile(source)
    threshold = threads.get_auto_threshold()

    def unexpected_lookup(*args, **kwargs):
        raise AssertionError("unchanged thread policy invalidated the hot compile entry")

    with monkeypatch.context() as patch:
        patch.setattr(core, "_cached_module_pattern", unexpected_lookup)
        try:
            assert pcre.configure_threads() is threads.get_thread_default()
            assert pcre.compile(source) is compiled
            pcre.configure_threads(threshold=threshold + 1)
            assert threads.get_auto_threshold() == threshold + 1
            assert pcre.compile(source) is compiled
        finally:
            pcre.configure_threads(threshold=threshold)


@pytest.mark.parametrize("entry", ["compile", "search"])
def test_hot_lookup_tracks_published_thread_policy_before_notification(monkeypatch, entry):
    original = threads.get_thread_default()
    pcre.configure_threads(enabled=False)
    source = "concurrent-policy-query"
    ready, finish = Event(), Event()
    notify = threads._notify_thread_control

    def lookup():
        if entry == "compile":
            return pcre.compile(source)
        return pcre.search(source, source).re

    def pause_notify():
        ready.set()
        assert finish.wait(5)
        notify()

    try:
        assert lookup().thread_mode == "disabled"
        with monkeypatch.context() as patch:
            patch.setattr(threads, "_notify_thread_control", pause_notify)
            with ThreadPoolExecutor(max_workers=1) as pool:
                writer = pool.submit(pcre.configure_threads, enabled=True)
                try:
                    assert ready.wait(5)
                    assert pcre.configure_threads() is True
                    assert lookup().thread_mode == "auto"
                finally:
                    finish.set()
                assert writer.result(timeout=5) is True
    finally:
        pcre.configure_threads(enabled=original)


@pytest.mark.skipif(not threads.threading_supported(), reason="requires a thread pool")
def test_parallel_map_failure_cancels_pending_chunks():
    original = threads.get_thread_pool_size()
    workers = pcre.configure_thread_pool(max_workers=2)
    second_running, finish, last_started = Event(), Event(), Event()

    class FaultingPattern(pcre.Pattern):
        def search(self, subject, **kwargs):
            if subject == "fail":
                assert second_running.wait(5)
                raise ValueError("failed lookup")
            if subject in ("hold", "also"):
                if subject == "hold":
                    second_running.set()
                assert finish.wait(5)
            if subject == "last":
                last_started.set()
            return super().search(subject, **kwargs)

    try:
        if workers < 2:
            pytest.skip("requires two available PyPcre workers")
        pattern = FaultingPattern(pcre.compile("a", pcre.Flag.NO_JIT)._pattern)
        pattern.enable_threads()
        subjects = ["fail"] * 4 + ["hold"] * 4 + ["also"] * 4 + ["last"] * 4
        with pytest.raises(ValueError, match="failed lookup"):
            pattern.parallel_map(subjects)
        assert not last_started.is_set()
    finally:
        finish.set()
        pcre.shutdown_thread_pool()
        pcre.configure_thread_pool(max_workers=original)
    assert not last_started.is_set()
