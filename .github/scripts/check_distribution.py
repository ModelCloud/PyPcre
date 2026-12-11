"""Smoke-check an installed PyPcre distribution in isolated Python."""

from importlib.metadata import distribution

import pcre


package = distribution("PyPcre")
assert pcre.__version__ == package.version
assert pcre.search("abc", "abc")

notices = ("LICENSE", "LICENSE-PCRE2.md", "LICENSE-SLJIT.txt")
missing = set(notices) - set(package.metadata.get_all("License-File") or ())
assert not missing, f"missing License-File metadata: {sorted(missing)}"
for notice in notices:
    assert package.read_text(f"licenses/{notice}"), f"missing installed notice: {notice}"
