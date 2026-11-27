"""Control de flujo a nivel de código fuente: breakpoints, Step Into, Step Over y Continue.

Cada operación se traduce en una condición `stop_check(pc)` que la CPU evalúa
antes de ejecutar cada instrucción. Los pasos no se detienen dentro de una
rutina de interrupción que empezó durante el paso (salvo breakpoints), de modo
que una IRQ asíncrona no "secuestra" el step del usuario.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from hardboiled.core.cpu import ABI_NAMES, ISR_FRAME_SIZE, ISR_SAVED_REGS, Cpu, StopInfo, StopReason
from hardboiled.core.disasm import Instruction, decode, disassemble
from hardboiled.core.dwarf import LineTable, SourceLocation
from hardboiled.core.elf import ElfImage
from hardboiled.core.events import StackSlot, VariableInfo
from hardboiled.core.expressions import Evaluator, ExpressionError, tokenize
from hardboiled.core.unwind import CallFrameTable, Frame, Unwinder
from hardboiled.core.variables import (
    CType,
    Formatter,
    FrameContext,
    Storage,
    VariableDecl,
    VariableTable,
)
from hardboiled.i18n import _


class DebuggerError(Exception):
    pass


@dataclass
class BreakpointCondition:
    """Condición C y/o cantidad de pasadas de un breakpoint."""

    expression: str | None = None
    hit_target: int | None = None  # detener recién en la pasada N (y las siguientes)
    hits: int = 0

    def describe(self) -> str:
        parts = []
        if self.expression:
            parts.append(_("si {expression}", expression=self.expression))
        if self.hit_target:
            parts.append(_("desde la pasada {hits}", hits=self.hit_target))
        return ", ".join(parts)


@dataclass
class Watchpoint:
    watch_id: int
    expression: str
    address: int
    ctype: CType
    # Marco dueño si la expresión usa locales: al terminar esa función se elimina.
    scope_cfa: int | None = None
    scope_function: str | None = None


class Debugger:
    def __init__(
        self,
        cpu: Cpu,
        image: ElfImage,
        lines: LineTable,
        cfi: CallFrameTable | None = None,
        variables: VariableTable | None = None,
    ) -> None:
        self.cpu = cpu
        self.image = image
        self.lines = lines
        self.unwinder = Unwinder(image, lines, cfi or CallFrameTable.empty())
        self.variables = variables or VariableTable.empty()
        self.formatter = Formatter(self._read_for_display, self.describe_address)
        self._watches: dict[int, Watchpoint] = {}
        cpu.name_address = self._name_address
        self._line_breakpoints: dict[tuple[str, int], int] = {}
        self._address_breakpoints: set[int] = set()
        self._conditions: dict[int, BreakpointCondition] = {}
        self._breakpoint_note: str | None = None
        # Conjunto vivo: se consulta en cada instrucción y puede cambiar durante un Continue.
        self._active: set[int] = set()

    # ------------------------------------------------------------ breakpoints

    @property
    def line_breakpoints(self) -> frozenset[tuple[str, int]]:
        return frozenset(self._line_breakpoints)

    @property
    def line_breakpoint_addresses(self) -> dict[tuple[str, int], int]:
        return dict(self._line_breakpoints)

    @property
    def address_breakpoints(self) -> frozenset[int]:
        return frozenset(self._address_breakpoints)

    def is_breakpoint(self, pc: int | None = None) -> bool:
        return (self.cpu.pc if pc is None else pc) in self._active

    def _rebuild(self) -> None:
        self._active.clear()
        self._active.update(self._line_breakpoints.values())
        self._active.update(self._address_breakpoints)

    def toggle_line_breakpoint(self, line: int, source_file: str | None = None) -> bool:
        """Pone o quita un breakpoint. Devuelve True si quedó puesto."""
        file, effective_line, address = self.resolve_line(line, source_file)
        key = (file, effective_line)
        if key in self._line_breakpoints:
            self._conditions.pop(self._line_breakpoints.pop(key), None)
            placed = False
        else:
            self._line_breakpoints[key] = address
            placed = True
        self._rebuild()
        return placed

    @property
    def conditions(self) -> dict[int, BreakpointCondition]:
        return dict(self._conditions)

    def set_condition(
        self,
        line: int,
        source_file: str | None = None,
        expression: str | None = None,
        hit_target: int | None = None,
    ) -> BreakpointCondition | None:
        """Pone (o crea) un breakpoint condicional en una línea; sin condición la quita.

        La expresión se valida ahora en el marco actual sólo si es sintácticamente
        inválida; que use variables todavía no visibles es válido.
        """
        file, effective, address = self.resolve_line(line, source_file)
        expression = (expression or "").strip() or None
        if expression is not None:
            try:
                tokenize(expression)
            except ExpressionError as exc:
                raise DebuggerError(_("condición inválida: {error}", error=exc)) from exc
        if hit_target is not None and hit_target < 1:
            raise DebuggerError(_("la cantidad de pasadas debe ser 1 o más"))
        self._line_breakpoints[(file, effective)] = address
        self._rebuild()
        if expression is None and hit_target is None:
            self._conditions.pop(address, None)
            return None
        condition = BreakpointCondition(expression, hit_target)
        self._conditions[address] = condition
        return condition

    def _breakpoint_fires(self, pc: int) -> bool:
        """Se evalúa en el hook de la CPU al llegar a un breakpoint."""
        condition = self._conditions.get(pc)
        if condition is None:
            self._breakpoint_note = None
            return True
        if condition.expression is not None:
            try:
                if not self.evaluator().integer(condition.expression):
                    return False
            except (ExpressionError, ValueError, OverflowError, RecursionError) as exc:
                self._breakpoint_note = _("no se pudo evaluar la condición: {error}", error=exc)
                return True
        condition.hits += 1
        if condition.hit_target is not None and condition.hits < condition.hit_target:
            return False
        detail = (
            [_("{expression} es verdadera", expression=condition.expression)]
            if condition.expression
            else []
        )
        detail.append(_("pasada {hits}", hits=condition.hits))
        self._breakpoint_note = _("breakpoint condicional: {detail}", detail=", ".join(detail))
        return True

    def resolve_line(self, line: int, source_file: str | None = None) -> tuple[str, int, int]:
        """(archivo, línea efectiva, dirección) de una línea, o la siguiente con código."""
        file = self._resolve_file(source_file)
        resolved = self.lines.address_for_line(file, line)
        if resolved is None:
            raise DebuggerError(
                _("no hay código ejecutable en {file}:{line} ni después", file=file, line=line)
            )
        return file, resolved[0], resolved[1]

    def toggle_address_breakpoint(self, address: int) -> bool:
        if address in self._address_breakpoints:
            self._address_breakpoints.discard(address)
            self._conditions.pop(address, None)
            placed = False
        else:
            self._address_breakpoints.add(address)
            placed = True
        self._rebuild()
        return placed

    def _resolve_file(self, source_file: str | None) -> str:
        if source_file is None:
            current = self.location()
            if current is not None:
                return current.file
            if len(self.lines.user_files) == 1:
                return self.lines.user_files[0]
            raise DebuggerError(_("indicá el archivo fuente del breakpoint"))
        resolved = self.lines.resolve_file(source_file)
        if resolved is None:
            raise DebuggerError(
                _("el binario no tiene información de líneas de {file}", file=source_file)
            )
        return resolved

    # ---------------------------------------------------------------- estado

    def location(self, pc: int | None = None) -> SourceLocation | None:
        return self.lines.lookup(self.cpu.pc if pc is None else pc)

    def function(self, pc: int | None = None) -> str | None:
        return self.image.function_at(self.cpu.pc if pc is None else pc)

    def backtrace(self) -> list[Frame]:
        """Pila de llamadas: el marco 0 es la función en curso."""
        return self.unwinder.unwind(self.cpu)

    # ---------------------------------------------------------- desensamblado

    def instruction_at(self, pc: int) -> Instruction | None:
        data = self.cpu.read_memory(pc, 4) or self.cpu.read_memory(pc, 2)
        return decode(pc, data, self.image.describe) if data else None

    def disassemble_around(self, pc: int | None = None, limit: int = 400) -> list[Instruction]:
        """La función que contiene `pc` completa o, sin función, desde la etiqueta previa."""
        pc = self.cpu.pc if pc is None else pc
        read = self.cpu.read_memory
        function = self.image.function_at(pc)
        if function is not None:
            symbol = self.image.symbols[function]
            start, end = symbol.address, symbol.address + symbol.size
        else:
            label = self.image.nearest_symbol(pc)
            start = pc - label[1] if label is not None and label[1] < 0x400 else pc
            end = pc + 64
        if (end - start) // 2 > limit:  # funciones enormes: una ventana alrededor del PC
            start = max(start, pc - limit)
            end = min(end, pc + limit)
        instructions = disassemble(read, start, end, self.image.describe, limit)
        if pc not in {i.address for i in instructions}:
            # Arrancó a mitad de una instrucción (datos en .text): se desensambla desde el PC.
            instructions = disassemble(read, pc, pc + 64, self.image.describe, limit)
        return instructions

    # ------------------------------------------------------------- variables

    def _read_for_display(self, address: int, size: int) -> bytes | None:
        return self.cpu.read_memory(address, size)

    def frame_context(self, frame: Frame | None = None) -> FrameContext:
        """Contexto para evaluar ubicaciones: el marco 0 ve todos los registros."""
        if frame is None or frame.index == 0:
            regs = {index: self.cpu.read_register(index) for index in range(32)}
            cfa = frame.cfa if frame is not None else self.unwinder.current_cfa(self.cpu)
            return FrameContext(self.cpu.pc, cfa, regs)
        return FrameContext(frame.site, frame.cfa, dict(frame.regs))

    def locals_of(self, frame: Frame | None = None) -> tuple[VariableInfo, ...]:
        context = self.frame_context(frame)
        return tuple(
            self.formatter.variable(
                decl.name, decl.ctype, self.variables.storage(decl, context), context.regs
            )
            for decl in self.variables.locals_at(context.pc)
        )

    def global_variables(self) -> tuple[VariableInfo, ...]:
        return tuple(
            self.formatter.variable(decl.name, decl.ctype, self.variables.storage(decl, None), {})
            for decl in self.variables.globals
        )

    def _name_address(self, address: int) -> str | None:
        """Variable (local del marco actual o global) que ocupa `address`."""
        try:
            context = self.frame_context()
            for decl in self.variables.locals_at(context.pc):
                storage = self.variables.storage(decl, context)
                if storage is None or storage.address is None:
                    continue
                offset = address - storage.address
                if 0 <= offset < max(decl.ctype.size, 1):
                    return decl.name if offset == 0 else f"{decl.name}+{offset}"
        except Exception:
            return None
        return self.describe_address(address) if self.image.function_at(address) is None else None

    def describe_address(self, address: int) -> str | None:
        """Nombre de lo que hay en una dirección: función, variable global o elemento."""
        if self.image.function_at(address) is not None:
            return self.image.describe(address)
        for decl in self.variables.globals:
            storage = self.variables.storage(decl, None)
            if storage is None or storage.address is None:
                continue
            offset = address - storage.address
            if 0 <= offset < max(decl.ctype.size, 1):
                if offset == 0:
                    return decl.name
                element = decl.ctype.target
                if decl.ctype.kind == "array" and element is not None and element.size:
                    index, rest = divmod(offset, element.size)
                    return f"{decl.name}[{index}]" + (f"+{rest}" if rest else "")
                return f"{decl.name}+{offset}"
        return None

    # ----------------------------------------------------------------- pila

    def stack_slots(
        self, frames: list[Frame] | None = None, max_words: int = 96, below: int = 4
    ) -> list[StackSlot]:
        """Palabras de la pila desde un poco por debajo de sp, rotuladas por marco."""
        frames = self.backtrace() if frames is None else frames
        sram = self.cpu.memory
        sp = self.cpu.sp & ~3
        start = max(sp - 4 * below, sram.sram_base)
        top = min(sp + 4 * max_words, sram.sram_end)
        # Límites de cada marco: [sp del marco, cfa) y lo que guardó.
        bounds: list[tuple[int, int, int, str]] = []
        notes: dict[int, list[str]] = {}
        locals_in_stack: list[tuple[int, VariableDecl]] = []
        pointers: list[tuple[int, str]] = []
        for frame in frames:
            label = (
                _("interrupción IRQ {line}", line=frame.irq_line)
                if frame.irq_line is not None
                else frame.function or self.image.describe(frame.pc)
            )
            low = frame.regs.get(2, sp)
            if frame.isr_frame is not None:
                high = frame.isr_frame + ISR_FRAME_SIZE
                self._note(
                    notes, frame.isr_frame, _("IRQ {line}: pc interrumpido", line=frame.irq_line)
                )
                for slot, register in enumerate(ISR_SAVED_REGS, start=1):
                    self._note(
                        notes,
                        frame.isr_frame + 4 * slot,
                        _("IRQ: {register} guardado", register=ABI_NAMES[register]),
                    )
                for padding in range(frame.isr_frame + 4 * (len(ISR_SAVED_REGS) + 1), high, 4):
                    self._note(notes, padding, _("IRQ: relleno (alineación a 16)"))
                bounds.append((frame.index, frame.isr_frame, high, label))
                continue
            high = frame.cfa if frame.cfa is not None else top
            bounds.append((frame.index, low, high, label))
            for address, register in frame.saved_slots.items():
                note = _("{register} guardado", register=ABI_NAMES[register])
                if register == 1:
                    value = self.cpu.read_word(address)
                    if value is not None:
                        note += f" → {self.image.describe(value)}"
                self._note(notes, address, note)
            if frame.function is None:
                continue
            context = self.frame_context(frame)
            for decl in self.variables.locals_at(frame.site):
                storage = self.variables.storage(decl, context)
                if storage is not None and storage.address is not None:
                    locals_in_stack.append((storage.address, decl))
                    if decl.ctype.kind == "pointer" and decl.ctype.size == 4:
                        pointers.append((storage.address, decl.name))
                    else:
                        self._note(notes, storage.address & ~3, decl.name)
                    for extra in range(4, (decl.ctype.size + 3) & ~3, 4):
                        self._note(notes, (storage.address & ~3) + extra, f"{decl.name} (cont.)")
        # Los punteros de la pila dicen a qué apuntan: otra variable de la pila, una global, una
        # función o NULL (Ola 42: las flechas de bishop, en la pila del emulador).
        for address, name in pointers:
            value = self.cpu.read_word(address)
            if value is None:
                self._note(notes, address & ~3, name)
                continue
            target = (
                "NULL"
                if value == 0
                else self._name_in(value, locals_in_stack)
                or self.describe_address(value)
                or f"0x{value:08x}"
            )
            self._note(notes, address & ~3, f"{name} → {target}")
        data = self.cpu.read_memory(start, top - start) or b""
        slots = []
        for offset in range(0, len(data), 4):
            address = start + offset
            owner = next(
                ((i, label) for i, low, high, label in bounds if low <= address < high), None
            )
            slots.append(
                StackSlot(
                    address,
                    int.from_bytes(data[offset : offset + 4], "little"),
                    owner[0] if owner and address >= sp else None,
                    owner[1] if owner and address >= sp else None,
                    ", ".join(notes.get(address, [])) or None,
                )
            )
            if bounds and address >= bounds[-1][2] - 4:
                break  # hasta el último marco conocido
        return slots

    @staticmethod
    def _name_in(address: int, declared: list[tuple[int, VariableDecl]]) -> str | None:
        """La variable (o el elemento, o el campo por desplazamiento) de `declared` en `address`."""
        for start, decl in declared:
            offset = address - start
            if 0 <= offset < max(decl.ctype.size, 1):
                if offset == 0:
                    return decl.name
                element = decl.ctype.target
                if decl.ctype.kind == "array" and element is not None and element.size:
                    index, rest = divmod(offset, element.size)
                    return f"{decl.name}[{index}]" + (f"+{rest}" if rest else "")
                return f"{decl.name}+{offset}"
        return None

    @staticmethod
    def _note(notes: dict[int, list[str]], address: int, text: str) -> None:
        entries = notes.setdefault(address, [])
        if text not in entries:
            entries.append(text)

    # ----------------------------------------------------------- watchpoints

    @property
    def watchpoints(self) -> tuple[Watchpoint, ...]:
        return tuple(self._watches.values())

    def evaluator(self, frame: Frame | None = None) -> Evaluator:
        context = self.frame_context(frame)
        return Evaluator(self.variables, self.cpu.read_memory, context, context.pc)

    def evaluate(self, expression: str) -> str:
        """Valor de una expresión C en el marco actual, formateado."""
        try:
            evaluator = self.evaluator()
            value = evaluator.evaluate(expression)
            if value.address is not None:
                return self.formatter.variable(
                    expression, value.ctype, Storage(value.address), {}
                ).value
            return str(evaluator.load(value))
        except ExpressionError as exc:
            raise DebuggerError(str(exc)) from exc

    def resolve_address(self, where: str) -> int:
        """Dirección a partir de un número, un símbolo o una expresión C.

        `results` o `triangulo.color` dan la dirección de la variable; `&x`, `p` o
        `0x20000000` dan el valor numérico (un puntero apunta a donde indica).
        """
        text = where.strip()
        symbol = self.image.symbol_address(text)
        try:
            evaluator = self.evaluator()
            value = evaluator.evaluate(text)
        except ExpressionError as exc:
            if symbol is not None:
                return symbol
            raise DebuggerError(str(exc)) from exc
        if value.address is not None and value.ctype.kind in ("array", "struct", "union"):
            return value.address
        if value.address is not None and value.ctype.kind != "pointer":
            return value.address
        return evaluator.load(value) & 0xFFFF_FFFF

    def global_labels(self, start: int, end: int) -> tuple[tuple[int, str], ...]:
        """Globales que empiezan dentro de [start, end), para rotular un volcado."""
        labels = []
        for decl in self.variables.globals:
            storage = self.variables.storage(decl, None)
            address = storage.address if storage is not None else None
            if address is not None and start <= address < end:
                labels.append((address, decl.name))
        return tuple(sorted(labels))

    def add_watchpoint(self, expression: str) -> Watchpoint:
        expression = expression.strip()
        try:
            evaluator = self.evaluator()
            value = evaluator.evaluate(expression)
        except ExpressionError as exc:
            raise DebuggerError(str(exc)) from exc
        if value.address is None:
            raise DebuggerError(
                _(
                    "{expression} no es una variable en memoria: no se puede vigilar",
                    expression=repr(expression),
                )
            )
        size = value.ctype.size
        if size <= 0:
            raise DebuggerError(
                _("{expression} no tiene tamaño conocido", expression=repr(expression))
            )
        try:
            watch_id = self.cpu.add_watch(value.address, size)
        except ValueError as exc:
            raise DebuggerError(f"{expression}: {exc}") from exc
        scope_cfa = scope_function = None
        if evaluator.used_locals:
            frames = self.backtrace()
            if frames:
                scope_cfa, scope_function = frames[0].cfa, frames[0].function
        watch = Watchpoint(
            watch_id, expression, value.address, value.ctype, scope_cfa, scope_function
        )
        self._watches[watch_id] = watch
        return watch

    def remove_watchpoint(self, expression: str) -> bool:
        for watch in list(self._watches.values()):
            if watch.expression == expression.strip():
                self.cpu.remove_watch(watch.watch_id)
                del self._watches[watch.watch_id]
                return True
        return False

    def toggle_watchpoint(self, expression: str) -> bool:
        """Pone o quita un watchpoint. Devuelve True si quedó puesto."""
        if self.remove_watchpoint(expression):
            return False
        self.add_watchpoint(expression)
        return True

    def _prune_watchpoints(self) -> list[str]:
        """Quita los watchpoints de locales cuya función ya terminó."""
        scoped = [w for w in self._watches.values() if w.scope_cfa is not None]
        if not scoped:
            return []
        alive = {(frame.cfa, frame.function) for frame in self.backtrace()}
        removed = []
        for watch in scoped:
            if (watch.scope_cfa, watch.scope_function) not in alive:
                self.cpu.remove_watch(watch.watch_id)
                del self._watches[watch.watch_id]
                removed.append(watch.expression)
        return removed

    def _describe_watch_hit(self, stop: StopInfo) -> StopInfo:
        hit = stop.watch
        if hit is None:
            return stop
        watch = self._watches.get(hit.watch_id)
        if watch is None:
            return stop
        ctype = watch.ctype
        if ctype.kind in ("base", "pointer", "enum") and ctype.size <= 8:
            change = (
                f"{self.formatter.scalar(ctype, hit.old)} → {self.formatter.scalar(ctype, hit.new)}"
            )
        else:
            change = _("cambió su contenido")
        location = self.lines.lookup(hit.pc)
        where = (
            _(
                " (escrito en {file}:{line})",
                file=Path(location.file).name,
                line=location.line,
            )
            if location
            else ""
        )
        return replace(stop, message=f"watchpoint {watch.expression}: {change}{where}")

    # ------------------------------------------------------------- ejecución

    def _run(
        self, predicate: Callable[[int], bool], addresses: frozenset[int] | None = None
    ) -> StopInfo:
        """Ejecuta hasta que `predicate(pc)` se cumpla (o un breakpoint, trampa, etc.).

        `addresses`: si se indica, el predicado sólo puede cumplirse en esas
        direcciones y la CPU corre en modo rápido.
        """
        stop = self._run_raw(predicate, addresses)
        stop = self._describe_watch_hit(stop)
        if self._breakpoint_note and stop.reason is StopReason.BREAK and not stop.message:
            stop = replace(stop, message=self._breakpoint_note)
        removed = self._prune_watchpoints()
        if removed and stop.reason is StopReason.BREAK:
            note = _(
                "watchpoint eliminado al salir de su función: {names}", names=", ".join(removed)
            )
            stop = replace(stop, message=f"{stop.message}; {note}" if stop.message else note)
        return stop

    def _run_raw(
        self, predicate: Callable[[int], bool], addresses: frozenset[int] | None
    ) -> StopInfo:
        breakpoints = self._active
        cpu = self.cpu
        start_pc = cpu.pc
        start_count = cpu.instructions

        def check(pc: int) -> bool:
            # No volver a detenerse en el breakpoint desde el que se reanuda: la
            # primera instrucción se evalúa (Step Over detecta llamadas) pero no
            # detiene. Se decide por el contador y no por el PC para que un
            # `j .` (salto a sí mismo) no quede eximido para siempre.
            if pc == start_pc and cpu.instructions == start_count:
                predicate(pc)
                return False
            return (pc in breakpoints and self._breakpoint_fires(pc)) or predicate(pc)

        self._breakpoint_note = None
        cpu.stop_check = check
        cpu.stop_addresses = None if addresses is None else frozenset(breakpoints) | addresses
        try:
            return cpu.run()
        finally:
            cpu.stop_check = None
            cpu.stop_addresses = None

    def continue_(self) -> StopInfo:
        return self._run(lambda pc: False, frozenset())

    def run_to(self, address: int) -> StopInfo:
        return self._run(lambda pc: pc == address, frozenset({address}))

    def run_to_line(self, line: int, source_file: str | None = None) -> StopInfo:
        """Ejecuta hasta la línea indicada (o la siguiente con código) sin dejar breakpoint.

        Los breakpoints del camino detienen antes, como en cualquier Continue.
        """
        return self.run_to(self.resolve_line(line, source_file)[2])

    def run_to_main(self) -> StopInfo | None:
        """Ejecuta el arranque (crt0) y se detiene en la primera línea del cuerpo de main()."""
        main = self.image.symbol_address("main")
        if main is None:
            return None
        stop = self.run_to(main)
        if stop.reason is StopReason.BREAK and self.location() is not None:
            stop = self.step_into()  # saltea el prólogo (la línea de la llave de apertura)
        return stop

    def step_instruction(self) -> StopInfo:
        """Ejecuta exactamente una instrucción de máquina (si llega una IRQ, se entra a ella)."""
        cpu = self.cpu
        start = cpu.instructions
        return self._run(lambda pc: cpu.instructions > start)

    def step_into(self) -> StopInfo:
        """Ejecuta hasta llegar a otra línea de C (entrando en las funciones llamadas)."""
        pic = self.cpu.pic
        lookup = self.lines.lookup
        start = self.location()
        start_depth = pic.depth

        def reached_new_line(pc: int) -> bool:
            if pic.depth > start_depth:  # una IRQ empezó durante el paso
                return False
            location = lookup(pc)
            return location is not None and location != start

        return self._run(reached_new_line)

    def step_out(self) -> StopInfo:
        """Ejecuta hasta volver a la función llamadora (como `finish` de gdb).

        Se detiene en la dirección de retorno cuando sp vuelve al CFA del marco
        actual, así una llamada recursiva a la misma función no lo confunde.
        Dentro de una rutina de interrupción, sale hasta el código interrumpido.
        """
        frames = self.backtrace()
        if len(frames) < 2 or frames[0].cfa is None:
            raise DebuggerError(_("no hay una función llamadora a la que volver"))
        cpu = self.cpu
        function = frames[0].function or self.image.describe(frames[0].pc)
        if frames[1].irq_line is not None:
            pic = cpu.pic
            depth = pic.depth
            stop = self._run(lambda pc: pic.depth < depth)
            return self._with_message(
                stop, _("fin de la interrupción ({function})", function=function)
            )
        return_pc, cfa = frames[1].pc, frames[0].cfa
        stop = self._run(lambda pc: pc == return_pc and cpu.sp >= cfa, frozenset({return_pc}))
        if stop.reason is StopReason.BREAK and cpu.pc == return_pc:
            value = cpu.read_register(10)
            signed = value - (1 << 32) if value & 0x8000_0000 else value
            return self._with_message(
                stop,
                _(
                    "{function} devolvió a0 = {value} ({hex})",
                    function=function,
                    value=signed,
                    hex=f"0x{value:x}",
                ),
            )
        return stop

    @staticmethod
    def _with_message(stop: StopInfo, message: str) -> StopInfo:
        if stop.reason is not StopReason.BREAK:
            return stop
        return replace(stop, message=message)

    def step_over(self) -> StopInfo:
        """Como Step Into, pero las llamadas (jal/jalr a ra) se ejecutan completas.

        Ante una llamada se arma un breakpoint efímero en PC + 4 (+ 2 si es una
        comprimida), que sólo se
        considera alcanzado si sp volvió a su valor previo (así una llamada
        recursiva no lo dispara antes de tiempo).
        """
        cpu = self.cpu
        pic = cpu.pic
        lookup = self.lines.lookup
        call_sites = cpu.call_sites
        start = self.location()
        start_depth = pic.depth
        return_to: tuple[int, int] | None = None

        def reached_new_line(pc: int) -> bool:
            nonlocal return_to
            if pic.depth > start_depth:  # una IRQ empezó durante el paso
                return False
            if return_to is not None:
                if pc != return_to[0] or cpu.sp < return_to[1]:
                    return False
                return_to = None
            location = lookup(pc)
            if location is not None and location != start:
                return True
            size = call_sites.get(pc)
            if size is not None:  # la llamada vuelve a la instrucción siguiente
                return_to = (pc + size, cpu.sp)
            return False

        return self._run(reached_new_line)
