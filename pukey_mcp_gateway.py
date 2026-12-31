"""Authenticated Streamable HTTP MCP gateway for GameJack 1.0 (Pukey adapter).

Wraps `gamejack.mcp.GameJackMCPServer` behind a loopback-only Streamable HTTP
endpoint (`POST /mcp`, `DELETE /mcp`, `GET /health`) with Bearer / X-API-Key
authentication, reusing the existing `mcp_token.txt` when present.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from gamejack.mcp import GameJackMCPServer

logger = logging.getLogger("pukey.mcp.http")

GATED_TOOLS = {"gamejack_act", "gamejack_act_batch"}
SESSION_TTL_SEC = 1800.0
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_TRANSITION_MODES = {"duel_waiting", "idle"}
_ACT_SETTLE_WAIT_SEC = 2.0


def _is_transition_frame(frame: Any) -> bool:
    if not isinstance(frame, dict):
        return False
    if frame.get("phase") in ("waiting", "finished"):
        return False
    state = frame.get("state") if isinstance(frame.get("state"), dict) else {}
    mode = str(state.get("mode") or "")
    if mode in _TRANSITION_MODES:
        return True
    actions = frame.get("actions")
    if isinstance(actions, list) and actions and all(
        isinstance(a, dict) and a.get("name") == "wait" for a in actions
    ):
        return True
    return False


def _action_still_legal(frame: Any, action_name: str) -> bool:
    if not isinstance(frame, dict) or not action_name:
        return False
    actions = frame.get("actions")
    if not isinstance(actions, list):
        return False
    return any(isinstance(a, dict) and a.get("name") == action_name for a in actions)


@dataclass
class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 8781
    ws_uri: str = "ws://127.0.0.1:8767"
    api_key: str = ""
    thought_mode: str = "auto"
    directives_url: str = ""
    pause_max_wait_sec: float = 60.0
    single_player_takeover: bool = True
    on_leave: Callable[[], None] | None = None
    act_settle_wait_sec: float = _ACT_SETTLE_WAIT_SEC


def load_or_create_token(token_file: Path | str | None) -> str:
    env_tok = os.environ.get("GJ_MCP_API_KEY", "").strip()
    if env_tok:
        return env_tok
    if token_file:
        p = Path(token_file)
        if p.is_file():
            tok = p.read_text(encoding="utf-8").strip()
            if tok:
                return tok
        tok = "gj_" + secrets.token_urlsafe(32)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(tok + "\n", encoding="utf-8")
        return tok
    return "gj_" + secrets.token_urlsafe(32)


def is_authorized(headers: Any, api_key: str) -> bool:
    if not api_key:
        return False
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        cand = auth[7:].strip()
        if cand and hmac.compare_digest(cand, api_key):
            return True
    xkey = (headers.get("X-API-Key") or "").strip()
    if xkey and hmac.compare_digest(xkey, api_key):
        return True
    return False


def _fetch_directives(directives_url: str, after_id: int) -> dict[str, Any] | None:
    if not directives_url:
        return None
    try:
        req = urllib.request.Request(f"{directives_url}?after={after_id}", method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        with opener(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


class _SessionEntry:
    def __init__(self, sid: str, server: GameJackMCPServer) -> None:
        self.sid = sid
        self.server = server
        self.last_seen = time.monotonic()
        self.client_name = "Muse-MCP"
        self.directive_after = 0
        self.directive_boot_id = ""


class GatewayServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        cfg: GatewayConfig,
        loop: asyncio.AbstractEventLoop,
        loop_lock: threading.Lock,
    ) -> None:
        host, port = address
        if host == "localhost":
            host = "127.0.0.1"
        if host not in ("127.0.0.1", "::1"):
            raise ValueError("MCP HTTP gateway only binds loopback addresses")
        if host == "::1":
            self.address_family = __import__("socket").AF_INET6
        self.cfg = cfg
        self.loop = loop
        self.loop_lock = loop_lock
        self._lock = threading.Lock()
        self._sessions: dict[str, _SessionEntry] = {}
        super().__init__((host, port), _GatewayHandler)

    def _run_coro(self, coro: Any, timeout: float = 15.0) -> Any:
        with self.loop_lock:
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            return fut.result(timeout=timeout)

    def get_or_create_session(self, sid: str | None) -> _SessionEntry:
        now = time.monotonic()
        expired: list[_SessionEntry] = []
        with self._lock:
            stale = [k for k, v in self._sessions.items() if now - v.last_seen > SESSION_TTL_SEC and k != sid]
            for k in stale:
                expired.append(self._sessions.pop(k))
            if sid and sid in self._sessions:
                entry = self._sessions[sid]
                entry.last_seen = now
                return entry
            new_sid = sid or f"gj_{secrets.token_hex(12)}"
            srv = GameJackMCPServer(
                default_uri=self.cfg.ws_uri,
                thought_mode=self.cfg.thought_mode,
                session_file=None,
            )
            entry = _SessionEntry(new_sid, srv)
            self._sessions[new_sid] = entry
            return entry

    def pop_others(self, keep_sid: str) -> list[_SessionEntry]:
        with self._lock:
            others = [v for k, v in list(self._sessions.items()) if k != keep_sid]
            for v in others:
                self._sessions.pop(v.sid, None)
            return others

    def delete_session(self, sid: str | None) -> _SessionEntry | None:
        if not sid:
            return None
        with self._lock:
            return self._sessions.pop(sid, None)

    def close_all_sessions(self) -> None:
        with self._lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
        for entry in entries:
            try:
                self._run_coro(entry.server.close(), timeout=5.0)
            except Exception:
                pass


class _GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: GatewayServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS, HEAD")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, X-API-Key",
        )
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, MCP-Protocol-Version")

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # Always return structured JSON instead of bare/HTML 501 responses.
        self._send_json(
            code,
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32600 if code < 500 else -32603,
                    "message": message or HTTPStatus(code).phrase,
                    "data": explain or message or "",
                },
            },
        )

    def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _is_mcp_path(self) -> bool:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        return path in ("/mcp", "/")

    def _check_auth(self) -> bool:
        if is_authorized(self.headers, self.server.cfg.api_key):
            return True
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "unauthorized", "detail": "Valid Bearer token or X-API-Key required."},
            {"WWW-Authenticate": 'Bearer realm="gamejack-mcp"'},
        )
        return False

    def do_OPTIONS(self) -> None:
        self._send_empty(HTTPStatus.NO_CONTENT, {"Allow": "GET, POST, DELETE, OPTIONS, HEAD"})

    def do_HEAD(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_empty(HTTPStatus.OK)
            return
        if self._is_mcp_path():
            self._send_empty(HTTPStatus.METHOD_NOT_ALLOWED, {"Allow": "POST, DELETE, OPTIONS"})
            return
        self._send_empty(HTTPStatus.NOT_FOUND)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "pukey-mcp-http-v1", "ws_uri": self.server.cfg.ws_uri})
            return
        if self._is_mcp_path():
            if not self._check_auth():
                return
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "method_not_allowed", "detail": "Use POST /mcp for JSON-RPC 2.0."},
                {"Allow": "POST, DELETE, OPTIONS"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_DELETE(self) -> None:
        if not self._is_mcp_path():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._check_auth():
            return
        sid = self.headers.get("Mcp-Session-Id")
        entry = self.server.delete_session(sid)
        if entry is not None:
            try:
                self.server._run_coro(entry.server.close(), timeout=5.0)
            except Exception:
                pass
            if self.server.cfg.on_leave is not None:
                try:
                    self.server.cfg.on_leave()
                except Exception:
                    pass
        self._send_empty(HTTPStatus.OK)

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                size = int(line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += size
                if total > 2 * 1024 * 1024:
                    raise ValueError("Request body too large")
                chunks.append(self.rfile.read(size))
                self.rfile.readline(4)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 2 * 1024 * 1024:
            raise ValueError("Invalid Content-Length")
        return self.rfile.read(length)

    def do_POST(self) -> None:
        if not self._is_mcp_path():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._check_auth():
            return
        try:
            raw = self._read_body()
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            return

        messages = payload if isinstance(payload, list) else [payload]
        if not messages or not all(isinstance(m, dict) for m in messages):
            self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC payload"}})
            return

        sid_hdr = (self.headers.get("Mcp-Session-Id") or "").strip() or None
        entry = self.server.get_or_create_session(sid_hdr)
        responses: list[dict[str, Any]] = []

        for msg in messages:
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method == "initialize":
                cinfo = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
                if cinfo.get("name"):
                    entry.client_name = str(cinfo["name"])
            tool_name = str(params.get("name") or "") if method == "tools/call" else ""

            if self.server.cfg.single_player_takeover and tool_name == "gamejack_join":
                for old in self.server.pop_others(entry.sid):
                    try:
                        self.server._run_coro(old.server.close(), timeout=5.0)
                    except Exception:
                        pass

            if tool_name in GATED_TOOLS and self.server.cfg.directives_url:
                info = _fetch_directives(self.server.cfg.directives_url, entry.directive_after)
                if info:
                    boot_id = str(info.get("boot_id") or "")
                    if boot_id and entry.directive_boot_id and boot_id != entry.directive_boot_id:
                        entry.directive_after = 0
                        info = _fetch_directives(self.server.cfg.directives_url, 0) or info
                    if boot_id:
                        entry.directive_boot_id = boot_id
                    if info.get("paused"):
                        deadline = time.monotonic() + self.server.cfg.pause_max_wait_sec
                        while info and info.get("paused") and time.monotonic() < deadline:
                            time.sleep(0.25)
                            info = _fetch_directives(self.server.cfg.directives_url, entry.directive_after)
                        if info and info.get("paused"):
                            responses.append({
                                "jsonrpc": "2.0",
                                "id": msg.get("id"),
                                "result": {
                                    "content": [{"type": "text", "text": json.dumps({"status": "paused_by_human", "executed": False}, ensure_ascii=False)}],
                                    "isError": True,
                                },
                            })
                            continue
                    entry.directive_after = int(info.get("latest_id", entry.directive_after) or 0)

            async def _dispatch_one(
                cur_entry: _SessionEntry,
                cur_msg: dict[str, Any],
                cur_tool: str,
                settle_wait: float,
            ) -> dict[str, Any] | None:
                req_msg = cur_msg
                client = cur_entry.server.client
                if cur_tool == "gamejack_act" and client is not None:
                    try:
                        await client.drain_frames()
                    except Exception:
                        pass
                    latest = client.last_frame
                    tparams = req_msg.get("params") if isinstance(req_msg.get("params"), dict) else {}
                    targs = tparams.get("arguments") if isinstance(tparams.get("arguments"), dict) else None
                    if isinstance(targs, dict) and latest is not None:
                        act_name = str(targs.get("name") or "")
                        req_seq = targs.get("seq")
                        if (
                            req_seq is not None
                            and isinstance(req_seq, int)
                            and not isinstance(req_seq, bool)
                            and req_seq != client.last_seq
                            and _action_still_legal(latest, act_name)
                        ):
                            new_args = dict(targs)
                            new_args["seq"] = client.last_seq
                            req_msg = {**req_msg, "params": {**tparams, "arguments": new_args}}

                res = await cur_entry.server.handle_request(req_msg)

                if cur_tool == "gamejack_act" and isinstance(res, dict) and isinstance(res.get("result"), dict):
                    content = res["result"].get("content")
                    if isinstance(content, list) and content and isinstance(content[0], dict):
                        try:
                            body = json.loads(str(content[0].get("text") or "{}"))
                        except Exception:
                            body = None
                        if isinstance(body, dict) and cur_entry.server.client is not None:
                            ack = body.get("ack") if isinstance(body.get("ack"), dict) else {}
                            if ack.get("ok") is False and ack.get("code") == "stale_frame":
                                try:
                                    await cur_entry.server.client.drain_frames()
                                    fresh = await cur_entry.server.client.sync(timeout=3.0)
                                    if isinstance(fresh, dict):
                                        body["frame"] = fresh
                                        content[0]["text"] = json.dumps(body, ensure_ascii=False)
                                except Exception:
                                    pass
                            elif ack.get("ok") is False and "Timed out waiting for" in str(ack.get("message") or ack.get("detail") or ""):
                                body["timeout"] = True
                                content[0]["text"] = json.dumps(body, ensure_ascii=False)
                            elif ack.get("ok") is True and _is_transition_frame(body.get("frame")) and settle_wait > 0:
                                deadline = time.monotonic() + settle_wait
                                cur_frame = body.get("frame")
                                while _is_transition_frame(cur_frame):
                                    rem = deadline - time.monotonic()
                                    if rem <= 0.02:
                                        break
                                    try:
                                        nxt = await cur_entry.server.client.recv_frame(timeout=min(rem, 0.4))
                                        if isinstance(nxt, dict):
                                            cur_frame = nxt
                                            drained = await cur_entry.server.client.drain_frames()
                                            if isinstance(drained, dict):
                                                cur_frame = drained
                                    except (asyncio.TimeoutError, TimeoutError):
                                        continue
                                    except Exception:
                                        break
                                body["frame"] = cur_frame
                                if _is_transition_frame(cur_frame):
                                    body["transitioning"] = True
                                content[0]["text"] = json.dumps(body, ensure_ascii=False)
                return res

            resp = self.server._run_coro(
                _dispatch_one(entry, msg, tool_name, self.server.cfg.act_settle_wait_sec),
                timeout=22.0,
            )

            if method == "initialize" and isinstance(resp, dict) and isinstance(resp.get("result"), dict):
                req_ver = params.get("protocolVersion")
                if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOL_VERSIONS:
                    resp["result"]["protocolVersion"] = req_ver

            if tool_name == "gamejack_leave" and self.server.cfg.on_leave is not None:
                try:
                    self.server.cfg.on_leave()
                except Exception:
                    pass

            if resp is not None:
                responses.append(resp)

        extra = {"Mcp-Session-Id": entry.sid}
        if isinstance(payload, list):
            self._send_json(HTTPStatus.OK, responses, extra)
        elif responses:
            self._send_json(HTTPStatus.OK, responses[0], extra)
        else:
            self._send_empty(HTTPStatus.ACCEPTED, extra)


class GatewayRunner:
    def __init__(self, cfg: GatewayConfig, log_file: Path | str | None = None) -> None:
        self.cfg = cfg
        self.log_file = Path(log_file) if log_file else None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._loop_lock = threading.Lock()
        self._httpd: GatewayServer | None = None
        self._http_thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        return self._httpd.server_port if self._httpd else self.cfg.port

    def start(self) -> None:
        if self._httpd is not None:
            return
        ready = threading.Event()

        def run_loop() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            ready.set()
            loop.run_forever()
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

        self._loop_thread = threading.Thread(target=run_loop, name="Pukey-MCP-Loop", daemon=True)
        self._loop_thread.start()
        ready.wait(timeout=5.0)
        assert self._loop is not None

        self._httpd = GatewayServer((self.cfg.host, self.cfg.port), self.cfg, self._loop, self._loop_lock)
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, args=(0.05,), name="Pukey-MCP-HTTP", daemon=True)
        self._http_thread.start()
        if self.log_file:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                with self.log_file.open("a", encoding="utf-8") as f:
                    f.write(f"[gj-mcp-http-v1] {time.strftime('%H:%M:%S')} INFO listening on http://{self.cfg.host}:{self.bound_port}/mcp -> {self.cfg.ws_uri}\n")
            except OSError:
                pass

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.close_all_sessions()
            threading.Thread(target=httpd.shutdown, daemon=True).start()
            httpd.server_close()
        if self._http_thread is not None:
            self._http_thread.join(timeout=3.0)
            self._http_thread = None
        loop, self._loop = self._loop, None
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=3.0)
            self._loop_thread = None


def main() -> None:
    base_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8781)
    parser.add_argument("--uri", default=os.getenv("GJ_URI") or f"ws://127.0.0.1:{os.getenv('GJ_PORT') or 8767}")
    parser.add_argument("--token-file", default=str(base_dir / "mcp_token.txt"))
    parser.add_argument("--log-file", default=str(base_dir / "mcp_gateway.log"))
    parser.add_argument("--thought-mode", choices=["auto", "required", "off"], default="auto")
    parser.add_argument("--directives-url", default="")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[gj-mcp-http-v1] %(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = GatewayConfig(
        host=args.host,
        port=args.port,
        ws_uri=args.uri,
        api_key=load_or_create_token(args.token_file),
        thought_mode=args.thought_mode,
        directives_url=args.directives_url,
    )
    runner = GatewayRunner(cfg, log_file=args.log_file)
    runner.start()
    print(f"Pukey MCP HTTP v1 gateway on http://{cfg.host}:{runner.bound_port}/mcp -> {cfg.ws_uri}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        runner.stop()


if __name__ == "__main__":
    main()
