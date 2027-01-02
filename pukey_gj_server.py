"""GameJack WebSocket adapter server for PUKEY GODDESS SHOT TRICK.

Runs `GameJackInHost` + `ThreadedAgentBackend` (loopback-only WS with
local auto-discovery) and bridges live state/commands via `FileIPCBackend`
or the deterministic offline `MockStateBackend`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from gamejack import AgentBackend, GameJackInHost, ThreadedAgentBackend

from mod_manager import find_ipc_dir, install_mod, launch_game
from pukey_game import MockStateBackend, PukeyGame
from pukey_ipc import FileIPCBackend

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_TICK_INTERVAL_S = 0.02
_IPC_REFRESH_INTERVAL_S = 0.15


class PukeyGameJackServer:
    """Thread-safe host runner keeping WebSocket I/O responsive during Lua IPC."""

    def __init__(
        self,
        game: PukeyGame,
        *,
        host: str = "127.0.0.1",
        port: int = 8767,
        register_instance: bool = True,
        game_id: str | None = None,
        registry_dir: Path | str | None = None,
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError("This plugin only serves loopback addresses.")
        self.game = game
        self.host = host
        self.port = int(port)
        self.bound_port: int | None = None
        self.gj_host = GameJackInHost()
        self.game.attach_gj(self.gj_host, allowed_backends="agent")

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._ticker_thread: threading.Thread | None = None

        self.bridge = ThreadedAgentBackend(
            AgentBackend(
                self.gj_host,
                game_name=self.game.game_name,
                game_version=self.game.game_version,
                bind_host=self.host,
                port=self.port,
                allow_spectators=True,
                on_message_enqueued=self._wake_event.set,
                register_instance=register_instance,
                game_id=game_id,
                runtime_mode="mock" if self.game.mock else "ipc",
                registry_dir=registry_dir,
            )
        )

    def _tick_loop(self) -> None:
        last_tick = time.monotonic()
        last_refresh = last_tick
        while not self._stop_event.is_set():
            self._wake_event.wait(timeout=_TICK_INTERVAL_S)
            self._wake_event.clear()
            now = time.monotonic()
            dt_ms = max(1, int((now - last_tick) * 1000))
            last_tick = now

            with self._lock:
                self.game.step_gj(self.gj_host, dt_ms=dt_ms)
                if not self.game.mock and (now - last_refresh) >= _IPC_REFRESH_INTERVAL_S:
                    self.game.refresh_gj(self.gj_host)
                    last_refresh = now
                self.bridge.flush_outbound()

    async def start(self) -> int:
        if self._ticker_thread is not None:
            raise RuntimeError("Server already running")
        self._stop_event.clear()
        self._wake_event.clear()
        try:
            self.bound_port = await asyncio.to_thread(self.bridge.start)
        except BaseException:
            self._close_backend()
            raise
        t = threading.Thread(target=self._tick_loop, name="pukey-gj-ticker", daemon=True)
        self._ticker_thread = t
        t.start()
        return self.bound_port

    def _close_backend(self) -> None:
        close_fn = getattr(self.game.backend, "close", None)
        if callable(close_fn):
            close_fn()

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        worker, self._ticker_thread = self._ticker_thread, None
        if worker is not None:
            await asyncio.to_thread(worker.join, 5.0)
        try:
            await asyncio.to_thread(self.bridge.stop)
        finally:
            self._close_backend()
            self.bound_port = None

    def configure(
        self,
        *,
        destructive_guard: bool | None = None,
        allow_external_links: bool | None = None,
    ) -> dict[str, Any]:
        """Update destructive / external-link UI button guards safely and emit fresh frames."""
        if destructive_guard is not None and not isinstance(destructive_guard, bool):
            raise ValueError("destructive_guard must be a boolean")
        if allow_external_links is not None and not isinstance(allow_external_links, bool):
            raise ValueError("allow_external_links must be a boolean")
        with self._lock:
            changed = False
            if destructive_guard is not None:
                changed = self.game.set_destructive_guard(self.gj_host, destructive_guard) or changed
            if allow_external_links is not None:
                changed = self.game.set_allow_external_links(self.gj_host, allow_external_links) or changed
            if changed:
                self.bridge.flush_outbound()
        return {
            "destructive_guard": self.game.destructive_guard,
            "allow_external_links": self.game.allow_external_links,
        }


def make_server(
    *,
    mock: bool = False,
    scenario: str = "duel",
    players: int = 1,
    host: str = "127.0.0.1",
    port: int | None = None,
    ipc_dir: Path | str | None = None,
    destructive_guard: bool = True,
    allow_external_links: bool = False,
    register_instance: bool = True,
    game_id: str | None = None,
    registry_dir: Path | str | None = None,
) -> PukeyGameJackServer:
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("This plugin only serves loopback addresses.")
    if players not in (1, 2) or scenario not in ("duel", "search"):
        raise ValueError("Expected 1 or 2 seats and a duel or search scenario.")
    if not mock and players != 1:
        raise ValueError("Live IPC mode currently supports only 1 player seat (player_1); use --mock for 2 seats.")
    if port is None:
        port = int(os.environ.get("GJ_PORT", "8767"))
    if game_id is None:
        game_id = os.getenv("GJ_GAME_ID", "pukey-goddess")

    if mock:
        backend: FileIPCBackend | MockStateBackend = MockStateBackend(players, scenario)
    else:
        resolved_ipc = Path(ipc_dir or os.getenv("GJ_IPC_DIR") or find_ipc_dir())
        backend = FileIPCBackend(resolved_ipc)

    game = PukeyGame(
        backend,
        players=players,
        destructive_guard=destructive_guard,
        allow_external_links=allow_external_links,
    )
    return PukeyGameJackServer(
        game,
        host=host,
        port=port,
        register_instance=register_instance,
        game_id=game_id,
        registry_dir=registry_dir,
    )


def _apply_control_command(srv: PukeyGameJackServer, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Apply a host-private control message (never exposed as an AI action)."""
    if not isinstance(msg, dict) or msg.get("cmd") != "configure":
        return None
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    kwargs: dict[str, Any] = {}
    if isinstance(params.get("allow_destructive"), bool):
        kwargs["destructive_guard"] = not params["allow_destructive"]
    elif isinstance(params.get("destructive_guard"), bool):
        kwargs["destructive_guard"] = params["destructive_guard"]
    if isinstance(params.get("allow_external_links"), bool):
        kwargs["allow_external_links"] = params["allow_external_links"]
    if not kwargs:
        return None
    return srv.configure(**kwargs)


