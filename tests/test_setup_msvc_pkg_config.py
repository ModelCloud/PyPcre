import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import setup_utils


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def setup_module():
    stubs = {
        "configure_environment": lambda **kwargs: None,
        "prepare_pcre2_source": lambda: ([], [], []),
        "discover_include_dirs": lambda: [],
        "discover_library_dirs": lambda: [],
        "find_library_with_pkg_config": lambda: [],
        "find_library_with_ldconfig": lambda: [],
        "find_library_with_brew": lambda: [],
        "locate_library_file": lambda directory: None,
        "has_header": lambda include_dirs: True,
        "has_library": lambda library_dirs: True,
        "ensure_python_headers": lambda include_dirs: None,
        "compiler_supports_flag": lambda flag, code=None: True,
        "compiler_supports_flags": lambda flags, code=None: True,
        "augment_compile_flags": lambda flags: None,
        "is_solaris_platform": lambda: False,
    }
    module_name = "pypcre_setup_under_test"
    spec = importlib.util.spec_from_file_location(module_name, ROOT / "setup.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    with mock.patch.multiple(setup_utils, **stubs), mock.patch("setuptools.setup"):
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

    yield module
    sys.modules.pop(module_name, None)


def test_is_wsl_environment_is_exported():
    assert setup_utils.is_wsl_environment is setup_utils._is_wsl_environment
    assert "is_wsl_environment" in setup_utils.__all__


def test_native_windows_skips_all_pkg_config_lookups(monkeypatch, setup_module):
    run_pkg_config = mock.Mock(return_value=[])
    find_with_pkg_config = mock.Mock(return_value=["C:/mingw64/lib/libpcre2-8.dll.a"])
    monkeypatch.setattr(setup_module, "is_windows_platform", lambda: True)
    monkeypatch.setattr(setup_module, "is_wsl_environment", lambda: False)
    monkeypatch.setattr(setup_module, "run_pkg_config", run_pkg_config)
    monkeypatch.setattr(setup_module, "find_library_with_pkg_config", find_with_pkg_config)
    monkeypatch.setattr(setup_module, "compiler_supports_flags", lambda flags, code=None: True)
    monkeypatch.setattr(setup_module, "compiler_supports_flag", lambda flag, code=None: True)

    config = setup_module.collect_build_config()

    run_pkg_config.assert_not_called()
    find_with_pkg_config.assert_not_called()
    assert "pcre2-8" in config["libraries"]
    assert not any("mingw" in value.lower() for value in config["include_dirs"])
    assert not any("mingw" in value.lower() for value in config["library_dirs"])
    assert not any("mingw" in value.lower() for value in config["extra_link_args"])


def test_wsl_windows_uses_pkg_config(monkeypatch, setup_module):
    def fake_pkg_config(argument):
        if argument == "--cflags":
            return ["-I/mingw64/include", "-DPCRE2_CODE_UNIT_WIDTH=8"]
        return ["-L/mingw64/lib", "-lpcre2-8"]

    run_pkg_config = mock.Mock(side_effect=fake_pkg_config)
    find_with_pkg_config = mock.Mock(return_value=[])
    monkeypatch.setattr(setup_module, "is_windows_platform", lambda: True)
    monkeypatch.setattr(setup_module, "is_wsl_environment", lambda: True)
    monkeypatch.setattr(setup_module, "run_pkg_config", run_pkg_config)
    monkeypatch.setattr(
        setup_module,
        "find_library_with_pkg_config",
        find_with_pkg_config,
    )
    monkeypatch.setattr(setup_module, "compiler_supports_flags", lambda flags, code=None: True)
    monkeypatch.setattr(setup_module, "compiler_supports_flag", lambda flag, code=None: True)

    config = setup_module.collect_build_config()

    assert run_pkg_config.call_args_list == [
        mock.call("--cflags"),
        mock.call("--libs"),
    ]
    find_with_pkg_config.assert_called_once_with()
    assert "/mingw64/include" in config["include_dirs"]
    assert ("PCRE2_CODE_UNIT_WIDTH", "8") in config["define_macros"]
    assert "/mingw64/lib" in config["library_dirs"]
    assert "pcre2-8" in config["libraries"]


def test_build_rejects_unsupported_python_before_running_the_compiler(setup_module, monkeypatch):
    from setuptools import Distribution

    runtime = SimpleNamespace(implementation=SimpleNamespace(name="pypy"))
    monkeypatch.setattr(setup_module, "sys", runtime)
    command = setup_module.PyPcreBuildExt(Distribution())

    with mock.patch.object(setup_module.build_ext, "run") as build:
        with pytest.raises(RuntimeError, match="requires CPython"):
            command.run()
        build.assert_not_called()


def test_extension_uses_distribution_version(setup_module, tmp_path):
    from setuptools import Distribution

    command = setup_module.PyPcreBuildExt(Distribution({"version": "1.2.3rc4"}))
    command.compiler = mock.Mock()
    command.build_temp = str(tmp_path / "build")
    command.extensions = [mock.Mock(depends=["pyproject.toml"])]
    with mock.patch.object(setup_module.build_ext, "build_extensions") as build:
        command.build_extensions()

    command.compiler.define_macro.assert_called_once_with("PYPCRE_VERSION", '"1.2.3rc4"')
    build.assert_called_once_with()
    assert "pyproject.toml" in command.extensions[0].depends



def test_native_windows_retains_explicit_linker_options(monkeypatch, setup_module):
    monkeypatch.setattr(setup_module, "is_windows_platform", lambda: True)
    monkeypatch.setattr(setup_module, "is_wsl_environment", lambda: False)
    monkeypatch.setattr(setup_module.os, "name", "nt")
    monkeypatch.setenv("PYPCRE_LDFLAGS", "/DEBUG /INCREMENTAL:NO")
    config = setup_module.collect_build_config()
    assert config["extra_link_args"] == ["/DEBUG", "/INCREMENTAL:NO"]


@pytest.mark.parametrize(
    "target, expected", [("win32", "Win32"), ("win-amd64", "x64"), ("win-arm64", "ARM64")]
)
def test_explicit_visual_studio_generator_matches_python_target(
    monkeypatch, tmp_path, target, expected
):
    destination = tmp_path / "pcre2-test"
    (destination / ".git").mkdir(parents=True)
    monkeypatch.setattr(setup_utils, "_PCRE_EXT_DIR", tmp_path)
    monkeypatch.setattr(setup_utils, "_PCRE2_TAG", "pcre2-test")
    monkeypatch.setattr(setup_utils, "_verify_pcre2_checkout", mock.Mock())
    monkeypatch.setattr(setup_utils, "_clean_previous_build", mock.Mock())
    monkeypatch.setattr(setup_utils, "_resolve_cmake_executable", lambda: "cmake")
    monkeypatch.setattr(setup_utils, "_is_windows_platform", lambda: True)
    monkeypatch.setattr(setup_utils, "_is_wsl_environment", lambda: False)
    monkeypatch.setattr(setup_utils.sysconfig, "get_platform", lambda: target)
    detector = mock.Mock(side_effect=AssertionError("explicit generator should win"))
    monkeypatch.setattr(setup_utils, "_detect_vs_generator", detector)
    monkeypatch.setenv("CMAKE_GENERATOR", "Visual Studio 18 2026")
    monkeypatch.delenv("CMAKE_GENERATOR_PLATFORM", raising=False)
    monkeypatch.setattr(setup_utils, "_LIBRARY_SEARCH_PATTERNS", ("*.lib",))

    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["cmake", "--build"]:
            (destination / "pcre2-8.lib").touch()

    monkeypatch.setattr(setup_utils.subprocess, "run", run)

    setup_utils.prepare_pcre2_source()
    configure = calls[1]
    assert configure[configure.index("-G") + 1] == "Visual Studio 18 2026"
    assert configure[configure.index("-A") + 1] == expected
    detector.assert_not_called()



def test_build_configuration_is_an_incremental_dependency(monkeypatch, setup_module, tmp_path):
    from setuptools import Distribution

    archive = tmp_path / "libpcre2-8.a"
    archive.touch()
    config = {"extra_compile_args": [], "extra_link_args": [str(archive)]}
    monkeypatch.setattr(setup_module, "collect_build_config", lambda: config)
    command = setup_module.PyPcreBuildExt(Distribution({"version": "1.0"}))
    command.build_temp = str(tmp_path / "build")
    command.compiler = mock.Mock()
    extension = mock.Mock(depends=[])
    command.extensions = [extension]

    stamp = Path(command.build_temp) / "pypcre-build-config.json"
    with mock.patch.object(setup_module.build_ext, "build_extensions"):
        command.build_extensions()
        original = stamp.read_text()
        original_time = stamp.stat().st_mtime_ns
        command.build_extensions()
        assert stamp.stat().st_mtime_ns == original_time

        config["extra_compile_args"].append("-DPYPCRE_TEST_CHANGE=1")
        command.build_extensions()
        assert stamp.read_text() != original

    assert extension.depends == [str(stamp), str(archive)]


def test_source_build_rejects_unusable_archive(monkeypatch, setup_module):
    archive = "/tmp/libpcre2-8.a"
    monkeypatch.setattr(setup_module, "prepare_pcre2_source", lambda: ([], [], [archive]))
    monkeypatch.setattr(setup_module, "filter_incompatible_multiarch", lambda paths: [])
    with pytest.raises(RuntimeError, match="Built PCRE2 library does not match"):
        setup_module.collect_build_config()


@pytest.mark.parametrize("target", [None, "12.3"])
def test_posix_cmake_uses_requested_generator_and_macos_target(monkeypatch, tmp_path, target):
    destination = tmp_path / "pcre2-test"
    (destination / ".git").mkdir(parents=True)
    monkeypatch.setattr(setup_utils, "_PCRE_EXT_DIR", tmp_path)
    monkeypatch.setattr(setup_utils, "_PCRE2_TAG", "pcre2-test")
    monkeypatch.setattr(setup_utils, "_verify_pcre2_checkout", mock.Mock())
    monkeypatch.setattr(setup_utils, "_clean_previous_build", mock.Mock())
    monkeypatch.setattr(setup_utils, "_resolve_cmake_executable", lambda: "cmake")
    monkeypatch.setattr(setup_utils, "_is_windows_platform", lambda: False)
    monkeypatch.setattr(setup_utils, "_is_solaris_platform", lambda: False)
    monkeypatch.setattr(setup_utils.sys, "platform", "darwin")
    monkeypatch.setattr(setup_utils.sysconfig, "get_config_var", lambda name: "11.0")
    monkeypatch.setattr(setup_utils.shutil, "which", lambda name: "/tools/ninja")
    monkeypatch.setattr(setup_utils, "_LIBRARY_SEARCH_PATTERNS", ("*.a",))
    monkeypatch.setenv("PYPCRE_BUILD_FROM_SOURCE", "1")
    monkeypatch.setenv("CMAKE_GENERATOR", "Unix Makefiles")
    monkeypatch.setenv("ARCHFLAGS", "-arch arm64 -arch x86_64")
    if target is None:
        monkeypatch.delenv("MACOSX_DEPLOYMENT_TARGET", raising=False)
    else:
        monkeypatch.setenv("MACOSX_DEPLOYMENT_TARGET", target)

    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["cmake", "--build"]:
            (destination / "libpcre2-8.a").touch()

    monkeypatch.setattr(setup_utils.subprocess, "run", run)
    setup_utils.prepare_pcre2_source()

    configure = calls[1]
    assert configure[configure.index("-G") + 1] == "Unix Makefiles"
    assert "-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64" in configure
    assert f"-DCMAKE_OSX_DEPLOYMENT_TARGET={target or '11.0'}" in configure


def test_relative_cmake_is_resolved_before_switching_directories(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CMAKE_EXECUTABLE", "./cmake-wrapper")
    run = mock.Mock(return_value=mock.Mock(stdout="cmake version 4.0"))
    monkeypatch.setattr(setup_utils.subprocess, "run", run)
    monkeypatch.setattr(setup_utils, "_executable_candidates_from_system_tools", lambda names: [])
    expected = str(Path.cwd() / "cmake-wrapper")
    assert setup_utils._resolve_cmake_executable() == expected
    assert run.call_args.args[0] == [expected, "--version"]



def test_macos_config_uses_requested_deployment_target(monkeypatch, setup_module):
    monkeypatch.setattr(setup_module.sys, "platform", "darwin")
    monkeypatch.setattr(setup_module, "run_pkg_config", lambda argument: [])
    monkeypatch.setenv("MACOSX_DEPLOYMENT_TARGET", "13.3")

    config = setup_module.collect_build_config()

    assert config["extra_compile_args"][-1] == "-mmacosx-version-min=13.3"
    assert config["extra_link_args"][-1] == "-mmacosx-version-min=13.3"


def test_source_archive_honors_fixed_build_epoch(setup_module, tmp_path, monkeypatch):
    import gzip
    import os
    import tarfile
    from setuptools import Distribution

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1760000000")
    command = setup_module.PyPcreSdist(Distribution())
    package = "pypcre-1.0"
    manifests = []
    for index in (1, 2):
        directory = tmp_path / str(index)
        tree = directory / package
        tree.mkdir(parents=True)
        document = tree / "README.md"
        document.write_bytes(b"source package\n")
        document.chmod(0o600 if index == 1 else 0o644)
        os.utime(document, (index, index))
        path = command.make_archive(directory / "artifact", "gztar", directory, package)
        with gzip.open(path, "rb") as archive:
            assert archive.read(1)
            assert archive.mtime == 1760000000
        with tarfile.open(path, "r:gz") as archive:
            member = archive.getmember(f"{package}/README.md")
            assert member.mtime == 1760000000
            assert member.mode == 0o644
            assert archive.extractfile(member).read() == b"source package\n"
        manifests.append(Path(path).read_bytes())
    assert manifests[0] == manifests[1]


def test_extension_declares_native_header_dependencies(setup_module):
    dependencies = set(setup_module.EXTENSION.depends)
    assert "pcre/include/pypcre_abi.h" in dependencies
    assert {
        path.relative_to(ROOT).as_posix() for path in (ROOT / "pcre_ext").glob("*.h")
    } <= dependencies


def test_editable_wheel_tag_does_not_require_a_staged_binary(setup_module, monkeypatch, tmp_path):
    from setuptools import Distribution

    wheel = setup_module.PyPcreWheel(Distribution())
    wheel.bdist_dir = str(tmp_path / "empty-wheel")
    tag = ("cp314", "cp314", "macosx_11_0_arm64")
    monkeypatch.setattr(setup_module, "sys", SimpleNamespace(platform="darwin"))
    with mock.patch.object(setup_module.bdist_wheel, "get_tag", return_value=tag):
        assert wheel.get_tag() == tag
        wheel._packing_binary = True
        with pytest.raises(RuntimeError, match="Expected one native extension"):
            wheel.get_tag()


def test_explicit_pcre2_directories_precede_pkg_config(monkeypatch, setup_module, tmp_path):
    configured = tmp_path / "configured"
    default = tmp_path / "pkg-config"
    monkeypatch.setenv("PYPCRE_INCLUDE_DIR", str(configured / "include"))
    monkeypatch.setenv("PYPCRE_LIBRARY_PATH", str(configured / "lib"))
    monkeypatch.setenv("PYPCRE_LIBRARY_DIR", str(configured / "other-lib"))
    monkeypatch.setattr(setup_module, "is_windows_platform", lambda: False)
    monkeypatch.setattr(
        setup_module, "run_pkg_config",
        lambda option: (
            [f"-I{default / 'include'}"] if option == "--cflags"
            else [f"-L{default / 'lib'}", "-lpcre2-8"]
        ),
    )
    monkeypatch.setattr(
        setup_module, "locate_library_file",
        lambda directory: directory / "libpcre2-8.a",
    )

    config = setup_module.collect_build_config()

    assert config["include_dirs"][:2] == [str(configured / "include"), str(default / "include")]
    assert config["extra_link_args"][:3] == [
        str(configured / "lib/libpcre2-8.a"),
        str(configured / "other-lib/libpcre2-8.a"),
        str(default / "lib/libpcre2-8.a"),
    ]


@pytest.mark.parametrize("versioned", [False, True])
def test_pkg_config_absolute_pcre2_file_suppresses_fallback(
    monkeypatch, setup_module, tmp_path, versioned
):
    if setup_module.os.name == "nt":
        suffix = ".0.lib" if versioned else ".lib"
    else:
        suffix = ".0.dylib" if versioned else ".a"
    library = tmp_path / f"{setup_module.LIBRARY_BASENAME}{suffix}"
    library.touch()
    monkeypatch.setattr(setup_module, "is_windows_platform", lambda: False)
    monkeypatch.setattr(
        setup_module, "run_pkg_config",
        lambda option: [str(library)] if option == "--libs" else [],
    )

    config = setup_module.collect_build_config()

    assert "pcre2-8" not in config["libraries"]
    assert config["extra_link_args"][0] == str(library)
