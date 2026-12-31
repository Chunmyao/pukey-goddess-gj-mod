"""Local GameJack 1.0 dashboard for PUKEY GODDESS SHOT TRICK.

The SDK owns the protocol server and read-only spectator connection. The
separate dashboard port serves a loopback-only UI and authenticated controls.
The dashboard credential is independent of the player, spectator and debug
credentials. Browser replay archives are local recordings, not GET /replay.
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
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from gamejack.client import GameJackClient
from gamejack.protocol import ALLOWED_THOUGHT_EXPOSURE

import builtin_ai_driver
import mod_manager
import pukey_mcp_gateway

HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="gj-web-token" content="__DASHBOARD_BEARER__" />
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
    content: "等待 AI 操作…";
    display: block; text-align: center; color: #4f5f7a; font-size: 12px;
    padding: 36px 12px; font-family: var(--mono);
  }
  .wire-panel {
    display: flex; flex-direction: column; flex: 0 0 185px; min-height: 120px; max-height: 42%;
    border-top: 1px solid var(--border-strong); background: rgba(6,8,13,.65);
  }
  .wire-hd {
    display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap;
    padding: 6px 10px; border-bottom: 1px solid var(--border); font-size: 11px; font-weight: 700; color: var(--muted);
  }
  .wire-actions { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }
  .wire-actions button.btn { padding: 2px 6px; font-size: 10.5px; }
  .wire-log {
    flex: 1; overflow: auto; padding: 6px 10px; margin: 0;
    font-family: var(--mono); font-size: 11px; line-height: 1.45; color: #cbd5e1;
  }
  .wire-row { display: flex; gap: 6px; padding: 2px 0; border-bottom: 1px solid rgba(148,163,184,.08); word-break: break-all; }
  .wire-ts { color: #64748b; flex-shrink: 0; }
  .wire-tag { font-weight: 700; flex-shrink: 0; min-width: 48px; }
  .wire-tag.frame { color: var(--info); }
  .wire-tag.action { color: var(--ok); }
  .wire-tag.status { color: var(--warn); }
  .wire-empty { color: #4f5f7a; text-align: center; padding: 14px 6px; }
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
      <h1 id="brandTitle">酒鬼女神的酒诡 — GameJack 旁观与人类指挥台</h1>
      <small id="brandSub">GameJack 1.0 · 仅传递游戏数据，无画面上传</small>
    </div>
  </div>
  <span class="badge" id="connBadge">连接中…</span>
  <span class="badge" id="pauseBadge">AI 未接入</span>
  <button class="btn primary" id="btnConnectAi" onclick="openAiModal()">接入 AI</button>
  <button class="btn danger" id="btnQuitAi" onclick="quitAi()" title="停止内置 AI 并释放当前占用的玩家席位">让 AI 退出</button>
  <div class="btn-group">
    <span class="grp-lbl" id="grpView">视角</span>
    <button class="btn active" id="tabPublic" onclick="switchView('public')">公开观战</button>
    <button class="btn" id="tabSeat" onclick="switchView('seat')">玩家视角</button>
    <button class="btn" id="tabGod" onclick="switchView('omniscient')">上帝视角</button>
  </div>
  <div class="btn-group">
    <span class="grp-lbl" id="grpMode">视图</span>
    <button class="btn" id="btnCapture" onclick="toggleHumanCapture()">同屏对比</button>
  </div>
  <div class="btn-group">
    <span class="grp-lbl" id="grpReplay">回放</span>
    <button class="btn" id="btnReplayToggle" onclick="toggleReplayMode()">时间轴</button>
    <button class="btn" id="btnImportReplay" onclick="document.getElementById('replayFileInput').click()">导入</button>
    <input type="file" id="replayFileInput" accept=".json,.jsonl" style="display:none" onchange="importReplayFile(this)">
    <button class="btn" id="btnExportReplay" onclick="exportReplay()">导出</button>
  </div>
  <button class="btn danger" id="btnShutdown" onclick="shutdownServer()" title="优雅关闭本地控制台与内嵌游戏服务">关闭服务</button>
  <button class="btn" id="btnLang" onclick="toggleLang()" aria-label="Toggle language">EN</button>
</header>
<div id="mockNotice" hidden style="padding:8px 16px;background:var(--panel-2);color:var(--warn)">
  <span id="mockText">模拟酒桌仅用于接入与流程演示，不代表实机完整胜负结算</span>
  <button class="btn" id="resetRoom" onclick="resetMock()">重置模拟酒桌</button>
  <span id="resetHint" role="status"></span>
</div>

<main>
  <section class="card">
    <div class="card-hd">
      <span id="lblStageTitle">当前语义画面</span>
      <span class="sub" id="frameMeta">frame - · mode -</span>
    </div>
    <div class="card-body">
      <div class="status-strip">
        <span class="kv"><span class="k" id="lblMode">模式</span><span class="v" id="stMode">-</span></span>
        <span class="kv"><span class="k" id="lblTurn">回合</span><span class="v" id="stTurn">-</span></span>
        <span class="kv"><span class="k" id="lblGold">金币</span><span class="v" id="stGold">-</span></span>
        <span class="kv"><span class="k" id="lblView">视角</span><span class="v" id="stView">公开观战</span></span>
        <span class="badge info" id="stFlag" style="display:none;margin-left:auto"></span>
      </div>

      <div class="stage-wrap">
        <div class="compare-stage" id="compareStage">
          <div class="pane human-pane" id="humanPane">
            <div class="pane-label"><span id="lblHumanPane">人类视角 · 游戏窗口实时采集</span><span id="lblHumanSub">仅浏览器本地渲染 · 零像素传给 AI</span></div>
            <div class="human-video-box"><video id="humanVideo" autoplay playsinline muted></video></div>
          </div>

          <div class="pane ai-pane" id="aiPane">
            <div class="pane-label"><span id="lblAiPane">观战数据</span><span id="aiPaneMeta">Information Parity</span></div>
            <div class="semantic-scroll">
              <div class="summary-bar" id="summaryText">等待连接游戏服务…（点击右上角「接入 AI」可启动游戏、管理 Mod 或直连模型）</div>

              <div class="bars" id="barsArea" style="display:none">
                <div class="meter">
                  <div class="meter-top"><span id="lblPlayerMeter">人类玩家</span><span id="pAlc">-</span></div>
                  <div class="track"><div class="fill" id="pBar" style="width:0%"></div></div>
                </div>
                <div class="meter">
                  <div class="meter-top"><span id="lblDemonMeter">恶魔酒保</span><span id="bAlc">-</span></div>
                  <div class="track"><div class="fill demon" id="bBar" style="width:0%"></div></div>
                </div>
              </div>

              <div id="glassesArea" style="display:none">
                <div class="section-title" id="lblGlasses">桌面酒杯</div>
                <div class="glasses" id="glassesGrid"></div>
              </div>

              <div id="handArea" style="display:none">
                <div class="section-title" id="lblHand">手牌（酒诡卡）</div>
                <div class="chips" id="handList"></div>
              </div>

              <div id="dialogueArea" style="display:none">
                <div class="section-title" id="lblDialogue">剧情 / 对话</div>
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
                <div class="section-title" id="lblActions">当前可执行动作</div>
                <div class="chips" id="actionsList"><span class="chip">暂无</span></div>
              </div>
            </div>
          </div>
        </div>

        <div class="json-drawer" id="rawJsonDrawer">
          <div class="json-drawer-hd">
            <span>GameJack 1.0 frame JSON</span>
            <button class="btn" onclick="copyRawJson()" id="btnCopyJson">复制</button>
            <button class="btn" id="btnCloseJson" onclick="toggleRawJson(false)">关闭</button>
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
        <button class="btn resume" id="btnExitReplay" onclick="exitReplayMode()">返回实时</button>
        <div class="replay-note" id="replayNote"></div>
      </div>

      <div id="eventsArea" class="events-bar">
        <span class="ev-label" id="lblEvents">增量事件</span>
        <div class="ev-list" id="eventsList"><span class="ev-empty">本帧无增量事件</span></div>
        <button class="btn" id="btnRawJson" onclick="toggleRawJson()" style="padding:2px 8px;font-size:11px;font-family:var(--mono)">JSON</button>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="card-hd">
      <span><span id="lblRightTitle">AI 操作与指挥</span> · <span id="thoughtBadge">等待连接</span></span>
      <span class="sub" id="dirMeta">持久指令 0 条</span>
    </div>
    <div class="ctrl-box">
      <div class="ctrl-row">
        <button class="btn danger" id="btnPause" disabled onclick="togglePause()">暂停 AI</button>
        <button class="btn" id="btnClearDir" onclick="clearDirectives()">清空指令</button>
      </div>
      <div class="ctrl-row">
        <input type="text" id="dirInput" placeholder="给 AI 发一句指令（例如：先点新游戏选普通难度）" onkeydown="if(event.key==='Enter')sendDirective()">
        <label class="chk"><input type="checkbox" id="dirPersist"> <span id="lblPersist">持久</span></label>
        <button class="btn primary" id="btnSendDir" onclick="sendDirective()">发送</button>
      </div>
    </div>
    <div class="feed" id="feed"></div>
    <div class="wire-panel" id="wirePanel">
      <div class="wire-hd">
        <span><span id="lblWireTitle">实时通信日志</span> (<span id="wireCount">0</span>)</span>
        <div class="wire-actions">
          <button class="btn active" id="fltAll" onclick="setWireFilter('all')">全部</button>
          <button class="btn" id="fltFrame" onclick="setWireFilter('frame')">frame</button>
          <button class="btn" id="fltAction" onclick="setWireFilter('action')">action</button>
          <button class="btn" id="fltStatus" onclick="setWireFilter('status')">status</button>
          <button class="btn" id="btnWirePause" onclick="toggleWirePause()">暂停</button>
          <button class="btn" id="btnWireExport" onclick="exportWireLog()">导出</button>
          <button class="btn" id="btnWireClear" onclick="clearWireLog()">清空</button>
        </div>
      </div>
      <div class="wire-log" id="wireLog"><div class="wire-empty">等待通信事件…</div></div>
    </div>
  </section>
</main>

<div class="modal-backdrop" id="aiModal" onclick="if(event.target===this)closeAiModal()">
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="aiModalTitle">
    <div class="modal-hd">
      <h2 id="aiModalTitle">接入 AI（API Key 直玩 / MCP / SDK）</h2>
      <button class="btn" id="btnRefreshAi" onclick="refreshAiConfig()">刷新状态</button>
      <button class="btn" id="btnCloseAi" onclick="closeAiModal()">关闭</button>
    </div>
    <div class="modal-bd">
      <div class="modal-status">
        <span class="badge" id="aiGameStatus">游戏 WS 检测中…</span>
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
        <button class="tab" id="tabCodex" onclick="selectAiTab('codex')">Codex TOML</button>
        <button class="tab" id="tabStdio" onclick="selectAiTab('stdio')">stdio JSON</button>
        <button class="tab" id="tabPrompt" onclick="selectAiTab('prompt')">Prompt</button>
        <button class="tab" id="tabSdk" onclick="selectAiTab('sdk')">SDK / WS</button>
      </div>

      <div class="direct-pane active" id="directAiPane">
        <div class="driver-stat">
          <span class="badge" id="aiDriverBadge">未启动</span>
          <span id="aiDriverStats">轮次 0 · 输入 0 tok · 输出 0 tok</span>
        </div>
        <div class="driver-err" id="aiDriverErr"></div>
        <div class="modal-grid2">
          <div class="modal-field">
            <label for="aiPreset" id="lblPreset">模型厂商预设</label>
            <div class="modal-row">
              <select id="aiPreset" onchange="onAiPresetChange()">
                <option value="deepseek">DeepSeek</option>
                <option value="openai">OpenAI</option>
                <option value="gemini">Google Gemini</option>
                <option value="anthropic">Anthropic Claude</option>
                <option value="openrouter">OpenRouter</option>
                <option value="lmstudio">LM Studio (本地免 Key)</option>
                <option value="custom">自定义 OpenAI 兼容</option>
              </select>
            </div>
          </div>
          <div class="modal-field">
            <label for="aiApiType" id="lblApiType">接口协议</label>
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
            <label for="aiModel" id="lblModel">模型名 (Model)</label>
            <div class="modal-row">
              <input type="text" id="aiModel" list="aiModelList" placeholder="deepseek-chat">
              <datalist id="aiModelList"></datalist>
            </div>
          </div>
        </div>
        <div class="modal-field">
          <label for="aiApiKey" id="lblApiKey">API Key（仅保存在当前进程内存，不写盘、不入 Git/回放）</label>
          <div class="modal-row">
            <input type="password" id="aiApiKey" placeholder="sk-..." autocomplete="off">
            <button class="btn" id="btnToggleApiKey" onclick="toggleAiApiKey()">显示</button>
          </div>
        </div>
        <div class="modal-field">
          <label for="srvThoughts" id="lblThoughts">AI 思考与意图（入座前设置）</label>
          <div class="modal-row">
            <select id="srvThoughts" disabled onchange="saveThoughtPolicy()">
              <option value="off">关闭（默认）</option>
              <option value="restricted" id="restrictedThoughts">仅授权观众</option>
              <option value="public">所有观众可见（含未认证观众）</option>
            </select>
          </div>
          <small id="thoughtHint" role="status">正在读取展示设置…</small>
        </div>
        <details id="aiAdvDetails" style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;background:rgba(15,23,42,.35)">
          <summary id="lblAdvSummary" style="cursor:pointer;font-size:12px;font-weight:600;color:var(--muted);user-select:none">高级设置（协议容错 / 高危保护 / AI 性格与观战节奏）</summary>
          <div style="display:flex;flex-direction:column;gap:8px;margin-top:10px">
            <div class="modal-grid2">
              <div class="modal-field">
                <label for="srvErrRecovery" id="lblErrRecovery">错误恢复模式（下次入座生效）</label>
                <div class="modal-row">
                  <select id="srvErrRecovery" onchange="saveServerOptions()">
                    <option value="legal_list">容错 · 附合法动作表（默认）</option>
                    <option value="stop">严格 · 出错即停</option>
                    <option value="silent">硬核 · 仅返回错误码</option>
                  </select>
                </div>
              </div>
              <div class="modal-field">
                <label id="lblSecGuard">安全保护（对所有 AI 生效）</label>
                <div class="modal-row" style="height:32px;align-items:center">
                  <label class="chk" style="font-size:12px"><input type="checkbox" id="srvDestructiveGuard" checked onchange="saveServerOptions()"> <span id="lblGuardChk">高危菜单保护（拦截删除存档等）</span></label>
                </div>
              </div>
            </div>
            <div class="modal-grid2">
              <div class="modal-field">
                <label for="aiPersona" id="lblPersona">AI 性格预设</label>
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
                <label for="aiStepDelay" id="lblPace">出招节奏 / 记忆轮数</label>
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
              <label for="aiMaxFailures" id="lblMaxFail">连续失败后自动暂停（严格模式首次出错即停）</label>
              <input type="number" id="aiMaxFailures" min="1" max="100" value="5">
            </div>
            <div class="modal-field">
              <label for="aiSystemPrompt" id="lblSysPrompt">自定义系统提示词（留空则沿用上方性格预设）</label>
              <textarea id="aiSystemPrompt" rows="2" placeholder="可选：自定义 AI 性格、解说口吻或策略偏好…" style="width:100%;resize:vertical;background:#090d16;color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;font-family:inherit"></textarea>
            </div>
            <div id="srvOptHint" style="font-size:11px;color:var(--muted);min-height:14px"></div>
          </div>
        </details>
        <div class="modal-ft">
          <span id="lblModalFooter">右侧显示动作和用量。开启思考展示后，观众还可查看 AI 提供的简短说明。</span>
          <div style="display:flex;gap:6px;flex-shrink:0">
            <button class="btn danger" id="btnStopBuiltinAi" onclick="stopBuiltinAi()" style="display:none">停止 AI</button>
            <button class="btn primary" id="btnStartBuiltinAi" onclick="startBuiltinAi()">启动内置 AI</button>
          </div>
        </div>
      </div>

      <div class="mcp-pane" id="mcpAiPane">
        <p id="mcpDesc">外部客户端通过 GameJack 1.0 SDK 的 stdio 工具或原生 WebSocket 接入。请先停止/退出内置 AI，避免占用同一席位。网页指令与暂停仅控制内置 AI。</p>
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
const webToken = document.querySelector('meta[name="gj-web-token"]').content;
async function webFetch(url, options = {}) {
  const dest = new URL(url, location.href);
  if (dest.origin !== location.origin) throw new Error('只允许访问本机控制台');
  const headers = new Headers(options.headers);
  headers.set('Authorization', 'Bearer ' + webToken);
  return fetch(dest, {...options, headers, redirect: 'error', credentials: 'omit', mode: 'same-origin'});
}

let isPaused = false;
let currentView = 'public';
let persistCount = 0;
let lastIntent = '';
let lastThoughtBySeat = {};
let humanStream = null;
let lastRenderedFrame = null;
let liveLatestFrame = null;
let serverShutDown = false;
let uiLang = 'zh';
let lastDriverStatus = null;
let lastThoughtPolicyData = null;

try {
  if (typeof localStorage !== 'undefined') {
    const savedLang = localStorage.getItem('pukey_gj_lang');
    if (savedLang === 'en' || savedLang === 'zh') uiLang = savedLang;
  }
} catch {}

const I18N = {
  zh: {
    brandTitle: '酒鬼女神的酒诡 — GameJack 旁观与人类指挥台',
    brandSub: 'GameJack 1.0 · 仅传递游戏数据，无画面上传',
    btnConnectAi: '接入 AI',
    btnQuitAi: '让 AI 退出',
    btnShutdown: '关闭服务',
    btnLang: 'EN',
    grpView: '视角',
    tabPublic: '公开观战',
    tabSeat: '玩家视角',
    tabGod: '上帝视角',
    grpMode: '视图',
    btnCapture: '同屏对比',
    btnCaptureStop: '停止对比',
    grpReplay: '回放',
    btnReplayToggle: '时间轴',
    btnReplayExit: '退出回放',
    btnImportReplay: '导入',
    btnExportReplay: '导出',
    lblStageTitle: '当前语义画面',
    lblMode: '模式',
    lblTurn: '回合',
    lblGold: '金币',
    lblView: '视角',
    lblHumanPane: '人类视角 · 游戏窗口实时采集',
    lblHumanSub: '仅浏览器本地渲染 · 零像素传给 AI',
    lblAiPane: '观战数据',
    lblPlayerMeter: '人类玩家',
    lblDemonMeter: '恶魔酒保',
    lblGlasses: '桌面酒杯',
    lblHand: '手牌（酒诡卡）',
    lblDialogue: '剧情 / 对话',
    lblActions: '当前可执行动作',
    lblEvents: '增量事件',
    btnCopyJson: '复制',
    btnCloseJson: '关闭',
    btnExitReplay: '返回实时',
    lblRightTitle: 'AI 操作与指挥',
    btnPause: '暂停 AI',
    btnResume: '继续 AI',
    btnClearDir: '清空指令',
    dirPlaceholder: '给 AI 发一句指令（例如：先点新游戏选普通难度）',
    lblPersist: '持久',
    btnSendDir: '发送',
    lblWireTitle: '实时通信日志',
    fltAll: '全部',
    wirePause: '暂停',
    wireResume: '继续',
    wireExport: '导出',
    wireClear: '清空',
    wireEmpty: '等待通信事件…',
    aiModalTitle: '接入 AI（API Key 直玩 / MCP / SDK）',
    btnRefreshAi: '刷新状态',
    btnCloseAi: '关闭',
    btnLaunchGame: '启动游戏',
    btnInstallMod: '安装 Mod',
    btnUninstallMod: '卸载 Mod',
    tabDirect: 'API Key 直玩',
    tabCodex: 'Codex TOML',
    tabStdio: 'stdio JSON',
    tabPrompt: 'Prompt',
    tabSdk: 'SDK / WS',
    lblPreset: '模型厂商预设',
    lblApiType: '接口协议',
    lblModel: '模型名 (Model)',
    lblApiKey: 'API Key（仅保存在当前进程内存，不写盘、不入 Git/回放）',
    lblThoughts: 'AI 思考与意图（入座前设置）',
    lblAdvSummary: '高级设置（协议容错 / 高危保护 / AI 性格与观战节奏）',
    lblErrRecovery: '错误恢复模式（下次入座生效）',
    lblSecGuard: '安全保护（对所有 AI 生效）',
    lblGuardChk: '高危菜单保护（拦截删除存档等）',
    lblPersona: 'AI 性格预设',
    lblPace: '出招节奏 / 记忆轮数',
    lblMaxFail: '连续失败后自动暂停（严格模式首次出错即停）',
    lblSysPrompt: '自定义系统提示词（留空则沿用上方性格预设）',
    lblModalFooter: '右侧显示动作和用量。开启思考展示后，观众还可查看 AI 提供的简短说明。',
    btnStopBuiltinAi: '停止 AI',
    btnStartBuiltinAi: '启动内置 AI',
    btnRestartBuiltinAi: '重新启动',
    mcpDesc: '外部客户端通过 GameJack 1.0 SDK 的 stdio 工具或原生 WebSocket 接入。请先停止/退出内置 AI，避免占用同一席位。网页指令与暂停仅控制内置 AI。',
    btnCopyConfig: '复制当前配置',
    shutdownConfirm: '确定要关闭本地控制台和内嵌游戏服务吗？（关闭后需重新运行 start.bat 启动）',
    serverStopped: '服务已关闭',
    aiQuitDone: '已停止内置 AI 并释放玩家席位',
    aiQuitFail: '让 AI 退出失败',
    keyOptional: '本地服务可留空 (Optional)',
    viewNames: {public: '公开观战', seat: '玩家视角', omniscient: '上帝视角'},
    driverLabels: {'未接入': '未接入', '运行中': '运行中', '已暂停': '已暂停', '异常': '异常'},
    thoughtLabels: {off: '思考关闭', restricted: '思考仅授权可见', public: '思考公开', ext: '外接服务'},
  },
  en: {
    brandTitle: 'PUKEY GODDESS — GameJack Spectator & Command Deck',
    brandSub: 'GameJack 1.0 · Semantic-only stream, zero pixels sent to AI',
    btnConnectAi: 'Connect AI',
    btnQuitAi: 'Quit AI',
    btnShutdown: 'Shutdown',
    btnLang: '中文',
    grpView: 'View',
    tabPublic: 'Public',
    tabSeat: 'Seat',
    tabGod: 'Omniscient',
    grpMode: 'Split',
    btnCapture: 'Compare',
    btnCaptureStop: 'Stop Split',
    grpReplay: 'Replay',
    btnReplayToggle: 'Timeline',
    btnReplayExit: 'Exit Replay',
    btnImportReplay: 'Import',
    btnExportReplay: 'Export',
    lblStageTitle: 'Live Semantic View',
    lblMode: 'Mode',
    lblTurn: 'Turn',
    lblGold: 'Coins',
    lblView: 'View',
    lblHumanPane: 'Human View · Local Window Capture',
    lblHumanSub: 'Rendered locally in browser · 0 pixels sent to AI',
    lblAiPane: 'Spectator Data',
    lblPlayerMeter: 'Player',
    lblDemonMeter: 'Demon Bartender',
    lblGlasses: 'Table Glasses',
    lblHand: 'Hand (Trick Cards)',
    lblDialogue: 'Dialogue',
    lblActions: 'Legal Actions',
    lblEvents: 'Events',
    btnCopyJson: 'Copy',
    btnCloseJson: 'Close',
    btnExitReplay: 'Back to Live',
    lblRightTitle: 'AI Control & Feed',
    btnPause: 'Pause AI',
    btnResume: 'Resume AI',
    btnClearDir: 'Clear',
    dirPlaceholder: 'Send a directive to built-in AI (e.g. play cautiously)',
    lblPersist: 'Persist',
    btnSendDir: 'Send',
    lblWireTitle: 'Live Wire Log',
    fltAll: 'All',
    wirePause: 'Pause',
    wireResume: 'Resume',
    wireExport: 'Export',
    wireClear: 'Clear',
    wireEmpty: 'Waiting for wire events…',
    aiModalTitle: 'Connect AI (API Key / MCP / SDK)',
    btnRefreshAi: 'Refresh',
    btnCloseAi: 'Close',
    btnLaunchGame: 'Launch Game',
    btnInstallMod: 'Install Mod',
    btnUninstallMod: 'Uninstall Mod',
    tabDirect: 'API Key Direct',
    tabCodex: 'Codex TOML',
    tabStdio: 'stdio JSON',
    tabPrompt: 'Prompt',
    tabSdk: 'SDK / WS',
    lblPreset: 'Provider Preset',
    lblApiType: 'API Protocol',
    lblModel: 'Model',
    lblApiKey: 'API Key (RAM only, never written to disk or replays)',
    lblThoughts: 'AI Thoughts & Intent (set before joining)',
    lblAdvSummary: 'Advanced (Error Recovery / Destructive Guard / Persona & Pace)',
    lblErrRecovery: 'Error Recovery (next join)',
    lblSecGuard: 'Safety Guard (all AIs)',
    lblGuardChk: 'Block destructive menu buttons (e.g. Delete Save)',
    lblPersona: 'AI Persona',
    lblPace: 'Step Delay / Memory Turns',
    lblMaxFail: 'Auto-pause after consecutive failures',
    lblSysPrompt: 'Custom System Prompt (blank = use persona preset)',
    lblModalFooter: 'Actions & token usage appear on the right. Notes show only when enabled.',
    btnStopBuiltinAi: 'Stop AI',
    btnStartBuiltinAi: 'Start Built-in AI',
    btnRestartBuiltinAi: 'Restart AI',
    mcpDesc: 'Connect external clients via GameJack 1.0 SDK stdio MCP or raw WebSocket. Stop/Quit built-in AI first to free the seat.',
    btnCopyConfig: 'Copy Config',
    shutdownConfirm: 'Shut down the local dashboard and embedded game server? (Re-run start.bat to restart.)',
    serverStopped: 'Server stopped',
    aiQuitDone: 'Stopped built-in AI and freed player seats',
    aiQuitFail: 'Quit AI failed',
    keyOptional: 'Optional for local server',
    viewNames: {public: 'Public', seat: 'Seat', omniscient: 'Omniscient'},
    driverLabels: {'未接入': 'Idle', '运行中': 'Running', '已暂停': 'Paused', '异常': 'Error'},
    thoughtLabels: {off: 'Thoughts Off', restricted: 'Restricted', public: 'Thoughts Public', ext: 'External Server'},
  },
};

function tr() { return I18N[uiLang] || I18N.zh; }

function applyLang() {
  const t = tr();
  const ids = [
    'brandTitle', 'brandSub', 'btnConnectAi', 'btnQuitAi', 'btnShutdown', 'btnLang',
    'grpView', 'tabPublic', 'tabSeat', 'tabGod', 'grpMode', 'grpReplay',
    'btnImportReplay', 'btnExportReplay', 'lblStageTitle', 'lblMode', 'lblTurn', 'lblGold', 'lblView',
    'lblHumanPane', 'lblHumanSub', 'lblAiPane', 'lblPlayerMeter', 'lblDemonMeter',
    'lblGlasses', 'lblHand', 'lblDialogue', 'lblActions', 'lblEvents',
    'btnCopyJson', 'btnCloseJson', 'btnExitReplay', 'lblRightTitle', 'btnClearDir',
    'lblPersist', 'btnSendDir', 'lblWireTitle', 'fltAll', 'aiModalTitle',
    'btnRefreshAi', 'btnCloseAi', 'btnLaunchGame', 'btnInstallMod', 'btnUninstallMod',
    'tabDirect', 'tabCodex', 'tabStdio', 'tabPrompt', 'tabSdk',
    'lblPreset', 'lblApiType', 'lblModel', 'lblApiKey', 'lblThoughts',
    'lblAdvSummary', 'lblErrRecovery', 'lblSecGuard', 'lblGuardChk', 'lblPersona',
    'lblPace', 'lblMaxFail', 'lblSysPrompt', 'lblModalFooter', 'btnStopBuiltinAi',
    'mcpDesc', 'btnCopyConfig',
  ];
  for (const id of ids) {
    const node = document.getElementById(id);
    if (node && t[id] != null) node.textContent = t[id];
  }
  document.getElementById('dirInput').placeholder = t.dirPlaceholder;
  document.getElementById('btnCapture').textContent = humanStream ? t.btnCaptureStop : t.btnCapture;
  document.getElementById('btnReplayToggle').textContent = replayMode ? t.btnReplayExit : t.btnReplayToggle;
  document.getElementById('btnWirePause').textContent = wirePaused ? t.wireResume : t.wirePause;
  document.getElementById('btnWireExport').textContent = t.wireExport;
  document.getElementById('btnWireClear').textContent = t.wireClear;
  document.getElementById('stView').textContent = t.viewNames[currentView] || t.viewNames.public;
  if (lastDriverStatus) renderDriverStatus(lastDriverStatus);
  else {
    document.getElementById('btnPause').textContent = isPaused ? t.btnResume : t.btnPause;
    document.getElementById('btnStartBuiltinAi').textContent = t.btnStartBuiltinAi;
  }
  if (lastThoughtPolicyData) renderThoughtPolicy(lastThoughtPolicyData);
  if (aiTab !== 'direct') renderAiSnippet();
  renderWireLog();
  try {
    if (document.documentElement) document.documentElement.lang = uiLang === 'en' ? 'en' : 'zh-CN';
  } catch {}
}

function toggleLang() {
  uiLang = uiLang === 'zh' ? 'en' : 'zh';
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem('pukey_gj_lang', uiLang);
  } catch {}
  applyLang();
}

/* ---- Live Wire Log ---- */
let wireEntries = [];
let wireFilter = 'all';
let wirePaused = false;

function pushWireLog(cat, summary, rawObj) {
  if (wirePaused) return;
  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  const ts = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  wireEntries.unshift({ts, cat, summary, raw: rawObj});
  if (wireEntries.length > 200) wireEntries.pop();
  renderWireLog();
}

function renderWireLog() {
  const countEl = document.getElementById('wireCount');
  const box = document.getElementById('wireLog');
  if (!box || !countEl) return;
  const list = wireFilter === 'all' ? wireEntries : wireEntries.filter(e => e.cat === wireFilter);
  countEl.textContent = String(list.length);
  if (!list.length) {
    box.innerHTML = `<div class="wire-empty">${esc(tr().wireEmpty)}</div>`;
    return;
  }
  box.innerHTML = list.slice(0, 100).map(e =>
    `<div class="wire-row"><span class="wire-ts">${esc(e.ts)}</span><span class="wire-tag ${esc(e.cat)}">${esc(e.cat)}</span><span>${esc(e.summary)}</span></div>`
  ).join('');
}

function setWireFilter(flt) {
  wireFilter = flt;
  document.getElementById('fltAll').classList.toggle('active', flt === 'all');
  document.getElementById('fltFrame').classList.toggle('active', flt === 'frame');
  document.getElementById('fltAction').classList.toggle('active', flt === 'action');
  document.getElementById('fltStatus').classList.toggle('active', flt === 'status');
  renderWireLog();
}

function toggleWirePause() {
  wirePaused = !wirePaused;
  const btn = document.getElementById('btnWirePause');
  btn.textContent = wirePaused ? tr().wireResume : tr().wirePause;
  btn.classList.toggle('active', wirePaused);
}

function clearWireLog() {
  wireEntries = [];
  renderWireLog();
}

function exportWireLog() {
  if (typeof Blob === 'undefined' || typeof URL === 'undefined') return;
  const lines = wireEntries.slice().reverse().map(e => JSON.stringify({ts: e.ts, cat: e.cat, summary: e.summary, data: e.raw}));
  const blob = new Blob([lines.join('\n') + (lines.length ? '\n' : '')], {type: 'application/x-ndjson'});
  const obj = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = obj;
  link.download = 'pukey_gj_wire_log.jsonl';
  link.click();
  setTimeout(() => URL.revokeObjectURL(obj), 1000);
}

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
    pick_cup: '选杯 ' + ({left:'左',mid:'中',right:'右'}[p.cup] || p.cup || ''),
    select_glass: p.slot ? `选杯：${p.slot}` : '选杯',
    use_trick: p.index != null ? `使用酒诡卡 #${p.index}` : '使用酒诡卡',
    cancel_trick: '取消酒诡目标选择',
    skip_trick: '跳过酒诡卡',
    toggle_discard: p.index != null ? `勾选/取消弃牌 #${p.index}` : '勾选/取消弃牌',
    confirm_discard: '确认弃牌',
    search_interact: p.spot ? `调查：${p.spot}` : '调查地点',
    ui_back: '返回 / 关闭界面',
    open_game_menu: '打开菜单',
    open_help: p.topic ? `查看帮助：${p.topic}` : '查看帮助',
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
  await webFetch('/view', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({view: mode})
  });
}

const viewNames = {public:'公开观战', seat:'玩家视角', omniscient:'上帝视角'};

function renderViewTabs(mode) {
  currentView = mode;
  document.getElementById('tabPublic').classList.toggle('active', mode === 'public');
  document.getElementById('tabSeat').classList.toggle('active', mode === 'seat');
  document.getElementById('tabGod').classList.toggle('god-active', mode === 'omniscient');
  document.getElementById('stView').textContent = viewNames[mode] || '公开观战';
}

async function togglePause() {
  const res = await webFetch('/pause', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({paused: !isPaused})
  });
  const data = await res.json();
  if (data.status) renderDriverStatus(data.status);
}

async function quitAi() {
  const btn = document.getElementById('btnQuitAi');
  btn.disabled = true;
  try {
    const res = await webFetch('/ai/quit', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || tr().aiQuitFail);
    if (data.status) renderDriverStatus(data.status);
    const detail = `${tr().aiQuitDone}${data.disconnected ? ` (${data.disconnected})` : ''}`;
    addFeed('directive', 'AI', detail);
    pushWireLog('status', detail, {disconnected: data.disconnected, released: data.released});
    refreshServerOptions();
  } catch (err) {
    addFeed('directive', tr().aiQuitFail, String(err));
    pushWireLog('status', `${tr().aiQuitFail}: ${err}`, {error: String(err)});
  } finally {
    btn.disabled = false;
  }
}

async function shutdownServer() {
  if (typeof window !== 'undefined' && window.confirm && !window.confirm(tr().shutdownConfirm)) return;
  const btn = document.getElementById('btnShutdown');
  btn.disabled = true;
  try {
    const res = await webFetch('/server/shutdown', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || 'Shutdown failed');
    serverShutDown = true;
    const b = document.getElementById('connBadge');
    b.textContent = tr().serverStopped;
    b.className = 'badge warn';
    addFeed('directive', 'System', tr().serverStopped);
    pushWireLog('status', tr().serverStopped, data);
  } catch (err) {
    btn.disabled = false;
    addFeed('directive', 'Shutdown', String(err));
  }
}

async function resetMock() {
  const btn = document.getElementById('resetRoom');
  const hint = document.getElementById('resetHint');
  btn.disabled = true;
  hint.textContent = '重置中…';
  try {
    const res = await webFetch('/mock/reset', {method:'POST', body:'{}'});
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error(data.error || '重置失败');
    hint.textContent = '已重置，等待玩家入座。';
    renderDriverStatus(data.status);
  } catch (err) {
    hint.textContent = String(err);
  } finally {
    btn.disabled = false;
  }
}

async function exportReplay() {
  const res = await webFetch('/export-replay');
  if (!res.ok) return addFeed('directive', '导出失败', String(res.status));
  const obj = URL.createObjectURL(await res.blob());
  const link = document.createElement('a');
  link.href = obj;
  link.download = 'pukey_gj_replay.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(obj), 1000);
}

async function sendDirective() {
  const inp = document.getElementById('dirInput');
  const text = inp.value.trim();
  if (!text) return;
  const persistent = document.getElementById('dirPersist').checked;
  const res = await webFetch('/directive', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({text, persistent})
  });
  if (res.ok) inp.value = '';
}

async function clearDirectives() {
  await webFetch('/directive', {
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
  const w = f.state || {};
  const sp = w.player || f.self?.public || {};
  const spr = w.players?.player_1?.private || f.self?.private || {};
  const opp = w.bartender || w.opponents?.[0] || {};
  const mode = w.mode || f.phase || 'playing';
  const viewLabel = viewNames[f.view] || viewNames.public;

  document.getElementById('frameMeta').textContent = 'seq ' + (f.seq ?? '-') + ' · ' + mode + ' · ' + viewLabel;
  document.getElementById('stMode').textContent = mode;
  document.getElementById('stTurn').textContent = w.turn != null ? `T${w.turn}` : '-';
  document.getElementById('stGold').textContent = w.coins != null ? `${w.coins}` : (sp.gold != null ? `${sp.gold}` : '-');
  document.getElementById('stView').textContent = viewLabel;

  const flagEl = document.getElementById('stFlag');
  const flags = [];
  if (w.dialogue && w.dialogue.visible) flags.push('对话中');
  if (mode === 'trick_target') flags.push('酒诡选目标');
  if (mode === 'search_mode') flags.push('3D 探索');
  if (f.phase === 'finished') flags.push('本局已结束');
  if (sp.busted) flags.push('人类醉倒');
  if (opp.busted) flags.push('恶魔醉倒');
  if (flags.length) {
    flagEl.style.display = 'inline-flex';
    flagEl.textContent = flags.join(' · ');
  } else {
    flagEl.style.display = 'none';
  }

  document.getElementById('summaryText').textContent = w.summary || (mode === 'waiting' ? '等待玩家入座。可点击「接入 AI」启动内置玩家。' : mode);
  const rawDrawer = document.getElementById('rawJsonDrawer');
  if (rawDrawer && rawDrawer.classList.contains('open')) {
    document.getElementById('rawJson').textContent = JSON.stringify(f, null, 2);
  }

  const hasStats = (sp.alcohol_max || 0) > 0 || (opp.alcohol_max || 0) > 0;
  document.getElementById('barsArea').style.display = hasStats ? 'grid' : 'none';
  if (!hasStats) {
    document.getElementById('pAlc').textContent = document.getElementById('bAlc').textContent = '-';
    document.getElementById('pBar').style.width = document.getElementById('bBar').style.width = '0%';
  } else {
    const pm = sp.alcohol_max || 1, pa = sp.alcohol || 0;
    const bm = opp.alcohol_max || 1, ba = opp.alcohol || 0;
    document.getElementById('pAlc').textContent = `${pa} / ${pm}${sp.busted ? ' (醉倒!)' : ''}`;
    document.getElementById('bAlc').textContent = `${ba} / ${bm}${opp.busted ? ' (醉倒!)' : ''}`;
    document.getElementById('pBar').style.width = Math.min(100, Math.round(pa * 100 / pm)) + '%';
    document.getElementById('bBar').style.width = Math.min(100, Math.round(ba * 100 / bm)) + '%';
  }

  const glasses = Array.isArray(w.glasses) ? w.glasses : [];
  const godGlasses = w.revealed?.glasses || [];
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
  document.getElementById('dialogueText').textContent = hasDlg ? dlg.text : '';

  const ui = w.ui;
  const btns = (ui && Array.isArray(ui.buttons)) ? ui.buttons : [];
  document.getElementById('uiArea').style.display = ui ? 'block' : 'none';
  if (!ui) {
    document.getElementById('uiTitle').textContent = '';
    document.getElementById('uiButtons').innerHTML = '';
  } else {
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
  if (!showSearch) {
    document.getElementById('searchSpots').innerHTML = '';
    document.getElementById('searchTitle').textContent = '';
  } else {
    const godSpots = Object.fromEntries((w.revealed?.search_spots || []).map(x => [x.point_id, x.true_soul_id]));
    document.getElementById('searchTitle').textContent = `3D 酒吧探索地点（剩余调查 ${srch.remaining_searches ?? '-'}/${srch.max_searches ?? '-'}）`;
    document.getElementById('searchSpots').innerHTML = spots.map(s => {
      const soul = godSpots[s.point_id];
      return `<span class="chip spot ${s.interacted ? 'done' : ''}">${esc(s.spot)} (${esc(s.label)})${soul ? ' [灵魂:' + esc(soul) + ']' : ''}</span>`;
    }).join('');
  }

  const acts = Array.isArray(f.actions) ? f.actions : [];
  document.getElementById('actionsList').innerHTML = acts.length
    ? acts.map(a => `<span class="chip action">${esc(a.name)}: ${esc(a.label || '')}</span>`).join('')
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
  if (replayIdx >= replayFrames.length - 1) seekReplay(0);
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
    if (!d || d.seq == null) continue;
    if (Number(d.seq) <= Number(frameId)) best = d;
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
  const mode = f.state?.mode || f.phase || '-';
  document.getElementById('replayInfo').textContent = `${replayIdx + 1} / ${replayFrames.length} · #${f.seq ?? '-'} · ${mode}`;
  const noteEl = document.getElementById('replayNote');
  const matched = findMatchingThought(f.seq) || {};
  const speakerNotes = Object.keys({...f.thoughts, ...f.intents}).map(seat =>
    [seat, f.intents?.[seat], f.thoughts?.[seat]].filter(Boolean).join(' · '));
  if (Object.keys(matched).length || speakerNotes.length) {
    const ex = formatExecution(matched.action || matched.tool, matched.params);
    const parts = [];
    if (ex) parts.push(`计划：${ex}`);
    if (matched.intent) parts.push(`意图：${matched.intent}`);
    if (matched.outcome && matched.outcome.summary) parts.push(`实际：${matched.outcome.summary}`);
    if (matched.thought) parts.push(`思考：${matched.thought}`);
    noteEl.textContent = parts.concat(speakerNotes).join(' ｜ ') || matched.reason || '';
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
    const res = await webFetch('/replay-data');
    if (!res.ok) throw new Error('无法拉取回放数据');
    const data = await res.json();
    const {frames, thoughts} = unpackReplay(data.history || []);
    enterReplayMode(frames, thoughts, false);
  } catch (err) {
    addFeed('directive', '回放失败', String(err));
  }
}

function unpackReplay(history) {
  const frames = [], thoughts = [];
  for (const rec of history) {
    const ev = rec?.event || rec;
    if (!ev || typeof ev !== 'object') continue;
    if (['driver_action','thought','directive'].includes(ev.type)) {
      thoughts.push(ev);
      continue;
    }
    const frame = ev.type === 'state' ? ev.frame : ev;
    if (frame?.type === 'frame') frames.push(frame);
    if (!frame?.type && frame?.state && Number.isInteger(frame.seq)) {
      frames.push({type:'frame', seq:frame.seq, state:frame.state, actions:[]});
    }
    // Accept local v0.4 recordings for display only. No legacy wire messages.
    if (frame?.type === 'semantic_frame') {
      frames.push({type:'frame', seq:frame.frame_id, view:frame.spectator_view,
        state:{...frame.world, summary:frame.summary_text, revealed:frame.god_view},
        self:frame.self, actions:[], events:frame.events});
    }
  }
  return {frames, thoughts};
}

function importReplayFile(input) {
  const file = input.files?.[0];
  input.value = '';
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const text = String(reader.result || '').trim();
      const data = file.name.toLowerCase().endsWith('.jsonl')
        ? text.split(/\r?\n/).filter(s => s.trim()).map(s => JSON.parse(s)) : JSON.parse(text);
      const {frames, thoughts} = unpackReplay(Array.isArray(data) ? data
        : data.history || [...(data.frames || []), ...(data.thoughts || [])]);
      if (!frames.length) throw new Error('回放文件中未找到可显示的画面');
      enterReplayMode(frames, thoughts, true);
      addFeed('thought', '离线回放', '已导入 ' + file.name + '（共 ' + frames.length + ' 帧）');
    } catch (err) {
      addFeed('directive', '导入失败', String(err));
    }
  };
  reader.readAsText(file, 'utf-8');
}

/* ---- AI Connect Modal (Built-in AI + Mod Manager + MCP Config) ---- */
let aiCfg = {};
let aiTab = 'direct';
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
  document.getElementById('aiApiKey').placeholder = p.needs_key === false ? tr().keyOptional : 'sk-...';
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
  lastDriverStatus = st;
  const label = st.label;
  const displayLabel = uiLang === 'en' ? (tr().driverLabels[label] || label) : label;
  const reason = st.last_error || (st.paused ? st.pause_reason : '') || '';
  const badge = document.getElementById('aiDriverBadge');
  const top = document.getElementById('pauseBadge');
  badge.textContent = displayLabel + (st.running ? ' · ' + (st.model || st.provider) : '');
  if (uiLang === 'en') {
    top.textContent = 'AI ' + displayLabel;
  } else {
    top.textContent = 'AI ' + label;
  }
  top.title = reason;
  top.className = badge.className = 'badge ' + (label === '运行中' ? 'ok' : 'warn');
  isPaused = !!(st.running && st.paused);
  const btn = document.getElementById('btnPause');
  btn.disabled = !st.running;
  btn.textContent = isPaused ? tr().btnResume : tr().btnPause;
  btn.className = isPaused ? 'btn resume' : 'btn danger';
  document.getElementById('aiDriverStats').textContent = uiLang === 'en'
    ? `Turns ${st.turns ?? 0} · In ${st.in_tokens ?? 0} tok · Out ${st.out_tokens ?? 0} tok`
    : `轮次 ${st.turns ?? 0} · 输入 ${st.in_tokens ?? 0} tok · 输出 ${st.out_tokens ?? 0} tok`;
  document.getElementById('btnStopBuiltinAi').style.display = st.running ? 'inline-block' : 'none';
  document.getElementById('btnStartBuiltinAi').textContent = st.running ? tr().btnRestartBuiltinAi : tr().btnStartBuiltinAi;
  const errEl = document.getElementById('aiDriverErr');
  if (reason) {
    errEl.style.display = 'block';
    errEl.textContent = reason;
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

let thoughtPolicy = null;
function renderThoughtPolicy(data) {
  lastThoughtPolicyData = data;
  thoughtPolicy = data.expose_thoughts ?? null;
  const labels = tr().thoughtLabels;
  const select = document.getElementById('srvThoughts');
  select.value = thoughtPolicy || 'off';
  select.disabled = !data.managed || data.strict_isolation;
  document.getElementById('restrictedThoughts').disabled = !data.can_restrict;
  document.getElementById('thoughtBadge').textContent = labels[thoughtPolicy] || labels.ext;
  document.getElementById('thoughtHint').textContent = uiLang === 'en'
    ? (data.strict_isolation ? 'Locked off by strict isolation.'
      : !data.managed ? 'Managed by the external GameJack server.'
      : thoughtPolicy === 'public' ? 'Visible to all observers (including unauthenticated). Avoid secrets in directives.'
      : thoughtPolicy === 'restricted' ? 'Switch to an authorized Seat or Omniscient view to inspect notes.'
      : 'Built-in AI does not request commentary when off. Switching clears the timeline.')
    : (data.strict_isolation ? '严格隔离已锁定，禁止展示。'
      : !data.managed ? '展示权限由外接游戏服务管理。'
      : thoughtPolicy === 'public' ? '所有观众均可查看并录制。请勿在指令中填写敏感信息。'
      : thoughtPolicy === 'restricted' ? '切换到已授权的玩家或上帝视角查看。'
      : '关闭时内置 AI 不请求思考与意图。切换展示范围会清空当前时间轴。');
}

async function saveThoughtPolicy() {
  const select = document.getElementById('srvThoughts');
  const mode = select.value;
  select.value = thoughtPolicy || 'off';
  if (mode === 'public' && !window.confirm('所有观众都能查看并录制各席位的思考与意图，可能包含私有信息。确认公开？')) return;
  select.disabled = true;
  try {
    const res = await webFetch('/server/thoughts', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({expose_thoughts: mode}),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error(data.error || '切换失败');
    renderThoughtPolicy(data);
  } catch (err) {
    await refreshServerOptions();
    document.getElementById('thoughtHint').textContent = err.message;
  }
}

async function refreshServerOptions() {
  try {
    const res = await webFetch('/server/options');
    if (!res.ok) return;
    const data = await res.json();
    if (data.ok === false) return;
    renderThoughtPolicy(data);
    document.getElementById('srvErrRecovery').disabled = !data.managed;
    document.getElementById('srvDestructiveGuard').disabled = !data.managed;
    if (!data.managed) document.getElementById('srvOptHint').textContent = '外接服务请在服务端调整选项。';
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
    const res = await webFetch('/server/options', {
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
    const res = await webFetch('/ai/status');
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
    max_failures: Number(document.getElementById('aiMaxFailures').value || 5),
  };
  try {
    const res = await webFetch('/ai/start', {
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
    document.getElementById('aiApiKey').value = '';
    renderDriverStatus(data.status);
  } catch (err) {
    errEl.style.display = 'block';
    errEl.textContent = String(err);
  }
}

async function stopBuiltinAi() {
  try {
    const res = await webFetch('/ai/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    const data = await res.json();
    if (data.status) renderDriverStatus(data.status);
  } catch {}
}

function renderAiSnippet() {
  const command = aiCfg.command || 'gj';
  const args = aiCfg.args || ['mcp'];
  const wsUri = aiCfg.ws_uri || 'ws://127.0.0.1:8767';
  const httpBase = wsUri.replace(/^ws(s?):\/\//, 'http$1://');
  const hint = document.getElementById('aiConfigHint');
  let txt;
  if (aiTab === 'prompt') {
    txt = [
      '请使用 GameJack 1.0 玩《酒鬼女神的酒诡》。',
      '先调用 gamejack_join，再按需调用 gamejack_state 或 gamejack_wait。',
      '仅根据 self、state、events 和 actions 决策。不要点击标有 destructive 的操作。',
      '调用 gamejack_act 时明确填写决策帧的 seq、动作 name 和 params。选杯用 pick_cup。',
      '如果动作被拒绝，先读取最新状态。连续失败时停止并说明原因。'
    ].join('\n');
    hint.textContent = uiLang === 'en' ? 'Paste into any GameJack MCP client.' : '复制给接入 MCP 的客户端。';
  } else if (aiTab === 'sdk') {
    txt = [
      '# 1. Python SDK (GameJackClient)',
      'import asyncio',
      'from gamejack import GameJackClient',
      '',
      'async def main():',
      `    async with GameJackClient(${JSON.stringify(wsUri)}) as client:`,
      '        joined = await client.connect(name="my-agent")',
      '        frame = await client.recv_frame()',
      '        ack = await client.act("pick_cup", {"cup": "mid"}, seq=frame["seq"])',
      '        print(ack)',
      '',
      'asyncio.run(main())',
      '',
      '# 2. Raw WebSocket v1.0 JSON',
      `# WS:   ${wsUri}`,
      `# HTTP: ${httpBase}/health  |  /query/state  |  /query/hand  (Authorization: Bearer <token>)`,
      '{"type":"join","v":"1.0","name":"my-agent"}',
      '{"type":"action","id":"a1","seq":1,"name":"pick_cup","params":{"cup":"mid"}}',
      '',
      '# 3. Black-box conformance check (on an empty room)',
      `gj check ${wsUri} --players 1`,
    ].join('\n');
    hint.textContent = uiLang === 'en'
      ? 'Works with Python SDK or any language WebSocket client.'
      : '适用于自写 Python Agent、启发式脚本或任意语言原生 WebSocket 客户端。';
  } else {
    txt = aiTab === 'codex'
      ? ['[mcp_servers.gamejack_pukey]', 'command = ' + JSON.stringify(command),
         'args = ' + JSON.stringify(args)].join('\n')
      : JSON.stringify({mcpServers: {gamejack_pukey: {command, args}}}, null, 2);
    hint.textContent = command === 'gj'
      ? (uiLang === 'en' ? 'Requires GameJack 1.0 SDK installed in the client environment.' : '需在客户端环境中安装 GameJack 1.0 SDK。')
      : (uiLang === 'en' ? 'Uses the GameJack 1.0 SDK from the current Python environment.' : '使用当前 Python 环境中的 GameJack 1.0 SDK。');
  }
  document.getElementById('aiConfigCode').textContent = txt;
}

function selectAiTab(tab) {
  aiTab = tab;
  const isDirect = tab === 'direct';
  document.getElementById('tabDirect').classList.toggle('active', isDirect);
  document.getElementById('tabCodex').classList.toggle('active', tab === 'codex');
  document.getElementById('tabStdio').classList.toggle('active', tab === 'stdio');
  document.getElementById('tabPrompt').classList.toggle('active', tab === 'prompt');
  document.getElementById('tabSdk').classList.toggle('active', tab === 'sdk');
  document.getElementById('directAiPane').classList.toggle('active', isDirect);
  document.getElementById('mcpAiPane').classList.toggle('active', !isDirect);
  if (!isDirect) renderAiSnippet();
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

function copyAiConfig() {
  copyTextWithFeedback(document.getElementById('aiConfigCode').textContent, 'btnCopyConfig', '已复制');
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
    const res = await webFetch('/mod/status');
    if (res.ok) renderModStatus(await res.json());
  } catch {}
}

async function modAction(endpoint, btnId) {
  const btn = document.getElementById(btnId);
  const orig = btn.textContent;
  btn.disabled = true;
  try {
    const res = await webFetch(endpoint, {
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
    const res = await webFetch('/mcp-config');
    if (res.ok) aiCfg = await res.json();
  } catch {}
  const gEl = document.getElementById('aiGameStatus');
  gEl.textContent = aiCfg.game_online ? `游戏已连接 (${aiCfg.ws_uri})` : `游戏未连接 (${aiCfg.ws_uri})`;
  gEl.className = 'badge ' + (aiCfg.game_online ? 'ok' : 'warn');
  for (const id of ['btnLaunchGame','btnInstallMod','btnUninstallMod']) {
    document.getElementById(id).disabled = !!aiCfg.mock;
  }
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
function clearTimeline() {
  liveLatestFrame = null;
  exitReplayMode();
  replayFrames = [];
  replayThoughts = [];
  replayIdx = 0;
  document.getElementById('replayNote').textContent = '';
  document.getElementById('replayInfo').textContent = '';
  toggleRawJson(false);
  document.getElementById('rawJson').textContent = '{}';
  document.getElementById('feed').replaceChildren();
  wireEntries = [];
  renderWireLog();
  lastIntent = '';
  lastThoughtBySeat = {};
  renderFrame({seq:0, phase:'waiting', view:currentView, state:{}, actions:[]});
}

function onDashboardEvent(msg) {
  if (msg.type === 'hello') {
    renderThoughtPolicy(msg);
    document.getElementById('mockNotice').hidden = !msg.mock;
    if (msg.scenario === 'search') {
      document.getElementById('mockText').textContent = '模拟酒吧仅用于地点调查与流程演示，不代表实机完整探索。';
      document.getElementById('resetRoom').textContent = '重置模拟酒吧';
    }
    clearTimeline();
    pushWireLog('status', `hello (${msg.mock ? 'mock:' + (msg.scenario || 'duel') : 'live'})`, msg);
  } else if (msg.type === 'thought_policy') {
    renderThoughtPolicy(msg);
    pushWireLog('status', `thought_policy=${msg.expose_thoughts || 'off'}`, msg);
  } else if (msg.type === 'status') {
    const b = document.getElementById('connBadge');
    b.textContent = msg.text || (msg.connected ? '已连接' : '断开');
    b.className = 'badge ' + (msg.connected ? 'ok' : 'warn');
    pushWireLog('status', msg.text || (msg.connected ? 'connected' : 'disconnected'), msg);
  } else if (msg.type === 'view_mode') {
    renderViewTabs(msg.view || 'public');
    pushWireLog('status', `view=${msg.view || 'public'}`, msg);
  } else if (msg.type === 'driver_status') {
    renderDriverStatus(msg.data);
    pushWireLog('status', `driver=${msg.data?.label || '-'}`, msg.data);
  } else if (msg.type === 'clear') {
    clearTimeline();
  } else if (msg.type === 'state' && msg.frame) {
    if (msg.frame.phase === 'waiting' && msg.frame.seq === 0) clearTimeline();
    else document.getElementById('resetHint').textContent = '';
    liveLatestFrame = msg.frame;
    pushWireLog(
      'frame',
      `#${msg.frame.seq ?? '-'} [${msg.frame.state?.mode || msg.frame.phase || 'playing'}] ${msg.frame.state?.summary || ''}`.trim(),
      {seq: msg.frame.seq, phase: msg.frame.phase, view: msg.frame.view, mode: msg.frame.state?.mode}
    );
    for (const seat of Object.keys({...msg.frame.thoughts, ...msg.frame.intents})) {
      // Frames carry the last intent/thought on every heartbeat; only
      // feed a new entry when it actually changes.
      const key = (msg.frame.intents?.[seat] || '') + '\n' + (msg.frame.thoughts?.[seat] || '');
      if (lastThoughtBySeat[seat] === key) continue;
      lastThoughtBySeat[seat] = key;
      addFeed('thought', seat + ' · #' + msg.frame.seq, msg.frame.thoughts?.[seat] || '', msg.frame.intents?.[seat] || '');
    }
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
  } else if (msg.type === 'driver_action' && msg.data) {
    if (replayMode && !replayImported) {
      replayThoughts.push(msg);
      if (replayThoughts.length > 2000) replayThoughts.shift();
    }
    const d = msg.data;
    const agent = d.agent || 'AI';
    const metaParts = [agent];
    if (d.before_seq != null && d.seq != null && d.before_seq !== d.seq) {
      metaParts.push(`#${d.before_seq}→#${d.seq}`);
    } else if (d.seq != null) {
      metaParts.push(`#${d.seq}`);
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
    pushWireLog('action', `${d.action || d.tool || 'note'} ${d.outcome?.summary || ''}`.trim(), d);
  } else if (msg.type === 'directive' && msg.data) {
    const d = msg.data;
    if (typeof d.persistent_count === 'number') {
      persistCount = d.persistent_count;
      document.getElementById('dirMeta').textContent = `持久指令 ${persistCount} 条`;
    }
    addFeed('directive', `人类指令 #${d.id}${d.persistent ? '（持久）' : '（单次）'}`, d.text);
    pushWireLog('status', `directive #${d.id}: ${d.text}`, d);
  } else if (msg.type === 'directives_cleared') {
    persistCount = 0;
    document.getElementById('dirMeta').textContent = '持久指令 0 条';
  } else if (msg.type === 'directives_meta' && typeof msg.persistent_count === 'number') {
    persistCount = msg.persistent_count;
    document.getElementById('dirMeta').textContent = `持久指令 ${persistCount} 条`;
  }
}

// EventSource cannot send Authorization headers. Use a streamed response
// instead of passing dashboard credentials in the URL.
async function connectDashboard() {
  for (;;) {
    try {
      const res = await webFetch('/events');
      if (!res.ok) throw new Error(String(res.status));
      const stream = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      for (;;) {
        const chunk = await stream.read();
        if (chunk.done) break;
        buf += decoder.decode(chunk.value, {stream:true});
        let boundary;
        while ((boundary = buf.indexOf('\n\n')) >= 0) {
          const event = buf.slice(0, boundary);
          buf = buf.slice(boundary + 2);
          if (event.startsWith('data: ')) onDashboardEvent(JSON.parse(event.slice(6)));
        }
      }
    } catch (err) {
      if (serverShutDown) return;
      console.warn('控制台连接中断', err);
    }
    if (serverShutDown) return;
    const b = document.getElementById('connBadge');
    b.textContent = uiLang === 'en' ? 'Disconnected, reconnecting…' : '控制台断开，正在重连…';
    b.className = 'badge warn';
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
}
if (uiLang !== 'zh') applyLang();
connectDashboard();
</script>
</body>
</html>
"""


