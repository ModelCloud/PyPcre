# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

from __future__ import annotations

import gzip
import json
import os
import platform
import shlex
import subprocess
import sys
import tarfile
from itertools import chain
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_ext import build_ext
from setuptools.command.sdist import sdist


ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import setup_utils
from setup_utils import (
    augment_compile_flags,
    compiler_supports_flag,
    compiler_supports_flags,
    discover_include_dirs,
    discover_library_dirs,
    ensure_python_headers,
    extend_env_paths,
    extend_unique,
    filter_incompatible_multiarch,
    find_library_with_brew,
    find_library_with_ldconfig,
    find_library_with_pkg_config,
    has_header,
    has_library,
    is_solaris_platform,
    is_truthy_env,
    is_windows_platform,
    is_wsl_environment,
    locate_library_file,
    prepare_pcre2_source,
    run_pkg_config,
)


MODULE_SOURCES = [
    "pcre_ext/pcre2.c",
    "pcre_ext/abi.c",
    "pcre_ext/pattern_cache.c",
    "pcre_ext/jit_support.c",
    "pcre_ext/string_helpers.c",
    "pcre_ext/error.c",
    "pcre_ext/cache.c",
    "pcre_ext/flag.c",
    "pcre_ext/util.c",
    "pcre_ext/memory.c",
]

PCRE_EXT_DIR = ROOT_DIR / "pcre_ext"
PCRE2_REPO_URL = "https://github.com/PCRE2Project/pcre2.git"
PCRE2_TAG = "pcre2-10.46"
# Commit the tag must resolve to; matches the pcre_ext/pcre2-10.46 submodule
# gitlink. Tags are mutable, so a source build verifies the checkout against
# this SHA before compiling anything from it.
PCRE2_COMMIT = "b2bd4254b379b9d7dc9a3dda060a7e27009ccdff"

# Platform-specific library naming/selection
if os.name == "nt":
    # Only accept MSVC libraries on Windows; never consider .a
    LIB_EXTENSIONS = [".lib"]
    # Prefer the static library when we build PCRE2 ourselves; fall back to import lib
    LIBRARY_BASENAME = "pcre2-8-static"
    LIBRARY_SEARCH_PATTERNS = [
        "**/pcre2-8-static.lib",
        "**/pcre2-8.lib",
        "**/pcre2-8.dll",  # runtime (for packaging/copying), not for linking
    ]
else:
    LIB_EXTENSIONS = [
        ".so",
        ".so.0",
        ".so.1",
        ".a",
        ".dylib",
        ".sl",
    ]
    LIBRARY_BASENAME = "libpcre2-8"
    LIBRARY_SEARCH_PATTERNS = [
        f"**/{LIBRARY_BASENAME}.a",
        f"**/{LIBRARY_BASENAME}.so",
        f"**/{LIBRARY_BASENAME}.so.*",
        f"**/{LIBRARY_BASENAME}.dylib",
    ]

RUNTIME_LIBRARY_FILES: list[str] = []

setup_utils.configure_environment(
    pcre_ext_dir=PCRE_EXT_DIR,
    repo_url=PCRE2_REPO_URL,
    repo_tag=PCRE2_TAG,
    repo_commit=PCRE2_COMMIT,
    lib_extensions=LIB_EXTENSIONS,
    library_basename=LIBRARY_BASENAME,
    library_search_patterns=LIBRARY_SEARCH_PATTERNS,
)

if is_solaris_platform():
    os.environ["PYPCRE_BUILD_FROM_SOURCE"] = "1"


def filter_with_real_path(paths: list[str]) -> list[str]:
    unique_libs = []
    seen_realpaths = set()
    for path in paths:
        real = os.path.realpath(path)
        if real not in seen_realpaths:
            seen_realpaths.add(real)
            unique_libs.append(path)
    return unique_libs


