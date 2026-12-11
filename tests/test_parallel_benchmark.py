"""Check the runtime information printed by the parallel benchmark."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pcre import threads


@pytest.mark.parametrize("subjects", [1, 9])
def test_parallel_benchmark_reports_actual_dispatch(subjects):
    if subjects > 1 and not threads.threading_supported():
        pytest.skip("host does not support the threaded backend")
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update(
        PYPCRE_PARALLEL_WORKERS="999",
        PYPCRE_PARALLEL_SUBJECTS=str(subjects),
        PYPCRE_PARALLEL_SIZE="5000",
        PYPCRE_PARALLEL_RUNS="1",
    )
    run = subprocess.run(
        [
            sys.executable,
            str(root / "benchmarks" / "parallel_map_hotpath.py"),
            "--jit",
            "off",
        ],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=20,
    )
    assert "workers_requested=999" in run.stdout
    assert "jit=False" in run.stdout
    assert f"gil_enabled={getattr(sys, '_is_gil_enabled', lambda: True)()}" in run.stdout
    if subjects == 1:
        assert "dispatch=inline pool_capacity=0 tasks=0" in run.stdout
    else:
        capacity = threads._max_threads()
        assert f"dispatch=pool pool_capacity={capacity} " in run.stdout
        assert "tasks=" in run.stdout


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"PYPCRE_PARALLEL_SIZE": "1"}, "too short for unique markers"),
        ({"PYPCRE_PARALLEL_RUNS": "0"}, "PYPCRE_PARALLEL_RUNS must be a positive integer"),
    ],
)
def test_parallel_benchmark_rejects_invalid_measurement_settings(overrides, message):
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update(
        PYPCRE_PARALLEL_WORKERS="2",
        PYPCRE_PARALLEL_SUBJECTS="16",
        PYPCRE_PARALLEL_SIZE="5000",
        PYPCRE_PARALLEL_RUNS="1",
    )
    env.update(overrides)
    run = subprocess.run(
        [sys.executable, str(root / "benchmarks" / "parallel_map_hotpath.py"), "--jit", "off"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert run.returncode == 2
    assert message in run.stderr
    assert not run.stdout
