# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

from __future__ import annotations

import hashlib
import json
import os
import platform
import shlex
import shutil
import struct
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path

from setuptools._distutils.ccompiler import CCompiler, new_compiler
from setuptools._distutils.errors import CCompilerError, DistutilsExecError
from setuptools._distutils.sysconfig import customize_compiler

_PCRE_EXT_DIR: Path | None = None
_PCRE2_REPO_URL: str | None = None
_PCRE2_TAG: str | None = None
_PCRE2_COMMIT: str | None = None

_LIB_EXTENSIONS: tuple[str, ...] = ()
_LIBRARY_BASENAME: str | None = None
_LIBRARY_SEARCH_PATTERNS: tuple[str, ...] = ()

VS_DOWNLOAD_URL = "https://aka.ms/vs"


def _ensure_macos_archflags() -> None:
    if sys.platform != "darwin":
        return
    if os.environ.get("ARCHFLAGS"):
        return
    machine = platform.machine()
    if not machine:
        return
    normalized = machine.lower()
    if normalized == "aarch64":
        normalized = "arm64"
    os.environ["ARCHFLAGS"] = f"-arch {normalized}"


def configure_environment(
        *,
        pcre_ext_dir: Path,
        repo_url: str,
        repo_tag: str,
        repo_commit: str | None = None,
        lib_extensions: Iterable[str],
        library_basename: str,
        library_search_patterns: Iterable[str],
) -> None:
    """Inject project-specific constants from setup.py."""

    global _PCRE_EXT_DIR, _PCRE2_REPO_URL, _PCRE2_TAG, _PCRE2_COMMIT
    global _LIB_EXTENSIONS, _LIBRARY_BASENAME, _LIBRARY_SEARCH_PATTERNS

    _PCRE_EXT_DIR = pcre_ext_dir
    _PCRE2_REPO_URL = repo_url
    _PCRE2_TAG = repo_tag
    _PCRE2_COMMIT = repo_commit.lower() if repo_commit else None
    _LIB_EXTENSIONS = tuple(lib_extensions)
    _LIBRARY_BASENAME = library_basename
    _LIBRARY_SEARCH_PATTERNS = tuple(library_search_patterns)

    _ensure_macos_archflags()


def _require_config(value: object, name: str) -> object:
    if value is None or (isinstance(value, tuple) and not value):
        raise RuntimeError(
            f"setup_utils.configure_environment() must be called before accessing {name}"
        )
    return value


def _get_pcre_ext_dir() -> Path:
    return _require_config(_PCRE_EXT_DIR, "PCRE_EXT_DIR")  # type: ignore[return-value]


def _get_repo_url() -> str:
    return _require_config(_PCRE2_REPO_URL, "PCRE2_REPO_URL")  # type: ignore[return-value]


def _get_repo_tag() -> str:
    return _require_config(_PCRE2_TAG, "PCRE2_TAG")  # type: ignore[return-value]


def _verify_pcre2_checkout(destination: Path) -> None:
    """Refuse to build from a PCRE2 checkout that is not the pinned commit.

    ``git clone --branch <tag>`` follows whatever the tag points to at install
    time, so the resolved commit is checked against the SHA pinned in setup.py
    (git object IDs then cover the tree and the sljit submodule gitlink).
    """

    expected = _PCRE2_COMMIT
    if not expected:
        return
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD^{commit}"],
            cwd=destination,
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:  # pragma: no cover - git missing on build host
        raise RuntimeError("git is required to verify the PCRE2 source checkout") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Unable to determine the commit of the PCRE2 checkout at {destination}"
        ) from exc
    actual = completed.stdout.strip().lower()
    if actual != expected:
        raise RuntimeError(
            f"PCRE2 checkout at {destination} is at commit {actual or '<unknown>'}, "
            f"expected pinned commit {expected} for tag {_get_repo_tag()}. "
            "Remove the directory and rebuild; if the upstream tag moved, update "
            "PCRE2_COMMIT in setup.py after reviewing the change."
        )


def _get_lib_extensions() -> tuple[str, ...]:
    return _require_config(_LIB_EXTENSIONS, "LIB_EXTENSIONS")  # type: ignore[return-value]


def _get_library_basename() -> str:
    return _require_config(_LIBRARY_BASENAME, "LIBRARY_BASENAME")  # type: ignore[return-value]


def _get_library_search_patterns() -> tuple[str, ...]:
    return _require_config(_LIBRARY_SEARCH_PATTERNS, "LIBRARY_SEARCH_PATTERNS")  # type: ignore[return-value]


