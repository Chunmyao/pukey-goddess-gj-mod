"""Pure-semantic read-only Spectator & Human Directive Web UI for PUKEY GODDESS SHOT TRICK.

Connects to `pukey_gj_server.py` (default ws://127.0.0.1:8767) as a GameJack spectator
and provides the HTTP sideband endpoints used by `gamejack-protocol/mcp_http_gateway.py`:
- GET  /                    Dashboard HTML (AI perspective vs Omniscient god view)
- GET  /events              Server-Sent Events stream (status/state/thought/directive/pause/view_mode)
- GET  /directives?after=N  Human directives & pause flag polled by mcp_http_gateway.py
- POST /directive           Add one-shot or persistent human directive (or {"clear": true})
- POST /pause               Toggle human pause gate ({"paused": bool})
- POST /thought             Receive Muse thought/action telemetry from mcp_http_gateway.py
- POST /view                Switch spectator view between "public" and "omniscient"
- GET  /export-replay       Download collected semantic_frame history as JSON replay
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import queue
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import websockets

import builtin_ai_driver
import mod_manager

HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>酒鬼女神的酒诡 — GameJack 旁观与人类指挥台</title>
<style>
  :root {
    --bg: #080a10;
    --panel: #101521;
    --panel-2: #171e2f;
    --border: #27324a;
    --text: #e8edf8;
    --muted: #8ea0bc;
    --accent: #c084fc;
    --rose: #fb7185;
    --ok: #34d399;
    --warn: #fbbf24;
    --info: #38bdf8;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text);
    height: 100vh; display: flex; flex-direction: column; overflow: hidden;
  }
  header {
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
    padding: 10px 16px; background: var(--panel); border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; margin-right: auto; }
  .logo {
    width: 34px; height: 34px; border-radius: 9px; display: grid; place-items: center;
    background: linear-gradient(135deg, #be123c, #7c3aed); font-weight: 800; color: #fff; font-size: 15px;
  }
  .brand h1 { margin: 0; font-size: 15px; }
  .brand small { display: block; color: var(--muted); font-size: 11px; }
  .tabs { display: flex; gap: 4px; background: var(--bg); padding: 3px; border-radius: 9px; border: 1px solid var(--border); }
  .tab {
    cursor: pointer; border: none; background: transparent; color: var(--muted);
    padding: 5px 11px; border-radius: 6px; font-size: 12px; font-weight: 600; transition: .15s;
  }
  .tab.active { background: var(--panel-2); color: #fff; box-shadow: 0 0 0 1px var(--accent) inset; }
  .badge {
    padding: 4px 10px; border-radius: 999px; font-size: 11.5px; font-weight: 600;
    border: 1px solid var(--border); background: var(--panel-2); color: var(--muted);
  }
  .badge.ok { color: var(--ok); border-color: rgba(52,211,153,.4); background: rgba(16,185,129,.12); }
  .badge.warn { color: var(--warn); border-color: rgba(251,191,36,.4); background: rgba(245,158,11,.12); }
  .badge.god { color: var(--rose); border-color: rgba(251,113,133,.45); background: rgba(244,63,94,.14); }
  button.btn {
    cursor: pointer; border: 1px solid var(--border); background: var(--panel-2); color: var(--text);
    padding: 6px 12px; border-radius: 8px; font-size: 12px; font-weight: 600; transition: .15s;
  }
  button.btn:hover { border-color: var(--accent); }
  button.btn.primary { background: #6d28d9; border-color: #8b5cf6; color: #fff; }
  button.btn.danger { background: rgba(244,63,94,.18); border-color: rgba(251,113,133,.5); color: #fecdd3; }
  button.btn.resume { background: rgba(16,185,129,.18); border-color: rgba(52,211,153,.5); color: #bbf7d0; }
  main {
    flex: 1; display: grid; grid-template-columns: 1.18fr 0.82fr;
    gap: 12px; padding: 12px; overflow: hidden;
  }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    display: flex; flex-direction: column; overflow: hidden; min-height: 0;
  }
  .card-hd {
    padding: 9px 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
    font-size: 13px; font-weight: 700; gap: 8px;
  }
  .card-hd .sub { font-weight: 400; color: var(--muted); font-size: 11.5px; font-family: var(--mono); }
  .card-body { flex: 1; overflow: auto; padding: 13px; display: flex; flex-direction: column; gap: 12px; min-height: 0; }
  .summary-bar {
    padding: 10px 12px; border-radius: 9px; background: #0a0f1a; border: 1px solid var(--border);
    font-family: var(--mono); font-size: 12.5px; color: #d8b4fe; word-break: break-word;
  }
  .bars { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .meter {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
  }
  .meter-top { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px; }
  .track { height: 9px; border-radius: 999px; background: #090d16; overflow: hidden; border: 1px solid #222c42; }
  .fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #38bdf8, #a78bfa); transition: width .2s; }
  .fill.demon { background: linear-gradient(90deg, #fb7185, #f97316); }
  .section-title { font-size: 12px; color: var(--muted); font-weight: 700; margin-bottom: 6px; }
  .glasses { display: grid; grid-template-columns: repeat(3, 1fr); gap: 9px; }
  .glass {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px;
    display: flex; flex-direction: column; gap: 4px; font-size: 12px;
  }
  .glass.selected { border-color: var(--ok); box-shadow: 0 0 0 1px rgba(52,211,153,.35) inset; }
  .glass .slot { font-weight: 700; color: #fff; font-size: 12.5px; display: flex; justify-content: space-between; }
  .glass .god-line {
    margin-top: 4px; padding: 4px 6px; border-radius: 6px; font-size: 11px;
    background: rgba(244,63,94,.14); border: 1px solid rgba(251,113,133,.35); color: #fecdd3;
  }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    padding: 5px 9px; border-radius: 7px; font-size: 12px;
    background: var(--panel-2); border: 1px solid var(--border);
  }
  .chip.action { border-color: rgba(56,189,248,.4); background: rgba(14,165,233,.12); color: #bae6fd; }
  .chip.spot { font-size: 11.5px; color: #cbd5e1; }
  .chip.spot.done { opacity: .45; text-decoration: line-through; }
  .dialogue-box {
    padding: 11px 13px; border-radius: 10px; background: #0c1220; border: 1px solid rgba(192,132,252,.35);
    white-space: pre-wrap; font-size: 13.5px; line-height: 1.55;
  }
  details pre {
    margin: 6px 0 0; padding: 10px; border-radius: 8px; background: #05070d; border: 1px solid var(--border);
    font-family: var(--mono); font-size: 11px; max-height: 280px; overflow: auto; color: #94a3b8;
  }
  .ctrl-box {
    padding: 12px; border-bottom: 1px solid var(--border); background: #0c111d;
    display: flex; flex-direction: column; gap: 8px;
  }
  .ctrl-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .ctrl-row input[type=text], .ctrl-row input[type=password], .ctrl-row select {
    flex: 1; min-width: 120px; padding: 6px 9px; border-radius: 8px;
    background: var(--bg); border: 1px solid var(--border); color: var(--text); font-size: 12px;
  }
  label.chk { display: flex; align-items: center; gap: 4px; font-size: 11.5px; color: var(--muted); cursor: pointer; }
  details.setup-drawer {
    border: 1px solid var(--border); border-radius: 9px; background: var(--panel); padding: 7px 10px;
  }
  details.setup-drawer > summary {
    cursor: pointer; font-size: 12px; font-weight: 700; color: #d8b4fe; user-select: none;
  }
  .setup-body { margin-top: 9px; display: flex; flex-direction: column; gap: 8px; }
  .setup-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .setup-field { display: flex; flex-direction: column; gap: 3px; }
  .setup-field label { font-size: 11px; color: var(--muted); }
  .setup-status { font-size: 11.5px; color: var(--muted); font-family: var(--mono); word-break: break-word; }
  .setup-status.err { color: #fecdd3; }
  .feed { flex: 1; overflow: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px; min-height: 0; }
  .item {
    padding: 9px 11px; border-radius: 9px; background: var(--panel-2); border: 1px solid var(--border);
    font-size: 12px; line-height: 1.48; white-space: pre-wrap; word-break: break-word;
  }
  .item.thought { border-left: 3px solid var(--accent); }
  .item.action { border-left: 3px solid var(--info); }
  .item.directive { border-left: 3px solid var(--warn); background: rgba(245,158,11,.08); }
  .item .meta { font-size: 10.5px; color: var(--muted); margin-bottom: 4px; font-family: var(--mono); }
  .item.outcome-fail { border-left: 3px solid var(--rose); background: rgba(251,113,133,.08); }
  .item.outcome-warn { border-left: 3px solid var(--warn); background: rgba(251,191,36,.07); }
  .item .exec-line, .item .intent-line, .item .thought-body, .item .result-line {
    margin-top: 4px; font-size: 12px; line-height: 1.48;
  }
  .item .intent-line { color: #fde68a; }
  .item .intent-line.same-intent { color: var(--muted); }
  .item .thought-body { color: #cbd5e1; }
  .item .result-line { color: #a7f3d0; }
  .item .result-line.warn { color: #fde68a; }
  .item .result-line.fail { color: #fecdd3; }
  .exec-tag, .intent-tag, .thought-tag, .result-tag {
    display: inline-block; margin-right: 6px; padding: 1px 5px; border-radius: 4px;
    font-size: 10px; font-weight: 700; vertical-align: 1px;
  }
  .exec-tag { background: rgba(56,189,248,.18); color: #7dd3fc; }
  .intent-tag { background: rgba(251,191,36,.18); color: #fde68a; }
  .thought-tag { background: rgba(192,132,252,.18); color: #e9d5ff; }
  .result-tag { background: rgba(52,211,153,.18); color: #a7f3d0; }
  .result-line.warn .result-tag { background: rgba(251,191,36,.2); color: #fde68a; }
  .result-line.fail .result-tag { background: rgba(251,113,133,.22); color: #fecdd3; }
  @media (max-width: 980px) {
    main { grid-template-columns: 1fr; overflow: auto; }
    body { height: auto; min-height: 100vh; overflow: auto; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">酒</div>
    <div>
      <h1>酒鬼女神的酒诡 — GameJack 旁观与人类指挥台</h1>
      <small>纯语义只读观战（零图像）· 人类可随时暂停或给 Muse 发指令</small>
    </div>
  </div>
  <div class="tabs">
    <button class="tab active" id="tabPublic" onclick="switchView('public')">AI 视角（防剧透）</button>
    <button class="tab" id="tabGod" onclick="switchView('omniscient')">上帝视角</button>
  </div>
  <span class="badge" id="connBadge">连接中…</span>
  <span class="badge" id="pauseBadge">Muse 运行中</span>
  <button class="btn" onclick="location.href='/export-replay'">导出回放 JSON</button>
</header>

<main>
  <section class="card">
    <div class="card-hd">
      <span>当前语义画面</span>
      <span class="sub" id="frameMeta">frame - · mode -</span>
    </div>
    <div class="card-body">
      <div class="summary-bar" id="summaryText">等待游戏数据…</div>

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

      <div>
        <div class="section-title">Muse 当前可执行动作</div>
        <div class="chips" id="actionsList"><span class="chip">暂无</span></div>
      </div>

      <details>
        <summary style="cursor:pointer;font-size:12px;color:var(--muted)">查看原始 semantic_frame JSON</summary>
        <pre id="rawJson">{}</pre>
      </details>
    </div>
  </section>

  <section class="card">
    <div class="card-hd">
      <span>Muse 思考流 & 人类指挥</span>
      <span class="sub" id="dirMeta">持久指令 0 条</span>
    </div>
    <div class="ctrl-box">
      <details class="setup-drawer" id="setupDrawer">
        <summary>Mod 管理 &amp; 内置 AI 驱动 <span class="sub" id="aiMiniBadge" style="margin-left:6px;font-weight:400;color:var(--muted)">未启动</span></summary>
        <div class="setup-body">
          <div class="ctrl-row">
            <span class="badge" id="modBadge">检测 Mod 中…</span>
            <button class="btn" onclick="modAction('/mod/install')">安装/更新 Mod</button>
            <button class="btn resume" onclick="modAction('/mod/launch')">启动游戏</button>
            <button class="btn" onclick="refreshModStatus()">刷新</button>
          </div>
          <div class="setup-status" id="modDetail"></div>
          <div class="setup-grid">
            <div class="setup-field">
              <label for="aiProvider">模型服务商</label>
              <select id="aiProvider" onchange="onProviderChange()"></select>
            </div>
            <div class="setup-field">
              <label for="aiModel">模型名称</label>
              <input type="text" id="aiModel" list="aiModelList" placeholder="例如 deepseek-chat">
              <datalist id="aiModelList"></datalist>
            </div>
            <div class="setup-field">
              <label for="aiBaseUrl">API 地址</label>
              <input type="text" id="aiBaseUrl" placeholder="https://api.deepseek.com/v1">
            </div>
            <div class="setup-field">
              <label for="aiApiKey">API Key（仅驻留内存）</label>
              <input type="password" id="aiApiKey" placeholder="sk-..." autocomplete="off">
            </div>
          </div>
          <div class="ctrl-row">
            <button class="btn primary" id="btnAiStart" onclick="startAI()">启动内置 AI</button>
            <button class="btn danger" id="btnAiStop" onclick="stopAI()">停止内置 AI</button>
            <span class="setup-status" id="aiStatusText">未运行</span>
          </div>
        </div>
      </details>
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

<script>
let isPaused = false;
let currentView = 'public';
let persistCount = 0;
let lastIntent = '';

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function formatExecution(act, params) {
  if (!act) return '';
  const p = (params && typeof params === 'object') ? params : {};
  const labels = {
    gamejack_join: '加入游戏',
    click_nav: p.button_index != null ? `点击按钮 #${p.button_index}` : '点击界面按钮',
    dialogue_next: '推进对话',
    board_accept: '锁定当前酒组合',
    board_reroll: '重随酒组合',
    select_glass: p.slot ? `选杯：${p.slot}` : '选杯',
    use_trick: p.index != null ? `使用酒诡卡 #${p.index}` : '使用酒诡卡',
    skip_trick: '跳过酒诡卡',
    search_interact: p.spot ? `调查：${p.spot}` : '调查地点',
    ui_back: '返回/关闭界面',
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
  while (feed.children.length > 50) feed.removeChild(feed.lastChild);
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
  document.getElementById('tabGod').classList.toggle('active', mode === 'omniscient');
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
    badge.textContent = '已暂停 Muse';
    badge.className = 'badge warn';
    btn.textContent = '继续 Muse';
    btn.className = 'btn resume';
  } else {
    badge.textContent = 'Muse 运行中';
    badge.className = 'badge ok';
    btn.textContent = '暂停 Muse';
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
  const w = f.world || {};
  const sp = (f.self || {}).public || {};
  const spr = (f.self || {}).private || {};
  const opp = (w.opponents || [])[0] || {};
  const mode = w.mode || '-';
  document.getElementById('frameMeta').textContent =
    `frame ${f.frame_id ?? '-'} · mode ${mode} · ${f.spectator_view === 'omniscient' ? '上帝视角' : 'AI 视角'}`;
  document.getElementById('summaryText').textContent = f.summary_text || '';
  document.getElementById('rawJson').textContent = JSON.stringify(f, null, 2);

  // Alcohol meters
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

  // Glasses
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
    return `<div class="glass ${g.selected_by !== 'none' ? 'selected' : ''}">
      <div class="slot"><span>${esc(g.slot)}</span><span>${g.multiplier && g.multiplier !== 1 ? '×' + esc(g.multiplier) : ''}</span></div>
      <div>${!g.present ? '空杯' : (g.known && d ? `${esc(d.name)} (${esc(d.alcohol)}度)` : '未知暗杯')}</div>
      <div style="color:var(--muted);font-size:11px">选择者: ${esc(g.selected_by || 'none')}</div>
      ${godHtml}
    </div>`;
  }).join('');

  // Hand
  const hand = Array.isArray(spr.hand) ? spr.hand : [];
  document.getElementById('handArea').style.display = hand.length ? 'block' : 'none';
  document.getElementById('handList').innerHTML = hand.map(c =>
    `<span class="chip">${esc(c.index)}: ${esc(c.name)}${c.sealed ? ' [封印]' : ''}</span>`
  ).join('');

  // Dialogue
  const dlg = w.dialogue || {};
  const hasDlg = dlg.visible && dlg.text;
  document.getElementById('dialogueArea').style.display = hasDlg ? 'block' : 'none';
  if (hasDlg) document.getElementById('dialogueText').textContent = dlg.text;

  // UI buttons
  const ui = w.ui;
  const btns = (ui && Array.isArray(ui.buttons)) ? ui.buttons : [];
  document.getElementById('uiArea').style.display = ui ? 'block' : 'none';
  if (ui) {
    document.getElementById('uiTitle').textContent = `界面控件 (${ui.class_name || mode})${ui.text ? ' — ' + ui.text : ''}`;
    document.getElementById('uiButtons').innerHTML = btns.length
      ? btns.map(b => `<span class="chip">${esc(b.index)}=${esc(b.label)}</span>`).join('')
      : '<span class="chip">无按钮</span>';
  }

  // Search spots
  const srch = w.search || {};
  const spots = Array.isArray(srch.spots) ? srch.spots : [];
  const showSearch = mode === 'search_mode' || (srch.active && spots.length);
  document.getElementById('searchArea').style.display = showSearch ? 'block' : 'none';
  if (showSearch) {
    const godSpots = Object.fromEntries(((f.god_view && f.god_view.search_spots) || []).map(x => [x.point_id, x.true_soul_id]));
    document.getElementById('searchTitle').textContent = `3D 酒吧探索地点（剩余调查 ${srch.remaining_searches ?? '-'}/${srch.max_searches ?? '-'}）`;
    document.getElementById('searchSpots').innerHTML = spots.map(sp => {
      const soul = godSpots[sp.point_id];
      return `<span class="chip spot ${sp.interacted ? 'done' : ''}">${esc(sp.spot)} (${esc(sp.label)})${soul ? ' [灵魂:' + esc(soul) + ']' : ''}</span>`;
    }).join('');
  }

  // Available actions (spectator frame has empty available_actions; show hint)
  const acts = Array.isArray(f.available_actions) ? f.available_actions : [];
  document.getElementById('actionsList').innerHTML = acts.length
    ? acts.map(a => `<span class="chip action">${esc(a.action)}: ${esc(a.label || '')}</span>`).join('')
    : '<span class="chip">（只读旁观帧不含玩家动作列表）</span>';
}

const es = new EventSource('/events');
es.onmessage = (ev) => {
  let msg;
  try { msg = JSON.parse(ev.data); } catch { return; }
  if (msg.type === 'status') {
    const b = document.getElementById('connBadge');
    b.textContent = msg.text || (msg.connected ? '已连接' : '断开');
    b.className = 'badge ' + (msg.connected ? 'ok' : 'warn');
  } else if (msg.type === 'view_mode') {
    renderViewTabs(msg.view || 'public');
  } else if (msg.type === 'pause') {
    renderPause(msg.paused);
  } else if (msg.type === 'state' && msg.frame) {
    renderFrame(msg.frame);
  } else if (msg.type === 'thought' && msg.data) {
    const d = msg.data;
    const agent = d.agent || 'Muse';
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
  }
};

let aiPresets = {};

async function refreshModStatus() {
  try {
    const r = await fetch('/mod/status');
    const st = await r.json();
    renderModStatus(st);
  } catch (e) {
    document.getElementById('modDetail').textContent = 'Mod 状态读取失败: ' + e;
  }
}

function renderModStatus(st) {
  const b = document.getElementById('modBadge');
  const d = document.getElementById('modDetail');
  d.className = 'setup-status';
  if (!st || !st.game_dir) {
    b.textContent = '未检测到游戏';
    b.className = 'badge warn';
    d.textContent = '未自动检测到 Steam《酒鬼女神的酒诡》目录';
  } else if (!st.ue4ss_installed) {
    b.textContent = '缺少 UE4SS';
    b.className = 'badge warn';
    d.textContent = '游戏已找到，但未检测到 UE4SS Mods 目录：' + (st.ue4ss_mods_dir || '');
  } else if (st.installed) {
    b.textContent = st.game_running ? 'Mod 已安装 · 游戏运行中' : 'Mod 已安装';
    b.className = 'badge ok';
    d.textContent = st.game_dir;
  } else {
    b.textContent = 'Mod 未安装';
    b.className = 'badge warn';
    d.textContent = st.game_dir;
  }
}

async function modAction(endpoint) {
  const d = document.getElementById('modDetail');
  d.className = 'setup-status';
  d.textContent = '执行中…';
  try {
    const r = await fetch(endpoint, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}'
    });
    const data = await r.json();
    if (!r.ok || !data.ok) {
      d.className = 'setup-status err';
      d.textContent = data.error || '操作失败';
      return;
    }
    if (data.status) renderModStatus(data.status);
  } catch (e) {
    d.className = 'setup-status err';
    d.textContent = '请求失败: ' + e;
  }
}

function onProviderChange() {
  const pKey = document.getElementById('aiProvider').value;
  const preset = aiPresets[pKey] || {};
  document.getElementById('aiBaseUrl').value = preset.base_url || '';
  document.getElementById('aiModel').value = preset.model || '';
  const dl = document.getElementById('aiModelList');
  dl.innerHTML = (preset.models || []).map(m => `<option value="${esc(m)}"></option>`).join('');
}

function renderAIStatus(st) {
  const el = document.getElementById('aiStatusText');
  const mini = document.getElementById('aiMiniBadge');
  if (!st) return;
  if (st.running) {
    const txt = `运行中 · ${st.model} · 回合 ${st.turns} · Token ${st.in_tokens}/${st.out_tokens}`;
    el.className = 'setup-status';
    el.textContent = txt;
    mini.textContent = `运行中 (${st.model})`;
  } else if (st.last_error) {
    el.className = 'setup-status err';
    el.textContent = '已停止 · 错误: ' + st.last_error;
    mini.textContent = '异常停止';
  } else {
    el.className = 'setup-status';
    el.textContent = st.turns > 0 ? `已停止 · 累计回合 ${st.turns}` : '未运行（也可使用外部 MCP 客户端）';
    mini.textContent = '未启动';
  }
}

async function initAI() {
  try {
    const r = await fetch('/ai/status');
    const data = await r.json();
    aiPresets = data.presets || {};
    const sel = document.getElementById('aiProvider');
    sel.innerHTML = Object.entries(aiPresets).map(([k, v]) => `<option value="${esc(k)}">${esc(v.label || k)}</option>`).join('');
    if (data.status && data.status.provider && aiPresets[data.status.provider]) {
      sel.value = data.status.provider;
    }
    onProviderChange();
    if (data.status && data.status.model) document.getElementById('aiModel').value = data.status.model;
    if (data.status && data.status.base_url) document.getElementById('aiBaseUrl').value = data.status.base_url;
    renderAIStatus(data.status);
  } catch {}
}

async function refreshAIStatus() {
  try {
    const r = await fetch('/ai/status');
    const data = await r.json();
    renderAIStatus(data.status);
  } catch {}
}

async function startAI() {
  const el = document.getElementById('aiStatusText');
  el.className = 'setup-status';
  el.textContent = '正在启动内置 AI…';
  try {
    const payload = {
      provider: document.getElementById('aiProvider').value,
      model: document.getElementById('aiModel').value.trim(),
      base_url: document.getElementById('aiBaseUrl').value.trim(),
      api_key: document.getElementById('aiApiKey').value.trim(),
    };
    const r = await fetch('/ai/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const data = await r.json();
    if (!r.ok || !data.ok) {
      el.className = 'setup-status err';
      el.textContent = data.error || '启动失败';
      return;
    }
    renderAIStatus(data.status);
  } catch (e) {
    el.className = 'setup-status err';
    el.textContent = '启动失败: ' + e;
  }
}

async function stopAI() {
  try {
    const r = await fetch('/ai/stop', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    const data = await r.json();
    renderAIStatus(data.status);
  } catch {}
}

refreshModStatus();
initAI();
setInterval(refreshAIStatus, 3000);
</script>
</body>
</html>
"""


