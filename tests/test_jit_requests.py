# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import os
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("global_cache", ["0", "1"])
def test_jit_warning_and_explicit_requests(global_cache):
    env = dict(os.environ, PYPCRE_CACHE_PATTERN_GLOBAL=global_cache)
    program = r"""
    import sys

    import pcre
    import pcre_ext_c as raw

    assert not raw.compile("probe", jit=False).jit
    pcre.configure(jit=False)
    assert not pcre.compile("probe").jit
    print("interpreted only", file=sys.stderr)

    pcre.configure(jit=True)
    fallback = pcre.compile("pattern")
    assert raw.compile("pattern").jit == fallback.jit
    assert pcre.compile("pattern", pcre.Flag.CASELESS).jit == fallback.jit

    for compile_required in (
        lambda: pcre.compile("pattern", pcre.Flag.JIT),
        lambda: pcre.compile("pattern", [pcre.Flag.CASELESS, pcre.Flag.JIT]),
        lambda: raw.compile("pattern", jit=True),
    ):
        if fallback.jit:
            assert compile_required().jit
        else:
            try:
                compile_required()
            except raw.PcreError as exc:
                assert "jit_compile" in str(exc)
            else:
                raise AssertionError("explicit JIT accepted a fallback")

    print(fallback.jit)
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(program)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    warnings = result.stderr.splitlines()
    assert warnings[0] == "interpreted only"
    if result.stdout.strip() == "False":
        assert len(warnings) == 2
        assert "PCRE2 JIT is unavailable" in warnings[1]
    else:
        assert result.stdout.strip() == "True"
        assert len(warnings) == 1
