"""Game rules, visibility projections and a deterministic offline table for GameJack 1.0."""

from __future__ import annotations

from typing import Any

from gamejack import GameAdapter

from pukey_ipc import FileIPCBackend, decision_state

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
# Human-readable spot descriptions (what/where; rewards stay hidden).
SEARCH_POINT_DESCRIPTIONS: dict[int, str] = {
    1: "吧台入口",
    2: "后屋的门",
    3: "留声机",
    4: "留声机盒子",
    5: "书堆",
    6: "墙上的镜子",
    7: "右侧的画",
    8: "左侧的画",
    9: "盔甲",
    10: "吧台架子",
    11: "梵的钱包（可能触发选择）",
    12: "厕所镜子（灵魂奖励点）",
    13: "吧台凳子（和梵交谈）",
    14: "去厕所的门",
    15: "回吧台开始决斗",
    16: "关键道具点（吧台侧）",
    17: "关键道具点（另一处）",
    18: "特殊地点",
    19: "厕所的画",
    20: "兔子玩偶（吧台桌上）",
    21: "兔子玩偶（盒子旁）",
    22: "兔子玩偶（梵房间侧）",
    23: "兔子玩偶（梵桌下）",
    24: "兔子玩偶（厕所）",
    25: "兔子玩偶（宝箱旁）",
    26: "梵房间的门（内侧）",
    27: "梵房间的文件",
    28: "兔子玩偶（梵房间椅子）",
    29: "梵房间的备忘录",
    30: "兔子玩偶（盔甲凳子）",
    31: "吧台的画",
    32: "梵房间的画",
    33: "厕所画（门侧）",
}
FAM_ROOM_POINT_IDS = {11, 23, 26, 27, 28, 29, 32}
TOILET_POINT_IDS = {12, 19, 24, 33}

FORBIDDEN_KEYS = {
    "seed",
    "thought", "thoughts", "intent", "intents", "token", "rules", "god_view", "class_name",
    "true_drink", "true_soul_id", "revealed", "players",
    "omniscient_drink",
    "omniscient_soul_id",
    "bartender_drink",
}
FORBIDDEN_KEY_PREFIXES = ("omniscient_", "debug_", "_internal_")

RULES_SUMMARY_PLAYER = (
    "《酒鬼女神的酒诡》(GameJack v1.0) 简明规则（人类玩家位）：\n"
    "1. 每回合桌上有 3 杯酒，你与恶魔酒保轮流选杯喝酒；任一方酒精度达到或超过上限即吐/爆（Bust）。\n"
    "2. 洗牌前可看到 3 杯酒的组合（无序），可选择锁定(board_accept)或花金币重随(board_reroll)。\n"
    "3. 洗牌后未翻开的杯子对你隐藏，绝不剧透；可使用酒诡卡(use_trick)翻杯、回酒或干扰对手。\n"
    "4. 结算时恶魔先喝、你后喝；双方同时 Bust 为平局重赛。\n"
    "5. 3D 探索房间已抽象为地点列表，使用 search_interact(spot) 直接前往调查；菜单/对话用 click_nav 或 dialogue_next。"
)

RULES_SUMMARY_BARTENDER = (
    "《酒鬼女神的酒诡》(GameJack v1.0) 简明规则（恶魔酒保位 player_2）：\n"
    "1. 你是酒之恶魔 Femme Soule，目标是让玩家酒精度先达到或超过上限。\n"
    "2. 严格视角隔离：你无法看到玩家手牌，也无法看到仅对玩家翻开的杯子。\n"
    "3. 轮到你时使用 bartender_pick_cup(cup) 选择尚未被拿走的酒杯。"
)


