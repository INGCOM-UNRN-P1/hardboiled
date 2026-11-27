"""Mide rendimiento headless y latencia de CmdPause con el firmware hwloop."""

from __future__ import annotations

import argparse
import json
import platform
import queue
import statistics
import tempfile
import time
from contextlib import nullcontext
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from hardboiled.core.cpu import StopReason
from hardboiled.core.events import (
    CmdContinue,
    CmdPause,
    CmdShutdown,
    Command,
    Event,
    EvtCpuProgress,
    EvtCpuSuspended,
)
from hardboiled.core.runner import RunnerThread
from hardboiled.i18n import _
from hardboiled.toolchain import compiler_version, select_compiler
from tests.fastmode_workload import (
    ISAS,
    Isa,
    at_wfi,
    build_workload,
    disable_timer,
    run_mode,
    schedule_inputs,
)


def headless(elf: Path, isa: Isa, offset: int | None, stepping: bool) -> tuple[int, int, float]:
    machine, timer = at_wfi(elf, isa)
    schedule_inputs(machine, timer, offset, ticks=64)
    cpu = machine.cpu
    initial_instructions, initial_cycles = cpu.instructions, cpu.clock.cycles
    start = time.perf_counter_ns()
    stop = run_mode(machine, per_instruction=stepping)
    elapsed = (time.perf_counter_ns() - start) / 1e9
    assert stop.reason is StopReason.EXITED
    return cpu.instructions - initial_instructions, cpu.clock.cycles - initial_cycles, elapsed


def wait_for[T: Event](events: queue.Queue[Event], kind: type[T]) -> T:
    deadline = time.monotonic() + 10
    while (remaining := deadline - time.monotonic()) > 0:
        event = events.get(timeout=remaining)
        if isinstance(event, kind):
            return event
    raise TimeoutError(f"no llegó {kind.__name__}")


def pause(elf: Path, isa: Isa, *, idle: bool, stepping: bool) -> float:
    machine, timer = at_wfi(elf, isa)
    if idle:
        disable_timer(timer)
    commands: queue.Queue[Command] = queue.Queue()
    events: queue.Queue[Event] = queue.Queue()
    runner = RunnerThread(machine, commands, events, stop_at_main=False, history_size=0)
    # CmdContinue usa el modo rápido. Para medir los hooks por instrucción se
    # fuerza el mismo predicado que en las pruebas, sin escribir una traza.
    with (
        patch.object(
            machine.debugger,
            "continue_",
            new=lambda: run_mode(machine, per_instruction=True),
        )
        if stepping
        else nullcontext()
    ):
        runner.start()
        try:
            wait_for(events, EvtCpuSuspended)
            commands.put(CmdContinue())
            wait_for(events, EvtCpuProgress)
            start = time.perf_counter_ns()
            commands.put(CmdPause())
            stopped = wait_for(events, EvtCpuSuspended)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            assert stopped.reason in {
                _("ejecución pausada"),
                _("ejecución pausada (esperando datos)"),
            }
            assert machine.cpu._stepping == stepping
            return elapsed
        finally:
            commands.put(CmdShutdown())
            runner.join(10)
            assert not runner.is_alive()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--cc", default="zig")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples debe ser positivo")
    compiler = select_compiler(args.cc)
    result = {
        "host": platform.platform(),
        "python": platform.python_version(),
        "unicorn": version("unicorn"),
        "compiler": {"name": compiler.description, "version": compiler_version(compiler)},
        "samples": args.samples,
        "headless": [],
        "pause": [],
    }
    headless_rows: list[dict[str, object]] = []
    pause_rows: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="hardboiled-bench-") as tmp:
        for isa in ISAS:
            elf = build_workload(Path(tmp), isa, compiler)
            for stepping in (False, True):
                mode = "instruction" if stepping else "block"
                for label, offset in (("timer", 0), ("wfi", None)):
                    headless(elf, isa, offset, stepping)  # calentamiento
                    samples = [headless(elf, isa, offset, stepping) for _ in range(args.samples)]
                    instructions, cycles, _ = samples[0]
                    assert all(row[:2] == (instructions, cycles) for row in samples)
                    headless_rows.append(
                        {
                            "isa": isa,
                            "mode": mode,
                            "case": label,
                            "instructions": instructions,
                            "cycles": cycles,
                            "instructions_per_second_median": round(
                                statistics.median(
                                    instructions / seconds for _, _, seconds in samples
                                )
                            ),
                        }
                    )
                    times = [
                        pause(elf, isa, idle=offset is None, stepping=stepping)
                        for _ in range(args.samples)
                    ]
                    pause_rows.append(
                        {
                            "isa": isa,
                            "mode": mode,
                            "case": label,
                            "ms_median": round(statistics.median(times), 3),
                            "ms_max": round(max(times), 3),
                        }
                    )
    result["headless"] = headless_rows
    result["pause"] = pause_rows
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
