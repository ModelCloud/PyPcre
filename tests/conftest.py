# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pytest

import pcre


@pytest.fixture(scope="session")
def jit_backend_available():
    try:
        compiled = pcre.compile("test-jit-capability", pcre.Flag.JIT)
    except pcre.PcreErrorJitBadoption:
        return False
    assert compiled.jit
    return True


@pytest.fixture(scope="session")
def require_jit_backend(jit_backend_available):
    if not jit_backend_available:
        pytest.skip("PCRE2 JIT support unavailable on this platform")
