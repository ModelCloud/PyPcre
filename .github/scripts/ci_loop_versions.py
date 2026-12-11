import argparse
import json
import tomllib
from pathlib import Path

import requests
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version


def get_versions(package: str, version_spec: str) -> list[str]:
    specifier = SpecifierSet(version_spec)

    url = f"https://pypi.org/pypi/{package}/json"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    all_versions = data["releases"].keys()

    matched = sorted(
        (Version(v) for v in all_versions if Version(v) in specifier),
        reverse=True,
    )
    return [str(v) for v in matched]


def build_requirement(package: str) -> Requirement:
    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    with project.open("rb") as file:
        requirements = tomllib.load(file)["build-system"]["requires"]
    for entry in requirements:
        requirement = Requirement(entry)
        if requirement.name == package:
            return requirement
    raise ValueError(f"{package!r} is not a build requirement in {project.name}")


def main():
    parser = argparse.ArgumentParser(description="List matching PyPI versions as JSON")
    parser.add_argument("package", help="package name, e.g. setuptools")
    parser.add_argument(
        "version", nargs="?", help="version spec (defaults to the build requirement)"
    )
    args = parser.parse_args()

    spec = args.version
    if spec is None:
        spec = str(build_requirement(args.package).specifier)
    versions = get_versions(args.package, spec)
    print(json.dumps(versions))


if __name__ == "__main__":
    main()
