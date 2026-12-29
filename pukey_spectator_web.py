"""Pure-semantic read-only Spectator & Human Directive Web UI for PUKEY GODDESS SHOT TRICK.

Connects to `pukey_gj_server.py` (default ws://127.0.0.1:8767) as a GameJack v0.4 spectator
and provides the HTTP sideband endpoints used by `gamejack-protocol/mcp_http_gateway.py`,
plus built-in multi-provider AI driver controls and UE4SS Mod management:
- GET  /                    Dashboard HTML (AI perspective vs Omniscient god view, replay timeline, AI modal)
- GET  /events              Server-Sent Events stream (hello/status/state/thought/directive/pause/view_mode)
- GET  /directives?after=N  Human directives & pause flag polled by mcp_http_gateway.py
- POST /directive           Add one-shot or persistent human directive (or {"clear": true})
- POST /pause               Toggle human pause gate ({"paused": bool})
- POST /thought             Receive AI thought/action telemetry from mcp_http_gateway.py or built-in driver
- POST /view                Switch spectator view between "public" and "omniscient"
- GET  /config              Metadata endpoint (mcp_url, token_file, recording)
- GET  /mcp-config          Loopback-only live MCP connection status & copyable config values
- GET  /replay-data         In-memory semantic_frame + thought timeline for live replay scrubber
- GET  /export-replay       Download collected semantic_frame + thought history as JSON replay
- GET  /ai/status           Loopback-only built-in AI driver status & provider presets
- POST /ai/start            Loopback-only start built-in AI driver (API key kept in memory only)
- POST /ai/stop             Loopback-only stop built-in AI driver
- GET  /mod/status          Loopback-only Steam/UE4SS/GameJackBridge mod status
- POST /mod/install         Loopback-only install/update GameJackBridge mod
- POST /mod/uninstall       Loopback-only uninstall GameJackBridge mod
- POST /mod/launch          Loopback-only launch PUKEY GODDESS SHOT TRICK
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import hmac
import json
import os
import queue
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import websockets

import builtin_ai_driver
import mod_manager

BASE_DIR = Path(sys.executable).resolve().parent if mod_manager.is_frozen() else Path(__file__).resolve().parent

HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>酒鬼女神的酒诡 — GameJack 旁观与人类指挥台</title>
<style>
  :root {
    --bg: #06080d;
    --panel: #0d121c;
    --panel-2: #141c2c;
    --border: rgba(148, 163, 184, 0.14);
    --border-strong: rgba(148, 163, 184, 0.24);
    --text: #eef2fa;
    --muted: #8a9bb8;
    --accent: #c084fc;
    --info: #38bdf8;
    --violet: #a78bfa;
    --ok: #34d399;
    --warn: #fbbf24;
    --rose: #fb7185;
    --mono: "Cascadia Mono", "Consolas", "Noto Sans Mono CJK SC", "Microsoft YaHei Mono", ui-monospace, monospace;
    --sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
  }
  * { box-sizing: border-box; scrollbar-width: thin; scrollbar-color: #2c384f transparent; }
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: #2c384f; border-radius: 999px; }
  ::-webkit-scrollbar-thumb:hover { background: #415170; }
  body {
    margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text);
    height: 100vh; display: flex; flex-direction: column; overflow: hidden;
  }
  header {
    display: flex; flex-wrap: nowrap; align-items: center; gap: 8px;
    height: 50px; padding: 0 14px; background: rgba(13, 18, 28, 0.94);
    border-bottom: 1px solid var(--border);
    flex-shrink: 0; overflow-x: auto; overflow-y: hidden;
  }
  header > * { flex-shrink: 0; }
  .brand { display: flex; align-items: center; gap: 10px; margin-right: auto; min-width: 0; }
  .logo {
    width: 30px; height: 30px; border-radius: 8px; display: grid; place-items: center;
    background: linear-gradient(135deg, #be123c, #7c3aed); border: 1.5px solid rgba(255,255,255,.32);
    font-weight: 900; color: #fff; font-size: 14px; font-family: var(--mono);
    box-shadow: 0 0 14px rgba(192,132,252,.22);
  }
  .brand h1 { margin: 0; font-size: 14px; letter-spacing: .2px; white-space: nowrap; }
  .brand small { display: block; color: var(--muted); font-size: 10.5px; white-space: nowrap; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 3px 9px; border-radius: 999px; font-size: 11px; font-weight: 600;
    border: 1px solid var(--border); background: var(--panel-2); color: var(--muted);
    white-space: nowrap;
  }
  #connBadge::before, #pauseBadge::before {
    content: ""; width: 6px; height: 6px; border-radius: 999px; background: currentColor; flex-shrink: 0;
  }
  .badge.ok { color: var(--ok); border-color: rgba(52,211,153,.38); background: rgba(16,185,129,.12); }
  .badge.warn { color: var(--warn); border-color: rgba(251,191,36,.38); background: rgba(245,158,11,.12); }
  .badge.info { color: var(--info); border-color: rgba(56,189,248,.38); background: rgba(14,165,233,.12); }
  .badge.god { color: var(--rose); border-color: rgba(251,113,133,.45); background: rgba(244,63,94,.14); }
  .btn-group {
    display: inline-flex; align-items: center; gap: 3px;
    padding: 2px; border-radius: 9px; background: rgba(6,8,13,.65); border: 1px solid var(--border);
  }
  .btn-group .grp-lbl {
    font-size: 10px; color: var(--muted); padding: 0 6px 0 7px; font-weight: 600; letter-spacing: .3px;
  }
  button.btn {
    cursor: pointer; border: 1px solid var(--border-strong); background: var(--panel-2); color: var(--text);
    padding: 4px 10px; border-radius: 6px; font-size: 11.5px; font-weight: 600; transition: .15s;
    white-space: nowrap;
  }
  .btn-group button.btn { border-color: transparent; background: transparent; padding: 4px 8px; }
  .btn-group button.btn:hover { background: rgba(148,163,184,.12); border-color: transparent; }
  button.btn:hover { border-color: var(--accent); }
  button.btn.primary { background: #7c3aed; border-color: #a78bfa; color: #fff; }
  button.btn.primary:hover { background: #6d28d9; }
  button.btn.danger { background: rgba(244,63,94,.16); border-color: rgba(251,113,133,.48); color: #fecdd3; }
  button.btn.resume { background: rgba(16,185,129,.16); border-color: rgba(52,211,153,.48); color: #bbf7d0; }
  button.btn.active { background: rgba(192,132,252,.2); border-color: rgba(192,132,252,.55); color: #e9d5ff; }
  button.btn.god-active { background: rgba(244,63,94,.2); border-color: rgba(251,113,133,.55); color: #fecdd3; }

  main {
    flex: 1; display: grid; grid-template-columns: 1.35fr 0.65fr;
    gap: 10px; padding: 10px; overflow: hidden; min-height: 0;
  }
  main.compare-active { grid-template-columns: 1fr 340px; }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
    display: flex; flex-direction: column; overflow: hidden; min-height: 0;
  }
  .card-hd {
    padding: 8px 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
    font-size: 12.5px; font-weight: 700; gap: 8px; flex-shrink: 0;
  }
  .card-hd .sub { font-weight: 400; color: var(--muted); font-size: 11px; font-family: var(--mono); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .card-body { flex: 1; overflow: hidden; padding: 10px; display: flex; flex-direction: column; gap: 8px; min-height: 0; }

  .status-strip {
    display: flex; flex-wrap: nowrap; align-items: center; gap: 12px;
    height: 34px; min-height: 34px; flex-shrink: 0; overflow-x: auto; overflow-y: hidden;
    padding: 0 10px; border-radius: 8px; background: rgba(6,8,13,.85); border: 1px solid var(--border);
    font-size: 11.5px; scrollbar-width: none;
  }
  .status-strip::-webkit-scrollbar { display: none; }
  .kv { display: inline-flex; align-items: center; gap: 5px; font-family: var(--mono); font-size: 11.5px; white-space: nowrap; flex-shrink: 0; }
  .kv .k { color: var(--muted); }
  .kv .v { color: #e2e8f0; font-weight: 600; font-variant-numeric: tabular-nums; }

  .stage-wrap {
    position: relative; flex: 1; min-height: 0; min-width: 0;
    background: radial-gradient(circle at 50% 24%, #111827 0%, #05070c 78%);
    border: 1px solid var(--border-strong); border-radius: 10px;
    padding: 12px; overflow: hidden;
    display: flex; flex-direction: column;
  }
  .compare-stage {
    position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0;
    display: flex; flex-direction: column;
  }
  .compare-stage.mode-split {
    display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px;
    align-items: stretch; width: 100%; height: 100%;
  }
  .pane { display: flex; flex-direction: column; gap: 8px; min-width: 0; min-height: 0; height: 100%; }
  .pane-label {
    display: none; align-items: center; justify-content: space-between; width: 100%;
    font-size: 11px; color: var(--muted); font-family: var(--mono); padding: 0 2px;
    white-space: nowrap; overflow: hidden; flex-shrink: 0;
  }
  .compare-stage.mode-split .pane-label { display: flex; }
  .human-pane { display: none; }
  .compare-stage.mode-split .human-pane { display: flex; justify-content: center; }
  .human-video-box {
    position: relative; width: 100%; aspect-ratio: 16 / 9;
    background: #000; border: 1px solid #1f293d; border-radius: 8px; overflow: hidden;
  }
  .human-video-box video { width: 100%; height: 100%; object-fit: contain; display: block; background: #000; }

  .semantic-scroll {
    flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 11px;
    padding-right: 2px;
  }
  .summary-bar {
    padding: 9px 12px; border-radius: 9px; background: rgba(13,18,28,.9); border: 1px solid var(--border);
    font-family: var(--mono); font-size: 12px; color: #d8b4fe; word-break: break-word; line-height: 1.5;
  }
  .bars { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .meter {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
  }
  .meter-top { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px; font-weight: 600; }
  .track { height: 9px; border-radius: 999px; background: #070a12; overflow: hidden; border: 1px solid rgba(148,163,184,.18); }
  .fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #38bdf8, #a78bfa); transition: width .2s; }
  .fill.demon { background: linear-gradient(90deg, #fb7185, #f97316); }
  .section-title { font-size: 11.5px; color: var(--muted); font-weight: 700; margin-bottom: 6px; letter-spacing: .2px; }
  .glasses { display: grid; grid-template-columns: repeat(3, 1fr); gap: 9px; }
  .glass {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px;
    display: flex; flex-direction: column; gap: 5px; font-size: 12px; transition: border-color .15s;
  }
  .glass.selected { border-color: var(--ok); box-shadow: 0 0 0 1px rgba(52,211,153,.35) inset; }
  .glass .slot { font-weight: 700; color: #fff; font-size: 12.5px; display: flex; justify-content: space-between; }
  .glass .drink-name { font-weight: 600; color: #f8fafc; }
  .glass .god-line {
    margin-top: 3px; padding: 4px 6px; border-radius: 6px; font-size: 11px;
    background: rgba(244,63,94,.14); border: 1px solid rgba(251,113,133,.35); color: #fecdd3;
  }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    padding: 4px 9px; border-radius: 7px; font-size: 12px;
    background: var(--panel-2); border: 1px solid var(--border); color: var(--text);
  }
  .chip.action { border-color: rgba(56,189,248,.4); background: rgba(14,165,233,.12); color: #bae6fd; }
  .chip.danger { border-color: rgba(251,113,133,.5); background: rgba(244,63,94,.14); color: #fecdd3; }
  .chip.dim { opacity: .5; }
  .chip.spot { font-size: 11.5px; color: #cbd5e1; }
  .chip.spot.done { opacity: .45; text-decoration: line-through; }
  .chip.ev { font-family: var(--mono); font-size: 11px; color: #cbd5e1; white-space: nowrap; padding: 2px 8px; flex-shrink: 0; }
  .dialogue-box {
    padding: 11px 13px; border-radius: 10px; background: rgba(12,18,32,.92); border: 1px solid rgba(192,132,252,.35);
    white-space: pre-wrap; font-size: 13.5px; line-height: 1.55;
  }

  .json-drawer {
    display: none; flex-direction: column;
    position: absolute; left: 8px; right: 8px; bottom: 8px; height: min(50%, 260px);
    background: rgba(6, 9, 15, 0.98);
    border: 1px solid var(--border-strong); border-radius: 9px;
    box-shadow: 0 -8px 28px rgba(0, 0, 0, 0.55); z-index: 20; overflow: hidden;
  }
  .json-drawer.open { display: flex; }
  .json-drawer-hd {
    display: flex; align-items: center; gap: 8px; padding: 6px 10px;
    border-bottom: 1px solid var(--border); background: rgba(13,18,28,.9);
    font-size: 11.5px; font-family: var(--mono); color: var(--muted); flex-shrink: 0;
  }
  .json-drawer-hd span { margin-right: auto; font-weight: 600; color: #cbd5e1; }
  .json-drawer pre {
    margin: 0; padding: 10px; flex: 1; min-height: 0; overflow: auto;
    font-family: var(--mono); font-size: 11px; line-height: 1.45; color: #94a3b8;
  }

  .replay-bar {
    display: none; flex-wrap: wrap; align-items: center; gap: 8px;
    padding: 8px 10px; border-radius: 9px; background: #0c1220; border: 1px solid rgba(251,191,36,.45);
    font-size: 12px; flex-shrink: 0;
  }
  .replay-bar.active { display: flex; }
  .replay-bar input[type=range] { flex: 1; min-width: 140px; accent-color: var(--warn); }
  .replay-bar select {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 6px; font-size: 11.5px; font-family: var(--mono);
  }
  .replay-note {
    width: 100%; font-size: 11.5px; color: #fde68a; background: rgba(245,158,11,.08);
    border: 1px solid rgba(251,191,36,.25); border-radius: 6px; padding: 5px 8px;
    display: none; white-space: pre-wrap;
  }

  .events-bar {
    display: flex; align-items: center; gap: 8px;
    height: 34px; min-height: 34px; flex-shrink: 0;
    padding: 0 8px 0 10px; border-radius: 8px; background: rgba(6,8,13,.85); border: 1px solid var(--border);
    overflow: hidden;
  }
  .events-bar .ev-label { font-size: 11px; color: var(--muted); font-weight: 700; white-space: nowrap; flex-shrink: 0; }
  .events-bar .ev-list {
    display: flex; align-items: center; gap: 6px; flex-wrap: nowrap;
    overflow-x: auto; overflow-y: hidden; flex: 1; min-width: 0; scrollbar-width: none;
  }
  .events-bar .ev-list::-webkit-scrollbar { display: none; }
  .events-bar .ev-empty { font-size: 11px; color: #4f5f7a; font-family: var(--mono); white-space: nowrap; }

  .ctrl-box {
    padding: 10px 12px; border-bottom: 1px solid var(--border); background: rgba(6,8,13,.55);
    display: flex; flex-direction: column; gap: 8px; flex-shrink: 0;
  }
  .ctrl-row { display: flex; gap: 6px; align-items: center; flex-wrap: nowrap; }
  .ctrl-row input[type=text] {
    flex: 1; min-width: 100px; padding: 6px 10px; border-radius: 7px;
    background: rgba(6,8,13,.9); border: 1px solid var(--border-strong); color: var(--text); font-size: 12px;
    outline: none; transition: border-color .15s;
  }
  .ctrl-row input[type=text]:focus { border-color: var(--accent); }
  label.chk {
    display: inline-flex; align-items: center; gap: 4px; font-size: 11px; color: var(--muted);
    cursor: pointer; white-space: nowrap; padding: 4px 7px; border-radius: 6px;
    border: 1px solid var(--border); background: var(--panel-2);
  }
  .feed { flex: 1; overflow: auto; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; min-height: 0; }
  .feed:empty::before {
    content: "等待 AI 思考与操作流…";
    display: block; text-align: center; color: #4f5f7a; font-size: 12px;
    padding: 36px 12px; font-family: var(--mono);
  }
  .item {
    padding: 9px 11px; border-radius: 9px; background: var(--panel-2); border: 1px solid var(--border);
    font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-word;
    transition: border-color .15s;
  }
  .item:hover { border-color: var(--border-strong); }
  .item.thought { border-left: 3px solid var(--violet); }
  .item.action { border-left: 3px solid var(--info); }
  .item.directive { border-left: 3px solid var(--warn); background: rgba(245,158,11,.08); }
  .item .meta { font-size: 10.5px; color: var(--muted); margin-bottom: 4px; font-family: var(--mono); }
  .item .exec-line { font-size: 12.5px; font-weight: 700; color: #ecfdf5; margin-bottom: 4px; }
  .item .exec-tag {
    display: inline-block; font-size: 10px; font-weight: 700; padding: 1px 5px; margin-right: 6px;
    border-radius: 4px; background: rgba(52,211,153,.2); color: #6ee7b7; border: 1px solid rgba(52,211,153,.4);
    vertical-align: 1px;
  }
  .item .intent-line { font-size: 12px; font-weight: 600; color: #e0f2fe; margin-bottom: 3px; }
  .item .intent-line.same-intent { font-size: 11px; font-weight: 400; color: var(--muted); opacity: .78; }
  .item .intent-tag {
    display: inline-block; font-size: 10px; font-weight: 700; padding: 1px 5px; margin-right: 6px;
    border-radius: 4px; background: rgba(56,189,248,.18); color: #7dd3fc; border: 1px solid rgba(56,189,248,.35);
    vertical-align: 1px;
  }
  .item .intent-line.same-intent .intent-tag {
    background: rgba(148,163,184,.12); color: var(--muted); border-color: rgba(148,163,184,.25);
  }
  .item .thought-body { font-size: 12px; color: #cbd5e1; }
  .item .thought-tag {
    display: inline-block; font-size: 10px; font-weight: 700; padding: 1px 5px; margin-right: 6px;
    border-radius: 4px; background: rgba(167,139,250,.18); color: #ddd6fe; border: 1px solid rgba(167,139,250,.35);
    vertical-align: 1px;
  }
  .item.outcome-fail { border-left: 3px solid var(--rose); background: rgba(244,63,94,.08); }
  .item.outcome-warn { border-left: 3px solid var(--warn); background: rgba(245,158,11,.06); }
  .item .result-line { font-size: 12px; margin-top: 5px; padding-top: 5px; border-top: 1px dashed rgba(148,163,184,.22); color: #d1fae5; }
  .item .result-line.warn { color: #fde68a; }
  .item .result-line.fail { color: #fecdd3; font-weight: 600; }
  .item .result-tag {
    display: inline-block; font-size: 10px; font-weight: 700; padding: 1px 5px; margin-right: 6px;
    border-radius: 4px; vertical-align: 1px;
    background: rgba(52,211,153,.18); color: #6ee7b7; border: 1px solid rgba(52,211,153,.38);
  }
  .item .result-line.warn .result-tag {
    background: rgba(251,191,36,.18); color: #fde68a; border-color: rgba(251,191,36,.4);
  }
  .item .result-line.fail .result-tag {
    background: rgba(244,63,94,.24); color: #fda4af; border-color: rgba(251,113,133,.55);
  }

  .modal-backdrop {
    display: none; position: fixed; inset: 0; z-index: 60;
    background: rgba(3, 5, 10, 0.82);
    align-items: center; justify-content: center; padding: 16px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: min(680px, 100%); max-height: calc(100vh - 32px);
    background: var(--panel); border: 1px solid var(--border-strong); border-radius: 14px;
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.65);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .modal-hd {
    display: flex; align-items: center; gap: 10px; padding: 12px 16px;
    border-bottom: 1px solid var(--border); background: rgba(6,8,13,.65);
  }
  .modal-hd h2 { margin: 0; font-size: 14px; margin-right: auto; letter-spacing: .2px; }
  .modal-bd {
    padding: 14px 16px; display: flex; flex-direction: column; gap: 12px;
    overflow-y: auto; min-height: 0;
  }
  .modal-status { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .modal-field { display: flex; flex-direction: column; gap: 5px; }
  .modal-field label { font-size: 11px; color: var(--muted); font-weight: 700; }
  .modal-row { display: flex; align-items: center; gap: 6px; }
  .modal-row input[type=text],
  .modal-row input[type=password],
  .modal-row select {
    flex: 1; min-width: 0; padding: 6px 10px; border-radius: 7px;
    background: rgba(6,8,13,.9); border: 1px solid var(--border-strong); color: var(--text);
    font-family: var(--mono); font-size: 12px; outline: none;
  }
  .modal-row input[type=text]:focus,
  .modal-row input[type=password]:focus,
  .modal-row select:focus { border-color: var(--accent); }
  .modal-grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .direct-pane { display: none; flex-direction: column; gap: 10px; }
  .direct-pane.active { display: flex; }
  .mcp-pane { display: none; flex-direction: column; gap: 10px; }
  .mcp-pane.active { display: flex; }
  .driver-stat {
    padding: 8px 10px; border-radius: 8px; background: rgba(6,8,13,.75); border: 1px solid var(--border);
    font-family: var(--mono); font-size: 11.5px; color: #cbd5e1;
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  }
  .driver-err {
    font-size: 11.5px; color: #fda4af; background: rgba(244,63,94,.12);
    border: 1px solid rgba(251,113,133,.35); border-radius: 7px; padding: 6px 10px;
    display: none; white-space: pre-wrap; word-break: break-word;
  }
  .modal-tabs {
    display: flex; gap: 4px; padding: 3px; border-radius: 8px;
    background: rgba(6,8,13,.7); border: 1px solid var(--border);
  }
  .modal-tabs button.tab {
    flex: 1; cursor: pointer; border: none; background: transparent; color: var(--muted);
    padding: 5px 8px; border-radius: 6px; font-size: 11.5px; font-weight: 600; transition: .15s;
  }
  .modal-tabs button.tab:hover { color: var(--text); background: rgba(148,163,184,.08); }
  .modal-tabs button.tab.active { background: rgba(192,132,252,.2); color: #e9d5ff; }
  .modal-code {
    position: relative; background: #05070c; border: 1px solid var(--border-strong);
    border-radius: 9px; overflow: hidden; display: flex; flex-direction: column;
  }
  .modal-code pre {
    margin: 0; padding: 12px; font-family: var(--mono); font-size: 11.5px; line-height: 1.5;
    color: #dbeafe; overflow: auto; max-height: 240px; white-space: pre;
  }
  .modal-ft {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    font-size: 11px; color: var(--muted);
  }

  @media (max-width: 1220px) {
    main.compare-active { grid-template-columns: 1fr; overflow: auto; }
  }
  @media (max-width: 1020px) {
    main { grid-template-columns: 1fr; overflow: auto; }
    body { height: auto; min-height: 100vh; overflow: auto; }
    .compare-stage.mode-split { grid-template-columns: 1fr; }
    .glasses { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">酒</div>
    <div>
      <h1>酒鬼女神的酒诡 — GameJack 旁观与人类指挥台</h1>
      <small>UE5 纯语义实时观战（Information Parity · 零图像）</small>
    </div>
  </div>
  <span class="badge" id="connBadge">连接中…</span>
  <span class="badge ok" id="pauseBadge">AI 运行中</span>
  <button class="btn primary" id="btnConnectAi" onclick="openAiModal()">接入 AI</button>
  <div class="btn-group">
    <span class="grp-lbl">视角</span>
    <button class="btn active" id="tabPublic" onclick="switchView('public')">AI 视角</button>
    <button class="btn" id="tabGod" onclick="switchView('omniscient')">上帝视角</button>
  </div>
  <div class="btn-group">
    <span class="grp-lbl">视图</span>
    <button class="btn" id="btnCapture" onclick="toggleHumanCapture()">同屏对比</button>
  </div>
  <div class="btn-group">
    <span class="grp-lbl">回放</span>
    <button class="btn" id="btnReplayToggle" onclick="toggleReplayMode()">时间轴</button>
    <button class="btn" onclick="document.getElementById('replayFileInput').click()">导入</button>
    <input type="file" id="replayFileInput" accept=".json,.jsonl" style="display:none" onchange="importReplayFile(this)">
    <button class="btn" onclick="location.href='/export-replay'">导出</button>
  </div>
</header>

<main>
  <section class="card">
    <div class="card-hd">
      <span>当前语义画面</span>
      <span class="sub" id="frameMeta">frame - · mode -</span>
    </div>
    <div class="card-body">
      <div class="status-strip">
        <span class="kv"><span class="k">模式</span><span class="v" id="stMode">-</span></span>
        <span class="kv"><span class="k">回合</span><span class="v" id="stTurn">-</span></span>
        <span class="kv"><span class="k">金币</span><span class="v" id="stGold">-</span></span>
        <span class="kv"><span class="k">视角</span><span class="v" id="stView">AI 视角</span></span>
        <span class="badge info" id="stFlag" style="display:none;margin-left:auto"></span>
      </div>

      <div class="stage-wrap">
        <div class="compare-stage" id="compareStage">
          <div class="pane human-pane" id="humanPane">
            <div class="pane-label"><span>人类视角 · 游戏窗口实时采集</span><span>仅浏览器本地渲染 · 零像素传给 AI</span></div>
            <div class="human-video-box"><video id="humanVideo" autoplay playsinline muted></video></div>
          </div>

          <div class="pane ai-pane" id="aiPane">
            <div class="pane-label"><span>AI 纯语义视角</span><span id="aiPaneMeta">Information Parity</span></div>
            <div class="semantic-scroll">
              <div class="summary-bar" id="summaryText">等待连接游戏服务…（点击右上角「接入 AI」可启动游戏、管理 Mod 或直连模型）</div>

              <div class="bars" id="barsArea" style="display:none">
                <div class="meter">
                  <div class="meter-top"><span>人类玩家</span><span id="pAlc">-</span></div>
                  <div class="track"><div class="fill" id="pBar" style="width:0%"></div></div>
                </div>
                <div class="meter">
                  <div class="meter-top"><span>恶魔酒保</span><span id="bAlc">-</span></div>
                  <div class="track"><div class="fill demon" id="bBar" style="width:0%"></div></div>
                </div>
              </div>

              <div id="glassesArea" style="display:none">
                <div class="section-title">桌面酒杯</div>
                <div class="glasses" id="glassesGrid"></div>
              </div>

              <div id="handArea" style="display:none">
                <div class="section-title">手牌（酒诡卡）</div>
                <div class="chips" id="handList"></div>
              </div>

              <div id="dialogueArea" style="display:none">
                <div class="section-title">剧情 / 对话</div>
                <div class="dialogue-box" id="dialogueText"></div>
              </div>

              <div id="uiArea" style="display:none">
                <div class="section-title" id="uiTitle">界面按钮</div>
                <div class="chips" id="uiButtons"></div>
              </div>

              <div id="searchArea" style="display:none">
                <div class="section-title" id="searchTitle">3D 酒吧探索地点</div>
                <div class="chips" id="searchSpots"></div>
              </div>

              <div id="actionsArea">
                <div class="section-title">当前可执行动作</div>
                <div class="chips" id="actionsList"><span class="chip">暂无</span></div>
              </div>
            </div>
          </div>
        </div>

        <div class="json-drawer" id="rawJsonDrawer">
          <div class="json-drawer-hd">
            <span>semantic_frame JSON</span>
            <button class="btn" onclick="copyRawJson()" id="btnCopyJson">复制</button>
            <button class="btn" onclick="toggleRawJson(false)">关闭</button>
          </div>
          <pre id="rawJson">{}</pre>
        </div>
      </div>

      <div class="replay-bar" id="replayBar">
        <span class="badge warn" id="replayBadge">回放模式</span>
        <button class="btn" onclick="seekReplay(0)" title="首帧">⏮</button>
        <button class="btn" onclick="stepReplay(-1)" title="上一帧 (←)">◀</button>
        <button class="btn primary" id="btnReplayPlay" onclick="toggleReplayPlay()" title="播放/暂停 (Space)">▶ 播放</button>
        <button class="btn" onclick="stepReplay(1)" title="下一帧 (→)">▶</button>
        <button class="btn" onclick="seekReplay(replayFrames.length - 1)" title="末帧">⏭</button>
        <select id="replaySpeed" onchange="restartReplayTimerIfPlaying()">
          <option value="0.5">0.5x</option>
          <option value="1" selected>1x</option>
          <option value="2">2x</option>
          <option value="4">4x</option>
        </select>
        <input type="range" id="replaySlider" min="0" max="0" value="0" oninput="seekReplay(Number(this.value))">
        <span class="kv" id="replayInfo">0 / 0</span>
        <button class="btn resume" onclick="exitReplayMode()">返回实时</button>
        <div class="replay-note" id="replayNote"></div>
      </div>

      <div id="eventsArea" class="events-bar">
        <span class="ev-label">增量事件</span>
        <div class="ev-list" id="eventsList"><span class="ev-empty">本帧无增量事件</span></div>
        <button class="btn" id="btnRawJson" onclick="toggleRawJson()" style="padding:2px 8px;font-size:11px;font-family:var(--mono)">JSON</button>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="card-hd">
      <span>AI 思考流 &amp; 人类指挥</span>
      <span class="sub" id="dirMeta">持久指令 0 条</span>
    </div>
    <div class="ctrl-box">
      <div class="ctrl-row">
        <button class="btn danger" id="btnPause" onclick="togglePause()">暂停 AI</button>
        <button class="btn" onclick="clearDirectives()">清空指令</button>
      </div>
      <div class="ctrl-row">
        <input type="text" id="dirInput" placeholder="给 AI 发一句指令（例如：先点新游戏选普通难度）" onkeydown="if(event.key==='Enter')sendDirective()">
        <label class="chk"><input type="checkbox" id="dirPersist"> 持久</label>
        <button class="btn primary" onclick="sendDirective()">发送</button>
      </div>
    </div>
    <div class="feed" id="feed"></div>
  </section>
</main>

<div class="modal-backdrop" id="aiModal" onclick="if(event.target===this)closeAiModal()">
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="aiModalTitle">
    <div class="modal-hd">
      <h2 id="aiModalTitle">接入 AI（API Key 直玩 / MCP 配置）</h2>
      <button class="btn" onclick="refreshAiConfig()">刷新状态</button>
      <button class="btn" onclick="closeAiModal()">关闭</button>
    </div>
    <div class="modal-bd">
      <div class="modal-status">
        <span class="badge" id="aiGameStatus">游戏 WS 检测中…</span>
        <span class="badge" id="aiGwStatus">MCP 网关检测中…</span>
        <span class="badge info" id="aiTokStatus">Token 读取中…</span>
        <span class="badge" id="aiModStatus">Mod 检测中…</span>
      </div>
      <div class="modal-row" style="justify-content:flex-end">
        <span id="aiGameDirHint" style="margin-right:auto;font-size:11px;color:var(--muted);font-family:var(--mono);overflow:hidden;text-overflow:ellipsis;white-space:nowrap"></span>
        <button class="btn primary" id="btnLaunchGame" onclick="modAction('/mod/launch', 'btnLaunchGame')">启动游戏</button>
        <button class="btn" id="btnInstallMod" onclick="modAction('/mod/install', 'btnInstallMod')">安装 Mod</button>
        <button class="btn" id="btnUninstallMod" onclick="modAction('/mod/uninstall', 'btnUninstallMod')">卸载 Mod</button>
      </div>
      <div class="modal-tabs">
        <button class="tab active" id="tabDirect" onclick="selectAiTab('direct')">API Key 直玩</button>
        <button class="tab" id="tabHttp" onclick="selectAiTab('http')">HTTP JSON</button>
        <button class="tab" id="tabCodex" onclick="selectAiTab('codex')">Codex TOML</button>
        <button class="tab" id="tabStdio" onclick="selectAiTab('stdio')">stdio JSON</button>
        <button class="tab" id="tabPrompt" onclick="selectAiTab('prompt')">Prompt</button>
      </div>

      <div class="direct-pane active" id="directAiPane">
        <div class="driver-stat">
          <span class="badge" id="aiDriverBadge">未启动</span>
          <span id="aiDriverStats">轮次 0 · 输入 0 tok · 输出 0 tok</span>
        </div>
        <div class="driver-err" id="aiDriverErr"></div>
        <div class="modal-grid2">
          <div class="modal-field">
            <label for="aiPreset">模型厂商预设</label>
            <div class="modal-row">
              <select id="aiPreset" onchange="onAiPresetChange()">
                <option value="deepseek">DeepSeek</option>
                <option value="openai">OpenAI</option>
                <option value="gemini">Google Gemini</option>
                <option value="anthropic">Anthropic Claude</option>
                <option value="openrouter">OpenRouter</option>
                <option value="custom">自定义 OpenAI 兼容</option>
              </select>
            </div>
          </div>
          <div class="modal-field">
            <label for="aiApiType">接口协议</label>
            <div class="modal-row">
              <select id="aiApiType">
                <option value="openai">OpenAI 兼容 (/chat/completions)</option>
                <option value="anthropic">Anthropic (/v1/messages)</option>
              </select>
            </div>
          </div>
        </div>
        <div class="modal-grid2">
          <div class="modal-field">
            <label for="aiBaseUrl">Base URL</label>
            <div class="modal-row">
              <input type="text" id="aiBaseUrl" placeholder="https://api.deepseek.com/v1">
            </div>
          </div>
          <div class="modal-field">
            <label for="aiModel">模型名 (Model)</label>
            <div class="modal-row">
              <input type="text" id="aiModel" list="aiModelList" placeholder="deepseek-chat">
              <datalist id="aiModelList"></datalist>
            </div>
          </div>
        </div>
        <div class="modal-field">
          <label for="aiApiKey">API Key（仅保存在当前进程内存，不写盘、不入 Git/回放）</label>
          <div class="modal-row">
            <input type="password" id="aiApiKey" placeholder="sk-..." autocomplete="off">
            <button class="btn" id="btnToggleApiKey" onclick="toggleAiApiKey()">显示</button>
          </div>
        </div>
        <details id="aiAdvDetails" style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;background:rgba(15,23,42,.35)">
          <summary style="cursor:pointer;font-size:12px;font-weight:600;color:var(--muted);user-select:none">高级设置（协议容错 / 高危保护 / AI 性格与观战节奏）</summary>
          <div style="display:flex;flex-direction:column;gap:8px;margin-top:10px">
            <div class="modal-grid2">
              <div class="modal-field">
                <label for="srvErrRecovery">错误恢复模式（下次入座生效）</label>
                <div class="modal-row">
                  <select id="srvErrRecovery" onchange="saveServerOptions()">
                    <option value="legal_list">容错 · 附合法动作表（默认）</option>
                    <option value="stop">严格 · 出错即停</option>
                    <option value="silent">硬核 · 仅返回错误码</option>
                  </select>
                </div>
              </div>
              <div class="modal-field">
                <label>安全保护（对所有 AI 生效）</label>
                <div class="modal-row" style="height:32px;align-items:center">
                  <label class="chk" style="font-size:12px"><input type="checkbox" id="srvDestructiveGuard" checked onchange="saveServerOptions()"> 高危菜单保护（拦截删除存档等）</label>
                </div>
              </div>
            </div>
            <div class="modal-grid2">
              <div class="modal-field">
                <label for="aiPersona">AI 性格预设</label>
                <div class="modal-row">
                  <select id="aiPersona" onchange="onAiPersonaChange()">
                    <option value="default">标准策略（默认）</option>
                    <option value="cautious">稳健算概率</option>
                    <option value="aggressive">激进豪赌</option>
                    <option value="commentator">戏精解说</option>
                  </select>
                </div>
              </div>
              <div class="modal-field">
                <label for="aiStepDelay">出招节奏 / 记忆轮数</label>
                <div class="modal-row">
                  <select id="aiStepDelay" title="每步出招间隔">
                    <option value="0.15">极速 (0.15s)</option>
                    <option value="1.0">正常观战 (1.0s)</option>
                    <option value="2.5">慢放录屏 (2.5s)</option>
                  </select>
                  <select id="aiHistoryTurns" title="上下文记忆轮数">
                    <option value="4">记 4 轮</option>
                    <option value="8" selected>记 8 轮</option>
                    <option value="16">记 16 轮</option>
                  </select>
                </div>
              </div>
            </div>
            <div class="modal-field">
              <label for="aiSystemPrompt">自定义系统提示词（留空则沿用上方性格预设）</label>
              <textarea id="aiSystemPrompt" rows="2" placeholder="可选：自定义 AI 性格、解说口吻或策略偏好…" style="width:100%;resize:vertical;background:#090d16;color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;font-family:inherit"></textarea>
            </div>
            <div id="srvOptHint" style="font-size:11px;color:var(--muted);min-height:14px"></div>
          </div>
        </details>
        <div class="modal-ft">
          <span>直连游戏 WebSocket，右侧实时显示思考流/Token，支持网页暂停与人类指令。</span>
          <div style="display:flex;gap:6px;flex-shrink:0">
            <button class="btn danger" id="btnStopBuiltinAi" onclick="stopBuiltinAi()" style="display:none">停止 AI</button>
            <button class="btn primary" id="btnStartBuiltinAi" onclick="startBuiltinAi()">启动内置 AI</button>
          </div>
        </div>
      </div>

      <div class="mcp-pane" id="mcpAiPane">
        <div class="modal-field">
          <label for="aiMcpUrl">MCP HTTP 端点（远程访问可填 Funnel / 反代域名，自动保存）</label>
          <div class="modal-row">
            <input type="text" id="aiMcpUrl" placeholder="http://127.0.0.1:8781/mcp" oninput="onAiMcpUrlInput()">
            <button class="btn" onclick="resetAiMcpUrl()">恢复默认</button>
          </div>
        </div>
        <div class="modal-field">
          <label for="aiTokenVal">Bearer Token（仅本机回环可读，请勿公开分享）</label>
          <div class="modal-row">
            <input type="text" id="aiTokenVal" readonly value="">
            <button class="btn" id="btnToggleToken" onclick="toggleAiToken()">显示</button>
            <button class="btn" id="btnCopyToken" onclick="copyAiToken()">复制 Token</button>
          </div>
        </div>
        <div class="modal-code">
          <pre id="aiConfigCode"></pre>
        </div>
        <div class="modal-ft">
          <span id="aiConfigHint">粘贴到 Claude Desktop / Cursor / Codex / 自定义 MCP 连接器后即可直接游玩。</span>
          <button class="btn primary" id="btnCopyConfig" onclick="copyAiConfig()">复制当前配置</button>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
let isPaused = false;
let currentView = 'public';
let persistCount = 0;
let lastIntent = '';
let humanStream = null;
let lastRenderedFrame = null;
let liveLatestFrame = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function updateCompareUI() {
  const active = !!humanStream;
  document.querySelector('main').classList.toggle('compare-active', active);
  document.getElementById('compareStage').classList.toggle('mode-split', active);
  const btn = document.getElementById('btnCapture');
  if (active) {
    btn.textContent = '停止对比';
    btn.className = 'btn danger';
  } else {
    btn.textContent = '同屏对比';
    btn.className = 'btn';
  }
}

function stopHumanCapture() {
  if (humanStream) {
    for (const t of humanStream.getTracks()) t.stop();
    humanStream = null;
  }
  const vid = document.getElementById('humanVideo');
  if (vid) vid.srcObject = null;
  updateCompareUI();
}

async function toggleHumanCapture() {
  if (humanStream) {
    stopHumanCapture();
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
    addFeed('directive', '浏览器提示', '当前浏览器不支持窗口采集（请使用 Chrome / Edge 打开本机页面）。');
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getDisplayMedia({
      video: { frameRate: 30, cursor: 'never' },
      audio: false,
    });
    humanStream = stream;
    document.getElementById('humanVideo').srcObject = stream;
    const [track] = stream.getVideoTracks();
    if (track) track.addEventListener('ended', stopHumanCapture);
    updateCompareUI();
  } catch (err) {
    if (err && err.name !== 'NotAllowedError') {
      addFeed('directive', '采集失败', String(err));
    }
  }
}

function formatExecution(act, params) {
  if (!act) return '';
  const p = (params && typeof params === 'object') ? params : {};
  const labels = {
    gamejack_join: `加入游戏席位 (${p.name || 'AI'})`,
    builtin_joined: '内置 AI 入座',
    click_nav: p.button_index != null ? `点击按钮 #${p.button_index}` : '点击界面按钮',
    dialogue_next: '推进对话',
    board_accept: '锁定当前酒组合',
    board_reroll: '重随酒组合',
    select_glass: p.slot ? `选杯：${p.slot}` : '选杯',
    use_trick: p.index != null ? `使用酒诡卡 #${p.index}` : '使用酒诡卡',
    cancel_trick: '取消酒诡目标选择',
    skip_trick: '跳过酒诡卡',
    toggle_discard: p.index != null ? `勾选/取消弃牌 #${p.index}` : '勾选/取消弃牌',
    confirm_discard: '确认弃牌',
    search_interact: p.spot ? `调查：${p.spot}` : '调查地点',
    ui_back: '返回 / 关闭界面',
    open_game_menu: '打开菜单',
    wait: '等待',
  };
  if (labels[act]) return labels[act];
  const extra = Object.keys(p).length ? ' ' + JSON.stringify(p) : '';
  return `${act}${extra}`;
}

function addFeed(cls, meta, body, intent = '', execText = '', sameIntent = false, outcome = null) {
  const feed = document.getElementById('feed');
  const div = document.createElement('div');
  const outStatus = (outcome && outcome.status) ? outcome.status : '';
  const extraCls = outStatus === 'fail' ? ' outcome-fail' : (outStatus === 'warn' ? ' outcome-warn' : '');
  div.className = 'item ' + cls + extraCls;
  let html = `<div class="meta">${esc(meta)}</div>`;
  if (execText) {
    html += `<div class="exec-line"><span class="exec-tag">计划执行</span>${esc(execText)}</div>`;
  }
  if (intent) {
    const iCls = sameIntent ? 'intent-line same-intent' : 'intent-line';
    const iTag = sameIntent ? '同上意图' : '意图';
    html += `<div class="${iCls}"><span class="intent-tag">${iTag}</span>${esc(intent)}</div>`;
  }
  if (body) {
    const bodyPrefix = (intent || execText) ? `<span class="thought-tag">预期思考</span>` : '';
    html += `<div class="thought-body">${bodyPrefix}${esc(body)}</div>`;
  }
  if (outcome && outcome.summary) {
    const rCls = outStatus === 'fail' ? 'result-line fail' : (outStatus === 'warn' ? 'result-line warn' : 'result-line');
    const rTag = outStatus === 'fail' ? '失败/空挥' : (outStatus === 'warn' ? '实际(偏差)' : '实际结果');
    html += `<div class="${rCls}"><span class="result-tag">${rTag}</span>${esc(outcome.summary)}</div>`;
  }
  div.innerHTML = html;
  feed.prepend(div);
  while (feed.children.length > 60) feed.removeChild(feed.lastChild);
}

async function switchView(mode) {
  await fetch('/view', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({view: mode})
  });
}

function renderViewTabs(mode) {
  currentView = mode;
  document.getElementById('tabPublic').classList.toggle('active', mode !== 'omniscient');
  document.getElementById('tabGod').classList.toggle('god-active', mode === 'omniscient');
  document.getElementById('stView').textContent = mode === 'omniscient' ? '上帝视角' : 'AI 视角';
}

async function togglePause() {
  await fetch('/pause', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({paused: !isPaused})
  });
}

function renderPause(p) {
  isPaused = !!p;
  const badge = document.getElementById('pauseBadge');
  const btn = document.getElementById('btnPause');
  if (isPaused) {
    badge.textContent = '已暂停 AI';
    badge.className = 'badge warn';
    btn.textContent = '继续 AI';
    btn.className = 'btn resume';
  } else {
    badge.textContent = 'AI 运行中';
    badge.className = 'badge ok';
    btn.textContent = '暂停 AI';
    btn.className = 'btn danger';
  }
}

async function sendDirective() {
  const inp = document.getElementById('dirInput');
  const text = inp.value.trim();
  if (!text) return;
  const persistent = document.getElementById('dirPersist').checked;
  const res = await fetch('/directive', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({text, persistent})
  });
  if (res.ok) inp.value = '';
}

async function clearDirectives() {
  await fetch('/directive', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({clear: true})
  });
  persistCount = 0;
  document.getElementById('dirMeta').textContent = '持久指令 0 条';
  addFeed('directive', '系统', '已清空人类指令');
}

function renderFrame(f) {
  lastRenderedFrame = f;
  const w = f.world || {};
  const sp = (f.self || {}).public || {};
  const spr = (f.self || {}).private || {};
  const opp = (w.opponents || [])[0] || {};
  const mode = w.mode || '-';
  const viewLabel = f.spectator_view === 'omniscient' ? '上帝视角' : 'AI 视角';

  document.getElementById('frameMeta').textContent = `frame ${f.frame_id ?? '-'} · mode ${mode} · ${viewLabel}`;
  document.getElementById('stMode').textContent = mode;
  document.getElementById('stTurn').textContent = w.turn != null ? `T${w.turn}` : '-';
  document.getElementById('stGold').textContent = w.coins != null ? `${w.coins}` : (sp.gold != null ? `${sp.gold}` : '-');
  document.getElementById('stView').textContent = viewLabel;

  const flagEl = document.getElementById('stFlag');
  const flags = [];
  if (w.dialogue && w.dialogue.visible) flags.push('对话中');
  if (mode === 'trick_target') flags.push('酒诡选目标');
  if (mode === 'search_mode') flags.push('3D 探索');
  if (sp.busted) flags.push('人类醉倒');
  if (opp.busted) flags.push('恶魔醉倒');
  if (flags.length) {
    flagEl.style.display = 'inline-flex';
    flagEl.textContent = flags.join(' · ');
  } else {
    flagEl.style.display = 'none';
  }

  document.getElementById('summaryText').textContent = f.summary_text || '';
  const rawDrawer = document.getElementById('rawJsonDrawer');
  if (rawDrawer && rawDrawer.classList.contains('open')) {
    document.getElementById('rawJson').textContent = JSON.stringify(f, null, 2);
  }

  const hasStats = (sp.alcohol_max || 0) > 0 || (opp.alcohol_max || 0) > 0;
  document.getElementById('barsArea').style.display = hasStats ? 'grid' : 'none';
  if (hasStats) {
    const pm = sp.alcohol_max || 1, pa = sp.alcohol || 0;
    const bm = opp.alcohol_max || 1, ba = opp.alcohol || 0;
    document.getElementById('pAlc').textContent = `${pa} / ${pm}${sp.busted ? ' (醉倒!)' : ''}`;
    document.getElementById('bAlc').textContent = `${ba} / ${bm}${opp.busted ? ' (醉倒!)' : ''}`;
    document.getElementById('pBar').style.width = Math.min(100, Math.round(pa * 100 / pm)) + '%';
    document.getElementById('bBar').style.width = Math.min(100, Math.round(ba * 100 / bm)) + '%';
  }

  const glasses = Array.isArray(w.glasses) ? w.glasses : [];
  const godGlasses = (f.god_view && Array.isArray(f.god_view.glasses)) ? f.god_view.glasses : [];
  const godBySlot = Object.fromEntries(godGlasses.map(g => [g.slot, g]));
  document.getElementById('glassesArea').style.display = glasses.length ? 'block' : 'none';
  document.getElementById('glassesGrid').innerHTML = glasses.map(g => {
    const d = g.drink;
    const god = godBySlot[g.slot];
    const godHtml = (god && god.true_drink)
      ? `<div class="god-line">上帝真酒: ${esc(god.true_drink.name)} (${esc(god.true_drink.alcohol)}度)</div>`
      : '';
    return `<div class="glass ${g.selected_by && g.selected_by !== 'none' ? 'selected' : ''}">
      <div class="slot"><span>${esc(g.slot)}</span><span>${g.multiplier && g.multiplier !== 1 ? '×' + esc(g.multiplier) : ''}</span></div>
      <div class="drink-name">${!g.present ? '空杯' : (g.known && d ? `${esc(d.name)} (${esc(d.alcohol)}度)` : '未知暗杯')}</div>
      <div style="color:var(--muted);font-size:11px">选择者: ${esc(g.selected_by || 'none')}</div>
      ${godHtml}
    </div>`;
  }).join('');

  const hand = Array.isArray(spr.hand) ? spr.hand : [];
  document.getElementById('handArea').style.display = hand.length ? 'block' : 'none';
  document.getElementById('handList').innerHTML = hand.map(c => {
    const tags = [];
    if (c.sealed) tags.push('封印');
    if (c.can_use === false) tags.push(c.required_alcohol != null ? `需酒精度≥${c.required_alcohol}` : '暂不可用');
    if (c.discard_selected) tags.push('已选弃');
    const cls = c.discard_selected ? 'chip danger' : ((c.sealed || c.can_use === false) ? 'chip dim' : 'chip');
    const tip = c.description ? ` title="${esc(c.description)}"` : '';
    return `<span class="${cls}"${tip}>${esc(c.index)}: ${esc(c.name)}${tags.length ? ' [' + esc(tags.join('·')) + ']' : ''}</span>`;
  }).join('');

  const dlg = w.dialogue || {};
  const hasDlg = dlg.visible && dlg.text;
  document.getElementById('dialogueArea').style.display = hasDlg ? 'block' : 'none';
  if (hasDlg) document.getElementById('dialogueText').textContent = dlg.text;

  const ui = w.ui;
  const btns = (ui && Array.isArray(ui.buttons)) ? ui.buttons : [];
  document.getElementById('uiArea').style.display = ui ? 'block' : 'none';
  if (ui) {
    document.getElementById('uiTitle').textContent = `界面控件 (${ui.kind || ui.class_name || mode})${ui.text ? ' — ' + ui.text : ''}`;
    document.getElementById('uiButtons').innerHTML = btns.length
      ? btns.map(b => {
          const cls = b.destructive ? 'chip danger' : (b.enabled === false ? 'chip dim' : 'chip');
          const suf = b.destructive ? ' [危险]' : (b.enabled === false ? ' [禁用]' : '');
          return `<span class="${cls}">${esc(b.index)}=${esc(b.label)}${suf}</span>`;
        }).join('')
      : '<span class="chip">无按钮</span>';
  }

  const srch = w.search || {};
  const spots = Array.isArray(srch.spots) ? srch.spots : [];
  const showSearch = mode === 'search_mode' || (srch.active && spots.length);
  document.getElementById('searchArea').style.display = showSearch ? 'block' : 'none';
  if (showSearch) {
    const godSpots = Object.fromEntries(((f.god_view && f.god_view.search_spots) || []).map(x => [x.point_id, x.true_soul_id]));
    document.getElementById('searchTitle').textContent = `3D 酒吧探索地点（剩余调查 ${srch.remaining_searches ?? '-'}/${srch.max_searches ?? '-'}）`;
    document.getElementById('searchSpots').innerHTML = spots.map(s => {
      const soul = godSpots[s.point_id];
      return `<span class="chip spot ${s.interacted ? 'done' : ''}">${esc(s.spot)} (${esc(s.label)})${soul ? ' [灵魂:' + esc(soul) + ']' : ''}</span>`;
    }).join('');
  }

  const acts = Array.isArray(f.available_actions) ? f.available_actions : [];
  document.getElementById('actionsList').innerHTML = acts.length
    ? acts.map(a => `<span class="chip action">${esc(a.action)}: ${esc(a.label || '')}</span>`).join('')
    : '<span class="chip dim">（只读旁观帧不含玩家动作列表）</span>';

  const evs = Array.isArray(f.events) ? f.events : [];
  const evList = document.getElementById('eventsList');
  evList.innerHTML = evs.length
    ? evs.map(e => {
        const txt = typeof e === 'string' ? e : (e.text ? `${e.kind || 'ev'}: ${e.text}` : `${e.kind || 'ev'}: ${JSON.stringify(e.data || e)}`);
        return `<span class="chip ev" title="${esc(txt)}">${esc(txt)}</span>`;
      }).join('')
    : '<span class="ev-empty">本帧无增量事件</span>';
}

/* ---- Raw JSON Drawer ---- */
function toggleRawJson(force) {
  const drawer = document.getElementById('rawJsonDrawer');
  const btn = document.getElementById('btnRawJson');
  const open = typeof force === 'boolean' ? force : !drawer.classList.contains('open');
  drawer.classList.toggle('open', open);
  btn.classList.toggle('active', open);
  if (open && (lastRenderedFrame || liveLatestFrame)) {
    document.getElementById('rawJson').textContent = JSON.stringify(lastRenderedFrame || liveLatestFrame, null, 2);
  }
}

function copyRawJson() {
  const src = lastRenderedFrame || liveLatestFrame;
  const txt = src ? JSON.stringify(src, null, 2) : (document.getElementById('rawJson').textContent || '{}');
  copyTextWithFeedback(txt, 'btnCopyJson', '已复制');
}

/* ---- Replay Timeline ---- */
let replayMode = false;
let replayImported = false;
let replayFrames = [];
let replayThoughts = [];
let replayIdx = 0;
let replayTimer = null;

function stopReplayTimer() {
  if (replayTimer) {
    clearInterval(replayTimer);
    replayTimer = null;
  }
  const btn = document.getElementById('btnReplayPlay');
  if (btn) btn.textContent = '▶ 播放';
}

function restartReplayTimerIfPlaying() {
  if (!replayTimer) return;
  stopReplayTimer();
  toggleReplayPlay();
}

function toggleReplayPlay() {
  if (!replayMode || !replayFrames.length) return;
  if (replayTimer) {
    stopReplayTimer();
    return;
  }
  if (replayIdx >= replayFrames.length - 1) replayIdx = 0;
  const speed = Number(document.getElementById('replaySpeed').value || 1);
  const intervalMs = Math.max(100, Math.round(500 / speed));
  document.getElementById('btnReplayPlay').textContent = '⏸ 暂停';
  replayTimer = setInterval(() => {
    if (replayIdx >= replayFrames.length - 1) {
      stopReplayTimer();
      return;
    }
    seekReplay(replayIdx + 1);
  }, intervalMs);
}

function stepReplay(delta) {
  if (!replayMode || !replayFrames.length) return;
  stopReplayTimer();
  seekReplay(replayIdx + delta);
}

function findMatchingThought(frameId) {
  if (frameId == null || !replayThoughts.length) return null;
  let best = null;
  for (const item of replayThoughts) {
    const d = item.data || item;
    if (!d || d.frame_id == null) continue;
    if (Number(d.frame_id) <= Number(frameId)) best = d;
  }
  return best;
}

function seekReplay(idx) {
  if (!replayFrames.length) return;
  replayIdx = Math.max(0, Math.min(replayFrames.length - 1, idx));
  const slider = document.getElementById('replaySlider');
  slider.max = String(Math.max(0, replayFrames.length - 1));
  slider.value = String(replayIdx);
  const f = replayFrames[replayIdx];
  renderFrame(f);
  const mode = (f.world && f.world.mode) || '-';
  document.getElementById('replayInfo').textContent = `${replayIdx + 1} / ${replayFrames.length} · #${f.frame_id ?? '-'} · ${mode}`;
  const noteEl = document.getElementById('replayNote');
  const matched = findMatchingThought(f.frame_id);
  if (matched) {
    const ex = formatExecution(matched.action || matched.tool, matched.params);
    const parts = [];
    if (ex) parts.push(`计划：${ex}`);
    if (matched.intent) parts.push(`意图：${matched.intent}`);
    if (matched.outcome && matched.outcome.summary) parts.push(`实际：${matched.outcome.summary}`);
    if (matched.thought) parts.push(`思考：${matched.thought}`);
    noteEl.textContent = parts.join(' ｜ ') || matched.reason || '';
    noteEl.style.display = noteEl.textContent ? 'block' : 'none';
  } else {
    noteEl.style.display = 'none';
  }
}

function enterReplayMode(frames, thoughts, isImported) {
  stopReplayTimer();
  replayMode = true;
  replayImported = !!isImported;
  replayFrames = Array.isArray(frames) ? frames : [];
  replayThoughts = Array.isArray(thoughts) ? thoughts : [];
  document.getElementById('replayBar').classList.add('active');
  document.getElementById('replayBadge').textContent = isImported ? '离线回放' : '回放模式';
  document.getElementById('btnReplayToggle').className = 'btn danger';
  document.getElementById('btnReplayToggle').textContent = '退出回放';
  if (replayFrames.length) {
    seekReplay(isImported ? 0 : replayFrames.length - 1);
  } else {
    document.getElementById('replayInfo').textContent = '0 / 0（暂无录制帧）';
    document.getElementById('replayNote').style.display = 'none';
  }
}

function exitReplayMode() {
  stopReplayTimer();
  replayMode = false;
  replayImported = false;
  document.getElementById('replayBar').classList.remove('active');
  document.getElementById('btnReplayToggle').className = 'btn';
  document.getElementById('btnReplayToggle').textContent = '时间轴';
  if (liveLatestFrame) renderFrame(liveLatestFrame);
}

async function toggleReplayMode() {
  if (replayMode) {
    exitReplayMode();
    return;
  }
  try {
    const res = await fetch('/replay-data');
    if (!res.ok) throw new Error('无法拉取回放数据');
    const data = await res.json();
    enterReplayMode(data.frames || [], data.thoughts || [], false);
  } catch (err) {
    addFeed('directive', '回放失败', String(err));
  }
}

function importReplayFile(input) {
  const file = input.files && input.files[0];
  input.value = '';
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const text = String(reader.result || '').trim();
      let frames = [];
      let thoughts = [];
      if (file.name.toLowerCase().endsWith('.jsonl')) {
        for (const line of text.split(/\r?\n/)) {
          const s = line.trim();
          if (!s) continue;
          const rec = JSON.parse(s);
          const ev = rec && rec.event ? rec.event : rec;
          if (!ev || typeof ev !== 'object') continue;
          if (ev.type === 'state' && ev.frame) frames.push(ev.frame);
          else if (ev.type === 'thought' || ev.type === 'directive') thoughts.push(ev);
          else if (ev.type === 'semantic_frame') frames.push(ev);
        }
      } else {
        const data = JSON.parse(text || '{}');
        frames = Array.isArray(data) ? data : (Array.isArray(data.frames) ? data.frames : []);
        thoughts = Array.isArray(data.thoughts) ? data.thoughts : [];
      }
      if (!frames.length) {
        addFeed('directive', '导入失败', '回放文件中未找到 frames 数据');
        return;
      }
      enterReplayMode(frames, thoughts, true);
      addFeed('thought', '离线回放', `已导入 ${file.name}（共 ${frames.length} 帧）`);
    } catch (err) {
      addFeed('directive', '导入失败', String(err));
    }
  };
  reader.readAsText(file, 'utf-8');
}

/* ---- AI Connect Modal (Built-in AI + Mod Manager + MCP Config) ---- */
let aiCfg = {
  ws_uri: 'ws://127.0.0.1:8767',
  mcp_url: 'http://127.0.0.1:8781/mcp',
  token: '',
  has_token: false,
  python_exe: 'python',
  bridge_py: '../gamejack-protocol/mcp_bridge.py',
  gateway_online: false,
  game_online: false,
};
let aiTab = 'direct';
let aiTokenShown = false;
let aiPresets = {};
let aiPersonas = {};
let aiStatusTimer = null;

function applyAiPresetFields(key, forceModel) {
  const p = aiPresets[key];
  if (!p) return;
  document.getElementById('aiApiType').value = p.api_type || 'openai';
  if (p.base_url !== undefined && (key !== 'custom' || forceModel)) {
    document.getElementById('aiBaseUrl').value = p.base_url || '';
  }
  const dl = document.getElementById('aiModelList');
  dl.innerHTML = (p.models || []).map(m => `<option value="${esc(m)}">`).join('');
  if (forceModel || !document.getElementById('aiModel').value.trim()) {
    document.getElementById('aiModel').value = p.model || '';
  }
  document.getElementById('aiApiKey').placeholder = 'sk-...';
}

function onAiPresetChange() {
  applyAiPresetFields(document.getElementById('aiPreset').value, true);
}

function toggleAiApiKey() {
  const inp = document.getElementById('aiApiKey');
  const btn = document.getElementById('btnToggleApiKey');
  if (inp.type === 'password') {
    inp.type = 'text';
    btn.textContent = '隐藏';
  } else {
    inp.type = 'password';
    btn.textContent = '显示';
  }
}

function renderDriverStatus(st) {
  if (!st) return;
  const badge = document.getElementById('aiDriverBadge');
  badge.textContent = st.running ? `运行中 · ${st.model || st.provider}` : '未启动';
  badge.className = 'badge ' + (st.running ? 'ok' : 'warn');
  document.getElementById('aiDriverStats').textContent =
    `轮次 ${st.turns ?? 0} · 输入 ${st.in_tokens ?? 0} tok · 输出 ${st.out_tokens ?? 0} tok`;
  document.getElementById('btnStopBuiltinAi').style.display = st.running ? 'inline-block' : 'none';
  document.getElementById('btnStartBuiltinAi').textContent = st.running ? '重新启动' : '启动内置 AI';
  const errEl = document.getElementById('aiDriverErr');
  if (st.last_error) {
    errEl.style.display = 'block';
    errEl.textContent = st.last_error;
  } else {
    errEl.style.display = 'none';
  }
}

function onAiPersonaChange() {
  const key = document.getElementById('aiPersona').value;
  const ta = document.getElementById('aiSystemPrompt');
  const p = aiPersonas[key];
  if (p && p.label) {
    ta.placeholder = `当前预设「${p.label}」；留空则使用该预设，填写则覆盖`;
  }
}

async function refreshServerOptions() {
  try {
    const res = await fetch('/server/options');
    if (!res.ok) return;
    const data = await res.json();
    if (data.ok === false) return;
    if (data.error_recovery) document.getElementById('srvErrRecovery').value = data.error_recovery;
    if (typeof data.destructive_guard === 'boolean') {
      document.getElementById('srvDestructiveGuard').checked = data.destructive_guard;
    }
  } catch {}
}

async function saveServerOptions() {
  const hint = document.getElementById('srvOptHint');
  const payload = {
    error_recovery: document.getElementById('srvErrRecovery').value,
    destructive_guard: document.getElementById('srvDestructiveGuard').checked,
  };
  try {
    const res = await fetch('/server/options', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      hint.textContent = '服务端选项同步失败：' + (data.error || res.status);
      return;
    }
    hint.textContent = `已同步服务端：error_recovery=${data.error_recovery} · 高危保护=${data.destructive_guard ? '开' : '关'}`;
  } catch (err) {
    hint.textContent = '服务端未连接，选项暂未同步';
  }
}

async function refreshDriverStatus() {
  try {
    const res = await fetch('/ai/status');
    if (!res.ok) return;
    const data = await res.json();
    if (data.presets && typeof data.presets === 'object') {
      const firstInit = Object.keys(aiPresets).length === 0;
      aiPresets = data.presets;
      if (firstInit) {
        applyAiPresetFields(document.getElementById('aiPreset').value || 'deepseek', true);
      }
    }
    if (data.personas && typeof data.personas === 'object') {
      aiPersonas = data.personas;
      onAiPersonaChange();
    }
    renderDriverStatus(data.status || data);
  } catch {}
  refreshServerOptions();
}

async function startBuiltinAi() {
  const errEl = document.getElementById('aiDriverErr');
  errEl.style.display = 'none';
  const payload = {
    provider: document.getElementById('aiPreset').value,
    api_type: document.getElementById('aiApiType').value,
    base_url: document.getElementById('aiBaseUrl').value.trim(),
    model: document.getElementById('aiModel').value.trim(),
    api_key: document.getElementById('aiApiKey').value.trim(),
    persona: document.getElementById('aiPersona').value,
    system_prompt: document.getElementById('aiSystemPrompt').value.trim(),
    step_delay: Number(document.getElementById('aiStepDelay').value || 0.15),
    history_turns: Number(document.getElementById('aiHistoryTurns').value || 8),
  };
  try {
    const res = await fetch('/ai/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      errEl.style.display = 'block';
      errEl.textContent = data.error || '启动失败';
      return;
    }
    renderDriverStatus(data.status);
  } catch (err) {
    errEl.style.display = 'block';
    errEl.textContent = String(err);
  }
}

async function stopBuiltinAi() {
  try {
    const res = await fetch('/ai/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    const data = await res.json();
    if (data.status) renderDriverStatus(data.status);
  } catch {}
}

function getEffectiveMcpUrl() {
  const inp = document.getElementById('aiMcpUrl');
  return (inp && inp.value.trim()) || aiCfg.mcp_url || 'http://127.0.0.1:8781/mcp';
}

function renderAiTokenField() {
  document.getElementById('aiTokenVal').value = aiCfg.has_token
    ? (aiTokenShown ? aiCfg.token : '•'.repeat(Math.min(28, aiCfg.token.length || 16)))
    : '（未找到 mcp_token.txt，请先启动 start_suite.ps1）';
  document.getElementById('btnToggleToken').textContent = aiTokenShown ? '隐藏' : '显示';
}

function renderAiSnippet() {
  const url = getEffectiveMcpUrl();
  const tok = aiCfg.has_token ? (aiTokenShown ? aiCfg.token : '<YOUR_MCP_TOKEN>') : '<YOUR_MCP_TOKEN>';
  const py = aiCfg.python_exe || 'python';
  const br = aiCfg.bridge_py || '../gamejack-protocol/mcp_bridge.py';
  let txt = '';
  if (aiTab === 'http') {
    txt = JSON.stringify({
      mcpServers: {
        gamejack_pukey: {
          url: url,
          headers: { Authorization: `Bearer ${tok}` }
        }
      }
    }, null, 2);
    document.getElementById('aiConfigHint').textContent = aiTokenShown
      ? '已填入真实 Token，可直接复制到支持 Streamable HTTP 的 MCP 客户端。'
      : '点右上「显示」可把真实 Token 填入片段，或点击复制时自动使用真实 Token。';
  } else if (aiTab === 'codex') {
    txt = [
      '[mcp_servers.gamejack_pukey]',
      `url = ${JSON.stringify(url)}`,
      `http_headers = { Authorization = "Bearer ${tok}" }`
    ].join('\n');
    document.getElementById('aiConfigHint').textContent = '粘贴到 ~/.codex/config.toml 中即可接入。';
  } else if (aiTab === 'stdio') {
    txt = JSON.stringify({
      mcpServers: {
        gamejack_pukey: {
          command: py,
          args: [br, '--uri', aiCfg.ws_uri || 'ws://127.0.0.1:8767']
        }
      }
    }, null, 2);
    document.getElementById('aiConfigHint').textContent = '本地直连无需 MCP HTTP 网关与 Token，直接连游戏 WebSocket。';
  } else {
    txt = [
      '请使用 GameJack MCP 工具试玩《酒鬼女神的酒诡》：',
      '1. 先调用 gamejack_join（name 可自定义），再查看 semantic_frame。',
      '2. 仅依据帧内 self、private.hand、world、events 与 available_actions 决策；严禁点击带 destructive=true 的按钮（如删除存档）。',
      '3. 酒桌决斗按 board_reroll → trick_phase / trick_target → select_glass 推进，注意不要超过酒精度上限。',
      '4. 每次调用 gamejack_act 时请填写中文 intent 与 thought；若收到暂停或人类指令，请优先遵照执行。'
    ].join('\n');
    document.getElementById('aiConfigHint').textContent = '发给 AI Agent 的开玩提示词模板。';
  }
  document.getElementById('aiConfigCode').textContent = txt;
}

function selectAiTab(tab) {
  aiTab = tab;
  const isDirect = tab === 'direct';
  document.getElementById('tabDirect').classList.toggle('active', isDirect);
  document.getElementById('tabHttp').classList.toggle('active', tab === 'http');
  document.getElementById('tabCodex').classList.toggle('active', tab === 'codex');
  document.getElementById('tabStdio').classList.toggle('active', tab === 'stdio');
  document.getElementById('tabPrompt').classList.toggle('active', tab === 'prompt');
  document.getElementById('directAiPane').classList.toggle('active', isDirect);
  document.getElementById('mcpAiPane').classList.toggle('active', !isDirect);
  if (!isDirect) renderAiSnippet();
}

function onAiMcpUrlInput() {
  try {
    const v = document.getElementById('aiMcpUrl').value.trim();
    if (v) localStorage.setItem('pukey_mcp_url', v);
    else localStorage.removeItem('pukey_mcp_url');
  } catch {}
  renderAiSnippet();
}

function resetAiMcpUrl() {
  try { localStorage.removeItem('pukey_mcp_url'); } catch {}
  document.getElementById('aiMcpUrl').value = aiCfg.mcp_url || 'http://127.0.0.1:8781/mcp';
  renderAiSnippet();
}

function toggleAiToken() {
  aiTokenShown = !aiTokenShown;
  renderAiTokenField();
  renderAiSnippet();
}

function copyTextWithFeedback(txt, btnId, doneLabel) {
  const btn = document.getElementById(btnId);
  const orig = btn.textContent;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => {
      btn.textContent = doneLabel || '已复制';
      setTimeout(() => { btn.textContent = orig; }, 1300);
    }).catch(() => {});
  }
}

function copyAiToken() {
  if (!aiCfg.has_token) return;
  copyTextWithFeedback(aiCfg.token, 'btnCopyToken', '已复制');
}

function copyAiConfig() {
  const realTok = aiCfg.has_token ? aiCfg.token : '<YOUR_MCP_TOKEN>';
  let out = document.getElementById('aiConfigCode').textContent || '';
  if (aiTab === 'http' || aiTab === 'codex') {
    out = out.replace('<YOUR_MCP_TOKEN>', realTok);
  }
  copyTextWithFeedback(out, 'btnCopyConfig', '已复制');
}

function renderModStatus(ms) {
  if (!ms) return;
  const el = document.getElementById('aiModStatus');
  if (!ms.exe_exists) {
    el.textContent = '未检测到游戏';
    el.className = 'badge warn';
  } else if (!ms.ue4ss_installed) {
    el.textContent = '缺少 UE4SS';
    el.className = 'badge warn';
  } else if (ms.installed) {
    el.textContent = ms.game_running ? 'Mod 已安装 · 游戏运行中' : 'Mod 已安装';
    el.className = 'badge ok';
  } else {
    el.textContent = 'Mod 未安装';
    el.className = 'badge warn';
  }
  document.getElementById('aiGameDirHint').textContent = ms.game_dir || '未找到 Steam《酒鬼女神的酒诡》目录';
  document.getElementById('aiGameDirHint').title = ms.game_dir || '';
}

async function refreshModStatus() {
  try {
    const res = await fetch('/mod/status');
    if (res.ok) renderModStatus(await res.json());
  } catch {}
}

async function modAction(endpoint, btnId) {
  const btn = document.getElementById(btnId);
  const orig = btn.textContent;
  btn.disabled = true;
  try {
    const res = await fetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}'
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      btn.textContent = '失败';
      const errEl = document.getElementById('aiDriverErr');
      if (errEl && data.error) {
        errEl.style.display = 'block';
        errEl.textContent = data.error;
      }
      setTimeout(() => { btn.textContent = orig; }, 1600);
    } else {
      const st = data.status || data;
      renderModStatus(st);
      btn.textContent = endpoint.includes('launch') ? (st.already_running ? '已运行' : '已启动') : '已完成';
      setTimeout(() => { btn.textContent = orig; }, 1400);
    }
  } catch {
    btn.textContent = orig;
  } finally {
    btn.disabled = false;
  }
}

async function refreshAiConfig() {
  try {
    const res = await fetch('/mcp-config');
    if (res.ok) aiCfg = await res.json();
  } catch {}
  const gEl = document.getElementById('aiGameStatus');
  gEl.textContent = aiCfg.game_online ? `游戏已连接 (${aiCfg.ws_uri})` : `游戏未连接 (${aiCfg.ws_uri})`;
  gEl.className = 'badge ' + (aiCfg.game_online ? 'ok' : 'warn');
  const gwEl = document.getElementById('aiGwStatus');
  gwEl.textContent = aiCfg.gateway_online ? 'MCP 网关在线' : 'MCP 网关未启动';
  gwEl.className = 'badge ' + (aiCfg.gateway_online ? 'ok' : 'warn');
  const tokEl = document.getElementById('aiTokStatus');
  tokEl.textContent = aiCfg.has_token ? 'Token 已就绪' : '缺少 Token 文件';
  tokEl.className = 'badge ' + (aiCfg.has_token ? 'ok' : 'warn');
  let saved = '';
  try { saved = localStorage.getItem('pukey_mcp_url') || ''; } catch {}
  document.getElementById('aiMcpUrl').value = saved || aiCfg.mcp_url || 'http://127.0.0.1:8781/mcp';
  renderAiTokenField();
  if (aiTab !== 'direct') renderAiSnippet();
  await Promise.all([refreshDriverStatus(), refreshModStatus()]);
}

function openAiModal() {
  document.getElementById('aiModal').classList.add('open');
  selectAiTab(aiTab);
  refreshAiConfig();
  if (aiStatusTimer) clearInterval(aiStatusTimer);
  aiStatusTimer = setInterval(() => { if (!document.hidden) refreshDriverStatus(); }, 5000);
}

function closeAiModal() {
  document.getElementById('aiModal').classList.remove('open');
  if (aiStatusTimer) {
    clearInterval(aiStatusTimer);
    aiStatusTimer = null;
  }
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    const modal = document.getElementById('aiModal');
    if (modal && modal.classList.contains('open')) {
      closeAiModal();
      return;
    }
    const drawer = document.getElementById('rawJsonDrawer');
    if (drawer && drawer.classList.contains('open')) {
      toggleRawJson(false);
      return;
    }
  }
  if (!replayMode) return;
  const tag = (e.target && e.target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
  if (e.key === 'ArrowLeft') { e.preventDefault(); stepReplay(-1); }
  else if (e.key === 'ArrowRight') { e.preventDefault(); stepReplay(1); }
  else if (e.key === ' ') { e.preventDefault(); toggleReplayPlay(); }
});

/* ---- SSE Stream ---- */
const es = new EventSource('/events');
es.onmessage = (ev) => {
  let msg;
  try { msg = JSON.parse(ev.data); } catch { return; }
  if (msg.type === 'hello') {
    document.getElementById('feed').innerHTML = '';
    lastIntent = '';
  } else if (msg.type === 'status') {
    const b = document.getElementById('connBadge');
    b.textContent = msg.text || (msg.connected ? '已连接' : '断开');
    b.className = 'badge ' + (msg.connected ? 'ok' : 'warn');
  } else if (msg.type === 'view_mode') {
    renderViewTabs(msg.view || 'public');
  } else if (msg.type === 'pause') {
    renderPause(msg.paused);
  } else if (msg.type === 'state' && msg.frame) {
    liveLatestFrame = msg.frame;
    if (replayMode && !replayImported) {
      replayFrames.push(msg.frame);
      if (replayFrames.length > 2000) {
        replayFrames.shift();
        if (replayIdx > 0) replayIdx--;
      }
      const slider = document.getElementById('replaySlider');
      slider.max = String(Math.max(0, replayFrames.length - 1));
      slider.value = String(replayIdx);
    } else if (!replayMode) {
      renderFrame(msg.frame);
    }
  } else if (msg.type === 'thought' && msg.data) {
    if (replayMode && !replayImported) {
      replayThoughts.push(msg);
      if (replayThoughts.length > 2000) replayThoughts.shift();
    }
    const d = msg.data;
    const agent = d.agent || 'AI';
    const metaParts = [agent];
    if (d.before_frame_id != null && d.frame_id != null && d.before_frame_id !== d.frame_id) {
      metaParts.push(`#${d.before_frame_id}→#${d.frame_id}`);
    } else if (d.frame_id != null) {
      metaParts.push(`#${d.frame_id}`);
    }
    if (typeof d.latency_ms === 'number') metaParts.push(`${d.latency_ms}ms`);
    if (d.ts) metaParts.push(d.ts);
    const execText = formatExecution(d.action || d.tool, d.params);
    const intent = (d.intent || '').trim();
    const sameIntent = !!intent && intent === lastIntent;
    if (intent) lastIntent = intent;
    const thought = (d.thought || '').trim();
    const fallback = (!intent && !thought && !execText) ? (d.reason || d.text || JSON.stringify(d)) : '';
    const isAct = !!d.action;
    addFeed(isAct ? 'action' : 'thought', metaParts.join(' · '), thought || fallback, intent, execText, sameIntent, d.outcome || null);
  } else if (msg.type === 'directive' && msg.data) {
    const d = msg.data;
    if (typeof d.persistent_count === 'number') {
      persistCount = d.persistent_count;
      document.getElementById('dirMeta').textContent = `持久指令 ${persistCount} 条`;
    }
    addFeed('directive', `人类指令 #${d.id}${d.persistent ? '（持久）' : '（单次）'}`, d.text);
  } else if (msg.type === 'directives_cleared') {
    persistCount = 0;
    document.getElementById('dirMeta').textContent = '持久指令 0 条';
  } else if (msg.type === 'directives_meta' && typeof msg.persistent_count === 'number') {
    persistCount = msg.persistent_count;
    document.getElementById('dirMeta').textContent = `持久指令 ${persistCount} 条`;
  }
};
</script>
</body>
</html>
"""


