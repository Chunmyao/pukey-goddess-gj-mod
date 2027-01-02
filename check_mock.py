"""Run `gj check` against isolated 1-actor and 2-actor mock servers."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

from pukey_gj_server import make_server


async def check(actors: int) -> None:
    executable = "gj.exe" if os.name == "nt" else "gj"
    gj = Path(sys.executable).with_name(executable)
    if not gj.is_file():
        gj = Path(shutil.which(executable) or "")
        if not gj.is_file():
            raise RuntimeError("Install the gamejack SDK before running check_mock.py")

    server = make_server(mock=True, port=0, players=actors, register_instance=False)
    bound = await server.start()
    try:
        args = ["check", f"ws://127.0.0.1:{bound}", "--actors", str(actors), "--check-leave"]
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


async def main() -> None:
    for actors in (1, 2):
        await check(actors)
    print("CHECK_MOCK PASSED (1P & 2P)")


if __name__ == "__main__":
    asyncio.run(main())
