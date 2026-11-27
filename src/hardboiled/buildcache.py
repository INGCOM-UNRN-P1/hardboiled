"""Caché de ELF completos con las dependencias de cada unidad de compilación."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from hardboiled import __version__, paths
from hardboiled.toolchain import (
    BuildOptions,
    Compiler,
    ToolchainError,
    build,
    compiler_version,
    preprocessed_assembly,
    preprocessor_dependencies,
)

SOURCE_SUFFIXES = (".c", ".h", ".s", ".S", ".inc")
KEEP_BUILDS = 20
MANIFEST = "dependencies.json"
_ENTRY_NAME = re.compile(r"[0-9a-f]{20}")
_ASSEMBLER_INPUT = re.compile(r'\.(include|incbin)\s+"([^"\n]+)"')


@dataclass(frozen=True)
class CachedBuild:
    elf: Path
    reused: bool
    diagnostics: str
    dependencies: tuple[Path, ...]
    include_dirs: tuple[Path, ...]


def _include_dirs(sources: Sequence[Path], options: BuildOptions) -> tuple[Path, ...]:
    directories = {source.parent for source in sources}
    directories.update(options.include_dirs)
    directories.add(options.runtime.include_dir)
    if any(source.suffix in {".s", ".S"} for source in sources):
        directories.update(_assembler_dirs(options))
    for name in ("CPATH", "C_INCLUDE_PATH"):
        if name in os.environ:
            directories.update(Path(value) for value in os.environ[name].split(os.pathsep))
    flags = iter(options.extra_flags)
    for flag in flags:
        for prefix in ("-isystem", "-iquote", "-idirafter", "-I"):
            if flag.startswith(prefix):
                directory = flag[len(prefix) :] or next(flags, "")
                if directory:
                    directories.add(Path(directory.removeprefix("=")))
                break
    return tuple(sorted(directory.absolute() for directory in directories))


def _assembler_dirs(options: BuildOptions) -> list[Path]:
    search = [Path.cwd()]
    for flag in options.extra_flags:
        if flag.startswith("-Wa,-I"):
            search.append(Path(flag.removeprefix("-Wa,-I").removeprefix(",")))
    return search


def _assembly_dependencies(text: str, options: BuildOptions) -> set[Path]:
    """GNU as y el ensamblador integrado no incluyen .include/.incbin en -M."""
    search = _assembler_dirs(options)
    found: set[Path] = set()
    included: set[Path] = set()
    pending = [text]
    while pending:
        for directive, name in _ASSEMBLER_INPUT.findall(pending.pop()):
            dependency = next(
                (candidate for base in search if (candidate := base / name).is_file()), None
            )
            if dependency is None:
                continue
            found.add(dependency)
            if directive == "include" and dependency not in included:
                included.add(dependency)
                pending.append(dependency.read_text(encoding="utf-8", errors="replace"))
    return found


def _dependencies(
    sources: Sequence[Path], options: BuildOptions, compiler: Compiler
) -> tuple[tuple[Path, ...], bool]:
    runtime = options.runtime
    crt0 = runtime.crt0.absolute()
    found = {*sources, crt0, runtime.linker_script.absolute()}
    complete = True
    for source in (*sources, crt0):
        dependencies = preprocessor_dependencies(source, options, compiler)
        if dependencies is None:
            complete = False
        else:
            found.update(dependencies)
        if source.suffix == ".s" and source.is_file():
            assembly = source.read_text(encoding="utf-8", errors="replace")
            found.update(_assembly_dependencies(assembly, options))
        elif source.suffix == ".S" and dependencies is not None:
            expanded = preprocessed_assembly(source, options, compiler)
            if expanded is None:
                complete = False
            else:
                found.update(_assembly_dependencies(expanded, options))
    return tuple(sorted(found)), complete


def _key(
    sources: Sequence[Path],
    options: BuildOptions,
    compiler: Compiler,
    version: str,
    dependencies: Sequence[Path],
) -> str:
    digest = hashlib.sha256()
    identity = (__version__, compiler.kind, compiler.command, version, Path.cwd(), sources, options)
    digest.update(repr(identity).encode())
    for path in dependencies:
        digest.update(os.fsencode(path))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:20]


@contextmanager
def _cache_lock(root: Path) -> Iterator[None]:
    """Serializa la publicación y la limpieza entre procesos."""
    with (root / ".lock").open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # el cierre del descriptor libera el bloqueo


def _last_use(directory: Path) -> int:
    marker = directory / MANIFEST
    return (marker if marker.is_file() else directory).stat().st_mtime_ns


def _prune(root: Path, current: Path) -> None:
    builds = sorted(
        (path for path in root.iterdir() if _ENTRY_NAME.fullmatch(path.name) and path.is_dir()),
        key=_last_use,
        reverse=True,
    )
    builds = [current, *(path for path in builds if path != current)]
    for stale in builds[KEEP_BUILDS:]:
        shutil.rmtree(stale, ignore_errors=True)


def _reuse(directory: Path, elf: Path, manifest: str) -> bool:
    marker = directory / MANIFEST
    try:
        if not elf.is_file() or marker.read_text(encoding="utf-8") != manifest:
            return False
    except (OSError, UnicodeError):
        return False
    marker.touch()
    return True


def build_cached(
    sources: Sequence[Path], options: BuildOptions, compiler: Compiler, root: Path | None = None
) -> CachedBuild:
    if not sources:
        raise ToolchainError("no se indicó ningún archivo fuente")
    root = root or paths.cache_dir() / "builds"
    root.mkdir(parents=True, exist_ok=True)
    sources = [source.absolute() for source in sources]
    for source in sources:
        if not source.is_file():
            raise ToolchainError(f"no existe el archivo fuente {source}")

    version = compiler_version(compiler)
    include_dirs = _include_dirs(sources, options)
    dependencies, complete = _dependencies(sources, options, compiler)
    key = _key(sources, options, compiler, version, dependencies) if version and complete else None
    directory = root / (key or secrets.token_hex(10))
    name = f"{sources[0].stem}.elf"
    elf = directory / name
    manifest = json.dumps([str(path) for path in dependencies])
    if key is not None:
        with _cache_lock(root):
            if _reuse(directory, elf, manifest):
                return CachedBuild(elf, True, "", dependencies, include_dirs)

    # Sólo las compilaciones terminadas entran en la rotación de la caché.
    with tempfile.TemporaryDirectory(prefix=".build-", dir=root) as temporary:
        staging = Path(temporary)
        build_options = options
        if compiler.kind == "zig":
            # Zig también reutiliza objetos. Su caché puede conservar el encabezado
            # anterior si aparece otro con más prioridad en el mismo -I. Un mapeo
            # de una ruta inexistente distingue los objetos sin afectar DWARF.
            cache_flag = f"-fdebug-prefix-map={os.devnull}/{directory.name}=."
            build_options = replace(options, extra_flags=(*options.extra_flags, cache_flag))
        result = build(sources, staging / name, build_options, compiler)
        if key is not None:
            current, valid = _dependencies(sources, options, compiler)
            if not valid or key != _key(sources, options, compiler, version, current):
                raise ToolchainError(
                    "los fuentes o sus dependencias cambiaron durante la compilación"
                )
        (staging / MANIFEST).write_text(manifest, encoding="utf-8")
        with _cache_lock(root):
            if key is not None and _reuse(directory, elf, manifest):
                return CachedBuild(elf, True, "", dependencies, include_dirs)
            if directory.exists():
                # Una entrada antigua o incompleta nunca sirve como acierto.
                shutil.rmtree(directory)
            staging.rename(directory)
            _prune(root, directory)
    return CachedBuild(elf, False, result.diagnostics, dependencies, include_dirs)
