"""GameJack 1.0 server for PUKEY GODDESS SHOT TRICK.

The SDK handles all protocol messages, idempotency, seats, visibility-aware
fanout and same-port HTTP. This module owns only the plugin's room lifecycle,
IPC change notifications, local configuration and additional HTTP guards.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import threading
from concurrent.futures import Future
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from gamejack import GameJackServer
from gamejack.protocol import ALLOWED_ERROR_RECOVERY, ALLOWED_THOUGHT_EXPOSURE
from gamejack.server import _http_resp, _is_loopback_host, _single_header

from mod_manager import find_ipc_dir
from pukey_game import MockStateBackend, PukeyGame
from pukey_ipc import FileIPCBackend


async def _on_loop(loop, coro):
    if loop is None or loop is asyncio.get_running_loop():
        return await coro
    try:
        pending = asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        coro.close()
        raise
    return await asyncio.wrap_future(pending)


def room_operation(method):
    """All SDK room state and its asyncio.Lock belong to the same loop."""
    @wraps(method)
    async def dispatch(self, *args, **kwargs):
        if self._room_loop is None:
            return await method(self, *args, **kwargs)

        async def run():
            async with self._dispatch_lock:
                return await method(self, *args, **kwargs)

        return await _on_loop(self._room_loop, run())
    return dispatch


class _Transport:
    """Run the SDK's socket operations on the owning network loop."""

    def __init__(self, ws, dispatch_lock):
        self._ws = ws
        self._loop = asyncio.get_running_loop()
        self._dispatch_lock = dispatch_lock
        self._processing = False

    def finish_message(self):
        if self._processing:
            self._processing = False
            self._dispatch_lock.release()

    async def recv(self):
        # The SDK releases its state lock *before* sending the ack and frames.
        # Serialize live dispatch through the end of that send, never while
        # waiting for the next message or handling transport-level pings.
        self.finish_message()
        raw = await _on_loop(self._loop, self._ws.recv())
        await self._dispatch_lock.acquire()
        self._processing = True
        return raw

    async def __aiter__(self):
        # The SDK catches ConnectionClosed from recv() for both roles.
        while True:
            yield await self.recv()

    async def send(self, data):
        return await _on_loop(self._loop, self._ws.send(data))

    async def close(self, **kwargs):
        return await _on_loop(self._loop, self._ws.close(**kwargs))


