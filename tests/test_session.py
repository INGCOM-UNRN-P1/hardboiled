"""Breakpoints persistentes entre sesiones."""

from __future__ import annotations

import json
import queue
import shutil
from pathlib import Path

import pytest

from hardboiled.core.events import (
    CmdShutdown,
    Command,
    Event,
    EvtBreakpointsChanged,
    EvtCpuSuspended,
    EvtMessage,
)
from hardboiled.core.machine import Machine
from hardboiled.core.runner import RunnerThread
from hardboiled.core.session import BreakpointStore
from tests.conftest import FIXTURES, line_of


def copy_program(tmp_path: Path) -> Path:
    for name in ("basic.c", "basic.elf"):
        shutil.copy(FIXTURES / name, tmp_path / name)
    return tmp_path / "basic.elf"


def test_save_and_restore(tmp_path: Path) -> None:
    project = tmp_path / "original"
    project.mkdir()
    elf = copy_program(project)
    store = BreakpointStore.for_program(elf)
    machine = Machine.from_elf(elf)
    debugger = machine.debugger
    debugger.toggle_line_breakpoint(line_of("basic.c", "square_body"), "basic.c")
    debugger.set_condition(line_of("basic.c", "sum_call"), "basic.c", "i == 2", 1)
    debugger.toggle_address_breakpoint(0x10000)
    debugger.run_to_main()
    debugger.add_watchpoint("results[1]")
    store.save(debugger)

    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert store.path == project / ".hardboiled" / "basic.breakpoints.json"
    assert {p["file"] for p in data["points"] if p["kind"] == "line"} == {"basic.c"}

    moved = tmp_path / "movido"
    project.rename(moved)
    fresh = Machine.from_elf(moved / elf.name).debugger
    assert BreakpointStore.for_program(moved / elf.name).restore(fresh) == []
    assert fresh.line_breakpoints == {
        (str((moved / "basic.c").resolve()), line) for _, line in debugger.line_breakpoints
    }
    assert fresh.address_breakpoints == {0x10000}
    assert [c.expression for c in fresh.conditions.values()] == ["i == 2"]
    assert [c.hit_target for c in fresh.conditions.values()] == [1]
    assert [w.expression for w in fresh.watchpoints] == ["results[1]"]


def test_restore_reports_points_that_no_longer_exist(tmp_path: Path) -> None:
    elf = copy_program(tmp_path)
    store = BreakpointStore.for_program(elf)
    store.path.parent.mkdir()
    store.path.write_text(
        json.dumps(
            {
                "version": 1,
                "points": [
                    {"kind": "line", "file": "basic.c", "line": 10_000},
                    {"kind": "watch", "expression": "variable_borrada"},
                    {"kind": "watch", "expression": "results[08]"},
                ],
            }
        ),
        encoding="utf-8",
    )
    failed = store.restore(Machine.from_elf(elf).debugger)
    assert failed == ["basic.c:10000", "variable_borrada", "results[08]"]


@pytest.mark.parametrize(
    ("content", "warning", "addresses"),
    [
        (b'{"version":1,"points":[', "archivo de breakpoints dañado", set()),
        (b"[]", "archivo de breakpoints dañado", set()),
        (b"\xff", "archivo de breakpoints dañado", set()),
        (b'{"version":true,"points":[]}', "archivo de breakpoints dañado", set()),
        (b'{"version":1,"points":{}}', "archivo de breakpoints dañado", set()),
        (b'{"version":99,"points":[]}', "versión de breakpoints no compatible", set()),
        (
            b'{"version":1,"points":[{"kind":"address","address":65536},'
            b'{"kind":"address","address":true},{"kind":"line","line":"1","file":[]},'
            b'{"kind":"watch","expression":[]},{"kind":"otro"},null]}',
            "entradas de breakpoint inválidas descartadas: 5",
            {0x10000},
        ),
    ],
)
def test_runner_recovers_with_a_warning(
    tmp_path: Path, content: bytes, warning: str, addresses: set[int]
) -> None:
    elf = copy_program(tmp_path)
    store = BreakpointStore.for_program(elf)
    store.path.parent.mkdir()
    store.path.write_bytes(content)
    commands: queue.Queue[Command] = queue.Queue()
    events: queue.Queue[Event] = queue.Queue()
    machine = Machine.from_elf(elf)
    runner = RunnerThread(machine, commands, events, store=store)
    seen = []
    runner.start()
    try:
        while not isinstance(event := events.get(timeout=10), EvtCpuSuspended):
            seen.append(event)
        assert any(isinstance(event, EvtMessage) and warning in event.text for event in seen)
        assert machine.debugger.address_breakpoints == addresses
        if addresses:
            changed = next(event for event in seen if isinstance(event, EvtBreakpointsChanged))
            assert changed.addresses == addresses
        assert store.path.read_bytes() == content
    finally:
        commands.put(CmdShutdown())
        runner.join(timeout=10)
    assert not runner.is_alive()


def test_save_preserves_unknown_version(tmp_path: Path) -> None:
    elf = copy_program(tmp_path)
    store = BreakpointStore.for_program(elf)
    store.path.parent.mkdir()
    content = b'{"version": 2, "points": [], "other": "data"}\n'
    store.path.write_bytes(content)
    debugger = Machine.from_elf(elf).debugger
    debugger.toggle_address_breakpoint(0x10000)
    store.save(debugger)
    assert store.path.read_bytes() == content


def test_failed_replace_leaves_previous_breakpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elf = copy_program(tmp_path)
    store = BreakpointStore.for_program(elf)
    debugger = Machine.from_elf(elf).debugger
    debugger.toggle_address_breakpoint(0x10000)
    store.save(debugger)
    content = store.path.read_bytes()
    debugger.toggle_address_breakpoint(0x10004)

    def fail_replace(source: Path, target: Path) -> Path:
        assert source.parent == target.parent == store.path.parent
        assert source != target
        assert target.read_bytes() == content
        points = json.loads(source.read_text(encoding="utf-8"))["points"]
        assert [point["address"] for point in points] == [0x10000, 0x10004]
        raise PermissionError("reemplazo denegado")

    monkeypatch.setattr(Path, "replace", fail_replace)
    store.save(debugger)
    assert store.path.read_bytes() == content
    assert list(store.path.parent.iterdir()) == [store.path]


def test_local_watchpoints_are_not_saved(tmp_path: Path) -> None:
    elf = copy_program(tmp_path)
    machine = Machine.from_elf(elf)
    debugger = machine.debugger
    debugger.toggle_line_breakpoint(line_of("basic.c", "sum_first"), "basic.c")
    debugger.continue_()
    debugger.add_watchpoint("total")
    store = BreakpointStore.for_program(elf)
    store.save(debugger)
    kinds = [p["kind"] for p in json.loads(store.path.read_text(encoding="utf-8"))["points"]]
    assert kinds == ["line"]
