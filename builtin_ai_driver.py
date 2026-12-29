"""Built-in multi-provider AI player driver for PUKEY GODDESS SHOT TRICK (GameJack v0.4).

Connects directly to `pukey_gj_server.py` (default ws://127.0.0.1:8767) as `player_1`,
calls an OpenAI-compatible or Anthropic Messages API using Python stdlib (`urllib.request`),
respects the Spectator Hub's pause gate and human directives, and streams structured
thought/action/token telemetry to the Spectator dashboard.

API keys are held strictly in process memory for the active run and are never logged,
written to disk, or returned by `status()`.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any

import websockets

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
    "你正在游玩《酒鬼女神的酒诡》(PUKEY GODDESS SHOT TRICK，GameJack v0.4 纯语义接口)。\n"
    "规则与决策要点：\n"
    "1. 你只能依据当前帧的 self、private.hand、world、events 和 available_actions 做决策。\n"
    "2. 酒桌决斗：每轮发 3 杯酒，先在 board_reroll 决定接受(board_accept)或花金币重随(board_reroll)；"
    "洗牌后暗杯对你隐藏，你可以在 trick_phase 使用可用酒诡卡(use_trick)或跳过(skip_trick)，"
    "若进入 trick_target 则选择目标酒杯(select_glass)或取消(cancel_trick)；最后在 select_glass 选 1 杯饮用。\n"
    "3. 达到或超过酒精度上限(alcohol_max)即 Bust 判负，注意把高酒精度留给对手或用技能规避。\n"
    "4. 菜单与对话框(click_nav / dialogue_next)：严禁点击带 destructive=true 的危险按钮（如「删除存档」）。\n"
    "5. 每次调用 gamejack_act 时请填写简短中文 intent（当前目标）和 thought（判断依据）。\n"
    "6. 若收到人类旁观指令，请优先遵照执行。\n"
    "7. 始终调用 gamejack_act 执行动作，不要只输出纯文本。"
)

PERSONA_PRESETS: dict[str, dict[str, str]] = {
    "default": {
        "label": "标准策略（默认）",
        "prompt": DEFAULT_SYSTEM_PROMPT,
    },
    "cautious": {
        "label": "稳健算概率",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：优先控酒精度与保命，能用查验/花招牌确认信息时绝不盲赌，在 thought 中简明列出各杯风险。",
    },
    "aggressive": {
        "label": "激进豪赌",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：打法激进果断，敢在高收益局面下拼高酒精度和连招压制恶魔，追求快速击败对手。",
    },
    "commentator": {
        "label": "戏精解说",
        "prompt": DEFAULT_SYSTEM_PROMPT
        + "\n风格要求：操作保持理性，但在 thought 中用生动幽默的实况解说/吐槽口吻向观众播报每一步心理博弈。",
    },
}

OPENAI_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "gamejack_act",
            "description": "执行单个游戏语义动作（必须来自当前帧 available_actions）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "动作名，必须来自当前帧 available_actions",
                    },
                    "params": {
                        "type": "object",
                        "description": "动作参数对象（无参数传 {}），严格符合 available_actions 中的参数定义",
                    },
                    "intent": {
                        "type": "string",
                        "description": "当前阶段目标（简短中文）",
                    },
                    "thought": {
                        "type": "string",
                        "description": "本步判断依据（简短中文）",
                    },
                },
                "required": ["action"],
            },
        },
    }
]

ANTHROPIC_TOOLS: list[dict[str, Any]] = [
    {
        "name": t["function"]["name"],
        "description": t["function"]["description"],
        "input_schema": t["function"]["parameters"],
    }
    for t in OPENAI_TOOLS
]


def _compact_frame_for_llm(
    frame: dict[str, Any],
    recent_events: list[dict[str, Any]],
    directives: list[str],
) -> str:
    world = dict(frame.get("world") or {})
    if world.get("mode") != "search_mode":
        srch = world.get("search")
        if isinstance(srch, dict) and not srch.get("active"):
            world.pop("search", None)
    else:
        srch = world.get("search")
        if isinstance(srch, dict) and isinstance(srch.get("spots"), list):
            world["search"] = {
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

    dlg = world.get("dialogue")
    if isinstance(dlg, dict) and not dlg.get("visible") and not dlg.get("text"):
        world.pop("dialogue", None)

    acts = []
    for a in frame.get("available_actions") or []:
        if not isinstance(a, dict):
            continue
        entry: dict[str, Any] = {"action": a.get("action")}
        if a.get("params"):
            entry["params"] = a.get("params")
        if a.get("desc"):
            entry["desc"] = a.get("desc")
        acts.append(entry)

    self_block = frame.get("self") or {}
    payload: dict[str, Any] = {
        "frame_id": frame.get("frame_id"),
        "summary": frame.get("summary_text"),
        "self": self_block.get("public") or {},
        "world": world,
        "available_actions": acts,
    }
    priv = self_block.get("private") or {}
    if priv:
        payload["private"] = priv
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc


def _call_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    history: list[dict[str, Any]],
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
        "tools": OPENAI_TOOLS,
        "tool_choice": "auto",
    }
    data = _http_post_json(ep, headers, body, timeout=60.0)
    usage = data.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or 0)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"Empty choices in API response: {str(data)[:240]}")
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
        "tools": ANTHROPIC_TOOLS,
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


def _is_actionable(frame: dict[str, Any] | None) -> bool:
    if not isinstance(frame, dict):
        return False
    return bool(frame.get("available_actions"))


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


class BuiltinAIDriver:
    def __init__(self, hub: Any) -> None:
        self._hub = hub
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._running = False
        self._provider = ""
        self._model = ""
        self._turns = 0
        self._in_tokens = 0
        self._out_tokens = 0
        self._last_error = ""
        self._last_frame_id: int | None = None
        self._ws_uri = ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "provider": self._provider,
                "model": self._model,
                "ws_uri": self._ws_uri,
                "turns": self._turns,
                "in_tokens": self._in_tokens,
                "out_tokens": self._out_tokens,
                "last_error": self._last_error,
                "last_frame_id": self._last_frame_id,
            }

    def start(self, config: dict[str, Any]) -> dict[str, Any]:
        provider = str(config.get("provider") or "deepseek").strip()
        api_type = str(config.get("api_type") or "openai").strip().lower()
        base_url = str(config.get("base_url") or "").strip()
        model = str(config.get("model") or "").strip()
        api_key = str(config.get("api_key") or "").strip()
        ws_uri = str(config.get("ws_uri") or "ws://127.0.0.1:8767").strip()
        persona = str(config.get("persona") or "default").strip()
        default_p = (PERSONA_PRESETS.get(persona) or {}).get("prompt") or DEFAULT_SYSTEM_PROMPT
        system_prompt = str(config.get("system_prompt") or "").strip() or default_p
        try:
            step_delay = max(0.05, min(10.0, float(config.get("step_delay", 0.15))))
        except Exception:
            step_delay = 0.15
        try:
            history_turns = max(2, min(32, int(config.get("history_turns", 8))))
        except Exception:
            history_turns = 8

        if api_type not in ("openai", "anthropic"):
            raise ValueError("api_type 必须是 openai 或 anthropic")
        if not base_url:
            raise ValueError("请填写 Base URL")
        if not model:
            raise ValueError("请填写模型名称 (Model)")
        preset = PROVIDER_PRESETS.get(provider)
        needs_key = preset.get("needs_key", True) if preset else True
        if needs_key and not api_key and not base_url.startswith(("http://127.0.0.1", "http://localhost")):
            raise ValueError("请填写 API Key")

        self.stop()
        with self._lock:
            self._stop_event = threading.Event()
            self._running = True
            self._provider = provider
            self._model = model
            self._ws_uri = ws_uri
            self._turns = 0
            self._in_tokens = 0
            self._out_tokens = 0
            self._last_error = ""
            self._last_frame_id = None
            stop_ev = self._stop_event
            cfg = {
                "provider": provider,
                "api_type": api_type,
                "base_url": base_url,
                "model": model,
                "api_key": api_key,
                "ws_uri": ws_uri,
                "persona": persona,
                "system_prompt": system_prompt,
                "step_delay": step_delay,
                "history_turns": history_turns,
            }
            self._thread = threading.Thread(target=self._run_thread, args=(cfg, stop_ev), daemon=True)
            self._thread.start()
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            stop_ev = self._stop_event
            th = self._thread
            stop_ev.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)
        with self._lock:
            self._running = False
            self._thread = None
        return self.status()

    def _emit_thought(self, data: dict[str, Any]) -> None:
        data.setdefault("ts", time.strftime("%H:%M:%S"))
        self._hub.emit({"type": "thought", "data": data})

    def _run_thread(self, cfg: dict[str, Any], stop_ev: threading.Event) -> None:
        try:
            asyncio.run(self._run_async(cfg, stop_ev))
        except Exception as exc:
            msg = str(exc)
            with self._lock:
                self._last_error = msg
            self._emit_thought(
                {
                    "agent": f"Builtin({cfg['model']})",
                    "action": "driver_error",
                    "params": {},
                    "intent": "内置 AI 运行异常",
                    "thought": msg,
                    "outcome": {"status": "fail", "summary": msg[:120]},
                    "reason": msg,
                }
            )
        finally:
            with self._lock:
                if self._stop_event is stop_ev:
                    self._running = False

    async def _run_async(self, cfg: dict[str, Any], stop_ev: threading.Event) -> None:
        agent_name = f"{cfg['provider']}:{cfg['model']}"
        directive_cursor = 0
        latest_frame: dict[str, Any] | None = None
        frame_seq = 0
        ack_by_id: dict[str, tuple[dict[str, Any], int]] = {}
        unread_events: deque[dict[str, Any]] = deque(maxlen=40)
        cond = asyncio.Condition()
        ws_closed = False
        history: list[dict[str, Any]] = []

        async def recv_loop(ws: Any) -> None:
            nonlocal latest_frame, frame_seq, ws_closed
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "semantic_frame":
                        async with cond:
                            latest_frame = msg
                            for ev in msg.get("events") or []:
                                unread_events.append(ev)
                            frame_seq += 1
                            cond.notify_all()
                    elif mtype == "action_ack":
                        async with cond:
                            aid = msg.get("action_id")
                            if isinstance(aid, str) and aid:
                                if len(ack_by_id) >= 64:
                                    ack_by_id.clear()
                                ack_by_id[aid] = (msg, frame_seq)
                            cond.notify_all()
            except Exception:
                pass
            finally:
                async with cond:
                    ws_closed = True
                    cond.notify_all()

        async def wait_actionable(timeout: float = 10.0) -> dict[str, Any] | None:
            async def _inner() -> dict[str, Any] | None:
                async with cond:
                    await cond.wait_for(lambda: _is_actionable(latest_frame) or ws_closed or stop_ev.is_set())
                    return latest_frame

            try:
                return await asyncio.wait_for(_inner(), timeout=timeout)
            except asyncio.TimeoutError:
                return latest_frame

        async def send_action(
            ws: Any,
            seat_token: str,
            action: str,
            params: dict[str, Any],
        ) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
            if latest_frame is None:
                return False, None, None
            aid = f"bai_{secrets.token_hex(6)}"
            outbound = {
                "type": "semantic_action",
                "seat_token": seat_token,
                "action_id": aid,
                "frame_id": latest_frame.get("frame_id"),
                "action": action,
                "params": params or {},
            }
            await ws.send(json.dumps(outbound, ensure_ascii=False))

            async def _wait_ack() -> tuple[dict[str, Any] | None, int]:
                async with cond:
                    await cond.wait_for(lambda: aid in ack_by_id or ws_closed or stop_ev.is_set())
                    if aid in ack_by_id:
                        return ack_by_id.pop(aid)
                    return None, frame_seq

            try:
                ack, seq_at_ack = await asyncio.wait_for(_wait_ack(), timeout=8.0)
            except asyncio.TimeoutError:
                return False, latest_frame, {"ok": False, "error": "ack_timeout"}
            if ack is None:
                return False, latest_frame, None
            if ack.get("ok") is False:
                return False, latest_frame, ack

            async def _wait_frame() -> dict[str, Any] | None:
                async with cond:
                    await cond.wait_for(lambda: frame_seq > seq_at_ack or ws_closed or stop_ev.is_set())
                    return latest_frame

            try:
                nxt = await asyncio.wait_for(_wait_frame(), timeout=3.0)
            except asyncio.TimeoutError:
                nxt = latest_frame
            return True, nxt, ack

        async with websockets.connect(cfg["ws_uri"], proxy=None) as ws:
            await ws.send(json.dumps({"type": "join", "protocol": "0.4", "name": agent_name}, ensure_ascii=False))
            joined = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            if joined.get("type") != "joined":
                raise RuntimeError(f"加入游戏失败: {joined}")
            seat_token = str(joined["seat_token"])
            rules = str(joined.get("rules_summary") or "").strip()
            sys_prompt = cfg["system_prompt"] + (f"\n\n游戏规则：{rules}" if rules else "")

            recv_task = asyncio.create_task(recv_loop(ws))
            try:
                self._emit_thought(
                    {
                        "agent": agent_name,
                        "frame_id": None,
                        "latency_ms": 0,
                        "in_tokens": 0,
                        "out_tokens": 0,
                        "action": "builtin_joined",
                        "params": {},
                        "intent": "内置 AI 已入座",
                        "thought": f"已连接 {cfg['ws_uri']}，模型：{cfg['model']}",
                        "outcome": {"status": "ok", "summary": "成功入座"},
                    }
                )

                pending_error_feedback = ""
                while not stop_ev.is_set() and not ws_closed:
                    if self._hub.ai_paused:
                        await asyncio.sleep(0.25)
                        continue

                    frame = await wait_actionable(timeout=5.0)
                    if stop_ev.is_set() or ws_closed:
                        break
                    if not _is_actionable(frame) or frame is None:
                        continue

                    # Fast-path: if only `wait` is available, wait automatically without burning LLM tokens.
                    avail_names = [
                        str(a.get("action") or "")
                        for a in (frame.get("available_actions") or [])
                        if isinstance(a, dict)
                    ]
                    if avail_names == ["wait"]:
                        await send_action(ws, seat_token, "wait", {})
                        await asyncio.sleep(0.2)
                        continue

                    dinfo = self._hub.pop_directives_since(directive_cursor)
                    directive_cursor = int(dinfo.get("latest_id", directive_cursor) or directive_cursor)
                    directives: list[str] = []
                    for d in dinfo.get("one_shot") or []:
                        if isinstance(d, dict) and d.get("text"):
                            directives.append(f"[one-shot] {d['text']}")
                    for d in dinfo.get("persistent") or []:
                        if isinstance(d, dict) and d.get("text"):
                            directives.append(f"[persistent] {d['text']}")

                    evs = list(unread_events)
                    unread_events.clear()
                    before_fid = frame.get("frame_id")
                    before_mode = str((frame.get("world") or {}).get("mode") or "")
                    user_text = _compact_frame_for_llm(frame, evs, directives)
                    if pending_error_feedback:
                        user_text += "\n\n" + pending_error_feedback
                        pending_error_feedback = ""
                    history = _append_user_history(history, user_text, max_len=int(cfg.get("history_turns", 8)) * 2)

                    t0 = time.time()
                    if cfg["api_type"] == "anthropic":
                        tool_name, tool_args, text_out, in_tok, out_tok = await asyncio.to_thread(
                            _call_anthropic,
                            cfg["base_url"],
                            cfg["api_key"],
                            cfg["model"],
                            sys_prompt,
                            list(history),
                        )
                    else:
                        tool_name, tool_args, text_out, in_tok, out_tok = await asyncio.to_thread(
                            _call_openai_compat,
                            cfg["base_url"],
                            cfg["api_key"],
                            cfg["model"],
                            sys_prompt,
                            list(history),
                        )
                    latency_ms = int((time.time() - t0) * 1000)

                    with self._lock:
                        self._turns += 1
                        self._in_tokens += in_tok
                        self._out_tokens += out_tok
                        self._last_frame_id = before_fid

                    if stop_ev.is_set() or ws_closed:
                        break
                    if self._hub.ai_paused:
                        continue

                    if tool_name != "gamejack_act" or not isinstance(tool_args, dict):
                        history.append({"role": "assistant", "content": text_out or "(no action)"})
                        self._emit_thought(
                            {
                                "agent": agent_name,
                                "frame_id": before_fid,
                                "before_frame_id": before_fid,
                                "latency_ms": latency_ms,
                                "in_tokens": in_tok,
                                "out_tokens": out_tok,
                                "action": "text_only",
                                "params": {},
                                "intent": "未调用动作工具",
                                "thought": text_out or "模型未返回工具调用，稍后重试。",
                                "outcome": {"status": "warn", "summary": "未执行动作"},
                            }
                        )
                        await asyncio.sleep(0.5)
                        continue

                    intent = str(tool_args.get("intent") or "").strip()
                    thought = str(tool_args.get("thought") or text_out or "").strip()
                    act = str(tool_args.get("action") or "wait").strip()
                    params = tool_args.get("params") if isinstance(tool_args.get("params"), dict) else {}
                    history.append(
                        {
                            "role": "assistant",
                            "content": json.dumps({"action": act, "params": params, "intent": intent}, ensure_ascii=False)[:500],
                        }
                    )

                    ok, after_frame, ack = await send_action(ws, seat_token, act, params)
                    after_fid = (after_frame or {}).get("frame_id")
                    after_mode = str(((after_frame or {}).get("world") or {}).get("mode") or "")
                    fb = (ack or {}).get("feedback") if isinstance(ack, dict) else None
                    err_txt = (ack or {}).get("error") if isinstance(ack, dict) and not ok else ""
                    detail_txt = (ack or {}).get("detail") if isinstance(ack, dict) and not ok else ""
                    if ok:
                        status = "ok"
                        if isinstance(fb, dict) and fb.get("summary"):
                            summary = str(fb["summary"])
                        elif before_mode and after_mode and before_mode != after_mode:
                            summary = f"模式 {before_mode} → {after_mode}"
                        else:
                            summary = f"已执行 {act}"
                    else:
                        status = "fail"
                        summary = f"失败: {err_txt or 'rejected'}" + (f" ({detail_txt})" if detail_txt else "")
                        err_lines = [
                            f"PREVIOUS ACTION REJECTED: action={act!r}, error={err_txt or 'rejected'}"
                            + (f", detail={detail_txt}" if detail_txt else "")
                        ]
                        if isinstance(ack, dict) and isinstance(ack.get("available_actions"), list):
                            err_lines.append(
                                "CURRENT LEGAL ACTIONS: "
                                + json.dumps(ack["available_actions"], ensure_ascii=False, separators=(",", ":"))
                            )
                        err_lines.append("Choose a different valid action and parameters from available_actions.")
                        pending_error_feedback = "\n".join(err_lines)

                    self._emit_thought(
                        {
                            "agent": agent_name,
                            "before_frame_id": before_fid,
                            "frame_id": after_fid,
                            "latency_ms": latency_ms,
                            "in_tokens": in_tok,
                            "out_tokens": out_tok,
                            "action": act,
                            "params": params,
                            "intent": intent,
                            "thought": thought,
                            "outcome": {"status": status, "summary": summary},
                            "reason": thought or intent or act,
                        }
                    )
                    step_delay = float(cfg.get("step_delay", 0.15))
                    await asyncio.sleep(step_delay if ok else max(0.6, step_delay))
            finally:
                recv_task.cancel()
                try:
                    await recv_task
                except (asyncio.CancelledError, Exception):
                    pass
