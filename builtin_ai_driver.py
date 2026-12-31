"""Built-in multi-provider AI player driver for PUKEY GODDESS SHOT TRICK (GameJack v1.0).

Connects directly to `pukey_gj_server.py` (default ws://127.0.0.1:8767) via GameJackClient,
calls an OpenAI-compatible or Anthropic Messages API using Python stdlib (`urllib.request`),
respects the Spectator Hub's pause gate and human directives, and streams action and
usage telemetry. Only GameJack distributes optional commentary to spectators.

API keys are held strictly in process memory for the active run and are never logged,
written to disk, or returned by `status()`.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from gamejack import GameJackClient

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "api_type": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "needs_key": True,
    },
    "openai": {
        "label": "OpenAI",
        "api_type": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4.1-mini",
        "models": ["gpt-4.1-mini", "gpt-4.1", "gpt-4o", "o4-mini"],
        "needs_key": True,
    },
    "gemini": {
        "label": "Google Gemini",
        "api_type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "needs_key": True,
    },
    "anthropic": {
        "label": "Anthropic Claude",
        "api_type": "anthropic",
        "base_url": "https://api.anthropic.com/v1/messages",
        "model": "claude-sonnet-4-20250514",
        "models": ["claude-sonnet-4-20250514", "claude-3-5-haiku-latest"],
        "needs_key": True,
    },
    "openrouter": {
        "label": "OpenRouter",
        "api_type": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "deepseek/deepseek-chat-v3-0324",
        "models": [
            "deepseek/deepseek-chat-v3-0324",
            "openai/gpt-4.1-mini",
            "anthropic/claude-sonnet-4",
        ],
        "needs_key": True,
    },
    "lmstudio": {
        "label": "LM Studio (本地免 Key)",
        "api_type": "openai",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "models": ["local-model"],
        "needs_key": False,
    },
    "custom": {
        "label": "自定义 OpenAI 兼容",
        "api_type": "openai",
        "base_url": "",
        "model": "",
        "models": [],
        "needs_key": True,
    },
}

DEFAULT_SYSTEM_PROMPT = (
    "你正在游玩《酒鬼女神的酒诡》(PUKEY GODDESS SHOT TRICK，GameJack v1.0 纯语义接口)。\n"
    "规则与决策要点：\n"
    "1. 你只能依据当前帧的 self.private.hand、self.public、state、events 和 actions 做决策。\n"
    "2. 酒桌决斗：每轮发 3 杯酒，先在 board_reroll 决定接受(board_accept)或花金币重随(board_reroll)；"
    "洗牌后暗杯对你隐藏，你可以在 trick_phase 使用可用酒诡卡(use_trick)或跳过(skip_trick)，"
    "若进入 trick_target 则选择目标酒杯(pick_cup)或取消(cancel_trick)；最后使用 pick_cup 选 1 杯饮用（参数 cup 为 left、mid 或 right）。\n"
    "3. 达到或超过酒精度上限(alcohol_max)即 Bust 判负，注意把高酒精度留给对手或用技能规避。\n"
    "4. 菜单与对话框(click_nav / dialogue_next)：严禁点击带 destructive=true 的危险按钮（如「删除存档」）。\n"
    "5. 若收到人类旁观指令，请优先遵照执行。\n"
    "6. 始终调用 gamejack_act 执行动作。"
)

PERSONA_PRESETS: dict[str, dict[str, str]] = {
    "default": {
        "label": "标准策略（默认）",
        "prompt": DEFAULT_SYSTEM_PROMPT,
    },
    "cautious": {
        "label": "稳健算概率",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：优先控酒精度与保命，能用查验/花招牌确认信息时绝不盲赌。",
    },
    "aggressive": {
        "label": "激进豪赌",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：打法激进果断，敢在高收益局面下拼高酒精度和连招压制恶魔，追求快速击败对手。",
    },
    "commentator": {
        "label": "戏精解说",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：操作保持理性。",
    },
}

_COMMENTARY_HINTS = {
    "cautious": "请简明列出各杯风险。",
    "commentator": "用生动幽默的实况解说口吻向观众播报。",
}


def _action_tool(show_thoughts: bool, *, anthropic: bool = False) -> dict[str, Any]:
    # Build a fresh schema so simultaneous or restarted drivers cannot share policy.
    properties = {
        "name": {"type": "string", "description": "动作名，必须来自当前帧 actions"},
        "params": {"type": "object", "description": "动作参数对象（无参数传 {}），严格符合 actions 中的参数定义"},
    }
    if show_thoughts:
        properties.update(
            intent={"type": "string", "description": "当前阶段目标（简短中文）"},
            thought={"type": "string", "description": "本步判断依据（简短中文）"},
        )
    schema = {"type": "object", "properties": properties, "required": ["name"], "additionalProperties": False}
    tool = {"name": "gamejack_act", "description": "执行单个游戏语义动作（必须来自当前帧 actions）。"}
    if anthropic:
        return {**tool, "input_schema": schema}
    return {"type": "function", "function": {**tool, "parameters": schema}}


def _compact_frame_for_llm(
    frame: dict[str, Any],
    recent_events: list[dict[str, Any]],
    directives: list[str],
) -> str:
    state = dict(frame.get("state") or {})
    if state.get("mode") != "search_mode":
        srch = state.get("search")
        if isinstance(srch, dict) and not srch.get("active"):
            state.pop("search", None)
    else:
        srch = state.get("search")
        if isinstance(srch, dict) and isinstance(srch.get("spots"), list):
            state["search"] = {
                **srch,
                "spots": [
                    {
                        "spot": s.get("spot"),
                        "area": s.get("area"),
                        "label": s.get("label"),
                        "can_interact": s.get("can_interact"),
                        **({"interacted": True} if s.get("interacted") else {}),
                    }
                    for s in srch["spots"]
                    if isinstance(s, dict)
                ],
            }

    dlg = state.get("dialogue")
    if isinstance(dlg, dict) and not dlg.get("visible") and not dlg.get("text"):
        state.pop("dialogue", None)

    payload = {
        "seq": frame["seq"],
        "self": frame.get("self") or {},
        "state": state,
        "actions": frame["actions"],
    }
    if recent_events:
        payload["events"] = [
            str(e.get("text") or "").strip()
            for e in recent_events[-10:]
            if isinstance(e, dict) and e.get("text")
        ]
    txt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if directives:
        txt += "\n\nHUMAN DIRECTIVES (follow with priority):\n" + "\n".join(directives)
    return txt


def _http_post_json(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float = 60.0,
) -> dict[str, Any]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    try:
        if urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        else:
            opener = urllib.request.urlopen
        with opener(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        # Provider errors can echo credentials. Never forward their bodies to the UI.
        exc.close()
        raise RuntimeError(f"模型服务 HTTP {exc.code}") from exc


def _call_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    history: list[dict[str, Any]],
    show_thoughts: bool = False,
) -> tuple[str, dict[str, Any] | None, str, int, int]:
    ep = base_url.rstrip("/")
    if not ep.endswith("/chat/completions"):
        ep = ep + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    messages = [{"role": "system", "content": system_prompt}, *history]
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "tools": [_action_tool(show_thoughts)],
        "tool_choice": "auto",
    }
    data = _http_post_json(ep, headers, body, timeout=60.0)
    usage = data.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or 0)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("模型未返回候选结果")
    msg = choices[0].get("message") or {}
    content = str(msg.get("content") or "").strip()
    tool_calls = msg.get("tool_calls") or []
    if tool_calls:
        tc = tool_calls[0]
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "")
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except Exception as exc:
            raise RuntimeError(f"Invalid tool JSON args: {exc}") from exc
        return name, args, content, in_tok, out_tok
    return "", None, content, in_tok, out_tok


def _call_anthropic(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    history: list[dict[str, Any]],
    show_thoughts: bool = False,
) -> tuple[str, dict[str, Any] | None, str, int, int]:
    ep = base_url.rstrip("/")
    if not ep.endswith("/messages"):
        ep = ep + "/messages"
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if api_key:
        headers["x-api-key"] = api_key
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": 1024,
        "system": system_prompt,
        "messages": history,
        "tools": [_action_tool(show_thoughts, anthropic=True)],
    }
    data = _http_post_json(ep, headers, body, timeout=60.0)
    usage = data.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    text_parts: list[str] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            name = str(block.get("name") or "")
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            return name, args, "\n".join(text_parts).strip(), in_tok, out_tok
    return "", None, "\n".join(text_parts).strip(), in_tok, out_tok


def _append_user_history(history: list[dict[str, Any]], content: str, max_len: int = 16) -> list[dict[str, Any]]:
    if history and history[-1].get("role") == "user":
        history[-1] = {"role": "user", "content": content}
    else:
        history.append({"role": "user", "content": content})
    if len(history) > max_len:
        history = history[-max_len:]
    while history and history[0].get("role") != "user":
        history.pop(0)
    return history


@dataclass
class _Run:
    run_id: int
    stop: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)
    loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Task | None = None

    def cancel(self) -> None:
        # Runs in the WS event loop. Don't interrupt join (the token must be
        # retained) or close. An in-flight model call can be abandoned safely.
        if self.task is not None:
            self.task.cancel()


class BuiltinAIDriver:
    """One active GameJack client per dashboard, with a persistent seat and cursor."""

    def __init__(self, hub: Any, *, strict_isolation: bool = False) -> None:
        self._hub = hub
        self._strict_isolation = strict_isolation
        self._lock = threading.Lock()
        self._control = threading.Lock()
        self._run: _Run | None = None
        self._seat_uri = ""
        self._seat_token: str | None = None
        self._directive_cursor = 0
        self._status = self._idle_status(0)

    @staticmethod
    def _idle_status(run_id: int) -> dict[str, Any]:
        return {
            "run_id": run_id, "running": False, "provider": "", "model": "", "ws_uri": "",
            "turns": 0, "in_tokens": 0, "out_tokens": 0, "last_seq": None,
            "last_error": "", "pause_reason": "", "failures": 0, "max_failures": 5,
            "error_recovery": "",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            result = self._status.copy()
        result["paused"] = bool(result["running"] and self._hub.ai_paused)
        return result

    def _update(self, run: _Run, **fields: Any) -> None:
        with self._lock:
            if self._status["run_id"] != run.run_id:
                return
            self._status.update(fields)
        self._hub.emit({"type": "driver_status", "data": self.status()})

    def _report(self, run: _Run, **fields: Any) -> None:
        if self._run is run and not run.stop.is_set():
            fields["ts"] = time.strftime("%H:%M:%S")
            self._hub.emit({"type": "thought", "data": fields})

    def start(self, config: dict[str, Any]) -> dict[str, Any]:
        provider = str(config.get("provider") or "deepseek").strip()
        api_type = str(config.get("api_type") or "openai").strip().lower()
        base_url = str(config.get("base_url") or "").strip()
        model = str(config.get("model") or "").strip()
        api_key = str(config.get("api_key") or "").strip()
        ws_uri = str(config.get("ws_uri") or f"ws://127.0.0.1:{os.getenv('GJ_PORT') or 8767}").strip()
        persona = str(config.get("persona") or "default").strip()
        default_p = (PERSONA_PRESETS.get(persona) or {}).get("prompt") or DEFAULT_SYSTEM_PROMPT
        custom_prompt = str(config.get("system_prompt") or "").strip()
        try:
            step_delay = max(0.05, min(10.0, float(config.get("step_delay", 0.15))))
        except (TypeError, ValueError, OverflowError):
            step_delay = 0.15
        try:
            history_turns = max(2, min(32, int(config.get("history_turns", 8))))
        except (TypeError, ValueError, OverflowError):
            history_turns = 8

        if api_type not in ("openai", "anthropic"):
            raise ValueError("api_type 必须是 openai 或 anthropic")
        if not base_url:
            raise ValueError("请填写 Base URL")
        if not model:
            raise ValueError("请填写模型名称 (Model)")
        preset = PROVIDER_PRESETS.get(provider)
        needs_key = preset.get("needs_key", True) if preset else True
        if needs_key and not api_key and urlsplit(base_url).hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("请填写 API Key")

        max_failures = config.get("max_failures", 5)
        if type(max_failures) is not int or not 1 <= max_failures <= 100:
            raise ValueError("连续失败上限必须是 1 至 100 的整数")

        cfg = {
            "provider": provider, "api_type": api_type, "base_url": base_url,
            "model": model, "api_key": api_key, "ws_uri": ws_uri,
            "system_prompt": custom_prompt or default_p, "step_delay": step_delay,
            "commentary_hint": "" if custom_prompt else _COMMENTARY_HINTS.get(persona, ""),
            "history_turns": history_turns, "max_failures": max_failures,
        }
        with self._control:
            self._stop_locked()
            self._hub.set_paused(False)
            with self._lock:
                run = self._run = _Run(self._status["run_id"] + 1)
                self._status.update(
                    run_id=run.run_id, running=True, provider=provider, model=model,
                    turns=0, in_tokens=0, out_tokens=0, last_error="", last_seq=None,
                    ws_uri=ws_uri, pause_reason="", failures=0, max_failures=max_failures,
                    error_recovery="",
                )
            thread = threading.Thread(target=asyncio.run, args=(self._session(run, cfg),), daemon=True)
            thread.start()
            return self.status()

    def _stop_locked(self) -> None:
        run = self._run
        if run is None or run.released.is_set():
            return
        run.stop.set()
        if run.loop is not None:
            run.loop.call_soon_threadsafe(run.cancel)
        # asyncio.run may wait for a blocking HTTP worker after WS closure.
        # The socket, not that worker, is the resource needed by the next run.
        if not run.released.wait(timeout=12):
            raise RuntimeError("内置 AI 尚未释放游戏连接，暂不能重启")

    def stop(self) -> dict[str, Any]:
        with self._control:
            self._stop_locked()
            return self.status()

    def reset_session(self) -> dict[str, Any]:
        """Forget a recycled room. Ordinary stop/start retains its seat and cursor."""
        with self._control:
            self._stop_locked()
            self._seat_token = None
            self._seat_uri = ""
            self._directive_cursor = 0
            self._hub.clear_directives()
            self._hub.set_paused(False)
            with self._lock:
                self._run = None
                self._status = self._idle_status(self._status["run_id"])
            status = self.status()
            self._hub.emit({"type": "driver_status", "data": status})
            return status

    async def _session(self, run: _Run, cfg: dict[str, Any]) -> None:
        run.loop = asyncio.get_running_loop()
        agent = f"{cfg['provider']}:{cfg['model']}"
        error = ""
        try:
            if run.stop.is_set():
                return
            uri = cfg["ws_uri"]
            async with GameJackClient(uri) as client:
                # SDK keeps an occupied seat after a playing client disconnects.
                # A room reset invalidates the token, so retry a fresh join once.
                token = self._seat_token if self._seat_uri == uri else None
                joined = await client.connect(name=agent[:64], token=token)
                if token and joined.get("code") == "seat_invalid" and not run.stop.is_set():
                    self._seat_token = None
                    joined = await client.connect(name=agent[:64])
                if joined.get("type") != "joined":
                    raise RuntimeError(f"加入游戏失败 ({joined.get('code')})")
                self._seat_token, self._seat_uri = client.token, uri
                if run.stop.is_set():
                    return
                capabilities = joined.get("capabilities") or {}
                recovery = capabilities.get("error_recovery", "legal_list")
                # Read this from each successful join, including resumed seats. An
                # external server cannot override the dashboard's isolation mode.
                cfg["show_thoughts"] = not self._strict_isolation and capabilities.get("thoughts") is True
                self._update(run, error_recovery=recovery)
                self._report(run, agent=agent, action="builtin_joined",
                             outcome={"status": "ok", "summary": f"{client.seat} · {recovery}"})
                run.task = asyncio.current_task()
                try:
                    await self._play(run, cfg, client, agent, recovery)
                finally:
                    run.task = None
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not run.stop.is_set():
                error = str(exc) or type(exc).__name__
                if cfg["api_key"]:
                    error = error.replace(cfg["api_key"], "***")
                self._report(run, agent=agent, action="driver_error",
                             outcome={"status": "fail", "summary": error})
        finally:
            try:
                self._update(run, running=False, last_error=error, pause_reason="")
            finally:
                run.released.set()

    def _read_directives(self) -> list[str]:
        info = self._hub.pop_directives_since(self._directive_cursor)
        # Single-use means handed to the model once, even across driver restarts.
        self._directive_cursor = int(info["latest_id"])
        return [
            f"[{key.replace('_', '-')}] {entry['text']}"
            for key in ("one_shot", "persistent") for entry in info.get(key, [])
            if entry.get("text")
        ]

    async def _decide(
        self, client: GameJackClient, cfg: dict[str, Any], prompt: str, history: list[dict[str, Any]]
    ) -> tuple[str, dict[str, Any] | None, str, int, int]:
        call = _call_anthropic if cfg["api_type"] == "anthropic" else _call_openai_compat
        job = asyncio.create_task(asyncio.to_thread(
            call, cfg["base_url"], cfg["api_key"], cfg["model"], prompt, history, cfg["show_thoughts"],
        ))
        try:
            # Exactly one SDK reader. Receive unsolicited UI changes while the
            # provider is busy, then relinquish the reader before client.act().
            while not job.done():
                try:
                    await client.recv_frame(timeout=0.08)
                except asyncio.TimeoutError:
                    continue
                if client.last_frame.get("phase") == "waiting" and client.last_seq == 0:
                    raise RuntimeError("房间已重置，请重新接入内置 AI")
            await client.drain_frames()
            return job.result()
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def _play(
        self, run: _Run, cfg: dict[str, Any], client: GameJackClient, agent: str, recovery: str,
    ) -> None:
        prompt = cfg["system_prompt"] + ("\n\n游戏规则：" + client.rules if client.rules else "")
        if cfg["show_thoughts"]:
            prompt += ("\n请在 gamejack_act 中填写可向观众展示的简短中文 intent（当前目标）和 thought（判断依据）。"
                       "避免披露私密信息。" + cfg["commentary_hint"])
        else:
            prompt += "\n只提交 gamejack_act 的 name 和 params，无需解释或额外文字。"
        history: list[dict[str, Any]] = []
        turns = in_tokens = out_tokens = failures = 0
        feedback = ""
        while not run.stop.is_set():
            if self._hub.ai_paused:
                await asyncio.sleep(0.1)
                continue
            if failures >= cfg["max_failures"]:
                failures = 0
                self._update(run, failures=0, pause_reason="")

            await client.drain_frames()
            frame = client.last_frame
            if frame and frame.get("phase") == "waiting" and frame["seq"] == 0:
                self._seat_token = None
                return
            if frame and frame.get("phase") == "finished" and not frame["actions"]:
                return
            if not frame or not frame["actions"]:
                # This includes multiplayer waiting and non-active seats.
                try:
                    await client.recv_frame(timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                continue
            before_seq = frame["seq"]
            before_mode = frame["state"].get("mode")
            commentary: dict[str, str] = {}
            name = "wait"
            params: dict[str, Any] = {}
            failure = ""
            discarded = False
            latency = 0
            if [a["name"] for a in frame["actions"]] == ["wait"]:
                # Animation and opponent turns are push-driven. Request a fresh
                # snapshot only if the game has not sent a change in four seconds.
                try:
                    await client.recv_frame(timeout=4.0)
                    continue
                except asyncio.TimeoutError:
                    pass
            else:
                text = _compact_frame_for_llm(frame, frame.get("events", []), self._read_directives())
                history = _append_user_history(history, text + feedback, cfg["history_turns"] * 2)
                feedback = ""
                start = time.monotonic()
                tool, args, _, inputs, outputs = await self._decide(client, cfg, prompt, history)
                if run.stop.is_set() or self._run is not run:
                    return
                latency = int((time.monotonic() - start) * 1000)
                turns += 1
                in_tokens += inputs
                out_tokens += outputs
                self._update(run, turns=turns, in_tokens=in_tokens, out_tokens=out_tokens, last_seq=before_seq)
                if self._hub.ai_paused:
                    continue
                latest_frame = client.last_frame
                if (latest_frame["seq"] != before_seq or latest_frame["actions"] != frame["actions"]
                        or latest_frame["state"] != frame["state"]):
                    # This result belongs to an old menu, even if button indexes still match.
                    discarded = True
                    name, failure = "stale_frame", "画面已变化，已丢弃过期决定并重新读取画面"
                elif tool != "gamejack_act" or not isinstance(args, dict) or not (args.get("name") or args.get("action")):
                    name, failure = "text_only", "模型未返回有效动作"
                else:
                    name = str(args.get("name") or args.get("action")).strip()
                    params = args.get("params", {})
                    decision = {"name": name, "params": params}
                    if cfg["show_thoughts"]:
                        # Never turn free-form provider text into public commentary.
                        for field in ("intent", "thought"):
                            value = args.get(field)
                            if isinstance(value, str) and value.strip():
                                commentary[field] = value.strip()
                        if "intent" in commentary:
                            decision["intent"] = commentary["intent"]
                    history.append({"role": "assistant", "content": json.dumps(decision, ensure_ascii=False)[:500]})

            if run.stop.is_set() or self._hub.ai_paused:
                continue
            if not failure:
                ack = await client.act(name, params, seq=before_seq, timeout=12, **commentary)
                if ack["ok"]:
                    # The SDK may have consumed a push before the ack. Never
                    # decide on the previous snapshot after an accepted action.
                    target = ack.get("seq", before_seq + 1)
                    while client.last_seq < target:
                        await client.recv_frame(timeout=5)
                else:
                    failure = f"{ack['code']} {ack.get('message', '')}".strip()
                    feedback = f"\n\nPREVIOUS ACTION REJECTED: {name} {failure}"
                    if recovery == "legal_list" and "actions" in ack:
                        feedback += "\nCURRENT LEGAL ACTIONS: " + json.dumps(ack["actions"], ensure_ascii=False)
                    if ack["code"] == "stale_frame" and recovery != "stop":
                        await client.sync()

            after_mode = client.last_frame["state"].get("mode")
            summary = f"模式 {before_mode} → {after_mode}" if after_mode != before_mode else f"已执行 {name}"
            self._report(
                run, agent=agent, before_seq=before_seq, seq=client.last_seq, latency_ms=latency,
                action=name, params=params,
                outcome={"status": "fail" if failure else "ok", "summary": failure or summary},
            )
            if failure:
                failures += 1
                self._update(run, failures=failures)
                if recovery == "stop" and not discarded:
                    raise RuntimeError(f"严格模式已停止内置 AI，原因是 {failure}")
                if failures >= cfg["max_failures"]:
                    reason = f"连续失败 {failures} 次，内置 AI 已自动暂停。最近一次失败为 {failure}"
                    self._hub.set_paused(True)
                    self._update(run, pause_reason=reason)
                    self._report(run, agent=agent, action="driver_paused",
                                 outcome={"status": "warn", "summary": reason})
                    continue
            elif failures:
                failures = 0
                self._update(run, failures=0)
            if not discarded:
                await asyncio.sleep(max(0.5, cfg["step_delay"]) if failure else cfg["step_delay"])