class Hub:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: list[queue.Queue[str | None]] = []
        self.history: collections.deque[dict[str, Any]] = collections.deque(maxlen=30)
        self.replay_frames: collections.deque[dict[str, Any]] = collections.deque(maxlen=2000)
        self.replay_thoughts: collections.deque[dict[str, Any]] = collections.deque(maxlen=2000)
        self.thought_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=80)
        self.latest_status: dict[str, Any] = {"type": "status", "connected": False, "text": "等待连接游戏服务…"}
        self.ai_paused = False
        self.boot_id = secrets.token_hex(6)
        self.directive_seq = 0
        self.one_shot_directives: list[dict[str, Any]] = []
        self.persistent_directives: list[dict[str, Any]] = []
        self.spectator_view = "public"
        self.view_generation = 0
        self.record_path: Path | None = None
        self.mcp_url: str = ""
        self.token_file: str = ""

    def set_record_path(self, path: str) -> None:
        p = Path(path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.record_path = p

    def set_mcp_info(self, mcp_url: str, token_file: str) -> None:
        with self.lock:
            self.mcp_url = mcp_url
            self.token_file = token_file

    def set_paused(self, paused: bool) -> bool:
        with self.lock:
            self.ai_paused = bool(paused)
            val = self.ai_paused
        self.emit({"type": "pause", "paused": val})
        return val

    def set_view(self, view: str) -> str:
        clean = "omniscient" if view == "omniscient" else "public"
        with self.lock:
            if clean != self.spectator_view:
                self.spectator_view = clean
                self.view_generation += 1
        self.emit({"type": "view_mode", "view": clean})
        return clean

    def add_directive(self, text: str, persistent: bool) -> dict[str, Any]:
        with self.lock:
            self.directive_seq += 1
            entry = {
                "id": self.directive_seq,
                "text": text,
                "persistent": persistent,
                "ts": time.strftime("%H:%M:%S"),
            }
            if persistent:
                self.persistent_directives.append(entry)
                if len(self.persistent_directives) > 10:
                    self.persistent_directives = self.persistent_directives[-10:]
            else:
                self.one_shot_directives.append(entry)
                if len(self.one_shot_directives) > 200:
                    self.one_shot_directives = self.one_shot_directives[-200:]
            entry_out = dict(entry, persistent_count=len(self.persistent_directives))
        self.emit({"type": "directive", "data": entry_out})
        return entry_out

    def clear_directives(self) -> None:
        with self.lock:
            self.one_shot_directives.clear()
            self.persistent_directives.clear()
        self.emit({"type": "directives_cleared"})

    def pop_directives_since(self, after_id: int) -> dict[str, Any]:
        with self.lock:
            one_shot = [d for d in self.one_shot_directives if int(d.get("id", 0)) > after_id]
            persistent = list(self.persistent_directives)
            latest_id = self.directive_seq
            return {
                "boot_id": self.boot_id,
                "one_shot": one_shot,
                "persistent": persistent,
                "latest_id": latest_id,
                "paused": self.ai_paused,
            }

    def emit(self, event: dict[str, Any]) -> None:
        raw = json.dumps(event, ensure_ascii=False)
        with self.lock:
            etype = event.get("type")
            if etype == "state":
                self.history.append(event)
                frame = event.get("frame")
                if isinstance(frame, dict):
                    self.replay_frames.append(frame)
            elif etype in ("thought", "directive"):
                self.thought_history.append(event)
                self.replay_thoughts.append(event)
            elif etype == "status":
                self.latest_status.update(event)
            if self.record_path is not None and etype in ("state", "thought", "directive", "pause", "view_mode"):
                try:
                    rec = dict(event)
                    rec.setdefault("recorded_at", time.time())
                    with self.record_path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                except OSError:
                    pass
            dead: list[queue.Queue[str | None]] = []
            for q in self.clients:
                try:
                    q.put_nowait(raw)
                except queue.Full:
                    if etype == "state":
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            q.put_nowait(raw)
                        except queue.Full:
                            dead.append(q)
                    else:
                        dead.append(q)
            for q in dead:
                if q in self.clients:
                    self.clients.remove(q)
                while not q.empty():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def subscribe(self) -> queue.Queue[str | None]:
        q: queue.Queue[str | None] = queue.Queue(maxsize=200)
        with self.lock:
            q.put_nowait(json.dumps({"type": "hello", "boot_id": self.boot_id}, ensure_ascii=False))
            q.put_nowait(json.dumps(self.latest_status, ensure_ascii=False))
            q.put_nowait(json.dumps({"type": "view_mode", "view": self.spectator_view}, ensure_ascii=False))
            q.put_nowait(json.dumps({"type": "pause", "paused": self.ai_paused}, ensure_ascii=False))
            if self.history:
                q.put_nowait(json.dumps(self.history[-1], ensure_ascii=False))
            for item in self.thought_history:
                q.put_nowait(json.dumps(item, ensure_ascii=False))
            q.put_nowait(
                json.dumps(
                    {"type": "directives_meta", "persistent_count": len(self.persistent_directives)},
                    ensure_ascii=False,
                )
            )
            self.clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)