def _run_pkg_config(*args: str) -> list[str]:
    try:
        result = subprocess.run(
            ["pkg-config", *args, "libpcre2-8"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return []
    return shlex.split(result.stdout.strip())


def _run_pkg_config_var(argument: str) -> str | None:
    try:
        result = subprocess.run(
            ["pkg-config", argument, "libpcre2-8"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _run_command(command: list[str]) -> str | None:
    try:
        result = subprocess.run(
            command,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _log_cmake_validation_failure(path: str, error: subprocess.CalledProcessError) -> None:
    message_parts = [
        f"Detected CMake at {path} but `cmake --version` exited with {error.returncode}.",
    ]
    if error.stdout:
        message_parts.append("stdout:\n" + error.stdout.rstrip())
    if error.stderr:
        message_parts.append("stderr:\n" + error.stderr.rstrip())
    sys.stderr.write("\n".join(message_parts) + "\n")


def _path_contains_pyenv_shims(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    return ".pyenv" in normalized and "/shims/" in normalized


def _is_python_script(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            first_line = handle.readline().strip().lower()
    except OSError:
        return False
    if not first_line.startswith(b"#!"):
        return False
    return b"python" in first_line


def _is_pyenv_python_shim(path: str) -> bool:
    return _path_contains_pyenv_shims(path) and _is_python_script(path)


def _log_skipping_pyenv_shim(path: str) -> None:
    sys.stderr.write(f"Ignoring pyenv CMake shim at {path}\n")


def _path_without_pyenv_shims() -> str | None:
    raw_path = os.environ.get("PATH")
    if not raw_path:
        return None
    entries: list[str] = []
    for part in raw_path.split(os.pathsep):
        candidate = part.strip()
        if not candidate:
            continue
        if _path_contains_pyenv_shims(candidate):
            continue
        entries.append(candidate)
    if not entries:
        return None
    return os.pathsep.join(entries)


def _candidate_extensions() -> list[str]:
    if os.name != "nt":
        return [""]
    pathext = os.environ.get("PATHEXT")
    if not pathext:
        return ["", ".exe", ".bat", ".cmd", ".com"]
    extensions = [""]
    for ext in pathext.split(os.pathsep):
        normalized = ext.strip()
        if not normalized:
            continue
        if not normalized.startswith("."):
            normalized = f".{normalized}"
        extensions.append(normalized.lower())
    return extensions


def _executable_candidates_from_path(command_names: list[str], search_path: str | None) -> list[str]:
    if not search_path:
        return []
    candidates: list[str] = []
    extensions = _candidate_extensions()
    for directory in search_path.split(os.pathsep):
        directory = directory.strip()
        if not directory:
            continue
        try:
            base = Path(directory)
        except Exception:
            continue
        for name in command_names:
            for extension in extensions:
                candidate = base / (name + extension)
                try:
                    if candidate.is_file() and os.access(candidate, os.X_OK):
                        try:
                            resolved = candidate.resolve()
                        except OSError:
                            resolved = candidate
                        candidates.append(str(resolved))
                except OSError:
                    continue
    return candidates


def _filter_existing_executables(raw_paths: Iterable[str]) -> list[str]:
    filtered: list[str] = []
    for path in raw_paths:
        candidate = Path(path)
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                try:
                    filtered.append(str(candidate.resolve()))
                except OSError:
                    filtered.append(str(candidate))
        except OSError:
            continue
    return filtered


def _executable_candidates_from_system_tools(command_names: list[str]) -> list[str]:
    candidates: list[str] = []
    system = platform.system().lower()
    has_which = shutil.which("which") is not None
    for name in command_names:
        if system == "windows":
            where_command = shutil.which("where")
            if where_command:
                try:
                    result = subprocess.run(
                        [where_command, name],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                except (FileNotFoundError, subprocess.CalledProcessError):
                    pass
                else:
                    raw = [line.strip() for line in result.stdout.splitlines()]
                    candidates.extend(_filter_existing_executables(raw))
            continue

        # POSIX-like systems
        if has_which:
            try:
                result = subprocess.run(
                    ["which", "-a", name],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except (FileNotFoundError, subprocess.CalledProcessError):
                pass
            else:
                raw = [line.strip() for line in result.stdout.splitlines()]
                candidates.extend(_filter_existing_executables(raw))

        if system in {"linux", "freebsd"} and shutil.which("whereis"):
            try:
                result = subprocess.run(
                    ["whereis", "-b", name],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except (FileNotFoundError, subprocess.CalledProcessError):
                continue
            raw_paths: list[str] = []
            output = result.stdout.strip()
            if output:
                parts = output.split()
                raw_paths.extend(part.strip().rstrip(":") for part in parts[1:])
            candidates.extend(_filter_existing_executables(raw_paths))

    return candidates


def _deduplicate_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _resolve_cmake_executable() -> str | None:
    explicit = os.environ.get("CMAKE_EXECUTABLE")
    command_names = ["cmake", "cmake3"]
    candidate_paths: list[str] = []
    if explicit:
        resolved = shutil.which(explicit) or explicit
        candidate_paths.append(os.path.abspath(resolved))
    candidate_paths.extend(_executable_candidates_from_path(command_names, os.environ.get("PATH")))
    filtered_path = _path_without_pyenv_shims()
    if filtered_path:
        candidate_paths.extend(_executable_candidates_from_path(command_names, filtered_path))
    candidate_paths.extend(_executable_candidates_from_system_tools(command_names))

    candidate_paths = _deduplicate_preserve_order(candidate_paths)
    if candidate_paths:
        listing = "\n".join(f"  - {path}" for path in candidate_paths)
        sys.stderr.write(f"Found CMake candidates:\n{listing}\n")

    for path in candidate_paths:
        if _is_pyenv_python_shim(path):
            _log_skipping_pyenv_shim(path)
            continue
        try:
            result = subprocess.run(
                [path, "--version"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError:
            continue
        except subprocess.CalledProcessError as exc:
            _log_cmake_validation_failure(path, exc)
            continue
        sys.stderr.write(f"Validated CMake executable at {path}\n")
        version_line = (result.stdout or "").strip().splitlines()[0] if result.stdout else ""
        print(f"PyPcre build: using CMake executable at {path}{f' ({version_line})' if version_line else ''}")
        return path
    return None


_COMPILER_INITIALIZED = False
_COMPILER_INSTANCE: CCompiler | None = None
_COMPILER_FLAG_CACHE: dict[str, bool] = {}
_COMPILER_FLAG_COMBO_CACHE: dict[tuple[tuple[str, ...], str], bool] = {}
_TRUTHY_VALUES = {"1", "true", "yes", "on"}


def _is_truthy_env(name: str) -> bool:
    value = os.environ.get(name)
    if value is None:
        return False
    return value.strip().lower() in _TRUTHY_VALUES


def _is_windows_platform() -> bool:
    return sys.platform.startswith("win") or os.name == "nt"


def _is_solaris_platform() -> bool:
    platform_name = sys.platform.lower()
    return platform_name.startswith("sunos") or platform_name.startswith("solaris")


def _is_wsl_environment() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        release = platform.release()
    except Exception:
        return False
    return "microsoft" in release.lower()


def _clean_previous_build(destination: Path, build_dir: Path, build_roots: list[Path]) -> None:
    if not destination.exists():
        return

    env = os.environ.copy()
    cleaned = False

    if build_dir.exists():
        cmake_cache = build_dir / "CMakeCache.txt"
        cmake_executable = shutil.which("cmake")
        if cmake_cache.exists() and cmake_executable:
            cmake_command = ["cmake", "--build", str(build_dir), "--target", "clean"]
            if _is_windows_platform():
                cmake_command.extend(["--config", "Release"])
            try:
                subprocess.run(cmake_command, cwd=destination, env=env, check=True)
            except subprocess.CalledProcessError:
                pass
            else:
                cleaned = True

        makefile_exists = any((build_dir / name).exists() for name in ("Makefile", "makefile"))
        if makefile_exists and shutil.which("make"):
            for target in ("clean", "distclean"):
                try:
                    subprocess.run(["make", target], cwd=build_dir, env=env, check=True)
                except subprocess.CalledProcessError:
                    continue
                else:
                    cleaned = True
                    break

    if not cleaned:
        for candidate in (build_dir, destination / ".libs", destination / "src" / ".libs"):
            if candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)

    patterns = _get_library_search_patterns()

    for root in build_roots:
        if not root.exists():
            continue
        for pattern in patterns:
            for path in root.glob(pattern):
                try:
                    path.unlink()
                except IsADirectoryError:
                    shutil.rmtree(path, ignore_errors=True)
                except FileNotFoundError:
                    continue


def _find_vswhere():
    path = shutil.which("vswhere.exe")
    if path:
        return path

    candidates = [
        r"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe",
        r"%ProgramFiles%\Microsoft Visual Studio\Installer\vswhere.exe",
        r"%ProgramData%\Microsoft\VisualStudio\Installer\vswhere.exe",
    ]

    for p in candidates:
        full_path = os.path.expandvars(p)
        if os.path.isfile(full_path):
            return full_path

    return None


def _detect_vs_generator():
    vswhere = _find_vswhere()
    if not vswhere:
        raise RuntimeError(
            "unable to find vswhere.exe\n"
            "Please install Visual Studio Build Tools:\n"
            f"{VS_DOWNLOAD_URL}"
        )

    result = subprocess.run(
        [
            vswhere,
            "-latest",
            "-products", "*",
            "-requires", "Microsoft.Component.MSBuild",
            "-format", "json"
        ],
        capture_output=True,
        text=True,
        check=False
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"vswhere failed.\n"
            f"exit code: {result.returncode}\n"
            f"stdout: {result.stdout.strip()}\n"
            f"stderr: {result.stderr.strip()}\n"
        )

    try:
        data = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"unable to parse vswhere output. Output: {result.stdout}"
        ) from e

    if not data:
        raise RuntimeError(f"vswhere cannot find a valid VS installation: {result.stdout}")

    info = data[0]

    ver = info.get("installationVersion", "")
    major = ver.split(".")[0]

    year_map = {
        "15": "2017",
        "16": "2019",
        "17": "2022",
        "18": "2026",
    }
    year = year_map.get(str(major))

    if year:
        return f"Visual Studio {major} {year}"

    raise RuntimeError(
        f"Unknown Visual Studio version: installationVersion={ver}, major={major}, year={year}. vswhere result: {result.stdout}"
    )


def _prepare_pcre2_source() -> tuple[list[str], list[str], list[str]]:
    if (_is_windows_platform() and not _is_wsl_environment()) or _is_solaris_platform():
        os.environ["PYPCRE_BUILD_FROM_SOURCE"] = "1"

    if not _is_truthy_env("PYPCRE_BUILD_FROM_SOURCE"):
        return ([], [], [])

    destination = _get_pcre_ext_dir() / _get_repo_tag()
    sub_git_file = destination / ".git"  # on Windows , .git is a file containing "gitdir: <actual_git_dir>"
    repo_already_present = sub_git_file.exists()

    if destination.exists() and not repo_already_present and (
        not destination.is_dir() or any(destination.iterdir())
    ):
        raise RuntimeError(
            f"Existing directory {destination} is not a git checkout; remove or rename it before building"
        )

    if not repo_already_present:
        clone_command = [
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            _get_repo_tag(),
            "--recurse-submodules",
            "--shallow-submodules",
            _get_repo_url(),
            str(destination),
        ]
        try:
            subprocess.run(clone_command, check=True)
        except FileNotFoundError as exc:  # pragma: no cover - git missing on build host
            raise RuntimeError("git is required to fetch PCRE2 sources when PYPCRE_BUILD_FROM_SOURCE=1") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                "Failed to clone PCRE2 source from official repository; see the output above for details"
            ) from exc

    _verify_pcre2_checkout(destination)

    try:
        subprocess.run(
            ["git", "submodule", "update", "--init", "--recursive"],
            cwd=destination,
            check=True,
        )
    except FileNotFoundError as exc:  # pragma: no cover - git missing on build host
        raise RuntimeError("git with submodule support is required to fetch PCRE2 dependencies") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            "Failed to update PCRE2 git submodules; see the output above for details"
        ) from exc

    build_dir = destination / "build"
    build_roots = [
        destination,
        destination / ".libs",
        destination / "src",
        destination / "src" / ".libs",
        build_dir,
        build_dir / "lib",
        build_dir / "bin",
        build_dir / "Release",
        build_dir / "Debug",
        build_dir / "RelWithDebInfo",
        build_dir / "MinSizeRel",
    ]

    if repo_already_present:
        _clean_previous_build(destination, build_dir, build_roots)

    def _has_built_library() -> bool:
        patterns = [
            # POSIX/Mac
            "libpcre2-8.so",
            "libpcre2-8.so.*",
            "libpcre2-8.a",
            "libpcre2-8.dylib",
            # Windows (MSVC)
            "pcre2-8.lib",
            "pcre2-8-static.lib",
            "pcre2-8.dll",
        ]
        for root in build_roots:
            if not root.exists():
                continue
            for pattern in patterns:
                if any(root.glob(f"**/{pattern}")):
                    return True
        return False

    if not _has_built_library():
        env = os.environ.copy()
        build_succeeded = False

        cmake_executable = _resolve_cmake_executable()
        if cmake_executable:
            sys.stderr.write(f"Using CMake at {cmake_executable}\n")
            cmake_args = [
                cmake_executable,
                "-S", str(destination),
                "-B", str(build_dir),
                "-DPCRE2_SUPPORT_JIT=ON",
                "-DPCRE2_BUILD_PCRE2_8=ON",
                "-DPCRE2_BUILD_TESTS=OFF",
                "-DPCRE2_BUILD_PCRE2GREP=OFF",
                "-DPCRE2_BUILD_PCRE2TEST=OFF",
                "-DBUILD_SHARED_LIBS=OFF",  # build a static lib
                "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
            ]
            # On Windows, force MSVC and the /MD runtime. Never let CMake pick MinGW.
            if _is_windows_platform():
                vs_gen = os.environ.get("CMAKE_GENERATOR") or _detect_vs_generator()
                cmake_args += ["-G", vs_gen, "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL"]
                if vs_gen.startswith("Visual Studio") and not env.get("CMAKE_GENERATOR_PLATFORM"):
                    target = sysconfig.get_platform()
                    architecture = {"win32": "Win32", "win-amd64": "x64", "win-arm64": "ARM64"}.get(target)
                    if architecture is None:
                        raise RuntimeError(f"Unsupported Windows Python build target: {target}")
                    cmake_args += ["-A", architecture]
            else:
                generator = env.get("CMAKE_GENERATOR")
                if not generator and (ninja := shutil.which("ninja")):
                    generator = "Ninja"
                    env.setdefault("CMAKE_MAKE_PROGRAM", ninja)
                if generator:
                    cmake_args += ["-G", generator]
                cmake_args += ["-DCMAKE_BUILD_TYPE=Release"]
                if sys.platform == "darwin":
                    architectures = _extract_macos_architectures(shlex.split(env.get("ARCHFLAGS", "")))
                    if architectures:
                        cmake_args.append("-DCMAKE_OSX_ARCHITECTURES=" + ";".join(architectures))
                    deployment_target = (
                        env.get("MACOSX_DEPLOYMENT_TARGET")
                        or sysconfig.get_config_var("MACOSX_DEPLOYMENT_TARGET")
                    )
                    if deployment_target:
                        cmake_args.append(f"-DCMAKE_OSX_DEPLOYMENT_TARGET={deployment_target}")

            try:
                subprocess.run(cmake_args, cwd=destination, env=env, check=True)
                build_command = [
                    cmake_executable, "--build", str(build_dir),
                    "--config", "Release", "--parallel", "8",
                ]
                subprocess.run(build_command, cwd=destination, env=env, check=True)
            except (FileNotFoundError, subprocess.CalledProcessError) as exc:
                raise RuntimeError(
                    "Failed to build PCRE2 from source using CMake; see the output above for details"
                ) from exc
            else:
                build_succeeded = True
        else:
            autoconf_script = destination / "configure"
            autoconf_ready = autoconf_script.exists() and not _is_windows_platform()

            if autoconf_ready:
                build_dir.mkdir(parents=True, exist_ok=True)
                sys.stderr.write(f"Using AutoConf at {autoconf_script}\n")
                try:
                    configure_command = [
                        str(autoconf_script),
                        "--enable-jit",
                        "--enable-pcre2-8",
                        "--disable-tests",
                        "--disable-pcre2grep",
                        "--disable-pcre2test",
                        "--enable-static",
                        "--disable-shared",
                        "--with-pic",
                    ]
                    subprocess.run(configure_command, cwd=build_dir, env=env, check=True)
                    subprocess.run(["make", "-j4"], cwd=build_dir, env=env, check=True)
                except FileNotFoundError as exc:
                    raise RuntimeError(
                        "Building PCRE2 from source via Autoconf requires the GNU build toolchain (configure/make) to be available on PATH"
                    ) from exc
                except subprocess.CalledProcessError as exc:
                    raise RuntimeError(
                        "Failed to build PCRE2 from source using Autoconf; see the output above for details"
                    ) from exc
                else:
                    build_succeeded = True

        if not build_succeeded:
            raise RuntimeError(
                "PCRE2 build tooling was not found. Install CMake or Autoconf (configure/make) to build from source."
            )

    header_source = destination / "src" / "pcre2.h.generic"
    header_target = destination / "src" / "pcre2.h"
    if header_source.exists() and not header_target.exists():
        shutil.copy2(header_source, header_target)

    include_target = _get_pcre_ext_dir() / "pcre2.h"
    if header_target.exists():
        shutil.copy2(header_target, include_target)

    include_dirs: list[str] = []
    library_dirs: list[str] = []
    library_files: list[str] = []
    seen_includes: set[str] = set()
    seen_lib_dirs: set[str] = set()
    seen_lib_files: set[str] = set()

    def _add_include(path: Path) -> None:
        path = path.resolve()
        path_str = str(path)
        if path.is_dir() and path_str not in seen_includes:
            include_dirs.append(path_str)
            seen_includes.add(path_str)

    def _add_library_file(path: Path) -> None:
        path = path.resolve()
        if not path.is_file():
            return
        path_str = str(path)
        if path_str not in seen_lib_files:
            library_files.append(path_str)
            seen_lib_files.add(path_str)
        parent = str(path.parent.resolve())
        if parent not in seen_lib_dirs:
            library_dirs.append(parent)
            seen_lib_dirs.add(parent)

    include_dir = destination / "src"
    _add_include(include_dir)

    search_roots = [
        destination,
        destination / "src",
        destination / ".libs",
        destination / "src" / ".libs",
        build_dir,
        build_dir / "lib",
        build_dir / "bin",
        build_dir / "Release",
        build_dir / "Debug",
        build_dir / "RelWithDebInfo",
        build_dir / "MinSizeRel",
    ]
    for root in search_roots:
        if not root.exists():
            continue
        for pattern in _get_library_search_patterns():
            for path in root.glob(pattern):
                _add_library_file(path)

    # On Windows, never feed GCC/MinGW archives to MSVC.
    if _is_windows_platform():
        library_files = [p for p in library_files if p.lower().endswith(".lib")]

    if not library_files:
        raise RuntimeError(
            "PCRE2 build did not produce any libpcre2-8 artifacts; check the build output for errors"
        )

    return (include_dirs, library_dirs, library_files)


def _get_test_compiler() -> CCompiler | None:
    global _COMPILER_INITIALIZED, _COMPILER_INSTANCE
    if _COMPILER_INITIALIZED:
        return _COMPILER_INSTANCE
    _COMPILER_INITIALIZED = True
    try:
        compiler = new_compiler()
        customize_compiler(compiler)
    except Exception:
        _COMPILER_INSTANCE = None
    else:
        _COMPILER_INSTANCE = compiler
    return _COMPILER_INSTANCE


def _extract_macos_architectures(command: list[str] | tuple[str, ...] | None) -> list[str]:
    if not isinstance(command, (list, tuple)):
        return []
    arches: list[str] = []
    iterator = iter(command)
    for token in iterator:
        if token != "-arch":
            continue
        arch = next(iterator, "")
        if arch:
            arches.append(arch)
    return arches


def _macos_compiler_architectures(compiler: CCompiler | None) -> set[str]:
    arches: set[str] = set()
    if compiler is not None:
        for attr in ("compiler", "compiler_so", "compiler_cxx", "linker_so"):
            arches.update(_extract_macos_architectures(getattr(compiler, attr, None)))
    archflags = os.environ.get("ARCHFLAGS")
    if archflags:
        arches.update(_extract_macos_architectures(tuple(shlex.split(archflags))))
    for env_name in ("CFLAGS", "CPPFLAGS"):
        value = os.environ.get(env_name)
        if value:
            arches.update(_extract_macos_architectures(tuple(shlex.split(value))))
    return {arch for arch in arches if arch}


def _is_x86_architecture(arch: str) -> bool:
    normalized = arch.lower()
    return normalized in {"x86_64", "x86_64h", "i386", "i486", "i586", "i686", "amd64"}


def _should_disable_native_flags_for_macos(compiler: CCompiler | None) -> bool:
    if sys.platform != "darwin":
        return False
    arches = _macos_compiler_architectures(compiler)
    if not arches:
        machine = platform.machine()
        if machine:
            arches.add(machine)
    if not arches:
        return False
    if len(arches) > 1:
        return True
    arch = next(iter(arches))
    return not _is_x86_architecture(arch)


def _compiler_supports_flags(
        flags: Iterable[str], *, code: str | None = None
) -> bool:
    normalized = tuple(str(flag) for flag in flags if flag)
    source_code = code or "int main(void) { return 0; }\n"
    cache_key = (normalized, source_code)

    cached = _COMPILER_FLAG_COMBO_CACHE.get(cache_key)
    if cached is not None:
        return cached

    compiler = _get_test_compiler()
    if compiler is None:
        _COMPILER_FLAG_COMBO_CACHE[cache_key] = False
        return False

    with tempfile.TemporaryDirectory() as tmpdir:
        source_path = Path(tmpdir) / "flag_check.c"
        source_path.write_text(source_code, encoding="utf-8")
        try:
            compiler.compile(
                [str(source_path)],
                output_dir=tmpdir,
                extra_postargs=list(normalized),
            )
        except (CCompilerError, DistutilsExecError, OSError):
            _COMPILER_FLAG_COMBO_CACHE[cache_key] = False
        else:
            _COMPILER_FLAG_COMBO_CACHE[cache_key] = True

    return _COMPILER_FLAG_COMBO_CACHE[cache_key]


def _compiler_supports_flag(flag: str) -> bool:
    cached = _COMPILER_FLAG_CACHE.get(flag)
    if cached is not None:
        return cached

    result = _compiler_supports_flags([flag])
    _COMPILER_FLAG_CACHE[flag] = result
    return result


def _augment_compile_flags(flags: list[str]) -> None:
    if _is_truthy_env("PYPCRE_DISABLE_OPT_FLAGS"):
        return

    if _is_windows_platform():
        return

    disable_native = (
        _is_truthy_env("RELEASE_MODE") or
        _is_truthy_env("PYPCRE_DISABLE_NATIVE_FLAGS")
    )
    compiler = _get_test_compiler()
    if not disable_native and _should_disable_native_flags_for_macos(compiler):
        # Apple universal builds (arm64 + x86_64) and arm64-only builds reject x86 specific flags.
        disable_native = True
    candidate_flags: list[tuple[str, bool]] = [
        ("-O3", False),
        ("-march=native", True),
        ("-mtune=native", True),
        ("-fomit-frame-pointer", False),
        ("-funroll-loops", False),
        # ("-falign-loops=32", False),
    ]

    seen = set(flags)
    for flag, requires_native in candidate_flags:
        if requires_native and disable_native:
            continue
        if flag in seen:
            continue
        if not _compiler_supports_flag(flag):
            continue
        flags.append(flag)
        seen.add(flag)


def _homebrew_prefixes() -> list[Path]:
    if sys.platform != "darwin":
        return []

    prefixes: list[Path] = []
    for args in (["brew", "--prefix", "pcre2"], ["brew", "--prefix"]):
        output = _run_command(args)
        if not output:
            continue
        path = Path(output)
        if path.exists():
            prefixes.append(path)
    return prefixes


def _linux_multiarch_dirs() -> list[str]:
    arch = platform.machine()
    mapping = {
        "x86_64": ["x86_64-linux-gnu"],
        "amd64": ["x86_64-linux-gnu"],
        "aarch64": ["aarch64-linux-gnu"],
        "arm64": ["aarch64-linux-gnu"],
        "ppc64le": ["powerpc64le-linux-gnu"],
        "s390x": ["s390x-linux-gnu"],
    }
    return mapping.get(arch, [])


def _host_pointer_width() -> int:
    return struct.calcsize("P") * 8


_MACHO_MAGIC_32 = {0xFEEDFACE, 0xCEFAEDFE}
_MACHO_MAGIC_64 = {0xFEEDFACF, 0xCFFAEDFE}
_MACHO_FAT_MAGIC = {0xCAFEBABE, 0xBEBAFECA}
_MACHO_FAT_MAGIC_64 = {0xCAFEBABF, 0xBFBAFECA}
_MACHO_ABI64_FLAG = 0x01000000
_MACHO_MAGIC_BYTES = {struct.pack(">I", value) for value in (_MACHO_MAGIC_32 | _MACHO_MAGIC_64 | _MACHO_FAT_MAGIC | _MACHO_FAT_MAGIC_64)}


def _elf_class_bits(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(5)
    except OSError:
        return None
    if len(header) < 5 or header[:4] != b"\x7fELF":
        return None
    if header[4] == 1:
        return 32
    if header[4] == 2:
        return 64
    return None


def _macho_class_bits(path: Path, host_bits: int) -> int | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(8)
            if len(header) < 4:
                return None
            magic = struct.unpack(">I", header[:4])[0]
            if magic in _MACHO_MAGIC_32:
                return 32
            if magic in _MACHO_MAGIC_64:
                return 64
            if magic not in _MACHO_FAT_MAGIC and magic not in _MACHO_FAT_MAGIC_64:
                return None
            big_endian = magic in (0xCAFEBABE, 0xCAFEBABF)
            is_fat64 = magic in _MACHO_FAT_MAGIC_64
            endian = ">" if big_endian else "<"
            nfat_arch = struct.unpack(f"{endian}I", header[4:8])[0]
            arch_entry_size = 24 if is_fat64 else 20
            arch_data = handle.read(nfat_arch * arch_entry_size)
            if len(arch_data) < nfat_arch * arch_entry_size:
                return None
            for index in range(nfat_arch):
                offset = index * arch_entry_size
                cputype = struct.unpack(f"{endian}I", arch_data[offset: offset + 4])[0]
                bits = 64 if (cputype & _MACHO_ABI64_FLAG) else 32
                if bits == host_bits:
                    return host_bits
            if nfat_arch > 0:
                first_type = struct.unpack(f"{endian}I", arch_data[0:4])[0]
                return 64 if (first_type & _MACHO_ABI64_FLAG) else 32
            return None
    except OSError:
        return None


def _pe_class_bits(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            mz_header = handle.read(64)
            if len(mz_header) < 64 or not mz_header.startswith(b"MZ"):
                return None
            e_lfanew = struct.unpack("<I", mz_header[0x3C:0x40])[0]
            handle.seek(e_lfanew)
            signature = handle.read(4)
            if signature != b"PE\x00\x00":
                return None
            file_header = handle.read(20)
            if len(file_header) < 20:
                return None
            optional_magic = handle.read(2)
            if len(optional_magic) < 2:
                return None
            magic_value = struct.unpack("<H", optional_magic)[0]
            if magic_value == 0x20B:
                return 64
            if magic_value == 0x10B:
                return 32
            return None
    except OSError:
        return None


def _binary_matches_host(path: Path) -> bool:
    host_bits = _host_pointer_width()
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        return True
    if sys.platform == "darwin" and (magic in _MACHO_MAGIC_BYTES or magic == b"!<ar"):
        slices = _run_command(["lipo", "-archs", str(path)])
        if slices:
            requested = set(_extract_macos_architectures(shlex.split(os.environ.get("ARCHFLAGS", ""))))
            if not requested:
                machine = platform.machine()
                requested = {"arm64" if machine == "aarch64" else machine}
            if not requested.issubset(slices.split()):
                print(f"Skipping lib (requires {', '.join(sorted(requested))}; found {slices}): {path}")
                return False
    if magic.startswith(b"\x7fELF"):
        bits = _elf_class_bits(path)
    elif magic in _MACHO_MAGIC_BYTES:
        bits = _macho_class_bits(path, host_bits)
    elif magic.startswith(b"MZ"):
        bits = _pe_class_bits(path)
    else:
        bits = None
    if bits is None:
        return True
    if bits != host_bits:
        print(f"Skipping lib (binary class mismatch): {path}")
        return False
    return True


def _host_multiarch_names() -> set[str]:
    return set(_linux_multiarch_dirs())


def _path_matches_host_multiarch(path: str, host_multiarch: set[str]) -> bool:
    _ = host_multiarch  # retained for signature compatibility
    path_obj = Path(path)
    if path_obj.is_file():
        return _binary_matches_host(path_obj)
    if path_obj.is_dir():
        try:
            candidate = _locate_library_file(path_obj)
        except RuntimeError:
            return True
        if candidate is not None:
            return _binary_matches_host(candidate)
    return True


def _filter_incompatible_multiarch(paths: Iterable[str]) -> list[str]:
    host_multiarch = _host_multiarch_names()
    filtered: list[str] = []
    for path in _deduplicate_preserve_order(list(paths)):
        if _path_matches_host_multiarch(path, host_multiarch):
            filtered.append(path)
    return filtered


def _platform_prefixes() -> list[Path]:
    prefixes: list[Path] = []

    env_root = os.environ.get("PYPCRE_ROOT")
    if env_root:
        for value in env_root.split(os.pathsep):
            path = Path(value)
            if path.exists():
                prefixes.append(path)

    if sys.platform.startswith("linux"):
        prefixes.extend(Path(p) for p in ("/usr/local", "/usr"))
    elif sys.platform == "darwin":
        prefixes.extend(_homebrew_prefixes())
        prefixes.extend(Path(p) for p in ("/opt/homebrew", "/usr/local", "/usr"))
    elif sys.platform.startswith("freebsd"):
        prefixes.extend(Path(p) for p in ("/usr/local", "/usr"))
    elif _is_solaris_platform():
        prefixes.extend(Path(p) for p in ("/usr", "/usr/local", "/opt/local"))
    else:
        prefixes.extend(Path(p) for p in ("/usr/local", "/usr"))

    seen: set[Path] = set()
    ordered: list[Path] = []
    for prefix in prefixes:
        if prefix not in seen:
            ordered.append(prefix)
            seen.add(prefix)
    return ordered


def _platform_library_subdirs() -> list[str]:
    subdirs = ["lib", "lib64", "lib32", "lib/pcre2"]

    if sys.platform.startswith("linux"):
        host_multiarch = _host_multiarch_names()
        for multiarch in host_multiarch:
            subdirs.append(f"lib/{multiarch}")
        default_multiarch_subdirs = [
            "lib/x86_64-linux-gnu",
            "lib/aarch64-linux-gnu",
            "lib/powerpc64le-linux-gnu",
            "lib/s390x-linux-gnu",
        ]
        if host_multiarch:
            default_multiarch_subdirs = [
                entry for entry in default_multiarch_subdirs
                if entry.split("/", 1)[1] in host_multiarch
            ]
        subdirs.extend(default_multiarch_subdirs)
    elif _is_solaris_platform():
        subdirs.extend(["lib/64", "lib/amd64"])

    seen: set[str] = set()
    ordered: list[str] = []
    for subdir in subdirs:
        if subdir not in seen:
            ordered.append(subdir)
            seen.add(subdir)
    return ordered


def _extend_unique(target: list[str], value: str) -> None:
    if value and value not in target:
        target.append(value)


def _extend_with_existing(
        target: list[str],
        candidates: list[Path],
        predicate: Callable[[Path], bool] | None = None,
) -> None:
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        if predicate is not None and not predicate(candidate):
            continue
        _extend_unique(target, str(candidate))


def _extend_env_paths(target: list[str], env_var: str) -> None:
    value = os.environ.get(env_var)
    if not value:
        return
    for raw_path in value.split(os.pathsep):
        candidate = raw_path.strip()
        if candidate:
            _extend_unique(target, candidate)


def _python_include_candidates() -> list[Path]:
    candidates: list[Path] = []
    config_paths = sysconfig.get_paths()
    for key in ("include", "platinclude"):
        value = config_paths.get(key)
        if not value:
            continue
        candidate = Path(value)
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _python_headers_available() -> bool:
    for directory in _python_include_candidates():
        if (directory / "Python.h").exists() and (directory / "pyconfig.h").exists():
            return True
    return False


def _safe_extract(tar: tarfile.TarFile, destination: Path, members: Iterable[tarfile.TarInfo]) -> None:
    """Extract only plain files and directories that stay inside ``destination``.

    Symlinks, hardlinks and device/FIFO members are rejected outright: their
    ``linkname`` is not covered by the path check, and Python < 3.14 applies no
    extraction filter by default.
    """

    destination = destination.resolve()
    safe_members: list[tarfile.TarInfo] = []
    for member in members:
        if not (member.isreg() or member.isdir()):
            raise RuntimeError(
                f"unsafe archive member {member.name!r} (links and special files are not allowed) "
                "while extracting python headers"
            )
        member_path = Path(member.name)
        if member_path.is_absolute() or ".." in member_path.parts:
            raise RuntimeError("unsafe path detected while extracting python headers")
        target_path = (destination / member.name).resolve()
        if os.path.commonpath([str(destination), str(target_path)]) != str(destination):
            raise RuntimeError("unsafe path detected while extracting python headers")
        safe_members.append(member)
    if hasattr(tarfile, "data_filter"):
        tar.extractall(path=destination, members=safe_members, filter="data")
    else:  # pragma: no cover - Python without PEP 706 extraction filters
        tar.extractall(path=destination, members=safe_members)


def _render_config_define(name: str, value: object) -> str | None:
    if isinstance(value, int):
        return f"#define {name} {value}" if value else f"/* #undef {name} */"
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped == "0":
            return f"/* #undef {name} */"
        if stripped == "1" or stripped.isdigit():
            return f"#define {name} {stripped}"
    return None


def _ensure_generated_pyconfig(include_dir: Path) -> None:
    target = include_dir / "pyconfig.h"
    if target.exists():
        return
    config = sysconfig.get_config_vars()
    lines: list[str] = [
        "/* Auto-generated pyconfig.h for PyPcre fallback */",
        "#ifndef Py_PYCONFIG_H",
        "#define Py_PYCONFIG_H",
        "",
        "#include <stddef.h>",
        "#include <stdint.h>",
        "#include <limits.h>",
        "#include <sys/types.h>",
        "",
    ]
    sizeof_size_t = config.get("SIZEOF_SIZE_T")
    if isinstance(sizeof_size_t, int):
        lines.append("#ifndef SSIZE_MAX")
        if sizeof_size_t == 8:
            lines.append("#  define SSIZE_MAX 0x7FFFFFFFFFFFFFFFLL")
        elif sizeof_size_t == 4:
            lines.append("#  define SSIZE_MAX 0x7FFFFFFFL")
        else:
            lines.append("#  define SSIZE_MAX ((size_t)~0 >> 1)")
        lines.append("#endif")
        lines.append("")
    for name in sorted(config):
        if not name or not name[0].isupper():
            continue
        directive = _render_config_define(name, config[name])
        if directive:
            lines.append(directive)
    lines.append("")
    lines.append("#endif /* Py_PYCONFIG_H */")
    target.write_text("\n".join(lines))


def _download_python_include() -> Path:
    version = sysconfig.get_config_var("py_version")
    if not version:
        version = ".".join(str(part) for part in sys.version_info[:3])
    archive_stem = f"Python-{version}"
    target_root = _get_pcre_ext_dir() / "python_headers"
    include_dir = target_root / archive_stem / "Include"
    if (include_dir / "Python.h").exists() and (include_dir / "pyconfig.h").exists():
        print(f"PyPcre: using cached CPython headers at {include_dir}")
        return include_dir
    if include_dir.exists():
        if (include_dir / "Python.h").exists():
            print(f"PyPcre: using cached CPython headers at {include_dir}")
            _ensure_generated_pyconfig(include_dir)
            return include_dir
    target_root.mkdir(parents=True, exist_ok=True)
    print(f"PyPcre: downloading CPython headers for Python {version} -> {include_dir}")
    urls = [
        f"https://www.python.org/ftp/python/{version}/{archive_stem}.tar.xz",
        f"https://www.python.org/ftp/python/{version}/{archive_stem}.tgz",
        f"https://www.python.org/ftp/python/{version}/{archive_stem}.tar.gz",
    ]
    archive_path: Path | None = None
    archive_mode = "r:gz"
    last_error: Exception | None = None
    # python.org does not publish SHA-256 digests for most source tarballs, so
    # integrity rests on HTTPS to python.org. Builders who need a pin can set
    # PYPCRE_PYTHON_HEADERS_SHA256 to the expected digest of the archive.
    expected_digest = os.environ.get("PYPCRE_PYTHON_HEADERS_SHA256", "").strip().lower() or None
    for url in urls:
        try:
            digest = hashlib.sha256()
            with urllib.request.urlopen(url) as response, tempfile.NamedTemporaryFile(delete=False) as tmp:
                archive_path = Path(tmp.name)
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    digest.update(chunk)
                    tmp.write(chunk)
            actual_digest = digest.hexdigest()
            print(f"PyPcre: downloaded {url} (sha256 {actual_digest})")
            if expected_digest is not None and actual_digest != expected_digest:
                archive_path.unlink(missing_ok=True)
                archive_path = None
                raise RuntimeError(
                    f"CPython header archive {url} has sha256 {actual_digest}, "
                    f"expected {expected_digest} (PYPCRE_PYTHON_HEADERS_SHA256)"
                )
            archive_mode = "r:xz" if url.endswith(".xz") else "r:gz"
            with tarfile.open(archive_path, archive_mode) as archive:
                members = [
                    member for member in archive.getmembers()
                    if member.name.startswith(f"{archive_stem}/Include/")
                ]
                if not members:
                    raise RuntimeError("Python source archive missing Include/ directory")
                _safe_extract(archive, target_root, members)
            break
        except (urllib.error.URLError, OSError, tarfile.TarError) as exc:
            last_error = exc
            if archive_path is not None:
                archive_path.unlink(missing_ok=True)
            archive_path = None
    if archive_path is None:
        raise RuntimeError(
            "Unable to download CPython headers automatically; install python development headers.",
        ) from last_error
    archive_path.unlink(missing_ok=True)
    _ensure_generated_pyconfig(include_dir)
    if not (include_dir / "Python.h").exists():
        raise RuntimeError("Failed to prepare CPython headers from downloaded archive")
    return include_dir


def _ensure_python_headers(include_dirs: list[str]) -> None:
    if _python_headers_available():
        return
    fallback_include = _download_python_include()
    include_path = str(fallback_include)
    if include_path not in include_dirs:
        include_dirs.insert(0, include_path)


def _header_exists(directory: Path) -> bool:
    return (directory / "pcre2.h").exists()


def _library_exists(directory: Path) -> bool:
    return _locate_library_file(directory) is not None


def _locate_library_file(directory: Path) -> Path | None:
    if not directory.exists():
        return None
    basename = _get_library_basename()
    for extension in _get_lib_extensions():
        candidate = directory / f"{basename}{extension}"
        if candidate.exists():
            return candidate
    for candidate in directory.glob(f"{basename}.so.*"):
        if candidate.exists():
            return candidate
    fallback = directory / f"{basename}.dll"
    if fallback.exists():
        return fallback
    return None


def _find_library_with_pkg_config() -> list[str]:
    library_files: list[str] = []
    libfile = _run_pkg_config_var("--variable=libfile")
    if libfile:
        path = Path(libfile)
        if path.exists():
            library_files.append(str(path))
    if not library_files:
        libdir = _run_pkg_config_var("--variable=libdir")
        if libdir:
            candidate = _locate_library_file(Path(libdir))
            if candidate is not None:
                library_files.append(str(candidate))
    return library_files


def _find_library_with_ldconfig() -> list[str]:
    if not sys.platform.startswith("linux"):
        return []
    output = _run_command(["ldconfig", "-p"])
    if not output:
        return []
    host_multiarch = _host_multiarch_names()
    library_files: list[str] = []
    for line in output.splitlines():
        if "libpcre2-8.so" not in line:
            continue
        parts = line.strip().split(" => ")
        if len(parts) != 2:
            continue
        path = Path(parts[1].strip())
        if not _path_matches_host_multiarch(str(path), host_multiarch):
            continue
        if path.exists():
            library_files.append(str(path))
    return library_files


def _find_library_with_brew() -> list[str]:
    if sys.platform != "darwin":
        return []
    library_files: list[str] = []
    for prefix in _homebrew_prefixes():
        candidate = _locate_library_file(prefix / "lib")
        if candidate is not None:
            library_files.append(str(candidate))
    return library_files


def _discover_include_dirs() -> list[str]:
    prefixes = _platform_prefixes()
    candidates: list[Path] = []
    for prefix in prefixes:
        candidates.extend(
            [
                prefix / "include",
                prefix / "include/pcre2",
            ]
        )
    include_dirs: list[str] = []
    _extend_with_existing(include_dirs, candidates, _header_exists)
    return include_dirs


def _discover_library_dirs() -> list[str]:
    prefixes = _platform_prefixes()
    candidates: list[Path] = []
    subdirs = _platform_library_subdirs()
    host_multiarch = _host_multiarch_names()
    for prefix in prefixes:
        for subdir in subdirs:
            candidate = prefix / subdir
            if not _path_matches_host_multiarch(str(candidate), host_multiarch):
                continue
            candidates.append(candidate)
    library_dirs: list[str] = []
    _extend_with_existing(library_dirs, candidates, _library_exists)
    return library_dirs


def _has_header(include_dirs: list[str]) -> bool:
    for directory in include_dirs:
        if _header_exists(Path(directory)):
            return True
    return False


def _has_library(library_dirs: list[str]) -> bool:
    for directory in library_dirs:
        if _library_exists(Path(directory)):
            return True
    return False


# Public helper aliases imported by setup.py
prepare_pcre2_source = _prepare_pcre2_source
extend_unique = _extend_unique
extend_env_paths = _extend_env_paths
run_pkg_config = _run_pkg_config
find_library_with_pkg_config = _find_library_with_pkg_config
find_library_with_ldconfig = _find_library_with_ldconfig
find_library_with_brew = _find_library_with_brew
discover_library_dirs = _discover_library_dirs
discover_include_dirs = _discover_include_dirs
locate_library_file = _locate_library_file
header_exists = _header_exists
library_exists = _library_exists
augment_compile_flags = _augment_compile_flags
compiler_supports_flag = _compiler_supports_flag
compiler_supports_flags = _compiler_supports_flags
has_header = _has_header
has_library = _has_library
ensure_python_headers = _ensure_python_headers
is_truthy_env = _is_truthy_env
is_windows_platform = _is_windows_platform
is_wsl_environment = _is_wsl_environment
is_solaris_platform = _is_solaris_platform
filter_incompatible_multiarch = _filter_incompatible_multiarch

__all__ = [
    "configure_environment",
    "prepare_pcre2_source",
    "extend_unique",
    "extend_env_paths",
    "run_pkg_config",
    "find_library_with_pkg_config",
    "find_library_with_ldconfig",
    "find_library_with_brew",
    "discover_library_dirs",
    "discover_include_dirs",
    "locate_library_file",
    "header_exists",
    "library_exists",
    "augment_compile_flags",
    "compiler_supports_flag",
    "compiler_supports_flags",
    "has_header",
    "has_library",
    "ensure_python_headers",
    "is_truthy_env",
    "is_windows_platform",
    "is_wsl_environment",
    "is_solaris_platform",
    "filter_incompatible_multiarch",
]