def _is_forbidden_key(key: str) -> bool:
    return (key in FORBIDDEN_KEYS or key.startswith(FORBIDDEN_KEY_PREFIXES)
            or key.endswith("_token") or key == "api_key")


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
    mode: str | None = None,
) -> dict[str, Any] | None:
    """Strip UE5 internal class_name metadata from state.ui for player and public views."""
    if not isinstance(ui_raw, dict):
        return None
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
            "state_seq": self.seq,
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
                "busted": self.player_alc >= self.player_max,
                "level": 1,
            },
            "bartender": {
                "alcohol": self.bartender_alc,
                "alcohol_max": self.bartender_max,
                "busted": self.bartender_alc >= self.bartender_max,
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

    def send_command(self, action: str, params: dict[str, Any], *, expected_state=None) -> tuple[bool, str | None, str]:
        self.seq += 1
        if action == "pick_cup":
            slot = _slot(params["cup"])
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

        if action == "bartender_pick_cup":
            slot = _slot(params["cup"])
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

        return False, "illegal_action", "Unsupported demo action"


def _slot(cup: str) -> str:
    return "center" if cup in ("mid", "center") else cup


def _cup(slot: str) -> str:
    return "mid" if slot == "center" else slot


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
    "ending",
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
                _cup(str(g["slot"]))
                for g in glasses
                if isinstance(g, dict) and g.get("present") and g.get("slot") in ("left", "center", "right") and g.get("selected_by") == "none"
            ]
            if slots:
                actions.append(
                    {
                        "name": "bartender_pick_cup",
                        "label": "恶魔选杯",
                        "description": "以恶魔酒保身份从剩余未选杯子中选择一杯",
                        "params": {"cup": {"type": "enum", "values": slots}},
                    }
                )
        return actions

    # Human player seat actions (`player_1`).
    ui = raw.get("ui") if isinstance(raw.get("ui"), dict) else None
    buttons = ui.get("buttons") if (ui and isinstance(ui.get("buttons"), list)) else []
    help_topic_labels = {
        "drink_deck": "酒单",
        "fam_trick": "梵诡",
        "round": "回合",
        "coin": "金币",
        "drunk_trick": "酒诡",
        "active_fam_trick": "生效中的梵诡",
        "bar_drink": "陪我喝一杯",
        "level": "等级",
        "soul_trick": "灵魂酒诡",
    }

    def _with_help(acts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if mode in ("help_dialog", "tutorial_dialog", "duel_waiting", "idle"):
            return acts
        raw_topics = raw.get("help_topics")
        if not isinstance(raw_topics, list):
            return acts
        topics = [str(t) for t in raw_topics if isinstance(t, str) and t]
        if not topics:
            return acts
        desc_topics = ", ".join(f"{t}={help_topic_labels.get(t, t)}" for t in topics)
        acts.append(
            {
                "name": "open_help",
                "label": "查看规则帮助(?)",
                "description": f"打开当前界面可用的规则帮助弹窗（可选：{desc_topics}）",
                "params": {"topic": {"type": "enum", "values": topics}},
            }
        )
        return acts

    if mode in UI_MODES:
        if mode == "comic_event":
            dlg = raw.get("dialogue") if isinstance(raw.get("dialogue"), dict) else {}
            if dlg.get("visible") and str(dlg.get("text") or "").strip():
                actions.append(
                    {
                        "name": "dialogue_next",
                        "label": "继续对话",
                        "description": "推进当前剧情对话到下一句",
                        "params": {},
                    }
                )
            else:
                actions.append(
                    {
                        "name": "wait",
                        "label": "等待演出",
                        "description": "等待当前漫画/过场演出自动推进（不想跳过时使用）",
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
                        "name": "click_nav",
                        "label": "点击菜单按钮",
                        "description": f"点击当前界面的可用按钮（可选：{labels}）",
                        "params": {
                            "button_index": {
                                "type": "enum",
                                "values": indices,
                            }
                        },
                    }
                )
        if mode in BACKABLE_UI_MODES:
            actions.append(
                {
                    "name": "ui_back",
                    "label": "返回/取消",
                    "description": "关闭或返回当前弹窗/子菜单",
                    "params": {},
                }
            )
        return _with_help(actions)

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
                    "name": "search_interact",
                    "label": "前往调查地点",
                    "description": f"直接前往并调查目标地点（当前共 {len(available_spots)} 处可交互，区域与动作名见 state.search.spots）",
                    "params": {
                        "spot": {"type": "enum", "values": available_spots}
                    },
                }
            )
        if raw.get("can_open_game_menu") is True:
            actions.append(
                {
                    "name": "open_game_menu",
                    "label": "打开暂停菜单",
                    "description": "打开 ESC 暂停菜单（查看状态、酒诡图鉴、设置、返回标题或退出游戏）",
                    "params": {},
                }
            )
        return _with_help(actions)

    if mode == "board_reroll":
        actions.append(
            {
                "name": "board_accept",
                "label": "锁定本轮三杯酒",
                "description": "接受当前发出的 3 杯酒并进入洗牌",
                "params": {},
            }
        )
        actions.append(
            {
                "name": "board_reroll",
                "label": "重随换杯 (Change)",
                "description": "放弃当前 3 杯酒并花金币重新发 3 杯（每次重随费用递增）",
                "params": {},
            }
        )
        return _with_help(actions)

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
                    "name": "use_trick",
                    "label": "使用酒诡卡",
                    "description": f"打出手中指定下标的可用酒诡卡（可选：{labels}）",
                    "params": {
                        "index": {
                            "type": "enum",
                            "values": usable,
                        }
                    },
                }
            )
        blocked_cards = [
            f"{c.get('index')}={c.get('name', '?')}({c.get('deny_reason') or '不可用'})"
            for c in hand
            if isinstance(c, dict) and c not in usable_cards
        ]
        skip_desc = "不使用酒诡卡（或结束出卡阶段），进入选杯阶段"
        if blocked_cards:
            skip_desc += f"（当前不可用手牌：{', '.join(blocked_cards)}）"
        actions.append(
            {
                "name": "skip_trick",
                "label": "跳过出卡进入选杯",
                "description": skip_desc,
                "params": {},
            }
        )
        return _with_help(actions)

    if mode == "trick_target":
        glasses = raw.get("glasses") if isinstance(raw.get("glasses"), list) else []
        selectable_slots = [
            _cup(str(g["slot"]))
            for g in glasses
            if isinstance(g, dict) and g.get("present") and g.get("slot") in ("left", "center", "right")
        ]
        if selectable_slots:
            actions.append(
                {
                    "name": "pick_cup",
                    "label": "选择技能目标酒杯",
                    "description": "为当前发动的酒诡卡选择目标酒杯（参数 cup 取值 left / mid / right，其中 mid 对应 state.glasses 中的 slot='center'）",
                    "params": {"cup": {"type": "enum", "values": selectable_slots}},
                }
            )
        if raw.get("trick_cancel_available") is True:
            actions.append(
                {
                    "name": "cancel_trick",
                    "label": "取消酒诡卡",
                    "description": "取消当前正在选目标的酒诡卡，返回出卡阶段",
                    "params": {},
                }
            )
        return _with_help(actions)

    if mode == "select_glass":
        glasses = raw.get("glasses") if isinstance(raw.get("glasses"), list) else []
        selectable_slots = [
            _cup(str(g["slot"]))
            for g in glasses
            if isinstance(g, dict) and g.get("present") and g.get("slot") in ("left", "center", "right") and g.get("selected_by") == "none"
        ]
        if selectable_slots:
            actions.append(
                {
                    "name": "pick_cup",
                    "label": "选择酒杯",
                    "description": "从桌面上尚未被选中的杯子中选择一杯（参数 cup 取值 left / mid / right，其中 mid 对应 state.glasses 中的 slot='center'）",
                    "params": {"cup": {"type": "enum", "values": selectable_slots}},
                }
            )
        return _with_help(actions)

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
                    "name": "toggle_discard",
                    "label": "勾选/取消弃牌",
                    "description": f"切换指定手牌的弃牌勾选状态（当前已选 {sel_cnt}/{req_cnt}；手牌：{labels}）",
                    "params": {"index": {"type": "enum", "values": idx_vals}},
                }
            )
        can_confirm = discard_info.get("can_confirm") if "can_confirm" in discard_info else True
        if can_confirm:
            actions.append(
                {
                    "name": "confirm_discard",
                    "label": "确认弃牌",
                    "description": "确认当前选中的溢出弃牌",
                    "params": {},
                }
            )
        return _with_help(actions)

    if mode == "dialogue":
        actions.append(
            {
                "name": "dialogue_next",
                "label": "推进对话",
                "description": "快进或继续当前剧情对话",
                "params": {},
            }
        )
        return actions

    if mode in ("duel_waiting", "idle"):
        actions.append(
            {
                "name": "wait",
                "label": "等待动画/结算",
                "description": "当前正在播放动画或对手行动。等待服务端推送变化，超时可用 wait 刷新。",
                "params": {},
            }
        )
        return actions

    return actions


