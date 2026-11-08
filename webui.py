# -*- coding: utf-8 -*-
"""
webui.py —— Web 控制面板

用 Python 标准库 http.server 实现，不需要装 flask。
打开浏览器就能：
  - 看实时状态（运行中 / 已暂停 / 已停止）
  - 看消息流水、运行日志、统计
  - 一键暂停 / 恢复 / 重载配置
  - 一键立即停止（大红色按钮，点下去不用确认，紧急时不能耽误）

只监听 127.0.0.1，不对外网开放。
"""

import json
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信AI助手 · 控制面板</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  :root{
    --bg:#0f1115; --panel:#171a21; --panel2:#1e222b; --line:#2a2f3a;
    --fg:#e6e8ec; --dim:#8b93a1; --accent:#4f8cff; --ok:#22c55e;
    --warn:#f59e0b; --danger:#ef4444;
  }
  body{
    background:var(--bg); color:var(--fg);
    font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
    min-height:100vh; display:flex; flex-direction:column;
  }
  header{
    display:flex; align-items:center; gap:16px; flex-wrap:wrap;
    padding:16px 22px; background:var(--panel); border-bottom:1px solid var(--line);
    position:sticky; top:0; z-index:10;
  }
  .brand{ font-size:16px; font-weight:600; letter-spacing:.3px; }
  .brand .ver{
    font-size:11px; font-weight:500; color:var(--accent);
    border:1px solid var(--accent); border-radius:4px;
    padding:1px 6px; margin-left:6px; vertical-align:2px;
  }
  .state{
    display:inline-flex; align-items:center; gap:7px;
    padding:5px 13px; border-radius:999px; font-size:13px;
    background:var(--panel2); border:1px solid var(--line);
  }
  .dot{ width:8px; height:8px; border-radius:50%; background:var(--dim); }
  .dot.run{ background:var(--ok); box-shadow:0 0 8px var(--ok); animation:pulse 1.8s infinite; }
  .dot.pause{ background:var(--warn); }
  .dot.dead{ background:var(--danger); }
  @keyframes pulse{ 0%,100%{opacity:1} 50%{opacity:.35} }
  .actions{ margin-left:auto; display:flex; gap:10px; flex-wrap:wrap; }
  button{
    font:inherit; color:var(--fg); background:var(--panel2);
    border:1px solid var(--line); border-radius:8px;
    padding:8px 16px; cursor:pointer; transition:.15s;
  }
  button:hover{ background:#252a35; border-color:#3a4150; }
  button.danger{
    background:var(--danger); border-color:var(--danger); color:#fff; font-weight:600;
    padding:8px 20px;
  }
  button.danger:hover{ background:#dc2626; }

  /* ---- 顶部总开关（打开面板第一眼就看这个）---- */
  .hero{
    margin:18px 22px 0; padding:20px 24px;
    background:var(--panel); border:1px solid var(--line);
    border-left:6px solid var(--dim); border-radius:14px;
    display:flex; align-items:center; gap:22px; flex-wrap:wrap;
    transition:border-color .2s, background .2s;
  }
  .hero.on{
    border-left-color:var(--ok);
    background:linear-gradient(90deg,rgba(34,197,94,.08),transparent 62%);
  }
  .hero.off{
    border-left-color:var(--warn);
    background:linear-gradient(90deg,rgba(245,158,11,.08),transparent 62%);
  }
  .hero-info{ flex:1; min-width:250px; }
  .hero-label{
    font-size:11.5px; color:var(--dim);
    letter-spacing:.7px; text-transform:uppercase;
  }
  .hero-state{ font-size:26px; font-weight:700; margin-top:8px; line-height:1.2; }
  .hero.on  .hero-state{ color:var(--ok); }
  .hero.off .hero-state{ color:var(--warn); }
  .hero-hint{ font-size:12.5px; color:var(--dim); margin-top:9px; line-height:1.55; }
  .bigswitch{
    font-size:17px; font-weight:700; padding:17px 36px;
    border-radius:12px; min-width:188px; letter-spacing:.5px;
  }
  .bigswitch.off{ background:var(--ok); border-color:var(--ok); color:#fff; }
  .bigswitch.off:hover{ background:#16a34a; border-color:#16a34a; }
  .bigswitch.on{ background:var(--panel2); border-color:var(--line); color:var(--fg); }
  .bigswitch.on:hover{ background:#252a35; border-color:#3a4150; }
  .stats{
    display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
    gap:12px; padding:18px 22px 4px;
  }
  .card{
    background:var(--panel); border:1px solid var(--line);
    border-radius:10px; padding:14px 16px;
  }
  .card .k{ font-size:12px; color:var(--dim); }
  .card .v{ font-size:22px; font-weight:600; margin-top:4px; }
  .card .v.small{ font-size:14px; font-weight:500; line-height:1.4; }
  .nowbox{
    margin:14px 22px 0; padding:14px 16px;
    background:var(--panel); border:1px solid var(--line); border-radius:10px;
  }
  .nowlabel{ font-size:12px; color:var(--dim); margin-bottom:6px; }
  .nowtext{ font-size:15px; line-height:1.5; word-break:break-all; }
  .nowerr{ font-size:13px; color:#ff7a7a; margin-top:6px; word-break:break-all; }
  .nowmeta{ font-size:12px; color:var(--dim); margin-top:8px; }
  main{
    flex:1; display:grid; grid-template-columns:1.35fr 1fr; gap:16px;
    padding:16px 22px 22px; min-height:0;
  }
  .col{ display:flex; flex-direction:column; min-height:0; }
  .col h2{
    font-size:13px; font-weight:600; color:var(--dim);
    text-transform:uppercase; letter-spacing:.8px; margin-bottom:10px;
  }
  .list{
    flex:1; overflow-y:auto; background:var(--panel);
    border:1px solid var(--line); border-radius:10px; padding:6px;
    max-height:58vh;
  }
  .msg{
    display:flex; gap:10px; padding:9px 11px; border-radius:8px;
    align-items:flex-start;
  }
  .msg+.msg{ border-top:1px solid #21252e; }
  .msg .who{ font-weight:600; color:var(--accent); min-width:62px; font-size:13px; }
  .msg .txt{ flex:1; word-break:break-word; }
  .msg .tm{ color:var(--dim); font-size:11px; white-space:nowrap; }
  .msg.out .who{ color:var(--ok); }
  .msg .tag{
    font-size:10px; padding:1px 6px; border-radius:4px;
    background:var(--panel2); color:var(--dim); border:1px solid var(--line);
  }
  .ev{ padding:7px 11px; font-size:13px; display:flex; gap:10px; }
  .ev+.ev{ border-top:1px solid #21252e; }
  .ev .tm{ color:var(--dim); font-size:11px; white-space:nowrap; }
  .empty{ color:var(--dim); text-align:center; padding:26px 0; font-size:13px; }
  footer{
    padding:12px 22px; border-top:1px solid var(--line);
    background:var(--panel); color:var(--dim); font-size:12.5px; text-align:center;
  }
  footer b{ color:var(--fg); }
  .banner{
    margin:0 22px; padding:11px 16px; border-radius:9px; font-size:13px;
    background:rgba(245,158,11,.12); border:1px solid rgba(245,158,11,.35);
    color:#fbbf24;
  }
  /* ★ 上次退出原因（2026-09-29）。红底，因为它是"为什么它没了"的答案，
     必须比普通提示更显眼 —— 用户为这件事已经反复重开过很多次。 */
  .exitbar{
    margin:0 22px 4px; padding:11px 16px; border-radius:9px; font-size:12.5px;
    background:rgba(239,68,68,.10); border:1px solid rgba(239,68,68,.35);
    color:#fca5a5; word-break:break-all; line-height:1.6;
  }
  .exitbar b{ color:#fecaca; }
  .exitbar .path{ color:var(--dim); font-size:11.5px; }
  /* ★ 看门狗状态条（2026-09-29）。刻意做得比 exitbar 低调：
     它是"好消息/背景信息"，不该跟"上次怎么死的"抢注意力。 */
  .wdbar{
    margin:0 22px 4px; padding:9px 16px; border-radius:9px; font-size:12px;
    background:rgba(34,197,94,.08); border:1px solid rgba(34,197,94,.28);
    color:#86efac; line-height:1.6;
  }
  .wdbar b{ color:#bbf7d0; }
  .wdbar.warn{
    background:rgba(245,158,11,.09); border-color:rgba(245,158,11,.32);
    color:#fcd34d;
  }
  .wdbar.warn b{ color:#fde68a; }
  .wdbar .path{ color:var(--dim); font-size:11.5px; }
  /* ★ 持续连不上时的"那我该怎么办"（2026-09-29）。
     为什么要单独一条：需求说明是"每次都要退出去重新打开才能用，很神经病"。
     现在程序真没了会自动回来，所以第一句必须是"不用管它、稍等"，
     而不是又让他去重开 —— 否则他照样会去点图标。
     只在连续 10 轮都连不上时才出现，免得一次抖动就跳出来吓人。 */
  .connhelp{
    margin:0 22px 4px; padding:10px 16px; border-radius:9px; font-size:12.5px;
    background:rgba(56,189,248,.09); border:1px solid rgba(56,189,248,.30);
    color:#7dd3fc; line-height:1.65;
  }
  .connhelp b{ color:#bae6fd; }
  /* ★ 通用隐藏类（2026-09-29 补）。原来只有 .banner.hide 有定义，
     而 exitbar / wdbar / connhelp 都是靠加一个 hide class 来隐藏的 ——
     结果它们**根本没被隐藏**，只显示一个空的圆角框。 */
  .hide{ display:none; }
  /* 停止按钮的"确认态"：变红加粗，明确告诉用户再点一次才会停 */
  .actions button.armed{
    background:rgba(239,68,68,.35); border-color:#ef4444; color:#fff;
    font-weight:600;
  }
  .banner.hide{ display:none; }
  @media(max-width:820px){ main{ grid-template-columns:1fr; } }
</style>
</head>
<body>
<header>
  <div class="brand">微信AI助手<span class="ver">v4</span></div>
  <div class="state"><span class="dot" id="dot"></span><span id="stateText">连接中…</span></div>
  <div class="actions">
    <button id="btnPause">暂停</button>
    <button id="btnReload">重载配置</button>
    <button id="btnStop" class="danger">■ 立即停止</button>
  </div>
</header>

<!-- ★ 上次退出原因（2026-09-29 新增）。
     需求说明："网页总是忽然回复完两条消息之后，就说程序因为某些原因
     退出去了，每次都要重开，很神经病。"
     以前重开之后什么线索都没有，只能再撞一次。
     现在程序每次启动都会把**上一次的退出原因**顶到这里，
     黑窗口关了也照样看得到。 -->
<div id="exitbar" class="exitbar hide"></div>

<!-- ★ 看门狗状态（2026-09-29 新增）。
     用户真正的痛点是"出问题还得我自己退出去重新进来"。
     所以加了一个独立进程盯着主程序，这里告诉用户"有人在替你守着"，
     以及它已经自动救回来几次 —— 否则这个功能在后台悄悄跑，
     用户只会以为它没实现。 -->
<div id="wdbar" class="wdbar hide"></div>

<!-- ★ 持续连不上时的指引（2026-09-29）。
     放在最后：它是"前面所有信息都没用了"时才出现的一句话。 -->
<div id="connhelp" class="connhelp hide"></div>

<section class="hero" id="hero">
  <div class="hero-info">
    <div class="hero-label">自动回复总开关</div>
    <div class="hero-state" id="heroState">连接中…</div>
    <div class="hero-hint" id="heroHint"></div>
  </div>
  <button class="bigswitch" id="bigSwitch">…</button>
</section>

<div id="banner" class="banner hide"></div>

<section class="stats" id="stats"></section>

<section class="stats" id="engstats"></section>

<div class="nowbox">
  <div class="nowlabel">当前一轮的判定</div>
  <div id="lastcycle" class="nowtext">（还没跑过一轮）</div>
  <div id="lasterr" class="nowerr" style="display:none"></div>
  <div id="wchwnd" class="nowmeta">还没连上微信窗口</div>
  <div id="kindpolicy" class="nowmeta"></div>
  <div id="aistate" class="nowmeta"></div>
</div>

<main>
  <div class="col">
    <h2>消息流水</h2>
    <div class="list" id="msgs"><div class="empty">暂无消息</div></div>
  </div>
  <div class="col">
    <h2>运行日志</h2>
    <div class="list" id="logs"><div class="empty">暂无日志</div></div>
  </div>
</main>

<footer>
  紧急停止热键：<b id="hotkey">Ctrl+Alt+Q</b> —— 任何时候按下立即停止，不需要切换窗口
</footer>

<script>
const $ = id => document.getElementById(id);

async function api(path, method = 'GET', body = null) {
  const opt = { method, headers: { 'Content-Type': 'application/json' } };
  if (body) opt.body = JSON.stringify(body);
  const r = await fetch(path, opt);
  return await r.json();
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function setState(st) {
  const dot = $('dot'), txt = $('stateText');
  dot.className = 'dot';
  if (st.alive === false) {
    dot.classList.add('dead'); txt.textContent = '已停止';
  } else if (st.paused) {
    dot.classList.add('pause'); txt.textContent = '已暂停（不回复）';
  } else if (st.state === 'running') {
    dot.classList.add('run'); txt.textContent = '运行中';
  } else {
    txt.textContent = st.state || '未知';
  }
  if (st.hotkey) $('hotkey').textContent = st.hotkey;

  const b = $('banner');
  if (st.dry_run) {
    b.className = 'banner';
    b.textContent = '当前是「演练模式」(dry_run=true)：只识别消息、不发送任何内容。确认没问题后到 config.json 把 dry_run 改成 false。';
  } else {
    b.className = 'banner hide';
  }
  $('btnPause').textContent = st.paused ? '恢复' : '暂停';
}

function renderStats(s, st) {
  const e = (st && st.engine) || {};
  const w = st && st.wechat ? st.wechat : {};
  const items = [
    ['今日收到', s.in_24h],
    ['今日回复', s.out_24h],
    ['近1小时回复', s.out_1h],
    ['聊过的人数', s.contacts],
    ['累计消息', s.total_messages],
  ];
  $('stats').innerHTML = items.map(([k, v]) =>
    `<div class="card"><div class="k">${k}</div><div class="v">${v == null ? '-' : v}</div></div>`
  ).join('');

  // ---- 引擎实时信息 ----
  const idle = (st && st.idle_s != null) ? st.idle_s : null;
  const eng = [
    ['工作模式', e.mode === 'auto' ? 'auto（自动扫未读）' : 'current（只盯当前会话）'],
    ['白名单', e.whitelist && e.whitelist.length
        ? e.whitelist.length + ' 人' : '空（不会回复任何人）'],
    ['轮询轮次', e.cycles],
    ['实际OCR次数', e.ocr_runs],
    ['已回复', e.replies],
    ['已跳过', e.skipped],
    ['你的空闲', idle == null ? '-' : idle + ' 秒'],
  ];
  $('engstats').innerHTML = eng.map(([k, v]) =>
    `<div class="card"><div class="k">${k}</div><div class="v small">${v == null ? '-' : esc(String(v))}</div></div>`
  ).join('');

  // ---- 当前判定 ----
  $('lastcycle').textContent = e.last_cycle || '（还没跑过一轮）';
  // 三种"暂停"状态都高亮，且文案要说清"为什么"和"怎么恢复"
  const paused = e.window_hidden || e.desktop_locked;
  $('lastcycle').style.color = paused ? 'var(--warn, #e6a23c)' : '';
  if (e.desktop_locked) {
    $('lasterr').textContent = '电脑处于锁屏 / 登录界面 —— 暂停处理。'
      + '锁屏时 Windows 不允许任何程序把窗口切到前台，消息发不出去，'
      + '这是系统限制不是脚本的问题。解锁后会自动继续，'
      + '锁屏期间收到的消息解锁后也会正常回复。';
    $('lasterr').style.display = 'block';
  } else if (e.window_hidden) {
    $('lasterr').textContent = '微信被收进托盘了（点关闭就会这样），现在读不到消息。'
      + '点开微信即可自动继续；或把 config.json 的 engine.revive_hidden_window 改成 true，'
      + '让脚本自己还原窗口。';
    $('lasterr').style.display = 'block';
  } else if (e.last_error) {
    $('lasterr').textContent = '最近一次异常：' + e.last_error;
    $('lasterr').style.display = 'block';
  } else {
    $('lasterr').style.display = 'none';
  }
  if (w.hwnd) {
    $('wchwnd').textContent = '微信窗口 hwnd=' + w.hwnd
      + '（' + (w.window_size ? w.window_size.join('×') : '?') + '）'
      + '　截图 ' + w.shots + ' 次　借用前台 ' + w.focus_steals + ' 次';
  } else {
    $('wchwnd').textContent = '还没连上微信窗口';
  }

  // ---- 消息类型策略（哪些类型走 AI、哪些只回一句、哪些不回）----
  const pol = (st && st.replier && st.replier.kind_policy) || null;
  if (pol) {
    const by = { ai: [], generic: [], skip: [] };
    Object.keys(pol).forEach(k => {
      if (by[pol[k]]) by[pol[k]].push(KIND_CN[k] || k);
    });
    $('kindpolicy').textContent =
      '消息类型策略 —— 交给AI：' + (by.ai.join('、') || '无')
      + '　｜　只回一句：' + (by.generic.join('、') || '无')
      + '　｜　不回：' + (by.skip.join('、') || '无')
      + '（想改：config.json 的 reply.kind_policy）';
  } else {
    $('kindpolicy').textContent = '';
  }

  // ---- AI 通道 + 失败退避（2026-09-29 新增）----
  // 这两条是"为什么没回"的最后一层解释：
  //   · api_ready=false → key 没填，只在用本地规则库
  //   · backoff 非空     → 某个人连续失败，正在按阶梯等待重试
  const bits = [];
  bits.push(e.api_ready
    ? 'AI 通道：已配置（DeepSeek）'
    : 'AI 通道：未配置 key —— 现在只用本地规则库（也能回，但语气不自然）');
  const bo = e.backoff || [];
  if (bo.length) {
    bits.push('重试等待中：' + bo.map(b =>
      `${b.contact} 连续失败 ${b.fails} 次，${b.left_s}s 后重试`).join('；'));
  }
  $('aistate').textContent = bits.join('　｜　');
  $('aistate').style.color = (bo.length || !e.api_ready)
    ? 'var(--warn, #e6a23c)' : '';
}

// ---- 顶部总开关 ----
// 这一块是用户唯一需要看的地方：一眼知道"在不在自动回复"，一键开/关。
// 有五种状态，顺序很重要 —— 先报"为什么停了"，再报开关本身。
function renderHero(st) {
  const e = (st && st.engine) || {};
  const hero = $('hero'), btn = $('bigSwitch');
  const stopped = !!st.paused;
  // "真的在工作" = 没暂停、微信可见、没锁屏、且不是演练模式
  const working = !stopped && !e.window_hidden && !e.desktop_locked && !st.dry_run;

  hero.className = 'hero ' + (working ? 'on' : 'off');

  if (e.desktop_locked) {
    $('heroState').textContent = '电脑锁屏中 —— 暂时停着';
    $('heroHint').textContent =
      '锁屏时 Windows 不允许任何程序切窗口，消息发不出去（系统限制）。'
      + '解锁后会自动继续，锁屏期间收到的消息也会补上。';
  } else if (e.window_hidden) {
    $('heroState').textContent = '微信收在托盘里 —— 读不到消息';
    $('heroHint').textContent =
      '点开微信（点托盘图标）就会自动继续。注意：点微信的 × 是"收进托盘"，'
      + '不是退出，所以很容易不小心关掉。';
  } else if (stopped) {
    $('heroState').textContent = '已暂停';
    $('heroHint').textContent = '引擎停着，现在不会回复任何人。点右边按钮继续。';
  } else if (st.dry_run) {
    $('heroState').textContent = '演练模式（不会真发）';
    $('heroHint').textContent =
      '能识别、能生成回复、面板上能看到，但绝不真发出去。'
      + '要真正自动回复，把 config.json 的 dry_run 改成 false。';
  } else {
    const wl = e.whitelist || [];
    $('heroState').textContent = '正在自动回复';
    $('heroHint').textContent = wl.length
      ? ('盯着 ' + wl.length + ' 个人：' + wl.join('、')
         + '　·　已回复 ' + (e.replies || 0) + ' 条')
      : '⚠ 白名单是空的 —— 不会回复任何人。请在 wechat_whitelist.txt 里填名字。';
  }

  btn.textContent = stopped ? '▶ 开始自动回复' : '⏸ 暂停自动回复';
  btn.className = 'bigswitch ' + (stopped ? 'off' : 'on');
}

// 消息类型的中文名（和后端 kinds.py 的 KIND_LABELS 保持一致）
const KIND_CN = {
  text: '文字', image: '图片', video: '视频', sticker: '表情', voice: '语音',
  file: '文件', link: '链接', miniapp: '小程序', chatrecord: '聊天记录',
  redpacket: '红包', transfer: '转账', location: '位置', card: '名片',
  notice: '群公告', system: '系统', unknown: '非文字'
};

function renderMsgs(arr) {
  if (!arr || !arr.length) { $('msgs').innerHTML = '<div class="empty">暂无消息</div>'; return; }
  $('msgs').innerHTML = arr.map(m => {
    const out = m.direction === 'out';
    // 只给"非文字"消息打类型标签：文字是常态，标出来反而吵
    const kind = (m.kind && m.kind !== 'text')
      ? `<span class="tag">${esc(KIND_CN[m.kind] || m.kind)}</span>` : '';
    // engine 字段标出这条回复是哪条路来的（ai / rule / generic / skip / dry_run）
    const eng = m.engine ? `<span class="tag">${esc(m.engine)}</span>` : '';
    return `<div class="msg ${out ? 'out' : ''}">
      <span class="who">${esc(m.contact)}</span>
      <span class="txt">${out ? '↩ ' : ''}${esc(m.content)} ${kind}${eng}</span>
      <span class="tm">${esc(m.ts_str || '').slice(5)}</span>
    </div>`;
  }).join('');
}

function renderLogs(arr) {
  if (!arr || !arr.length) { $('logs').innerHTML = '<div class="empty">暂无日志</div>'; return; }
  $('logs').innerHTML = arr.map(e =>
    `<div class="ev"><span class="tm">${esc(e.ts_str || '').slice(5)}</span>
     <span>${esc(e.event)} ${e.detail ? '· ' + esc(e.detail) : ''}</span></div>`
  ).join('');
}

// ★★ 连接失败的重试与分级提示（2026-09-29 重写）★★
//
// 需求说明："网页总是忽然回复完两条消息之后，就说这个程序因为某些原因
//           退出去了，每次都要退出去重新打开才能用，很神经病。"
//
// 老实现的问题：refresh() 里**任何一次**请求失败，立刻把状态灯打成红色，
// 文案直接断言"程序可能已经退出"（前面还挂着"无法连接"四个字）。
// 而引擎发消息的那几秒会抢前台、跑 OCR、调大模型，本机负载一高，
// 一次 fetch 抖一下太正常了。用户看到"程序已退出"就去重开 ——
// 于是"用一下就卡一下"。
//
// 现在：
//   · 失败先自动重试（3 次，间隔递增），大多数抖动根本不会显示出来；
//   · 连续失败才提示，且文案分级 —— 前几次是"正在重试"（黄），
//     持续失败才升级成"连不上"（红），并且**必须给出最后正常的时间**，
//     让用户能自己判断是"程序死了"还是"网络/负载抖了一下"；
//   · 一旦恢复，立刻回到正常状态，不再残留红色。
let failStreak = 0;
let lastOkAt = null;

async function fetchStatusOnce() {
  const st = await api('/api/status');
  // ★ 关键：先把 4 个请求里最容易失败的那一个拿到手，再并行取其余三个。
  //   任一失败都算这一轮失败（catch 会接住）。
  const [stats, msgs, logs] = await Promise.all([
    api('/api/stats'), api('/api/messages'), api('/api/events')
  ]);
  return { st, stats, msgs, logs };
}

function hideConnHelp() {
  const help = $('connhelp');
  if (help) help.className = 'connhelp hide';
}

function showConnProblem() {
  const dot = $('dot'), txt = $('stateText');
  if (failStreak < 5) {
    // 还在重试窗口里 —— 不要把用户吓去重开程序
    dot.className = 'dot pause';
    txt.textContent = '面板暂时连不上，正在重试…（第 ' + failStreak + ' 次）';
  } else {
    dot.className = 'dot dead';
    const ago = lastOkAt
      ? ('最后一次正常：' + lastOkAt.toLocaleTimeString())
      : '本次打开后从未连上过';
    txt.textContent = '连不上程序了（已连续 ' + failStreak + ' 次）· ' + ago;
  }
  // ★ 连不上超过 10 轮才给"那我该怎么办"（2026-09-29）。
  //   第一句必须是"不用管它" —— 用户为这件事反复重开过很多次，
  //   现在程序真没了会自动回来，不能再让他去点图标。
  const help = $('connhelp');
  if (help) {
    if (failStreak >= 10) {
      help.className = 'connhelp';
      help.innerHTML = '<b>不用管它</b> —— 程序万一没了/卡住了，看门狗会在'
        + '半分钟内自动把它拉回来，这个页面会自己恢复，<b>不需要你重开</b>。'
        + '如果等了一分钟还没好，再双击桌面上的「微信AI助手」图标。';
    } else {
      help.className = 'connhelp hide';
    }
  }
}

// 防止重试把轮询叠起来：上一轮还没结束就跳过这一轮。
let refreshing = false;

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const r = await fetchStatusOnce();
        failStreak = 0;
        lastOkAt = new Date();
        setState(r.st);
        renderHero(r.st);
        renderExitBar(r.st);
        renderWatchdog(r.st);
        hideConnHelp();          // 连上了就把"该怎么办"收掉
        renderStats(r.stats, r.st);
        renderMsgs(r.msgs);
        renderLogs(r.logs);
        return;
      } catch (e) {
        failStreak++;
        if (attempt < 2) {
          await new Promise(res => setTimeout(res, 400 * (attempt + 1)));
        }
      }
    }
    showConnProblem();
  } finally {
    refreshing = false;
  }
}

// ★ 上次退出原因：只在"上一次运行确实退过"时显示。
//   同时给出一条"你该做什么"的提示 —— 光说原因用户还是不知道怎么办。
function renderExitBar(st) {
  const bar = $('exitbar');
  const txt = st && st.last_exit;
  if (!txt) { bar.className = 'exitbar hide'; return; }
  const path = st.exit_log_path || '';
  // 按原因给不同的下一步建议
  let advice = '如果你不记得点过停止，那多半就是它 —— 下次留意一下。';
  if (/黑窗口被关闭/.test(txt)) {
    // ★ 2026-09-29：默认启动路径已经不弹黑窗口了（见 _open_panel.py），
    //   所以这条多半来自更早的版本，或者用户手动跑了 start.bat。
    //   文案不能再写"请最小化那个窗口"—— 用户现在根本看不到窗口。
    advice = '关掉那个黑窗口就等于关掉程序，这是 Windows 的行为（窗口是'
           + '程序的宿主，关掉它就结束进程）。'
           + '现在从桌面图标启动已经不再弹窗口了，正常用不会再遇到这条。';
  } else if (/单实例锁/.test(txt)) {
    advice = '说明你重复启动了：程序本来就在跑，新起的那次被挡回去了。'
           + '这种情况不用管，原来那个还好好的。';
  } else if (/Ctrl\+C/.test(txt)) {
    advice = '黑窗口里按了 Ctrl+C 就会停。';
  }
  bar.className = 'exitbar';
  bar.innerHTML = '<b>上次是怎么退出的：</b>' + esc(txt)
    + '<br>' + esc(advice)
    + (path ? '<br><span class="path">完整记录：' + esc(path) + '</span>' : '');
}


// ★ 看门狗状态（2026-09-29 新增）。
//
// 用户报障的核心其实不是"程序偶尔出问题"，而是
// "出问题还得我自己退出去重新进来，很神经病"。
// 所以加了一个独立进程 watchdog.py 盯着主程序。这里必须把它显示出来：
//   · 显示"有人替你守着" —— 让用户知道不用再手动重开
//   · 显示"已自动救回来 N 次" —— 这才是它真的在工作过的证据
//   · 没在跑时用黄色提醒 —— 静默失效是最糟的
function renderWatchdog(st) {
  const bar = $('wdbar');
  const wd = (st && st.watchdog) || null;
  if (!wd || wd.running !== true) {
    // 没在跑：黄色提醒，并告诉用户为什么/怎么办
    bar.className = 'wdbar warn';
    const hint = (wd && wd.hint) ? wd.hint : '没有收到看门狗心跳。';
    bar.innerHTML = '<b>看门狗没在跑</b> —— ' + esc(hint)
      + '<br>没有它的话，程序万一没了/卡住了就**不会自动拉回来**，'
      + '你还是得自己退出去重新打开。'
      + '<br>想开启：确认 config.json 里 <b>watchdog.enabled = true</b>，'
      + '然后重启程序。';
    return;
  }
  const n = Number(wd.total_restarts || 0);
  bar.className = 'wdbar';
  let html = '<b>看门狗在守着</b> —— 程序万一没了或卡住，会自动把它拉回来，'
           + '你不用再自己退出去重新打开。';
  if (n > 0) {
    html += '<br>已经自动救回来 <b>' + n + '</b> 次。';
    if (wd.last_reason) {
      html += '最近一次的原因：' + esc(wd.last_reason);
    }
    html += '<br><span class="path">每次的详细死因都在 '
          + 'data/watchdog.log 里。</span>';
  } else {
    html += '<br><span class="path">到目前为止还没用上（没有意外退出过）。'
          + '</span>';
  }
  bar.innerHTML = html;
}


// ★ 「立即停止」改成"点两次才真停"（2026-09-29 修）。
//
// 用户抱怨程序"用一会儿就退出去了"，而这里过去是**单击即停**，
// 就挨着「重载配置」，误点一下整个程序就没了 —— 而且因为
// 停的是程序本身，用户连"是我点错了"都看不出来。
//
// 保留"不弹对话框"的原则（紧急时不该被对话框耽误）：
// 第一次点击只是把按钮变成红色确认态，第二次才真停，2 秒内不点就自动复位。
// 真正的"零延迟紧急停止"仍然是全局热键 Ctrl+Alt+Shift+Q —— 那条路没变。
let stopArmed = 0;
$('btnStop').onclick = async () => {
  const btn = $('btnStop');
  const now = Date.now();
  if (now - stopArmed > 2000) {
    stopArmed = now;
    btn.textContent = '再点一次 = 停止程序';
    btn.classList.add('armed');
    setTimeout(() => {
      if (Date.now() - stopArmed >= 2000) {
        btn.textContent = '■ 立即停止';
        btn.classList.remove('armed');
        stopArmed = 0;
      }
    }, 2100);
    return;
  }
  stopArmed = 0;
  btn.textContent = '正在停止…';
  try { await api('/api/stop', 'POST'); } catch (e) {}
  setTimeout(refresh, 400);
};
$('btnPause').onclick = async () => {
  const st = await api('/api/status');
  await api(st.paused ? '/api/resume' : '/api/pause', 'POST');
  refresh();
};
$('btnReload').onclick = async () => { await api('/api/reload', 'POST'); refresh(); };

// 大开关：一下切换"开始 / 暂停自动回复"
$('bigSwitch').onclick = async () => {
  const btn = $('bigSwitch');
  const st = await api('/api/status');
  const back = btn.textContent;
  btn.disabled = true;
  btn.textContent = st.paused ? '正在开启…' : '正在暂停…';
  try {
    await api(st.paused ? '/api/resume' : '/api/pause', 'POST');
  } catch (e) {
    btn.textContent = back;
  } finally {
    btn.disabled = false;
    refresh();
  }
};

refresh();
setInterval(refresh, 1500);
</script>
</body>
</html>
"""


class WebUI:
    def __init__(self, host, port, ctx):
        """
        ctx 需要提供：
          status()   -> dict
          stats()    -> dict
          messages() -> list
          events()   -> list
          stop() / pause() / resume() / reload()
          log(msg)
        """
        self.host = host
        self.port = port
        self.ctx = ctx
        self.httpd = None
        self.thread = None
        self.actual_port = port

    def start(self):
        ctx = self.ctx
        page = PAGE.encode('utf-8')

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _send(self, code, body, ctype='application/json; charset=utf-8'):
                if isinstance(body, (dict, list)):
                    body = json.dumps(body, ensure_ascii=False).encode('utf-8')
                elif isinstance(body, str):
                    body = body.encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                try:
                    self.wfile.write(body)
                except Exception:
                    pass

            def do_GET(self):
                path = urlparse(self.path).path
                try:
                    if path in ('/', '/index.html'):
                        return self._send(200, page, 'text/html; charset=utf-8')
                    if path == '/api/status':
                        return self._send(200, ctx['status']())
                    if path == '/api/stats':
                        return self._send(200, ctx['stats']())
                    if path == '/api/messages':
                        return self._send(200, ctx['messages']())
                    if path == '/api/events':
                        return self._send(200, ctx['events']())
                    if path == '/api/config':
                        return self._send(200, ctx['config']())
                    # ★ 待发队列（2026-10-29，P0-4）：面板可见可操作
                    if path == '/api/queue':
                        fn = ctx.get('queue')
                        return self._send(200, fn() if fn else
                                          {'stats': {}, 'tasks': []})
                    return self._send(404, {'error': 'not found'})
                except Exception as e:
                    return self._send(500, {'error': repr(e)})

            def do_POST(self):
                path = urlparse(self.path).path
                try:
                    if path == '/api/stop':
                        ctx['stop']()
                        return self._send(200, {'ok': True, 'msg': '已发出停止指令'})
                    if path == '/api/pause':
                        ctx['pause']()
                        return self._send(200, {'ok': True})
                    if path == '/api/resume':
                        ctx['resume']()
                        return self._send(200, {'ok': True})
                    if path == '/api/reload':
                        ctx['reload']()
                        return self._send(200, {'ok': True})
                    # ★ 待发队列操作（2026-10-29，P0-4）
                    #   body: {"action": "pause|resume|cancel|retry|clear_dead",
                    #          "id": <task_id>}（clear_dead 不需要 id）
                    if path == '/api/queue':
                        n = int(self.headers.get('Content-Length') or 0)
                        try:
                            body = json.loads(self.rfile.read(n) or b'{}')
                        except Exception:
                            body = {}
                        action = str(body.get('action') or '')
                        q = ctx.get('queue_get', lambda: None)()
                        if q is None:
                            return self._send(409, {'ok': False,
                                                    'error': '队列不可用'})
                        tid = body.get('id')
                        if action in ('pause', 'resume', 'cancel', 'retry') \
                                and tid is None:
                            return self._send(400, {'ok': False,
                                                    'error': '缺少 id'})
                        if action == 'pause':
                            q.pause(tid)
                        elif action == 'resume':
                            q.resume(tid)
                        elif action == 'cancel':
                            q.cancel(tid)
                        elif action == 'retry':
                            q.retry_now(tid)
                        elif action == 'clear_dead':
                            q.clear_dead()
                        else:
                            return self._send(400, {'ok': False,
                                                    'error': '未知动作：%s'
                                                             % action})
                        return self._send(200, {'ok': True})
                    return self._send(404, {'error': 'not found'})
                except Exception as e:
                    return self._send(500, {'error': repr(e)})

            def log_message(self, *a):
                pass

        last_err = None
        for port in range(self.port, self.port + 12):
            try:
                self.httpd = ThreadingHTTPServer((self.host, port), Handler)
                self.actual_port = port
                break
            except OSError as e:
                last_err = e
                continue
        if self.httpd is None:
            raise RuntimeError('Web 面板端口被占用（试过 %d~%d）：%r'
                               % (self.port, self.port + 11, last_err))

        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return 'http://%s:%d/' % (self.host, self.actual_port)

    def stop(self):
        try:
            if self.httpd:
                self.httpd.shutdown()
                self.httpd.server_close()
        except Exception:
            pass
