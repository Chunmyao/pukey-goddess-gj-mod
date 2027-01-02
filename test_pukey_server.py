"""Offline GameJack adapter regression suite for PUKEY GODDESS SHOT TRICK."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gamejack import (
    GameJackClient,
    PROTOCOL_VERSION,
    list_live_instances,
    run_conformance,
    validate_frame,
)

from pukey_game import (
    ACTION_DEFS_PUKEY,
    SEAT_BARTENDER,
    SEAT_PLAYER,
    UI_MODES,
    MockStateBackend,
    PukeyGame,
    _build_available_actions,
    _diff_state_events,
    project_actor_state,
)
from pukey_gj_server import _apply_control_command, make_server

ROOT = Path(__file__).resolve().parent


async def _recv_until(
    client: GameJackClient,
    target_type: str,
    *,
    req_id: str | None = None,
    actor: str | None = None,
    timeout: float = 5.0,
) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError(f"Timed out waiting for {target_type!r} (id={req_id!r}, actor={actor!r})")
        msg = await client.recv(timeout=remaining)
        if msg.get("type") == "frame":
            validate_frame(msg, action_defs=ACTION_DEFS_PUKEY, expected_actor=msg.get("actor"))
        if msg.get("type") == target_type:
            if (req_id is None or msg.get("id") == req_id) and (actor is None or msg.get("actor") == actor):
                return msg


def _make_state(raw: dict, actor: str = SEAT_PLAYER) -> tuple[dict, list[dict]]:
    game = PukeyGame(MockStateBackend(), 2)
    game._adopt(raw)
    acts = game._get_guarded_actions(actor)
    state = project_actor_state(raw, actor, available_actions=acts, finished=game.finished, winner=game.winner)
    return state, acts


def check_widgets() -> dict:
    cases = [
        ("title_menu", ["新游戏", "设置", "制作人员", "退出游戏"], False),
        ("difficulty_select", ["普通难度", "困难难度", "确认", "取消"], True),
        ("confirm_dialog", ["确认", "取消"], True),
        ("tutorial_dialog", ["确定"], False),
        ("item_get", ["确定"], False),
        ("growth_screen", ["继续"], False),
        ("soul_result", ["确定"], False),
        ("credits_dialog", ["返回"], True),
        ("settings_menu", ["保存/确定", "返回", "恢复默认", "手柄设置"], True),
        ("coin_flip", ["停止硬币"], False),
        ("tips_list", ["上一页", "下一页", "返回"], True),
        ("trick_list", ["返回"], True),
        ("status_check", ["返回"], True),
        ("hand_choice", ["答应", "拒绝"], False),
    ]
    for mode, labels, expect_back in cases:
        raw = {
            "mode": mode,
            "active_seat": SEAT_PLAYER,
            "ui": {
                "kind": mode,
                "class_name": f"Mock_{mode}",
                "text": "mock",
                "buttons": [{"index": i, "label": lb, "class_name": "MockBtn"} for i, lb in enumerate(labels)],
            },
        }
        acts = _build_available_actions(raw, SEAT_PLAYER)
        names = [a["name"] for a in acts]
        assert "click_nav" in names, f"{mode}: missing click_nav"
        cn = next(a for a in acts if a["name"] == "click_nav")
        assert cn["params"]["button_index"] == {"type": "enum", "values": list(range(len(labels)))}
        assert ("ui_back" in names) is expect_back, f"{mode}: ui_back mismatch (got {names})"

    locked_raw = {
        "mode": "title_menu",
        "active_seat": SEAT_PLAYER,
        "ui": {
            "kind": "title_menu",
            "text": "",
            "buttons": [
                {"index": 0, "label": "新游戏"},
                {"index": 1, "label": "挑战模式", "enabled": False, "lock_reason": "未解锁"},
                {"index": 2, "label": "删除存档", "destructive": True},
            ],
        },
    }
    locked_acts = _build_available_actions(locked_raw, SEAT_PLAYER)
    locked_cn = next(a for a in locked_acts if a["name"] == "click_nav")
    assert locked_cn["params"]["button_index"] == {"type": "enum", "values": [0, 2]}
    assert "[危险]" in locked_cn["description"]

    comic_raw = {
        "mode": "comic_event",
        "active_seat": SEAT_PLAYER,
        "dialogue": {"visible": True, "waiting_for_next": True, "text": "测试对话"},
        "ui": {
            "kind": "comic_event",
            "class_name": "WB_ComicEvent_C",
            "text": "",
            "buttons": [{"index": 0, "label": "跳过", "class_name": "WB_Common_SkipButton_C"}],
        },
    }
    comic_acts = [a["name"] for a in _build_available_actions(comic_raw, SEAT_PLAYER)]
    assert "dialogue_next" in comic_acts and "click_nav" in comic_acts

    # Ending mode mirrors comic_event: dialogue_next with text, wait without text.
    ending_dlg = _build_available_actions(
        {"mode": "ending", "active_seat": SEAT_PLAYER, "dialogue": {"visible": True, "text": "结局台词"}},
        SEAT_PLAYER,
    )
    assert [a["name"] for a in ending_dlg] == ["dialogue_next"]
    ending_wait = _build_available_actions({"mode": "ending", "active_seat": SEAT_PLAYER}, SEAT_PLAYER)
    assert [a["name"] for a in ending_wait] == ["wait"]

    # Reward accept banner with no buttons exposes dialogue_next instead of softlocking.
    ra_acts = _build_available_actions(
        {"mode": "reward_accept", "active_seat": SEAT_PLAYER, "ui": {"kind": "reward_accept", "text": "获得奖励", "buttons": []}},
        SEAT_PLAYER,
    )
    assert [a["name"] for a in ra_acts] == ["dialogue_next"]

    # Any UI mode whose buttons are temporarily fading/empty falls back to wait (never dead-end []).
    fading_acts = _build_available_actions(
        {"mode": "tutorial_dialog", "active_seat": SEAT_PLAYER, "ui": {"kind": "tutorial_dialog", "text": "提示", "buttons": []}},
        SEAT_PLAYER,
    )
    assert [a["name"] for a in fading_acts] == ["wait"]

    s_no_menu = _build_available_actions(
        {"mode": "search_mode", "active_seat": SEAT_PLAYER, "search": {"spots": [{"point_id": 15, "can_interact": True}]}},
        SEAT_PLAYER,
    )
    assert [a["name"] for a in s_no_menu] == ["search_interact"]
    s_with_menu = _build_available_actions(
        {
            "mode": "search_mode",
            "active_seat": SEAT_PLAYER,
            "can_open_game_menu": True,
            "search": {"spots": [{"point_id": 15, "can_interact": True}]},
        },
        SEAT_PLAYER,
    )
    assert [a["name"] for a in s_with_menu] == ["search_interact", "open_game_menu"]

    trick_raw = {
        "mode": "trick_phase",
        "active_seat": SEAT_PLAYER,
        "hand": [{"index": 0, "skill_id": 1, "name": "查验", "sealed": False, "can_select": True}],
        "glasses": [{"slot": "left", "present": True, "selected_by": "none"}],
    }
    trick_acts = [a["name"] for a in _build_available_actions(trick_raw, SEAT_PLAYER)]
    assert "use_trick" in trick_acts and "skip_trick" in trick_acts and "pick_cup" not in trick_acts

    trick_target_raw = {
        "mode": "trick_target",
        "active_seat": SEAT_PLAYER,
        "trick_cancel_available": True,
        "glasses": [
            {"slot": "left", "present": True, "selected_by": "none"},
            {"slot": "center", "present": True, "selected_by": "none"},
            {"slot": "right", "present": True, "selected_by": "none"},
        ],
    }
    trick_target_acts = [a["name"] for a in _build_available_actions(trick_target_raw, SEAT_PLAYER)]
    assert trick_target_acts == ["pick_cup", "cancel_trick"]

    help_acts = _build_available_actions(
        {"mode": "board_reroll", "active_seat": SEAT_PLAYER, "help_topics": ["drink_deck", "fam_trick", "coin"]},
        SEAT_PLAYER,
    )
    oh = next((a for a in help_acts if a["name"] == "open_help"), None)
    assert oh is not None and oh["params"]["topic"] == {"type": "enum", "values": ["drink_deck", "fam_trick", "coin"]}

    help_dialog_acts = _build_available_actions(
        {
            "mode": "help_dialog",
            "active_seat": SEAT_PLAYER,
            "help_topics": ["drink_deck"],
            "ui": {"kind": "help_dialog", "text": "帮助", "buttons": [{"index": 0, "label": "确定"}]},
        },
        SEAT_PLAYER,
    )
    assert all(a["name"] != "open_help" for a in help_dialog_acts)

    # Cross-check: every widget kind declared in main.lua detect_top_ui() must exist in UI_MODES.
    lua_src = (ROOT / "ue4ss_mod" / "GameJackBridge" / "scripts" / "main.lua").read_text(encoding="utf-8")
    m_block = re.search(r"local priority = \{(.*?)\n\s*\}", lua_src, re.S)
    assert m_block, "detect_top_ui priority table not found in main.lua"
    lua_kinds = set(re.findall(r'^\s*\{\s*"[^"]+"\s*,\s*"([^"]+)"', m_block.group(1), re.M))
    assert not (lua_kinds - UI_MODES)
    for token in (
        "Button_StreamGuide",
        "Button_Discord",
        "Button_Twitter",
        "Button_Issue",
        "widget_chain_visible",
        "external_link",
        "IA_Interact",
        "has_any_dialogue_cmd",
        "is_one_time_reward_spot",
        "read_fallback_dialogue_text",
        "bIsSpendSearchCost",
        "HasPendingChanges",
        "IsItemEnabled",
        "b.selected == true",
        "build_settings_snapshot",
        "SETTING_ITEM_DEFS",
        'elseif action == "set_setting" then',
        'elseif action == "settings_save" then',
        'elseif action == "settings_reset" then',
    ):
        assert token in lua_src, f"missing {token!r} in main.lua"

    # Legacy settings_menu fallback (no structured state.settings): guards still apply.
    settings_raw = {
        "mode": "settings_menu",
        "active_seat": SEAT_PLAYER,
        "ui": {
            "kind": "settings_menu",
            "text": "当前页签: 常规设置 | 无未保存修改",
            "buttons": [
                {"index": 0, "label": "常规设置", "selected": True},
                {"index": 1, "label": "声音设置"},
                {"index": 2, "label": "保存/确定"},
                {"index": 3, "label": "返回"},
                {"index": 4, "label": "恢复默认"},
                {"index": 5, "label": "手柄设置"},
                {"index": 6, "label": "分辨率=1920x1080", "enabled": False, "lock_reason": "当前不可调整"},
            ],
        },
    }
    s_state, _ = _make_state(settings_raw)
    assert s_state["action_options"]["click_nav"]["button_index"] == [0, 1, 2, 3]
    s_btns = {b["index"]: b for b in s_state["ui"]["buttons"]}
    assert s_btns[0].get("selected") is True
    assert s_btns[4].get("destructive") is True
    assert s_btns[5].get("external_link") is True
    assert s_btns[6].get("enabled") is False

    # Semantic settings_menu (Option B): no click_nav/ui redundancy, dynamic item/index bounds, pending save, destructive reset guard.
    semantic_settings_raw = {
        "mode": "settings_menu",
        "active_seat": SEAT_PLAYER,
        "ui": {"kind": "settings_menu", "text": "redundant", "buttons": [{"index": 0, "label": "返回"}]},
        "settings": {
            "active_tab": "basic",
            "has_pending_changes": False,
            "items": [
                {"item": "quality", "tab": "basic", "label": "画质", "selected_index": 1, "value": "中", "options": ["低", "中", "高"]},
                {"item": "resolution", "tab": "basic", "label": "分辨率", "selected_index": 0, "value": "1920x1080", "options": ["1920x1080"], "enabled": False},
                {"item": "language", "tab": "language", "label": "语言", "selected_index": 2, "value": "简体中文", "options": ["English", "日本語", "简体中文"]},
            ],
        },
    }
    sem_game = PukeyGame(MockStateBackend(), 1, destructive_guard=True)
    sem_game._adopt(semantic_settings_raw)
    sem_acts = [a["name"] for a in sem_game._get_guarded_actions(SEAT_PLAYER)]
    assert sem_acts == ["set_setting", "ui_back"], f"unexpected semantic actions: {sem_acts}"
    sem_state = sem_game.build_actor_state(SEAT_PLAYER)
    assert "settings" in sem_state and "ui" not in sem_state
    assert sem_state["action_options"]["set_setting"]["item"] == ["quality", "language"]
    assert "页签:basic" in sem_state["summary"] and "未保存:否" in sem_state["summary"]
    assert sem_game._validate_dynamic_params(SEAT_PLAYER, "set_setting", {"item": "quality", "index": 2})[0] is True
    assert sem_game._validate_dynamic_params(SEAT_PLAYER, "set_setting", {"item": "quality", "index": 3})[:2] == (False, "invalid_params")
    assert sem_game._validate_dynamic_params(SEAT_PLAYER, "set_setting", {"item": "quality", "index": -1})[:2] == (False, "invalid_params")
    assert sem_game._validate_dynamic_params(SEAT_PLAYER, "set_setting", {"item": "quality", "index": True})[:2] == (False, "invalid_params")
    assert sem_game._validate_dynamic_params(SEAT_PLAYER, "set_setting", {"item": "resolution", "index": 0})[:2] == (False, "invalid_params")
    assert sem_game._validate_dynamic_params(SEAT_PLAYER, "settings_reset", {"tab": "basic"})[:2] == (False, "not_controllable")

    # With pending changes and destructive_guard=False, both settings_save and settings_reset appear.
    semantic_pending = json.loads(json.dumps(semantic_settings_raw))
    semantic_pending["settings"]["has_pending_changes"] = True
    sem_game_open = PukeyGame(MockStateBackend(), 1, destructive_guard=False)
    sem_game_open._adopt(semantic_pending)
    open_acts = [a["name"] for a in sem_game_open._get_guarded_actions(SEAT_PLAYER)]
    assert open_acts == ["set_setting", "settings_save", "settings_reset", "ui_back"], open_acts
    assert sem_game_open._validate_dynamic_params(SEAT_PLAYER, "settings_reset", {"tab": "sound"})[0] is True
    return locked_raw


def check_skills() -> None:
    base_raw = {
        "mode": "discard",
        "active_seat": SEAT_PLAYER,
        "in_main_game": True,
        "turn": 4,
        "coins": 220,
        "player": {"alcohol": 3, "alcohol_max": 15, "busted": False},
        "bartender": {"alcohol": 5, "alcohol_max": 18, "busted": False},
        "active_fam_rules": [{"skill_id": 201, "name": "暴饮规则", "description": "每回合最后一杯酒精度+2"}],
        "hand": [
            {"index": 0, "skill_id": 101, "name": "查验", "description": "翻开1杯暗杯查看酒种", "discard_selected": False},
            {"index": 1, "skill_id": 102, "name": "双杯双饮", "description": "本回合连续饮用两杯", "discard_selected": False},
        ],
        "discard": {
            "active": True,
            "required_count": 1,
            "selected_count": 0,
            "can_confirm": False,
            "message": "请选择1张手牌丢弃",
            "selected_indices": [],
        },
    }
    s1, acts1 = _make_state(base_raw)
    assert s1["hand"][0]["description"] == "翻开1杯暗杯查看酒种"
    assert s1["active_fam_rules"][0]["description"] == "每回合最后一杯酒精度+2"
    assert s1["discard"]["can_confirm"] is False
    assert [a["name"] for a in acts1] == ["toggle_discard"]
    assert s1["action_options"]["toggle_discard"]["index"] == [0, 1]

    raw_ready = json.loads(json.dumps(base_raw))
    raw_ready["hand"][1]["discard_selected"] = True
    raw_ready["discard"]["selected_count"] = 1
    raw_ready["discard"]["can_confirm"] = True
    raw_ready["discard"]["selected_indices"] = [1]
    s2, acts2 = _make_state(raw_ready)
    assert [a["name"] for a in acts2] == ["toggle_discard", "confirm_discard"]
    assert "已选 1/1 (可确认)" in s2["summary"]


class PukeyServerTests(unittest.IsolatedAsyncioTestCase):
    async def room(self, **kw):
        kw.setdefault("register_instance", False)
        srv = make_server(mock=True, port=0, **kw)
        bound = await srv.start()
        self.addAsyncCleanup(srv.stop)
        self.uri = f"ws://127.0.0.1:{bound}"
        return srv

    async def test_01_single_duel_conformance_and_dedup(self):
        await self.room(players=1)
        res = await run_conformance(self.uri, actors=1, check_leave=True)
        self.assertEqual(res["protocol"], PROTOCOL_VERSION)
        joined_text = " | ".join(res["passed"])
        self.assertIn("seq_stale", joined_text)
        self.assertIn("not_controllable", joined_text)
        self.assertIn("Voluntary leave", joined_text)

        # Fresh room for gameplay & settled seq dedup assertions
        with self.assertRaises(ValueError):
            make_server(mock=False, players=2)
        await self.room(players=1)
        async with GameJackClient(self.uri) as client:
            joined = await client.connect()
            self.assertEqual(joined["v"], PROTOCOL_VERSION)
            self.assertNotIn("bartender_pick_cup", joined["action_defs"])
            first = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(first["exposed"], {"name": "select_glass", "actions": ["pick_cup"]})
            self.assertEqual(first["state"]["action_options"]["pick_cup"]["cup"], ["left", "mid", "right"])
            self.assertEqual([g["known"] for g in first["state"]["glasses"]], [True, False, False])
            self.assertTrue(all(g["drink"] is None for g in first["state"]["glasses"][1:]))

            # Submit pick_cup(mid)
            await client.act("pick_cup", {"cup": "mid"}, req_id="req_mid", actor=SEAT_PLAYER, state_seq=first["seq"])
            ack = await _recv_until(client, "ack", req_id="req_mid")
            self.assertTrue(ack["ok"])
            f2 = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertGreater(f2["seq"], first["seq"])
            self.assertEqual(f2["state"]["player"]["alcohol"], 9)
            self.assertIn("+5", f2["state"]["events"][0]["text"])

            # Dedup replay with same req_id returns cached ok ack
            await client.act("pick_cup", {"cup": "mid"}, req_id="req_mid", actor=SEAT_PLAYER, state_seq=first["seq"])
            dup_ack = await _recv_until(client, "ack", req_id="req_mid")
            self.assertTrue(dup_ack["ok"])

            # Stale seq rejection carries current_seq
            await client.act("pick_cup", {"cup": "left"}, req_id="req_stale", actor=SEAT_PLAYER, state_seq=first["seq"])
            stale_ack = await _recv_until(client, "ack", req_id="req_stale")
            self.assertFalse(stale_ack["ok"])
            self.assertEqual(stale_ack["code"], "seq_stale")
            self.assertEqual(stale_ack["current_seq"], f2["seq"])

    async def test_02_search_mode_spots_and_hidden_souls(self):
        await self.room(scenario="search")
        async with GameJackClient(self.uri) as client:
            await client.connect()
            f = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(f["exposed"], {"name": "search_mode", "actions": ["search_interact"]})
            self.assertEqual(f["state"]["search"]["remaining_searches"], 3)
            self.assertEqual(
                f["state"]["action_options"]["search_interact"]["spot"],
                ["Gramophone", "CounterShelf", "DoorToBar"],
            )
            self.assertNotIn("Soul_", json.dumps(f))

            await client.act(
                "search_interact",
                {"spot": "Gramophone"},
                req_id="req_s1",
                actor=SEAT_PLAYER,
                state_seq=f["seq"],
            )
            ack = await _recv_until(client, "ack", req_id="req_s1")
            self.assertTrue(ack["ok"])
            f2 = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(f2["state"]["search"]["remaining_searches"], 2)
            self.assertNotIn("Gramophone", f2["state"]["action_options"]["search_interact"]["spot"])

    async def test_03_dual_visibility_turns_and_conformance(self):
        await self.room(players=2)
        res = await run_conformance(self.uri, actors=2, check_leave=True)
        self.assertEqual(res["actors"], [SEAT_PLAYER, SEAT_BARTENDER])

        await self.room(players=2)
        async with GameJackClient(self.uri) as client:
            joined = await client.connect(count=2)
            self.assertIn("bartender_pick_cup", joined["action_defs"])
            self.assertEqual([a["actor"] for a in joined["actors"]], [SEAT_PLAYER, SEAT_BARTENDER])
            init_frames: dict[str, dict] = {}
            while len(init_frames) < 2:
                f = await _recv_until(client, "frame")
                init_frames[f["actor"]] = f
            p = init_frames[SEAT_PLAYER]
            d = init_frames[SEAT_BARTENDER]

            # Strict per-actor visibility isolation
            self.assertEqual([(g["drink"] or {}).get("drink_id") for g in p["state"]["glasses"]], [10, None, None])
            self.assertEqual([(g["drink"] or {}).get("drink_id") for g in d["state"]["glasses"]], [None, 20, None])
            self.assertIn("hand", p["state"])
            self.assertNotIn("hand", d["state"])
            self.assertNotIn("ui", d["state"])
            self.assertEqual(d["exposed"]["actions"], [])

            # Out-of-turn bartender rejected with not_controllable
            await client.act(
                "bartender_pick_cup",
                {"cup": "mid"},
                req_id="req_oot",
                actor=SEAT_BARTENDER,
                state_seq=d["seq"],
            )
            oot_ack = await _recv_until(client, "ack", req_id="req_oot")
            self.assertFalse(oot_ack["ok"])
            self.assertEqual(oot_ack["code"], "not_controllable")

            # Player acts -> bartender gets turn
            await client.act("pick_cup", {"cup": "left"}, req_id="req_p1", actor=SEAT_PLAYER, state_seq=p["seq"])
            self.assertTrue((await _recv_until(client, "ack", req_id="req_p1"))["ok"])
            d2 = await _recv_until(client, "frame", actor=SEAT_BARTENDER)
            self.assertEqual(d2["exposed"]["actions"], ["bartender_pick_cup"])

            await client.act(
                "bartender_pick_cup",
                {"cup": "mid"},
                req_id="req_b1",
                actor=SEAT_BARTENDER,
                state_seq=d2["seq"],
            )
            self.assertTrue((await _recv_until(client, "ack", req_id="req_b1"))["ok"])

            # Player finishes mock game by busting on right cup
            p3 = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            await client.act("pick_cup", {"cup": "right"}, req_id="req_p2", actor=SEAT_PLAYER, state_seq=p3["seq"])
            self.assertTrue((await _recv_until(client, "ack", req_id="req_p2"))["ok"])
            end_frames: dict[str, dict] = {}
            while len(end_frames) < 2:
                ef = await _recv_until(client, "frame")
                end_frames[ef["actor"]] = ef
            pf = end_frames[SEAT_PLAYER]
            df = end_frames[SEAT_BARTENDER]
            for f in (pf, df):
                self.assertEqual(f["exposed"], {"name": "finished", "actions": []})
                self.assertEqual(f["state"]["status"], "finished")
                self.assertIsNone(f["state"]["active_seat"])

    def test_04_widgets_skills_and_destructive_guard(self):
        raw = check_widgets()
        state, _ = _make_state(raw)
        self.assertEqual(state["action_options"]["click_nav"]["button_index"], [0])

        # Verify out-of-game title_menu drops stale duel/search/dialogue fields and guards both delete & quit.
        title_raw = {
            "mode": "title_menu",
            "in_main_game": False,
            "active_seat": SEAT_PLAYER,
            "round": 1,
            "turn": 0,
            "coins": 913,
            "fam_rule_gauge": 0,
            "fam_rule_gauge_max": 3,
            "is_challenge": False,
            "is_shuffled": False,
            "player": {"alcohol": 0, "alcohol_max": 0, "busted": False, "level": 1},
            "bartender": {"alcohol": 0, "alcohol_max": 0, "busted": False},
            "glasses": [{"slot": "left", "present": True, "selected_by": "none"}],
            "hand": [{"index": 0, "skill_id": 2, "name": "残余手牌"}],
            "dialogue": {"visible": False, "waiting_for_next": False, "text": ""},
            "ui": {
                "kind": "title_menu",
                "text": "Ver.1.0.2",
                "buttons": [
                    {"index": 0, "label": "新游戏"},
                    {"index": 1, "label": "继续游戏"},
                    {"index": 4, "label": "删除存档", "destructive": True},
                    {"index": 5, "label": "退出游戏"},
                    {"index": 6, "label": "直播相关规范", "external_link": True},
                    {"index": 7, "label": "Discord"},
                    {"index": 8, "label": "X (Twitter)"},
                    {"index": 9, "label": "问题反馈"},
                ],
            },
        }
        title_state, _ = _make_state(title_raw)
        self.assertEqual(set(title_state.keys()), {"mode", "summary", "ui", "action_options"})
        self.assertEqual(title_state["action_options"]["click_nav"]["button_index"], [0, 1])
        btn_by_idx = {b["index"]: b for b in title_state["ui"]["buttons"]}
        self.assertTrue(btn_by_idx[4].get("destructive"))
        self.assertTrue(btn_by_idx[5].get("destructive"))
        for ext_idx in (6, 7, 8, 9):
            self.assertTrue(btn_by_idx[ext_idx].get("external_link"))

        # Allowing external links exposes 6..9 while keeping destructive 4..5 guarded.
        ext_game = PukeyGame(MockStateBackend(), 1, destructive_guard=True, allow_external_links=True)
        ext_game._adopt(title_raw)
        ext_state = ext_game.build_actor_state(SEAT_PLAYER)
        self.assertEqual(ext_state["action_options"]["click_nav"]["button_index"], [0, 1, 6, 7, 8, 9])

        # Verify game_menu guards both 返回标题 and 退出游戏 under destructive_guard=True.
        gmenu_raw = {
            "mode": "game_menu",
            "in_main_game": False,
            "active_seat": SEAT_PLAYER,
            "ui": {
                "kind": "game_menu",
                "text": "",
                "buttons": [
                    {"index": 0, "label": "返回"},
                    {"index": 1, "label": "设置"},
                    {"index": 2, "label": "返回标题"},
                    {"index": 3, "label": "退出游戏"},
                ],
            },
        }
        gmenu_state, _ = _make_state(gmenu_raw)
        self.assertEqual(gmenu_state["action_options"]["click_nav"]["button_index"], [0, 1])
        gmenu_btns = {b["index"]: b for b in gmenu_state["ui"]["buttons"]}
        self.assertTrue(gmenu_btns[2].get("destructive"))
        self.assertTrue(gmenu_btns[3].get("destructive"))

        # Verify search_mode includes search/coins/player and omits duel-only fields.
        search_raw = MockStateBackend(players=1, scenario="search").read_state()
        search_state, _ = _make_state(search_raw)
        self.assertIn("search", search_state)
        self.assertIn("coins", search_state)
        self.assertEqual(set(search_state["player"].keys()), {"alcohol", "alcohol_max", "level", "hand_count"})
        for omitted in ("glasses", "dealt_drinks", "hand", "bartender", "opponents", "round", "turn", "fam_rule_gauge", "dialogue"):
            self.assertNotIn(omitted, search_state)
        check_skills()

    def test_05_recursive_canaries_and_isolation(self):
        canary_raw = {
            "mode": "game_menu",
            "in_main_game": False,
            "seed": "CANARY_SEED_999",
            "thought": "CANARY_THOUGHT_888",
            "debug_extra": "CANARY_DEBUG_777",
            "_internal_trace": "CANARY_INTERNAL_666",
            "omniscient_extra": "CANARY_OMNI_555",
            "ui": {
                "kind": "game_menu",
                "class_name": "WBP_CANARY_WIDGET_CLASS",
                "text": "Menu",
                "debug_widget_id": "CANARY_WDBG_444",
                "buttons": [
                    {"index": 0, "label": "Back", "class_name": "WBP_CANARY_BTN_CLASS"},
                    {"index": 1, "label": "Quit", "class_name": "WBP_CANARY_BTN_CLASS_2"},
                ],
            },
            "glasses": [
                {
                    "slot": "left",
                    "present": True,
                    "selected_by": "none",
                    "opened_to_player": False,
                    "known_to_bartender": True,
                    "multiplier": 1.0,
                    "visible_drink": None,
                    "bartender_drink": {"id": 99, "name": "CANARY_BARTENDER_DRINK", "alcohol": 5},
                    "omniscient_drink": {"id": 99, "name": "CANARY_OMNI_DRINK", "alcohol": 5},
                }
            ],
            "search": {
                "active": True,
                "is_lose": False,
                "remaining_searches": 2,
                "max_searches": 3,
                "spots": [
                    {
                        "point_id": 11,
                        "label": "Inspect",
                        "interacted": False,
                        "can_interact": True,
                        "inside_fam_room": True,
                        "focused": False,
                        "omniscient_soul_id": "CANARY_SOUL_SECRET",
                    }
                ],
            },
        }
        canaries = [
            "CANARY_SEED_999",
            "CANARY_THOUGHT_888",
            "CANARY_DEBUG_777",
            "CANARY_INTERNAL_666",
            "CANARY_OMNI_555",
            "CANARY_WDBG_444",
            "WBP_CANARY_WIDGET_CLASS",
            "WBP_CANARY_BTN_CLASS",
            "CANARY_OMNI_DRINK",
            "CANARY_SOUL_SECRET",
        ]
        canary_raw["active_fam_rules"] = [
            {
                "name": "safe",
                "data": [
                    {
                        k: "DO_NOT_SEND"
                        for k in (
                            "rules", "thoughts", "intents", "token", "god_view", "seed",
                            "omniscient_x", "debug_x", "_internal_x", "spectator_token",
                            "seat_token", "api_key", "thought", "intent",
                        )
                    }
                ],
            }
        ]
        for actor in (SEAT_PLAYER, SEAT_BARTENDER):
            st, _ = _make_state(canary_raw, actor=actor)
            blob = json.dumps(st)
            for value in canaries + ["DO_NOT_SEND"]:
                self.assertNotIn(value, blob)
            if actor == SEAT_PLAYER:
                self.assertNotIn("CANARY_BARTENDER_DRINK", blob)
                self.assertNotIn("class_name", blob)

    async def test_06_wait_diff_events_and_dialogue_race(self):
        for m in ("duel_waiting", "idle"):
            acts = _build_available_actions({"mode": m, "active_seat": SEAT_PLAYER}, SEAT_PLAYER)
            self.assertEqual([a["name"] for a in acts], ["wait"])

        stale_st, _ = _make_state(
            {
                "mode": "select_glass",
                "active_seat": SEAT_PLAYER,
                "in_main_game": True,
                "dialogue": {"visible": True, "waiting_for_next": False, "text": "残留旧台词"},
            }
        )
        self.assertNotIn("dialogue", stale_st)

        prev = {
            "mode": "select_glass",
            "round": 1,
            "coins": 116,
            "player": {"alcohol": 1, "alcohol_max": 15, "busted": False},
            "bartender": {"alcohol": 1, "alcohol_max": 13, "busted": False},
        }
        curr = {
            "mode": "search_mode",
            "round": 1,
            "coins": 132,
            "player": {"alcohol": 2, "alcohol_max": 15, "busted": False},
            "bartender": {"alcohol": 6, "alcohol_max": 6, "busted": True},
            "search": {"remaining_searches": 1, "max_searches": 1},
        }
        ev_texts = "\n".join(e["text"] for e in _diff_state_events(prev, curr, SEAT_PLAYER))
        self.assertIn("116 → 132（+16）", ev_texts)
        self.assertIn("上限变化：13 → 6", ev_texts)
        self.assertIn("触发 Bust（6/6）（达到上限即爆）", ev_texts)
        self.assertIn("进入酒吧探索模式", ev_texts)

        srv = await self.room()
        srv.game.backend.mode = "dialogue"
        with srv._lock:
            srv.game.refresh_gj(srv.gj_host)
            srv.bridge.flush_outbound()
        async with GameJackClient(self.uri) as client:
            await client.connect()
            f1 = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(f1["exposed"]["name"], "dialogue")
            # Simulate game advancing out of dialogue before dialogue_next arrives
            srv.game.backend.mode = "duel_waiting"
            await client.act("dialogue_next", {}, req_id="req_dlg", actor=SEAT_PLAYER, state_seq=f1["seq"])
            self.assertTrue((await _recv_until(client, "ack", req_id="req_dlg"))["ok"])
            f2 = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(f2["exposed"], {"name": "duel_waiting", "actions": ["wait"]})
            await client.act("wait", {}, req_id="req_w", actor=SEAT_PLAYER)
            self.assertTrue((await _recv_until(client, "ack", req_id="req_w"))["ok"])

    async def test_07_dynamic_destructive_guard_toggle(self):
        srv = await self.room()
        buttons = [
            {"index": 0, "label": "返回"},
            {"index": 1, "label": "退出游戏", "destructive": True},
            {"index": 2, "label": "Discord", "external_link": True},
        ]
        srv.game.raw.update(mode="title_menu", ui={"buttons": buttons})
        srv.game.backend.mode = "title_menu"
        # Inject title_menu ui into mock read_state for dynamic validation
        orig_read = srv.game.backend.read_state
        srv.game.backend.read_state = lambda: {
            **orig_read(),
            "mode": "title_menu",
            "ui": {"buttons": buttons},
        }
        async with GameJackClient(self.uri) as client:
            await client.connect()
            await _recv_until(client, "frame", actor=SEAT_PLAYER)
            srv.configure(destructive_guard=False)
            old = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(old["state"]["action_options"]["click_nav"]["button_index"], [0, 1])

            srv.configure(allow_external_links=True)
            ext_on = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(ext_on["state"]["action_options"]["click_nav"]["button_index"], [0, 1, 2])

            srv.configure(destructive_guard=True, allow_external_links=False)
            new = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertGreater(new["seq"], ext_on["seq"])
            self.assertEqual(new["state"]["action_options"]["click_nav"]["button_index"], [0])

            await client.act("click_nav", {"button_index": 1}, req_id="req_stale_btn", actor=SEAT_PLAYER, state_seq=old["seq"])
            a1 = await _recv_until(client, "ack", req_id="req_stale_btn")
            self.assertEqual(a1["code"], "seq_stale")

            await client.act("click_nav", {"button_index": 1}, req_id="req_bad_btn", actor=SEAT_PLAYER, state_seq=new["seq"])
            a2 = await _recv_until(client, "ack", req_id="req_bad_btn")
            self.assertEqual(a2["code"], "invalid_params")
            self.assertEqual(a2["param_path"], "params.button_index")

            await client.act("click_nav", {"button_index": 2}, req_id="req_stale_ext", actor=SEAT_PLAYER, state_seq=ext_on["seq"])
            a3 = await _recv_until(client, "ack", req_id="req_stale_ext")
            self.assertEqual(a3["code"], "seq_stale")

            await client.act("click_nav", {"button_index": 2}, req_id="req_bad_ext", actor=SEAT_PLAYER, state_seq=new["seq"])
            a4 = await _recv_until(client, "ack", req_id="req_bad_ext")
            self.assertEqual(a4["code"], "invalid_params")
            self.assertEqual(a4["param_path"], "params.button_index")

            # Host-private control helper maps allow_destructive -> destructive_guard=False.
            res_on = _apply_control_command(srv, {"cmd": "configure", "params": {"allow_destructive": True, "allow_external_links": True}})
            self.assertEqual(res_on, {"destructive_guard": False, "allow_external_links": True})
            ctrl_on = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(ctrl_on["state"]["action_options"]["click_nav"]["button_index"], [0, 1, 2])
            res_off = _apply_control_command(srv, {"cmd": "configure", "params": {"allow_destructive": False, "allow_external_links": False}})
            self.assertEqual(res_off, {"destructive_guard": True, "allow_external_links": False})
            ctrl_off = await _recv_until(client, "frame", actor=SEAT_PLAYER)
            self.assertEqual(ctrl_off["state"]["action_options"]["click_nav"]["button_index"], [0])
            self.assertIsNone(_apply_control_command(srv, {"cmd": "other", "params": {}}))

    async def test_08_gj_port_env_and_auto_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp) / "instances"
            with patch.dict(os.environ, {"GJ_PORT": "0", "GJ_GAME_ID": "pukey-goddess"}):
                srv = make_server(mock=True, register_instance=True, registry_dir=reg_dir)
                bound = await srv.start()
                try:
                    live = list_live_instances(registry_dir=reg_dir)
                    self.assertEqual(len(live), 1)
                    self.assertEqual(live[0]["game_id"], "pukey-goddess")
                    self.assertEqual(live[0]["uri"], f"ws://127.0.0.1:{bound}")
                    self.assertEqual(live[0]["mode"], "mock")
                finally:
                    await srv.stop()
            self.assertEqual(list_live_instances(registry_dir=reg_dir), [])

    async def test_09_protocol_spectator_isolation_and_read_only(self):
        await self.room(players=1)
        async with (
            GameJackClient(self.uri) as p1,
            GameJackClient(self.uri) as p2_extra,
            GameJackClient(self.uri) as spec,
        ):
            j1 = await p1.connect()
            self.assertEqual(j1["type"], "joined")
            self.assertTrue(j1["capabilities"]["spectator"])
            f1 = await _recv_until(p1, "frame", actor=SEAT_PLAYER)

            j_full = await p2_extra.connect()
            self.assertEqual(j_full["type"], "error")
            self.assertEqual(j_full["code"], "room_full")

            js = await spec.connect(role="spectator")
            self.assertEqual(js["type"], "joined")
            self.assertEqual(js["role"], "spectator")
            self.assertEqual(js["actors"], [])
            self.assertTrue(js["capabilities"]["spectator"])

            sf1 = await _recv_until(spec, "frame", actor="spectator")
            self.assertEqual(sf1["exposed"]["actions"], [])
            self.assertNotIn("hand", sf1["state"])
            self.assertNotIn("ui", sf1["state"])
            self.assertEqual([g["known"] for g in sf1["state"]["glasses"]], [True, False, False])
            self.assertIsNone(sf1["state"]["glasses"][1]["drink"])
            self.assertIsNone(sf1["state"]["glasses"][2]["drink"])

            await spec.act("pick_cup", {"cup": "left"})
            err = await spec.recv()
            self.assertEqual(err, {"type": "error", "code": "actor_unauthorized"})

            await p1.act("pick_cup", {"cup": "mid"}, req_id="req_spec_p1", actor=SEAT_PLAYER, state_seq=f1["seq"])
            self.assertTrue((await _recv_until(p1, "ack", req_id="req_spec_p1"))["ok"])
            sf2 = await _recv_until(spec, "frame", actor="spectator")
            self.assertGreater(sf2["seq"], sf1["seq"])
            self.assertEqual(sf2["state"]["player"]["alcohol"], 9)
            self.assertNotIn("hand", sf2["state"])


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run tests without -O")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PukeyServerTests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