class PukeyGameJackServer(GameJackServer):
    """Extensions for features outside the SDK's optional WS reset.

    The SDK's private room/batch hooks are isolated here and pinned by
    requirements.txt. Never run player-controlled room management as an action.
    """

    _room_loop: asyncio.AbstractEventLoop | None = None
    _room_thread: threading.Thread | None = None
    _dispatch_lock: asyncio.Lock
    strict_isolation: bool = False

    async def _handle_client(self, ws):
        if self._room_loop is None:
            return await super()._handle_client(ws)
        transport = _Transport(ws, self._dispatch_lock)
        return await _on_loop(self._room_loop, self._room_client(transport))

    async def _room_client(self, transport):
        try:
            await super()._handle_client(transport)
        finally:
            transport.finish_message()

    async def _process_request(self, connection, request):
        # Apply these rules even to probes, upgrades and disabled routes.
        try:
            upgrade = _single_header(request.headers, "Upgrade")
            if upgrade is None:
                return _http_resp(400, "Bad Request", b"Duplicate Upgrade")
            origin = _single_header(request.headers, "Origin")
            if origin is None or (origin and (
                not origin.startswith("http://") or not _is_loopback_host(origin[7:])
            )):
                return _http_resp(403, "Forbidden", b"Invalid Origin")
            url = urlsplit(request.path)
            keys = parse_qsl(url.query, keep_blank_values=True)
            if any(k.lower() == "token" or k.lower().endswith("_token") for k, _ in keys):
                return _http_resp(403, "Forbidden", b"URL credentials are forbidden")
        except ValueError:
            return _http_resp(400, "Bad Request", b"Malformed request")
        # Handshakes and health probes don't touch the game. All paths still go
        # through the SDK's Host, Origin and authorization checks.
        if url.path == "/health" or upgrade.lower() == "websocket":
            return await super()._process_request(connection, request)
        return await _on_loop(self._room_loop, super()._process_request(connection, request))

    @room_operation
    async def configure(self, error_recovery: str, destructive_guard: bool) -> dict:
        if error_recovery not in ALLOWED_ERROR_RECOVERY or type(destructive_guard) is not bool:
            raise ValueError("Invalid recovery mode or menu guard")
        async with self._lock:
            self.error_recovery = error_recovery
            changed = self.game.destructive_guard != destructive_guard
            self.game.destructive_guard = destructive_guard
            self._game_cls.guard = destructive_guard
            batch = None
            if changed and self.game.phase == "playing":
                frames = {s: self.game.build_frame(s) for s in self.game.players}
                batch = self._build_push_batch(frames)
        if batch:
            await self._deliver_batch(*batch)
        return {"error_recovery": self.error_recovery, "destructive_guard": destructive_guard}

    @room_operation
    async def set_thought_policy(self, mode: str) -> bool:
        """Change visibility between player sessions, never during an in-flight decision."""
        if self.strict_isolation:
            raise PermissionError("严格隔离已锁定思考展示")
        if not isinstance(mode, str) or mode not in ALLOWED_THOUGHT_EXPOSURE:
            raise ValueError("无效的思考展示选项")
        async with self._lock:
            if mode == self.expose_thoughts:
                return False
            if self._connections:
                raise ValueError("请先停止内置 AI 并断开其他玩家，再切换思考展示")
            if mode == "restricted" and not self.spectator_token:
                raise ValueError("受限展示需要观战凭证，请启用 --allow-omniscient 或设置 GJ_SPECTATOR_TOKEN")
            # The SDK retains each seat's latest note even after disconnect.
            # A later public join must never inherit notes from a private run.
            self._last_thoughts.clear()
            self._last_intents.clear()
            self.expose_thoughts = mode
            return True

    @room_operation
    async def reset_room(self) -> dict:
        """Operator demo reset: replace room and credentials, retain online observers."""
        async with self._lock:
            if not self.game.mock:
                raise ValueError("Only demo rooms can be replaced.")
            old_players = list(self._connections.values())
            self._connections.clear()
            self._seat_to_token.clear()
            self._token_to_seat.clear()
            self._ack_cache.clear()
            self._last_frames.clear()
            self._last_thoughts.clear()
            self._last_intents.clear()
            self._empty_since = None
            self.game = self._game_cls()
            batch = self._build_push_batch({})
        await self._deliver_batch(*batch)
        await asyncio.gather(*(ws.close(code=4001, reason="room_reset") for ws in old_players),
                             return_exceptions=True)
        return {"ok": True, "phase": "waiting", "seq": 0}

    @room_operation
    async def disconnect_players(self) -> dict:
        """Disconnect active player connections and immediately free seats."""
        async with self._lock:
            old_players = list(self._connections.values())
            had_seats = bool(old_players or self._seat_to_token or self.game.players)
            self._connections.clear()
            self._token_to_seat.clear()
            self._seat_to_token.clear()
            self._ack_cache.clear()
            if self.game.phase == "waiting":
                self.game.players.clear()
                self.game._seqs.clear()
                self.game._last_actions.clear()
                self._empty_since = None
            elif self.game.is_full:
                self._empty_since = asyncio.get_running_loop().time() - (self.disconnect_timeout or 0.0) - 1.0
        if old_players:
            await asyncio.gather(
                *(asyncio.wait_for(ws.close(code=4002, reason="ai_stopped_by_operator"), timeout=1.0)
                  for ws in old_players),
                return_exceptions=True,
            )
        return {"ok": True, "disconnected": len(old_players), "released": had_seats}

    async def _watch_ipc(self):
        while True:
            await asyncio.sleep(0.15)
            async with self._dispatch_lock:
                async with self._lock:
                    if self.game.phase != "playing":
                        continue
                    frames = self.game.refresh()
                    if not frames:
                        continue
                    batch = self._build_push_batch(frames)
                await self._deliver_batch(*batch)

    async def _serve_room(self, ready, shutdown):
        self._dispatch_lock = asyncio.Lock()
        ready.set_result(asyncio.get_running_loop())
        watcher = asyncio.create_task(self._watch_ipc())
        try:
            await asyncio.wrap_future(shutdown)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

    async def start(self):
        if self.game.mock:
            return await super().start()
        if self._room_thread is not None:
            raise RuntimeError("IPC server already running")

        # GameJack 1.0 calls apply_action synchronously under its room lock.
        # Keep validation, IPC, ack caching, snapshots and fanout serialized
        # there, without stalling network I/O during Lua's publication barrier.
        ready = Future()
        self._shutdown = Future()

        def run_room():
            try:
                asyncio.run(self._serve_room(ready, self._shutdown))
            except BaseException as exc:
                if ready.done():
                    raise
                ready.set_exception(exc)

        worker = threading.Thread(target=run_room, name="GameJack-IPC")
        worker.start()
        self._room_thread = worker
        try:
            self._room_loop = await asyncio.shield(asyncio.wrap_future(ready))
            await super().start()
            flag = self.game.backend.ipc_dir / "enable_omniscient"
            if self.allow_omniscient:
                flag.parent.mkdir(parents=True, exist_ok=True)
                flag.write_text("1", encoding="ascii")
            else:
                flag.unlink(missing_ok=True)
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        started = self._ws_server is not None
        try:
            # Keep the room alive until the SDK has drained its handlers.
            await super().stop()
        finally:
            if self._room_thread is not None:
                worker, self._room_thread = self._room_thread, None
                self._shutdown.set_result(None)
                await asyncio.to_thread(worker.join)
                self._room_loop = None
                if started:
                    (self.game.backend.ipc_dir / "enable_omniscient").unlink(missing_ok=True)


