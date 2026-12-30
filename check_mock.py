"""Run the installed gj CLI against isolated, schema-checked mock servers."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import sys

from pukey_gj_server import make_server
from schema_checks import counts, failures, install_wire_checks


async def check(players: int) -> None:
    executable = "gj.exe" if os.name == "nt" else "gj"
    gj = Path(sys.executable).with_name(executable)
    if not gj.is_file():
        gj = shutil.which(executable)
        if not gj:
            raise RuntimeError("Install the pinned gamejack SDK before running check_mock.py")
    server = make_server(mock=True, port=0, players=players, spectator_token="")
    await server.start()
    try:
        args = ["check", f"ws://127.0.0.1:{server.bound_port}", "--players", str(players)]
        print("$ gj", *args, flush=True)
        proc = await asyncio.create_subprocess_exec(str(gj), *args)
        try:
            code = await asyncio.wait_for(proc.wait(), 60)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if code:
            raise RuntimeError(f"gj check exited with status {code}")
    finally:
        await server.stop()
    if failures:
        raise AssertionError(failures)


async def main() -> None:
    install_wire_checks()
    for players in (1, 2):
        await check(players)
    print("GameJack 1.0 schema checks:", dict(sorted(counts.items())))


if __name__ == "__main__":
    asyncio.run(main())