class Hub:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: list[queue.Queue[str]] = []
        self.history: collections.deque[dict[str, Any]] = collections.deque(maxlen=30)
        self.replay_frames: collections.deque[dict[str, Any]] = collections.deque(maxlen=500)
        self.thought_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=50)
        self.latest_status: dict[str, Any] = {"type": "status", "connected": False, "text": "等待连接游戏服务…"}
        self.ai_paused = False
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
            entry_out = dict(entry, persistent_count=len(self.persistent_directives))
        self.emit({"type": "directive", "data": entry_out})
        return entry_out

    def clear_directives(self) -> None:
        with self.lock:
            self.one_shot_directives.clear()
            self.persistent_directives.clear()

    def pop_directives_since(self, after_id: int) -> dict[str, Any]:
        with self.lock:
            one_shot = [d for d in self.one_shot_directives if int(d.get("id", 0)) > after_id]
            persistent = list(self.persistent_directives)
            latest_id = self.directive_seq
            return {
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
            dead: list[queue.Queue[str]] = []
            for q in self.clients:
                try:
                    q.put_nowait(raw)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                if q in self.clients:
                    self.clients.remove(q)

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=200)
        with self.lock:
            q.put_nowait(json.dumps(self.latest_status, ensure_ascii=False))
            q.put_nowait(json.dumps({"type": "view_mode", "view": self.spectator_view}, ensure_ascii=False))
            q.put_nowait(json.dumps({"type": "pause", "paused": self.ai_paused}, ensure_ascii=False))
            if self.history:
                q.put_nowait(json.dumps(self.history[-1], ensure_ascii=False))
            for item in self.thought_history:
                q.put_nowait(json.dumps(item, ensure_ascii=False))
            self.clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)