def make_server(*, mock: bool = False, scenario: str = "duel", players: int = 1,
                host: str = "127.0.0.1", port: int | None = None, ipc_dir=None,
                error_recovery: str = "legal_list", destructive_guard: bool = True,
                spectator_token: str | None = None, allow_omniscient: bool | None = None,
                debug_token: str | None = None, allow_debug: bool = False,
                expose_thoughts: str = "off", strict_isolation: bool = False,
                disconnect_timeout: float = 60.0) -> PukeyGameJackServer:
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("This plugin only serves loopback addresses.")
    if players not in (1, 2) or scenario not in ("duel", "search"):
        raise ValueError("Expected 1 or 2 seats and a duel or search scenario.")
    if error_recovery not in ALLOWED_ERROR_RECOVERY or expose_thoughts not in ALLOWED_THOUGHT_EXPOSURE:
        raise ValueError("Invalid recovery mode or spectator policy.")
    if strict_isolation:
        spectator_token, allow_omniscient, expose_thoughts = "", False, "off"
    if spectator_token is None:
        spectator_token = os.getenv("GJ_SPECTATOR_TOKEN")
    spectator_token = (spectator_token or "").strip() or None
    if expose_thoughts == "restricted" and not spectator_token:
        raise ValueError("Restricted commentary requires a spectator token.")
    if allow_omniscient is None:
        allow_omniscient = bool(spectator_token)
    if allow_omniscient and not spectator_token:
        raise ValueError("Omniscient view requires an independent spectator token.")
    debug_token = (debug_token or os.getenv("GJ_DEBUG_TOKEN", "")).strip() or None
    if allow_debug and (not mock or not debug_token):
        raise ValueError("Debug state requires mock mode and a separate debug token.")
    if port is None:
        port = int(os.environ.get("GJ_PORT", "8767"))
    if not mock:
        ipc_dir = Path(ipc_dir or os.getenv("GJ_IPC_DIR") or find_ipc_dir())

    class ConfiguredGame(PukeyGame):
        # The SDK may recycle an abandoned room via self._game_cls().
        guard = destructive_guard

        def __init__(self):
            backend = MockStateBackend(players, scenario) if mock else FileIPCBackend(ipc_dir)
            super().__init__(backend, players, self.guard)

    server = PukeyGameJackServer(
        ConfiguredGame, host=host, port=port, error_recovery=error_recovery,
        spectator_token=spectator_token, allow_omniscient=allow_omniscient,
        allow_reset=mock, enable_http_data=True, allow_replay=mock,
        allow_debug=allow_debug, debug_token=debug_token,
        expose_thoughts=expose_thoughts, disconnect_timeout=disconnect_timeout,
    )
    server.strict_isolation = strict_isolation
    return server


async def _run(options):
    srv = make_server(**options)
    await srv.start()
    try:
        print(f"GameJack 1.0 {'MOCK' if srv.game.mock else 'IPC'} on {srv.host}:{srv.bound_port}", flush=True)
        await asyncio.Future()
    finally:
        await srv.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("GJ_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, help="Default: GJ_PORT or 8767")
    parser.add_argument("--ipc-dir", type=Path)
    parser.add_argument("--mock", action="store_true", default=os.getenv("GJ_MOCK") == "1")
    parser.add_argument("--scenario", choices=["duel", "search"], default=os.getenv("GJ_SCENARIO", "duel"))
    parser.add_argument("--players", type=int, choices=[1, 2], default=int(os.getenv("GJ_PLAYERS", "1")))
    parser.add_argument("--error-recovery", choices=sorted(ALLOWED_ERROR_RECOVERY),
                        default=os.getenv("GJ_ERROR_RECOVERY", "legal_list"))
    parser.add_argument("--spectator-token", help="Prefer GJ_SPECTATOR_TOKEN")
    parser.add_argument("--allow-omniscient", action="store_true", default=None)
    parser.add_argument("--allow-debug", action="store_true", default=os.getenv("GJ_ALLOW_DEBUG") == "1")
    parser.add_argument("--debug-token", help="Prefer GJ_DEBUG_TOKEN")
    parser.add_argument("--expose-thoughts", choices=sorted(ALLOWED_THOUGHT_EXPOSURE), default="off",
                        help="Show action notes to spectators (public includes unauthenticated observers)")
    parser.add_argument("--strict-isolation", action="store_true")
    options = vars(parser.parse_args())
    try:
        asyncio.run(_run(options))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