def _start_stdin_control_thread(
    srv: PukeyGameJackServer,
    stop_event: threading.Event,
) -> threading.Thread | None:
    """Listen on stdin for Dock hot-swap JSON lines when GJ_DOCK_CONTROL=stdin."""
    if os.environ.get("GJ_DOCK_CONTROL") != "stdin":
        return None

    def _reader() -> None:
        stream = sys.stdin
        if stream is None:
            return
        while not stop_event.is_set():
            try:
                line = stream.readline()
            except Exception:
                break
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            try:
                res = _apply_control_command(srv, msg)
                if res is not None:
                    print(f"Control updated: {json.dumps(res, ensure_ascii=False)}", flush=True)
            except Exception as exc:
                print(f"Control error: {exc}", flush=True)

    t = threading.Thread(target=_reader, name="pukey-gj-control", daemon=True)
    t.start()
    return t


async def _run(args: argparse.Namespace) -> None:
    if args.launch_game and not args.mock:
        try:
            res = launch_game(auto_install=True)
            print(f"Game launch: {res}", flush=True)
        except Exception as exc:
            print(f"Game launch skipped: {exc}", flush=True)
    elif args.auto_install and not args.mock:
        try:
            res = install_mod()
            print(f"Mod check: {res}", flush=True)
        except Exception as exc:
            print(f"Mod auto-install skipped: {exc}", flush=True)

    srv = make_server(
        mock=args.mock,
        scenario=args.scenario,
        players=args.players,
        host=args.host,
        port=args.port,
        ipc_dir=args.ipc_dir,
        destructive_guard=not args.no_destructive_guard,
        allow_external_links=args.allow_external_links,
        register_instance=not args.no_register,
    )
    bound = await srv.start()
    ctrl_stop = threading.Event()
    _start_stdin_control_thread(srv, ctrl_stop)
    try:
        mode_label = "MOCK" if srv.game.mock else "IPC"
        print(f"GameJack {mode_label} on ws://{srv.host}:{bound}", flush=True)
        await asyncio.Future()
    finally:
        ctrl_stop.set()
        await srv.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("GJ_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=None, help="Default: GJ_PORT or 8767")
    parser.add_argument("--ipc-dir", type=Path, default=None)
    parser.add_argument("--mock", action="store_true", default=os.getenv("GJ_MOCK") == "1")
    parser.add_argument("--scenario", choices=["duel", "search"], default=os.getenv("GJ_SCENARIO", "duel"))
    parser.add_argument("--players", type=int, choices=[1, 2], default=int(os.getenv("GJ_PLAYERS", "1")))
    parser.add_argument("--no-destructive-guard", action="store_true")
    parser.add_argument("--allow-external-links", action="store_true")
    parser.add_argument(
        "--launch-game",
        action="store_true",
        help="Launch Steam game (and ensure mod installed) if not already running; ignored in --mock mode",
    )
    parser.add_argument("--auto-install", action="store_true")
    parser.add_argument("--no-register", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