def project(raw: dict[str, Any], seat_id: str | None) -> tuple[dict, dict, dict]:
    """Project only fields visible to this seat. Public observers have no hand."""
    if not raw:
        return {}, {}, {"mode": "disconnected", "summary": "等待游戏桥接数据"}
    spectator = seat_id is None
    is_bartender = seat_id == SEAT_BARTENDER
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

    # 3D exploration hotspots (strip omniscient_soul_id for player/public).
    search_spots_pub: list[dict[str, Any]] = []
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
                "description": SEARCH_POINT_DESCRIPTIONS.get(pid, sname),
                "interacted": bool(sp.get("interacted")),
                "can_interact": bool(sp.get("can_interact")),
                "inside_fam_room": inside_fam,
                "focused": bool(sp.get("focused")),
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
        self_private = {} if spectator else {"hand": hand_raw}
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
            "spots": [s for s in search_spots_pub if s["can_interact"]] if mode == "search_mode" else [],
        },
        "dialogue": (
            raw.get("dialogue")
            if (mode in ("dialogue", "comic_event") and isinstance(raw.get("dialogue"), dict))
            else {"visible": False, "waiting_for_next": False, "text": ""}
        ),
        "ui": _sanitize_ui_for_view(raw.get("ui"), mode=mode) if not is_bartender else None,
    }
    discard_raw = raw.get("discard")
    if not is_bartender and isinstance(discard_raw, dict) and (mode == "discard" or discard_raw.get("active")):
        world["discard"] = {
            "active": bool(discard_raw.get("active", mode == "discard")),
            "required_count": int(discard_raw.get("required_count") or 0),
            "selected_count": int(discard_raw.get("selected_count") or 0),
            "can_confirm": bool(discard_raw.get("can_confirm")),
            "message": str(discard_raw.get("message") or ""),
            "selected_indices": list(discard_raw.get("selected_indices") or []),
        }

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
        elif mode == "hand_choice":
            ui_info = raw.get("ui") if isinstance(raw.get("ui"), dict) else {}
            ui_txt = str(ui_info.get("text") or "").strip()
            if ui_txt:
                summary = f"{base_duel_summary} | {ui_txt[:90]}"
            else:
                btn_labels = " / ".join(
                    str(b.get("label") or "")
                    for b in (ui_info.get("buttons") or [])
                    if isinstance(b, dict)
                )
                summary = f"{base_duel_summary} | 选择: {btn_labels}"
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
    elif (world.get("dialogue") or {}).get("visible"):
        summary = f"[dialogue] {(raw.get('dialogue') or {}).get('text', '')[:80]}"
    else:
        summary = f"[{mode}] 等待可交互画面..."

    world["summary"] = summary
    world["player"] = opponents[0] if is_bartender else self_public
    world["bartender"] = self_public if is_bartender else opponents[0]
    return _strip_forbidden_keys(self_private), _strip_forbidden_keys(self_public), _strip_forbidden_keys(world)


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


