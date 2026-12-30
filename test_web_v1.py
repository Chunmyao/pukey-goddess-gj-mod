"""Offline regression tests for the dashboard, SDK spectator and local archives."""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import secrets
import sys
import threading
import unittest
from unittest.mock import patch

from gamejack import GameJackClient

from pukey_gj_server import make_server
from pukey_spectator_web import Dashboard, HTML_PAGE, Hub, dashboard_status, spectator_loop
from schema_checks import install_wire_checks, validate

install_wire_checks()


class PresentationTests(unittest.TestCase):
    def test_07_four_distinct_driver_states(self):
        for running, paused, error, label in (
            (False, False, "", "未接入"),
            (False, True, "", "未接入"),
            (True, False, "", "运行中"),
            (True, True, "", "已暂停"),
            (False, False, "stop", "异常"),
            (True, True, "unexpected", "异常"),
        ):
            with self.subTest(label=label, paused=paused):
                self.assertEqual(dashboard_status(
                    {"running": running, "paused": paused, "last_error": error}
                )["label"], label)
        self.assertIn("const label = st.label;", HTML_PAGE)
        self.assertIn("top.textContent = 'AI ' + label;", HTML_PAGE)

    def test_dashboard_telemetry_cannot_bypass_sdk_thought_policy(self):
        hub = Hub(mock=True)
        hub.emit({"type": "thought", "data": {"action": "pick_cup", "thought": "private",
                                              "intent": "do not expose"}})
        self.assertEqual(hub.thought_history[-1], {"type": "driver_action", "data": {"action": "pick_cup"}})
        self.assertEqual(validate(hub.replay(), "replay")["history"], list(hub.thought_history))

    def test_08_confirmed_downgrade_uses_joined_view(self):
        hub = Hub()
        joined = validate({"type": "joined", "v": "1.0", "role": "spectator", "view": "public"})
        hub.confirm_view(joined, requested="omniscient", denied=False)
        self.assertEqual(hub.spectator_view, "public")
        self.assertIn("已降级", hub.latest_status["text"])
        self.assertNotIn("上帝视角", hub.latest_status["text"])

    def test_09_replay_rewind_renders_zero_before_timer(self):
        # Inspect the actual DOM handler without adding a JS runtime dependency.
        body = HTML_PAGE.split("function toggleReplayPlay()", 1)[1].split("function stepReplay", 1)[0]
        self.assertRegex(body, r"if \(replayIdx >= replayFrames\.length - 1\) seekReplay\(0\);")
        self.assertLess(body.index("seekReplay(0)"), body.index("setInterval("))
        self.assertLess(body.index("setInterval("), body.index("seekReplay(replayIdx + 1)"))
        seek = HTML_PAGE.split("function seekReplay(idx)", 1)[1].split("function enterReplayMode", 1)[0]
        self.assertIn("const f = replayFrames[replayIdx];", seek)
        self.assertIn("renderFrame(f);", seek)


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token = secrets.token_urlsafe(24)
        self.server = make_server(mock=True, port=0, spectator_token=self.token)
        await self.server.start()
        self.uri = f"ws://127.0.0.1:{self.server.bound_port}"
        self.web = Dashboard(("127.0.0.1", 0), self.uri, game_server=self.server, mock=True)
        self.http = threading.Thread(target=self.web.serve_forever, args=(0.02,), daemon=True)
        self.http.start()
        self.watch = asyncio.create_task(spectator_loop(self.uri, self.web.hub, token=self.token))
        await self.wait_for(lambda: self.web.hub.latest_status.get("connected"))

    async def asyncTearDown(self):
        self.watch.cancel()
        await asyncio.gather(self.watch, return_exceptions=True)
        await asyncio.to_thread(self.web.driver.stop)
        await asyncio.to_thread(self.web.shutdown)
        self.web.server_close()
        self.http.join(timeout=2)
        await self.server.stop()

    async def wait_for(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(.01)
        await asyncio.wait_for(wait(), 4)

    async def request(self, path, payload=None, *, bearer=True, headers=None, expected=200):
        def call():
            h = dict(headers or {})
            if bearer:
                h["Authorization"] = "Bearer " + self.web.credential
            client = http.client.HTTPConnection("127.0.0.1", self.web.server_port, timeout=4)
            try:
                body = json.dumps(payload).encode() if payload is not None else None
                client.request("POST" if body is not None else "GET", path, body=body, headers=h)
                with client.getresponse() as response:
                    self.assertEqual(response.status, expected, path)
                    self.assertEqual(response.getheader("Cache-Control"), "private, no-store")
                    self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                    body = response.read().decode()
                    self.assertNotIn(self.token, body)
                    return body if path == "/" and expected == 200 else json.loads(body)
            finally:
                client.close()
        return await asyncio.to_thread(call)

    async def test_06_and_10_early_spectator_reset_waiting_and_rejoin(self):
        hub = self.web.hub
        html = await self.request("/", bearer=False)
        self.assertIn("模拟酒桌仅用于接入与流程演示，不代表实机完整胜负结算", html)
        self.assertIn("重置模拟酒桌", html)
        self.assertTrue((await self.request("/config"))["mock"])
        async with GameJackClient(self.uri) as player:
            joined = validate(await player.connect(), "joined")
            first = validate(await player.recv_frame(), "frame")
            await self.wait_for(lambda: hub.history)
            watch = validate(hub.history[-1]["frame"], "frame")
            self.assertEqual((watch["seq"], watch["phase"], watch["actions"]), (first["seq"], "playing", []))
            self.assertEqual(watch["state"]["player"]["alcohol"], 4)
            ack = validate(await player.act("pick_cup", {"cup": "mid"}), "ack")
            self.assertTrue(ack["ok"])
            await self.wait_for(lambda: hub.history[-1]["frame"]["seq"] == ack["seq"])
            await self.request("/directive", {"text": "test"})
            archive = validate(await self.request("/export-replay"), "replay")
            self.assertNotIn(joined["token"], json.dumps(archive))
            frames = [validate(f, "frame") for f in archive["history"] if f["type"] == "frame"]
            self.assertEqual([f["state"]["player"]["alcohol"] for f in frames], [4, 9])
            reset = await self.request("/mock/reset", {})
            self.assertEqual((reset["phase"], reset["seq"]), ("waiting", 0))
            await self.wait_for(lambda: hub.history and hub.history[-1]["frame"]["phase"] == "waiting")
            self.assertFalse(hub.one_shot_directives)
            replay = validate(await self.request("/replay-data"), "replay")
            self.assertEqual(len(replay["history"]), 1)
            self.assertEqual(validate(replay["history"][0], "frame")["seq"], 0)
        async with GameJackClient(self.uri) as again:
            validate(await again.connect(), "joined")
            frame = validate(await again.recv_frame(), "frame")
            self.assertEqual(frame["state"]["player"]["alcohol"], 4)
            await self.wait_for(lambda: hub.history[-1]["frame"]["phase"] == "playing")

    async def test_08_denial_falls_back_and_private_view_clears_on_switch(self):
        hub = self.web.hub
        await self.request("/view", {"view": "seat"})  # no seat allocated
        await self.wait_for(lambda: "spectator_view_denied" in hub.latest_status["text"])
        self.assertEqual(hub.spectator_view, "public")
        self.assertIn("公开观战", hub.latest_status["text"])
        async with GameJackClient(self.uri) as player:
            validate(await player.connect(), "joined")
            validate(await player.recv_frame(), "frame")
            for view in ("seat", "omniscient", "public"):
                await self.request("/view", {"view": view})
                await self.wait_for(lambda: hub.history and hub.history[-1]["frame"]["view"] == view)
                frame = validate(hub.history[-1]["frame"], "frame")
                self.assertEqual(hub.spectator_view, view)
                self.assertEqual("revealed" in frame["state"], view == "omniscient")
                self.assertEqual(frame["actions"], [])
            replay = validate(await self.request("/replay-data"), "replay")
            self.assertNotIn("revealed", json.dumps(replay))

    async def test_authenticated_stream_tracks_driver_and_first_rejection(self):
        loop = asyncio.get_running_loop()
        subscribed = asyncio.Event()

        def receive():
            conn = http.client.HTTPConnection("127.0.0.1", self.web.server_port, timeout=4)
            events = []
            try:
                conn.request("GET", "/events", headers={"Authorization": "Bearer " + self.web.credential})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    for _ in range(50):
                        line = response.readline()
                        if not line.startswith(b"data: "):
                            continue
                        event = json.loads(line[6:])
                        events.append(event)
                        if event["type"] == "hello":
                            self.assertTrue(event["mock"])
                            loop.call_soon_threadsafe(subscribed.set)
                        if event["type"] == "driver_status" and event["data"]["label"] == "异常":
                            return events
                self.fail("The dashboard did not report the strict-mode stop")
            finally:
                conn.close()

        await self.request("/server/options", {"error_recovery": "stop"})
        stream = asyncio.create_task(asyncio.to_thread(receive))
        await asyncio.wait_for(subscribed.wait(), 3)
        bad_move = ("gamejack_act", {"name": "pick_cup", "params": {"cup": "invalid"}}, "", 1, 1)
        with patch("builtin_ai_driver._call_openai_compat", return_value=bad_move) as model:
            await self.request("/ai/start", {"provider": "custom", "base_url": "http://127.0.0.1",
                                             "model": "offline"})
            events = await asyncio.wait_for(stream, 5)
            model.assert_called_once()
        labels = [event["data"]["label"] for event in events if event["type"] == "driver_status"]
        self.assertEqual(labels[0], "未接入")
        self.assertIn("运行中", labels)
        self.assertEqual(labels[-1], "异常")
        self.assertIn("invalid_params", events[-1]["data"]["last_error"])
        frames = [validate(event["frame"], "frame") for event in events if event["type"] == "state"]
        self.assertTrue(any(frame["phase"] == "playing" for frame in frames))

    async def test_dashboard_bearer_loopback_and_mock_no_install(self):
        html = await self.request("/", bearer=False)
        meta = re.search(r'<meta name="gj-web-token" content="([^"]+)"', html)
        self.assertEqual(meta[1], self.web.credential)
        await self.request("/", bearer=False, headers={"Host": "example.org"}, expected=403)
        await self.request("/", bearer=False, headers={"Origin": "https://example.org"}, expected=403)
        await self.request("/ai/status", bearer=False, expected=401)
        await self.request("/events", bearer=False, expected=401)
        await self.request("/mock/reset", {}, bearer=False, expected=401)
        await self.request("/mock/reset", {}, bearer=False, headers={"Authorization": "Bearer wrong"}, expected=403)
        await self.request("/replay-data?token=unused", expected=403)
        await self.request("/mod/install", {}, expected=403)
        await self.request("/server/options", {"error_recovery": "stop"})
        self.assertEqual((await self.request("/server/options"))["error_recovery"], "stop")
        self.assertEqual((await self.request("/ai/status"))["status"]["label"], "未接入")
        self.assertEqual((await self.request("/pause", {"paused": True}))["status"]["label"], "未接入")
        with patch.object(self.web.driver, "start", return_value={"running": True}) as start:
            data = await self.request("/ai/start", {"max_failures": 3, "ws_uri": "ws://localhost:1"})
            self.assertEqual(start.call_args.args[0]["ws_uri"], self.uri)
            self.assertEqual(start.call_args.args[0]["max_failures"], 3)
            self.assertEqual(data["status"]["label"], "运行中")


# Optional DOM smoke test. Run "python test_web_v1.py --smoke-js | node".
# unittest needs only the SDK and the Python standard library.
JS_SMOKE = r"""
const vm=require("node:vm"),assert=require("node:assert/strict")
const js=html.split("<script>")[1].split("</script>")[0].replace('connectDashboard();','');
const el=Object.fromEntries([...html.matchAll(/\bid="([a-zA-Z0-9]+)"/g)].map(m=>[m[1],{classList:{toggle(){},remove(){},add(){},contains(){return false}},value:"",style:{},children:[],replaceChildren(){},prepend(){}}]));
function byID(id){if (!(id in el)) throw new Error('no key '+id); return el[id];}
let tick;
const context={console,document:{getElementById:byID,querySelector(){return {content:"test"}},addEventListener(){},createElement(){return {};}},setInterval(cb){tick=cb;return 10},clearInterval(){}};
vm.createContext(context);
vm.runInContext(js,context)
const {onDashboardEvent,enterReplayMode,toggleReplayPlay,renderDriverStatus,selectAiTab}=context;
onDashboardEvent({type:"hello",mock:true,scenario:"duel"});
assert.equal(el.mockNotice.hidden,false);
const frame=(seq,v)=>({type:"frame",seq,role:"spectator",view:"public",state:{player:{alcohol:v,alcohol_max:15},bartender:{alcohol:6,alcohol_max:12},glasses:[{slot:"center",known:v===9,present:true,drink:v===9?{name:"Hellquila",alcohol:5}:null}]},actions:[]});
onDashboardEvent({type:"state",frame:frame(1,4)});
onDashboardEvent({type:"state",frame:frame(2,9)});
assert.equal(el.pAlc.textContent,"9 / 15");
assert.match(el.glassesGrid.innerHTML,/Hellquila/);
enterReplayMode([frame(1,4),frame(2,9)],[],false);
toggleReplayPlay();
assert.equal(el.pAlc.textContent,"4 / 15");
tick();
assert.equal(el.pAlc.textContent,"9 / 15");
console.log('PASS two-frame replay immediately renders 4/15, first tick renders 9/15');
onDashboardEvent({type:"state",frame:{type:"frame",seq:0,state:{},actions:[],phase:"waiting",view:"public"}});
assert.equal(el.pAlc.textContent,"-");
assert.equal(el.glassesGrid.innerHTML,"");
console.log("PASS reset clears visible table after active replay");
for (const label of ["未接入","已暂停","运行中","异常"]) {
renderDriverStatus({label,running:label==="运行中"||label==="已暂停",paused:label==="已暂停",last_error:label==="异常"?"err":""});
assert.equal(el.pauseBadge.textContent,'AI '+label)
}
console.log("PASS four AI status labels");
onDashboardEvent({type:"state",frame:{type:"frame",seq:1,role:"spectator",view:"omniscient",
  state:{mode:"search_mode",search:{spots:[{spot:"Gramophone",label:"调查",point_id:3}]},
    revealed:{search_spots:[{point_id:3,true_soul_id:"Soul_Greed_01"}]}},actions:[]}});
assert.match(el.searchSpots.innerHTML,/Soul_Greed_01/);
onDashboardEvent({type:"clear"});
assert.equal(el.searchSpots.innerHTML,"");
console.log("PASS privileged search data renders and clears on view change");
for(const id of ["codex","stdio","prompt","direct"]) selectAiTab(id)
console.log("PASS SDK MCP snippets / direct mode");
for(const match of js.matchAll(/getElementById\('([^']+)'\)/g))byID(match[1]);
console.log("PASS all dashboard DOM references");
"""


if __name__ == "__main__":
    if sys.argv[1:] == ["--smoke-js"]:
        print("const html = " + json.dumps(HTML_PAGE) + ";")
        print(JS_SMOKE)
    else:
        unittest.main()
