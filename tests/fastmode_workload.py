"""Firmware y estímulos compartidos por las pruebas diferenciales y la medición."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from hardboiled.config import BoardConfig, BoardInfo
from hardboiled.core.cpu import INSN_WFI, StopInfo, StopReason
from hardboiled.core.machine import Machine
from hardboiled.hardware.timer import CTRL, Timer
from hardboiled.script import InputScript, ScriptPlayer, Step
from hardboiled.toolchain import BuildOptions, Compiler, build

type Isa = Literal["rv32i", "rv32ic"]

ISAS: tuple[Isa, ...] = ("rv32i", "rv32ic")
UART_WAKE_CYCLE = 5_000_000
SOURCE = Path(__file__).parent / "fixtures" / "hwloop.c"


def build_workload(directory: Path, isa: Isa, compiler: Compiler) -> Path:
    return build([SOURCE], directory / f"{isa}.elf", BuildOptions(march=isa), compiler).output


def run_mode(machine: Machine, *, per_instruction: bool) -> StopInfo:
    debugger = machine.debugger
    stop = debugger._run(lambda pc: False) if per_instruction else debugger.continue_()
    assert machine.cpu._stepping == per_instruction
    return stop


def at_wfi(elf: Path, isa: Isa, *, per_instruction: bool = False) -> tuple[Machine, Timer]:
    board = BoardConfig(board=BoardInfo(isa=isa, max_instructions=5_000_000))
    machine = Machine.from_elf(elf, board)
    (wfi,) = (pc for pc, _, word in machine.image.instructions() if word == INSN_WFI)
    if per_instruction:
        stop = machine.debugger._run(lambda pc: pc == wfi)
    else:
        stop = machine.debugger.run_to(wfi)
    assert stop.reason is StopReason.BREAK and stop.pc == wfi
    timer = next(device for device in machine.peripherals if isinstance(device, Timer))
    return machine, timer


def disable_timer(timer: Timer) -> None:
    timer.write(CTRL, 0, 0xFFFF_FFFF)


def schedule_inputs(
    machine: Machine, timer: Timer, offset: int | None, *, ticks: int = 3
) -> ScriptPlayer:
    if offset is None:
        disable_timer(timer)
        steps = [Step(cycle=UART_WAKE_CYCLE, switches=5, uart="xq")]
    else:
        expiry = timer.next_deadline()
        assert expiry is not None
        steps = [
            Step(cycle=expiry + offset, switches=5, press=[1], uart="x"),
            Step(cycle=expiry + (ticks - 1) * timer.reload + 5, uart="q"),
        ]
    player = ScriptPlayer(machine, InputScript(at=steps), None)
    machine.bus.add_source(player)
    return player