HUB = Hub()
GJ_URI = "ws://127.0.0.1:8767"
AI_DRIVER = builtin_ai_driver.BuiltinAIDriver(HUB)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: dict[str, Any] | bytes, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        payload = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(payload, dict):
            raise ValueError("Expected JSON object")
        return payload

    def do_GET(self) -> None:
        if self.path == "/" or self.path.startswith("/?"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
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

        if self.path == "/ai/status":
            self._send_json({"presets": builtin_ai_driver.PROVIDER_PRESETS, "status": AI_DRIVER.status()})
            return

        if self.path == "/mod/status":
            self._send_json(mod_manager.mod_status())
            return

        if self.path == "/export-replay":
            with HUB.lock:
                payload = {
                    "protocol": "0.4",
                    "game": "pukey-goddess-shot-trick",
                    "frames": list(HUB.replay_frames),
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
            self._send_json({"ok": True, "status": AI_DRIVER.stop()})
            return

        if self.path == "/mod/install":
            try:
                payload = self._read_json()
                st = mod_manager.install_mod(payload.get("game_dir") or None)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "status": st})
            return

        if self.path == "/mod/uninstall":
            try:
                payload = self._read_json()
                st = mod_manager.uninstall_mod(payload.get("game_dir") or None)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "status": st})
            return

        if self.path == "/mod/launch":
            try:
                payload = self._read_json()
                st = mod_manager.launch_game(
                    payload.get("game_dir") or None,
                    auto_install=bool(payload.get("auto_install", True)),
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "status": st})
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
                label = "上帝视角" if view == "omniscient" else "AI 视角（防剧透）"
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


