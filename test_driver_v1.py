"""Offline regression coverage for the v1 SDK client, runs and LLM feedback."""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from gamejack import GameAdapter, GameJackClient, create_server

import builtin_ai_driver as ai
from pukey_gj_server import make_server
from pukey_spectator_web import Hub
from schema_checks import install_wire_checks

install_wire_checks()


def action(name, **params):
    return "gamejack_act", {"name": name, "params": params}, "", 8, 3


class Menu(GameAdapter):
    """Menus may change asynchronously while a model request is pending."""

    def __init__(self):
        super().__init__()
        self.labels = ["返回", "设置"]
        self.clicked = []

    def get_state(self, seat):
        return {"ui": {"buttons": self.labels}}

    def get_actions(self, seat):
        return [] if self.clicked else [
            {"name": "click_nav", "params": {"button_index": {"type": "enum", "values": [0, 1]}}}
        ]

    def on_action(self, seat, name, params):
        self.clicked.append(self.labels[params["button_index"]])


class DriverV1(unittest.IsolatedAsyncioTestCase):
    async def setUpRoom(self, *, recovery="legal_list", scenario="duel", strict_isolation=False):
        self.server = (create_server(Menu, port=0) if scenario == "menu" else
                       make_server(mock=True, port=0, scenario=scenario, error_recovery=recovery))
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)
        self.hub = Hub()
        self.driver = ai.BuiltinAIDriver(self.hub, strict_isolation=strict_isolation)
        self.addAsyncCleanup(asyncio.to_thread, self.driver.stop)
        self.cfg = dict(base_url="http://127.0.0.1", provider="custom", model="test",
                        ws_uri=f"ws://127.0.0.1:{self.server.bound_port}", step_delay=0.05)
        self.calls = []

    async def wait_for(self, predicate, seconds=4):
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while not predicate():
            if loop.time() > end:
                self.fail(f"Condition not met, driver status: {self.driver.status()}")
            await asyncio.sleep(0.01)

    async def start(self, **overrides):
        return await asyncio.to_thread(self.driver.start, {**self.cfg, **overrides})

    def provider(self, responder):
        def request(_base, _key, model, _system, history, _show_thoughts):
            self.calls.append(history[-1]["content"])
            return responder(model)
        return patch.object(ai, "_call_openai_compat", request)

    async def test_commentary_follows_join_on_every_restart_for_both_providers(self):
        await self.setUpRoom()
        requests = []
        actions = []
        sdk_act = GameJackClient.act

        async def capture(client, *args, **kwargs):
            ack = await sdk_act(client, *args, **kwargs)
            actions.append((ack["ok"], kwargs))
            return ack

        def respond(_url, _headers, body, timeout):
            # A provider can return undeclared fields and unrelated free text.
            requests.append(json.loads(json.dumps(body)))
            frame = json.loads(body["messages"][-1]["content"])
            cup = frame["actions"][0]["params"]["cup"]["values"][0]
            args = {"name": "pick_cup", "params": {"cup": cup},
                    "intent": "test-intent", "thought": "test-thought"}
            if body["model"] == "intent-only":
                del args["thought"]
            if "system" in body:
                return {"content": [{"type": "text", "text": "private-text"},
                                    {"type": "tool_use", "name": "gamejack_act", "input": args}]}
            return {"choices": [{"message": {"content": "private-text", "tool_calls": [
                {"function": {"name": "gamejack_act", "arguments": json.dumps(args)}}
            ]}}]}

        with patch.object(ai, "_http_post_json", respond), patch.object(GameJackClient, "act", capture):
            for api_type, mode, persona, model in (
                ("openai", "off", "commentator", "test"),
                ("anthropic", "restricted", "cautious", "test"),
                ("anthropic", "off", "cautious", "test"),
                ("openai", "public", "commentator", "test"),
                ("openai", "public", "default", "intent-only"),
            ):
                with self.subTest(api_type=api_type, mode=mode, model=model):
                    if mode == "public" and self.server.expose_thoughts != mode:
                        # Recycle the three-cup room; the next join needs a new token.
                        await self.server.reset_room()
                    self.server.expose_thoughts = mode
                    await self.start(api_type=api_type, persona=persona, model=model, step_delay=3)
                    await self.wait_for(lambda: len(actions) > 0)
                    await asyncio.to_thread(self.driver.stop)
                    body = requests.pop()
                    ok, call = actions.pop()
                    self.assertTrue(ok)
                    if api_type == "openai":
                        prompt = body["messages"][0]["content"]
                        schema = body["tools"][0]["function"]["parameters"]
                    else:
                        prompt = body["system"]
                        schema = body["tools"][0]["input_schema"]
                    self.assertTrue({"name", "params"} <= schema["properties"].keys())
                    for field in ("thought", "intent"):
                        self.assertEqual(field in prompt, mode != "off")
                        self.assertEqual(field in schema["properties"], mode != "off")
                        if mode == "off" or (field == "thought" and model == "intent-only"):
                            self.assertNotIn(field, call)
                        else:
                            self.assertEqual(call[field], "test-" + field)
                    self.assertNotIn("private-text", json.dumps(call))
                    self.assertNotIn("test-thought", json.dumps(list(self.hub.thought_history)))

    async def test_strict_isolation_overrides_external_server_and_ignores_model_extras(self):
        await self.setUpRoom(strict_isolation=True)
        self.server.expose_thoughts = "public"
        requests = []

        def respond(_url, _headers, body, timeout):
            requests.append(json.loads(json.dumps(body)))
            args = {"name": "pick_cup", "params": {"cup": "left" if len(requests) == 1 else "mid"},
                    "thought": "private-thought", "intent": "private-intent"}
            return {"choices": [{"message": {"content": "private-text", "tool_calls": [
                {"function": {"name": "gamejack_act", "arguments": json.dumps(args)}}
            ]}}]}

        with patch.object(ai, "_http_post_json", respond):
            await self.start(system_prompt="自定义策略", strict_isolation=False, step_delay=.3)
            await self.wait_for(lambda: self.server.game.backend.player_alc == 10)
            await asyncio.to_thread(self.driver.stop)
        self.assertEqual(len(requests), 2)
        self.assertFalse(self.server._last_thoughts)
        self.assertFalse(self.server._last_intents)
        self.assertIn("自定义策略", requests[0]["messages"][0]["content"])
        self.assertNotIn("thought", json.dumps(requests))
        self.assertNotIn("intent", json.dumps(requests))
        self.assertNotIn("private-text", json.dumps(requests))

    async def menu_change(self, change):
        await self.setUpRoom(scenario="menu")
        gate = threading.Event()
        game = self.server.game
        sent = []
        sdk_act = GameJackClient.act

        async def capture(client, *args, **kwargs):
            sent.append(kwargs["seq"])
            return await sdk_act(client, *args, **kwargs)

        def answer(_model):
            if len(self.calls) == 1:
                gate.wait(timeout=3)
                return action("click_nav", button_index=0)
            return action("click_nav", button_index=1 if change == "buttons" else 0)

        with self.provider(answer), patch.object(GameJackClient, "act", capture):
            await self.start()
            try:
                await self.wait_for(lambda: len(self.calls) == 1)
                if change == "buttons":
                    game.labels = ["退出游戏", "返回"]
                elif change == "actions":
                    game.get_actions = lambda seat: [
                        {"name": "click_nav", "params": {"button_index": {"type": "enum", "values": [0]}}}
                    ]
                frame = game.build_frame("player_1", increment_seq=change == "seq")
                await self.server._deliver_batch(*self.server._build_push_batch({"player_1": frame}))
            finally:
                gate.set()
            await self.wait_for(lambda: game.clicked)
            self.assertEqual(game.clicked, ["返回"])
            self.assertEqual(sent, [frame["seq"]])
            self.assertEqual(len(self.calls), 2)
            if change == "buttons":
                self.assertNotIn("退出游戏", self.calls[0])
                self.assertIn("退出游戏", self.calls[1])

    async def test_wait_only_uses_push_without_spinning_or_calling_the_model(self):
        await self.setUpRoom()
        game = self.server.game
        game.backend.mode = "duel_waiting"
        with self.provider(lambda model: action("pick_cup", cup="mid")):
            await self.start(step_delay=2)
            await self.wait_for(lambda: game.phase == "playing")
            await asyncio.sleep(.25)
            self.assertEqual(self.calls, [])
            self.assertEqual(game._seqs["player_1"], 1)
            async with self.server._lock:
                game.backend.mode = "select_glass"
                batch = self.server._build_push_batch(game.refresh())
            await self.server._deliver_batch(*batch)
            await self.wait_for(lambda: game.backend.player_alc == 9)
            self.assertEqual(len(self.calls), 1)

    async def test_01_new_seq_during_decision_discards_old_action(self):
        await self.menu_change("seq")

    async def test_01_changed_buttons_even_at_same_seq(self):
        await self.menu_change("buttons")

    async def test_01_changed_actions_even_at_same_seq(self):
        await self.menu_change("actions")

    async def test_02_stop_on_first_failed_ack(self):
        await self.setUpRoom(recovery="stop")
        with self.provider(lambda model: action("pick_cup", cup="unknown")):
            await self.start()
            await self.wait_for(lambda: not self.driver.status()["running"])
            status = self.driver.status()
            self.assertEqual(status["error_recovery"], "stop")
            self.assertIn("invalid_params", status["last_error"])
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(status["failures"], 1)

    async def test_02_silent_bounded_and_resume(self):
        await self.setUpRoom(recovery="silent")
        with self.provider(lambda model: action("unknown") if len(self.calls) < 3 else action("pick_cup", cup="left")):
            await self.start(max_failures=2)
            await self.wait_for(lambda: self.driver.status()["pause_reason"])
            self.assertEqual(self.driver.status()["failures"], 2)
            self.assertTrue(self.driver.status()["paused"])
            self.assertNotIn("CURRENT LEGAL ACTIONS", self.calls[1])
            await asyncio.sleep(0.55)
            self.assertEqual(len(self.calls), 2)
            self.hub.set_paused(False)
            await self.wait_for(lambda: self.server.game.backend.player_alc == 5)
            self.assertFalse(self.driver.status()["pause_reason"])
            self.assertFalse(self.driver.status()["paused"])

    async def test_02_text_only_responses_also_have_a_limit(self):
        await self.setUpRoom()
        with self.provider(lambda model: ("", None, "text only", 2, 4)):
            await self.start(max_failures=2)
            await self.wait_for(lambda: self.driver.status()["paused"])
            self.assertEqual(len(self.calls), 2)
            self.assertIn("未返回有效动作", self.driver.status()["pause_reason"])

    async def test_04_slow_request_restart_reuses_seat_and_isolates_stats(self):
        await self.setUpRoom()
        gate = threading.Event()
        done = threading.Event()

        def model_response(model):
            if model == "old":
                gate.wait(timeout=6)
                done.set()
                return "gamejack_act", {"name": "pick_cup", "params": {"cup": "mid"}}, "", 999, 999
            return action("pick_cup", cup="left")

        with self.provider(model_response):
            old = await self.start(model="old")
            await self.wait_for(lambda: len(self.calls) == 1)
            previous_connection = self.server._connections["player_1"]
            try:
                new = await asyncio.wait_for(self.start(model="new", step_delay=2), 2)
                self.assertGreater(new["run_id"], old["run_id"])
                await self.wait_for(lambda: self.server.game.backend.player_alc == 5, seconds=2)
                self.assertFalse(done.is_set())
                self.assertIsNot(self.server._connections["player_1"], previous_connection)
                self.assertIsNotNone(previous_connection.close_code)
            finally:
                gate.set()
            await self.wait_for(done.is_set)
            await asyncio.sleep(0.1)
            status = self.driver.status()
            self.assertEqual(status["last_error"], "")
            self.assertEqual((status["turns"], status["in_tokens"], status["out_tokens"]), (1, 8, 3))
            self.assertEqual(self.server.game.backend.player_alc, 5)
            self.assertTrue(status["running"])

    async def test_04_late_error_after_room_recycle_does_not_replace_new_status(self):
        await self.setUpRoom()
        gate = threading.Event()
        done = threading.Event()

        def model_response(model):
            if model == "old":
                gate.wait(timeout=6)
                done.set()
                raise RuntimeError("old provider error")
            return action("pick_cup", cup="left")

        with self.provider(model_response):
            await self.start(model="old")
            try:
                await self.wait_for(lambda: len(self.calls) == 1)
                await asyncio.to_thread(self.driver.stop)
                # An external room reset has invalidated the remembered token.
                await self.server.reset_room()
                await self.start(model="new", step_delay=2)
                await self.wait_for(lambda: self.server.game.backend.player_alc == 5)
            finally:
                gate.set()
            await self.wait_for(done.is_set)
            await asyncio.sleep(0.1)
            self.assertEqual(self.driver.status()["last_error"], "")
            self.assertNotIn("old provider error", json.dumps(list(self.hub.thought_history)))

    async def test_05_one_shot_not_replayed_on_restart(self):
        await self.setUpRoom()
        self.hub.add_directive("只执行一次", persistent=False)
        self.hub.add_directive("保持稳健", persistent=True)
        with self.provider(lambda m: action("pick_cup", cup="left" if m == "first" else "mid")):
            await self.start(model="first", step_delay=3)
            await self.wait_for(lambda: self.server.game.backend.player_alc == 5)
            await asyncio.to_thread(self.driver.stop)
            self.hub.add_directive("第二条", persistent=False)
            await self.start(model="second", step_delay=3)
            await self.wait_for(lambda: self.server.game.backend.player_alc == 10)
            self.assertEqual(len(self.calls), 2)
            self.assertIn("[one-shot] 只执行一次", self.calls[0])
            self.assertNotIn("只执行一次", self.calls[1])
            self.assertIn("[one-shot] 第二条", self.calls[1])
            self.assertTrue(all("[persistent] 保持稳健" in text for text in self.calls))
            status = await asyncio.to_thread(self.driver.reset_session)
            self.assertFalse(status["running"])
            self.assertEqual(status["turns"], 0)
            self.assertEqual(self.hub.pop_directives_since(0)["persistent"], [])

    def test_legacy_11_alternating_history(self):
        hist = []
        for i in range(20):
            hist = ai._append_user_history(hist, f"u{i}")
            if i % 5 == 0:
                hist = ai._append_user_history(hist, f"u{i}_retry")
            hist.append({"role": "assistant", "content": f"a{i}"})
        hist = ai._append_user_history(hist, "u_final")
        self.assertLessEqual(len(hist), 16)
        self.assertTrue(hist)
        self.assertEqual([msg["role"] for msg in hist],
                         ["assistant" if i % 2 else "user" for i in range(len(hist))])

    async def test_legacy_11_anthropic_legal_list_and_no_key_in_telemetry(self):
        await self.setUpRoom(scenario="search")
        key = secrets.token_urlsafe()
        requests = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.headers["x-api-key"] == key, body["messages"]))
                choice = ({"name": "bogus_invalid_action"} if len(requests) == 1 else
                          {"name": "search_interact", "params": {"spot": "Gramophone"}})
                raw = json.dumps({
                    "content": [{"type": "tool_use", "name": "gamejack_act", "input": choice}],
                    "usage": {"input_tokens": 120, "output_tokens": 40},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        http = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        threading.Thread(target=http.serve_forever, args=(0.05,), daemon=True).start()
        try:
            await self.start(provider="anthropic", api_type="anthropic", api_key=key,
                             base_url=f"http://127.0.0.1:{http.server_port}", step_delay=0.2)
            await self.wait_for(lambda: any(
                event["data"].get("action") == "search_interact" and
                event["data"]["outcome"]["status"] == "ok"
                for event in list(self.hub.thought_history)
            ))
            self.assertEqual(self.server.game.backend.remaining_searches, 2)
            status = await asyncio.to_thread(self.driver.stop)
        finally:
            await asyncio.to_thread(http.shutdown)
            http.server_close()
        self.assertEqual(len(requests), 2)
        for key_ok, messages in requests:
            self.assertTrue(key_ok)
            self.assertEqual([m["role"] for m in messages],
                             ["assistant" if i % 2 else "user" for i in range(len(messages))])
        feedback = requests[1][1][-1]["content"]
        self.assertIn("PREVIOUS ACTION REJECTED", feedback)
        self.assertIn("CURRENT LEGAL ACTIONS:", feedback)
        self.assertIn("Gramophone", feedback)
        self.assertEqual((status["turns"], status["in_tokens"], status["out_tokens"]), (2, 240, 80))
        events = list(self.hub.thought_history)
        outcomes = {m["data"]["action"]: m["data"]["outcome"]["status"] for m in events}
        self.assertEqual(outcomes["bogus_invalid_action"], "fail")
        self.assertEqual(outcomes["search_interact"], "ok")
        self.assertNotIn(key, json.dumps([events, status]))


if __name__ == "__main__":
    unittest.main()
