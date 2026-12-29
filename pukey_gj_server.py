"""GameJack (GJ) v0.4 Server for PUKEY GODDESS SHOT TRICK.

Backward-compatible with v0.2/v0.3 clients (0.x family). Adds v0.4
`action_ack.settled_frame_id`, `action_ack.feedback`, and `get_asset` handling.

Supports:
- Stage 1 (default `--players 1`): Human seat (`player_1`) covering menus, dialogue,
  drinking duels, and 3D bar exploration hotspots (`search_mode`).
- Stage 2 (`--players 2`, dual-seat ready): Human seat (`player_1`) + Demon/Bartender
  seat (`player_2`) with strict symmetric view isolation and `not_your_turn` checks.

Usage:
    # Live game IPC mode (human player)
    python pukey_gj_server.py --port 8767

    # Offline mock mode (duel / search / 2-player)
    python pukey_gj_server.py --mock --players 1 --scenario duel --port 8767
    python pukey_gj_server.py --mock --players 1 --scenario search --port 8767
    python pukey_gj_server.py --mock --players 2 --scenario duel --port 8767
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import secrets
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import websockets
from websockets.datastructures import Headers
from websockets.http11 import Response

logging.basicConfig(
    level=logging.INFO,
    format="[pukey-gj] %(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pukey.gj")

def _default_ipc_dir() -> Path:
    try:
        import mod_manager

        detected = mod_manager.find_ipc_dir()
        if detected is not None:
            return detected
    except Exception:
        pass
    return Path(
        r"C:\Program Files\Steam\steamapps\common\PUKEY_GODDESS_SHOT_TRICK"
        r"\PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\ue4ss\Mods\GameJackBridge\ipc"
    )


DEFAULT_IPC_DIR = _default_ipc_dir()

PROTOCOL_VERSION = "0.4"
SEAT_PLAYER = "player_1"
SEAT_BARTENDER = "player_2"

# Exact mapping from EBCS_SearchModeInteractPointID (dump/Bacchus_enums.hpp).
SEARCH_POINT_NAMES: dict[int, str] = {
    1: "BarEntrance",
    2: "BackRoomDoor",
    3: "Gramophone",
    4: "GramophoneBox",
    5: "BookPile",
    6: "WallMirror",
    7: "PaintingRight",
    8: "PaintingLeft",
    9: "Armor",
    10: "CounterShelf",
    11: "FamWallet",
    12: "ToiletMirror",
    13: "Stool",
    14: "DoorToToilet",
    15: "DoorToBar",
    16: "KeyItemSpot00",
    17: "KeyItemSpot01",
    18: "SpecialPoint00",
    19: "ToiletPainting",
    20: "RabbitBarTable",
    21: "RabbitBox",
    22: "RabbitFamRoomSide",
    23: "RabbitUnderFamTable",
    24: "RabbitToilet",
    25: "RabbitTreasureBox",
    26: "FamRoomDoorInside",
    27: "FamRoomDocuments",
    28: "RabbitFamRoomChair",
    29: "FamRoomMemo",
    30: "RabbitArmorStool",
    31: "BarPainting",
    32: "FamRoomPainting",
    33: "ToiletPaintingDoorSide",
}
SEARCH_POINT_IDS: dict[str, int] = {name: pid for pid, name in SEARCH_POINT_NAMES.items()}
FAM_ROOM_POINT_IDS = {11, 23, 26, 27, 28, 29, 32}
TOILET_POINT_IDS = {12, 19, 24, 33}

FORBIDDEN_KEYS = {
    "seed",
    "thought",
    "omniscient_drink",
    "omniscient_soul_id",
    "bartender_drink",
}
FORBIDDEN_KEY_PREFIXES = ("omniscient_", "debug_", "_internal_")

RULES_SUMMARY_PLAYER = (
    "《酒鬼女神的酒诡》(GameJack v0.4) 简明规则（人类玩家位）：\n"
    "1. 每回合桌上有 3 杯酒，你与恶魔酒保轮流选杯喝酒；任一方酒精度达到或超过上限即吐/爆（Bust）。\n"
    "2. 洗牌前可看到 3 杯酒的组合（无序），可选择锁定(board_accept)或花金币重随(board_reroll)。\n"
    "3. 洗牌后未翻开的杯子对你隐藏，绝不剧透；可使用酒诡卡(use_trick)翻杯、回酒或干扰对手。\n"
    "4. 结算时恶魔先喝、你后喝；双方同时 Bust 为平局重赛。\n"
    "5. 3D 探索房间已抽象为地点列表，使用 search_interact(spot) 直接前往调查；菜单/对话用 click_nav 或 dialogue_next。"
)

RULES_SUMMARY_BARTENDER = (
    "《酒鬼女神的酒诡》(GameJack v0.4) 简明规则（恶魔酒保位 player_2）：\n"
    "1. 你是酒之恶魔 Femme Soule，目标是让玩家酒精度先达到或超过上限。\n"
    "2. 严格视角隔离：你无法看到玩家手牌，也无法看到仅对玩家翻开的杯子。\n"
    "3. 轮到你时使用 bartender_select_glass(slot) 选择尚未被拿走的酒杯。"
)


def _is_forbidden_key(key: str) -> bool:
    return key in FORBIDDEN_KEYS or key.startswith(FORBIDDEN_KEY_PREFIXES)


def _strip_forbidden_keys(obj: Any) -> Any:
    """Recursively strip any forbidden/internal keys before sending player or public frames."""
    if isinstance(obj, dict):
        return {k: _strip_forbidden_keys(v) for k, v in obj.items() if not _is_forbidden_key(str(k))}
    if isinstance(obj, list):
        return [_strip_forbidden_keys(item) for item in obj]
    return obj


def _sanitize_drink_for_view(drink_raw: Any) -> dict[str, Any] | None:
    """Strip zero/unset final_alcohol from drink objects to keep payload sparse."""
    if not isinstance(drink_raw, dict):
        return None
    out = dict(drink_raw)
    if not out.get("final_alcohol"):
        out.pop("final_alcohol", None)
    return out


def _sanitize_ui_for_view(
    ui_raw: Any,
    omniscient: bool,
    mode: str | None = None,
) -> dict[str, Any] | None:
    """Strip UE5 internal class_name metadata from world.ui for player and public views."""
    if not isinstance(ui_raw, dict):
        return None
    if omniscient:
        return ui_raw
    buttons_out: list[dict[str, Any]] = []
    for idx, b in enumerate(ui_raw.get("buttons") or []):
        if not isinstance(b, dict):
            continue
        item: dict[str, Any] = {
            "index": b.get("index", idx),
            "label": str(b.get("label") or ""),
        }
        # Sparse optional semantic states (omitted when default/absent).
        if b.get("enabled") is False:
            item["enabled"] = False
        if b.get("lock_reason"):
            item["lock_reason"] = str(b["lock_reason"])
        if b.get("selected") is True:
            item["selected"] = True
        if b.get("checked") is True:
            item["checked"] = True
        if b.get("destructive") is True:
            item["destructive"] = True
        if b.get("ready") is False:
            item["ready"] = False
        if b.get("cost") is not None and b.get("cost") != "":
            item["cost"] = b["cost"]
        buttons_out.append(item)
    kind = str(ui_raw.get("kind") or "")
    if mode == "board_reroll" and kind == "hand_choice":
        kind = "board_reroll"
    return {
        "kind": kind,
        "text": str(ui_raw.get("text") or ""),
        "buttons": buttons_out,
    }


def _is_v0_version(ver: Any) -> bool:
    if ver is None:
        return True
    if not isinstance(ver, str):
        return False
    parts = ver.strip().split(".")
    return len(parts) == 2 and parts[0] == "0" and parts[1].isdigit()


class MockStateBackend:
    """Deterministic offline mock supporting duel (1P/2P) and 3D exploration (search_mode)."""

    def __init__(self, players: int = 1, scenario: str = "duel") -> None:
        self.players = max(1, min(2, players))
        self.scenario = scenario
        self.seq = 1
        self.active_seat = SEAT_PLAYER
        self.mode = "search_mode" if scenario == "search" else "select_glass"
        self.player_alc = 4
        self.player_max = 15
        self.bartender_alc = 6
        self.bartender_max = 12
        self.coins = 120
        self.remaining_searches = 3
        self.max_searches = 3
        self.glasses = [
            {
                "slot": "left",
                "present": True,
                "selected_by": "none",
                "opened_to_player": True,
                "known_to_bartender": False,
                "multiplier": 1.0,
                "visible_drink": {
                    "drink_id": 10,
                    "name": "Hellmouth",
                    "alcohol": 1,
                    "final_alcohol": 1,
                    "tp": 1,
                    "is_special": False,
                },
                "bartender_drink": None,
                "omniscient_drink": {
                    "drink_id": 10,
                    "name": "Hellmouth",
                    "alcohol": 1,
                    "final_alcohol": 1,
                    "tp": 1,
                    "is_special": False,
                },
            },
            {
                "slot": "center",
                "present": True,
                "selected_by": "none",
                "opened_to_player": False,
                "known_to_bartender": True,
                "multiplier": 1.0,
                "visible_drink": None,
                "bartender_drink": {
                    "drink_id": 20,
                    "name": "Hellquila",
                    "alcohol": 5,
                    "final_alcohol": 5,
                    "tp": 1,
                    "is_special": False,
                },
                "omniscient_drink": {
                    "drink_id": 20,
                    "name": "Hellquila",
                    "alcohol": 5,
                    "final_alcohol": 5,
                    "tp": 1,
                    "is_special": False,
                },
            },
            {
                "slot": "right",
                "present": True,
                "selected_by": "none",
                "opened_to_player": False,
                "known_to_bartender": False,
                "multiplier": 1.0,
                "visible_drink": None,
                "bartender_drink": None,
                "omniscient_drink": {
                    "drink_id": 40,
                    "name": "Hellspirytus",
                    "alcohol": 9,
                    "final_alcohol": 9,
                    "tp": 2,
                    "is_special": False,
                },
            },
        ]
        self.search_spots = [
            {
                "point_id": 3,
                "label": "调查留声机",
                "interacted": False,
                "can_interact": True,
                "inside_fam_room": False,
                "focused": False,
                "omniscient_soul_id": "Soul_Greed_01",
            },
            {
                "point_id": 10,
                "label": "调查吧台酒架",
                "interacted": False,
                "can_interact": True,
                "inside_fam_room": False,
                "focused": False,
                "omniscient_soul_id": "Soul_Blessed",
            },
            {
                "point_id": 15,
                "label": "返回吧台门",
                "interacted": False,
                "can_interact": True,
                "inside_fam_room": False,
                "focused": False,
                "omniscient_soul_id": None,
            },
        ]

    def read_state(self) -> dict[str, Any]:
        in_search = self.scenario == "search"
        return {
            "seq": self.seq,
            "mode": self.mode,
            "active_seat": self.active_seat,
            "in_main_game": not in_search,
            "in_event": False,
            "is_challenge": False,
            "available_phase": 0 if in_search else 2,
            "is_shuffled": not in_search,
            "round": 1,
            "turn": 2,
            "coins": self.coins,
            "fam_rule_gauge": 1,
            "fam_rule_gauge_max": 3,
            "active_fam_rules": [],
            "dealt_drinks": []
            if in_search
            else [
                {"drink_id": 10, "name": "Hellmouth", "alcohol": 1},
                {"drink_id": 20, "name": "Hellquila", "alcohol": 5},
                {"drink_id": 40, "name": "Hellspirytus", "alcohol": 9},
            ],
            "player": {
                "alcohol": self.player_alc,
                "alcohol_max": self.player_max,
                "busted": False,
                "level": 1,
            },
            "bartender": {
                "alcohol": self.bartender_alc,
                "alcohol_max": self.bartender_max,
                "busted": False,
                "level": 1,
            },
            "glasses": [] if in_search else [dict(g) for g in self.glasses],
            "hand": [
                {
                    "index": 0,
                    "skill_id": 1,
                    "name": "Check",
                    "sealed": False,
                    "required_alcohol": 1,
                    "can_select": True,
                }
            ],
            "discard_mode": False,
            "search": {
                "active": in_search,
                "in_event": False,
                "is_lose_search": False,
                "remaining_searches": self.remaining_searches,
                "max_searches": self.max_searches,
                "spots": [dict(sp) for sp in self.search_spots] if in_search else [],
            },
            "dialogue": {"visible": False, "waiting_for_next": False, "text": ""},
            "ui": None,
            "selection_enabled": True,
        }

    async def send_command(self, action: str, params: dict[str, Any]) -> tuple[bool, str | None, str]:
        self.seq += 1
        if action == "select_glass":
            slot = params.get("slot")
            for g in self.glasses:
                if g["slot"] == slot and g["present"] and g["selected_by"] == "none":
                    g["selected_by"] = "player"
                    g["opened_to_player"] = True
                    g["visible_drink"] = g["omniscient_drink"]
                    self.player_alc += g["omniscient_drink"]["alcohol"]
                    if self.players == 2:
                        self.active_seat = SEAT_BARTENDER
                        self.mode = "bartender_select_glass"
                    return True, None, ""
            return False, "illegal_action", f"slot {slot!r} unavailable"

        if action == "bartender_select_glass":
            slot = params.get("slot")
            for g in self.glasses:
                if g["slot"] == slot and g["present"] and g["selected_by"] == "none":
                    g["selected_by"] = "bartender"
                    g["known_to_bartender"] = True
                    g["bartender_drink"] = g["omniscient_drink"]
                    self.bartender_alc += g["omniscient_drink"]["alcohol"]
                    self.active_seat = SEAT_PLAYER
                    self.mode = "select_glass"
                    return True, None, ""
            return False, "illegal_action", f"slot {slot!r} unavailable"

        if action == "search_interact":
            pid = params.get("point_id")
            for sp in self.search_spots:
                if sp["point_id"] == pid and sp["can_interact"]:
                    sp["interacted"] = True
                    sp["can_interact"] = False
                    if pid != 15 and self.remaining_searches > 0:
                        self.remaining_searches -= 1
                    return True, None, ""
            return False, "illegal_action", f"spot point_id={pid!r} unavailable"

        if action == "use_trick":
            for g in self.glasses:
                if not g["opened_to_player"]:
                    g["opened_to_player"] = True
                    g["visible_drink"] = g["omniscient_drink"]
                    return True, None, ""
            return True, None, ""

        if action == "skip_trick":
            self.mode = "select_glass"
            return True, None, ""

        return True, None, ""


class FileIPCBackend:
    """Reads state.json and sends cmd.json / waits ack.json against the UE4SS Lua mod."""

    def __init__(self, ipc_dir: Path) -> None:
        self.ipc_dir = ipc_dir
        self.state_path = ipc_dir / "state.json"
        self.cmd_tmp = ipc_dir / "cmd.tmp"
        self.cmd_path = ipc_dir / "cmd.json"
        self.ack_path = ipc_dir / "ack.json"
        self._last_state: dict[str, Any] | None = None

    def read_state(self) -> dict[str, Any] | None:
        if not self.state_path.exists():
            return self._last_state
        for _ in range(3):
            try:
                raw = self.state_path.read_text(encoding="utf-8")
                if not raw.strip():
                    continue
                data = json.loads(raw)
                if isinstance(data, dict):
                    self._last_state = data
                    return data
            except (OSError, json.JSONDecodeError):
                continue
        return self._last_state

    async def send_command(
        self,
        action: str,
        params: dict[str, Any],
        timeout: float = 5.0,
    ) -> tuple[bool, str | None, str]:
        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        cmd_id = f"cmd_{uuid.uuid4().hex[:12]}"
        payload = {"cmd_id": cmd_id, "action": action, "params": params}

        try:
            self.cmd_tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(self.cmd_tmp, self.cmd_path)
        except OSError as exc:
            return False, "illegal_action", f"Failed to write IPC command: {exc}"

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            await asyncio.sleep(0.05)
            if not self.ack_path.exists():
                continue
            try:
                raw = self.ack_path.read_text(encoding="utf-8")
                ack = json.loads(raw)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(ack, dict) and ack.get("cmd_id") == cmd_id:
                ok = bool(ack.get("ok"))
                err = ack.get("error")
                detail = str(ack.get("detail") or "")
                return ok, (str(err) if err else None), detail

        return False, "illegal_action", f"Timed out waiting for Lua ack ({action})"


def _spot_name(point_id: int) -> str:
    return SEARCH_POINT_NAMES.get(point_id, f"Spot_{point_id}")


def _spot_area(point_id: int, inside_fam_room: bool = False) -> str:
    if inside_fam_room or point_id in FAM_ROOM_POINT_IDS:
        return "fam_room"
    if point_id in TOILET_POINT_IDS:
        return "toilet"
    return "bar"


UI_MODES = {
    "boot_notice",
    "language_select",
    "difficulty_select",
    "credits_dialog",
    "settings_menu",
    "confirm_dialog",
    "tutorial_dialog",
    "item_get",
    "growth_screen",
    "soul_result",
    "soul_trick_result",
    "help_dialog",
    "choice_list",
    "coin_flip",
    "reward_accept",
    "tips_list",
    "trick_list",
    "status_check",
    "game_menu",
    "title_menu",
    "comic_event",
    "hand_choice",
    "menu",
}

BACKABLE_UI_MODES = {
    "credits_dialog",
    "settings_menu",
    "confirm_dialog",
    "difficulty_select",
    "status_check",
    "tips_list",
    "trick_list",
    "game_menu",
}


def _build_available_actions(raw: dict[str, Any], seat_id: str) -> list[dict[str, Any]]:
    mode = str(raw.get("mode") or "idle")
    active_seat = str(raw.get("active_seat") or SEAT_PLAYER)
    if seat_id != active_seat:
        return []

    actions: list[dict[str, Any]] = []

    # Bartender (demon) seat actions (Phase 3 ready).
    if seat_id == SEAT_BARTENDER:
        if mode == "bartender_select_glass":
            glasses = raw.get("glasses") if isinstance(raw.get("glasses"), list) else []
            slots = [
                str(g["slot"])
                for g in glasses
                if isinstance(g, dict) and g.get("present") and g.get("selected_by") == "none"
            ]
            if slots:
                actions.append(
                    {
                        "action": "bartender_select_glass",
                        "label": "恶魔选杯",
                        "desc": "以恶魔酒保身份从剩余未选杯子中选择一杯",
                        "params": {"slot": {"type": "enum", "values": slots}},
                    }
                )
        return actions

    # Human player seat actions (`player_1`).
    ui = raw.get("ui") if isinstance(raw.get("ui"), dict) else None
    buttons = ui.get("buttons") if (ui and isinstance(ui.get("buttons"), list)) else []

    if mode in UI_MODES:
        if mode == "comic_event":
            dlg = raw.get("dialogue") if isinstance(raw.get("dialogue"), dict) else {}
            if dlg.get("visible") and dlg.get("waiting_for_next") and str(dlg.get("text") or "").strip():
                actions.append(
                    {
                        "action": "dialogue_next",
                        "label": "继续对话",
                        "desc": "推进当前剧情对话到下一句",
                        "params": {},
                    }
                )
            else:
                actions.append(
                    {
                        "action": "wait",
                        "label": "等待演出",
                        "desc": "等待当前漫画/过场演出自动推进（不想跳过时使用）",
                        "params": {},
                    }
                )
        if buttons:
            enabled_buttons = [
                b for b in buttons
                if isinstance(b, dict) and isinstance(b.get("index"), int) and b.get("enabled", True) is not False
            ]
            indices = [int(b["index"]) for b in enabled_buttons]
            if indices:
                labels = ", ".join(
                    f"{b.get('index')}={b.get('label', '')}{' [危险]' if b.get('destructive') is True else ''}"
                    for b in enabled_buttons[:12]
                )
                actions.append(
                    {
                        "action": "click_nav",
                        "label": "点击菜单按钮",
                        "desc": f"点击当前界面的可用按钮（可选：{labels}）",
                        "params": {
                            "button_index": {
                                "type": "enum",
                                "values": indices,
                            } if len(indices) <= 20 else {
                                "type": "int",
                                "min": min(indices),
                                "max": max(indices),
                            }
                        },
                    }
                )
        if mode in BACKABLE_UI_MODES:
            actions.append(
                {
                    "action": "ui_back",
                    "label": "返回/取消",
                    "desc": "关闭或返回当前弹窗/子菜单",
                    "params": {},
                }
            )
        return actions

    if mode == "search_mode":
        search_raw = raw.get("search") if isinstance(raw.get("search"), dict) else {}
        spots_raw = search_raw.get("spots") if isinstance(search_raw.get("spots"), list) else []
        available_spots = [
            _spot_name(int(sp["point_id"]))
            for sp in spots_raw
            if isinstance(sp, dict) and isinstance(sp.get("point_id"), int) and sp.get("can_interact")
        ]
        if available_spots:
            actions.append(
                {
                    "action": "search_interact",
                    "label": "前往调查地点",
                    "desc": f"直接前往并调查目标地点（当前共 {len(available_spots)} 处可交互，区域与动作名见 world.search.spots）",
                    "params": {
                        "spot": {"type": "enum", "values": available_spots}
                    },
                }
            )
        if raw.get("can_open_game_menu") is True:
            actions.append(
                {
                    "action": "open_game_menu",
                    "label": "打开暂停菜单",
                    "desc": "打开 ESC 暂停菜单（查看状态、酒诡图鉴、设置、返回标题或退出游戏）",
                    "params": {},
                }
            )
        return actions

    if mode == "board_reroll":
        actions.append(
            {
                "action": "board_accept",
                "label": "锁定本轮三杯酒",
                "desc": "接受当前发出的 3 杯酒并进入洗牌",
                "params": {},
            }
        )
        actions.append(
            {
                "action": "board_reroll",
                "label": "重随换杯 (Change)",
                "desc": "放弃当前 3 杯酒并花金币重新发 3 杯（每次重随费用递增）",
                "params": {},
            }
        )
        return actions

    if mode == "trick_phase":
        hand = raw.get("hand") if isinstance(raw.get("hand"), list) else []
        player_alc = int((raw.get("player") or {}).get("alcohol") or 0)
        usable_cards = [
            c
            for c in hand
            if isinstance(c, dict)
            and not c.get("sealed")
            and c.get("can_select", True)
            and c.get("can_use", True)
            and int(c.get("required_alcohol") or 0) <= player_alc
        ]
        if usable_cards:
            usable = [int(c["index"]) for c in usable_cards]
            labels = ", ".join(
                f"{c.get('index')}={c.get('name', '?')}"
                + (f"({str(c['description'])[:36]})" if c.get("description") else "")
                for c in usable_cards
            )
            actions.append(
                {
                    "action": "use_trick",
                    "label": "使用酒诡卡",
                    "desc": f"打出手中指定下标的可用酒诡卡（可选：{labels}）",
                    "params": {
                        "index": {
                            "type": "enum",
                            "values": usable,
                        }
                    },
                }
            )
        actions.append(
            {
                "action": "skip_trick",
                "label": "跳过出卡进入选杯",
                "desc": "不使用酒诡卡（或结束出卡阶段），进入选杯阶段",
                "params": {},
            }
        )
        return actions

    if mode == "trick_target":
        glasses = raw.get("glasses") if isinstance(raw.get("glasses"), list) else []
        selectable_slots = [
            str(g["slot"])
            for g in glasses
            if isinstance(g, dict) and g.get("present")
        ]
        if selectable_slots:
            actions.append(
                {
                    "action": "select_glass",
                    "label": "选择技能目标酒杯",
                    "desc": "为当前发动的酒诡卡选择目标酒杯",
                    "params": {"slot": {"type": "enum", "values": selectable_slots}},
                }
            )
        if raw.get("trick_cancel_available") is True:
            actions.append(
                {
                    "action": "cancel_trick",
                    "label": "取消酒诡卡",
                    "desc": "取消当前正在选目标的酒诡卡，返回出卡阶段",
                    "params": {},
                }
            )
        return actions

    if mode == "select_glass":
        glasses = raw.get("glasses") if isinstance(raw.get("glasses"), list) else []
        selectable_slots = [
            str(g["slot"])
            for g in glasses
            if isinstance(g, dict) and g.get("present") and g.get("selected_by") == "none"
        ]
        if selectable_slots:
            actions.append(
                {
                    "action": "select_glass",
                    "label": "选择酒杯",
                    "desc": "从桌面上尚未被选中的杯子中选择一杯",
                    "params": {"slot": {"type": "enum", "values": selectable_slots}},
                }
            )
        return actions

    if mode == "discard":
        hand = raw.get("hand") if isinstance(raw.get("hand"), list) else []
        discard_info = raw.get("discard") if isinstance(raw.get("discard"), dict) else {}
        valid_cards = [c for c in hand if isinstance(c, dict) and isinstance(c.get("index"), int)]
        if valid_cards:
            idx_vals = [int(c["index"]) for c in valid_cards]
            sel_cnt = int(discard_info.get("selected_count") or 0)
            req_cnt = int(discard_info.get("required_count") or 0)
            labels = ", ".join(
                f"{c['index']}={c.get('name', '?')}{'[已选]' if c.get('discard_selected') else ''}"
                for c in valid_cards
            )
            actions.append(
                {
                    "action": "toggle_discard",
                    "label": "勾选/取消弃牌",
                    "desc": f"切换指定手牌的弃牌勾选状态（当前已选 {sel_cnt}/{req_cnt}；手牌：{labels}）",
                    "params": {"index": {"type": "enum", "values": idx_vals}},
                }
            )
        can_confirm = discard_info.get("can_confirm") if "can_confirm" in discard_info else True
        if can_confirm:
            actions.append(
                {
                    "action": "confirm_discard",
                    "label": "确认弃牌",
                    "desc": "确认当前选中的溢出弃牌",
                    "params": {},
                }
            )
        return actions

    if mode == "dialogue":
        actions.append(
            {
                "action": "dialogue_next",
                "label": "推进对话",
                "desc": "快进或继续当前剧情对话",
                "params": {},
            }
        )
        return actions

    if mode in ("duel_waiting", "idle"):
        actions.append(
            {
                "action": "wait",
                "label": "等待动画/结算",
                "desc": "当前正在播放动画或对手行动，阻塞等待至下一个可交互状态",
                "params": {},
            }
        )
        return actions

    return actions


def _build_frame(
    raw: dict[str, Any] | None,
    frame_id: int,
    *,
    seat_id: str = SEAT_PLAYER,
    ready: bool = True,
    spectator: bool = False,
    spectator_view: str = "public",
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    omniscient = spectator and spectator_view == "omniscient"
    is_bartender = (not spectator) and seat_id == SEAT_BARTENDER

    if raw is None or not ready:
        status_text = (
            "等待其他座位加入..." if (raw is not None and not ready) else "等待游戏桥接数据 (ipc/state.json 尚未生成)..."
        )
        frame: dict[str, Any] = {
            "type": "semantic_frame",
            "protocol": PROTOCOL_VERSION,
            "frame_id": frame_id,
            "summary_text": status_text,
            "self": {"id": "spectator" if spectator else seat_id, "private": {}, "public": {}},
            "world": {"status": "waiting", "mode": "waiting_players" if not ready else "disconnected"},
            "events": events or [{"urgency": "normal", "trust": "system", "text": status_text}],
            "available_actions": [],
        }
        if spectator:
            frame["spectator"] = True
            frame["spectator_view"] = spectator_view
        return frame

    mode = str(raw.get("mode") or "idle")
    active_seat = str(raw.get("active_seat") or SEAT_PLAYER)
    in_main = bool(raw.get("in_main_game"))
    player_raw = raw.get("player") if isinstance(raw.get("player"), dict) else {}
    bartender_raw = raw.get("bartender") if isinstance(raw.get("bartender"), dict) else {}
    glasses_raw = raw.get("glasses") if isinstance(raw.get("glasses"), list) else []
    hand_raw = raw.get("hand") if isinstance(raw.get("hand"), list) else []
    search_raw = raw.get("search") if isinstance(raw.get("search"), dict) else {}
    spots_raw = search_raw.get("spots") if isinstance(search_raw.get("spots"), list) else []

    # Strict seat-isolated glass visibility.
    glasses_view: list[dict[str, Any]] = []
    god_glasses: list[dict[str, Any]] = []
    for g in glasses_raw:
        if not isinstance(g, dict):
            continue
        opened_p = bool(g.get("opened_to_player"))
        known_b = bool(g.get("known_to_bartender"))
        if is_bartender:
            visible_flag = known_b
            visible_drink = _sanitize_drink_for_view(g.get("bartender_drink")) if known_b else None
        else:
            visible_flag = opened_p
            visible_drink = _sanitize_drink_for_view(g.get("visible_drink")) if opened_p else None

        glasses_view.append(
            {
                "slot": g.get("slot"),
                "present": bool(g.get("present")),
                "selected_by": g.get("selected_by", "none"),
                "known": visible_flag,
                "opened_to_player": opened_p if not is_bartender else None,
                "multiplier": g.get("multiplier", 1.0),
                "drink": visible_drink,
            }
        )
        if omniscient:
            god_glasses.append(
                {
                    "slot": g.get("slot"),
                    "present": bool(g.get("present")),
                    "opened_to_player": opened_p,
                    "known_to_bartender": known_b,
                    "true_drink": g.get("omniscient_drink"),
                }
            )

    # 3D exploration hotspots (strip omniscient_soul_id for player/public).
    search_spots_pub: list[dict[str, Any]] = []
    god_search_spots: list[dict[str, Any]] = []
    for sp in spots_raw:
        if not isinstance(sp, dict) or not isinstance(sp.get("point_id"), int):
            continue
        pid = int(sp["point_id"])
        sname = _spot_name(pid)
        inside_fam = bool(sp.get("inside_fam_room"))
        search_spots_pub.append(
            {
                "spot": sname,
                "area": _spot_area(pid, inside_fam),
                "point_id": pid,
                "label": sp.get("label") or sname,
                "interacted": bool(sp.get("interacted")),
                "can_interact": bool(sp.get("can_interact")),
                "inside_fam_room": inside_fam,
                "focused": bool(sp.get("focused")),
            }
        )
        if omniscient:
            god_search_spots.append(
                {
                    "spot": sname,
                    "point_id": pid,
                    "true_soul_id": sp.get("omniscient_soul_id"),
                }
            )

    if is_bartender:
        self_public: dict[str, Any] = {
            "alcohol": bartender_raw.get("alcohol", 0),
            "alcohol_max": bartender_raw.get("alcohol_max", 0),
            "busted": bool(bartender_raw.get("busted")),
            "level": bartender_raw.get("level", 1),
        }
        self_private: dict[str, Any] = {}
        opponents = [
            {
                "id": SEAT_PLAYER,
                "name": "Player",
                "alcohol": player_raw.get("alcohol", 0),
                "alcohol_max": player_raw.get("alcohol_max", 0),
                "busted": bool(player_raw.get("busted")),
                "hand_count": len(hand_raw),
            }
        ]
    else:
        self_public = {
            "alcohol": player_raw.get("alcohol", 0),
            "alcohol_max": player_raw.get("alcohol_max", 0),
            "busted": bool(player_raw.get("busted")),
            "level": player_raw.get("level", 1),
            "hand_count": len(hand_raw),
        }
        self_private = {} if (spectator and not omniscient) else {"hand": hand_raw}
        opponents = [
            {
                "id": SEAT_BARTENDER,
                "name": "Femme Soule",
                "alcohol": bartender_raw.get("alcohol", 0),
                "alcohol_max": bartender_raw.get("alcohol_max", 0),
                "busted": bool(bartender_raw.get("busted")),
            }
        ]

    world: dict[str, Any] = {
        "status": "playing",
        "mode": mode,
        "active_seat": active_seat,
        "in_main_game": in_main,
        "is_challenge": bool(raw.get("is_challenge")),
        "is_shuffled": bool(raw.get("is_shuffled")),
        "round": raw.get("round", 1),
        "turn": raw.get("turn", 0),
        "coins": raw.get("coins", 0),
        "fam_rule_gauge": raw.get("fam_rule_gauge", 0),
        "fam_rule_gauge_max": raw.get("fam_rule_gauge_max", 3),
        "active_fam_rules": raw.get("active_fam_rules") or [],
        "dealt_drinks": [
            d for d in (_sanitize_drink_for_view(x) for x in (raw.get("dealt_drinks") or [])) if d is not None
        ],
        "glasses": glasses_view,
        "opponents": opponents,
        "search": {
            "active": bool(search_raw.get("active")),
            "is_lose_search": bool(search_raw.get("is_lose_search")),
            "remaining_searches": int(search_raw.get("remaining_searches") or 0),
            "max_searches": int(search_raw.get("max_searches") or 0),
            "spots": search_spots_pub,
        },
        "dialogue": (
            raw.get("dialogue")
            if (mode in ("dialogue", "comic_event") and isinstance(raw.get("dialogue"), dict))
            else {"visible": False, "waiting_for_next": False, "text": ""}
        ),
        "ui": _sanitize_ui_for_view(raw.get("ui"), omniscient=omniscient, mode=mode) if not is_bartender else None,
    }
    discard_raw = raw.get("discard")
    if isinstance(discard_raw, dict) and (mode == "discard" or discard_raw.get("active")):
        world["discard"] = {
            "active": bool(discard_raw.get("active", mode == "discard")),
            "required_count": int(discard_raw.get("required_count") or 0),
            "selected_count": int(discard_raw.get("selected_count") or 0),
            "can_confirm": bool(discard_raw.get("can_confirm")),
            "message": str(discard_raw.get("message") or ""),
            "selected_indices": list(discard_raw.get("selected_indices") or []),
        }

    actions: list[dict[str, Any]] = [] if spectator else _build_available_actions(raw, seat_id)

    event_fallback_text: str | None = None
    if mode == "search_mode":
        open_spots = [s["spot"] for s in search_spots_pub if s["can_interact"]]
        summary = (
            f"[search_mode] 剩余调查 {world['search']['remaining_searches']}/{world['search']['max_searches']} | "
            f"可去地点({len(open_spots)}): {', '.join(open_spots[:8]) or '无'}"
            + (f" 等{len(open_spots)}处" if len(open_spots) > 8 else "")
        )
    elif in_main:
        base_duel_summary = (
            f"[{mode}] R{world['round']} T{world['turn']} active={active_seat} | "
            f"你 {self_public['alcohol']}/{self_public['alcohol_max']} | "
            f"对手 {opponents[0]['alcohol']}/{opponents[0]['alcohol_max']}"
        )
        # Never dump per-slot left/center/right drinks into rolling events_safe history;
        # live slot visibility always comes from world.glasses on the current frame.
        event_fallback_text = base_duel_summary
        present_glasses = [g for g in glasses_view if g["present"]]
        is_preshuffle_preview = (
            not world["is_shuffled"]
            and len(present_glasses) == 3
            and all(g["known"] for g in present_glasses)
        )
        if mode == "board_reroll" or is_preshuffle_preview:
            dealt = world.get("dealt_drinks") or []
            dealt_desc = ", ".join(
                f"{d.get('name', '?')}({d.get('alcohol', '?')})"
                for d in dealt
                if isinstance(d, dict)
            )
            summary = f"{base_duel_summary} | 本轮3杯: {dealt_desc or '发牌中'}"
        elif mode == "discard":
            d_info = world.get("discard") or {}
            summary = (
                f"{base_duel_summary} | 弃牌: 已选 {d_info.get('selected_count', 0)}/{d_info.get('required_count', 0)}"
                + (" (可确认)" if d_info.get("can_confirm") else " (请先勾选手牌)")
            )
        elif mode == "duel_waiting":
            summary = f"{base_duel_summary} | 杯: 过渡中"
        else:
            g_desc = " ".join(
                f"{g['slot']}:"
                + (
                    f"{(g['drink'] or {}).get('name', '?')}({(g['drink'] or {}).get('alcohol', '?')})"
                    if g["known"] and g.get("drink")
                    else ("已选" if g["selected_by"] != "none" else "未知")
                )
                for g in present_glasses
            )
            summary = f"{base_duel_summary} | 杯: {g_desc}"
    elif raw.get("ui") and not is_bartender:
        ui_info = raw["ui"]
        btn_cnt = len(ui_info.get("buttons") or [])
        dlg_text = str((raw.get("dialogue") or {}).get("text") or "").strip()
        if mode == "comic_event" and dlg_text:
            summary = f"[comic_event] {dlg_text[:60]} | 按钮数: {btn_cnt}"
        elif mode == "hand_choice" and not str(ui_info.get("text") or "").strip():
            btn_labels = " / ".join(
                str(b.get("label") or "") for b in (ui_info.get("buttons") or []) if isinstance(b, dict)
            )
            summary = f"[hand_choice] 选择: {btn_labels}"
        else:
            summary = f"[{mode}] {ui_info.get('kind', 'ui')} | 文本: {ui_info.get('text', '')[:60]} | 按钮数: {btn_cnt}"
    elif (raw.get("dialogue") or {}).get("visible"):
        summary = f"[dialogue] {(raw.get('dialogue') or {}).get('text', '')[:80]}"
    else:
        summary = f"[{mode}] 等待可交互画面..."

    frame = {
        "type": "semantic_frame",
        "protocol": PROTOCOL_VERSION,
        "frame_id": frame_id,
        "summary_text": summary,
        "self": {
            "id": "spectator" if spectator else seat_id,
            "private": self_private,
            "public": self_public,
        },
        "world": world,
        "events": events or [{"urgency": "normal", "trust": "system", "text": event_fallback_text or summary}],
        "available_actions": actions,
    }
    if spectator:
        frame["spectator"] = True
        frame["spectator_view"] = spectator_view
        if omniscient:
            frame["god_view"] = {
                "glasses": god_glasses,
                "search_spots": god_search_spots,
            }
        else:
            frame = _strip_forbidden_keys(frame)
    else:
        frame = _strip_forbidden_keys(frame)
    return frame


def _validate_action_params(
    action_spec: dict[str, Any],
    params: dict[str, Any],
) -> tuple[bool, str]:
    schema = action_spec.get("params") or {}
    if not isinstance(params, dict):
        return False, "params must be an object"
    for pname, spec in schema.items():
        if not isinstance(spec, dict):
            continue
        optional = bool(spec.get("optional", False))
        if pname not in params:
            if not optional:
                return False, f"missing required param '{pname}'"
            continue
        val = params[pname]
        ptype = spec.get("type")
        if ptype == "int":
            if not isinstance(val, int) or isinstance(val, bool):
                return False, f"param '{pname}' must be int"
            if "min" in spec and val < spec["min"]:
                return False, f"param '{pname}' below min {spec['min']}"
            if "max" in spec and val > spec["max"]:
                return False, f"param '{pname}' above max {spec['max']}"
        elif ptype == "enum":
            allowed = spec.get("values") or []
            if val not in allowed:
                return False, f"param '{pname}'={val!r} not in {allowed}"
        elif ptype == "string":
            if not isinstance(val, str):
                return False, f"param '{pname}' must be string"
        elif ptype == "bool":
            if not isinstance(val, bool):
                return False, f"param '{pname}' must be bool"
    return True, ""


@dataclass
class SeatSession:
    seat_id: str
    seat_token: str
    ws: Any
    name: str


def _state_fingerprint(raw: dict[str, Any] | None) -> str:
    """Stable digest of semantic state fields (excludes seq & debug_*)."""
    if not isinstance(raw, dict):
        return ""
    search_raw = raw.get("search") if isinstance(raw.get("search"), dict) else {}
    spots_raw = search_raw.get("spots") if isinstance(search_raw.get("spots"), list) else []
    spots_sig = [
        (sp.get("point_id"), sp.get("label"), bool(sp.get("interacted")), bool(sp.get("can_interact")))
        for sp in spots_raw
        if isinstance(sp, dict)
    ]
    payload = {
        "mode": raw.get("mode"),
        "active_seat": raw.get("active_seat"),
        "in_main_game": bool(raw.get("in_main_game")),
        "available_phase": raw.get("available_phase"),
        "round": raw.get("round"),
        "turn": raw.get("turn"),
        "coins": raw.get("coins"),
        "player": raw.get("player"),
        "bartender": raw.get("bartender"),
        "glasses": raw.get("glasses"),
        "hand": raw.get("hand"),
        "discard_mode": bool(raw.get("discard_mode")),
        "ui": raw.get("ui"),
        "dialogue": raw.get("dialogue") if raw.get("mode") in ("dialogue", "comic_event") else None,
        "search_remaining": search_raw.get("remaining_searches"),
        "search_spots": spots_sig,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _diff_state_events(
    prev_raw: dict[str, Any] | None,
    curr_raw: dict[str, Any] | None,
    seat_id: str = SEAT_PLAYER,
) -> list[dict[str, Any]]:
    """Generate explicit semantic events for coins, alcohol, max-limit, bust, and phase transitions."""
    if not isinstance(prev_raw, dict) or not isinstance(curr_raw, dict):
        return []
    out: list[dict[str, Any]] = []
    is_bartender = seat_id == SEAT_BARTENDER

    p_prev = prev_raw.get("player") if isinstance(prev_raw.get("player"), dict) else {}
    p_curr = curr_raw.get("player") if isinstance(curr_raw.get("player"), dict) else {}
    b_prev = prev_raw.get("bartender") if isinstance(prev_raw.get("bartender"), dict) else {}
    b_curr = curr_raw.get("bartender") if isinstance(curr_raw.get("bartender"), dict) else {}

    self_label = "对手 Player" if is_bartender else "你"
    opp_label = "你 (Femme Soule)" if is_bartender else "对手 Femme Soule"
    for label, prev_d, curr_d in ((self_label, p_prev, p_curr), (opp_label, b_prev, b_curr)):
        a0, a1 = prev_d.get("alcohol"), curr_d.get("alcohol")
        m0, m1 = prev_d.get("alcohol_max"), curr_d.get("alcohol_max")
        if isinstance(m0, int) and isinstance(m1, int) and m0 > 0 and m1 > 0 and m0 != m1:
            out.append(
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": f"{label} 酒精度上限变化：{m0} → {m1}",
                }
            )
        if isinstance(a0, int) and isinstance(a1, int) and a0 != a1:
            max_txt = f"/{m1}" if isinstance(m1, int) and m1 > 0 else ""
            out.append(
                {
                    "urgency": "normal",
                    "trust": "system",
                    "text": f"{label} 酒精度变化：{a0} → {a1}{max_txt}（{a1 - a0:+d}）",
                }
            )
        prev_busted = bool(prev_d.get("busted"))
        curr_busted = bool(curr_d.get("busted"))
        if not prev_busted and curr_busted:
            eq_hint = "（达到上限即爆）" if (isinstance(a1, int) and isinstance(m1, int) and a1 == m1) else ""
            out.append(
                {
                    "urgency": "interrupt",
                    "trust": "system",
                    "text": f"{label} 触发 Bust（{a1}/{m1}）{eq_hint}！",
                }
            )

    c0, c1 = prev_raw.get("coins"), curr_raw.get("coins")
    if isinstance(c0, int) and isinstance(c1, int) and c0 != c1:
        out.append(
            {
                "urgency": "normal",
                "trust": "system",
                "text": f"金币变化：{c0} → {c1}（{c1 - c0:+d}）",
            }
        )

    r0, r1 = prev_raw.get("round"), curr_raw.get("round")
    if isinstance(r0, int) and isinstance(r1, int) and r1 > r0:
        out.append({"urgency": "normal", "trust": "system", "text": f"进入第 {r1} 局"})

    m_prev, m_curr = str(prev_raw.get("mode") or ""), str(curr_raw.get("mode") or "")
    if m_prev != "search_mode" and m_curr == "search_mode":
        srch = curr_raw.get("search") if isinstance(curr_raw.get("search"), dict) else {}
        out.append(
            {
                "urgency": "normal",
                "trust": "system",
                "text": f"进入酒吧探索模式（剩余调查 {srch.get('remaining_searches', 0)}/{srch.get('max_searches', 0)}）",
            }
        )
    return out


def _build_action_feedback(
    act_name: str,
    *,
    transitioning: bool = False,
    prev_raw: dict[str, Any] | None = None,
    curr_raw: dict[str, Any] | None = None,
    reason: str | None = None,
    summary: str | None = None,
) -> dict[str, str]:
    """Build a GameJack v0.4 action_ack.feedback payload using RFC-v0.4 outcome enums."""
    prev_mode = str((prev_raw or {}).get("mode") or "")
    curr_mode = str((curr_raw or {}).get("mode") or "")
    if curr_mode in ("dialogue", "comic_event") and prev_mode not in ("dialogue", "comic_event"):
        outcome = "triggered_cutscene"
        fb_reason = reason or "entered_dialogue"
        fb_summary = summary or f"已进入 {curr_mode}"
    elif act_name == "wait":
        outcome = "no_effect" if _state_fingerprint(prev_raw) == _state_fingerprint(curr_raw) else "applied"
        fb_reason = reason or ("still_waiting" if outcome == "no_effect" else "state_changed")
        fb_summary = summary or ("等待超时，画面暂未变化" if outcome == "no_effect" else f"已推进至 {curr_mode or '新状态'}")
    elif transitioning:
        outcome = "applied"
        fb_reason = reason or "transitioning"
        fb_summary = summary or f"{act_name} 已提交，界面过渡中"
    else:
        outcome = "applied"
        fb_reason = reason or "action_applied"
        if prev_mode and curr_mode and prev_mode != curr_mode:
            fb_summary = summary or f"{act_name} 已生效（{prev_mode} → {curr_mode}）"
        else:
            fb_summary = summary or f"{act_name} 已生效"
    return {"outcome": outcome, "reason": fb_reason, "summary": fb_summary}


class PukeyGameJackServer:
    def __init__(
        self,
        backend: FileIPCBackend | MockStateBackend,
        players: int = 1,
        allow_omniscient: bool = False,
        error_recovery: str = "legal_list",
        destructive_guard: bool = True,
        spectator_token: str | None = None,
        control_token: str | None = None,
    ) -> None:
        self.backend = backend
        self.num_players = max(1, min(2, players))
        self.allow_omniscient = bool(allow_omniscient)
        self.spectator_token = (spectator_token or "").strip() or None
        self.control_token = (control_token or "").strip() or None
        self.error_recovery = error_recovery if error_recovery in ("legal_list", "stop", "silent") else "legal_list"
        self.destructive_guard = bool(destructive_guard)
        self.seat_order = [SEAT_PLAYER] if self.num_players == 1 else [SEAT_PLAYER, SEAT_BARTENDER]
        self.seats: dict[str, SeatSession] = {}
        self.token_to_seat: dict[str, str] = {}
        self.spectators: dict[Any, str] = {}
        self.frame_id = 0
        self.ack_cache: dict[str, dict[str, Any]] = {}
        self._action_lock = asyncio.Lock()
        self._last_fp = ""
        self._prev_raw: dict[str, Any] | None = None
        self._last_broadcast_mode = ""
        self._warned_orphan_widgets: set[str] = set()

    async def watch_ipc_loop(self, interval: float = 0.25) -> None:
        """Broadcast a fresh semantic_frame whenever live game IPC state meaningfully changes."""
        while True:
            await asyncio.sleep(interval)
            async with self._action_lock:
                raw = self._current_raw()
                fp = _state_fingerprint(raw)
                if not fp or fp == self._last_fp:
                    continue
                self._last_fp = fp
                if self.seats or self.spectators:
                    self.frame_id += 1
                    await self._broadcast_all()

    def _is_ready(self) -> bool:
        return len(self.seats) >= self.num_players

    def _current_raw(self) -> dict[str, Any] | None:
        return self.backend.read_state()

    def _frame_for_seat(self, seat_id: str, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        raw = self._current_raw()
        if isinstance(raw, dict):
            if self._prev_raw is None:
                self._prev_raw = raw
            self._last_broadcast_mode = str(raw.get("mode") or "")
            self._last_fp = _state_fingerprint(raw)
        return _build_frame(
            raw,
            self.frame_id,
            seat_id=seat_id,
            ready=self._is_ready(),
            spectator=False,
            events=events,
        )

    async def _broadcast_all(self, events: list[dict[str, Any]] | None = None) -> None:
        raw = self._current_raw()
        prev_raw = self._prev_raw
        ready = self._is_ready()
        for sid, sess in list(self.seats.items()):
            if sess.ws is None:
                continue
            seat_events = _diff_state_events(prev_raw, raw, sid)
            if events:
                seat_events = list(events) + seat_events
            try:
                await sess.ws.send(
                    json.dumps(
                        _build_frame(
                            raw,
                            self.frame_id,
                            seat_id=sid,
                            ready=ready,
                            spectator=False,
                            events=seat_events or None,
                        ),
                        ensure_ascii=False,
                    )
                )
            except Exception:
                pass
        spec_events = _diff_state_events(prev_raw, raw, SEAT_PLAYER)
        if events:
            spec_events = list(events) + spec_events
        for ws, view in list(self.spectators.items()):
            try:
                await ws.send(
                    json.dumps(
                        _build_frame(
                            raw,
                            self.frame_id,
                            ready=ready,
                            spectator=True,
                            spectator_view=view,
                            events=spec_events or None,
                        ),
                        ensure_ascii=False,
                    )
                )
            except Exception:
                self.spectators.pop(ws, None)
        if isinstance(raw, dict):
            self._check_orphan_widgets(raw)
            self._prev_raw = raw
            self._last_broadcast_mode = str(raw.get("mode") or "")
            self._last_fp = _state_fingerprint(raw)

    def _check_orphan_widgets(self, raw: dict[str, Any]) -> None:
        """Warn once per class when a visible interactive widget is not exposed in available_actions."""
        mode = str(raw.get("mode") or "idle")
        if mode not in ("idle", "duel_waiting"):
            return
        dbg = raw.get("debug_visible_widgets")
        if not isinstance(dbg, list):
            return
        ignored_tokens = ("HandCardsWidget", "BeforeStart", "StatusCheckButton", "InputGuide", "Toast", "Banner")
        for w in dbg:
            if not isinstance(w, dict) or int(w.get("button_count") or 0) <= 0:
                continue
            cname = str(w.get("class_name") or "")
            if not cname or any(tok in cname for tok in ignored_tokens):
                continue
            if cname not in self._warned_orphan_widgets:
                self._warned_orphan_widgets.add(cname)
                logger.warning(
                    "Unexposed interactive widget in mode=%s: %s (buttons=%s)",
                    mode,
                    cname,
                    w.get("button_count"),
                )

    async def process_request(self, _connection: Any, request: Any) -> Response | None:
        """Guard WebSocket upgrades against cross-origin browser pages."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                parsed = urllib.parse.urlparse(origin)
                if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
                    return Response(
                        403,
                        "Forbidden",
                        Headers([("Content-Type", "text/plain; charset=utf-8")]),
                        b"Forbidden Origin",
                    )
        return None

    async def handle_ws(self, ws: Any) -> None:
        is_spectator = False
        spec_view = "public"
        assigned_seat: SeatSession | None = None

        try:
            first_raw = await ws.recv()
            first = json.loads(first_raw)
        except Exception:
            return

        if not isinstance(first, dict):
            await ws.send(json.dumps({"type": "error", "error": "invalid_handshake"}))
            return

        mtype = first.get("type")
        if mtype in ("get_server_options", "set_server_options"):
            remote = getattr(ws, "remote_address", None)
            host_ip = remote[0] if isinstance(remote, tuple) and remote else ""
            if host_ip not in ("127.0.0.1", "::1", ""):
                await ws.send(json.dumps({"type": "error", "error": "loopback_only"}))
                return
            if mtype == "set_server_options":
                if self.control_token is not None:
                    prov_ctrl = str(first.get("control_token") or "").strip()
                    prov_seat = str(first.get("seat_token") or "").strip()
                    ctrl_ok = bool(prov_ctrl) and hmac.compare_digest(prov_ctrl, self.control_token)
                    seat_ok = bool(prov_seat) and prov_seat in self.token_to_seat
                    if not (ctrl_ok or seat_ok):
                        await ws.send(json.dumps({"type": "error", "error": "unauthorized"}))
                        return
                er = str(first.get("error_recovery") or "").strip()
                if er in ("legal_list", "stop", "silent"):
                    self.error_recovery = er
                if "destructive_guard" in first:
                    self.destructive_guard = bool(first.get("destructive_guard"))
            await ws.send(
                json.dumps(
                    {
                        "type": "server_options",
                        "error_recovery": self.error_recovery,
                        "destructive_guard": self.destructive_guard,
                    }
                )
            )
            return

        proto = first.get("protocol")
        if not _is_v0_version(proto):
            await ws.send(
                json.dumps(
                    {"type": "error", "error": "version_mismatch", "detail": f"Unsupported protocol: {proto!r}"}
                )
            )
            return

        if mtype == "spectate":
            is_spectator = True
            req_view = first.get("spectator_view")
            req_spec_tok = str(first.get("spectator_token") or "").strip()
            token_ok = (
                self.spectator_token is None
                or (bool(req_spec_tok) and hmac.compare_digest(req_spec_tok, self.spectator_token))
            )
            if req_view == "omniscient" and self.allow_omniscient and token_ok:
                spec_view = "omniscient"
            else:
                spec_view = "public"
            self.spectators[ws] = spec_view
            await ws.send(
                json.dumps(
                    {
                        "type": "spectating",
                        "protocol": PROTOCOL_VERSION,
                        "spectator_view": spec_view,
                    }
                )
            )
            await ws.send(
                json.dumps(
                    _build_frame(
                        self._current_raw(),
                        self.frame_id,
                        ready=self._is_ready(),
                        spectator=True,
                        spectator_view=spec_view,
                    ),
                    ensure_ascii=False,
                )
            )
        elif mtype == "join":
            req_tok = first.get("seat_token")
            name = str(first.get("name") or "Agent")[:64]

            if req_tok and req_tok in self.token_to_seat:
                sid = self.token_to_seat[req_tok]
                existing = self.seats[sid]
                old_ws = existing.ws
                existing.ws = ws
                existing.name = name
                assigned_seat = existing
                if old_ws is not None and old_ws is not ws:
                    try:
                        await old_ws.close(code=4001, reason="reconnected")
                    except Exception:
                        pass
                rules = RULES_SUMMARY_BARTENDER if sid == SEAT_BARTENDER else RULES_SUMMARY_PLAYER
                await ws.send(
                    json.dumps(
                        {
                            "type": "joined",
                            "protocol": PROTOCOL_VERSION,
                            "seat_id": sid,
                            "seat_token": existing.seat_token,
                            "rules_summary": rules,
                            "capabilities": {"error_recovery": self.error_recovery},
                        },
                        ensure_ascii=False,
                    )
                )
                await ws.send(json.dumps(self._frame_for_seat(sid), ensure_ascii=False))
            else:
                next_sid = next((s for s in self.seat_order if s not in self.seats), None)
                if next_sid is None:
                    if self.num_players == 1:
                        old = self.seats[SEAT_PLAYER]
                        old_ws = old.ws
                        # Refuse unauthenticated takeover while the active player connection is still online.
                        if old_ws is not None and old_ws is not ws and getattr(old_ws, "close_code", None) is None:
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "error",
                                        "error": "seat_occupied",
                                        "detail": "Seat is occupied; provide valid seat_token to reconnect.",
                                    }
                                )
                            )
                            return
                        self.token_to_seat.pop(old.seat_token, None)
                        next_sid = SEAT_PLAYER
                    else:
                        await ws.send(json.dumps({"type": "error", "error": "room_full"}))
                        return

                tok = f"tok_{secrets.token_hex(12)}"
                sess = SeatSession(seat_id=next_sid, seat_token=tok, ws=ws, name=name)
                self.seats[next_sid] = sess
                self.token_to_seat[tok] = next_sid
                assigned_seat = sess

                rules = RULES_SUMMARY_BARTENDER if next_sid == SEAT_BARTENDER else RULES_SUMMARY_PLAYER
                await ws.send(
                    json.dumps(
                        {
                            "type": "joined",
                            "protocol": PROTOCOL_VERSION,
                            "seat_id": next_sid,
                            "seat_token": tok,
                            "rules_summary": rules,
                            "capabilities": {"error_recovery": self.error_recovery},
                        },
                        ensure_ascii=False,
                    )
                )
                if self._is_ready() and self.num_players > 1:
                    await self._broadcast_all()
                else:
                    await ws.send(json.dumps(self._frame_for_seat(next_sid), ensure_ascii=False))
        else:
            await ws.send(json.dumps({"type": "error", "error": "invalid_handshake"}))
            return

        try:
            async for raw_msg in ws:
                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    await ws.send(json.dumps({"type": "error", "error": "invalid_json"}))
                    continue

                if not isinstance(msg, dict):
                    await ws.send(json.dumps({"type": "error", "error": "invalid_message"}))
                    continue

                t = msg.get("type")
                if is_spectator:
                    await ws.send(json.dumps({"type": "error", "error": "spectator_read_only"}))
                    continue

                assert assigned_seat is not None
                if t == "get_state":
                    if msg.get("seat_token") != assigned_seat.seat_token:
                        await ws.send(json.dumps({"type": "error", "error": "seat_invalid"}))
                        continue
                    await ws.send(json.dumps(self._frame_for_seat(assigned_seat.seat_id), ensure_ascii=False))
                    continue

                if t == "get_asset":
                    if msg.get("seat_token") != assigned_seat.seat_token:
                        await ws.send(json.dumps({"type": "error", "error": "seat_invalid"}))
                        continue
                    asset_id = str(msg.get("asset_id") or "")
                    await ws.send(
                        json.dumps(
                            {
                                "type": "error",
                                "error": "asset_not_found",
                                "detail": f"No visible asset exposed for asset_id={asset_id!r}",
                            },
                            ensure_ascii=False,
                        )
                    )
                    continue

                if t != "semantic_action":
                    await ws.send(json.dumps({"type": "error", "error": "unknown_message"}))
                    continue

                async with self._action_lock:
                    aid = str(msg.get("action_id") or "")
                    if aid and aid in self.ack_cache:
                        dup = dict(self.ack_cache[aid])
                        dup["duplicate"] = True
                        await ws.send(json.dumps(dup, ensure_ascii=False))
                        continue

                    if msg.get("seat_token") != assigned_seat.seat_token:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "action_ack",
                                    "action_id": aid,
                                    "ok": False,
                                    "error": "seat_invalid",
                                    "detail": "Invalid seat_token",
                                }
                            )
                        )
                        continue

                    if msg.get("frame_id") != self.frame_id:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "action_ack",
                                    "action_id": aid,
                                    "ok": False,
                                    "error": "stale_frame",
                                    "detail": f"Expected frame_id {self.frame_id}, got {msg.get('frame_id')}",
                                }
                            )
                        )
                        continue

                    raw_state = self._current_raw() or {}
                    active_seat = str(raw_state.get("active_seat") or SEAT_PLAYER)
                    if not self._is_ready() or assigned_seat.seat_id != active_seat:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "action_ack",
                                    "action_id": aid,
                                    "ok": False,
                                    "error": "not_your_turn",
                                    "detail": f"Active seat is {active_seat}",
                                }
                            )
                        )
                        continue

                    avail = _build_available_actions(raw_state, assigned_seat.seat_id)
                    act_name = msg.get("action")
                    act_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    spec = next((a for a in avail if a["action"] == act_name), None)
                    if spec is None:
                        curr_mode = str(raw_state.get("mode") or "")
                        if (
                            act_name == "dialogue_next"
                            and self._last_broadcast_mode in ("dialogue", "comic_event")
                            and curr_mode not in ("dialogue", "comic_event")
                        ):
                            self.frame_id += 1
                            settled_fid = self.frame_id
                            ack: dict[str, Any] = {
                                "type": "action_ack",
                                "action_id": aid,
                                "ok": True,
                                "settled_frame_id": settled_fid,
                                "feedback": _build_action_feedback(
                                    "dialogue_next",
                                    prev_raw=raw_state,
                                    curr_raw=raw_state,
                                    reason="auto_advanced",
                                    summary=f"对话已自动推进至 {curr_mode}",
                                ),
                            }
                            if aid:
                                self.ack_cache[aid] = ack
                            await ws.send(json.dumps(ack, ensure_ascii=False))
                            await self._broadcast_all(
                                events=[{"urgency": "normal", "trust": "system", "text": f"对话已自动推进至 {curr_mode}"}]
                            )
                            continue
                        rej: dict[str, Any] = {
                            "type": "action_ack",
                            "action_id": aid,
                            "ok": False,
                            "error": "illegal_action",
                            "detail": f"Action {act_name!r} not in current available_actions",
                        }
                        if self.error_recovery == "legal_list":
                            rej["available_actions"] = avail
                        await ws.send(json.dumps(rej, ensure_ascii=False))
                        continue

                    valid_p, p_err = _validate_action_params(spec, act_params)
                    if not valid_p:
                        rej = {
                            "type": "action_ack",
                            "action_id": aid,
                            "ok": False,
                            "error": "invalid_params",
                            "detail": p_err,
                        }
                        if self.error_recovery == "legal_list":
                            rej["available_actions"] = avail
                        await ws.send(json.dumps(rej, ensure_ascii=False))
                        continue

                    # Translate high-level semantic params to Lua bridge IPC params.
                    ipc_action = str(act_name)
                    ipc_params = dict(act_params)
                    if ipc_action == "wait":
                        start_fp = _state_fingerprint(raw_state)
                        max_wait = 0.05 if isinstance(self.backend, MockStateBackend) else 4.0
                        loop = asyncio.get_running_loop()
                        deadline = loop.time() + max_wait
                        while loop.time() < deadline:
                            await asyncio.sleep(0.15)
                            latest = self._current_raw()
                            if not isinstance(latest, dict):
                                continue
                            if (
                                _state_fingerprint(latest) != start_fp
                                or str(latest.get("mode") or "") not in ("duel_waiting", "idle", "comic_event")
                            ):
                                break
                        after_wait = self._current_raw()
                        self.frame_id += 1
                        settled_fid = self.frame_id
                        ack = {
                            "type": "action_ack",
                            "action_id": aid,
                            "ok": True,
                            "settled_frame_id": settled_fid,
                            "feedback": _build_action_feedback(
                                "wait",
                                prev_raw=raw_state,
                                curr_raw=after_wait if isinstance(after_wait, dict) else raw_state,
                            ),
                        }
                        if aid:
                            self.ack_cache[aid] = ack
                        await ws.send(json.dumps(ack, ensure_ascii=False))
                        await self._broadcast_all()
                        continue

                    if ipc_action == "search_interact":
                        spot = str(act_params.get("spot") or "")
                        pid = SEARCH_POINT_IDS.get(spot)
                        if pid is None and spot.startswith("Spot_") and spot[5:].isdigit():
                            pid = int(spot[5:])
                        if pid is None:
                            rej = {
                                "type": "action_ack",
                                "action_id": aid,
                                "ok": False,
                                "error": "invalid_params",
                                "detail": f"Unknown spot name {spot!r}",
                            }
                            if self.error_recovery == "legal_list":
                                rej["available_actions"] = avail
                            await ws.send(json.dumps(rej, ensure_ascii=False))
                            continue
                        ipc_params = {"point_id": pid}
                        srch_raw = raw_state.get("search") if isinstance(raw_state.get("search"), dict) else {}
                        for sp in (srch_raw.get("spots") or []):
                            if isinstance(sp, dict) and sp.get("point_id") == pid and not sp.get("can_interact"):
                                ack = {
                                    "type": "action_ack",
                                    "action_id": aid,
                                    "ok": False,
                                    "error": "illegal_action",
                                    "detail": f"Spot {spot!r} is locked or not currently interactable",
                                    "feedback": {"outcome": "blocked", "reason": "spot_not_interactable"},
                                }
                                if self.error_recovery == "legal_list":
                                    ack["available_actions"] = avail
                                if aid:
                                    self.ack_cache[aid] = ack
                                await ws.send(json.dumps(ack, ensure_ascii=False))
                                ipc_action = ""
                                break
                        if not ipc_action:
                            continue
                    elif ipc_action == "click_nav" and isinstance(ipc_params.get("button_index"), int):
                        ui_raw = raw_state.get("ui") if isinstance(raw_state.get("ui"), dict) else {}
                        target_idx = ipc_params["button_index"]
                        for b in (ui_raw.get("buttons") or []):
                            if not isinstance(b, dict) or b.get("index") != target_idx:
                                continue
                            if b.get("enabled") is False:
                                reason = str(b.get("lock_reason") or "button_disabled")
                                ack = {
                                    "type": "action_ack",
                                    "action_id": aid,
                                    "ok": False,
                                    "error": "illegal_action",
                                    "detail": f"Button {target_idx} is disabled/locked ({reason})",
                                    "feedback": {"outcome": "blocked", "reason": reason},
                                }
                                if self.error_recovery == "legal_list":
                                    ack["available_actions"] = avail
                                if aid:
                                    self.ack_cache[aid] = ack
                                await ws.send(json.dumps(ack, ensure_ascii=False))
                                ipc_action = ""
                                break
                            if self.destructive_guard and b.get("destructive") is True:
                                ack = {
                                    "type": "action_ack",
                                    "action_id": aid,
                                    "ok": False,
                                    "error": "illegal_action",
                                    "detail": f"Button {target_idx} ({b.get('label', '')}) blocked by destructive_guard",
                                    "feedback": {"outcome": "blocked", "reason": "destructive_guard"},
                                }
                                if self.error_recovery == "legal_list":
                                    ack["available_actions"] = avail
                                if aid:
                                    self.ack_cache[aid] = ack
                                await ws.send(json.dumps(ack, ensure_ascii=False))
                                ipc_action = ""
                                break
                        if not ipc_action:
                            continue

                    ok, err_code, detail = await self.backend.send_command(ipc_action, ipc_params)
                    if not ok and ipc_action == "dialogue_next":
                        after_raw = self._current_raw() or {}
                        if str(after_raw.get("mode") or "") not in ("dialogue", "comic_event"):
                            ok = True
                    if not ok:
                        ack = {
                            "type": "action_ack",
                            "action_id": aid,
                            "ok": False,
                            "error": err_code or "illegal_action",
                            "detail": detail,
                        }
                        if self.error_recovery == "legal_list":
                            ack["available_actions"] = _build_available_actions(self._current_raw() or raw_state, assigned_seat.seat_id)
                        if aid:
                            self.ack_cache[aid] = ack
                        await ws.send(json.dumps(ack, ensure_ascii=False))
                        continue

                    transitioning = False
                    if (
                        not isinstance(self.backend, MockStateBackend)
                        and ipc_action in ("click_nav", "ui_back", "board_accept", "open_game_menu", "use_trick", "skip_trick", "cancel_trick")
                    ):
                        prev_mode = str(raw_state.get("mode") or "")
                        start_fp = _state_fingerprint(raw_state)
                        loop = asyncio.get_running_loop()
                        deadline = loop.time() + 0.6
                        while loop.time() < deadline:
                            await asyncio.sleep(0.1)
                            latest = self._current_raw()
                            if isinstance(latest, dict) and (
                                str(latest.get("mode") or "") != prev_mode
                                or _state_fingerprint(latest) != start_fp
                            ):
                                break
                        else:
                            transitioning = True

                    after_raw = self._current_raw()
                    self.frame_id += 1
                    settled_fid = self.frame_id
                    ack: dict[str, Any] = {
                        "type": "action_ack",
                        "action_id": aid,
                        "ok": True,
                        "settled_frame_id": settled_fid,
                        "feedback": _build_action_feedback(
                            ipc_action,
                            transitioning=transitioning,
                            prev_raw=raw_state,
                            curr_raw=after_raw if isinstance(after_raw, dict) else raw_state,
                        ),
                    }
                    if transitioning:
                        ack["transitioning"] = True
                    if aid:
                        self.ack_cache[aid] = ack
                    await ws.send(json.dumps(ack, ensure_ascii=False))
                    await self._broadcast_all()
        except websockets.ConnectionClosed:
            pass
        finally:
            if is_spectator:
                self.spectators.pop(ws, None)
            elif assigned_seat is not None and assigned_seat.ws is ws:
                assigned_seat.ws = None


