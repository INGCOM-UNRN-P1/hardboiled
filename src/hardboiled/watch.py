"""Vigila el programa en la TUI: si se recompila (o cambian sus fuentes), se recarga.

- Con un ELF, se vigila el archivo: lo recompila el alumno (make, gcc, build).
- Con fuentes, se vigilan las dependencias de la última compilación y los
  directorios donde puede aparecer un nuevo encabezado.

Para no leer un archivo a medio escribir, un cambio cuenta recién cuando dos
consultas seguidas ven lo mismo.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from hardboiled.buildcache import CachedBuild

Fingerprint = tuple[tuple[str, int, int], ...]


class WatchError(Exception):
    """No se pudo obtener el programa nuevo (p. ej. un error de compilación)."""


def _stamps(paths: Sequence[Path]) -> Fingerprint:
    stamps = []
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            continue  # borrado o renombrado a mitad de un guardado
        stamps.append((str(path), info.st_mtime_ns, info.st_size))
    return tuple(stamps)


class _SourceWatch:
    def __init__(self, build: CachedBuild) -> None:
        self.build = build
        self.directories: tuple[Path, ...] = ()
        self.stamps: Fingerprint | None = None

    def __call__(self) -> Fingerprint:
        stamps = _stamps(self.directories)
        if self.stamps != stamps:
            directories = set(self.build.include_dirs)
            directories.update(path.parent for path in self.build.dependencies)
            cache = self.build.elf.parent.parent.absolute()
            for root in self.build.include_dirs:
                for path, names, _ in root.walk():
                    names[:] = [
                        name for name in names if not name.startswith(".") and path / name != cache
                    ]
                    directories.add(path)
            self.directories = tuple(sorted(directories))
            self.stamps = stamps = _stamps(self.directories)
        return _stamps(self.build.dependencies) + stamps


class ProgramWatcher:
    def __init__(
        self,
        fingerprint: Callable[[], Fingerprint],
        rebuild: Callable[[], Path],
        builds: bool,
    ) -> None:
        self._fingerprint = fingerprint
        self._rebuild = rebuild
        self.builds = builds  # True: hay que compilar (se vigilan fuentes)
        self._seen = self._fingerprint()
        self._pending: Fingerprint | None = None

    @classmethod
    def for_elf(cls, elf: Path) -> ProgramWatcher:
        elf = elf.resolve()
        return cls(lambda: _stamps([elf]), lambda: elf, builds=False)

    @classmethod
    def for_sources(
        cls,
        initial: CachedBuild,
        rebuild: Callable[[], CachedBuild],
    ) -> ProgramWatcher:
        watched = _SourceWatch(initial)

        def recompile() -> Path:
            result = rebuild()
            watched.build = result
            watched.stamps = None
            return result.elf

        return cls(watched, recompile, builds=True)

    def changed(self) -> bool:
        """¿Cambió algo desde la última recarga (y ya dejó de cambiar)?"""
        current = self._fingerprint()
        if current == self._seen:
            self._pending = None
            return False
        if current != self._pending:
            self._pending = current  # se confirma en la próxima consulta
            return False
        self._seen = current
        self._pending = None
        return True

    def rebuild(self) -> Path:
        """El ELF a cargar (recompilado si hace falta). WatchError si falla."""
        elf = self._rebuild()
        if self.builds:
            self._seen = self._fingerprint()
        return elf