class Rejected(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class PukeyGame(GameAdapter):
    """A single immutable IPC snapshot backs every projection of a given seq."""

    game_name = "pukey-goddess-shot-trick"
    http_data = True
    rules = RULES_SUMMARY_PLAYER + "\n" + RULES_SUMMARY_BARTENDER

    def __init__(self, backend: FileIPCBackend | MockStateBackend, players: int = 1,
                 destructive_guard: bool = True):
        super().__init__()
        self.backend = backend
        self.max_players = players
        self.destructive_guard = destructive_guard
        self.mock = isinstance(backend, MockStateBackend)
        self.raw: dict = {}
        self._history: list[dict] = []
        self._seed: int | str = 0

    def on_start(self):
        self._history.clear()
        self._adopt(self.backend.read_state() or {})
        # A single event string is broadcast to both seats by the SDK.
        # Their summaries are private to the projected state of each seat.
        return None

    def on_reset(self, seed=None):
        if not self.mock:
            raise ValueError("Live games cannot be reset over the wire.")
        self.winner = None
        self._seed = 0 if seed is None else seed
        self.backend = MockStateBackend(self.max_players, self.backend.scenario)
        return self.on_start()

    def _adopt(self, raw: dict):
        self.raw = raw
        self.active_seat = raw.get("active_seat") or SEAT_PLAYER
        if self.mock and raw:
            for role, winner in (("player", SEAT_BARTENDER), ("bartender", SEAT_PLAYER)):
                if raw[role]["busted"]:
                    self.finish(winner)
                    return
            if not _build_available_actions(raw, self.active_seat):
                self.finish()

    def get_state(self, seat):
        private, public, state = project(self.raw, seat)
        if self.phase == "finished":
            state.update(status="finished", active_seat=None, winner=self.winner,
                         summary="模拟演示已结束，请重置或重新开局。")
        return private, public, state

    def get_public_state(self):
        return self.get_state(None)[2]

    def build_spectator_frame(self, view="public", target_seat=None):
        if self.phase == "waiting":
            return {"type": "frame", "seq": 0, "phase": "waiting", "role": "spectator",
                    "view": view, "state": {}, "actions": []}
        frame = super().build_spectator_frame(view, target_seat)
        if view == "omniscient":
            # The SDK owns state.players. Only this authenticated view gets the truth table.
            frame["state"]["revealed"] = {
                "glasses": [
                    {"slot": g["slot"], "true_drink": _strip_forbidden_keys(g.get("omniscient_drink"))}
                    for g in self.raw.get("glasses") or [] if isinstance(g, dict) and "slot" in g
                ],
                "search_spots": [
                    {"point_id": s["point_id"], "spot": _spot_name(s["point_id"]),
                     "true_soul_id": s.get("omniscient_soul_id")}
                    for s in (self.raw.get("search") or {}).get("spots") or []
                    if isinstance(s, dict) and isinstance(s.get("point_id"), int)
                ],
            }
        return frame

    def get_actions(self, seat):
        if not self.raw:
            return []
        raw = self.raw
        if self.destructive_guard and isinstance(raw.get("ui"), dict):
            ui = raw["ui"]
            safe = [b for b in ui.get("buttons") or [] if isinstance(b, dict) and not b.get("destructive")]
            raw = {**raw, "ui": {**ui, "buttons": safe}}
        actions = _build_available_actions(raw, seat)
        for spec in actions:
            for param in spec.get("params", {}).values():
                if param["type"] == "enum":
                    param["values"] = list(dict.fromkeys(param["values"]))
        return actions

    def apply_action(self, seat, seq, name, params):
        # Keep SDK validation, turn checks and sequence numbers. Only translate
        # adapter failures to the five in-game codes (never fabricate a success).
        try:
            return super().apply_action(seat, seq, name, params)
        except Rejected as exc:
            return False, exc.code, str(exc), {}

    def _events(self, previous: dict) -> dict:
        return {s: _diff_state_events(previous, self.raw, s) for s in self.players}

    def on_action(self, seat, name, params):
        previous = self.raw
        current = self.backend.read_state() or {}
        if name == "dialogue_next" and previous.get("mode") in ("dialogue", "comic_event") and (
            current and current.get("mode") not in ("dialogue", "comic_event")
        ):
            self._adopt(current)
            return "对话已自动推进"
        if name != "wait" and decision_state(previous) != decision_state(current):
            raise Rejected("stale_frame", "The game changed during this decision.")
        ipc_params = params
        if name == "search_interact":
            point = next((s for s in current["search"]["spots"]
                          if _spot_name(s["point_id"]) == params["spot"] and s.get("can_interact")), None)
            if point is None:
                raise Rejected("illegal_action", "Location is no longer available.")
            ipc_params = {"point_id": point["point_id"]}
        if name != "wait":
            ok, code, detail = self.backend.send_command(name, ipc_params, expected_state=previous)
            if not ok:
                raise Rejected(code if code in {"invalid_params", "stale_frame"} else "illegal_action", detail)
            current = self.backend.read_state() if self.mock else self.backend.settled_state
            if not current:
                raise Rejected("illegal_action", "No settled state received.")
        self._adopt(current)
        if self.mock:
            self._history.append({"seat": seat, "name": name, "params": params,
                                  "seq": self._seqs[seat] + 1, "state": self.get_public_state()})
        return self._events(previous)

    def refresh(self) -> dict:
        """Publish unsolicited engine changes once, without treating ticks as actions."""
        current = self.backend.read_state() or {}
        if decision_state(current) == decision_state(self.raw):
            return {}
        previous = self.raw
        self._adopt(current)
        events = self._events(previous)
        return {s: self.build_frame(s, events[s]) for s in self.players}

    def get_http_query(self, seat, view, topic):
        if topic == "state":
            if seat:
                return self.build_snapshot_frame(seat)
            return self.build_spectator_frame(view)
        if topic == "hand":
            if seat != SEAT_PLAYER:
                raise PermissionError
            return {"hand": self.get_state(seat)[0].get("hand", [])}
        return None

    def get_replay(self):
        if self.mock and self.phase == "finished":
            return {"type": "replay", "v": self.protocol_version, "game": self.game_name,
                    "seed": self._seed, "winner": self.winner, "steps": len(self._history),
                    "history": list(self._history)}

    def on_debug_state(self, patch):
        # Local test controls deliberately cannot set private data, seq or arbitrary attributes.
        if not self.mock or self.phase != "playing":
            raise ValueError("Start a mock game first.")
        limits = {"coins": 999999, "player_alc": self.backend.player_max,
                  "bartender_alc": self.backend.bartender_max}
        if not patch or any(k not in limits or type(v) is not int or not 0 <= v <= limits[k]
                            for k, v in patch.items()):
            raise ValueError("Expected bounded integer coins, player_alc or bartender_alc.")
        for k, v in patch.items():
            setattr(self.backend, k, v)
        self._adopt(self.backend.read_state())
        return dict(patch)
