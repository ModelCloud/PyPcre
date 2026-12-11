# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

"""Coverage tests for the global pattern-cache strategy."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _run_global_cache_script(source: str) -> dict[str, Any]:
    env = os.environ.copy()
    pythonpath_entries = [str(PROJECT_ROOT)]
    existing_pythonpath = env.get("PYTHONPATH")
    if existing_pythonpath:
        pythonpath_entries.append(existing_pythonpath)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)
    env["PYPCRE_CACHE_PATTERN_GLOBAL"] = "1"

    completed = subprocess.run(
        [sys.executable, "-c", source],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    if completed.stderr:
        raise AssertionError(f"unexpected stderr output: {completed.stderr}")
    return json.loads(completed.stdout)


def test_global_cache_strategy_is_active() -> None:
    script = textwrap.dedent(
        """
        import pcre.cache as cache_mod
        import json
        print(json.dumps({"strategy": cache_mod.cache_strategy()}))
        """
    )
    result = _run_global_cache_script(script)
    assert result["strategy"] == "global"


def test_global_cache_limit_and_clear() -> None:
    script = textwrap.dedent(
        """
        import pcre.cache as cache_mod
        import json

        def wrapper(raw):
            return raw

        cache_mod.clear_cache()
        cache_mod.set_cache_limit(2)
        cache_mod.cached_compile("a", 0, wrapper, jit=False)
        cache_mod.cached_compile("b", 0, wrapper, jit=False)
        cache_mod.cached_compile("c", 0, wrapper, jit=False)

        before = len(cache_mod._GLOBAL_STATE.pattern_cache)
        cache_mod.clear_cache()
        after = len(cache_mod._GLOBAL_STATE.pattern_cache)
        limit = cache_mod.get_cache_limit()
        print(json.dumps({"before": before, "after": after, "limit": limit}))
        """
    )
    result = _run_global_cache_script(script)
    assert result["before"] == 2
    assert result["after"] == 0
    assert result["limit"] == 2


def test_global_cache_limit_zero_disables_caching() -> None:
    script = textwrap.dedent(
        """
        import pcre.cache as cache_mod
        import json

        calls = []
        def wrapper(raw):
            calls.append(raw)
            return raw

        def fake_compile(pattern, *, flags=0, jit=False):
            calls.append(("compile", pattern))
            return pattern

        cache_mod._pcre2.compile = fake_compile
        cache_mod.clear_cache()
        cache_mod.set_cache_limit(0)

        cache_mod.cached_compile("x", 0, wrapper, jit=False)
        cache_mod.cached_compile("x", 0, wrapper, jit=False)

        print(json.dumps({"calls": calls}))
        """
    )
    result = _run_global_cache_script(script)
    assert result["calls"].count(["compile", "x"]) == 2


def test_global_cache_shrinks_to_new_limit() -> None:
    script = textwrap.dedent(
        """
        import pcre.cache as cache_mod
        import json

        def wrapper(raw):
            return raw

        def fake_compile(pattern, *, flags=0, jit=False):
            return pattern

        cache_mod._pcre2.compile = fake_compile
        cache_mod.clear_cache()
        cache_mod.set_cache_limit(10)
        for i in range(5):
            cache_mod.cached_compile(str(i), 0, wrapper, jit=False)

        cache_mod.set_cache_limit(2)
        size = len(cache_mod._GLOBAL_STATE.pattern_cache)
        print(json.dumps({"size": size}))
        """
    )
    result = _run_global_cache_script(script)
    assert result["size"] == 2


def test_global_cache_shares_only_immutable_code_between_thread_policies() -> None:
    script = textwrap.dedent(
        """
        import concurrent.futures
        import json
        import threading
        import pcre

        barrier = threading.Barrier(2)
        def worker(flag):
            barrier.wait(timeout=5)
            pattern = pcre.compile("shared-policy", flags=int(flag | pcre.Flag.NO_JIT))
            return id(pattern), id(pattern._pattern), pattern.thread_mode

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            enabled_future = executor.submit(worker, pcre.Flag.THREADS)
            disabled_future = executor.submit(worker, pcre.Flag.NO_THREADS)
            enabled = enabled_future.result()
            disabled = disabled_future.result()

        print(json.dumps({"enabled": enabled, "disabled": disabled}))
        """
    )
    result = _run_global_cache_script(script)
    assert result["enabled"][0] != result["disabled"][0]
    assert result["enabled"][1] == result["disabled"][1]
    assert result["enabled"][2] == "enabled"
    assert result["disabled"][2] == "disabled"


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(), reason="requires fork"
)
def test_fork_child_can_configure_compile_and_clear_while_parent_owns_cache_locks():
    result = _run_global_cache_script(
        textwrap.dedent(
            """
            import json
            import multiprocessing
            import threading

            import pcre
            from pcre import cache, pcre as core

            pcre.configure(jit=False)
            pcre.set_cache_limit(4)
            locked = threading.Event()
            release = threading.Event()

            def hold_cache_locks():
                with (
                    cache._GLOBAL_STATE.lock,
                    cache._CACHE_EPOCH_LOCK,
                    cache._CACHE_CONTROL_LOCK,
                    core._DEFAULT_CONFIG_LOCK,
                    core._THREAD_CACHE_DEFAULT_LOCK,
                ):
                    locked.set()
                    assert release.wait(5)

            def child_task():
                assert pcre.configure() is False
                assert pcre.compile("forked-cache").fullmatch("forked-cache")
                pcre.clear_cache()
                assert pcre.get_cache_limit() == 4

            worker = threading.Thread(target=hold_cache_locks)
            worker.start()
            child = multiprocessing.get_context("fork").Process(target=child_task)
            try:
                assert locked.wait(5)
                child.start()
            finally:
                release.set()
                worker.join(5)

            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()
                raise RuntimeError("forked child could not acquire cache lock")

            print(json.dumps({"child_exitcode": child.exitcode}))
            """
        )
    )
    assert result["child_exitcode"] == 0


def test_global_clear_finishes_native_cache_before_publishing_generation():
    result = _run_global_cache_script(
        textwrap.dedent(
            """
            import json
            from concurrent.futures import ThreadPoolExecutor
            from threading import Event
            from unittest.mock import patch

            import pcre
            import pcre_ext_c
            from pcre import cache

            key = "global-clear-order"
            old = pcre.compile(key, pcre.Flag.NO_JIT)
            epoch_before = cache.get_cache_epoch()
            epochs = []
            clearing, proceed = Event(), Event()
            native_clear = pcre_ext_c.clear_pattern_cache

            def paused_clear():
                epochs.append(cache.get_cache_epoch())
                clearing.set()
                assert proceed.wait(5)
                native_clear()

            with patch.object(pcre_ext_c, "clear_pattern_cache", paused_clear):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    writer = pool.submit(pcre.clear_cache)
                    try:
                        assert clearing.wait(5)
                        reader = pool.submit(pcre.compile, key, pcre.Flag.NO_JIT)
                    finally:
                        proceed.set()
                    writer.result(timeout=5)
                    reader.result(timeout=5)

            fresh = pcre.compile(key, pcre.Flag.NO_JIT)
            print(json.dumps({
                "epoch_published_after_native_clear": epochs == [epoch_before],
                "uses_fresh_native_code": fresh._pattern is not old._pattern,
            }))
            """
        )
    )
    assert result == {
        "epoch_published_after_native_clear": True,
        "uses_fresh_native_code": True,
    }


def test_equal_effective_global_limits_keep_worker_cache_warm():
    result = _run_global_cache_script(
        textwrap.dedent(
            """
            import json
            from concurrent.futures import ThreadPoolExecutor

            import pcre

            def compile_pattern():
                return pcre.compile("unchanged-global-limit", pcre.Flag.NO_JIT)

            pcre.set_cache_limit(None)
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(compile_pattern).result(timeout=5)
                pcre.set_cache_limit(None)
                assert pool.submit(compile_pattern).result(timeout=5) is first
                pcre.set_cache_limit(256)
                assert pcre.get_cache_limit() == 256
                same = pool.submit(compile_pattern).result(timeout=5) is first
            print(json.dumps({"same_wrapper": same}))
            """
        )
    )
    assert result == {"same_wrapper": True}


def test_published_zero_limit_invalidates_hot_lookup_before_cache_notification():
    result = _run_global_cache_script(
        textwrap.dedent(
            """
            import json
            from concurrent.futures import ThreadPoolExecutor
            from threading import Event
            from unittest.mock import patch

            import pcre
            from pcre import cache

            def lookup(source, entry):
                if entry == "compile":
                    return pcre.compile(source)
                return pcre.search(source, source).re

            def check(entry):
                pcre.set_cache_limit(4)
                source = "published-cache-limit"
                warm = lookup(source, entry)
                notified, finish = Event(), Event()
                notify = cache._notify_cache_control

                def pause():
                    notified.set()
                    assert finish.wait(5)
                    notify()

                with patch.object(cache, "_notify_cache_control", pause):
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        writer = executor.submit(pcre.set_cache_limit, 0)
                        try:
                            assert notified.wait(5)
                            assert pcre.get_cache_limit() == 0
                            return lookup(source, entry) is not warm
                        finally:
                            finish.set()
                            writer.result(timeout=5)

            print(json.dumps({"compile": check("compile"), "search": check("search")}))
            """
        )
    )
    assert result == {"compile": True, "search": True}