HUB = Hub()
GJ_URI = "ws://127.0.0.1:8767"
AI_DRIVER = builtin_ai_driver.BuiltinAIDriver(HUB)
MCP_CFG: dict[str, Any] = {
    "ws_uri": GJ_URI,
    "mcp_url": "http://127.0.0.1:8781/mcp",
    "token_file": str(BASE_DIR / "mcp_token.txt"),
    "python_exe": sys.executable,
    "bridge_py": str((BASE_DIR.parent / "gamejack-protocol" / "mcp_bridge.py").resolve()),
}


def _probe_gateway_health(mcp_url: str) -> bool:
    try:
        base = mcp_url.rstrip("/")
        if base.endswith("/mcp"):
            base = base[:-4]
        with urllib.request.urlopen(f"{base}/health", timeout=0.4) as r:
            return r.status == 200
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _is_loopback(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _send_json(self, payload: dict[str, Any] | bytes, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length < 0 or length > 2 * 1024 * 1024:
            raise ValueError("Invalid Content-Length")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        payload = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(payload, dict):
            raise ValueError("Expected JSON object")
        return payload

    def _validate_host_and_origin(self) -> tuple[bool, str]:
        allowed_hosts = {"127.0.0.1", "localhost", "::1"}
        host_hdr = (self.headers.get("Host") or "").strip()
        if host_hdr:
            ph = urllib.parse.urlparse(f"http://{host_hdr}")
            if (ph.hostname or "").lower() not in allowed_hosts:
                return False, "invalid_host"
        origin_hdr = (self.headers.get("Origin") or "").strip()
        if origin_hdr:
            po = urllib.parse.urlparse(origin_hdr)
            srv_port = int(self.server.server_address[1])
            if po.scheme != "http" or (po.hostname or "").lower() not in allowed_hosts or po.port != srv_port:
                return False, "invalid_origin"
        return True, ""

    def _check_web_token(self) -> bool:
        provided = (self.headers.get("X-GJ-Token") or "").strip()
        return bool(provided) and hmac.compare_digest(provided, WEB_API_TOKEN)

    def do_GET(self) -> None:
        ok_ho, err_ho = self._validate_host_and_origin()
        if not ok_ho:
            self._send_json({"ok": False, "error": err_ho}, HTTPStatus.FORBIDDEN)
            return
        if self.path == "/" or self.path.startswith("/?"):
            inject = (
                f'<meta name="gj-web-token" content="{WEB_API_TOKEN}" />'
                '<script>(function(){const t=document.querySelector(\'meta[name="gj-web-token"]\')?.content||"";'
                'const _f=window.fetch.bind(window);window.fetch=function(u,o){o=Object.assign({},o||{});'
                'const h=new Headers(o.headers||{});if(t&&!h.has("X-GJ-Token"))h.set("X-GJ-Token",t);'
                'o.headers=h;return _f(u,o);};})();</script>'
            )
            page = HTML_PAGE.replace("</head>", f"{inject}\n</head>", 1) if "</head>" in HTML_PAGE else inject + HTML_PAGE
            body = page.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/config":
            with HUB.lock:
                tok_path = HUB.token_file
                has_tok = bool(tok_path and Path(tok_path).is_file())
                cfg = {
                    "mcp_url": HUB.mcp_url,
                    "token_file": tok_path,
                    "has_token": has_tok,
                    "recording": HUB.record_path is not None,
                    "record_path": str(HUB.record_path) if HUB.record_path else "",
                }
            self._send_json(cfg)
            return

        if self.path == "/mcp-config":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            token = ""
            tok_path = Path(str(MCP_CFG.get("token_file") or ""))
            if tok_path.is_file():
                try:
                    token = tok_path.read_text(encoding="utf-8").strip()
                except Exception:
                    token = ""
            with HUB.lock:
                game_online = bool(HUB.latest_status.get("connected"))
            mcp_url = str(MCP_CFG.get("mcp_url") or "http://127.0.0.1:8781/mcp")
            self._send_json(
                {
                    "ws_uri": str(MCP_CFG.get("ws_uri") or GJ_URI),
                    "mcp_url": mcp_url,
                    "token": token,
                    "has_token": bool(token),
                    "python_exe": str(MCP_CFG.get("python_exe") or sys.executable),
                    "bridge_py": str(MCP_CFG.get("bridge_py") or ""),
                    "gateway_online": _probe_gateway_health(mcp_url),
                    "game_online": game_online,
                }
            )
            return

        if self.path == "/ai/status":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            self._send_json(
                {
                    "ok": True,
                    "presets": builtin_ai_driver.PROVIDER_PRESETS,
                    "personas": builtin_ai_driver.PERSONA_PRESETS,
                    "status": AI_DRIVER.status(),
                }
            )
            return

        if self.path == "/server/options":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                res = _ws_server_options({"type": "get_server_options"})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            self._send_json({"ok": True, **res})
            return

        if self.path == "/mod/status":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            self._send_json({"ok": True, **mod_manager.mod_status()})
            return

        if self.path == "/replay-data":
            with HUB.lock:
                payload = {
                    "protocol": "0.4",
                    "game": "pukey-goddess-shot-trick",
                    "frames": list(HUB.replay_frames),
                    "thoughts": list(HUB.replay_thoughts),
                }
            self._send_json(payload)
            return

        if self.path == "/export-replay":
            with HUB.lock:
                payload = {
                    "protocol": "0.4",
                    "game": "pukey-goddess-shot-trick",
                    "frames": list(HUB.replay_frames),
                    "thoughts": list(HUB.replay_thoughts),
                }
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="pukey_gj_replay.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/directives"):
            after_id = 0
            if "after=" in self.path:
                try:
                    qpart = self.path.split("after=", 1)[1].split("&", 1)[0]
                    after_id = int(qpart)
                except ValueError:
                    after_id = 0
            self._send_json(HUB.pop_directives_since(after_id))
            return

        if self.path == "/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = HUB.subscribe()
            try:
                while True:
                    try:
                        data = q.get(timeout=15.0)
                        if data is None:
                            break
                        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                HUB.unsubscribe(q)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        ok_ho, err_ho = self._validate_host_and_origin()
        if not ok_ho:
            self._send_json({"ok": False, "error": err_ho}, HTTPStatus.FORBIDDEN)
            return
        if self.path == "/thought":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            if (self.headers.get("Origin") or "").strip() and not self._check_web_token():
                self._send_json({"ok": False, "error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return
        elif not self._check_web_token():
            self._send_json({"ok": False, "error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return

        if self.path == "/pause":
            try:
                payload = self._read_json()
                paused = bool(payload.get("paused", False))
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "paused": HUB.set_paused(paused)})
            return

        if self.path == "/view":
            try:
                payload = self._read_json()
                view = str(payload.get("view") or "public")
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "view": HUB.set_view(view)})
            return

        if self.path == "/directive":
            try:
                payload = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            if payload.get("clear"):
                HUB.clear_directives()
                self._send_json({"ok": True, "persistent_count": 0})
                return
            text = str(payload.get("text") or "").strip()
            if not text:
                self._send_json({"ok": False, "error": "empty text"}, HTTPStatus.BAD_REQUEST)
                return
            entry = HUB.add_directive(text, bool(payload.get("persistent", False)))
            self._send_json({"ok": True, **entry})
            return

        if self.path == "/thought":
            try:
                payload = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            payload.setdefault("ts", time.strftime("%H:%M:%S"))
            HUB.emit({"type": "thought", "data": payload})
            self._send_json(b'{"ok":true}')
            return

        if self.path == "/ai/start":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                payload = self._read_json()
                payload["ws_uri"] = str(payload.get("ws_uri") or GJ_URI)
                st = AI_DRIVER.start(payload)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "status": st})
            return

        if self.path == "/ai/stop":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            self._send_json({"ok": True, "status": AI_DRIVER.stop()})
            return

        if self.path == "/server/options":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                payload = self._read_json()
                req: dict[str, Any] = {"type": "set_server_options"}
                if EMBEDDED_CONTROL_TOKEN:
                    req["control_token"] = EMBEDDED_CONTROL_TOKEN
                if "error_recovery" in payload:
                    req["error_recovery"] = str(payload["error_recovery"])
                if "destructive_guard" in payload:
                    req["destructive_guard"] = bool(payload["destructive_guard"])
                res = _ws_server_options(req)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, **res})
            return

        if self.path == "/mod/install":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                payload = self._read_json()
                st = mod_manager.install_mod(payload.get("game_dir") or None)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, **st, "status": st})
            return

        if self.path == "/mod/uninstall":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                payload = self._read_json()
                st = mod_manager.uninstall_mod(payload.get("game_dir") or None)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, **st, "status": st})
            return

        if self.path == "/mod/launch":
            if not self._is_loopback():
                self._send_json({"ok": False, "error": "loopback_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                payload = self._read_json()
                st = mod_manager.launch_game(
                    payload.get("game_dir") or None,
                    auto_install=bool(payload.get("auto_install", True)),
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, **st, "status": st})
            return

        self.send_error(HTTPStatus.NOT_FOUND)


async def spectator_loop(uri: str) -> None:
    while True:
        with HUB.lock:
            view = HUB.spectator_view
            gen = HUB.view_generation
        try:
            async with websockets.connect(uri, proxy=None) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "spectate",
                            "protocol": "0.4",
                            "name": "Pukey-Web-Spectator",
                            "spectator_view": view,
                        }
                    )
                )
                ack = json.loads(await ws.recv())
                if ack.get("type") != "spectating":
                    HUB.emit({"type": "status", "connected": False, "text": f"旁观握手失败: {ack}"})
                    await asyncio.sleep(2.0)
                    continue
                label = "上帝视角" if view == "omniscient" else "AI 视角"
                HUB.emit({"type": "status", "connected": True, "text": f"已连接 · {label}"})
                while True:
                    with HUB.lock:
                        if HUB.view_generation != gen:
                            break
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    msg = json.loads(raw)
                    if msg.get("type") == "semantic_frame":
                        HUB.emit({"type": "state", "frame": msg})
        except Exception as exc:
            HUB.emit({"type": "status", "connected": False, "text": f"旁观连接断开: {exc}，2 秒后重连…"})
            await asyncio.sleep(2.0)