async def _serve(
    host: str,
    port: int,
    ipc_dir: Path,
    mock: bool,
    players: int,
    scenario: str,
    allow_omniscient: bool = False,
    spectator_token: str | None = None,
    control_token: str | None = None,
) -> None:
    backend: FileIPCBackend | MockStateBackend = (
        MockStateBackend(players=players, scenario=scenario) if mock else FileIPCBackend(ipc_dir)
    )
    omni_flag = ipc_dir / "enable_omniscient"
    if not mock:
        try:
            if allow_omniscient:
                ipc_dir.mkdir(parents=True, exist_ok=True)
                omni_flag.write_text("1", encoding="utf-8")
            else:
                omni_flag.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to update %s: %s", omni_flag, exc)
    gj = PukeyGameJackServer(
        backend,
        players=players,
        allow_omniscient=allow_omniscient,
        spectator_token=spectator_token,
        control_token=control_token,
    )
    mode_label = f"MOCK({scenario})" if mock else f"IPC({ipc_dir})"
    iso_label = "strict" if not allow_omniscient else "omniscient"
    logger.info(
        "Starting GameJack v0.4 server for PUKEY GODDESS SHOT TRICK on ws://%s:%d [players=%d, %s, isolation=%s]",
        host,
        port,
        players,
        mode_label,
        iso_label,
    )
    async with websockets.serve(gj.handle_ws, host, port, process_request=gj.process_request):
        watcher = None if mock else asyncio.create_task(gj.watch_ipc_loop())
        try:
            await asyncio.Future()
        finally:
            if watcher is not None:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
            if not mock:
                try:
                    omni_flag.unlink(missing_ok=True)
                except OSError:
                    pass


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack v0.4 Server for PUKEY GODDESS SHOT TRICK")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8767, help="Bind port (default: 8767)")
    parser.add_argument("--ipc-dir", type=Path, default=DEFAULT_IPC_DIR, help="Path to GameJackBridge/ipc/")
    parser.add_argument("--players", type=int, choices=[1, 2], default=1, help="Seat count (1=human, 2=human+demon)")
    parser.add_argument("--mock", action="store_true", help="Run with offline mock state")
    parser.add_argument("--scenario", choices=["duel", "search"], default="duel", help="Mock scenario")
    parser.add_argument(
        "--allow-omniscient",
        action="store_true",
        help="Explicitly enable omniscient spectator view and IPC hidden-field dump (disabled by default)",
    )
    parser.add_argument(
        "--strict-isolation",
        action="store_true",
        help="(Default behavior, kept for compatibility) Disable omniscient spectator view and IPC hidden-field dump",
    )
    parser.add_argument(
        "--spectator-token",
        default=os.environ.get("PGST_SPECTATOR_TOKEN", ""),
        help="Require this token for omniscient spectator connections",
    )
    parser.add_argument(
        "--control-token",
        default=os.environ.get("PGST_CONTROL_TOKEN", ""),
        help="Require this token (or active seat_token) for set_server_options",
    )
    args = parser.parse_args()
    allow_omni = bool(args.allow_omniscient) and not bool(args.strict_isolation)
    try:
        asyncio.run(
            _serve(
                args.host,
                args.port,
                args.ipc_dir,
                args.mock,
                args.players,
                args.scenario,
                allow_omniscient=allow_omni,
                spectator_token=args.spectator_token or None,
                control_token=args.control_token or None,
            )
        )
    except KeyboardInterrupt:
        logger.info("Shutting down.")


if __name__ == "__main__":
    main()
