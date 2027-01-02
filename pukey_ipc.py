"""Synchronous UE4SS file bridge. GameJack seq and Lua state_seq are independent."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any


_CUPS = {"left": "left", "mid": "center", "center": "center", "right": "right"}
_PICKS = {"pick_cup": "select_glass", "bartender_pick_cup": "bartender_select_glass"}
_WAIT_FOR_UPDATE = {
    *_PICKS, "click_nav", "ui_back", "board_accept", "board_reroll", "dialogue_next",
    "open_game_menu", "open_help", "use_trick", "skip_trick", "cancel_trick", "search_interact",
    "set_setting", "settings_save", "settings_reset",
}
_CODES = {"illegal_action", "invalid_params", "stale_frame", "not_your_turn", "seat_invalid"}
_POLL_SECONDS = 0.02
_MAX_STATE_AGE = 20.0  # Heartbeat is 150 ms, but alt-tab/pause stalls it; 5s false-positived as disconnected.
Result = tuple[bool, str | None, str]
State = dict[str, Any]


def _read_bytes(path: Path) -> bytes:
    """Read a bridge file without blocking the Lua rename swap.

    CPython opens files without FILE_SHARE_DELETE on Windows, so while a
    poll holds state.json open the Lua bridge cannot rename it aside and
    the snapshot write fails with Permission denied (observed 85 times in
    one session, leaving stale frames). Open with full sharing instead.
    """
    if os.name != "nt":
        return path.read_bytes()
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    handle = kernel32.CreateFileW(
        str(path), 0x80000000, 0x7, None, 3, 0x80, None,  # GENERIC_READ, SHARE_R|W|DELETE, OPEN_EXISTING
    )
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), f"CreateFileW failed for {path}")
    try:
        chunks = []
        buffer = ctypes.create_string_buffer(65536)
        read = wintypes.DWORD(0)
        while kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
            if read.value == 0:
                break
            chunks.append(buffer.raw[: read.value])
        return b"".join(chunks)
    finally:
        kernel32.CloseHandle(handle)


def _record(path: Path, *, max_age: float | None = None) -> State | None:
    # During the Windows CRT rename fallback the old complete file may briefly
    # be the only one present. Retry the primary if the swap ended mid-read.
    for candidate in (path, path.with_name(path.name + ".previous"), path):
        try:
            if max_age is not None and time.time() - candidate.stat().st_mtime > max_age:
                continue
            raw = _read_bytes(candidate)
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (ValueError, OSError):
            continue
    return None


def decision_state(state: State | None) -> State:
    """Ignore the heartbeat and diagnostics when checking for a real transition."""
    return {
        key: value for key, value in (state or {}).items()
        if key not in ("seq", "state_seq") and not key.startswith("debug_")
    }


class FileIPCBackend:
    _locks: dict[str, object] = {}

    def __init__(self, ipc_dir: Path) -> None:
        self.ipc_dir = Path(ipc_dir)
        self._acquire_ipc_lock()
        self.state_path = self.ipc_dir / "state.json"
        self.cmd_path = self.ipc_dir / "cmd.json"
        self.ack_path = self.ipc_dir / "ack.json"
        self.settled_state: State | None = None
        self._seen_seq = 0

    def _acquire_ipc_lock(self) -> None:
        """Refuse a second suite process on the same IPC directory.

        Two suites (different ports, same ipc dir) would overwrite each
        other's cmd.json and fight over the seat. Same-process backends
        (room recycle) share the lock via the class registry.
        """
        key = str(self.ipc_dir.resolve()).lower()
        if key in FileIPCBackend._locks:
            return
        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.ipc_dir / ".suite.lock", "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError(
                f"Another GameJack suite already owns IPC dir {self.ipc_dir}"
            ) from exc
        FileIPCBackend._locks[key] = handle

    def close(self) -> None:
        key = str(self.ipc_dir.resolve()).lower()
        handle = FileIPCBackend._locks.pop(key, None)
        if handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            handle.close()

    def read_state(self) -> State | None:
        state = _record(self.state_path, max_age=_MAX_STATE_AGE)
        if state is None or type(state.get("state_seq")) is not int or state["state_seq"] < 1:
            return None
        # The .previous fallback can resurrect an older snapshot while the
        # primary is mid-swap; never let the frame sequence go backwards.
        # The bridge seeds state_seq from the previous file on restart, so
        # monotonicity holds across game restarts too.
        if state["state_seq"] < self._seen_seq:
            return None
        self._seen_seq = state["state_seq"]
        return state

    def send_command(
        self,
        action: str,
        params: State,
        timeout: float = 4.0,  # Leave room for the SDK client's default 5s action deadline.
        *,
        expected_state: State | None = None,
    ) -> Result:
        """Run one command under the room's action lock, including its publication barrier."""
        self.settled_state = None
        before = self.read_state()
        if before is None:
            return False, "stale_frame", "No recent Lua state with state_seq. Check the installed Mod."
        if expected_state is not None and decision_state(expected_state) != decision_state(before):
            return False, "stale_frame", "The game changed before command delivery."

        if action in _PICKS:
            cup = params.get("cup")
            if not isinstance(cup, str) or cup not in _CUPS:
                return False, "invalid_params", "cup must be left, mid/center, or right"
            params = {"slot": _CUPS[cup]}

        cmd_id = uuid.uuid4().hex
        deadline = time.monotonic() + timeout
        payload = {
            "cmd_id": cmd_id,
            "action": _PICKS.get(action, action),
            "params": params,
            "expected_state_seq": before["state_seq"],
            "expected_mode": before.get("mode"),
            # Lua os.time() has whole-second precision. Round down so a late
            # command cannot outlive the Python deadline by part of a second.
            "expires_at": int(time.time() + timeout),
        }
        if isinstance(before.get("ui"), dict):
            payload["expected_ui"] = before["ui"]

        tmp = self.ipc_dir / f"cmd-{cmd_id}.tmp"
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")
            # Lua may briefly hold cmd.json open while claiming it; a
            # sharing violation here is transient, not an illegal action.
            replace_deadline = time.monotonic() + 1.0
            while True:
                try:
                    os.replace(tmp, self.cmd_path)
                    break
                except PermissionError:
                    if time.monotonic() >= replace_deadline:
                        raise
                    time.sleep(_POLL_SECONDS)
            return self._wait_for_state(cmd_id, action, before, deadline)
        except OSError as exc:
            return False, "illegal_action", f"IPC write failed: {exc}"
        finally:
            # The game may have exited before consuming the command. Lua also
            # rejects late commands and commands from a previous game session.
            try:
                tmp.unlink(missing_ok=True)
                if self.cmd_path.exists() and (_record(self.cmd_path) or {}).get("cmd_id") == cmd_id:
                    self.cmd_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _wait_for_state(self, cmd_id: str, action: str, before: State, deadline: float) -> Result:
        target = None
        transition_deadline = deadline
        while time.monotonic() < deadline:
            if target is None:
                ack = _record(self.ack_path)
                if not ack or ack.get("cmd_id") != cmd_id:
                    time.sleep(_POLL_SECONDS)
                    continue
                if ack.get("ok") is not True:
                    code = ack.get("error")
                    if not isinstance(code, str) or code not in _CODES:
                        code = "illegal_action"
                    return False, code, str(ack.get("detail") or "Lua rejected the command.")
                target = ack.get("state_seq")
                if type(target) is not int or target <= before["state_seq"]:
                    return False, "illegal_action", "Missing or non-advancing ack.state_seq."
                # Some UI clicks are accepted without any visible transition.
                # A cup selection, however, must never settle on the old table.
                if action not in _PICKS:
                    transition_deadline = time.monotonic() + 1.2

            state = self.read_state()
            if state is not None and state["state_seq"] >= target:
                if (action not in _WAIT_FOR_UPDATE or decision_state(before) != decision_state(state)
                        or (action not in _PICKS and time.monotonic() >= transition_deadline)):
                    # Use this exact snapshot for both the ack and all views.
                    self.settled_state = state
                    return True, None, ""
            time.sleep(_POLL_SECONDS)

        pending = "Lua ack" if target is None else f"updated state.json (state_seq >= {target})"
        return False, "illegal_action", f"Timed out waiting for {pending} after {action}."