def _ws_server_options(req: dict[str, Any]) -> dict[str, Any]:
    async def _exchange() -> dict[str, Any]:
        async with websockets.connect(GJ_URI, proxy=None, open_timeout=2.0) as ws:
            await ws.send(json.dumps(req, ensure_ascii=False))
            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("type") != "server_options":
                raise RuntimeError(f"Unexpected response: {data}")
            return {
                "error_recovery": data.get("error_recovery", "legal_list"),
                "destructive_guard": bool(data.get("destructive_guard", True)),
            }

    return asyncio.run(_exchange())


WEB_API_TOKEN = secrets.token_urlsafe(32)
EMBEDDED_CONTROL_TOKEN = secrets.token_urlsafe(24)


def _start_embedded_gj_server(
    ws_host: str,
    ws_port: int,
    ipc_dir: str,
    mock: bool,
    scenario: str,
    allow_omniscient: bool = False,
) -> threading.Thread:
    import pukey_gj_server

    ipc_path = Path(ipc_dir) if ipc_dir else (mod_manager.find_ipc_dir() or pukey_gj_server.DEFAULT_IPC_DIR)

    def _runner() -> None:
        asyncio.run(
            pukey_gj_server._serve(
                ws_host,
                ws_port,
                ipc_path,
                mock,
                1,
                scenario,
                allow_omniscient=allow_omniscient,
                control_token=EMBEDDED_CONTROL_TOKEN,
            )
        )

    th = threading.Thread(target=_runner, name="pukey-gj-server", daemon=True)
    th.start()
    return th


