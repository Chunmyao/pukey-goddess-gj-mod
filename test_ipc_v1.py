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


if __name__ == "__main__":
    unittest.main()
