# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pytest

import pcre


@pytest.fixture(scope="session")
def require_jit_backend():
    try:
        pcre.compile("test-jit-capability", pcre.Flag.JIT)
    except pcre.PcreError:
        pytest.skip("PCRE2 JIT support unavailable on this platform")
