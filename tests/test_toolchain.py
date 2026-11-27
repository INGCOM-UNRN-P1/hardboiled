"""Detección de compiladores y `hardboiled build`."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hardboiled import buildcache, toolchain
from hardboiled.cli import EXIT_USAGE, main
from hardboiled.core.cpu import StopReason
from hardboiled.core.machine import Machine
from hardboiled.toolchain import (
    BuildError,
    BuildOptions,
    Compiler,
    ToolchainError,
    compile_command,
    parse_march,
    select_compiler,
)
from tests.conftest import FIXTURES

HAS_ZIG = importlib.util.find_spec("ziglang") is not None
needs_zig = pytest.mark.skipif(not HAS_ZIG, reason="requiere el extra [zig]")

GCC = Compiler("gcc", ("riscv64-unknown-elf-gcc",), "gcc de prueba")
ZIG = Compiler("zig", ("python", "-m", "ziglang", "cc"), "zig de prueba")


def test_gcc_command_has_runtime_and_libgcc() -> None:
    command = compile_command(GCC, ["main.c"], "main.elf", BuildOptions(opt_level="1"))
    assert command[0] == "riscv64-unknown-elf-gcc"
    assert "-march=rv32i" in command and "-mabi=ilp32" in command
    assert "-O1" in command and "-g" in command
    assert any(flag.startswith("-T") and flag.endswith("hardboiled.ld") for flag in command)
    assert any(arg.endswith("crt0.s") for arg in command)
    assert command[-1] == "-lgcc"
    assert command.index("main.c") < command.index("-o")


def test_zig_command_maps_extensions_to_cpu() -> None:
    command = compile_command(ZIG, ["a.c"], "a.elf", BuildOptions(march="RV32IMC"))
    assert "-mcpu=generic_rv32+m+c" in command
    assert "-lgcc" not in command


def test_parse_march() -> None:
    assert parse_march("rv32ICM") == "rv32imc"
    with pytest.raises(ToolchainError):
        parse_march("rv64i")
    with pytest.raises(ToolchainError):
        parse_march("rv32imafd")


def test_no_compiler_gives_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HARDBOILED_CC", raising=False)
    monkeypatch.setattr(toolchain, "find_compilers", lambda: [])
    with pytest.raises(ToolchainError, match=r"hardboiled\[zig\]"):
        select_compiler()


def test_env_variable_selects_compiler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARDBOILED_CC", "no-existe-cc")
    with pytest.raises(ToolchainError, match="no-existe-cc"):
        select_compiler()


@needs_zig
def test_build_and_run(tmp_path: Path) -> None:
    source = tmp_path / "prog.c"
    source.write_text(
        '#include "hardboiled.h"\nint main(void) { uart_puts("ok"); return 7 * 6; }\n',
        encoding="utf-8",
    )
    result = toolchain.build([source], tmp_path / "prog.elf", compiler=select_compiler("zig"))
    assert result.output.is_file()
    machine = Machine.from_elf(result.output)
    stop = machine.debugger.continue_()
    assert stop.reason is StopReason.EXITED and stop.exit_code == 42
    # El fuente absoluto queda en la info de depuración.
    # (samefile: en Windows la misma ruta puede escribirse de más de una forma)
    assert any(os.path.samefile(file, source) for file in machine.lines.user_files)


@needs_zig
def test_build_error_reports_compiler_output(tmp_path: Path) -> None:
    source = tmp_path / "roto.c"
    source.write_text("int main(void) { return x; }\n", encoding="utf-8")
    with pytest.raises(BuildError) as info:
        toolchain.build([source], compiler=select_compiler("zig"))
    assert "roto.c" in info.value.output


@needs_zig
def test_cli_build(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    output = tmp_path / "basic.elf"
    code = main(["build", str(FIXTURES / "basic.c"), "-o", str(output), "--cc", "zig"])
    assert code == 0 and output.is_file()
    assert "compilado" in capsys.readouterr().out
    assert main(["build", str(tmp_path / "falta.c"), "--cc", "zig"]) == EXIT_USAGE


@needs_zig
def test_run_compiles_sources_with_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    monkeypatch.setenv("HARDBOILED_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "hola.c"
    helper = tmp_path / "valores.c"
    include_dirs = [tmp_path / "preferido", tmp_path / "otro include"]
    for directory in include_dirs:
        (directory / "inc").mkdir(parents=True)
    header = include_dirs[1] / "inc" / "valor #$.h"
    header.write_text("#define VALOR 5\n", encoding="utf-8")
    helper.write_text(
        '#include "inc/valor #$.h"\nint valor(void) { return VALOR; }\n', encoding="utf-8"
    )
    source.write_text(
        '#include "hardboiled.h"\nint valor(void);\n'
        'int main(void) { uart_puts("hola"); return valor(); }\n',
        encoding="utf-8",
    )
    args = ["run", str(source), str(helper), "--headless", "--cc", "zig"]
    for directory in include_dirs:
        args.extend(["-I", str(directory)])
    assert main(args) == 5
    first = capsysbinary.readouterr()
    assert first.out == b"hola" and b"compilado con" in first.err

    assert main(args) == 5  # sin cambios: se reutiliza la caché
    assert b"compilado con" not in capsysbinary.readouterr().err

    header.write_text(
        "#define VALOR 9\n", encoding="utf-8"
    )  # cambiar un encabezado invalida la caché
    assert main(args) == 9
    shadow = include_dirs[0] / "inc" / header.name
    shadow.write_text("#define VALOR 7\n", encoding="utf-8")
    assert main(args) == 7
    shadow.unlink()
    assert main(args) == 9
    assert len(list((tmp_path / "cache" / "builds").glob("*/dependencies.json"))) == 3


@needs_zig
@pytest.mark.parametrize("suffix", [".s", ".S"])
def test_assembly_include_invalidates_cache(
    suffix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HARDBOILED_CACHE_DIR", str(tmp_path / "cache"))
    (tmp_path / "main.c").write_text(
        "int value(void); int main(void) { return value(); }\n", encoding="utf-8"
    )
    assembly = tmp_path / f"value{suffix}"
    include = '.include "inc/value.inc"\n'
    if suffix == ".S":
        include = '#define FILE "inc/value.inc"\n.include FILE\n'
    assembly.write_text(".text\n.globl value\nvalue:\n" + include + "ret\n", encoding="utf-8")
    (tmp_path / "inc").mkdir()
    body = tmp_path / "inc" / "value.inc"
    args = ["run", "main.c", assembly.name, "--headless", "--cc", "zig"]
    for value in (5, 9):
        body.write_text(f"li a0, {value}\n", encoding="utf-8")
        assert main(args) == value


@needs_zig
def test_concurrent_cold_builds_publish_one_elf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARDBOILED_CACHE_DIR", str(tmp_path / "cache"))
    # También se genera el SDK de una placa propia en ambos procesos.
    (tmp_path / "board.toml").write_text('[board]\nname = "prueba concurrente"\n', encoding="utf-8")
    program = tmp_path / "main.c"
    program.write_text('#include "hardboiled.h"\nint main(void) { return 9; }\n', encoding="utf-8")
    command = [
        sys.executable,
        "-m",
        "hardboiled.cli",
        "run",
        str(program),
        "--headless",
        "--cc",
        "zig",
    ]
    with (
        subprocess.Popen(
            command, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as first,
        subprocess.Popen(
            command, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as second,
    ):
        for process in (first, second):
            _, diagnostics = process.communicate(timeout=30)
            assert process.returncode == 9, diagnostics.decode(errors="replace")
    root = tmp_path / "cache" / "builds"
    assert len(list(root.glob("*/dependencies.json"))) == 1
    assert not list(root.glob(".build-*"))


@needs_zig
def test_cache_rebuilds_missing_manifest_and_prunes_by_last_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "main.c"
    source.write_text("int main(void) { return VALUE; }\n", encoding="utf-8")
    root = tmp_path / "cache"
    compiler = select_compiler("zig")
    monkeypatch.setattr(buildcache, "KEEP_BUILDS", 2)

    def compile_value(value: int) -> buildcache.CachedBuild:
        return buildcache.build_cached(
            [source], BuildOptions(defines=(f"VALUE={value}",)), compiler, root
        )

    first = compile_value(1)
    marker = first.elf.with_name(buildcache.MANIFEST)
    marker.unlink()
    assert not compile_value(1).reused
    second = compile_value(2)
    os.utime(second.elf.with_name(buildcache.MANIFEST), (1, 1))
    assert compile_value(1).reused
    third = compile_value(3)
    assert first.elf.is_file() and third.elf.is_file()
    assert not second.elf.exists()

    monkeypatch.setattr(buildcache, "compiler_version", lambda _compiler: "otra versión")
    updated = compile_value(3)
    assert not updated.reused and updated.elf != third.elf


def test_run_rejects_mixed_inputs(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "a.elf", "b.c", "--headless"]) == EXIT_USAGE
    assert "mezclar" in capsys.readouterr().err
    assert main(["run", "notas.txt", "--headless"]) == EXIT_USAGE
    assert "no reconocido" in capsys.readouterr().err


def test_extensions_from_arch_attribute() -> None:
    from hardboiled.core.elf import ElfImage, _extensions

    assert _extensions("rv32i2p1_m2p0_a2p1_c2p0_zicsr2p0") == {"m", "a", "c"}
    assert _extensions("rv32imac") == {"m", "a", "c"}
    assert _extensions(None) == set()
    image = ElfImage.load(FIXTURES / "basic.elf")
    assert image.arch == "rv32i2p1" and image.extensions == frozenset()


@needs_zig
def test_board_isa_is_checked_and_used_by_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hardboiled.config import BoardConfig
    from hardboiled.core.elf import ElfLoadError

    source = tmp_path / "mul.c"
    source.write_text(
        '#include "hardboiled.h"\nint main(void) { volatile int a = 6; return a * 7; }\n',
        encoding="utf-8",
    )
    zig = select_compiler("zig")
    with_m = toolchain.build([source], tmp_path / "m.elf", BuildOptions(march="rv32im"), zig)
    with pytest.raises(ElfLoadError, match="extensión M"):
        Machine.from_elf(with_m.output)
    board = BoardConfig.model_validate({"board": {"isa": "rv32im"}})
    assert Machine.from_elf(with_m.output, board).debugger.continue_().exit_code == 42
    # Sin --march, build usa el isa de ./board.toml.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HARDBOILED_CACHE_DIR", str(tmp_path / "cache"))
    (tmp_path / "board.toml").write_text('[board]\nisa = "rv32im"\n', encoding="utf-8")
    assert main(["build", "mul.c", "-o", "auto.elf", "--cc", "zig", "-v"]) == 0
    assert "-mcpu=generic_rv32+m" in capsys.readouterr().err
