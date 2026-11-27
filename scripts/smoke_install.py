"""Prueba de humo de la instalación como herramienta, tal como la hace un alumno.

Instala el wheel con `uv tool install "<wheel>[zig]"` en directorios temporales
y verifica la herramienta fuera del repositorio.

Uso: uv run python scripts/smoke_install.py [wheel]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(command: list[str], env: dict[str, str], cwd: Path, *, expected_exit: int = 0) -> str:
    print(f"$ {' '.join(command)}", flush=True)
    # hardboiled escribe en UTF-8 en cualquier sistema (en Windows, la página de
    # códigos por defecto no tiene ✔ ni ⏎).
    result = subprocess.run(
        command, env=env, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace"
    )
    output = result.stdout + result.stderr
    print(output, end="" if output.endswith("\n") or not output else "\n")
    if result.returncode != expected_exit:
        raise SystemExit(
            f"salida {result.returncode}, se esperaba {expected_exit}: {' '.join(command)}"
        )
    return result.stdout


def check_documented_examples(exe: Path, python: Path, env: dict[str, str], work: Path) -> None:
    examples = work / "examples"
    examples.mkdir()
    for name in ("cyberdeck", "panel_web"):
        for suffix in (".c", ".toml"):
            shutil.copyfile(
                ROOT / "docs" / "examples" / f"{name}{suffix}", examples / f"{name}{suffix}"
            )
        run([str(exe), "validate", f"{name}.toml"], env, examples)
        run(
            [str(exe), "build", f"{name}.c", "--board", f"{name}.toml", "--cc", "zig"],
            env,
            examples,
        )
    output = run(
        [
            str(exe),
            "run",
            "cyberdeck.elf",
            "--board",
            "cyberdeck.toml",
            "--headless",
            "--json",
            "--max-instructions",
            "2000",
        ],
        env,
        examples,
        expected_exit=3,  # el ejemplo es un bucle y debe llegar a la cuota sin trampa
    )
    result = json.loads(output)
    assert result["outcome"] == "limit" and result["trap"] is None, result
    run([str(python), "-I", str(ROOT / "scripts" / "smoke_panel.py")], env, examples)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", nargs="?", type=Path, help="wheel ya construido")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    with tempfile.TemporaryDirectory(prefix="hardboiled-smoke-") as tmp:
        base = Path(tmp)
        env = dict(os.environ)
        env.update(
            UV_TOOL_DIR=str(base / "tools"),
            UV_TOOL_BIN_DIR=str(base / "bin"),
            HARDBOILED_CONFIG_DIR=str(base / "config"),
            HARDBOILED_CACHE_DIR=str(base / "cache"),
        )
        env.pop("VIRTUAL_ENV", None)
        env.pop("HARDBOILED_CC", None)
        if args.wheel is None:
            dist = base / "dist"
            run(["uv", "build", "--wheel", "--out-dir", str(dist), str(ROOT)], env, ROOT)
            (wheel,) = dist.glob("*.whl")
        else:
            wheel = args.wheel.resolve(strict=True)
        run(["uv", "tool", "install", "--python", sys.executable, f"{wheel}[zig]"], env, base)

        windows = sys.platform == "win32"
        exe = base / "bin" / ("hardboiled.exe" if windows else "hardboiled")
        python = base / "tools" / "hardboiled" / ("Scripts/python.exe" if windows else "bin/python")
        work = base / "work"
        work.mkdir()
        run([str(exe), "--version"], env, work)
        run([str(exe), "doctor"], env, work)
        output = run([str(exe), "demo", "hola", "--headless"], env, work)
        assert output == "Hola, hardboiled!\n", repr(output)
        run([str(exe), "new", "tp"], env, work)
        output = run([str(exe), "run", "main.c", "--headless"], env, work / "tp")
        assert output == "Hola desde tp!\n", repr(output)
        check_documented_examples(exe, python, env, work)
    print("instalación verificada")


if __name__ == "__main__":
    main()
