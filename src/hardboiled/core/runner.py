"""Hilo de trabajo que ejecuta la CPU emulada y habla con la UI sólo por colas.

Mientras la CPU corre (Continue o un step largo) el hilo no puede bloquearse
en `cmd_queue.get()`, así que la CPU consulta periódicamente `_poll()`: ahí se
aplican en vivo los comandos que no requieren detener la CPU (switches,
breakpoints) y se atienden Pause/Shutdown. Los comandos de ejecución que
llegan mientras la CPU corre se descartan; Reset y Reload se postergan hasta
que pare.

Con un `ProgramWatcher`, el hilo vigila el programa (también mientras corre):
si se recompila, lo recarga conservando breakpoints y watchpoints.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from collections.abc import Callable

from hardboiled.core.cpu import StopInfo, StopReason
from hardboiled.core.debugger import DebuggerError
from hardboiled.core.elf import ElfLoadError
from hardboiled.core.events import (
    CmdContinue,
    CmdDriveGpio,
    CmdExternalIrq,
    CmdKeyEvent,
    CmdPause,
    CmdPressButton,
    CmdProfile,
    CmdReadMemory,
    CmdReload,
    CmdReset,
    CmdRunToLine,
    CmdSelectFrame,
    CmdSetAdcInputs,
    CmdSetBreakpointCondition,
    CmdSetClock,
    CmdShutdown,
    CmdStepBack,
    CmdStepInstruction,
    CmdStepInto,
    CmdStepOut,
    CmdStepOver,
    CmdToggleAddressBreakpoint,
    CmdToggleBreakpoint,
    CmdToggleSwitch,
    CmdToggleWatchpoint,
    CmdTurnPotentiometer,
    CmdUartInput,
    CmdWebState,
    Command,
    ConditionInfo,
    DisasmLine,
    Event,
    EvtBreakpointsChanged,
    EvtClockChanged,
    EvtCpuProgress,
    EvtCpuRunning,
    EvtCpuSuspended,
    EvtFrameVariables,
    EvtHardwareUpdated,
    EvtMemoryDump,
    EvtMessage,
    EvtProfile,
    EvtProgramExited,
    EvtProgramLoaded,
    EvtTrap,
    EvtWarning,
    FrameInfo,
    WatchInfo,
)
from hardboiled.core.hints import hint_for
from hardboiled.core.machine import Machine, MachineSnapshot
from hardboiled.core.profile import build_profile
from hardboiled.core.session import BreakpointStore, apply_points, capture_points
from hardboiled.core.unwind import Frame
from hardboiled.hardware import ButtonBank, ExternalPeripheral, LedBar, SwitchBank
from hardboiled.hardware.panel import KeypadModel
from hardboiled.i18n import _
from hardboiled.watch import ProgramWatcher, WatchError

PROGRESS_INTERVAL = 0.2  # segundos entre EvtCpuProgress
DEFAULT_HISTORY = 200  # 200 instantáneas de 64 KB de SRAM: ~13 MB
WATCH_INTERVAL = 0.5  # segundos entre consultas al vigilante del programa


class RunnerThread(threading.Thread):
    def __init__(
        self,
        machine: Machine,
        cmd_queue: queue.Queue[Command],
        evt_queue: queue.Queue[Event],
        stop_at_main: bool = True,
        store: BreakpointStore | None = None,
        history_size: int = DEFAULT_HISTORY,
        watcher: ProgramWatcher | None = None,
    ) -> None:
        super().__init__(name="hardboiled-runner", daemon=True)
        self.machine = machine
        self.watcher = watcher
        self._last_watch = time.monotonic()
        self.store = store
        self.cmd_queue = cmd_queue
        self.evt_queue = evt_queue
        self.stop_at_main = stop_at_main
        self._deferred: deque[Command] = deque()
        self._known_watches: set[str] = set()
        self._web_keys: dict[str, set[tuple[int, int]]] = {}
        self._run_started = self._last_progress = time.monotonic()
        self._run_start_count = 0
        # Instantáneas previas a cada comando de ejecución, para el paso atrás.
        self._history: deque[MachineSnapshot] = deque(maxlen=max(history_size, 0) or None)
        self._history_enabled = history_size > 0
        self._shutdown = False
        self._attach(machine)

    def _attach(self, machine: Machine) -> None:
        self.machine = machine
        machine.set_event_sink(self._emit)
        machine.cpu.poll = self._poll
        machine.cpu.interactive = True  # wfi puede esperar lo que escriba el usuario

    def _emit(self, event: Event) -> None:
        self.evt_queue.put(event)

    # ------------------------------------------------------------------ bucle

    def run(self) -> None:
        self._announce()
        self._warn_about_build()
        self._restore_breakpoints()
        self._boot()
        while not self._shutdown:
            if self._deferred:
                command = self._deferred.popleft()
            else:
                try:
                    timeout = WATCH_INTERVAL if self.watcher is not None else None
                    command = self.cmd_queue.get(timeout=timeout)
                except queue.Empty:
                    self._check_program()
                    continue
            self._dispatch(command)

    def _announce(self) -> None:
        machine = self.machine
        self._emit(EvtClockChanged(machine.cpu.clock_hz))
        self._emit(
            EvtProgramLoaded(
                elf_path=str(machine.image.path),
                board_name=machine.board.board.name,
                entry_point=machine.image.entry,
                source_files=machine.lines.user_files,
                peripherals=machine.peripheral_info(),
                memory=tuple(
                    (name, base, size)
                    for name, (base, size) in machine.board.memory.regions().items()
                ),
            )
        )

    def _warn_about_build(self) -> None:
        for message in self.machine.build_report.warnings():
            self._emit(EvtMessage(message))

    def _restore_breakpoints(self) -> None:
        if self.store is None:
            return
        debugger = self.machine.debugger
        failed = self.store.restore(debugger, warn=lambda text: self._emit(EvtMessage(text)))
        if failed:
            self._emit(
                EvtMessage(_("no se pudieron restaurar: {points}", points=", ".join(failed)))
            )
        if debugger.line_breakpoints or debugger.address_breakpoints or debugger.watchpoints:
            self._emit_breakpoints(persist=False)

    def _boot(self) -> None:
        for dev in self.machine.peripherals:
            if isinstance(dev, LedBar | SwitchBank):
                self._emit(EvtHardwareUpdated(dev.name, 0, dev.value))
            elif isinstance(dev, ButtonBank):
                self._emit(EvtHardwareUpdated(dev.name, 0, dev.state))
        if self.stop_at_main:
            self._emit(EvtCpuRunning())
            stop = self.machine.debugger.run_to_main()
            if stop is not None:
                self._report(stop, _("inicio de main()"))
                return
        self._suspended(_("reset"))

    def _dispatch(self, command: Command) -> None:
        debugger = self.machine.debugger
        match command:
            case CmdShutdown():
                self._shutdown = True
            case CmdStepInto():
                self._execute(debugger.step_into)
            case CmdStepOver():
                self._execute(debugger.step_over)
            case CmdContinue():
                self._execute(debugger.continue_)
            case CmdStepInstruction():
                self._execute(debugger.step_instruction)
            case CmdStepOut():
                if len(debugger.backtrace()) < 2:
                    self._emit(EvtMessage(_("no hay una función llamadora a la que volver")))
                else:
                    self._execute(debugger.step_out)
            case CmdRunToLine(line_number=line, source_file=source):
                try:
                    address = debugger.resolve_line(line, source)[2]
                except DebuggerError as exc:
                    self._emit(EvtMessage(str(exc)))
                else:
                    self._execute(lambda: debugger.run_to(address))
            case CmdStepBack():
                self._step_back()
            case CmdReset():
                self._history.clear()
                self.machine.reset()
                self._sync_web_keys()
                self._emit(EvtMessage(_("placa reiniciada")))
                self._boot()
            case CmdReload(elf_path=path):
                self._reload(path)
            case CmdPause():
                pass  # la CPU ya está detenida
            case CmdReadMemory(where=where, length=length):
                self._emit(memory_dump(self.machine, where, length))
            case CmdSelectFrame(index=index):
                frames = debugger.backtrace()
                if 0 <= index < len(frames):
                    frame = frames[index]
                    label = frame.function or self.machine.image.describe(frame.site)
                    locals_ = debugger.locals_of(frame) if frame.irq_line is None else ()
                    self._emit(EvtFrameVariables(index, label, locals_))
            case _:
                self._apply_live(command)

    def _apply_live(self, command: Command) -> None:
        debugger = self.machine.debugger
        try:
            match command:
                case CmdToggleBreakpoint(line_number=line, source_file=source):
                    debugger.toggle_line_breakpoint(line, source)
                case CmdToggleAddressBreakpoint(address=address):
                    debugger.toggle_address_breakpoint(address)
                case CmdToggleWatchpoint(expression=expression):
                    debugger.toggle_watchpoint(expression)
                case CmdSetBreakpointCondition(
                    line_number=line, source_file=source, condition=condition, hit_count=hits
                ):
                    debugger.set_condition(line, source, condition, hits)
                case CmdPressButton(pin_index=pin):
                    buttons = self.machine.buttons()
                    if buttons is None:
                        raise DebuggerError(_("la placa no tiene botones"))
                    buttons.press(pin)
                    self.machine.cpu.refresh_deadline()  # el botón se suelta solo
                    return
                case CmdSetClock(hz=hz):
                    self.machine.cpu.set_clock(hz)
                    self._emit(EvtClockChanged(hz))
                    return
                case CmdProfile():  # también mientras corre: mapa de calor en vivo
                    self._emit(profile_event(self.machine))
                    return
                case CmdUartInput(data=data):
                    uart = self.machine.uart()
                    if uart is None:
                        raise DebuggerError(_("la placa no tiene UART"))
                    uart.receive(data)
                    return
                case CmdToggleSwitch(pin_index=pin):
                    switches = self.machine.switches()
                    if switches is None:
                        raise DebuggerError(_("la placa no tiene switches"))
                    switches.toggle(pin)
                    self.machine.cpu.refresh_deadline()  # puede rebotar
                    return
                case CmdDriveGpio(pin_index=pin, device=device):
                    gpio = self.machine.gpio(device)
                    if gpio is None:
                        raise DebuggerError(_("la placa no tiene GPIO bidireccional"))
                    gpio.cycle_drive(pin)
                    self.machine.cpu.refresh_deadline()  # puede rebotar
                    return
                case CmdWebState(reply=reply):
                    if reply.empty():
                        reply.put_nowait(
                            {
                                "type": "STATE",
                                "cycle": self.machine.cpu.clock.cycles,
                                "clock_hz": self.machine.cpu.clock_hz,
                                "devices": {
                                    dev.name: dev.model.state()
                                    for dev in self.machine.peripherals
                                    if isinstance(dev, ExternalPeripheral) and dev.model is not None
                                },
                            }
                        )
                    return
                case CmdKeyEvent(device=device, row=row, col=col, pressed=pressed):
                    external = self.machine.external(device)
                    if external is not None:
                        external.key(row, col, pressed)
                        keys = self._web_keys.setdefault(device, set())
                        if pressed:
                            keys.add((row, col))
                        else:
                            keys.discard((row, col))
                    return
                case CmdSetAdcInputs(device=device, millivolts=values):
                    adc = self.machine.adc(device)
                    if adc is None or adc.channels < 3:
                        raise DebuggerError(_("la placa necesita un ADC de al menos tres canales"))
                    for channel, mv in enumerate(values):
                        adc.set_millivolts(channel, mv)
                    return
                case CmdExternalIrq(device=device, asserted=asserted):
                    external = self.machine.external(device)
                    if external is None:
                        raise DebuggerError(_("no existe el periférico externo"))
                    external.trigger_irq(asserted)
                    return
                case CmdTurnPotentiometer(channel=channel, percent=percent, device=device):
                    adc = self.machine.adc(device)
                    if adc is None:
                        raise DebuggerError(_("la placa no tiene ADC"))
                    adc.nudge(channel, percent)
                    return
                case _:
                    return
        except (DebuggerError, ValueError) as exc:
            self._emit(EvtMessage(str(exc)))
            return
        self._emit_breakpoints()

    def _sync_web_keys(self) -> None:
        """Los contactos del panel siguen a las pestañas durante reset, recarga y paso atrás."""
        for device, held in self._web_keys.items():
            external = self.machine.external(device)
            if external is None or not isinstance(external.model, KeypadModel):
                continue
            for row, col in external.model.pressed - held:
                external.key(row, col, False)
            for row, col in held - external.model.pressed:
                external.key(row, col, True)

    def _emit_breakpoints(self, *, persist: bool = True) -> None:
        debugger = self.machine.debugger
        watches = tuple(
            WatchInfo(w.expression, w.address, w.ctype.size, w.ctype.name)
            for w in debugger.watchpoints
        )
        self._known_watches = {w.expression for w in watches}
        if persist and self.store is not None:
            self.store.save(debugger)
        by_address = {address: key for key, address in debugger.line_breakpoint_addresses.items()}
        conditions = tuple(
            ConditionInfo(
                by_address[address][0] if address in by_address else None,
                by_address[address][1] if address in by_address else None,
                address,
                condition.expression,
                condition.hit_target,
                condition.hits,
            )
            for address, condition in debugger.conditions.items()
        )
        self._emit(
            EvtBreakpointsChanged(
                debugger.line_breakpoints, debugger.address_breakpoints, watches, conditions
            )
        )

    def _progress(self) -> None:
        """Informa el avance cada PROGRESS_INTERVAL segundos mientras la CPU corre."""
        now = time.monotonic()
        if now - self._last_progress < PROGRESS_INTERVAL:
            return
        cpu = self.machine.cpu
        elapsed = now - self._run_started
        executed = cpu.instructions - self._run_start_count
        pc = cpu.current_pc
        self._emit(
            EvtCpuProgress(
                pc,
                self.machine.debugger.function(pc),
                cpu.clock.cycles,
                cpu.instructions,
                executed / elapsed if elapsed > 0 else 0.0,
            )
        )
        self._last_progress = now

    def _poll(self) -> bool:
        """Llamado desde el hook de la CPU: True pide pausar la ejecución."""
        self._progress()
        if self._program_changed():
            # Se recompila y recarga con la CPU detenida (en el bucle principal).
            self._deferred.append(CmdReload(""))
            return True
        for warning in warning_events(self.machine):
            self._emit(warning)
        pause = False
        while True:
            try:
                command = self.cmd_queue.get_nowait()
            except queue.Empty:
                return pause
            match command:
                case CmdPause():
                    pause = True
                case CmdShutdown():
                    self._shutdown = True
                    pause = True
                case CmdReset() | CmdReload():
                    self._deferred.append(command)
                    pause = True
                case (
                    CmdStepInto()
                    | CmdStepOver()
                    | CmdContinue()
                    | CmdStepInstruction()
                    | CmdRunToLine()
                ):
                    pass  # ya está corriendo
                case _:
                    self._apply_live(command)

    # --------------------------------------------------------------- recarga

    def _program_changed(self) -> bool:
        if self.watcher is None:
            return False
        now = time.monotonic()
        if now - self._last_watch < WATCH_INTERVAL:
            return False
        self._last_watch = now
        return self.watcher.changed()

    def _check_program(self) -> None:
        if self._program_changed():
            self._reload("")

    def _reload(self, path: str) -> None:
        """Carga el programa nuevo (`path`, o el que dé el vigilante) en una placa igual."""
        if not path:
            if self.watcher is None:
                return
            if self.watcher.builds:
                self._emit(EvtMessage(_("cambió el código: recompilando…")))
            try:
                path = str(self.watcher.rebuild())
            except WatchError as exc:
                self._emit(EvtMessage(_("no se recargó: {error}", error=exc)))
                return
            if self.watcher.builds and path == str(self.machine.image.path):
                return  # cambió un directorio, pero se siguen usando las mismas dependencias
        old = self.machine
        try:
            new = Machine.from_elf(path, old.board)
        except (ElfLoadError, OSError) as exc:
            self._emit(EvtMessage(_("no se recargó {path}: {error}", path=path, error=exc)))
            return
        points = capture_points(old.debugger)
        new.cpu.set_clock(old.cpu.clock_hz)
        switches, new_switches = old.switches(), new.switches()
        if switches is not None and new_switches is not None:
            new_switches.set_value(switches.value)  # las entradas quedan como estaban
        old.cpu.poll = None
        self._attach(new)
        self._sync_web_keys()
        self._history.clear()
        failed = apply_points(new.debugger, points)
        self._announce()
        self._warn_about_build()
        self._emit_breakpoints()
        note = _("; no se pudieron reubicar: {points}", points=", ".join(failed)) if failed else ""
        self._emit(
            EvtMessage(
                _(
                    "programa recargado ({count} puntos conservados){note}",
                    count=len(points),
                    note=note,
                )
            )
        )
        self._boot()

    # -------------------------------------------------------------- ejecución

    def _step_back(self) -> None:
        if not self._history:
            self._emit(EvtMessage(_("no hay pasos anteriores para deshacer")))
            return
        self.machine.restore(self._history.pop())
        self._sync_web_keys()
        for dev in self.machine.peripherals:
            if isinstance(dev, LedBar | SwitchBank):
                self._emit(EvtHardwareUpdated(dev.name, 0, dev.value))
        remaining = len(self._history)
        self._suspended(
            _("paso atrás ({count} disponibles; la UART no se deshace)", count=remaining)
        )

    def _execute(self, operation: Callable[[], StopInfo]) -> None:
        cpu = self.machine.cpu
        if cpu.halted is not None:
            self._emit(
                EvtMessage(
                    _("{message}. Usá Reset para volver a empezar", message=cpu.halted.message)
                    + (_(" o F8 para volver atrás.") if self._history else ".")
                )
            )
            return
        if self._history_enabled:
            self._history.append(self.machine.snapshot())
        self._emit(EvtCpuRunning())
        self._run_started = self._last_progress = time.monotonic()
        self._run_start_count = cpu.instructions
        self._report(operation())
        debugger = self.machine.debugger
        current = {w.expression for w in debugger.watchpoints}
        # Watchpoints eliminados al salir de alcance o pasadas de breakpoints condicionales.
        if current != self._known_watches or debugger.conditions:
            self._emit_breakpoints()

    def _report(self, stop: StopInfo, reason: str | None = None) -> None:
        for warning in warning_events(self.machine):
            self._emit(warning)
        if stop.reason is StopReason.TRAP:
            self._emit(trap_event(self.machine, stop))
        elif stop.reason is StopReason.EXITED:
            self._emit(EvtProgramExited(stop.exit_code if stop.exit_code is not None else 0))
        elif stop.reason is StopReason.LIMIT:
            self._emit(
                EvtMessage(
                    _(
                        "{message}. F5 continúa otras {count} instrucciones.",
                        message=stop.message,
                        count=f"{self.machine.cpu.quota_step:,}",
                    )
                )
            )
        if reason is None:
            reason = stop.message or (
                _("breakpoint") if self.machine.debugger.is_breakpoint() else _("step")
            )
        self._suspended(reason)

    def _suspended(self, reason: str) -> None:
        self._emit(snapshot(self.machine, reason))


def snapshot(machine: Machine, reason: str = "") -> EvtCpuSuspended:
    cpu = machine.cpu
    pc = cpu.pc
    location = machine.debugger.location(pc)
    frames = machine.debugger.backtrace()
    registers = cpu.registers()
    return EvtCpuSuspended(
        pc=pc,
        source_file=location.file if location else None,
        source_line=location.line if location else None,
        registers=registers,
        cycle_count=cpu.clock.cycles,
        reason=reason,
        function=machine.debugger.function(pc),
        stack=cpu.stack_words(),
        frames=frame_infos(machine, frames),
        locals=machine.debugger.locals_of(frames[0] if frames else None),
        global_vars=machine.debugger.global_variables(),
        disassembly=disassembly_lines(machine, pc),
        register_symbols=register_symbols(machine, registers),
        stack_slots=tuple(machine.debugger.stack_slots(frames)),
        devices=tuple(
            (dev.name, tuple(state.items()))
            for dev in machine.peripherals
            if (state := dev.inspect())
        ),
    )


def register_symbols(machine: Machine, registers: dict[str, int]) -> dict[str, str]:
    """Nombra los registros que apuntan a código o a variables globales."""
    names = {}
    for key, value in registers.items():
        if key == "x0" or value < 0x1000:
            continue
        name = machine.debugger.describe_address(value)
        if name is not None:
            names[key] = name
    return names


def disassembly_lines(machine: Machine, pc: int) -> tuple[DisasmLine, ...]:
    lines = []
    for instruction in machine.debugger.disassemble_around(pc):
        location = machine.lines.lookup(instruction.address)
        width = instruction.size * 2
        lines.append(
            DisasmLine(
                instruction.address,
                f"{instruction.raw:0{width}x}",
                instruction.text,
                location.file if location else None,
                location.line if location else None,
            )
        )
    return tuple(lines)


def memory_dump(machine: Machine, where: str, length: int) -> EvtMemoryDump:
    debugger = machine.debugger
    length = max(16, min(length, 4096))
    try:
        address = debugger.resolve_address(where) & ~0xF
    except DebuggerError as exc:
        return EvtMemoryDump(where, 0, b"", str(exc))
    data = machine.cpu.read_memory(address, length)
    if data is None:
        region = (
            _("el espacio MMIO (leerlo tendría efectos)")
            if machine.cpu.is_mmio(address)
            else _("una zona sin memoria")
        )
        return EvtMemoryDump(
            where,
            address,
            b"",
            _("{address} está en {region}", address=f"0x{address:08x}", region=region),
        )
    labels = debugger.global_labels(address, address + length)
    return EvtMemoryDump(where, address, data, None, labels)


def warning_events(machine: Machine) -> list[EvtWarning]:
    """Avisos acumulados por la CPU, ubicados en el código."""
    events = []
    for diagnostic in machine.cpu.take_diagnostics():
        location = machine.debugger.location(diagnostic.pc)
        events.append(
            EvtWarning(
                diagnostic.kind,
                diagnostic.message,
                diagnostic.pc,
                machine.debugger.function(diagnostic.pc),
                location.file if location else None,
                location.line if location else None,
                hint_for(diagnostic.kind),
            )
        )
    return events


def profile_event(machine: Machine) -> EvtProfile:
    profile = build_profile(machine)
    return EvtProfile(
        profile.total,
        tuple((cost.file, cost.line, cost.count) for cost in profile.lines),
        tuple((cost.name, cost.count) for cost in profile.functions),
    )


def trap_event(machine: Machine, stop: StopInfo) -> EvtTrap:
    debugger = machine.debugger
    instruction = debugger.instruction_at(stop.pc)
    location = debugger.location(stop.pc)
    return EvtTrap(
        stop.message,
        stop.fault_address,
        stop.pc,
        instruction.text if instruction is not None else None,
        debugger.function(stop.pc) or machine.image.describe(stop.pc),
        location.file if location else None,
        location.line if location else None,
        stop.kind,
        hint_for(stop.kind),
    )


def frame_infos(machine: Machine, frames: list[Frame]) -> tuple[FrameInfo, ...]:
    infos = []
    for frame in frames:
        if frame.irq_line is not None:
            label = _("interrupción IRQ {line}", line=frame.irq_line)
        else:
            label = frame.function or machine.image.describe(frame.pc)
        location = frame.location
        infos.append(
            FrameInfo(
                frame.index,
                frame.pc,
                label,
                location.file if location else None,
                location.line if location else None,
                frame.irq_line,
            )
        )
    return tuple(infos)
