import importlib.util
import sys
from pathlib import Path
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


def test_extension_uses_distribution_version(setup_module):
    from setuptools import Distribution

    command = setup_module.PyPcreBuildExt(Distribution({"version": "1.2.3rc4"}))
    command.compiler = mock.Mock()
    command.extensions = [setup_module.EXTENSION]
    with mock.patch.object(setup_module.build_ext, "build_extensions") as build:
        command.build_extensions()

    command.compiler.define_macro.assert_called_once_with("PYPCRE_VERSION", '"1.2.3rc4"')
    build.assert_called_once_with()
    assert "pyproject.toml" in setup_module.EXTENSION.depends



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