def main() -> None:
    global GJ_URI
    parser = argparse.ArgumentParser(description="GameJack Spectator & Human Directive Web UI for PUKEY GODDESS")
    parser.add_argument("--uri", default="", help="GameJack WebSocket URI (default: ws://127.0.0.1:8767)")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8780, help="HTTP bind port (default: 8780)")
    parser.add_argument("--with-server", action="store_true", help="Also run pukey_gj_server in a background thread")
    parser.add_argument("--no-server", action="store_true", help="Disable embedded pukey_gj_server (even in frozen exe)")
    parser.add_argument("--auto-install", action="store_true", help="Best-effort install/update GameJackBridge mod on startup")
    parser.add_argument("--no-auto-install", action="store_true", help="Skip auto-install on startup (even in frozen exe)")
    parser.add_argument("--ws-host", default="127.0.0.1", help="Embedded GameJack WS host (default: 127.0.0.1)")
    parser.add_argument("--ws-port", type=int, default=8767, help="Embedded GameJack WS port (default: 8767)")
    parser.add_argument("--ipc-dir", default="", help="Optional override for GameJackBridge/ipc path")
    parser.add_argument("--mock", action="store_true", help="Run embedded GameJack server in mock mode")
    parser.add_argument("--scenario", choices=["duel", "search"], default="duel", help="Mock scenario for --with-server --mock")
    parser.add_argument(
        "--mcp-url",
        default=os.environ.get("PGST_MCP_URL", "http://127.0.0.1:8781/mcp"),
        help="MCP HTTP endpoint metadata exposed via /config and /mcp-config",
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("PGST_TOKEN_FILE", ""),
        help="Optional path to MCP bearer token file",
    )
    parser.add_argument(
        "--record-jsonl",
        default=os.environ.get("PGST_SPECTATOR_RECORD_JSONL", ""),
        help="Optional JSONL path to stream-record state/thought/directive/pause/view_mode events",
    )
    parser.add_argument("--allow-omniscient", action="store_true", help="Explicitly enable omniscient spectator mode on embedded server (off by default)")
    parser.add_argument("--open-browser", action="store_true", help="Open the spectator dashboard in the default browser")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically (even in frozen exe)")
    args = parser.parse_args()

    frozen = mod_manager.is_frozen()
    do_auto_install = (args.auto_install or frozen) and not args.no_auto_install
    do_with_server = (args.with_server or frozen) and not args.no_server
    do_open_browser = (args.open_browser or frozen) and not args.no_browser

    if do_auto_install:
        try:
            st = mod_manager.install_mod()
            print(f"[mod] GameJackBridge ready at {st.get('ue4ss_mods_dir')}", flush=True)
        except Exception as exc:
            print(f"[mod] 自动安装跳过: {exc}", flush=True)

    ws_uri = args.uri or f"ws://{args.ws_host}:{args.ws_port}"
    GJ_URI = ws_uri
    tok_file = args.token_file or str(BASE_DIR / "mcp_token.txt")
    MCP_CFG["ws_uri"] = ws_uri
    MCP_CFG["mcp_url"] = args.mcp_url
    MCP_CFG["token_file"] = tok_file

    if do_with_server:
        _start_embedded_gj_server(
            args.ws_host,
            args.ws_port,
            args.ipc_dir,
            args.mock,
            args.scenario,
            allow_omniscient=bool(args.allow_omniscient),
        )
        time.sleep(0.3)

    HUB.set_mcp_info(args.mcp_url, tok_file)
    if args.record_jsonl:
        HUB.set_record_path(args.record_jsonl)
        print(f"Recording replay stream to {args.record_jsonl}", flush=True)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    url = f"http://{args.host}:{args.port}"
    print(f"Pukey Spectator Web running at {url} -> {ws_uri}", flush=True)
    if do_open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        asyncio.run(spectator_loop(ws_uri))
    except KeyboardInterrupt:
        AI_DRIVER.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
