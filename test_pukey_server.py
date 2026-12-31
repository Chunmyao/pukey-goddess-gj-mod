"""Offline GameJack 1.0 regression suite. Run with python test_pukey_server.py."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from gamejack import GameJackClient, run_v10_conformance

import schema_checks
from schema_checks import validate
from pukey_game import (
    UI_MODES, MockStateBackend, PukeyGame, _build_available_actions, _diff_state_events,
)
from pukey_gj_server import make_server

ROOT = Path(__file__).resolve().parent
schema_checks.install_wire_checks()


def fixture_frame(raw, seat="player_1", view=None):
    """Drive actual SDK projections, including default omission of empty fields."""
    game = PukeyGame(MockStateBackend(), 2)
    game.add_player("A")
    game.add_player("B")
    game.phase = "playing"
    game.raw = raw
    game.active_seat = raw.get("active_seat", "player_1")
    return validate(game.build_spectator_frame(view) if view else game.build_frame(seat))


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
        ("settings_menu", ["保存/确定", "返回", "恢复默认"], True),
        ("coin_flip", ["停止硬币"], False),
        ("tips_list", ["上一页", "下一页", "返回"], True),
        ("trick_list", ["返回"], True),
        ("status_check", ["返回"], True),
        ("hand_choice", ["答应", "拒绝"], False),
    ]
    for mode, labels, expect_back in cases:
        raw = {
            "mode": mode,
            "active_seat": "player_1",
            "ui": {
                "kind": mode,
                "class_name": f"Mock_{mode}",
                "text": "mock",
                "buttons": [{"index": i, "label": lb, "class_name": "MockBtn"} for i, lb in enumerate(labels)],
            },
        }
        acts = _build_available_actions(raw, "player_1")
        names = [a["name"] for a in acts]
        assert "click_nav" in names, f"{mode}: missing click_nav"
        cn = next(a for a in acts if a["name"] == "click_nav")
        assert cn["params"]["button_index"] == {"type": "enum", "values": list(range(len(labels)))}
        assert ("ui_back" in names) is expect_back, f"{mode}: ui_back mismatch (got {names})"
    # Verify locked/disabled buttons keep their index slot but are excluded from actions.
    locked_raw = {
        "mode": "title_menu",
        "active_seat": "player_1",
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
    locked_acts = _build_available_actions(locked_raw, "player_1")
    locked_cn = next(a for a in locked_acts if a["name"] == "click_nav")
    assert locked_cn["params"]["button_index"] == {"type": "enum", "values": [0, 2]}
    assert "[危险]" in locked_cn["description"]
    comic_raw = {
        "mode": "comic_event",
        "active_seat": "player_1",
        "dialogue": {"visible": True, "waiting_for_next": True, "text": "测试对话"},
        "ui": {
            "kind": "comic_event",
            "class_name": "WB_ComicEvent_C",
            "text": "",
            "buttons": [{"index": 0, "label": "跳过", "class_name": "WB_Common_SkipButton_C"}],
        },
    }
    comic_acts = [a["name"] for a in _build_available_actions(comic_raw, "player_1")]
    assert "dialogue_next" in comic_acts and "click_nav" in comic_acts, f"comic_event mismatch: {comic_acts}"
    # Verify open_game_menu only appears in search_mode when can_open_game_menu is explicitly True.
    s_no_menu = _build_available_actions(
        {"mode": "search_mode", "active_seat": "player_1", "search": {"spots": [{"point_id": 15, "can_interact": True}]}},
        "player_1",
    )
    assert [a["name"] for a in s_no_menu] == ["search_interact"]
    s_with_menu = _build_available_actions(
        {"mode": "search_mode", "active_seat": "player_1", "can_open_game_menu": True, "search": {"spots": [{"point_id": 15, "can_interact": True}]}},
        "player_1",
    )
    assert [a["name"] for a in s_with_menu] == ["search_interact", "open_game_menu"]
    trick_raw = {
        "mode": "trick_phase",
        "active_seat": "player_1",
        "hand": [{"index": 0, "skill_id": 1, "name": "查验", "sealed": False, "can_select": True}],
        "glasses": [{"slot": "left", "present": True, "selected_by": "none"}],
    }
    trick_acts = [a["name"] for a in _build_available_actions(trick_raw, "player_1")]
    assert "use_trick" in trick_acts and "skip_trick" in trick_acts and "pick_cup" not in trick_acts, (
        f"trick_phase mismatch: {trick_acts}"
    )
    trick_target_raw = {
        "mode": "trick_target",
        "active_seat": "player_1",
        "trick_cancel_available": True,
        "glasses": [
            {"slot": "left", "present": True, "selected_by": "none"},
            {"slot": "center", "present": True, "selected_by": "none"},
            {"slot": "right", "present": True, "selected_by": "none"},
        ],
    }
    trick_target_acts = [a["name"] for a in _build_available_actions(trick_target_raw, "player_1")]
    assert trick_target_acts == ["pick_cup", "cancel_trick"], f"trick_target mismatch: {trick_target_acts}"
    # Verify unified open_help action appears when help_topics is non-empty and stays hidden inside help_dialog.
    help_acts = _build_available_actions(
        {
            "mode": "board_reroll",
            "active_seat": "player_1",
            "help_topics": ["drink_deck", "fam_trick", "coin"],
        },
        "player_1",
    )
    oh = next((a for a in help_acts if a["name"] == "open_help"), None)
    assert oh is not None and oh["params"]["topic"] == {"type": "enum", "values": ["drink_deck", "fam_trick", "coin"]}
    help_dialog_acts = _build_available_actions(
        {
            "mode": "help_dialog",
            "active_seat": "player_1",
            "help_topics": ["drink_deck"],
            "ui": {"kind": "help_dialog", "text": "帮助", "buttons": [{"index": 0, "label": "确定"}]},
        },
        "player_1",
    )
    assert all(a["name"] != "open_help" for a in help_dialog_acts)
    # Cross-check: every widget kind declared in main.lua detect_top_ui() must exist in UI_MODES.
    lua_src = (ROOT / "ue4ss_mod" / "GameJackBridge" / "scripts" / "main.lua").read_text(encoding="utf-8")
    m_block = re.search(r"local priority = \{(.*?)\n\s*\}", lua_src, re.S)
    assert m_block, "detect_top_ui priority table not found in main.lua"
    lua_kinds = set(re.findall(r'^\s*\{\s*"[^"]+"\s*,\s*"([^"]+)"', m_block.group(1), re.M))
    assert not (lua_kinds - UI_MODES)
    return locked_raw


def check_skills() -> None:
    base_raw = {
        "mode": "discard",
        "active_seat": "player_1",
        "in_main_game": True,
        "turn": 4,
        "coins": 220,
        "player": {"alcohol": 3, "alcohol_max": 15, "busted": False},
        "bartender": {"alcohol": 5, "alcohol_max": 18, "busted": False},
        "active_fam_rules": [
            {"skill_id": 201, "name": "暴饮规则", "description": "每回合最后一杯酒精度+2"},
        ],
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
    f1 = fixture_frame(base_raw)
    assert f1["self"]["private"]["hand"][0]["description"] == "翻开1杯暗杯查看酒种"
    assert f1["state"]["active_fam_rules"][0]["description"] == "每回合最后一杯酒精度+2"
    assert f1["state"]["discard"]["can_confirm"] is False
    act_names_1 = [a["name"] for a in f1["actions"]]
    assert act_names_1 == ["toggle_discard"], f"expected only toggle_discard before selection, got {act_names_1}"
    assert f1["actions"][0]["params"]["index"]["values"] == [0, 1]

    # Once required count is selected, confirm_discard becomes available.
    raw_ready = json.loads(json.dumps(base_raw))
    raw_ready["hand"][1]["discard_selected"] = True
    raw_ready["discard"]["selected_count"] = 1
    raw_ready["discard"]["can_confirm"] = True
    raw_ready["discard"]["selected_indices"] = [1]
    f2 = fixture_frame(raw_ready)
    act_names_2 = [a["name"] for a in f2["actions"]]
    assert act_names_2 == ["toggle_discard", "confirm_discard"], f"expected toggle+confirm, got {act_names_2}"
    assert "已选 1/1 (可确认)" in f2["state"]["summary"]

    # trick_phase includes card descriptions in use_trick desc.
    trick_raw = json.loads(json.dumps(base_raw))
    trick_raw["mode"] = "trick_phase"
    trick_acts = _build_available_actions(trick_raw, "player_1")
    use_act = next(a for a in trick_acts if a["name"] == "use_trick")
    assert "翻开1杯暗杯查看酒种" in use_act["description"]


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def room(self, **kw):
        kw.setdefault("spectator_token", "")
        srv = make_server(mock=True, port=0, **kw)
        await srv.start()
        self.addAsyncCleanup(srv.stop)
        self.uri = f"ws://127.0.0.1:{srv.bound_port}"
        return srv

    async def join(self, **kw):
        c = GameJackClient(self.uri)
        self.addAsyncCleanup(c.close)
        reply = validate(await c.connect(**kw), "joined")
        self.assertEqual(reply["v"], "1.0")
        return c

    async def refused(self, code, **kw):
        async with GameJackClient(self.uri) as c:
            reply = validate(await c.connect(**kw), "error")
            self.assertEqual(reply["code"], code)

    async def observe(self, view="public", **kw):
        c = await self.join(role="spectator", view=view, **kw)
        self.assertEqual(c.view, view)
        frame = await c.recv_frame()
        self.assertEqual(frame["actions"], [])
        return c, frame

    async def test_01_hidden_drinks_and_read_only_views(self):
        await self.room(spectator_token="watch", expose_thoughts="restricted")
        p = await self.join()
        frame = await p.recv_frame()
        self.assertEqual(frame["actions"][0]["params"], {"cup": {"type": "enum", "values": ["left", "mid", "right"]}})
        public, pub = await self.observe()
        self.assertNotIn("players", pub["state"])
        for f in (pub, frame):
            self.assertEqual([g["known"] for g in f["state"]["glasses"]], [True, False, False])
            self.assertTrue(all(g["drink"] is None for g in f["state"]["glasses"][1:]))
            self.assertNotIn("revealed", f["state"])
        for view in ("seat", "omniscient"):
            for credential in (None, p.token):
                opts = {"seat": "player_1"} if view == "seat" else {}
                await self.refused("spectator_view_denied", role="spectator", view=view, token=credential, **opts)
        follow, seat = await self.observe("seat", seat=p.seat, token="watch")
        god, omni = await self.observe("omniscient", token="watch")
        self.assertEqual(seat["self"]["private"], frame["self"]["private"])
        self.assertEqual(omni["state"]["players"][p.seat]["private"], frame["self"]["private"])
        self.assertEqual([g["true_drink"]["drink_id"] for g in omni["state"]["revealed"]["glasses"]], [10,20,40])
        await follow._ws.send(json.dumps({"type":"action","name":"pick_cup","seq":1,"id":"readonly"}))
        self.assertEqual((await follow.recv())["code"], "seat_invalid")
        ack = await p.act("pick_cup", {"cup":"left"}, thought="test note", intent="pick left")
        self.assertTrue(ack["ok"])
        for c in (p, public):
            payload = await c.recv_frame()
            self.assertNotIn("thoughts", payload)
            self.assertNotIn("intents", payload)
        for c in (follow, god):
            data = await c.recv_frame()
            self.assertEqual((data["thoughts"][p.seat], data["intents"][p.seat]), ("test note","pick left"))

    async def test_public_thoughts_opt_in_only_changes_spectator_notes(self):
        await self.room(expose_thoughts="public")
        player = await self.join()
        await player.recv_frame()
        public, _ = await self.observe()
        self.assertTrue((await player.act("pick_cup", {"cup": "left"},
                                         thought="visible note", intent="left"))["ok"])
        for client in (player, public):
            frame = await client.recv_frame()
            self.assertNotIn("revealed", frame["state"])
            self.assertNotIn("true_drink", json.dumps(frame))
            if client is player:
                self.assertNotIn("thoughts", frame)
                self.assertNotIn("intents", frame)
            else:
                self.assertEqual(frame["thoughts"], {player.seat: "visible note"})
                self.assertEqual(frame["intents"], {player.seat: "left"})
                self.assertFalse(frame.get("self", {}).get("private"))
                self.assertTrue(all(g["drink"] is None for g in frame["state"]["glasses"][1:]))
                with self.assertRaises(AssertionError):
                    validate(frame)  # Explicit opt-in is required for public notes.
                with self.assertRaises(AssertionError):
                    validate({**frame, "state": {"thoughts": {"player_1": "leak"}}}, public_notes=True)

    def test_restricted_notes_require_a_possible_reader(self):
        with self.assertRaisesRegex(ValueError, "spectator token"):
            make_server(mock=True, expose_thoughts="restricted", spectator_token="")
        isolated = make_server(mock=True, expose_thoughts="restricted", strict_isolation=True)
        self.assertEqual(isolated.expose_thoughts, "off")

    async def test_strict_isolation_overrides_public_and_hub_token(self):
        with patch.dict(os.environ, GJ_SPECTATOR_TOKEN="watch"):
            server = make_server(mock=True, port=0, strict_isolation=True, expose_thoughts="public")
        await server.start()
        self.addAsyncCleanup(server.stop)
        self.uri = f"ws://127.0.0.1:{server.bound_port}"
        self.assertEqual(server.expose_thoughts, "off")
        with self.assertRaises(PermissionError):
            await server.set_thought_policy("public")
        player = await self.join()
        await player.recv_frame()
        await self.refused("spectator_view_denied", role="spectator", view="omniscient", token="watch")
        public, _ = await self.observe()
        self.assertTrue((await player.act("pick_cup", {"cup": "left"},
                                         thought="never public", intent="left"))["ok"])
        for client in (player, public):
            frame = await client.recv_frame()
            self.assertNotIn("thoughts", frame)
            self.assertNotIn("intents", frame)

    async def test_02_single_black_box(self):
        await self.room()
        result = await run_v10_conformance(self.uri, players=1)
        self.assertEqual(result["failed"], [])
        self.assertIn("7. http_data_security", result["passed"])
        self.assertEqual(len(result["passed"]), 7)

    async def test_03_search_mode_spots_and_turn(self):
        await self.room(scenario="search", spectator_token="observer")
        p = await self.join()
        f = await p.recv_frame()
        self.assertEqual(f["state"]["mode"], "search_mode")
        self.assertEqual(f["state"]["search"]["remaining_searches"], 3)
        self.assertEqual(f["actions"][0]["params"]["spot"]["values"], ["Gramophone","CounterShelf","DoorToBar"])
        _, god = await self.observe("omniscient", token="observer")
        self.assertEqual([s["point_id"] for s in god["state"]["revealed"]["search_spots"]],
                         [s["point_id"] for s in f["state"]["search"]["spots"]])
        self.assertEqual([s["true_soul_id"] for s in god["state"]["revealed"]["search_spots"]],
                         ["Soul_Greed_01", "Soul_Blessed", None])
        _, pub = await self.observe()
        for item in (f, pub):
            self.assertNotIn("Soul_", json.dumps(item))
        await self.refused("seat_taken")
        self.assertTrue((await p.act("search_interact", {"spot":"Gramophone"}))["ok"])
        search = (await p.recv_frame())["state"]["search"]
        self.assertEqual(search["remaining_searches"], 2)
        spot = search["spots"][0]
        self.assertTrue(spot["interacted"])
        self.assertFalse(spot["can_interact"])
        self.assertEqual(spot["area"], "bar")
        self.assertNotIn("name_zh", spot)

    async def test_04_dual_visibility_turns_black_box(self):
        await self.room(players=2)
        a = await self.join()
        self.assertEqual((await a.sync())["phase"], "waiting")
        b = await self.join()
        p, d = await a.recv_frame(), await b.recv_frame()
        self.assertEqual((a.seat, b.seat), ("player_1","player_2"))
        for f, visible in [(p,[10,None,None]),(d,[None,20,None])]:
            self.assertEqual([(g["drink"] or {}).get("drink_id") for g in f["state"]["glasses"]], visible)
        self.assertIn("hand", p["self"]["private"])
        self.assertEqual(d["self"]["private"], {})
        self.assertNotIn("hand", d["state"]["opponents"][0])
        self.assertNotIn("private", d["state"]["opponents"][0])
        self.assertEqual(d["actions"], [])
        self.assertEqual((await b.act("bartender_pick_cup", {"cup":"mid"}))["code"], "not_your_turn")
        self.assertTrue((await a.act("pick_cup", {"cup":"left"}))["ok"])
        self.assertEqual((await b.recv_frame())["actions"][0]["name"], "bartender_pick_cup")
        self.assertTrue((await b.act("bartender_pick_cup", {"cup":"mid"}))["ok"])
        await self.room(players=2)
        result = await run_v10_conformance(self.uri, players=2)
        self.assertEqual((len(result["passed"]), result["failed"]), (7, []))

    async def test_dual_first_frame_reset_and_finish_are_consistent(self):
        await self.room(players=2)
        a, b = await self.join(), await self.join()
        public, _ = await self.observe()
        for start in (True, False):
            p = await a.recv_frame() if start else await a.reset()
            d = await b.recv_frame()
            if not start:
                await public.recv_frame()
            self.assertNotIn("left:Hellmouth", json.dumps(d))
            self.assertNotIn("center:Hellquila", json.dumps(p))
            self.assertIn("left:未知", d["state"]["summary"])
            self.assertIn("center:未知", p["state"]["summary"])
        for client, action, cup in [(a, "pick_cup", "left"), (b, "bartender_pick_cup", "mid"),
                                    (a, "pick_cup", "right")]:
            self.assertTrue((await client.act(action, {"cup": cup}))["ok"])
            frames = [await c.recv_frame() for c in (a, b, public)]
        for f in frames:
            self.assertEqual(f["phase"], "finished")
            self.assertEqual(f["state"]["status"], "finished")
            self.assertIsNone(f["state"]["active_seat"])
            self.assertNotIn("active=player_", f["state"]["summary"])
            self.assertEqual(f["actions"], [])

    def test_05_ui_widget_modes_back_and_destructive_guard(self):
        raw = check_widgets()
        self.assertEqual(fixture_frame(raw)["actions"][0]["params"]["button_index"]["values"], [0])

    async def test_06_wait_diff_events_and_dialogue_race(self):
        # 1) duel_waiting / idle exposes `wait` action.
        for m in ("duel_waiting", "idle"):
            acts = _build_available_actions({"mode": m, "active_seat": "player_1"}, "player_1")
            assert [a["name"] for a in acts] == ["wait"], f"{m} should expose wait, got {acts}"

        # 2) Stale dialogue text/visible is cleared outside dialogue/comic_event.
        stale_frame = fixture_frame(
            {
                "mode": "select_glass",
                "active_seat": "player_1",
                "in_main_game": True,
                "dialogue": {"visible": True, "waiting_for_next": False, "text": "残留旧台词"},
            },
        )
        assert stale_frame["state"]["dialogue"] == {"visible": False, "waiting_for_next": False, "text": ""}

        # 3) Diff events cover coins, alcohol_max change, and exact-max bust.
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
        ev_texts = "\n".join(e["text"] for e in _diff_state_events(prev, curr, "player_1"))
        assert "116 → 132（+16）" in ev_texts, ev_texts
        assert "上限变化：13 → 6" in ev_texts, ev_texts
        assert "触发 Bust（6/6）（达到上限即爆）" in ev_texts, ev_texts
        assert "进入酒吧探索模式" in ev_texts
        srv = await self.room()
        srv.game.backend.mode = "dialogue"
        p = await self.join()
        self.assertEqual((await p.recv_frame())["state"]["mode"], "dialogue")
        srv.game.backend.mode = "duel_waiting"
        self.assertTrue((await p.act("dialogue_next"))["ok"])
        self.assertEqual([a["name"] for a in (await p.recv_frame())["actions"]], ["wait"])
        self.assertTrue((await p.act("wait"))["ok"])
        await p.recv_frame()

    async def test_07_recursive_canaries_and_default_denial(self):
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
        canary_raw["active_fam_rules"] = [{"name":"safe", "data":[{k:"DO_NOT_SEND" for k in (
            "rules", "thoughts", "intents", "token", "god_view", "seed", "omniscient_x", "debug_x", "_internal_x",
            "spectator_token", "seat_token", "api_key", "thought", "intent"
        )}]}]
        for seat, view in (("player_1",None),("player_2",None),("player_1","public")):
            f = fixture_frame(canary_raw, seat, view)
            blob = json.dumps(f)
            for value in canaries + ["DO_NOT_SEND"]:
                self.assertNotIn(value, blob)
            if seat == "player_1":
                self.assertNotIn("CANARY_BARTENDER_DRINK", blob)
                self.assertNotIn("class_name", blob)
        revealed = fixture_frame(canary_raw, view="omniscient")["state"]["revealed"]
        self.assertEqual(revealed["glasses"][0]["true_drink"]["name"], "CANARY_OMNI_DRINK")
        self.assertEqual(revealed["search_spots"][0]["true_soul_id"], "CANARY_SOUL_SECRET")
        await self.room()
        await self.refused("spectator_view_denied", role="spectator", view="omniscient")

    async def test_08_settled_seq_sync_assets_and_duplicate(self):
        await self.room()
        p = await self.join()
        first = await p.recv_frame()
        ack = await p.act("pick_cup", {"cup":"mid"}, action_id="a")
        f = await p.recv_frame()
        self.assertEqual(ack["seq"], f["seq"])
        self.assertEqual(f["state"]["player"]["alcohol"], 9)
        self.assertIn("+5", f["events"][0]["text"])
        retry = await p.act("pick_cup", {"cup":"mid"}, action_id="a", seq=first["seq"])
        self.assertTrue(retry["duplicate"])
        self.assertEqual((await p.sync())["seq"], f["seq"])
        self.assertEqual((await p.act("pick_cup", {"cup":"left"}, action_id="a"))["code"],"invalid_params")
        self.assertEqual((await p.http_get("/assets/missing"))[0],404)

    def test_09_skills_and_discard(self):
        check_skills()

    async def test_10_error_recovery(self):
        for mode in ("legal_list", "stop", "silent"):
            await self.room(error_recovery=mode)
            p = await self.join()
            self.assertEqual(p.capabilities["error_recovery"],mode)
            await p.recv_frame()
            for name, params, code in (("unknown", {}, "illegal_action"),("pick_cup",{"cup":"other"}, "invalid_params")):
                ack = await p.act(name, params)
                self.assertEqual(ack["code"], code)
                self.assertEqual("actions" in ack, mode=="legal_list")
                if mode=="legal_list":
                    self.assertEqual(ack["actions"][0]["name"], "pick_cup")

    async def test_early_observer_ws_reset_and_operator_room_reset(self):
        srv = await self.room(spectator_token="view")
        c = await self.join(role="spectator")
        self.assertEqual((await c.sync())["phase"], "waiting")
        p = await self.join()
        first = await p.recv_frame()
        self.assertEqual((await c.recv_frame())["seq"], first["seq"])
        self.assertTrue((await p.act("pick_cup", {"cup":"mid"}))["ok"])
        picked = await p.recv_frame()
        await c.recv_frame()
        restarted = await p.reset(seed=12345)
        self.assertGreater(restarted["seq"], picked["seq"])
        self.assertEqual(restarted["state"]["player"]["alcohol"], 4)
        self.assertEqual((await c.recv_frame())["seq"], restarted["seq"])
        self.assertNotIn("12345", json.dumps(restarted))
        self.assertEqual((await p.act("pick_cup", {"cup":"mid"}, seq=first["seq"]))["code"], "stale_frame")
        await srv.reset_room()
        waiting = await c.recv_frame()
        self.assertEqual([waiting[k] for k in ("phase","seq","state","actions")], ["waiting",0,{},[]])
        await self.refused("seat_invalid", token=p.token)
        new = await self.join()
        self.assertEqual((await new.recv_frame())["seq"], 1)
        self.assertEqual((await c.recv_frame())["seq"], 1)

    async def test_finished_and_replay(self):
        await self.room()
        p = await self.join()
        await p.recv_frame()
        self.assertEqual((await p.http_get("/replay"))[0],403)
        for cup in ("mid", "right"):
            self.assertTrue((await p.act("pick_cup", {"cup":cup}))["ok"])
            f = await p.recv_frame()
        self.assertEqual(f["phase"],"finished")
        self.assertTrue(f["state"]["player"]["busted"])
        self.assertEqual(f["actions"],[])
        status, headers, data = await p.http_get("/replay")
        self.assertEqual(status,200)
        self.assertIn("no-store",headers["Cache-Control"])
        replay = validate(json.loads(data), "replay")
        self.assertEqual((replay["steps"],len(replay["history"])),(2,2))

    async def test_http_debug_visibility_bearer_and_defaults(self):
        srv = await self.room(spectator_token="observe")
        p = await self.join()
        await p.recv_frame()
        self.assertEqual((await p.http_post("/debug/state", {"coins":1}))[0],403)
        self.assertEqual((await p.http_get("/query/state", token=""))[0],401)
        self.assertEqual((await p.http_get("/query/state", token="invalid"))[0],403)
        for path in ("/query/state?token=ignored","/health?token=","/query/hand?seat_token=ignored"):
            self.assertEqual((await p.http_get(path))[0],403)
        def probe(header, value):
            conn = http.client.HTTPConnection("127.0.0.1",srv.bound_port,timeout=3)
            try:
                conn.request("GET","/health",headers={header:value})
                return conn.getresponse().status
            finally:
                conn.close()
        for k,v in [("Host","example.invalid"),("Origin","https://example.invalid")]:
            self.assertEqual(await asyncio.to_thread(probe,k,v),403)
        status,headers,body = await p.http_get("/query/state")
        self.assertEqual(status,200)
        self.assertNotIn("Access-Control-Allow-Origin",headers)
        self.assertEqual(headers["Cache-Control"],"private, no-store")
        self.assertNotIn("revealed",validate(json.loads(body),"frame")["state"])
        self.assertIn("revealed",validate(json.loads((await p.http_get("/query/state",token="observe"))[2]),"frame")["state"])
        with self.assertRaises(ValueError):
            make_server(mock=True,allow_debug=True,debug_token="same",spectator_token="same")
        await self.room(spectator_token="observe", allow_debug=True, debug_token="debug")
        p = await self.join()
        before = await p.recv_frame()
        for token in (p.token,"observe","other"):
            self.assertEqual((await p.http_post("/debug/state",{"coins":5},token=token))[0],403)
        self.assertEqual((await p.http_post("/debug/state?token=x",{"coins":5},token="debug"))[0],403)
        self.assertEqual((await p.http_post("/debug/state",{"coins":5},token="debug"))[0],200)
        after = await p.recv_frame()
        self.assertGreater(after["seq"], before["seq"])
        self.assertEqual(after["state"]["coins"],5)

    async def test_dual_hand_query_and_guarded_action_updates(self):
        srv = await self.room(players=2, spectator_token="read-only")
        a, b = await self.join(), await self.join()
        await a.recv_frame()
        await b.recv_frame()
        self.assertIn("hand", json.loads((await a.http_get("/query/hand"))[2]))
        self.assertEqual((await b.http_get("/query/hand"))[0], 403)
        self.assertEqual((await a.http_get("/query/hand", token="read-only"))[0], 403)
        game = srv.game
        raw = game.raw
        raw.update(mode="title_menu", ui={"buttons": [
            {"index": 0, "label": "返回"}, {"index": 1, "label": "退出游戏", "destructive": True},
        ]})
        await srv.configure("legal_list", False)
        old = await a.recv_frame()
        self.assertEqual(old["actions"][0]["params"]["button_index"]["values"], [0, 1])
        await srv.configure("legal_list", True)
        new = await a.recv_frame()
        self.assertGreater(new["seq"], old["seq"])
        self.assertEqual(new["actions"][0]["params"]["button_index"]["values"], [0])
        ack = await a.act("click_nav", {"button_index": 1}, seq=old["seq"])
        self.assertEqual(ack["code"], "stale_frame")
        self.assertEqual((await a.act("click_nav", {"button_index": 1}))["code"], "invalid_params")

    async def test_hub_env_and_recycling(self):
        with patch.dict(os.environ, {"GJ_PORT":"0", "GJ_SPECTATOR_TOKEN":"observer"}):
            srv = make_server(mock=True, scenario="search", disconnect_timeout=0)
        await srv.start()
        self.addAsyncCleanup(srv.stop)
        self.uri = f"ws://127.0.0.1:{srv.bound_port}"
        self.assertEqual(srv.port,0)
        self.assertEqual(srv.spectator_token,"observer")
        await srv.configure("silent", False)
        c = await self.join()
        await c.recv_frame()
        previous = srv.game
        await c.close()
        for _ in range(50):
            if not srv._connections:
                break
            await asyncio.sleep(.01)
        new = await self.join()
        self.assertIsNot(previous,srv.game)
        self.assertEqual((await new.recv_frame())["state"]["mode"],"search_mode")
        self.assertFalse(srv.game.destructive_guard)
        self.assertEqual(new.capabilities["error_recovery"],"silent")

    def test_schema_fixtures(self):
        # Include the reference repository's positive/negative fixtures when present.
        root = schema_checks.PROTOCOL / "conformance/fixtures"
        if root.exists():
            for group in ("valid", "invalid"):
                paths = sorted((root / group).glob("*.json"))
                self.assertTrue(paths)
                for path in paths:
                    obj = json.loads(path.read_bytes())
                    self.assertEqual(schema_checks._matches(obj, schema_checks.SCHEMA),
                                     group == "valid", path.name)
        for bad in ({"type":"ack","ok":False,"id":"a","code":"network"},
                    {"type":"frame","seq":0,"state":{},"actions":[{"name":"x",
                      "params":{"x":{"type":"object","fields":{}}}}]}):
            with self.assertRaises(AssertionError):
                validate(bad)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run tests without -O")
    suite = unittest.defaultTestLoader.discover(str(ROOT))
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    print("GameJack 1.0 schema checks:", dict(sorted(schema_checks.counts.items())))
    if schema_checks.failures:
        raise AssertionError(schema_checks.failures)
    raise SystemExit(0 if result.wasSuccessful() else 1)
