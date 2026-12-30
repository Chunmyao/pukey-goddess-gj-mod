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
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from gamejack import GameJackServer
from gamejack.protocol import ALLOWED_ERROR_RECOVERY
from gamejack.server import _http_resp, _is_loopback_host, _single_header

from mod_manager import find_ipc_dir
from pukey_game import MockStateBackend, PukeyGame
from pukey_ipc import FileIPCBackend


class PukeyGameJackServer(GameJackServer):
    """Extensions for features outside the SDK's optional WS reset.

    The SDK's private room/batch hooks are isolated here and pinned by
    requirements.txt. Never run player-controlled room management as an action.
    """

    _watcher: asyncio.Task | None = None

    async def _process_request(self, connection, request):
        # Apply these rules even to probes, upgrades and disabled routes.
        try:
            origin = _single_header(request.headers, "Origin")
            if origin is None or (origin and (
                not origin.startswith("http://") or not _is_loopback_host(origin[7:])
            )):
                return _http_resp(403, "Forbidden", b"Invalid Origin")
            keys = parse_qsl(urlsplit(request.path).query, keep_blank_values=True)
            if any(k.lower() == "token" or k.lower().endswith("_token") for k, _ in keys):
                return _http_resp(403, "Forbidden", b"URL credentials are forbidden")
        except ValueError:
            return _http_resp(400, "Bad Request", b"Malformed request")
        return await super()._process_request(connection, request)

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

    async def _watch_ipc(self):
        while True:
            await asyncio.sleep(0.15)
            async with self._lock:
                if self.game.phase != "playing":
                    continue
                frames = self.game.refresh()
                if not frames:
                    continue
                batch = self._build_push_batch(frames)
            await self._deliver_batch(*batch)

    async def start(self):
        await super().start()
        if not self.game.mock:
            try:
                flag = self.game.backend.ipc_dir / "enable_omniscient"
                if self.allow_omniscient:
                    flag.parent.mkdir(parents=True, exist_ok=True)
                    flag.write_text("1", encoding="ascii")
                else:
                    flag.unlink(missing_ok=True)
                self._watcher = asyncio.create_task(self._watch_ipc())
            except Exception:
                await super().stop()
                raise

    async def stop(self):
        if self._watcher:
            self._watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watcher
            self._watcher = None
            (self.game.backend.ipc_dir / "enable_omniscient").unlink(missing_ok=True)
        await super().stop()


def make_server(*, mock: bool = False, scenario: str = "duel", players: int = 1,
                host: str = "127.0.0.1", port: int | None = None, ipc_dir=None,
                error_recovery: str = "legal_list", destructive_guard: bool = True,
                spectator_token: str | None = None, allow_omniscient: bool | None = None,
                debug_token: str | None = None, allow_debug: bool = False,
                expose_thoughts: str = "off", disconnect_timeout: float = 60.0) -> PukeyGameJackServer:
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("This plugin only serves loopback addresses.")
    if players not in (1, 2) or scenario not in ("duel", "search"):
        raise ValueError("Expected 1 or 2 seats and a duel or search scenario.")
    if error_recovery not in ALLOWED_ERROR_RECOVERY or expose_thoughts not in ("off", "restricted"):
        raise ValueError("Invalid recovery mode or spectator policy.")
    if spectator_token is None:
        spectator_token = os.getenv("GJ_SPECTATOR_TOKEN")
    spectator_token = (spectator_token or "").strip() or None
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

    return PukeyGameJackServer(
        ConfiguredGame, host=host, port=port, error_recovery=error_recovery,
        spectator_token=spectator_token, allow_omniscient=allow_omniscient,
        allow_reset=mock, enable_http_data=True, allow_replay=mock,
        allow_debug=allow_debug, debug_token=debug_token,
        expose_thoughts=expose_thoughts, disconnect_timeout=disconnect_timeout,
    )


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
    parser.add_argument("--expose-thoughts", choices=["off", "restricted"], default="off")
    parser.add_argument("--strict-isolation", action="store_true")
    options = vars(parser.parse_args())
    if options.pop("strict_isolation"):
        options.update(allow_omniscient=False, spectator_token="", expose_thoughts="off")
    try:
        asyncio.run(_run(options))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