def collect_build_config() -> dict[str, list[str] | list[tuple[str, str | None]]]:
    include_dirs: list[str] = []
    library_dirs: list[str] = []
    libraries: list[str] = []
    extra_compile_args: list[str] = []
    extra_link_args: list[str] = []
    define_macros: list[tuple[str, str | None]] = []
    library_files: list[str] = []

    source_include_dirs, source_library_dirs, source_library_files = prepare_pcre2_source()
    for directory in source_include_dirs:
        extend_unique(include_dirs, directory)
    for directory in source_library_dirs:
        extend_unique(library_dirs, directory)
    for path in source_library_files:
        extend_unique(library_files, path)

    extend_env_paths(include_dirs, "PYPCRE_INCLUDE_DIR")

    explicit_library_files: list[str] = []
    env_lib_path = os.environ.get("PYPCRE_LIBRARY_PATH")
    if env_lib_path:
        for raw_path in env_lib_path.split(os.pathsep):
            candidate = raw_path.strip()
            if not candidate:
                continue
            path = Path(candidate)
            if path.is_file() or any(candidate.endswith(ext) for ext in LIB_EXTENSIONS):
                extend_unique(library_files, str(path))
                extend_unique(explicit_library_files, str(path))
                parent = str(path.parent)
                if parent:
                    extend_unique(library_dirs, parent)
            else:
                extend_unique(library_dirs, candidate)

    extend_env_paths(library_dirs, "PYPCRE_LIBRARY_DIR")
    configured_library_dirs = tuple(library_dirs)
    pkg_config_library_files: list[Path] = []

    use_pkg_config = not source_library_files and (
        not is_windows_platform() or is_wsl_environment()
    )
    if use_pkg_config:
        cflags = run_pkg_config("--cflags")
        libs = run_pkg_config("--libs")

        for flag in cflags:
            if flag.startswith("-I") and len(flag) > 2:
                extend_unique(include_dirs, flag[2:])
            elif flag.startswith("-D") and len(flag) > 2:
                name_value = flag[2:].split("=", 1)
                define_macros.append((name_value[0], name_value[1] if len(name_value) > 1 else None))
            else:
                extra_compile_args.append(flag)

        for flag in libs:
            if flag.startswith("-L") and len(flag) > 2:
                extend_unique(library_dirs, flag[2:])
            elif flag.startswith("-l") and len(flag) > 2:
                extend_unique(libraries, flag[2:])
            else:
                path = Path(flag)
                if (
                    path.name.startswith(f"{LIBRARY_BASENAME}.")
                    and (
                        path.suffix in LIB_EXTENSIONS
                        or path.name.startswith(f"{LIBRARY_BASENAME}.so.")
                    )
                    and path.is_file()
                ):
                    pkg_config_library_files.append(path)
                else:
                    extra_link_args.append(flag)

    extend_env_paths(libraries, "PYPCRE_LIBRARIES")

    if not source_library_files:
        automatic_library_dirs = [
            *library_dirs[len(configured_library_dirs):], *discover_library_dirs(),
        ]
        for located in chain(
            (locate_library_file(Path(path)) for path in configured_library_dirs),
            pkg_config_library_files,
            (locate_library_file(Path(path)) for path in automatic_library_dirs),
        ):
            if located is not None:
                extend_unique(library_files, str(located))

        if use_pkg_config:
            for path in find_library_with_pkg_config():
                extend_unique(library_files, path)

        for path in find_library_with_ldconfig():
            extend_unique(library_files, path)

        for path in find_library_with_brew():
            extend_unique(library_files, path)

    library_dirs = filter_incompatible_multiarch(library_dirs)
    library_files = filter_incompatible_multiarch(library_files)
    if source_library_files and not any(
        path in library_files and Path(path).suffix.lower() != ".dll"
        for path in source_library_files
    ):
        raise RuntimeError("Built PCRE2 library does not match the Python extension target")
    for path in explicit_library_files:
        if path not in library_files:
            raise RuntimeError(f"Explicit PCRE2 library has an incompatible Python target: {path}")

    env_cflags = os.environ.get("PYPCRE_CFLAGS")
    if env_cflags:
        extra_compile_args.extend(shlex.split(env_cflags))

    has_std_flag = any(
        flag.lower().startswith("/std:") or flag.startswith("-std=") for flag in extra_compile_args
    )
    has_msvc_atomics_flag = any(flag.lower() == "/experimental:c11atomics" for flag in extra_compile_args)
    if is_windows_platform():
        if not has_std_flag:
            c11_probe = (
                "#if !defined(__STDC_VERSION__) || __STDC_VERSION__ < 201112L\n"
                "#error C11 support required\n"
                "#endif\n"
                "int main(void) {\n"
                "    int value = 1;\n"
                "    return _Generic(value, int: 0, default: 1);\n"
                "}\n"
            )
            if compiler_supports_flags(["/std:c11"], code=c11_probe):
                extra_compile_args.append("/std:c11")
            elif compiler_supports_flags(["/std:clatest"], code=c11_probe):
                extra_compile_args.append("/std:clatest")
            else:
                raise RuntimeError("MSVC requires /std:c11 or newer for atomics support")
        if not has_msvc_atomics_flag and compiler_supports_flag("/experimental:c11atomics"):
            extra_compile_args.append("/experimental:c11atomics")
    elif not has_std_flag:
        if compiler_supports_flag("-std=c11"):
            extra_compile_args.append("-std=c11")
        else:
            extra_compile_args.append("-std=c99")

    ensure_python_headers(include_dirs)

    if not has_header(include_dirs):
        include_dirs.extend(discover_include_dirs())

    if not has_library(library_dirs):
        library_dirs.extend(discover_library_dirs())

    runtime_libraries: list[str] = []

    if library_files:
        for runtime_path in library_files:
            lower_name = runtime_path.lower()
            if lower_name.endswith(".dll") or lower_name.endswith(".dylib") or ".so" in Path(runtime_path).name:
                extend_unique(runtime_libraries, runtime_path)

        linkable_files: list[str] = []
        for path in library_files:
            suffix = Path(path).suffix.lower()
            if suffix == ".dll":
                continue
            linkable_files.append(path)

        if linkable_files:
            libraries = [lib for lib in libraries if lib != "pcre2-8"]
            for path in linkable_files:
                extend_unique(extra_link_args, path)
                parent = str(Path(path).parent)
                if parent:
                    extend_unique(library_dirs, parent)
        elif "pcre2-8" not in libraries:
            libraries.append("pcre2-8")
    elif "pcre2-8" not in libraries:
        libraries.append("pcre2-8")

    if sys.platform.startswith("linux") and "dl" not in libraries:
        libraries.append("dl")

    if is_windows_platform():
        has_runtime_dll = any(path.lower().endswith(".dll") for path in runtime_libraries)
        force_static_env = is_truthy_env("PYPCRE_FORCE_STATIC")
        if (force_static_env or (library_files and not has_runtime_dll)) and not any(
            macro[0] == "PCRE2_STATIC" for macro in define_macros
        ):
            define_macros.append(("PCRE2_STATIC", "1"))

    augment_compile_flags(extra_compile_args)

    RUNTIME_LIBRARY_FILES.clear()
    RUNTIME_LIBRARY_FILES.extend(runtime_libraries)

    if is_solaris_platform() and platform.architecture()[0] == "64bit":
        extra_link_args_x64 = [path for path in extra_link_args if '64' in path]
        if extra_link_args_x64:
            extra_link_args = extra_link_args_x64

    # On Windows, only keep .lib paths in extra_link_args (drop accidental .a)
    if os.name == "nt":
        extra_link_args = [p for p in extra_link_args if p.lower().endswith(".lib")]

    extra_link_args = filter_with_real_path(extra_link_args)
    extra_link_args.extend(shlex.split(os.environ.get("PYPCRE_LDFLAGS", "")))
    if sys.platform == "darwin" and (target := os.environ.get("MACOSX_DEPLOYMENT_TARGET")):
        # Python may hardcode its own deployment flag in the compiler command.
        # Use the requested target for both halves of the extension build.
        deployment_flag = f"-mmacosx-version-min={target}"
        extra_compile_args.append(deployment_flag)
        extra_link_args.append(deployment_flag)
    config = {
        "include_dirs": include_dirs,
        "library_dirs": library_dirs,
        "libraries": libraries,
        "extra_compile_args": extra_compile_args,
        "extra_link_args": extra_link_args,
        "define_macros": define_macros,
    }

    print(f"build config: {config}")

    return config