VIEW_NAMES = {"public": "公开观战", "seat": "玩家视角", "omniscient": "上帝视角"}


def dashboard_status(status: dict[str, Any]) -> dict[str, Any]:
    if status.get("last_error"):
        label = "异常"
    elif not status.get("running"):
        label = "未接入"
    elif status.get("paused"):
        label = "已暂停"
    else:
        label = "运行中"
    return {**status, "label": label}


class Hub:
    def __init__(self, mock: bool = False, scenario: str = "duel") -> None:
        self.mock = mock
        self.scenario = scenario
        self.lock = threading.RLock()
        self.clients: list[queue.Queue[str | None]] = []
        self.history: collections.deque[dict[str, Any]] = collections.deque(maxlen=30)
        self.replay_frames: collections.deque[dict[str, Any]] = collections.deque(maxlen=2000)
        self.thought_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=80)
        self.latest_status: dict[str, Any] = {"type": "status", "connected": False, "text": "等待连接游戏服务…"}
        self.ai_paused = False
        self.boot_id = secrets.token_hex(6)
        self.directive_seq = 0
        self.one_shot_directives: list[dict[str, Any]] = []
        self.persistent_directives: list[dict[str, Any]] = []
        self.requested_view = self.spectator_view = "public"
        self.view_generation = 0
        self.thought_options: dict[str, Any] = {}
        self.record_path: Path | None = None

    def set_record_path(self, path: str) -> None:
        p = Path(path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.record_path = p

    def set_paused(self, paused: bool) -> bool:
        with self.lock:
            self.ai_paused = bool(paused)
            val = self.ai_paused
        self.emit({"type": "pause", "paused": val})
        return val

    def set_view(self, view: str) -> None:
        if view not in VIEW_NAMES:
            raise ValueError("无效的观战视角")
        if self.thought_options.get("strict_isolation") and view != "public":
            raise PermissionError("严格隔离仅允许公开观战")
        with self.lock:
            self.requested_view = view
            self.view_generation += 1
            self.emit({"type": "status", "connected": False, "text": "正在切换视角…"})

    def confirm_view(self, joined: dict[str, Any], requested: str, denied: bool) -> None:
        """Never report the requested view until the server confirms it."""
        if joined.get("type") != "joined" or joined.get("role") != "spectator":
            raise ValueError("观战握手失败")
        view = joined.get("view", "public")
        if view not in VIEW_NAMES:
            raise ValueError("服务端返回了未知的观战视角")
        with self.lock:
            if view != self.spectator_view:
                self.clear_timeline()
            self.spectator_view = self.requested_view = view
            self.emit({"type": "view_mode", "view": view})
            hint = ""
            if denied:
                hint = "（所选视角被拒绝，spectator_view_denied）"
            elif view != requested:
                hint = "（所选视角不可用，已降级）"
            self.emit({"type": "status", "connected": True,
                       "text": "已连接 · " + VIEW_NAMES[view] + hint})

    def clear_timeline(self) -> None:
        with self.lock:
            self.history.clear()
            self.replay_frames.clear()
            self.thought_history.clear()
            self.emit({"type": "clear"})

    def replay(self) -> dict[str, Any]:
        # This is a local spectator recording. The engine has no public RNG
        # seed. Use a non-secret sentinel rather than exposing internal state.
        with self.lock:
            return {"type": "replay", "v": "1.0", "game": "pukey-goddess-shot-trick",
                    "seed": "unavailable", "history": list(self.replay_frames)}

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
        if event.get("type") == "driver_status":
            event = {"type": "driver_status", "data": dashboard_status(event["data"])}
        elif event.get("type") == "thought":
            # Only SDK spectator frames may release notes. Never bypass
            # visibility via driver telemetry, including in public mode.
            details = {k: v for k, v in event["data"].items() if k not in ("thought", "intent")}
            event = {"type": "driver_action", "data": details}
        elif event.get("type") == "state" and self.thought_options.get("strict_isolation"):
            # An external server may publish notes even in its public view.
            frame = {k: v for k, v in event["frame"].items() if k not in ("thoughts", "intents")}
            event = {**event, "frame": frame}
        raw = json.dumps(event, ensure_ascii=False)
        with self.lock:
            etype = event.get("type")
            if etype == "state":
                frame = event["frame"]
                if frame.get("phase") == "waiting" and frame["seq"] == 0:
                    self.clear_timeline()
                self.history.append(event)
                self.replay_frames.append(frame)
            elif etype in ("driver_action", "directive"):
                self.thought_history.append(event)
                self.replay_frames.append(event)
            elif etype == "status":
                self.latest_status.update(event)
            if self.record_path is not None and etype in ("state", "driver_action", "directive", "pause", "view_mode"):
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

    def subscribe(self, driver: builtin_ai_driver.BuiltinAIDriver) -> queue.Queue[str | None]:
        q: queue.Queue[str | None] = queue.Queue(maxsize=200)
        with self.lock:
            q.put_nowait(json.dumps({"type": "hello", "boot_id": self.boot_id,
                                     "mock": self.mock, "scenario": self.scenario, **self.thought_options}))
            q.put_nowait(json.dumps({"type": "driver_status", "data": dashboard_status(driver.status())}))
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

    def close_clients(self) -> None:
        with self.lock:
            clients = list(self.clients)
            self.clients.clear()
        for q in clients:
            while not q.empty():
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
            try:
                q.put_nowait(None)
            except queue.Full:
                pass


async def spectator_loop(uri: str, hub: Hub, token: str | None = None) -> None:
    while True:
        with hub.lock:
            requested = hub.requested_view
            gen = hub.view_generation
        try:
            async with GameJackClient(uri) as client:
                joined = await client.connect(
                    role="spectator", name="Pukey Dashboard", view=requested,
                    seat="player_1" if requested == "seat" else None,
                    token=token if requested != "public" else None,
                )
                denied = joined.get("code") == "spectator_view_denied"
                if denied and requested != "public":
                    joined = await client.connect(role="spectator", name="Pukey Dashboard", view="public")
                with hub.lock:
                    if gen != hub.view_generation:
                        continue
                    hub.confirm_view(joined, requested, denied)
                while gen == hub.view_generation:
                    try:
                        frame = await client.recv_frame(timeout=0.3)
                    except asyncio.TimeoutError:
                        continue
                    with hub.lock:
                        if gen == hub.view_generation:
                            hub.emit({"type": "state", "frame": frame})
        except Exception as exc:
            hub.emit({"type": "status", "connected": False,
                      "text": f"观战连接中断（{type(exc).__name__}），即将重连…"})
            await asyncio.sleep(1)


_LOOPBACK_IPS = ("127.0.0.1", "::1")
_LOCAL_HOSTS = (*_LOOPBACK_IPS, "localhost")


class Dashboard(ThreadingHTTPServer):
    """HTTP requests run in worker threads, the SDK runs on the asyncio loop."""

    def __init__(
        self, address: tuple[str, int], uri: str, *, game_server: Any = None,
        mock: bool = False, scenario: str = "duel", strict_isolation: bool = False,
        stop_event: asyncio.Event | None = None, mcp_url: str = "",
    ) -> None:
        host, port = address
        if host == "localhost":
            # Bind a checked literal so a second lookup cannot change the address.
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            host = next((a[4][0] for a in addresses if a[4][0] in _LOOPBACK_IPS), "")
        if host not in _LOOPBACK_IPS:
            raise ValueError("控制台仅可监听本机回环地址")
        if host == "::1":
            self.address_family = socket.AF_INET6
        self.uri = uri
        self.mcp_url = mcp_url
        self.loop = asyncio.get_running_loop()
        self.game_server = game_server
        self.stop_event = stop_event
        self.credential = secrets.token_urlsafe(32)
        self.hub = Hub(mock, scenario)
        strict_isolation = strict_isolation or bool(game_server and game_server.strict_isolation)
        self.hub.thought_options = {
            "managed": game_server is not None, "strict_isolation": strict_isolation,
            "can_restrict": bool(game_server and game_server.spectator_token),
            "expose_thoughts": "off" if strict_isolation else getattr(game_server, "expose_thoughts", None),
        }
        self.driver = builtin_ai_driver.BuiltinAIDriver(self.hub, strict_isolation=strict_isolation)
        self.controls = threading.Lock()
        super().__init__((host, port), Handler)

    def run_on_game_loop(self, coroutine: Any) -> Any:
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result(timeout=15)
        except TimeoutError:
            future.cancel()
            raise

    def reset_mock(self) -> dict[str, Any]:
        if self.game_server is None or not self.hub.mock:
            raise PermissionError("只有内置模拟服务支持重置")
        with self.controls:
            status = self.driver.reset_session()
            self.hub.clear_timeline()
            result = self.run_on_game_loop(self.game_server.reset_room())
            return {**result, "status": dashboard_status(status)}

    def quit_ai(self) -> dict[str, Any]:
        with self.controls:
            status = self.driver.reset_session()
            disconnected = 0
            released = False
            if self.game_server is not None:
                res = self.run_on_game_loop(self.game_server.disconnect_players())
                disconnected = int(res.get("disconnected", 0))
                released = bool(res.get("released", False))
            return {
                "ok": True,
                "disconnected": disconnected,
                "released": released,
                "status": dashboard_status(status),
            }

    def request_shutdown(self) -> dict[str, Any]:
        if self.stop_event is None:
            raise PermissionError("当前运行模式不支持网页关闭服务")
        self.hub.emit({"type": "status", "connected": False, "text": "服务正在关闭…"})
        self.hub.close_clients()
        self.loop.call_soon_threadsafe(self.loop.call_later, 0.08, self.stop_event.set)
        return {"ok": True, "message": "服务正在关闭…"}

    def set_thought_policy(self, mode: str) -> dict[str, Any]:
        if self.game_server is None or self.hub.thought_options["strict_isolation"]:
            raise PermissionError("外接服务或严格隔离模式下无法切换思考展示")
        with self.controls:
            if self.driver.status()["running"]:
                raise ValueError("请先停止内置 AI，再切换思考展示")
            changed = self.run_on_game_loop(self.game_server.set_thought_policy(mode))
            with self.hub.lock:
                if changed:
                    self.hub.thought_options["expose_thoughts"] = mode
                    # Discard queued frames from the old subscription as well as its replay.
                    self.hub.set_view(self.hub.requested_view)
                    self.hub.clear_timeline()
                    self.hub.emit({"type": "thought_policy", **self.hub.thought_options})
                return {"ok": True, **self.hub.thought_options}

    def mcp_config(self) -> dict[str, Any]:
        frozen = mod_manager.is_frozen()
        command = "gj" if frozen else sys.executable
        args = [] if frozen else ["-m", "gamejack.cli"]
        args += ["mcp", "--uri", self.uri, "--session-file", ""]
        return {"command": command, "args": args, "ws_uri": self.uri,
                "mcp_url": self.mcp_url,
                "mock": self.hub.mock, "game_online": self.hub.latest_status["connected"]}


class Handler(BaseHTTPRequestHandler):
    server: Dashboard

    def log_message(self, format: str, *args: Any) -> None:
        # Request targets may contain rejected query credentials.
        return

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; media-src blob:; frame-ancestors 'none'")
        super().end_headers()

    def _respond(self, body: bytes, content_type: str, status: int = 200, *, download: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="pukey_gj_replay.json"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict[str, Any], status: int = 200, *, download: bool = False) -> None:
        self._respond(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                      "application/json; charset=utf-8", status, download=download)

    def _error(self, status: int, message: str) -> None:
        self._json({"ok": False, "error": message}, status)

    def _authorized(self) -> bool:
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update({"127.0.0.1", "[::1]", "localhost"})
        if (self.client_address[0] not in _LOOPBACK_IPS or len(hosts) != 1
                or hosts[0].lower() not in allowed
                or (origins and origins != ["http://" + hosts[0]])):
            self._error(403, "仅接受本机同源请求")
            return False
        query = urllib.parse.urlsplit(self.path).query
        if any(k.lower() == "token" or k.lower().endswith("_token")
               for k, _ in urllib.parse.parse_qsl(query, keep_blank_values=True)):
            self._error(403, "禁止在 URL 中传递令牌")
            return False
        # Only the loopback dashboard shell bootstraps a per-process credential.
        if self.command == "GET" and self.path == "/":
            return True
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not auth[0].lower().startswith("bearer ") or not auth[0][7:].strip():
            self._error(401, "需要 Bearer 令牌")
            return False
        if not hmac.compare_digest(auth[0][7:].strip().encode(), self.server.credential.encode()):
            self._error(403, "无效的 Bearer 令牌")
            return False
        return True

    def _events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        app = self.server
        q = app.hub.subscribe(app.driver)
        try:
            while True:
                try:
                    data = q.get(timeout=10.0)
                    if data is None:
                        return
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            app.hub.unsubscribe(q)

    def do_GET(self) -> None:
        if not self._authorized():
            return
        app = self.server
        hub = app.hub
        if self.path == "/":
            html = HTML_PAGE.replace("__DASHBOARD_BEARER__", app.credential)
            self._respond(html.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/events":
            self._events()
        elif self.path in ("/replay-data", "/export-replay"):
            self._json(hub.replay(), download=self.path == "/export-replay")
        elif self.path == "/config":
            self._json({"recording": hub.record_path is not None, "mock": hub.mock, "scenario": hub.scenario})
        elif self.path == "/mcp-config":
            self._json(app.mcp_config())
        elif self.path == "/ai/status":
            self._json({"ok": True, "presets": builtin_ai_driver.PROVIDER_PRESETS,
                        "personas": builtin_ai_driver.PERSONA_PRESETS, "status": dashboard_status(app.driver.status())})
        elif self.path == "/mod/status":
            self._json(mod_manager.mod_status())
        elif self.path == "/server/options":
            game = app.game_server
            options = {"ok": True, **hub.thought_options}
            if game is not None:
                options.update(error_recovery=game.error_recovery, destructive_guard=game.game.destructive_guard)
            self._json(options)
        elif urllib.parse.urlsplit(self.path).path == "/directives":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                cursor = int(query.get("after", [0])[0])
            except ValueError:
                self._error(400, "after 必须为整数")
                return
            self._json(hub.pop_directives_since(cursor))
        else:
            self._error(404, "找不到请求的接口")

    def do_POST(self) -> None:
        if not self._authorized():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 1024 * 1024:
                self._error(413, "请求过大")
                return
            payload = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(payload, dict):
                raise ValueError("请求内容必须是 JSON 对象")
            response = self._control(payload)
        except PermissionError as exc:
            self._error(403, str(exc))
        except (ValueError, TypeError, FileNotFoundError) as exc:
            self._error(400, str(exc))
        except (RuntimeError, OSError) as exc:
            self._error(503, str(exc) or "服务暂不可用")
        else:
            if response is None:
                self._error(404, "找不到请求的接口")
            else:
                self._json(response)

    def _control(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        app = self.server
        hub = app.hub
        if self.path == "/pause":
            hub.set_paused(bool(payload.get("paused")))
            status = app.driver.status()
            hub.emit({"type": "driver_status", "data": status})
            return {"ok": True, "status": dashboard_status(status)}
        if self.path == "/view":
            hub.set_view(str(payload.get("view", "public")))
            return {"ok": True}
        if self.path == "/directive":
            if payload.get("clear"):
                hub.clear_directives()
                return {"ok": True, "persistent_count": 0}
            text = str(payload.get("text", "")).strip()
            if not text:
                raise ValueError("指令不能为空")
            return {"ok": True, **hub.add_directive(text, bool(payload.get("persistent")))}
        if self.path in ("/ai/start", "/ai/stop"):
            with app.controls:
                if self.path == "/ai/start":
                    status = app.driver.start({**payload, "ws_uri": app.uri})
                else:
                    status = app.driver.stop()
                hub.emit({"type": "driver_status", "data": status})
                return {"ok": True, "status": dashboard_status(status)}
        if self.path == "/ai/quit":
            return app.quit_ai()
        if self.path == "/server/shutdown":
            return app.request_shutdown()
        if self.path == "/mock/reset":
            return app.reset_mock()
        if self.path == "/server/thoughts":
            return app.set_thought_policy(payload.get("expose_thoughts"))
        if self.path == "/server/options":
            game = app.game_server
            if game is None:
                raise PermissionError("请在独立的游戏服务中调整选项")
            recovery = payload.get("error_recovery", game.error_recovery)
            guard = payload.get("destructive_guard", game.game.destructive_guard)
            if recovery not in ("legal_list", "stop", "silent") or not isinstance(guard, bool):
                raise ValueError("无效的服务设置")
            return {"ok": True, **app.run_on_game_loop(game.configure(recovery, guard))}
        operations = {"/mod/install": mod_manager.install_mod, "/mod/uninstall": mod_manager.uninstall_mod,
                      "/mod/launch": mod_manager.launch_game}
        if self.path in operations:
            if hub.mock:
                raise PermissionError("模拟模式不会更改游戏文件或启动游戏")
            status = operations[self.path]()
            return {"ok": True, "status": status}
        return None


async def run_dashboard(args: argparse.Namespace) -> None:
    import pukey_gj_server

    frozen = mod_manager.is_frozen()
    embedded = (args.with_server or args.mock or frozen) and not args.no_server
    if args.host not in _LOCAL_HOSTS:
        raise ValueError("控制台仅可监听本机回环地址")
    if args.mock and not embedded:
        raise ValueError("--mock 需使用内置 GameJack 服务")
    if args.uri and embedded:
        raise ValueError("请勿同时指定 --uri 和内置服务")
    if not args.mock and (args.auto_install or frozen) and not args.no_auto_install:
        try:
            mod_manager.install_mod()
            print("[mod] GameJackBridge ready", flush=True)
        except (OSError, RuntimeError) as exc:
            print(f"[mod] 自动安装跳过: {exc}", flush=True)

    port = args.ws_port if args.ws_port is not None else int(os.getenv("GJ_PORT") or 8767)
    token = os.getenv("GJ_SPECTATOR_TOKEN", "").strip() or None
    if args.strict_isolation:
        token = ""  # Empty disables environment fallback in make_server().
    game = None
    if embedded:
        if args.allow_omniscient and token is None:
            token = secrets.token_urlsafe(32)
        game = pukey_gj_server.make_server(
            host=args.ws_host, port=port, ipc_dir=Path(args.ipc_dir) if args.ipc_dir else None,
            mock=args.mock, players=args.players, scenario=args.scenario,
            spectator_token=token, error_recovery=args.error_recovery,
            expose_thoughts=args.expose_thoughts, strict_isolation=args.strict_isolation,
        )
        await game.start()
        port = game.bound_port

    ws_host = "[::1]" if args.ws_host == "::1" else args.ws_host
    uri = args.uri or f"ws://{ws_host}:{port}"
    app = None
    started = False
    try:
        dest = urllib.parse.urlsplit(uri)
        if (dest.scheme not in ("ws", "wss") or dest.hostname not in _LOCAL_HOSTS
                or dest.username is not None or dest.query or dest.fragment):
            raise ValueError("观战控制台只支持无 URL 凭据的本地 GameJack 服务")
        stop_event = asyncio.Event()
        gateway: pukey_mcp_gateway.GatewayRunner | None = None
        mcp_url = ""
        app = Dashboard((args.host, args.port), uri, game_server=game, mock=args.mock,
                        scenario=args.scenario, strict_isolation=args.strict_isolation,
                        stop_event=stop_event, mcp_url=mcp_url)
        if args.record_jsonl:
            app.hub.set_record_path(args.record_jsonl)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        started = True
        web_host = "[::1]" if args.host == "::1" else args.host
        url = f"http://{web_host}:{app.server_port}"
        if args.with_gateway:
            base_dir = Path(__file__).resolve().parent
            on_leave_cb = (lambda: app.run_on_game_loop(game.disconnect_players())) if game is not None else None
            gw_cfg = pukey_mcp_gateway.GatewayConfig(
                host=args.host,
                port=args.gateway_port,
                ws_uri=uri,
                api_key=pukey_mcp_gateway.load_or_create_token(base_dir / "mcp_token.txt"),
                thought_mode="off" if args.strict_isolation else "auto",
                directives_url=f"{url}/directives",
                on_leave=on_leave_cb,
            )
            gateway = pukey_mcp_gateway.GatewayRunner(gw_cfg, log_file=base_dir / "mcp_gateway.log")
            gateway.start()
            mcp_url = f"http://{web_host}:{gateway.bound_port}/mcp"
            app.mcp_url = mcp_url
        print(f"Pukey GameJack 1.0 dashboard: {url} (WS {uri})", flush=True)
        if mcp_url:
            print(f"Pukey MCP HTTP v1 gateway: {mcp_url} (token: mcp_token.txt)", flush=True)
        if (args.open_browser or frozen) and not args.no_browser:
            webbrowser.open(url)
        watch_task = asyncio.create_task(spectator_loop(uri, app.hub, token))
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            _, pending = await asyncio.wait({watch_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            if not watch_task.done():
                watch_task.cancel()
                await asyncio.gather(watch_task, return_exceptions=True)
    finally:
        if gateway is not None:
            try:
                gateway.stop()
            except Exception:
                pass
        if app is not None:
            app.hub.close_clients()
            await asyncio.to_thread(app.driver.stop)
            if started:
                await asyncio.to_thread(app.shutdown)
            app.server_close()
        if game is not None:
            try:
                await game.disconnect_players()
            except Exception:
                pass
            await game.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="GameJack 1.0 local spectator and built-in AI dashboard")
    parser.add_argument("--uri", default="", help="Existing loopback GameJack server URI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780, help="Local dashboard port")
    parser.add_argument("--with-server", action="store_true", help="Start an embedded GameJack server")
    parser.add_argument("--no-server", action="store_true", help="Use an external server even in frozen mode")
    parser.add_argument("--auto-install", action="store_true")
    parser.add_argument("--no-auto-install", action="store_true")
    parser.add_argument("--ws-host", default=os.getenv("GJ_HOST", "127.0.0.1"))
    parser.add_argument("--ws-port", type=int, help="GameJack port (default GJ_PORT or 8767)")
    parser.add_argument("--ipc-dir", default="")
    parser.add_argument("--players", type=int, choices=[1, 2], default=int(os.getenv("GJ_PLAYERS", "1")))
    parser.add_argument("--error-recovery", choices=["stop", "legal_list", "silent"],
                        default=os.getenv("GJ_ERROR_RECOVERY", "legal_list"))
    parser.add_argument("--mock", action="store_true", default=os.getenv("GJ_MOCK") == "1",
                        help="Use embedded mock service; do not touch game files")
    parser.add_argument("--scenario", choices=["duel", "search"], default=os.getenv("GJ_SCENARIO", "duel"))
    parser.add_argument("--record-jsonl", default="", help="Append private dashboard history to local JSONL")
    views = parser.add_mutually_exclusive_group()
    views.add_argument("--allow-omniscient", action="store_true", help="Generate an in-memory read-only credential")
    views.add_argument("--strict-isolation", action="store_true", help="Disable privileged spectator access")
    parser.add_argument("--expose-thoughts", choices=sorted(ALLOWED_THOUGHT_EXPOSURE), default="off",
                        help="Show action notes to spectators (public includes unauthenticated observers)")
    parser.add_argument("--with-gateway", action="store_true", help="Start embedded GameJack 1.0 HTTP MCP gateway")
    parser.add_argument("--gateway-port", type=int, default=8781, help="HTTP MCP gateway port (default 8781)")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    try:
        asyncio.run(run_dashboard(parser.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