def _start_embedded_gj_server(
    ws_host: str,
    ws_port: int,
    ipc_dir: str,
    mock: bool,
    scenario: str,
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
                allow_omniscient=True,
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
    parser.add_argument("--auto-install", action="store_true", help="Best-effort install/update GameJackBridge mod on startup")
    parser.add_argument("--ws-host", default="127.0.0.1", help="Embedded GameJack WS host (default: 127.0.0.1)")
    parser.add_argument("--ws-port", type=int, default=8767, help="Embedded GameJack WS port (default: 8767)")
    parser.add_argument("--ipc-dir", default="", help="Optional override for GameJackBridge/ipc path")
    parser.add_argument("--mock", action="store_true", help="Run embedded GameJack server in mock mode")
    parser.add_argument("--scenario", choices=["duel", "search"], default="duel", help="Mock scenario for --with-server --mock")
    parser.add_argument(
        "--mcp-url",
        default=os.environ.get("PGST_MCP_URL", "http://127.0.0.1:8781/mcp"),
        help="MCP HTTP endpoint metadata exposed via /config",
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("PGST_TOKEN_FILE", ""),
        help="Optional path to MCP bearer token file (exposed as path/status only)",
    )
    parser.add_argument(
        "--record-jsonl",
        default=os.environ.get("PGST_SPECTATOR_RECORD_JSONL", ""),
        help="Optional JSONL path to stream-record state/thought/directive/pause/view_mode events",
    )
    parser.add_argument("--open-browser", action="store_true", help="Open the spectator dashboard in the default browser")
    args = parser.parse_args()

    if args.auto_install:
        try:
            st = mod_manager.install_mod()
            print(f"[mod] GameJackBridge ready at {st.get('ue4ss_mods_dir')}", flush=True)
        except Exception as exc:
            print(f"[mod] 自动安装跳过: {exc}", flush=True)

    ws_uri = args.uri or f"ws://{args.ws_host}:{args.ws_port}"
    GJ_URI = ws_uri

    if args.with_server:
        _start_embedded_gj_server(args.ws_host, args.ws_port, args.ipc_dir, args.mock, args.scenario)
        time.sleep(0.3)

    HUB.set_mcp_info(args.mcp_url, args.token_file)
    if args.record_jsonl:
        HUB.set_record_path(args.record_jsonl)
        print(f"Recording replay stream to {args.record_jsonl}", flush=True)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    url = f"http://{args.host}:{args.port}"
    print(f"Pukey Spectator Web running at {url} -> {ws_uri}", flush=True)
    if args.open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        asyncio.run(spectator_loop(ws_uri))
    except KeyboardInterrupt:
        AI_DRIVER.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