class PyPcreBuildExt(build_ext):
    def run(self):
        if sys.implementation.name != "cpython":
            raise RuntimeError("PyPcre requires CPython 3.10 or later to build its native extension.")
        super().run()

    def build_extensions(self):
        config = collect_build_config()
        version = self.distribution.get_version()
        # Distutils considers timestamps only. Keep a dependency whose content
        # changes when the effective build settings change.
        stamp = Path(self.build_temp) / "pypcre-build-config.json"
        compiler_commands = {
            name: value
            for name in ("compiler", "compiler_so", "compiler_cxx", "linker_so",
                         "cc", "linker")
            if isinstance(value := getattr(self.compiler, name, None), (list, tuple, str))
        }
        build_settings = json.dumps(
            {
                "config": config,
                "version": version,
                "compiler": compiler_commands,
                "debug": self.debug,
                "environment": {
                    name: os.environ.get(name)
                    for name in ("ARCHFLAGS", "CFLAGS", "CPPFLAGS", "LDFLAGS",
                                 "MACOSX_DEPLOYMENT_TARGET", "SDKROOT")
                },
            },
            sort_keys=True,
        )
        if not stamp.is_file() or stamp.read_text(encoding="utf-8") != build_settings:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(build_settings, encoding="utf-8")

        linked_files = [
            argument for argument in config["extra_link_args"] if Path(argument).is_file()
        ]
        for extension in self.extensions:
            for name, values in config.items():
                setattr(extension, name, values)
            extension.depends = list(dict.fromkeys([
                *extension.depends, str(stamp), *linked_files,
            ]))
        self.compiler.define_macro("PYPCRE_VERSION", f'"{version}"')
        super().build_extensions()


