"""Offline conformance, 3D exploration & dual-seat isolation tests for pukey_gj_server.py.

Run directly:
    ../gamejack-protocol/.venv/Scripts/python.exe test_pukey_server.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

ROOT = Path(__file__).resolve().parent
GJ_ROOT = ROOT.parent / "gamejack-protocol"
VENV_SITE = GJ_ROOT / ".venv" / "Lib" / "site-packages"
for p in (ROOT, GJ_ROOT, VENV_SITE):
    if p.exists() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

import websockets

from conformance.check_server import run_checks
import re
from pukey_gj_server import (
    UI_MODES,
    MockStateBackend,
    PukeyGameJackServer,
    _build_available_actions,
    _build_frame,
    _diff_state_events,
)


@asynccontextmanager
async def _run_mock_server(
    players: int = 1,
    scenario: str = "duel",
    *,
    allow_omniscient: bool = False,
    spectator_token: str | None = None,
    control_token: str | None = None,
) -> AsyncIterator[str]:
    gj = PukeyGameJackServer(
        MockStateBackend(players=players, scenario=scenario),
        players=players,
        allow_omniscient=allow_omniscient,
        spectator_token=spectator_token,
        control_token=control_token,
    )
    server = await websockets.serve(gj.handle_ws, "127.0.0.1", 0, process_request=gj.process_request)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


async def test_1_single_player_anti_spoiler() -> None:
    async with _run_mock_server(players=1, scenario="duel", allow_omniscient=True, spectator_token="god_tok") as uri:
        async with websockets.connect(uri, proxy=None) as ws_p:
            await ws_p.send(json.dumps({"type": "join", "protocol": "0.2", "name": "TestAI"}))
            joined = json.loads(await ws_p.recv())
            assert joined["type"] == "joined" and joined.get("rules_summary")
            frame_p = json.loads(await ws_p.recv())
            glasses_p = frame_p["world"]["glasses"]
            assert len(glasses_p) == 3
            assert glasses_p[0]["known"] is True and glasses_p[0]["drink"]["drink_id"] == 10
            assert glasses_p[1]["known"] is False and glasses_p[1]["drink"] is None
            assert glasses_p[2]["known"] is False and glasses_p[2]["drink"] is None
            raw_p = json.dumps(frame_p)
            assert "god_view" not in frame_p
            assert "omniscient_drink" not in raw_p and "bartender_drink" not in raw_p

        async with websockets.connect(uri, proxy=None) as ws_pub:
            await ws_pub.send(
                json.dumps({"type": "spectate", "protocol": "0.2", "name": "Pub", "spectator_view": "public"})
            )
            ack = json.loads(await ws_pub.recv())
            assert ack["type"] == "spectating" and ack["spectator_view"] == "public"
            frame_pub = json.loads(await ws_pub.recv())
            raw_pub = json.dumps(frame_pub)
            assert "god_view" not in frame_pub
            assert frame_pub["available_actions"] == []
            assert frame_pub["world"]["glasses"][1]["drink"] is None
            assert frame_pub["world"]["glasses"][2]["drink"] is None
            assert "omniscient_drink" not in raw_pub and "bartender_drink" not in raw_pub

        async with websockets.connect(uri, proxy=None) as ws_no_tok:
            await ws_no_tok.send(
                json.dumps({"type": "spectate", "protocol": "0.2", "name": "NoTok", "spectator_view": "omniscient"})
            )
            ack_nt = json.loads(await ws_no_tok.recv())
            assert ack_nt["type"] == "spectating" and ack_nt["spectator_view"] == "public"

        async with websockets.connect(uri, proxy=None) as ws_god:
            await ws_god.send(
                json.dumps({"type": "spectate", "protocol": "0.2", "name": "God", "spectator_view": "omniscient", "spectator_token": "god_tok"})
            )
            ack = json.loads(await ws_god.recv())
            assert ack["type"] == "spectating" and ack["spectator_view"] == "omniscient"
            frame_god = json.loads(await ws_god.recv())
            assert frame_god["available_actions"] == []
            g_god = frame_god["god_view"]["glasses"]
            assert [g["true_drink"]["drink_id"] for g in g_god] == [10, 20, 40]

    print("[PASS] 1. 单人对决防剧透隔离（玩家/公开观战均不泄暗杯与恶魔视角，上帝视角可见全部 3 杯）")


async def test_2_single_player_blackbox_conformance() -> None:
    async with _run_mock_server(players=1, scenario="duel") as uri:
        code = await run_checks(uri=uri, players=1, skip_spectate=False, timeout=5.0, check_v03=True)
        assert code == 0, f"check_server.py (1P) failed with exit code {code}"
    print("[PASS] 2. 单人黑盒合规体检 (check_server.py --players 1 --check-v03) 通过")


async def test_3_search_mode_hotspots_and_anti_spoiler() -> None:
    async with _run_mock_server(players=1, scenario="search", allow_omniscient=True) as uri:
        async with websockets.connect(uri, proxy=None) as ws_p, websockets.connect(uri, proxy=None) as ws_god:
            await ws_p.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Explorer"}))
            j1 = json.loads(await ws_p.recv())
            fp = json.loads(await ws_p.recv())

            await ws_god.send(
                json.dumps({"type": "spectate", "protocol": "0.2", "name": "God", "spectator_view": "omniscient"})
            )
            _ = json.loads(await ws_god.recv())
            fg = json.loads(await ws_god.recv())

            # Player frame must list spots by name WITHOUT leaking hidden soul IDs.
            assert fp["world"]["mode"] == "search_mode"
            assert fp["world"]["search"]["remaining_searches"] == 3
            spots = [s["spot"] for s in fp["world"]["search"]["spots"]]
            assert spots == ["Gramophone", "CounterShelf", "DoorToBar"]
            raw_p = json.dumps(fp)
            assert "Soul_Greed_01" not in raw_p and "Soul_Blessed" not in raw_p
            assert "omniscient_soul_id" not in raw_p

            # Omniscient spectator DOES see hidden soul assignments.
            god_map = {s["spot"]: s["true_soul_id"] for s in fg["god_view"]["search_spots"]}
            assert god_map["Gramophone"] == "Soul_Greed_01"
            assert god_map["CounterShelf"] == "Soul_Blessed"
            assert god_map["DoorToBar"] is None

            # Verify unauthenticated takeover while active seat is online is rejected with seat_occupied.
            async with websockets.connect(uri, proxy=None) as ws_unauth:
                await ws_unauth.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Intruder"}))
                err_occ = json.loads(await ws_unauth.recv())
                assert err_occ["type"] == "error" and err_occ["error"] == "seat_occupied", err_occ

            # Verify authenticated reconnect with seat_token succeeds and search_interact works.
            tok = None
            async with websockets.connect(uri, proxy=None) as ws_act:
                await ws_act.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Explorer2", "seat_token": j1["seat_token"]}))
                j2 = json.loads(await ws_act.recv())
                tok = j2["seat_token"]
                f2 = json.loads(await ws_act.recv())
                act_names = [a["action"] for a in f2["available_actions"]]
                assert act_names == ["search_interact"]
                await ws_act.send(
                    json.dumps(
                        {
                            "type": "semantic_action",
                            "seat_token": tok,
                            "action_id": "srch_001",
                            "frame_id": f2["frame_id"],
                            "action": "search_interact",
                            "params": {"spot": "Gramophone"},
                        }
                    )
                )
                ack = json.loads(await ws_act.recv())
                assert ack["ok"] is True, f"search_interact failed: {ack}"
                f3 = json.loads(await ws_act.recv())
                assert f3["world"]["search"]["remaining_searches"] == 2
                gramo = next(s for s in f3["world"]["search"]["spots"] if s["spot"] == "Gramophone")
                assert gramo["interacted"] is True and gramo["can_interact"] is False
                assert gramo["area"] == "bar" and "name_zh" not in gramo

    print("[PASS] 3. 3D 探索房间 (search_mode) 地点抽象、防剧透与交互验证通过")


async def test_4_dual_seat_isolation_and_conformance() -> None:
    # Symmetric isolation test
    async with _run_mock_server(players=2, scenario="duel") as uri:
        async with websockets.connect(uri, proxy=None) as ws1, websockets.connect(uri, proxy=None) as ws2:
            await ws1.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Human"}))
            j1 = json.loads(await ws1.recv())
            assert j1["seat_id"] == "player_1"
            w1 = json.loads(await ws1.recv())
            assert w1["world"]["status"] == "waiting"

            await ws2.send(json.dumps({"type": "join", "protocol": "0.2", "name": "Demon"}))
            j2 = json.loads(await ws2.recv())
            assert j2["seat_id"] == "player_2"

            # Both seats receive the playing broadcast frame.
            f1 = json.loads(await ws1.recv())
            f2 = json.loads(await ws2.recv())
            assert f1["world"]["status"] == "playing" and f2["world"]["status"] == "playing"

            # player_1 sees left drink + own hand, NOT center/right.
            assert f1["world"]["glasses"][0]["known"] is True and f1["world"]["glasses"][0]["drink"]["drink_id"] == 10
            assert f1["world"]["glasses"][1]["known"] is False and f1["world"]["glasses"][1]["drink"] is None
            assert f1["world"]["glasses"][2]["known"] is False and f1["world"]["glasses"][2]["drink"] is None
            assert "hand" in f1["self"]["private"]
            assert len(f1["available_actions"]) == 1 and f1["available_actions"][0]["action"] == "select_glass"

            # player_2 (bartender) sees center drink ONLY, NOT left/right, NOT player_1's hand.
            assert f2["world"]["glasses"][0]["known"] is False and f2["world"]["glasses"][0]["drink"] is None
            assert f2["world"]["glasses"][1]["known"] is True and f2["world"]["glasses"][1]["drink"]["drink_id"] == 20
            assert f2["world"]["glasses"][2]["known"] is False and f2["world"]["glasses"][2]["drink"] is None
            assert f2["self"]["private"] == {}
            assert "hand" not in f2["world"]["opponents"][0]
            assert "private" not in f2["world"]["opponents"][0]
            assert f2["available_actions"] == []

            # player_2 acting out of turn -> not_your_turn
            await ws2.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": j2["seat_token"],
                        "action_id": "p2_early",
                        "frame_id": f2["frame_id"],
                        "action": "bartender_select_glass",
                        "params": {"slot": "right"},
                    }
                )
            )
            ack_early = json.loads(await ws2.recv())
            assert ack_early["ok"] is False and ack_early["error"] == "not_your_turn"

    # Full black-box 2-player check (0 skipped!)
    async with _run_mock_server(players=2, scenario="duel") as uri:
        code = await run_checks(uri=uri, players=2, skip_spectate=False, timeout=5.0, check_v03=True)
        assert code == 0, f"check_server.py (2P) failed with exit code {code}"

    print("[PASS] 4. 双座位（人类+恶魔）双向视角隔离与黑盒合规体检 (8/8 零跳过) 通过")


def test_5_ui_widget_modes_and_back_actions() -> None:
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
        names = [a["action"] for a in acts]
        assert "click_nav" in names, f"{mode}: missing click_nav"
        cn = next(a for a in acts if a["action"] == "click_nav")
        assert cn["params"]["button_index"] == {"type": "enum", "values": list(range(len(labels)))}
        assert ("ui_back" in names) is expect_back, f"{mode}: ui_back mismatch (got {names})"
    # Verify locked/disabled buttons keep their index slot but are excluded from available_actions.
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
    locked_cn = next(a for a in locked_acts if a["action"] == "click_nav")
    assert locked_cn["params"]["button_index"] == {"type": "enum", "values": [0, 2]}
    assert "[危险]" in locked_cn["desc"]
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
    comic_acts = [a["action"] for a in _build_available_actions(comic_raw, "player_1")]
    assert "dialogue_next" in comic_acts and "click_nav" in comic_acts, f"comic_event mismatch: {comic_acts}"
    # Verify open_game_menu only appears in search_mode when can_open_game_menu is explicitly True.
    s_no_menu = _build_available_actions(
        {"mode": "search_mode", "active_seat": "player_1", "search": {"spots": [{"point_id": 15, "can_interact": True}]}},
        "player_1",
    )
    assert [a["action"] for a in s_no_menu] == ["search_interact"]
    s_with_menu = _build_available_actions(
        {"mode": "search_mode", "active_seat": "player_1", "can_open_game_menu": True, "search": {"spots": [{"point_id": 15, "can_interact": True}]}},
        "player_1",
    )
    assert [a["action"] for a in s_with_menu] == ["search_interact", "open_game_menu"]
    trick_raw = {
        "mode": "trick_phase",
        "active_seat": "player_1",
        "hand": [{"index": 0, "skill_id": 1, "name": "查验", "sealed": False, "can_select": True}],
        "glasses": [{"slot": "left", "present": True, "selected_by": "none"}],
    }
    trick_acts = [a["action"] for a in _build_available_actions(trick_raw, "player_1")]
    assert "use_trick" in trick_acts and "skip_trick" in trick_acts and "select_glass" not in trick_acts, (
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
    trick_target_acts = [a["action"] for a in _build_available_actions(trick_target_raw, "player_1")]
    assert trick_target_acts == ["select_glass", "cancel_trick"], f"trick_target mismatch: {trick_target_acts}"
    # Cross-check: every widget kind declared in main.lua detect_top_ui() must exist in UI_MODES.
    lua_src = (ROOT / "ue4ss_mod" / "GameJackBridge" / "scripts" / "main.lua").read_text(encoding="utf-8")
    m_block = re.search(r"local priority = \{(.*?)\n\s*\}", lua_src, re.S)
    assert m_block, "detect_top_ui priority table not found in main.lua"
    lua_kinds = set(re.findall(r'^\s*\{\s*"[^"]+"\s*,\s*"([^"]+)"', m_block.group(1), re.M))
    missing_in_py = lua_kinds - UI_MODES
    assert not missing_in_py, f"main.lua widget kinds missing from pukey_gj_server.UI_MODES: {missing_in_py}"
    print(
        f"[PASS] 5. 全量 UI 控件模式与返回动作 + Lua/Python 一致性测试 "
        f"({len(cases) + 2}/{len(cases) + 2} 种界面, {len(lua_kinds)} 个 Lua 控件全覆盖)"
    )


async def test_6_waiting_race_diff_events_and_stale_dialogue() -> None:
    # 1) duel_waiting / idle exposes `wait` action.
    for m in ("duel_waiting", "idle"):
        acts = _build_available_actions({"mode": m, "active_seat": "player_1"}, "player_1")
        assert [a["action"] for a in acts] == ["wait"], f"{m} should expose wait, got {acts}"

    # 2) Stale dialogue text/visible is cleared outside dialogue/comic_event.
    stale_frame = _build_frame(
        {
            "mode": "select_glass",
            "active_seat": "player_1",
            "in_main_game": True,
            "dialogue": {"visible": True, "waiting_for_next": False, "text": "残留旧台词"},
        },
        frame_id=10,
    )
    assert stale_frame["world"]["dialogue"] == {"visible": False, "waiting_for_next": False, "text": ""}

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
    assert "进入酒吧探索模式" in ev_texts, ev_texts

    # 4) dialogue_next race absorption & wait action over live WS.
    backend = MockStateBackend(players=1, scenario="duel")
    backend.mode = "dialogue"
    gj = PukeyGameJackServer(backend, players=1)
    server = await websockets.serve(gj.handle_ws, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            await ws.send(json.dumps({"type": "join", "protocol": "0.2", "name": "RaceTester"}))
            joined = json.loads(await ws.recv())
            tok = joined["seat_token"]
            f0 = json.loads(await ws.recv())
            assert f0["world"]["mode"] == "dialogue"

            # Backend advances to duel_waiting BEFORE dialogue_next arrives.
            backend.mode = "duel_waiting"
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "race_dlg_1",
                        "frame_id": f0["frame_id"],
                        "action": "dialogue_next",
                        "params": {},
                    }
                )
            )
            ack1 = json.loads(await ws.recv())
            assert ack1["ok"] is True, f"dialogue_next race should be absorbed: {ack1}"
            f1 = json.loads(await ws.recv())
            assert f1["world"]["mode"] == "duel_waiting"
            assert [a["action"] for a in f1["available_actions"]] == ["wait"]

            # Calling `wait` succeeds and returns refreshed frame.
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "wait_1",
                        "frame_id": f1["frame_id"],
                        "action": "wait",
                        "params": {},
                    }
                )
            )
            ack2 = json.loads(await ws.recv())
            assert ack2["ok"] is True, f"wait action failed: {ack2}"
            _f2 = json.loads(await ws.recv())
    finally:
        server.close()
        await server.wait_closed()

    print("[PASS] 6. 第三轮回归：duel_waiting wait 动作、对话残留清理、差分事件与 dialogue_next 竞态吸收通过")


async def test_7_strict_isolation_and_canary_guards() -> None:
    """Verify canary secrets, UE5 class_name stripping, prefix filtering, and --strict-isolation downgrade."""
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

    for seat_id, is_spec in (("player_1", False), ("player_2", False), ("player_1", True)):
        f = _build_frame(
            canary_raw,
            frame_id=1,
            seat_id=seat_id,
            ready=True,
            spectator=is_spec,
            spectator_view="public",
        )
        blob = json.dumps(f, ensure_ascii=False)
        for c in canaries:
            assert c not in blob, f"Canary leaked to seat={seat_id} spec={is_spec}: {c}"
        if seat_id == "player_1":
            assert "CANARY_BARTENDER_DRINK" not in blob, "bartender_drink leaked to player_1/public"
            ui = f["world"]["ui"]
            assert ui is not None and "class_name" not in ui
            assert all("class_name" not in b for b in ui["buttons"])
            assert "WBP_CANARY_WIDGET_CLASS" not in f["summary_text"]

    # Omniscient spectator still gets god_view when explicitly enabled.
    f_omni = _build_frame(canary_raw, frame_id=1, ready=True, spectator=True, spectator_view="omniscient")
    assert "god_view" in f_omni
    assert f_omni["god_view"]["glasses"][0]["true_drink"]["name"] == "CANARY_OMNI_DRINK"
    assert f_omni["god_view"]["search_spots"][0]["true_soul_id"] == "CANARY_SOUL_SECRET"

    # Strict isolation mode must downgrade omniscient spectator requests to public.
    gj = PukeyGameJackServer(MockStateBackend(players=1, scenario="duel"), players=1, allow_omniscient=False)
    server = await websockets.serve(gj.handle_ws, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    uri = f"ws://127.0.0.1:{port}"
    try:
        async with websockets.connect(uri, proxy=None) as ws_p:
            await ws_p.send(json.dumps({"type": "join", "protocol": "0.2", "name": "StrictP1"}))
            assert json.loads(await ws_p.recv())["type"] == "joined"
            _ = json.loads(await ws_p.recv())

            async with websockets.connect(uri, proxy=None) as ws:
                await ws.send(json.dumps({"type": "spectate", "protocol": "0.2", "spectator_view": "omniscient"}))
                ack = json.loads(await ws.recv())
                assert ack["type"] == "spectating" and ack["spectator_view"] == "public", ack
                frame = json.loads(await ws.recv())
                assert frame["spectator_view"] == "public"
                assert "god_view" not in frame
                assert frame["world"]["glasses"][1]["drink"] is None
                assert frame["world"]["glasses"][2]["drink"] is None
                assert "omniscient_drink" not in json.dumps(frame)
    finally:
        server.close()
        await server.wait_closed()

    print("[PASS] 7. 严格隔离与金丝雀防泄漏：前缀过滤、UE5 类名剥离与 --strict-isolation 降级通过")


async def test_8_v04_protocol_feedback_and_get_asset() -> None:
    async with _run_mock_server(players=1, scenario="search") as uri:
        async with websockets.connect(uri, proxy=None) as ws:
            await ws.send(json.dumps({"type": "join", "protocol": "0.4", "name": "V04Probe"}))
            joined = json.loads(await ws.recv())
            assert joined["type"] == "joined" and joined["protocol"] == "0.4"
            tok = joined["seat_token"]
            f1 = json.loads(await ws.recv())
            assert f1["protocol"] == "0.4"

            # Verify get_asset returns standard RFC-v0.4 asset_not_found error.
            await ws.send(json.dumps({"type": "get_asset", "seat_token": tok, "asset_id": "sprite:missing"}))
            err = json.loads(await ws.recv())
            assert err["type"] == "error" and err["error"] == "asset_not_found"

            # Verify action_ack includes settled_frame_id matching the next frame and feedback.outcome.
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "v04_srch_001",
                        "frame_id": f1["frame_id"],
                        "action": "search_interact",
                        "params": {"spot": "Gramophone"},
                    }
                )
            )
            ack = json.loads(await ws.recv())
            f2 = json.loads(await ws.recv())
            assert ack["ok"] is True
            assert ack["settled_frame_id"] == f2["frame_id"]
            assert isinstance(ack.get("feedback"), dict)
            assert ack["feedback"]["outcome"] in ("applied", "turned", "blocked", "no_effect", "triggered_cutscene")
            assert ack["feedback"].get("summary")

    print("[PASS] 8. GameJack v0.4 协议协商、settled_frame_id、feedback 回执与 get_asset 标准错误通过")


def test_9_skill_descriptions_and_discard_flow() -> None:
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
    f1 = _build_frame(base_raw, frame_id=1)
    assert f1["self"]["private"]["hand"][0]["description"] == "翻开1杯暗杯查看酒种"
    assert f1["world"]["active_fam_rules"][0]["description"] == "每回合最后一杯酒精度+2"
    assert f1["world"]["discard"]["can_confirm"] is False
    act_names_1 = [a["action"] for a in f1["available_actions"]]
    assert act_names_1 == ["toggle_discard"], f"expected only toggle_discard before selection, got {act_names_1}"
    assert f1["available_actions"][0]["params"]["index"]["values"] == [0, 1]

    # Once required count is selected, confirm_discard becomes available.
    raw_ready = json.loads(json.dumps(base_raw))
    raw_ready["hand"][1]["discard_selected"] = True
    raw_ready["discard"]["selected_count"] = 1
    raw_ready["discard"]["can_confirm"] = True
    raw_ready["discard"]["selected_indices"] = [1]
    f2 = _build_frame(raw_ready, frame_id=2)
    act_names_2 = [a["action"] for a in f2["available_actions"]]
    assert act_names_2 == ["toggle_discard", "confirm_discard"], f"expected toggle+confirm, got {act_names_2}"
    assert "已选 1/1 (可确认)" in f2["summary_text"]

    # trick_phase includes card descriptions in use_trick desc.
    trick_raw = json.loads(json.dumps(base_raw))
    trick_raw["mode"] = "trick_phase"
    trick_acts = _build_available_actions(trick_raw, "player_1")
    use_act = next(a for a in trick_acts if a["action"] == "use_trick")
    assert "翻开1杯暗杯查看酒种" in use_act["desc"]

    print("[PASS] 9. 技能/恶魔规则描述透传与 discard 阶段 toggle_discard + confirm_discard 门控通过")


async def test_10_error_recovery_legal_list() -> None:
    """Verify v0.4 optional error_recovery=legal_list capability and ack available_actions."""
    async with _run_mock_server(players=1, scenario="search") as uri:
        async with websockets.connect(uri, proxy=None) as ws:
            await ws.send(json.dumps({"type": "join", "protocol": "0.4", "name": "ErrRecAgent"}))
            joined = json.loads(await ws.recv())
            assert joined["type"] == "joined"
            caps = joined.get("capabilities") or {}
            assert caps.get("error_recovery") == "legal_list", f"unexpected capabilities: {caps}"
            tok = joined["seat_token"]

            frame = json.loads(await ws.recv())
            fid = frame["frame_id"]
            expected_acts = frame["available_actions"]
            assert expected_acts

            # 1) illegal_action returns available_actions matching current frame
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "err_rec_illegal",
                        "frame_id": fid,
                        "action": "nonexistent_move",
                        "params": {},
                    }
                )
            )
            ack1 = json.loads(await ws.recv())
            assert ack1["ok"] is False and ack1["error"] == "illegal_action"
            assert ack1.get("available_actions") == expected_acts

            # 2) invalid_params returns available_actions matching current frame
            await ws.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok,
                        "action_id": "err_rec_bad_params",
                        "frame_id": fid,
                        "action": "search_interact",
                        "params": {"spot": "NONEXISTENT_SPOT"},
                    }
                )
            )
            ack2 = json.loads(await ws.recv())
            assert ack2["ok"] is False and ack2["error"] == "invalid_params"
            assert ack2.get("available_actions") == expected_acts

        # 3) Switch server to silent mode via loopback set_server_options -> no available_actions on reject
        async with websockets.connect(uri, proxy=None) as ws_opt:
            await ws_opt.send(
                json.dumps({"type": "set_server_options", "error_recovery": "silent", "destructive_guard": True})
            )
            opt_ack = json.loads(await ws_opt.recv())
            assert opt_ack["type"] == "server_options"
            assert opt_ack["error_recovery"] == "silent" and opt_ack["destructive_guard"] is True

        async with websockets.connect(uri, proxy=None) as ws2:
            await ws2.send(json.dumps({"type": "join", "protocol": "0.4", "name": "SilentAgent"}))
            joined2 = json.loads(await ws2.recv())
            assert (joined2.get("capabilities") or {}).get("error_recovery") == "silent"
            tok2 = joined2["seat_token"]
            f2 = json.loads(await ws2.recv())
            await ws2.send(
                json.dumps(
                    {
                        "type": "semantic_action",
                        "seat_token": tok2,
                        "action_id": "err_rec_silent_illegal",
                        "frame_id": f2["frame_id"],
                        "action": "nonexistent_move",
                        "params": {},
                    }
                )
            )
            ack3 = json.loads(await ws2.recv())
            assert ack3["ok"] is False and ack3["error"] == "illegal_action"
            assert "available_actions" not in ack3

    print("[PASS] 10. v0.4 error_recovery (legal_list/silent) 切换、高危保护选项与失败回执通过")


async def test_11_builtin_ai_driver_mock_llm() -> None:
    """End-to-end offline test of BuiltinAIDriver against a local mock Anthropic HTTP endpoint."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import builtin_ai_driver

    # 1) Unit check: history trimming & consecutive-user dedupe (prevents Anthropic 400).
    hist: list[dict[str, object]] = []
    for i in range(20):
        hist = builtin_ai_driver._append_user_history(hist, f"u{i}", max_len=16)
        if i % 5 == 0:
            # Simulate pause before assistant reply -> consecutive user message.
            hist = builtin_ai_driver._append_user_history(hist, f"u{i}_retry", max_len=16)
        hist.append({"role": "assistant", "content": f"a{i}"})
    hist = builtin_ai_driver._append_user_history(hist, "u_final", max_len=16)
    assert len(hist) <= 16 and hist[0]["role"] == "user"
    for idx in range(len(hist)):
        expected_role = "user" if idx % 2 == 0 else "assistant"
        assert hist[idx]["role"] == expected_role, f"role broken at {idx}: {hist}"

    # 2) Mock Anthropic server enforcing strict message role rules + testing legal_list recovery.
    mock_errors: list[str] = []
    llm_calls: list[dict[str, object]] = []
    done_ev = threading.Event()

    class _MockAnthropicHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
            if self.headers.get("x-api-key") != "secret-test-key":
                mock_errors.append("missing or wrong x-api-key")
            msgs = body.get("messages") or []
            if not msgs or msgs[0].get("role") != "user":
                mock_errors.append(f"first message must be user, got: {msgs[:1]}")
            for idx in range(1, len(msgs)):
                if msgs[idx].get("role") == msgs[idx - 1].get("role"):
                    mock_errors.append(f"consecutive {msgs[idx].get('role')} at index {idx}")

            call_no = len(llm_calls) + 1
            llm_calls.append(body)

            if call_no == 1:
                tool_input = {
                    "action": "bogus_invalid_action",
                    "params": {},
                    "intent": "故意触发拒单测试",
                    "thought": "先提交非法动作验证 legal_list 反馈",
                }
            else:
                last_user = str(msgs[-1].get("content") or "")
                if "PREVIOUS ACTION REJECTED" not in last_user:
                    mock_errors.append("call 2 missing PREVIOUS ACTION REJECTED feedback")
                if "CURRENT LEGAL ACTIONS:" not in last_user:
                    mock_errors.append("call 2 missing CURRENT LEGAL ACTIONS legal_list")
                tool_input = {
                    "action": "search_interact",
                    "params": {"spot": "Gramophone"},
                    "intent": "按合法表自纠交互留声机",
                    "thought": "收到合法表后改选 Gramophone",
                }
                done_ev.set()

            resp = {
                "id": f"msg_mock_{call_no}",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"tu_{call_no}",
                        "name": "gamejack_act",
                        "input": tool_input,
                    }
                ],
                "usage": {"input_tokens": 120, "output_tokens": 40},
            }
            raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class _MockHub:
        def __init__(self) -> None:
            self.ai_paused = False
            self.events: list[dict[str, object]] = []

        def pop_directives_since(self, cursor: int) -> dict[str, object]:
            return {"latest_id": cursor, "one_shot": [], "persistent": []}

        def emit(self, payload: dict[str, object]) -> None:
            self.events.append(payload)

    http_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockAnthropicHandler)
    http_port = http_srv.server_address[1]
    http_thread = threading.Thread(target=http_srv.serve_forever, daemon=True)
    http_thread.start()

    hub = _MockHub()
    driver = builtin_ai_driver.BuiltinAIDriver(hub)
    try:
        async with _run_mock_server(players=1, scenario="search") as uri:
            driver.start(
                {
                    "provider": "anthropic",
                    "api_type": "anthropic",
                    "base_url": f"http://127.0.0.1:{http_port}",
                    "model": "mock-claude",
                    "api_key": "secret-test-key",
                    "ws_uri": uri,
                }
            )
            deadline = asyncio.get_running_loop().time() + 8.0
            while asyncio.get_running_loop().time() < deadline:
                ok_thoughts = [
                    e
                    for e in hub.events
                    if isinstance(e, dict)
                    and e.get("type") == "thought"
                    and isinstance(e.get("data"), dict)
                    and e["data"].get("action") == "search_interact"
                    and (e["data"].get("outcome") or {}).get("status") == "ok"
                ]
                if done_ev.is_set() and ok_thoughts:
                    break
                await asyncio.sleep(0.1)

            st = driver.status()
            driver.stop()

            assert not mock_errors, f"mock Anthropic validation errors: {mock_errors}"
            assert len(llm_calls) >= 2, f"expected >=2 LLM calls, got {len(llm_calls)}"
            assert st["turns"] >= 2 and st["in_tokens"] >= 240 and st["out_tokens"] >= 80, st
            assert "secret-test-key" not in json.dumps(st), "API key leaked into status!"
            fail_thoughts = [
                e["data"]
                for e in hub.events
                if isinstance(e, dict)
                and e.get("type") == "thought"
                and isinstance(e.get("data"), dict)
                and e["data"].get("action") == "bogus_invalid_action"
                and (e["data"].get("outcome") or {}).get("status") == "fail"
            ]
            assert fail_thoughts, "expected rejected action thought to be recorded"
            ok_thoughts = [
                e["data"]
                for e in hub.events
                if isinstance(e, dict)
                and e.get("type") == "thought"
                and isinstance(e.get("data"), dict)
                and e["data"].get("action") == "search_interact"
                and (e["data"].get("outcome") or {}).get("status") == "ok"
            ]
            assert ok_thoughts, "expected self-corrected search_interact thought to succeed"
    finally:
        driver.stop()
        http_srv.shutdown()
        http_srv.server_close()

    print("[PASS] 11. BuiltinAIDriver 本地假 LLM 闭环：历史交替、API Key 不外泄、legal_list 拒单自纠通过")


async def main() -> None:
    print("PUKEY GODDESS SHOT TRICK — GameJack v0.4 Offline Test Suite")
    print("=" * 72)
    await test_1_single_player_anti_spoiler()
    await test_2_single_player_blackbox_conformance()
    await test_3_search_mode_hotspots_and_anti_spoiler()
    await test_4_dual_seat_isolation_and_conformance()
    test_5_ui_widget_modes_and_back_actions()
    await test_6_waiting_race_diff_events_and_stale_dialogue()
    await test_7_strict_isolation_and_canary_guards()
    await test_8_v04_protocol_feedback_and_get_asset()
    test_9_skill_descriptions_and_discard_flow()
    await test_10_error_recovery_legal_list()
    await test_11_builtin_ai_driver_mock_llm()
    print("=" * 72)
    print("ALL 11/11 OFFLINE TEST SUITES PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
