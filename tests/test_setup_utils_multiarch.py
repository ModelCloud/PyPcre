import struct
import sys
from pathlib import Path

import setup_utils


def _write_pe_binary(path: Path, optional_magic: int) -> None:
    e_lfanew = 0x80
    data = bytearray(b"MZ")
    if len(data) < 0x3C:
        data.extend(b"\x00" * (0x3C - len(data)))
    data.extend(struct.pack("<I", e_lfanew))
    if len(data) < e_lfanew:
        data.extend(b"\x00" * (e_lfanew - len(data)))
    data.extend(b"PE\x00\x00")
    data.extend(b"\x00" * 20)
    data.extend(struct.pack("<H", optional_magic))
    path.write_bytes(data)


def test_filter_incompatible_multiarch_filters_elf_32bit(monkeypatch, tmp_path):
    monkeypatch.setattr(setup_utils, "_linux_multiarch_dirs", lambda: ["x86_64-linux-gnu"])
    monkeypatch.setattr(setup_utils, "_host_pointer_width", lambda: 64)
    lib64 = tmp_path / "libpcre2-8.so"
    lib64.write_bytes(b"\x7fELF\x02" + b"\x00" * 16)
    lib32 = tmp_path / "libpcre2-8-compat.so"
    lib32.write_bytes(b"\x7fELF\x01" + b"\x00" * 16)

    result = setup_utils.filter_incompatible_multiarch([str(lib64), str(lib32)])

    assert result == [str(lib64)]


def test_filter_incompatible_multiarch_filters_macho_32bit(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(setup_utils, "_linux_multiarch_dirs", lambda: [])
    monkeypatch.setattr(setup_utils, "_host_pointer_width", lambda: 64)
    macho64 = tmp_path / "libpcre2-8.dylib"
    macho32 = tmp_path / "libpcre2-8-compat.dylib"
    macho64.write_bytes(struct.pack(">I", 0xCFFAEDFE))
    macho32.write_bytes(struct.pack(">I", 0xCEFAEDFE))

    result = setup_utils.filter_incompatible_multiarch([str(macho64), str(macho32)])

    assert result == [str(macho64)]


def test_filter_incompatible_multiarch_filters_pe32(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(setup_utils, "_linux_multiarch_dirs", lambda: [])
    monkeypatch.setattr(setup_utils, "_host_pointer_width", lambda: 64)
    pe64 = tmp_path / "pcre2-8.dll"
    pe32 = tmp_path / "pcre2-8-compat.dll"
    _write_pe_binary(pe64, 0x20B)
    _write_pe_binary(pe32, 0x10B)

    result = setup_utils.filter_incompatible_multiarch([str(pe64), str(pe32)])

    assert result == [str(pe64)]



def test_macos_architecture_filter_checks_thin_libraries_and_archives(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("ARCHFLAGS", "-arch arm64")
    wrong = tmp_path / "libpcre2-8.dylib"
    wrong.write_bytes(struct.pack(">I", 0xCFFAEDFE))
    archive = tmp_path / "libpcre2-8.a"
    archive.write_bytes(b"!<arch>\n")
    monkeypatch.setattr(
        setup_utils, "_run_command",
        lambda command: "x86_64" if command[-1] == str(wrong) else "arm64 x86_64",
    )

    assert setup_utils.filter_incompatible_multiarch([str(wrong), str(archive)]) == [
        str(archive)
    ]


def test_release_flags_target_the_portable_cpu_baseline(monkeypatch):
    monkeypatch.setenv("RELEASE_MODE", "1")
    monkeypatch.delenv("PYPCRE_DISABLE_OPT_FLAGS", raising=False)
    monkeypatch.delenv("PYPCRE_DISABLE_NATIVE_FLAGS", raising=False)
    monkeypatch.setattr(setup_utils, "_is_windows_platform", lambda: False)
    monkeypatch.setattr(setup_utils, "_compiler_supports_flag", lambda flag: True)
    monkeypatch.setattr(setup_utils, "_get_test_compiler", lambda: None)
    flags = []
    setup_utils.augment_compile_flags(flags)
    assert "-O3" in flags
    assert all("native" not in flag for flag in flags)


def _prepare_flag_probe(monkeypatch):
    for name in (
        "RELEASE_MODE",
        "PYPCRE_DISABLE_OPT_FLAGS",
        "PYPCRE_DISABLE_NATIVE_FLAGS",
        "PYPCRE_ENABLE_NATIVE_FLAGS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(setup_utils, "_is_windows_platform", lambda: False)
    monkeypatch.setattr(setup_utils, "_compiler_supports_flag", lambda flag: True)
    monkeypatch.setattr(setup_utils, "_get_test_compiler", lambda: None)


def test_source_builds_disable_native_flags_by_default(monkeypatch):
    _prepare_flag_probe(monkeypatch)
    flags = []
    setup_utils.augment_compile_flags(flags)
    assert "-O3" in flags
    assert all("native" not in flag for flag in flags)


def test_native_flags_require_explicit_opt_in(monkeypatch):
    _prepare_flag_probe(monkeypatch)
    monkeypatch.setenv("PYPCRE_ENABLE_NATIVE_FLAGS", "1")
    flags = []
    setup_utils.augment_compile_flags(flags)
    assert "-march=native" in flags
    assert "-mtune=native" in flags


def test_explicit_disable_or_release_blocks_native_opt_in(monkeypatch):
    _prepare_flag_probe(monkeypatch)
    monkeypatch.setenv("PYPCRE_ENABLE_NATIVE_FLAGS", "1")
    for name in ("RELEASE_MODE", "PYPCRE_DISABLE_NATIVE_FLAGS"):
        monkeypatch.setenv(name, "1")
        flags = []
        setup_utils.augment_compile_flags(flags)
        assert all("native" not in flag for flag in flags)
        monkeypatch.delenv(name)


def test_pkg_config_uses_selected_tool_for_flags_and_variables(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("PKG_CONFIG", "target-pkg-config --static")
    monkeypatch.setattr(setup_utils.shutil, "which", lambda _: None)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if "--cflags" in command:
            return SimpleNamespace(stdout='-I"/target/include path"\n')
        return SimpleNamespace(stdout="/target/lib path\n")

    monkeypatch.setattr(setup_utils.subprocess, "run", run)
    assert setup_utils.run_pkg_config("--cflags") == ["-I/target/include path"]
    assert setup_utils._run_pkg_config_var("--variable=libdir") == "/target/lib path"
    assert commands == [
        ["target-pkg-config", "--static", "--cflags", "libpcre2-8"],
        ["target-pkg-config", "--static", "--variable=libdir", "libpcre2-8"],
    ]
