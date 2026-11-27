"""Breakpoints y watchpoints que sobreviven entre sesiones.

Se guardan en `.hardboiled/<programa>.breakpoints.json` junto al programa, con
rutas relativas a ese directorio: el proyecto se puede mover o compartir y los
breakpoints siguen en su lugar (se ubican por archivo:línea, no por dirección,
así que también sobreviven a una recompilación).
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from hardboiled.core.debugger import Debugger, DebuggerError
from hardboiled.i18n import _

STORE_DIR = ".hardboiled"
VERSION = 1


@dataclass(frozen=True)
class SavedPoint:
    kind: str  # "line", "address" o "watch"
    file: str | None = None
    line: int | None = None
    address: int | None = None
    expression: str | None = None
    condition: str | None = None
    hit_count: int | None = None


def _decode_point(entry: object) -> SavedPoint | None:
    if not isinstance(entry, dict):
        return None
    match entry.get("kind"):
        case "line":
            file, line = entry.get("file"), entry.get("line")
            condition, hits = entry.get("condition"), entry.get("hit_count")
            if (
                isinstance(file, str)
                and file
                and "\0" not in file
                and type(line) is int
                and line > 0
                and (condition is None or isinstance(condition, str))
                and (hits is None or (type(hits) is int and hits > 0))
            ):
                return SavedPoint("line", file=file, line=line, condition=condition, hit_count=hits)
        case "address":
            address = entry.get("address")
            if type(address) is int and 0 <= address <= 0xFFFF_FFFF:
                return SavedPoint("address", address=address)
        case "watch":
            expression = entry.get("expression")
            if isinstance(expression, str) and expression.strip():
                return SavedPoint("watch", expression=expression)
    return None


def capture_points(debugger: Debugger) -> list[SavedPoint]:
    """Breakpoints y watchpoints actuales (rutas absolutas), para volver a ponerlos."""
    conditions = debugger.conditions
    points: list[SavedPoint] = []
    for (file, line), address in sorted(debugger.line_breakpoint_addresses.items()):
        condition = conditions.get(address)
        points.append(
            SavedPoint(
                "line",
                file=file,
                line=line,
                condition=condition.expression if condition else None,
                hit_count=condition.hit_target if condition else None,
            )
        )
    points += [SavedPoint("address", address=a) for a in sorted(debugger.address_breakpoints)]
    # Los watchpoints de locales dependen de un marco concreto: no se conservan.
    points += [
        SavedPoint("watch", expression=w.expression)
        for w in debugger.watchpoints
        if w.scope_cfa is None
    ]
    return points


def apply_points(debugger: Debugger, points: list[SavedPoint]) -> list[str]:
    """Pone los puntos (por archivo:línea); devuelve los que ya no se pudieron ubicar."""
    failed = []
    for point in points:
        try:
            if point.kind == "line" and point.line is not None:
                if point.condition or point.hit_count:
                    debugger.set_condition(point.line, point.file, point.condition, point.hit_count)
                else:
                    file, line, _address = debugger.resolve_line(point.line, point.file)
                    if (file, line) not in debugger.line_breakpoints:
                        debugger.toggle_line_breakpoint(line, file)
            elif point.kind == "address" and point.address is not None:
                if point.address not in debugger.address_breakpoints:
                    debugger.toggle_address_breakpoint(point.address)
            elif point.kind == "watch" and point.expression:
                debugger.add_watchpoint(point.expression)
        except (DebuggerError, ValueError, OverflowError, RecursionError):
            where = point.expression or f"{Path(point.file or '?').name}:{point.line}"
            failed.append(where)
    return failed


class BreakpointStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def for_program(cls, program: Path) -> BreakpointStore:
        directory = program.resolve().parent
        return cls(directory / STORE_DIR / f"{program.stem}.breakpoints.json")

    @property
    def base(self) -> Path:
        return self.path.parent.parent

    # ------------------------------------------------------------- lectura

    def _read(self) -> object:
        if not stat.S_ISREG(self.path.stat().st_mode):
            raise OSError(self.path)
        return json.loads(self.path.read_text(encoding="utf-8"))

    def load(self, *, warn: Callable[[str], None] | None = None) -> list[SavedPoint]:
        try:
            data = self._read()
        except FileNotFoundError:
            return []
        except OSError:
            if warn is not None:
                warn(_("no se pudo leer el archivo de breakpoints {file}", file=self.path.name))
            return []
        except (ValueError, RecursionError):
            data = None

        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is int and version != VERSION:
            if warn is not None:
                warn(_("versión de breakpoints no compatible ({version})", version=version))
            return []
        records = data.get("points") if isinstance(data, dict) else None
        if type(version) is not int or not isinstance(records, list):
            if warn is not None:
                warn(_("se ignoró el archivo de breakpoints dañado {file}", file=self.path.name))
            return []

        points = []
        for record in records:
            point = _decode_point(record)
            if point is not None:
                try:
                    points.append(self._absolute(point))
                except (OSError, ValueError, RuntimeError):
                    continue  # ruta inválida o ciclo de enlaces simbólicos
        discarded = len(records) - len(points)
        if discarded and warn is not None:
            warn(_("entradas de breakpoint inválidas descartadas: {count}", count=discarded))
        return points

    def _absolute(self, point: SavedPoint) -> SavedPoint:
        if point.file is None or os.path.isabs(point.file):
            return point
        return replace(point, file=str((self.base / point.file).resolve()))

    def restore(
        self, debugger: Debugger, *, warn: Callable[[str], None] | None = None
    ) -> list[str]:
        """Aplica lo guardado; devuelve descripciones de lo que ya no se pudo ubicar."""
        return apply_points(debugger, self.load(warn=warn))

    # ----------------------------------------------------------- escritura

    def _relative(self, file: str) -> str:
        try:
            return os.path.relpath(file, self.base)
        except ValueError:  # otra unidad en Windows
            return file

    def save(self, debugger: Debugger) -> None:
        points = [
            replace(point, file=self._relative(point.file)) if point.file is not None else point
            for point in capture_points(debugger)
        ]
        temporary: Path | None = None
        try:
            try:
                current = self._read()
            except FileNotFoundError:
                if not points:
                    return
            except (ValueError, RecursionError):
                pass  # una nueva edición puede reemplazar un archivo dañado
            else:
                version = current.get("version") if isinstance(current, dict) else None
                if type(version) is int and version != VERSION:
                    return  # preserva los datos de una versión no compatible

            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": VERSION, "points": [asdict(p) for p in points]}
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, indent=2)
                stream.write("\n")
            temporary.replace(self.path)
        except OSError:
            pass  # directorio de sólo lectura (p. ej. un ejemplo instalado): se ignora
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