class PyPcreSdist(sdist):
    def make_archive(
        self, base_name, format, root_dir=None, base_dir=None, owner=None, group=None
    ):
        epoch = os.environ.get("SOURCE_DATE_EPOCH")
        if epoch is None or format != "gztar" or owner is not None or group is not None:
            return super().make_archive(base_name, format, root_dir, base_dir, owner, group)
        mtime = int(epoch)
        archive_path = Path(f"{base_name}.tar.gz")
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        tree = base_dir or "."

        def normalize(info):
            info.mtime = mtime
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            executable = info.isdir() or info.mode & 0o111
            info.mode = 0o755 if executable else 0o644
            return info

        with (
            archive_path.open("wb") as destination,
            gzip.GzipFile(filename="", mode="wb", fileobj=destination, mtime=mtime) as compressed,
            tarfile.open(fileobj=compressed, mode="w|") as archive,
        ):
            archive.add(Path(root_dir or ".") / tree, arcname=tree, filter=normalize)
        return str(archive_path)


class PyPcreWheel(bdist_wheel):
    _packing_binary = False

    def run(self):
        self._packing_binary = True
        try:
            super().run()
        finally:
            self._packing_binary = False

    def get_tag(self):
        python, abi, platform_tag = super().get_tag()
        # PEP 660 asks for a tag without staging a distributable extension.
        if sys.platform != "darwin" or not self._packing_binary:
            return python, abi, platform_tag
        # Universal Python can build a single-architecture extension.
        # Derive this wheel's platform from the extension that will ship.
        extensions = list(Path(self.bdist_dir).rglob("pcre_ext_c*.so"))
        if len(extensions) != 1:
            raise RuntimeError("Expected one native extension in the macOS wheel")
        slices = set(subprocess.check_output(["lipo", "-archs", str(extensions[0])], text=True).split())
        if slices == {"arm64", "x86_64"}:
            architecture = "universal2"
        elif len(slices) == 1:
            architecture = slices.pop()
        else:
            raise RuntimeError(f"Unsupported macOS wheel architecture slices: {sorted(slices)}")
        prefix = platform_tag.split("_", 3)[:3]
        return python, abi, "_".join([*prefix, architecture])


EXTENSION = Extension(
    name="pcre_ext_c",
    sources=MODULE_SOURCES,
    depends=[
        "pyproject.toml",
        "setup.py",
        "setup_utils.py",
        "pcre/include/pypcre_abi.h",
        *sorted(path.relative_to(ROOT_DIR).as_posix() for path in PCRE_EXT_DIR.glob("*.h")),
    ],
)

setup(
    name="PyPcre",
    packages=["pcre"],
    package_data={"pcre": ["include/pypcre_abi.h"]},
    ext_modules=[EXTENSION],
    cmdclass={"build_ext": PyPcreBuildExt, "bdist_wheel": PyPcreWheel, "sdist": PyPcreSdist},
)
