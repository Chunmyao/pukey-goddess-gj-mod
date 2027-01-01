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

from pukey_ipc import FileIPCBackend


LUA = Path(__file__).parent / "ue4ss_mod" / "GameJackBridge" / "scripts" / "main.lua"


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
        # Windows readers may briefly have the file open.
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
        # The old failure: ack seen 100 ms before state.json is refreshed.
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

    def test_03_wire_ack_and_both_views_use_the_settled_table(self):
        from gamejack import GameJackClient

        from pukey_gj_server import MockStateBackend, make_server
        from schema_checks import install_wire_checks

        install_wire_checks()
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
            # Deliberately violate Lua's new write order to exercise the Python barrier.
            self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True,
                                             "state_seq": result["state_seq"]})
            time.sleep(0.1)
            self.publish(self.ipc.state_path, result)

        async def exercise():
            server = make_server(mock=False, port=0, ipc_dir=self.ipc.ipc_dir)
            await server.start()
            try:
                uri = f"ws://127.0.0.1:{server.bound_port}"
                async with GameJackClient(uri) as player, GameJackClient(uri) as observer:
                    await player.connect()
                    before = await player.recv_frame()
                    self.assertEqual(before["state"]["player"]["alcohol"], 4)
                    await observer.connect(role="spectator")
                    await observer.recv_frame()
                    producer = self.pool.submit(slow_lua)
                    ack = await player.act("pick_cup", {"cup": "mid"}, seq=before["seq"], timeout=7)
                    producer.result(timeout=2)
                    self.assertTrue(ack["ok"])
                    for client in (player, observer):
                        frame = await client.recv_frame()
                        self.assertEqual(frame["seq"], ack["seq"])
                        self.assertEqual(frame["state"]["player"]["alcohol"], 9)
                        self.assertEqual(frame["state"]["glasses"][1]["selected_by"], "player")
            finally:
                await server.stop()

        asyncio.run(exercise())

    async def _pending_wire_pick(self, player):
        frame = await player.recv_frame()
        payload = json.dumps({"type": "action", "id": "pick", "seq": frame["seq"],
                              "name": "pick_cup", "params": {"cup": "mid"}})
        await player._ws.send(payload)
        # Only this test coroutine can simulate Lua. A blocked network loop
        # would miss the command altogether when the IPC timeout cleans it up.
        deadline = time.monotonic() + 2
        while not self.ipc.cmd_path.exists():
            if time.monotonic() >= deadline:
                self.fail("The event loop did not resume while waiting for Lua")
            await asyncio.sleep(0.005)
        return payload, json.loads(self.ipc.cmd_path.read_bytes())

    def test_slow_lua_keeps_health_and_ping_live_and_preserves_action_order(self):
        from gamejack import GameJackClient
        from pukey_gj_server import MockStateBackend, make_server
        from schema_checks import install_wire_checks

        install_wire_checks()
        game = MockStateBackend()
        self.publish(self.ipc.state_path, game.read_state())

        async def exercise():
            server = make_server(mock=False, port=0, ipc_dir=self.ipc.ipc_dir)
            await server.start()
            try:
                uri = f"ws://127.0.0.1:{server.bound_port}"
                async with GameJackClient(uri) as player, GameJackClient(uri) as observer:
                    await player.connect()
                    await observer.connect(role="spectator")
                    await observer.recv_frame()
                    payload, cmd = await self._pending_wire_pick(player)
                    await player._ws.send(payload)  # same id while the first action is pending
                    config = asyncio.create_task(server.configure("silent", True))
                    pong = await observer._ws.ping()
                    await asyncio.wait_for(pong, 1.5)
                    status, _, body = await asyncio.wait_for(observer.http_get("/health"), 1.5)
                    self.assertEqual(status, 200)
                    self.assertTrue(json.loads(body)["ok"])
                    self.assertFalse(config.done(), "Room changes must wait for Lua")
                    self.assertEqual(json.loads(self.ipc.cmd_path.read_bytes()), cmd)

                    self.assertTrue(game.send_command("pick_cup", {"cup": "mid"})[0])
                    self.publish(self.ipc.state_path, game.read_state())
                    self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True,
                                                     "state_seq": game.seq})
                    ack, frame, duplicate = [await player.recv() for _ in range(3)]
                    self.assertEqual(ack, {"type": "ack", "id": "pick", "ok": True, "seq": frame["seq"]})
                    self.assertEqual(duplicate, dict(ack, duplicate=True))
                    self.assertEqual((await config)["error_recovery"], "silent")
                    status, _, body = await player.http_get("/query/state")
                    self.assertEqual(status, 200)
                    for snapshot in (frame, await observer.recv_frame(), json.loads(body)):
                        self.assertEqual(snapshot["seq"], ack["seq"])
                        self.assertEqual(snapshot["state"]["player"]["alcohol"], 9)
                    self.assertFalse(self.ipc.cmd_path.exists())
            finally:
                await server.stop()

        asyncio.run(exercise())

    def test_lua_push_during_ack_cannot_overtake_settlement(self):
        from gamejack import GameJackClient
        from pukey_gj_server import MockStateBackend, make_server
        from schema_checks import install_wire_checks

        install_wire_checks()
        game = MockStateBackend()
        self.publish(self.ipc.state_path, game.read_state())

        async def exercise():
            server = make_server(port=0, ipc_dir=self.ipc.ipc_dir)
            send = server._send_json

            async def delay_ack(ws, message):
                if message["type"] == "ack" and message["ok"]:
                    # A second engine update arrives after the SDK takes its
                    # snapshot, before the action's ack makes it over the wire.
                    newer = game.read_state()
                    newer["state_seq"] += 1
                    newer["player"]["alcohol"] += 1
                    self.publish(self.ipc.state_path, newer)
                    await asyncio.sleep(0.32)  # two IPC watcher intervals
                return await send(ws, message)

            server._send_json = delay_ack
            await server.start()
            try:
                uri = f"ws://127.0.0.1:{server.bound_port}"
                async with GameJackClient(uri) as player, GameJackClient(uri) as observer:
                    await player.connect()
                    await observer.connect(role="spectator")
                    await observer.recv_frame()
                    _, cmd = await self._pending_wire_pick(player)
                    self.assertTrue(game.send_command("pick_cup", {"cup": "mid"})[0])
                    self.publish(self.ipc.state_path, game.read_state())
                    self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": True,
                                                     "state_seq": game.seq})
                    ack = await player.recv()
                    self.assertEqual(ack["type"], "ack")
                    for client in (player, observer):
                        frames = [await client.recv_frame() for _ in range(2)]
                        self.assertEqual([f["seq"] for f in frames], [ack["seq"], ack["seq"] + 1])
                        self.assertEqual([f["state"]["player"]["alcohol"] for f in frames], [9, 10])
            finally:
                await server.stop()

        asyncio.run(exercise())

    def test_live_shutdown_drains_pending_command_and_bind_failure_releases_worker(self):
        from gamejack import GameJackClient
        from pukey_gj_server import MockStateBackend, make_server
        from schema_checks import install_wire_checks

        install_wire_checks()
        self.publish(self.ipc.state_path, MockStateBackend().read_state())

        async def exercise():
            server = make_server(port=0, ipc_dir=self.ipc.ipc_dir, spectator_token="observer")
            await server.start()
            worker = server._room_thread
            flag = self.ipc.ipc_dir / "enable_omniscient"
            try:
                collision = make_server(port=server.bound_port, ipc_dir=self.ipc.ipc_dir)
                try:
                    with self.assertRaises(OSError):
                        await collision.start()
                    self.assertIsNone(collision._room_thread)
                    self.assertTrue(flag.exists())
                finally:
                    await collision.stop()
                async with GameJackClient(f"ws://127.0.0.1:{server.bound_port}") as player:
                    await player.connect()
                    _, cmd = await self._pending_wire_pick(player)
                    stopping = asyncio.create_task(server.stop())
                    await asyncio.wait_for(player._ws.wait_closed(), 1.5)
                    self.assertFalse(stopping.done(), "Must drain the Lua transaction before stopping")
                    self.publish(self.ipc.ack_path, {"cmd_id": cmd["cmd_id"], "ok": False,
                                                     "error": "illegal_action"})
                    await asyncio.wait_for(stopping, 2)
            finally:
                await server.stop()
            self.assertFalse(worker.is_alive())
            self.assertFalse(flag.exists())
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
        # Regression: CPython opens without FILE_SHARE_DELETE, so a polling
        # reader made the Lua rename-aside fail with Permission denied and
        # snapshots went stale (85 failures in one live session).
        import threading

        stop = threading.Event()
        errors = []

        def poll():
            while not stop.is_set():
                try:
                    self.ipc.read_state()
                except Exception as exc:  # pragma: no cover - failure path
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
        # Primary vanishes mid-swap; only the older .previous remains.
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
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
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
        self.assertLess(publish.index("write_atomic_json(STATE_TMP, STATE_PATH, snap)"),
                        publish.index("bridge.state_seq = snap.state_seq"))
        self.assertIn("if not ok then return nil, err end", publish)
        ack = source[source.index("local function write_ack"):source.index("local function same_menu")]
        self.assertIn("state_seq = state_seq", ack)
        execute = source[source.index("local function execute_command"):source.index("local function install_hook")]
        self.assertEqual(execute.count("write_ack(cmd_id, true"), 1)
        self.assertLess(execute.index("local state_seq, err = publish_snapshot()"),
                        execute.index('write_ack(cmd_id, true, nil, "", state_seq)'))
        self.assertIn("not same_menu(cmd.expected_ui, current.ui)", execute)

    def test_11_lua_explicit_false_preserved(self):
        self.assertRegex(self.source, re.compile(
            r'if ok_can and type\(can_res\) == "boolean" then\s+'
            r'can_interact = can_res\s+else\s+can_interact = not interacted\s+end'
        ))
        self.assertNotIn("and can_res or (not interacted)", self.source)

    def test_search_interact_focus_and_hand_choice_prompt(self):
        source = self.source
        si = source[source.index('elseif action == "search_interact" then'):source.index('elseif action == "start_new_game" then')]
        self.assertIn('safe_call(target, "Interacted")', si)
        self.assertNotIn('safe_call(target, "EndFocus")', si)
        self.assertIn('safe_call(other, "EndFocus")', si)
        self.assertIn('IsActorHiddenInGame', si)
        self.assertIn('bCanInteractWhenLose', si)
        prompt_fn = source[source.index("local function extract_hand_choice_prompt"):source.index("local function detect_top_ui")]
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
        snap = source[source.index("-- 3D Exploration (SearchMode)"):source.index("-- Scan active ChobiScript")]
        self.assertIn('pid ~= 15 and label ~= "返回吧台"', snap)
        self.assertRegex(snap, re.compile(r"if interacted then\s+can_interact = false"))
        si = source[source.index('elseif action == "search_interact" then'):source.index('elseif action == "start_new_game" then')]
        self.assertIn('pid ~= 15 and lbl ~= "返回吧台"', si)
        self.assertIn('if safe_get(target, "bIsInteracted") == true then', si)
        self.assertIn('"spot already interacted for point_id="', si)


if __name__ == "__main__":
    unittest.main()
