"""Prueba el panel desde el intérprete aislado que instaló smoke_install.py."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

from websockets.asyncio.client import connect
from websockets.typing import Origin

import hardboiled
from hardboiled.cli import main
from hardboiled.core.events import CmdContinue
from hardboiled.ui.tui import HardboiledApp


def check_assets(url: str) -> None:
    fetch = build_opener(ProxyHandler({})).open
    for asset, mime, content in (
        ("", "text/html", b'src="/app.js"'),
        ("app.js", "text/javascript", b"KEY_EVENT"),
        ("style.css", "text/css", b".keypad"),
    ):
        with fetch(url + asset, timeout=5) as response:
            assert response.status == 200 and response.headers.get_content_type() == mime, asset
            assert content in response.read(), asset


async def check_panel(app: HardboiledApp) -> None:
    url = app.web_url
    assert url is not None and url.startswith("http://127.0.0.1:")
    async with app.run_test(size=(120, 40)):
        app.cmd_queue.put(CmdContinue())
        await asyncio.to_thread(check_assets, url)
        async with (
            asyncio.timeout(10),
            connect(url.replace("http:", "ws:") + "ws", origin=Origin(url[:-1]), proxy=None) as ws,
        ):
            hello = json.loads(await ws.recv())
            assert hello["type"] == "HELLO", hello
            assert {device["type"] for device in hello["peripherals"]} == {
                "keypad_4x4",
                "lcd_hd44780",
                "pwm_rgb",
            }, hello
            async for raw in ws:
                state = json.loads(raw)
                if state["type"] == "STATE":
                    lcd = state["devices"]["lcd"]
                    if lcd["display"] and bytes(lcd["cells"][0]).startswith(b"Hola hardboiled"):
                        return
    raise AssertionError("el LCD del firmware instalado quedó sin el saludo")


def run_without_terminal(app: HardboiledApp) -> None:
    try:
        asyncio.run(check_panel(app))
    finally:
        if app.worker is not None and app.worker.ident is not None:
            app.worker.join(5)
            assert not app.worker.is_alive()


if __name__ == "__main__":
    assert hardboiled.__file__ is not None
    assert Path(hardboiled.__file__).is_relative_to(sys.prefix), hardboiled.__file__
    with patch.object(HardboiledApp, "run", run_without_terminal):
        assert (
            main(
                [
                    "run",
                    "panel_web.elf",
                    "--board",
                    "panel_web.toml",
                    "--web",
                    "--web-port",
                    "0",
                    "--no-stop-at-main",
                ]
            )
            == 0
        )
    print("panel instalado verificado")
