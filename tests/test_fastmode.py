"""Modo rápido de la CPU (hooks por bloque): mismos resultados que paso a paso.

Continue, Run to y Step Out corren con hooks de bloque y hooks puntuales; para
comparar, `slow()` fuerza el hook por instrucción con una condición que nunca
se cumple.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path

import pytest

from hardboiled.config import BoardConfig, BoardInfo
from hardboiled.core.cpu import StopInfo, StopReason
from hardboiled.core.events import Event, EvtHardwareUpdated
from hardboiled.core.machine import Machine
from hardboiled.hardware import LedBar, SevenSegment, SwitchBank
from hardboiled.toolchain import select_compiler
from tests.conftest import FIXTURES, line_of
from tests.fastmode_workload import (
    ISAS,
    UART_WAKE_CYCLE,
    Isa,
    at_wfi,
    build_workload,
    run_mode,
    schedule_inputs,
)


@dataclass(frozen=True)
class Outcome:
    stop: StopInfo
    instructions: int
    cycles: int
    uart: bytes
    diagnostics: tuple[tuple[str, int], ...]


def machine_for(name: str, switches: int = 0, **board: object) -> Machine:
    info = BoardInfo.model_validate({"max_instructions": 2_000_000, **board})
    machine = Machine.from_elf(FIXTURES / f"{name}.elf", BoardConfig(board=info))
    bank = machine.switches()
    assert bank is not None
    bank.set_value(switches)
    return machine


def outcome(machine: Machine, stop: StopInfo) -> Outcome:
    uart = machine.uart()
    assert uart is not None
    cpu = machine.cpu
    return Outcome(
        stop,
        cpu.instructions,
        cpu.clock.cycles,
        bytes(uart.transmitted),
        tuple((d.kind, d.pc) for d in cpu.diagnostics),
    )


def fast(machine: Machine) -> Outcome:
    stop = machine.debugger.continue_()
    assert not machine.cpu._stepping
    return outcome(machine, stop)


def slow(machine: Machine) -> Outcome:
    stop = machine.debugger._run(lambda pc: False)  # sin direcciones: por instrucción
    assert machine.cpu._stepping
    return outcome(machine, stop)


@pytest.mark.parametrize(("name", "switches"), [("basic", 0), ("mmio", 5), ("types", 0)])
def test_programs_end_identically(name: str, switches: int) -> None:
    assert fast(machine_for(name, switches)) == slow(machine_for(name, switches))


@pytest.mark.parametrize("case", range(1, 13))
def test_every_trap_is_detected_at_the_same_place(case: int) -> None:
    quick, careful = fast(machine_for("traps", case)), slow(machine_for("traps", case))
    assert quick.stop.reason == careful.stop.reason
    assert quick.stop.kind == careful.stop.kind
    assert quick.stop.pc == careful.stop.pc
    assert quick.stop.fault_address == careful.stop.fault_address
    assert quick.diagnostics == careful.diagnostics
    assert quick.uart == careful.uart


def test_breakpoints_stop_at_the_same_instruction() -> None:
    quick, careful = machine_for("mmio", 1), machine_for("mmio", 1)
    for machine in (quick, careful):
        machine.debugger.toggle_line_breakpoint(line_of("mmio.c", "isr_body"), "mmio.c")
    hits = []
    for _ in range(3):
        a, b = fast(quick), slow(careful)
        assert a.stop.reason is StopReason.BREAK
        assert (a.stop.pc, a.instructions, a.uart) == (b.stop.pc, b.instructions, b.uart)
        hits.append(a.instructions)
    assert len(set(hits)) == 3


def test_run_to_and_step_out_use_fast_mode() -> None:
    machine = machine_for("basic")
    debugger = machine.debugger
    main = machine.image.symbol_address("main")
    assert main is not None
    debugger.run_to(main)
    assert not machine.cpu._stepping
    debugger.step_into()
    while debugger.location() is not None and debugger.backtrace()[0].function == "main":
        debugger.step_into()
    assert machine.cpu._stepping  # los pasos de línea van instrucción por instrucción
    stop = debugger.step_out()
    assert stop.reason is StopReason.BREAK and "devolvió" in stop.message
    assert not machine.cpu._stepping


def test_quota_and_uninitialized_reads_in_fast_mode() -> None:
    machine = machine_for("traps", 4, max_instructions=50_000)
    stop = machine.debugger.continue_()
    assert stop.reason is StopReason.LIMIT
    assert 50_000 <= machine.cpu.instructions < 50_100  # se controla por bloque
    machine = machine_for("traps", 12, uninitialized="break")
    stop = machine.debugger.continue_()
    assert stop.reason is StopReason.BREAK and "sin inicializar" in stop.message
    assert machine.debugger.location().line == line_of("traps.c", "uninit")  # type: ignore[union-attr]


@pytest.fixture(scope="module", params=ISAS)
def scripted_elf(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Isa]:
    if importlib.util.find_spec("ziglang") is None:
        pytest.skip("requiere el extra [zig]")
    isa: Isa = request.param
    return build_workload(tmp_path_factory.mktemp(isa), isa, select_compiler("zig")), isa


def run_scripted_case(
    elf: Path, isa: Isa, offset: int | None, *, stepping: bool
) -> tuple[Outcome, dict[str, dict[str, int]], dict[int, int]]:
    machine, timer = at_wfi(elf, isa, per_instruction=stepping)
    expiry = timer.next_deadline()
    assert expiry is not None
    player = schedule_inputs(machine, timer, offset)
    delivery: list[int] = []

    def observe(event: Event) -> None:
        if isinstance(event, EvtHardwareUpdated) and event.device_name == "switches":
            delivery.append(machine.cpu.clock.cycles)

    machine.set_event_sink(observe)
    stop = run_mode(machine, per_instruction=stepping)
    assert stop.reason is StopReason.EXITED and stop.pc == machine.image.symbol_address("_exit")
    assert stop.exit_code == (0 if offset is None else 1)
    result = outcome(machine, stop)
    assert result.uart == b"listo\nXfin\n"
    assert player.pending == 0
    if offset is None:
        assert delivery == [UART_WAKE_CYCLE]
        assert timer.expirations == 0
        assert result.instructions < 2000 and result.cycles >= UART_WAKE_CYCLE
    else:
        requested = expiry + offset
        # Un ciclo después del vencimiento el modo rápido ya está en el vector.
        # Atiende el estímulo al finalizar sus dos instrucciones (li y j).
        service_cycle = expiry + 2 if offset == 1 and not stepping else requested
        assert delivery == [service_cycle] and player.applied[0].cycle == service_cycle
        assert timer.expirations == 3
    mmio = {
        device.name: {"value": device.read(0)}
        if isinstance(device, LedBar | SevenSegment | SwitchBank)
        else device.inspect()
        for device in machine.bus.devices
    }
    return result, mmio, machine.cpu.execution_counts()


@pytest.mark.parametrize("offset", [-1, 0, 1, None], ids=["antes", "junto", "despues", "wfi-uart"])
def test_scripted_irq_modes_agree(scripted_elf: tuple[Path, Isa], offset: int | None) -> None:
    elf, isa = scripted_elf
    block, block_mmio, block_profile = run_scripted_case(elf, isa, offset, stepping=False)
    step, step_mmio, step_profile = run_scripted_case(elf, isa, offset, stepping=True)
    assert block == step
    assert block_mmio == step_mmio
    assert block_mmio["leds"]["value"] == (5 if offset is None else 0x15)
    if offset is None:
        assert block_profile == step_profile
