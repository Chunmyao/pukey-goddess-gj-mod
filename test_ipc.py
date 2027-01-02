"""Real temporary-directory IPC tests, independent of UE4SS and Steam."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gamejack import GameJackClient

from pukey_game import MockStateBackend, SEAT_PLAYER
from pukey_gj_server import make_server
from pukey_ipc import FileIPCBackend

LUA = Path(__file__).parent / "ue4ss_mod" / "GameJackBridge" / "scripts" / "main.lua"


async def _recv_until(client: GameJackClient, target_type: str, *, req_id: str | None = None, timeout: float = 7.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError(f"Timed out waiting for {target_type!r} (id={req_id!r})")
        msg = await client.recv(timeout=remaining)
        if msg.get("type") == target_type and (req_id is None or msg.get("id") == req_id):
            return msg


class IPCRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ipc = FileIPCBackend(Path(tmp.name))
        self.addCleanup(self.ipc.close)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)
        self.before = {"state_seq": 20, "mode": "select_glass", "player": {"alcohol": 4}}
        self.publish(self.ipc.state_path, self.before)

    def publish(self, path, obj):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)

    def pending(self, action="pick_cup", cup="mid", timeout=2.0):
        job = self.pool.submit(self.ipc.send_command, action, {"cup": cup}, timeout)
        deadline = time.monotonic() + 1.0
        while not self.ipc.cmd_path.exists():
            if job.done():
                self.fail(f"Command missing: {job.result()}")
            if time.monotonic() >= deadline:
                self.fail("No command in IPC directory")
            time.sleep(0.005)
        return job, json.loads(self.ipc.cmd_path.read_bytes())

    def test_03_pick_cup_waits_for_the_acknowledged_snapshot_and_real_change(self):
        job, cmd = self.pending()
        self.assertEqual((cmd["action"], cmd["params"]), ("select_glass", {"slot": "center"}))
        self.assertEqual(cmd["expected_state_seq"], 20)
        self.assertIn("expires_at", cmd)
        self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True, "state_seq": 22})
        time.sleep(0.1)
        self.assertFalse(job.done(), "Early Lua ack must not settle an old state")
        self.publish(self.ipc.state_path, dict(self.before, state_seq=21, turn=3))
        time.sleep(0.06)
        self.assertFalse(job.done(), "A changed snapshot from before the ack cannot settle the cup")
        self.publish(self.ipc.state_path, dict(self.before, state_seq=22, debug_tick=99))
        time.sleep(0.06)
        self.assertFalse(job.done(), "A heartbeat cannot settle the cup")
        self.publish(self.ipc.state_path, dict(self.before, state_seq=23, player={"alcohol": 9}))
        self.assertEqual(job.result(timeout=2), (True, None, ""))
        self.assertEqual(self.ipc.read_state()["player"]["alcohol"], 9)
        self.publish(self.ipc.state_path, dict(self.before, state_seq=24))
        self.assertEqual(self.ipc.settled_state["state_seq"], 23)
        self.assertEqual(self.ipc.settled_state["player"]["alcohol"], 9)

    def test_03_wire_ack_and_frame_use_the_settled_table(self):
        game = MockStateBackend()
        self.publish(self.ipc.state_path, game.read_state())

        def slow_lua():
            deadline = time.monotonic() + 2.0
            while not self.ipc.cmd_path.exists():
                if time.monotonic() >= deadline:
                    self.fail("The WS action never reached the file bridge")
                time.sleep(0.005)
            cmd = json.loads(self.ipc.cmd_path.read_bytes())
            self.assertEqual((cmd["action"], cmd["params"]), ("select_glass", {"slot": "center"}))
            self.assertTrue(game.send_command("pick_cup", {"cup": "mid"})[0])
            result = game.read_state()
            self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True, "state_seq": result["state_seq"]})
            time.sleep(0.1)
            self.publish(self.ipc.state_path, result)

        async def exercise():
            server = make_server(mock=False, port=0, ipc_dir=self.ipc.ipc_dir, register_instance=False)
            bound = await server.start()
            try:
                uri = f"ws://127.0.0.1:{bound}"
                async with GameJackClient(uri) as player:
                    await player.connect()
                    before = await _recv_until(player, "frame")
                    self.assertEqual(before["state"]["player"]["alcohol"], 4)
                    producer = self.pool.submit(slow_lua)
                    await player.act(
                        "pick_cup",
                        {"cup": "mid"},
                        req_id="req_pick",
                        actor=SEAT_PLAYER,
                        state_seq=before["seq"],
                    )
                    ack = await _recv_until(player, "ack", req_id="req_pick", timeout=7.0)
                    producer.result(timeout=2)
                    self.assertTrue(ack["ok"])
                    frame = await _recv_until(player, "frame", timeout=5.0)
                    self.assertGreater(frame["seq"], before["seq"])
                    self.assertEqual(frame["state"]["player"]["alcohol"], 9)
                    self.assertEqual(frame["state"]["glasses"][1]["selected_by"], "player")
            finally:
                await server.stop()

        asyncio.run(exercise())

    def test_slow_lua_keeps_ws_ping_live_and_preserves_dedup(self):
        game = MockStateBackend()
        self.publish(self.ipc.state_path, game.read_state())

        async def exercise():
            server = make_server(mock=False, port=0, ipc_dir=self.ipc.ipc_dir, register_instance=False)
            bound = await server.start()
            try:
                uri = f"ws://127.0.0.1:{bound}"
                async with GameJackClient(uri) as player:
                    await player.connect()
                    before = await _recv_until(player, "frame")
                    await player.act(
                        "pick_cup",
                        {"cup": "mid"},
                        req_id="pick",
                        actor=SEAT_PLAYER,
                        state_seq=before["seq"],
                    )
                    deadline = time.monotonic() + 2.0
                    while not self.ipc.cmd_path.exists():
                        if time.monotonic() >= deadline:
                            self.fail("The event loop did not deliver command to Lua")
                        await asyncio.sleep(0.005)
                    cmd = json.loads(self.ipc.cmd_path.read_bytes())

                    # WS ping stays responsive while the ticker thread blocks on Lua IPC
                    pong = await player._ws.ping()
                    await asyncio.wait_for(pong, 1.5)

                    # Duplicate req_id while in-flight does not overwrite cmd.json
                    await player.act(
                        "pick_cup",
                        {"cup": "mid"},
                        req_id="pick",
                        actor=SEAT_PLAYER,
                        state_seq=before["seq"],
                    )
                    self.assertEqual(json.loads(self.ipc.cmd_path.read_bytes()), cmd)

                    self.assertTrue(game.send_command("pick_cup", {"cup": "mid"})[0])
                    self.publish(self.ipc.state_path, game.read_state())
                    self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True, "state_seq": game.seq})

                    ack = await _recv_until(player, "ack", req_id="pick")
                    self.assertTrue(ack["ok"])
                    frame = await _recv_until(player, "frame")
                    self.assertEqual(frame["state"]["player"]["alcohol"], 9)
                    self.assertFalse(self.ipc.cmd_path.exists())

                    # Post-completion duplicate req_id replays cached ack
                    await player.act(
                        "pick_cup",
                        {"cup": "mid"},
                        req_id="pick",
                        actor=SEAT_PLAYER,
                        state_seq=before["seq"],
                    )
                    dup_ack = await _recv_until(player, "ack", req_id="pick")
                    self.assertTrue(dup_ack["ok"])
            finally:
                await server.stop()

        asyncio.run(exercise())

    def test_live_shutdown_drains_pending_command_and_bind_failure_releases_backend(self):
        self.publish(self.ipc.state_path, MockStateBackend().read_state())

        async def exercise():
            server = make_server(port=0, ipc_dir=self.ipc.ipc_dir, register_instance=False)
            bound = await server.start()
            worker = server._ticker_thread
            try:
                collision = make_server(port=bound, ipc_dir=self.ipc.ipc_dir, register_instance=False)
                with self.assertRaises(OSError):
                    await collision.start()
                self.assertIsNone(collision._ticker_thread)

                async with GameJackClient(f"ws://127.0.0.1:{bound}") as player:
                    await player.connect()
                    before = await _recv_until(player, "frame")
                    await player.act(
                        "pick_cup",
                        {"cup": "mid"},
                        req_id="drain_pick",
                        actor=SEAT_PLAYER,
                        state_seq=before["seq"],
                    )
                    deadline = time.monotonic() + 2.0
                    while not self.ipc.cmd_path.exists():
                        if time.monotonic() >= deadline:
                            self.fail("Expected cmd.json before shutdown")
                        await asyncio.sleep(0.005)
                    cmd = json.loads(self.ipc.cmd_path.read_bytes())

                    stopping = asyncio.create_task(server.stop())
                    self.assertFalse(stopping.done(), "Must wait for in-flight Lua transaction")
                    self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": False, "error": "illegal_action"})
                    await asyncio.wait_for(stopping, 3.0)
            finally:
                await server.stop()
            self.assertFalse(worker.is_alive())
            self.assertFalse(self.ipc.cmd_path.exists())

        asyncio.run(exercise())

    def test_03_bartender_accepts_exact_seq_and_ignores_other_ack(self):
        job, cmd = self.pending("bartender_pick_cup", "right")
        self.assertEqual(cmd["action"], "bartender_select_glass")
        self.assertEqual(cmd["params"], {"slot": "right"})
        self.publish(self.ipc.ack_path, {"cmd_id": "old", "ok": False, "error": "illegal_action"})
        self.publish(self.ipc.state_path, dict(self.before, state_seq=21, bartender={"alcohol": 7}))
        time.sleep(0.06)
        self.assertFalse(job.done())
        self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True, "state_seq": 21})
        self.assertTrue(job.result(timeout=2)[0])

    def test_03_timeout_never_claims_a_stale_selection_succeeded(self):
        job, cmd = self.pending(timeout=0.25)
        self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True, "state_seq": 21})
        ok, code, detail = job.result(timeout=2)
        self.assertFalse(ok)
        self.assertEqual(code, "illegal_action")
        self.assertIn("state_seq", detail)
        self.assertFalse(self.ipc.cmd_path.exists())

    def test_03_unacknowledged_command_is_removed_on_timeout(self):
        result = self.ipc.send_command("pick_cup", {"cup": "left"}, timeout=0.08)
        self.assertFalse(result[0])
        self.assertIn("Lua ack", result[2])
        self.assertFalse(self.ipc.cmd_path.exists())
        self.assertEqual(list(self.ipc.ipc_dir.glob("*.tmp")), [])

    def test_03_missing_or_invalid_ack_seq_is_not_a_success(self):
        for seq in (None, False, 20, "21"):
            with self.subTest(seq=seq):
                job, cmd = self.pending()
                self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True, "state_seq": seq})
                self.assertEqual(job.result(timeout=2)[:2], (False, "illegal_action"))

    def test_01_stale_button_and_stale_lua_state_are_rejected_before_delivery(self):
        old = {"mode": "menu", "state_seq": 21, "ui": {"buttons": [{"index": 0, "label": "返回"}]}}
        new = dict(old, state_seq=22, ui={"buttons": [{"index": 0, "label": "退出游戏"}]})
        self.publish(self.ipc.state_path, new)
        result = self.ipc.send_command("click_nav", {"button_index": 0}, expected_state=old)
        self.assertEqual(result[:2], (False, "stale_frame"))
        self.assertFalse(self.ipc.cmd_path.exists())
        stale = time.time() - 60
        os.utime(self.ipc.state_path, (stale, stale))
        self.assertIsNone(self.ipc.read_state())
        self.assertEqual(self.ipc.send_command("click_nav", {"button_index": 0})[1], "stale_frame")
        self.assertFalse(self.ipc.cmd_path.exists())

    def test_03_windows_file_swap_reads_only_complete_snapshots(self):
        self.ipc.state_path.rename(self.ipc.ipc_dir / "state.json.previous")
        self.assertEqual(self.ipc.read_state(), self.before)
        self.publish(self.ipc.state_path, dict(self.before, state_seq=21))
        self.assertEqual(self.ipc.read_state()["state_seq"], 21)

    def test_03_polling_reader_never_blocks_lua_rename_swap(self):
        import threading

        stop = threading.Event()
        errors = []

        def poll():
            while not stop.is_set():
                try:
                    self.ipc.read_state()
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                    return

        reader = threading.Thread(target=poll, daemon=True)
        reader.start()
        try:
            previous = self.ipc.ipc_dir / "state.json.previous"
            tmp = self.ipc.ipc_dir / "state.json.tmp"
            for seq in range(21, 121):
                tmp.write_text(json.dumps(dict(self.before, state_seq=seq)), encoding="utf-8")
                previous.unlink(missing_ok=True)
                os.rename(self.ipc.state_path, previous)
                os.rename(tmp, self.ipc.state_path)
                previous.unlink(missing_ok=True)
        finally:
            stop.set()
            reader.join(timeout=2)
        self.assertEqual(errors, [])
        self.assertEqual(self.ipc.read_state()["state_seq"], 120)

    def test_03_read_state_never_goes_backwards_to_previous(self):
        self.publish(self.ipc.state_path, dict(self.before, state_seq=30))
        self.assertEqual(self.ipc.read_state()["state_seq"], 30)
        self.ipc.state_path.rename(self.ipc.ipc_dir / "state.json.gone")
        self.publish(self.ipc.ipc_dir / "state.json.previous", dict(self.before, state_seq=29))
        self.assertIsNone(self.ipc.read_state())
        self.publish(self.ipc.state_path, dict(self.before, state_seq=31))
        self.assertEqual(self.ipc.read_state()["state_seq"], 31)

    def test_03_second_suite_process_on_same_ipc_dir_is_refused(self):
        import subprocess
        import sys

        code = (
            "from pathlib import Path; from pukey_ipc import FileIPCBackend; "
            f"FileIPCBackend(Path({str(self.ipc.ipc_dir)!r}))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=Path(__file__).parent,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already owns IPC dir", result.stderr)


class LuaContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = LUA.read_text(encoding="utf-8")

    def test_03_lua_publishes_before_success_ack_and_checks_session(self):
        source = self.source
        self.assertIn("state_seq = bridge.state_seq + 1", source)
        self.assertIn("cmd.expected_state_seq <= bridge.initial_seq", source)
        self.assertIn("os.time() >= cmd.expires_at", source)
        self.assertNotIn('io.open(dst_path, "wb")', source)
        publish = source[source.index("local function publish_snapshot"):source.index("local function write_ack")]
        self.assertLess(
            publish.index("write_atomic_json(STATE_TMP, STATE_PATH, snap)"),
            publish.index("bridge.state_seq = snap.state_seq"),
        )
        self.assertIn("if not ok then return nil, err end", publish)
        ack = source[source.index("local function write_ack"):source.index("local function same_menu")]
        self.assertIn("state_seq = state_seq", ack)
        execute = source[source.index("local function execute_command"):source.index("local function install_hook")]
        self.assertEqual(execute.count("write_ack(cmd_id, true"), 1)
        self.assertLess(
            execute.index("local state_seq, err = publish_snapshot()"),
            execute.index('write_ack(cmd_id, true, nil, "", state_seq)'),
        )
        self.assertIn("not same_menu(cmd.expected_ui, current.ui)", execute)

    def test_11_lua_explicit_false_preserved(self):
        self.assertRegex(
            self.source,
            re.compile(
                r'if ok_can and type\(can_res\) == "boolean" then\s+'
                r'can_interact = can_res\s+else\s+can_interact = not interacted\s+end'
            ),
        )
        self.assertNotIn("and can_res or (not interacted)", self.source)

    def test_search_interact_focus_and_hand_choice_prompt(self):
        source = self.source
        si = source[
            source.index('elseif action == "search_interact" then'):source.index('elseif action == "start_new_game" then')
        ]
        self.assertIn('safe_call(target, "Interacted")', si)
        self.assertNotIn('safe_call(target, "EndFocus")', si)
        self.assertIn('safe_call(other, "EndFocus")', si)
        self.assertIn("IsActorHiddenInGame", si)
        self.assertIn("bCanInteractWhenLose", si)
        prompt_fn = source[
            source.index("local function extract_hand_choice_prompt"):source.index("local function detect_top_ui")
        ]
        prompt_code = "\n".join(line.split("--", 1)[0] for line in prompt_fn.splitlines())
        self.assertIn("BCS_DialogueTextWidget", prompt_code)
        self.assertIn("RewardChoiceTitle", prompt_code)
        self.assertIn("FocusingText", prompt_code)
        self.assertNotIn("SoulID", prompt_code)
        self.assertNotIn("RewardEffects", prompt_code)
        self.assertIn('safe_get(pdata, "ChoiceAcceptText")', source)
        self.assertIn('safe_get(pdata, "ChoiceRejectText")', source)
        for bad_ftext_fn in (
            "GetChoiceAcceptText",
            "GetChoiceRejectText",
            "GetInteractActionText",
            "GetApproachMessage",
            "GetSkillDescriptionMain",
            "GetText",
        ):
            self.assertNotIn(f'"{bad_ftext_fn}"', source)
        self.assertIn('safe_call(prog_sub, "GetCoin")', source)
        self.assertIn("BCS_ChobiCommand_VoiceSyncDialogue", source)
        self.assertIn('safe_get(cur_cmd, "Auto") ~= true', source)
        self.assertIn('if mode == "board_reroll" and bridge.is_shuffled then', source)
        self.assertIn("RichTextBlock", source)

    def test_fam_rule_full_hand_choice_not_misclassified_as_board_reroll(self):
        source = self.source
        self.assertIn('safe_call(main_sub, "IsFamRuleGaugeFull")', source)
        self.assertIn(
            "if main_active and not in_event and not has_wait_choice and not fam_rule_gauge_full then",
            source,
        )
        self.assertIn('"LastSuggestedFamSkill"', source)

    def test_interacted_reward_spots_filtered_except_door_to_bar(self):
        source = self.source
        helper = source[
            source.index("local function is_one_time_reward_spot"):source.index("local function inject_action_tap")
        ]
        self.assertIn('"bIsSpendSearchCost"', helper)
        self.assertIn('"SoulID"', helper)
        self.assertIn("if spends_cost == false then return false end", helper)
        tap = source[
            source.index("local function inject_action_tap"):source.index("local function read_fallback_dialogue_text")
        ]
        self.assertIn("{ X = 1.0, Y = 0.0, Z = 0.0 }", tap)
        self.assertIn("{ X = 0.0, Y = 0.0, Z = 0.0 }", tap)
        snap = source[source.index("-- 3D Exploration (SearchMode)"):source.index("-- Scan active ChobiScript")]
        self.assertIn('pid ~= 15 and label ~= "返回吧台"', snap)
        self.assertIn("elseif interacted and not repeatable_reward then", snap)
        self.assertIn("elseif not (interacted and repeatable_reward) then", snap)
        si = source[
            source.index('elseif action == "search_interact" then'):source.index('elseif action == "start_new_game" then')
        ]
        self.assertIn('pid ~= 15 and lbl ~= "返回吧台"', si)
        self.assertIn("if interacted and not repeatable_reward then", si)
        self.assertIn("not (interacted and repeatable_reward) and ok_ci and ci_val == false", si)
        self.assertIn('"spot already interacted for point_id="', si)

    def test_search_dialogue_fallback_and_settings_ax_guards(self):
        source = self.source
        fb = source[
            source.index("local function read_fallback_dialogue_text"):source.index("local function extract_hand_choice_prompt")
        ]
        self.assertIn("CurrentDialogueRequest", fb)
        self.assertIn("BCS_DialogueTextWidget", fb)
        self.assertIn("WB_CommonDialogue_ForSearch_C", fb)
        self.assertIn("widget_chain_visible", fb)
        settings = source[
            source.index('elseif kind == "settings_menu" then'):source.index('elseif kind == "confirm_dialog" then')
        ]
        self.assertIn("widget_chain_visible(child)", settings)
        self.assertIn("IsItemEnabled", settings)
        self.assertIn("GetCurrentTab", settings)
        self.assertIn("extra.selected = true", settings)
        self.assertIn('{ destructive = true }', settings)
        self.assertIn('{ external_link = true }', settings)
        self.assertNotIn("lbl = row_name", settings)

    def test_semantic_settings_lua_contract(self):
        source = self.source
        safe_txt = source[
            source.index("local function safe_text"):source.index("local function safe_class_short")
        ]
        self.assertIn("^RemoteUnrealParam:", safe_txt)
        self.assertIn("^FText:", safe_txt)
        snap_fn = source[
            source.index("local function build_settings_snapshot"):source.index("local function is_one_time_reward_spot")
        ]
        for tok in ("GetOptionTexts", "GetSelectedIndex", "GetValueText", "IsItemEnabled", "HasPendingChanges", "GetCurrentTab"):
            self.assertIn(tok, snap_fn)
        self.assertLess(snap_fn.index("SETTING_STRING_OPTION_GETTERS"), snap_fn.index("GetOptionTexts"))
        self.assertIn("raw_count", snap_fn)
        exec_set = source[
            source.index('elseif action == "set_setting" then'):source.index('elseif action == "settings_save" then')
        ]
        self.assertIn("SetSelectedIndex", exec_set)
        self.assertIn("IsItemEnabled", exec_set)
        self.assertNotIn('"Commit"', exec_set)
        self.assertNotIn('"Decide"', exec_set)
        exec_save = source[
            source.index('elseif action == "settings_save" then'):source.index('elseif action == "settings_reset" then')
        ]
        self.assertIn('"Commit"', exec_save)
        self.assertIn('"Decide"', exec_save)
        exec_reset = source[
            source.index('elseif action == "settings_reset" then'):source.index('elseif action == "ui_back" then')
        ]
        self.assertIn("ResetTabToDefaults", exec_reset)

    def test_dialogue_next_prefers_native_input_over_finish_execute(self):
        source = self.source
        dn = source[
            source.index('elseif action == "dialogue_next" then'):source.index('elseif action == "wait" then')
        ]
        self.assertIn("inject_action_tap(ia_next)", dn)
        self.assertIn("FinishExecute(WaitNext)", dn)
        self.assertNotIn('safe_call(cur_cmd, "FinishExecute")', dn)
        self.assertLess(dn.index("inject_action_tap(ia_next)"), dn.index("FinishExecute"))

    def test_trick_list_guards_hidden_rank_popup_text(self):
        source = self.source
        ext_fn = source[
            source.index("local function extract_widget_text"):source.index("local function serialize_ui_buttons")
        ]
        tl = ext_fn[ext_fn.index('elseif kind == "trick_list" then'):ext_fn.index('elseif kind == "settings_menu" then')]
        for tok in ("IsRankDialogOpen", "RankPopupOnRight", "RightRankPanels", "RankPopupOnLeft", "LeftRankPanels", "widget_chain_visible"):
            self.assertIn(tok, tl)
        self.assertIn('return "酒诡图鉴（选择已解锁酒诡查看各等级详情）"', tl)
        collect_fn = source[
            source.index("local function collect_nav_buttons_from_widget"):source.index("local function find_open_game_menu_button")
        ]
        tl_btn = collect_fn[collect_fn.index('elseif kind == "trick_list" then'):collect_fn.index('elseif kind == "status_check" then')]
        self.assertIn("IsRankDialogOpen", tl_btn)
        self.assertIn("if not (ok_ro and rank_open == true) then", tl_btn)

    def test_minimal_dialogue_surfaces_confirm_dialog(self):
        source = self.source
        minimal = source[
            source.index("local top_w_m, top_kind_m, nav_btns_m = detect_top_ui()"):source.index("local settings_m =")
        ]
        self.assertIn('UI_MODES_SET[top_kind_m]', minimal)
        self.assertIn('top_kind_m == "hand_choice"', minimal)

    def test_ui_mode_tables_parity_and_visibility_chain(self):
        source = self.source
        pri_block = re.search(r"local priority = \{(.*?)\n    \}", source, re.S)
        self.assertIsNotNone(pri_block)
        pri_kinds = set(re.findall(r'^\s*\{\s*"[^"]+"\s*,\s*"([^"]+)"', pri_block.group(1), re.M))
        ui_block = re.search(r"local UI_MODES_SET = \{(.*?)\n\}", source, re.S)
        self.assertIsNotNone(ui_block)
        ui_set = set(re.findall(r"(\w+)\s*=\s*true", ui_block.group(1)))
        self.assertEqual(pri_kinds - ui_set - {"hand_choice"}, set())
        self.assertEqual(source.count("UI_MODES_SET["), 3)
        raw_vis_calls = [
            line.strip()
            for line in source.splitlines()
            if "widget_is_visible(" in line
            and "local function widget_is_visible" not in line
            and "if not widget_is_visible(w) then return false end" not in line
        ]
        self.assertEqual(raw_vis_calls, [])
        top_vis = source[
            source.index("local function is_top_viewport_widget_visible"):source.index("local function read_nav_label")
        ]
        self.assertIn("GetVisibility", top_vis)
        self.assertIn("GetRenderOpacity", source[source.index("local function extract_widget_text"):source.index("local function serialize_ui_buttons")])


if __name__ == "__main__":
    unittest.main()
