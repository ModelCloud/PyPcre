"""Smoke-check an installed PyPcre distribution in isolated Python."""

from importlib.metadata import distribution

import pcre


package = distribution("PyPcre")
assert pcre.__version__ == package.version
assert pcre.search("abc", "abc")
assert package.locate_file("pcre/include/pypcre_abi.h").is_file(), "missing installed C ABI header"
project_links = package.metadata.get_all("Project-URL") or ()
assert "Documentation, https://github.com/ModelCloud/PyPcre/wiki" in project_links

notices = ("LICENSE", "LICENSE-PCRE2.md", "LICENSE-SLJIT.txt")
missing = set(notices) - set(package.metadata.get_all("License-File") or ())
assert not missing, f"missing License-File metadata: {sorted(missing)}"
for notice in notices:
    assert package.read_text(f"licenses/{notice}"), f"missing installed notice: {notice}"
