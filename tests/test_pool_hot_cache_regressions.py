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
    assert len(pcre.parallel_map(pattern, ["a"] * 32)) == 32

pcre.configure_thread_pool(max_workers=1)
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
