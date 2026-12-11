"""Smoke-check an installed PyPcre distribution in isolated Python."""

import os
from importlib.metadata import distribution

import pcre


def check_release_version(version: str, tag: str, prerelease: bool) -> None:
    from packaging.version import InvalidVersion, Version

    try:
        expected = Version(tag)
    except InvalidVersion:
        raise SystemExit(f"Release tag {tag!r} is not a Python package version.") from None

    actual = Version(version)
    if actual != expected:
        raise SystemExit(f"Release tag {tag!r} does not match the distribution version {version!r}.")
    if prerelease and not actual.is_prerelease:
        raise SystemExit(f"GitHub prerelease {tag!r} requires a prerelease distribution version.")


package = distribution("PyPcre")
assert pcre.__version__ == package.version
assert pcre.search("abc", "abc")
assert package.locate_file("pcre/include/pypcre_abi.h").is_file(), "missing installed C ABI header"
project_links = package.metadata.get_all("Project-URL") or ()
assert "Documentation, https://github.com/ModelCloud/PyPcre/wiki" in project_links

if release_tag := os.environ.get("PYPCRE_RELEASE_TAG"):
    check_release_version(
        package.version,
        release_tag,
        os.environ.get("PYPCRE_GITHUB_PRERELEASE") == "true",
    )

notices = ("LICENSE", "LICENSE-PCRE2.md", "LICENSE-SLJIT.txt")
missing = set(notices) - set(package.metadata.get_all("License-File") or ())
assert not missing, f"missing License-File metadata: {sorted(missing)}"
for notice in notices:
    assert package.read_text(f"licenses/{notice}"), f"missing installed notice: {notice}"
