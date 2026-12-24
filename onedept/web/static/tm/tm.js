/* 车间时间机器（M3，D-009 §1）：读取预跑卡组回放。
   流程：选牌（牌面朝下）→ 快进 → 线索板逐步连线 → 第 N 晚侦探主动推送（定格）→ 核查回报（定格）
        → 翻牌核对 → 选整改（对的 / 看似合理但错的）→ 快进 ≥ 3 周，过样本门槛才显示效果 → 月度小结 → 平台调用面板。
   参数：?deck=<卡组>&auto=1&card=C1&fix=correct|wrong&speed=<倍速>   auto=1 时整套自动跑完（E6 排练用）。
         ?pitch=1 路演模式（D-012）：隐藏次要面板（每晚条带、基线小表、统计明细收进可展开区），字号按 1280×720 投屏放大。 */
(() => {
'use strict';
const Q = new URLSearchParams(location.search);
const AUTO = Q.get('auto') === '1';
const PITCH = Q.get('pitch') === '1';
if (PITCH) document.body.classList.add('pitch');
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const sleep = ms => new Promise(r => setTimeout(r, ms));
const NS = 'http://www.w3.org/2000/svg';
const TYPE_ZH = {shift: '班次', operator: '操作人', maintenance_induced: '维修后复发', material_lot: '来料批次', utility: '公用动力',
  environment: '车间环境', changeover: '换模换型', maintenance_interval: '保养周期', process_change: '工艺变更', other: '其他'};
const ROLE_ZH = {extract: '上报抽取', followup: '追问', clue: '口语线索', detective: '侦探（每晚）', baseline_b2: '基线 B2',
  judge: '判题', transcribe: '转写', embed: '嵌入'};
const SEC_PER_DAY = 0.85;                  // 1× 时每模拟天的秒数
const FREEZE_MS = {push: 5200, check: 4200, effect: 5200, effect_end: 5200, reveal: 6500};
const FREEZE_MIN_MS = {reveal: 3000};      // 翻牌定格至少 3 秒（D-012），手动模式下 3 秒内点击不翻页
const SYS = [['detective', '侦探', '本产品'], ['b1', 'B1', '统计透视'], ['b2', 'B2', '整段交给同一模型'], ['b3', 'B3', '关掉模型']];
const BFS = PITCH ? {ln: 17, eq: 16, tick: 16, dec: 16} : {ln: 13, eq: 11, tick: 11, dec: 12};   // 线索板字号（px）
const S = {deck: null, card: null, cardIdx: -1, T: 0, target: 0, speed: Number(Q.get('speed') || 1), playing: false,
  phase: 'intro', fix: null, frozen: false, errors: [], shown: new Set(), lastNight: -1, nightShown: -1, freezeQueue: [],
  done: false, firedMoments: new Set(), freezeKind: null, freezeLog: [], slowUntil: 0, wiredKey: null};
window.__tm = S;
window.addEventListener('error', e => S.errors.push(String(e.message || e)));

/* ------------------------------------------------------------------ 载入 */
async function j(u) { const r = await fetch(u, {cache: 'no-store'}); if (!r.ok) throw new Error(`${u} → ${r.status}`); return r.json(); }
async function loadDeck() {
  let id = Q.get('deck');
  if (!id) {
    try { const idx = await j('/decks/index.json'); const ds = idx.decks || []; const gw = ds.filter(d => d.provider === 'gateway');
      id = (gw.length ? gw[gw.length - 1] : ds[ds.length - 1]).deck_id; } catch (e) { id = 'dev-mock'; }
  }
  S.deckId = id;
  S.deck = await j(`/decks/${id}/deck.json`);
  const b = $('#badge');
  b.textContent = S.deck.replay_label;
  if (S.deck.provider === 'gateway') b.classList.add('gw');
  else if (S.deck.provider === 'offline') { b.classList.add('off'); document.body.classList.add('offline'); }   // 统计模式：不挂 mock 角标
  else { $('#mockRibbon').classList.remove('hidden'); document.body.classList.add('mock'); }
  // D-015 §6：统计模式（未接平台模型）界面不写「AI」，改称「系统」；平台名「OpenCSG AI Gateway」不算
  $('#whoFind').textContent = `${who()}来找`;
  $('#hidH2').textContent = `${who()}看不到这张牌，只看车间记录`;
}

/** 界面上称呼找原因的一方（后面直接接中文）：统计模式卡组为「系统」，平台卡组（与只验流程的 mock 卡组）为「AI 」。 */
function who() { return S.deck && S.deck.provider === 'offline' ? '系统' : 'AI '; }

/* ------------------------------------------------------------------ 开场：4 秒内画面在动 */
function intro() {
  const fan = $('#fan'); fan.innerHTML = '';
  const n = S.deck.cards.length;
  S.deck.cards.forEach((c, i) => {
    const el = document.createElement('div');
    el.className = 'card'; el.dataset.i = i;
    el.innerHTML = `<div class="inner"><div class="back"></div><div class="face"></div></div><div class="no">第 ${i + 1} 张</div>`;
    el.style.transform = 'translateY(30vh) rotate(0deg)'; el.style.opacity = '0';
    el.onclick = () => pick(i);
    fan.appendChild(el);
    setTimeout(() => {
      const off = i - (n - 1) / 2;
      el.style.opacity = '1';
      el.style.transform = `translateX(${off * 13.2}vw) translateY(${Math.abs(off) * 1.4}vw) rotate(${off * 6}deg)`;
    }, 150 + i * 160);
  });
  const shop = $('#shop'), lbl = $('#shopLbl');
  const eqs = Object.keys(S.deck.factory.equipment);
  shop.innerHTML = eqs.map((e, i) => `<div style="--dl:${((i * 0.37) % 2.4).toFixed(2)}s"></div>`).join('');
  lbl.innerHTML = eqs.map(e => `<span>${e}</span>`).join('');
  const t0 = performance.now();
  // 开场动效：车间设备随机「报修」闪红，计数上涨（示意上报进来；不是任何一张牌的数据）
  let pings = 0, nextPing = 0;
  const tiles = shop.querySelectorAll('div');
  (function tick() {
    if (S.phase !== 'intro') return;
    const now = performance.now(), s = (now - t0) / 1000;
    const h = Math.floor(s * 2.4) % 24, m = Math.floor(s * 144) % 60;
    if (now >= nextPing && tiles.length) {
      const k = Math.floor(Math.random() * tiles.length), tl = tiles[k];
      tl.classList.add('hit'); tl.insertAdjacentHTML('beforeend', '<span class="pg">报修</span>');
      setTimeout(() => { tl.classList.remove('hit'); const pg = tl.querySelector('.pg'); if (pg) pg.remove(); }, 1300);
      pings++; nextPing = now + 380 + Math.random() * 520;
    }
    $('#introClock').innerHTML = `模拟车间时钟 ${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')} · 3 班倒 · ${tiles.length} 台设备 · 已上报 <span id="introCount">${pings}</span> 条（示意）`;
    requestAnimationFrame(tick);
  })();
  $('#hint').textContent = '选一张牌开始';
}

/* ------------------------------------------------------------------ 选牌 */
async function pick(i) {
  if (S.phase !== 'intro') return;
  S.phase = 'loading'; S.cardIdx = i;
  const el = $('#fan').children[i];
  el.style.transform += ' translateY(-3vw) scale(1.08)';
  [...$('#fan').children].forEach((c, k) => { if (k !== i) c.style.opacity = '.15'; });
  try { S.card = await j(`/decks/${S.deckId}/${S.deck.cards[i].file}`); } catch (e) { S.errors.push(String(e)); return; }
  await sleep(AUTO ? 600 : 700);
  $('#intro').style.transition = 'opacity .6s'; $('#intro').style.opacity = '0';
  setTimeout(() => $('#intro').classList.add('hidden'), 620);
  $('#hidFace').textContent = '';
  setupBoard(); setupNights();
  S.T = 0; S.target = S.card.blank ? S.card.days : S.card.decision_day; S.phase = 'play1';
  $('#hint').textContent = S.card.blank ? '快进中……这张牌里有没有埋原因？' : '快进中……侦探每晚 23:30 看一遍记录';
  setPlaying(true);
}

/* ------------------------------------------------------------------ 线索板 */
const B = {};
function lines() { return S.deck.factory.lines; }
function setupBoard() {
  const svg = $('#boardSvg');
  const W = svg.clientWidth, H = svg.clientHeight;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.innerHTML = '';
  B.W = W; B.H = H; B.left = Math.max(PITCH ? 150 : 118, W * 0.085); B.right = W - 16; B.top = 8; B.bottom = H - 26;
  const rows = []; lines().forEach(l => l.equipment.forEach(e => rows.push({eq: e, line: l.code, lname: l.name})));
  B.rows = rows; B.rowH = (B.bottom - B.top) / rows.length;
  B.rowIdx = Object.fromEntries(rows.map((r, i) => [r.eq, i]));
  B.x = d => B.left + (B.right - B.left) * (d / S.card.days);
  B.y = eq => B.top + B.rowH * (B.rowIdx[eq] + 0.5);
  const g = el('g', {}, svg);
  // 产线分隔与标签
  let cur = null;
  rows.forEach((r, i) => {
    const y0 = B.top + B.rowH * i;
    if (r.line !== cur) {
      cur = r.line;
      el('line', {x1: 0, x2: B.right, y1: y0, y2: y0, stroke: '#24314f'}, g);
      const n = lines().find(l => l.code === r.line).equipment.length;
      el('text', {x: 10, y: y0 + B.rowH * n / 2 + 4, fill: '#8a97b2', 'font-size': BFS.ln, 'font-weight': 700}, g).textContent = r.lname;
    }
    if (i % 2 === 0) el('rect', {x: B.left, y: y0, width: B.right - B.left, height: B.rowH, fill: 'rgba(255,255,255,.018)'}, g);
    el('text', {x: B.left - 8, y: y0 + B.rowH / 2 + 4, fill: PITCH ? '#7d89a6' : '#5b6782', 'font-size': BFS.eq, 'text-anchor': 'end'}, g).textContent = r.eq;
  });
  // 周刻度
  for (let d = 0; d <= S.card.days; d += 7) {
    el('line', {x1: B.x(d), x2: B.x(d), y1: B.top, y2: B.bottom, stroke: '#1b2742', 'stroke-dasharray': '2 4'}, g);
    el('text', {x: B.x(d), y: H - 8, fill: PITCH ? '#7d89a6' : '#5b6782', 'font-size': BFS.tick, 'text-anchor': 'middle'}, g).textContent = `第 ${d} 天`;
  }
  B.decision = el('line', {x1: 0, x2: 0, y1: B.top, y2: B.bottom, stroke: '#3ddc84', 'stroke-width': 1.5, 'stroke-dasharray': '6 4', opacity: 0}, g);
  B.decisionTx = el('text', {x: 0, y: B.top + 12, fill: '#3ddc84', 'font-size': BFS.dec, opacity: 0}, g);
  B.evG = el('g', {}, svg); B.tkG = el('g', {}, svg);
  B.now = el('line', {x1: B.left, x2: B.left, y1: B.top, y2: B.bottom, stroke: '#f5a524', 'stroke-width': 1.2, opacity: .7}, svg);
  B.dots = {};
  S.shown = new Set();
}
function el(tag, attrs, parent) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
function jitter(id) { let h = 0; for (const c of id) h = (h * 31 + c.charCodeAt(0)) >>> 0; return ((h % 1000) / 1000 - 0.5) * 0.55; }
function eventRow(ev) {
  const eqs = S.deck.factory.equipment;
  if (ev.asset && eqs[ev.asset]) return ev.asset;
  const ln = lines().find(l => l.code === ev.asset);
  if (ln) return ln.equipment[0];
  if (ev.asset === 'PD-01') return lines().find(l => l.code === 'UT')?.equipment.slice(-1)[0];
  return null;
}
function ticketsNow() {
  const tk = S.card.timeline.tickets;
  if (S.phase !== 'play2' && S.phase !== 'summary') return tk;
  const D = S.card.decision_day;
  return tk.filter(t => t.d < D).concat(S.fix.tickets_after);
}
function eventsNow() {
  // 选整改之后：决定日之后的事件记录取整改分支自己的（旧卡组没有 events_after 时沿用主线）
  const ev = S.card.timeline.events;
  if (!S.fix || !S.fix.events_after || (S.phase !== 'play2' && S.phase !== 'summary' && S.phase !== 'await_summary')) return ev;
  const D = S.card.decision_day;
  return ev.filter(v => v.d < D).concat(S.fix.events_after.map(v => Object.assign({}, v, {_b: 1})));
}
function drawUpTo(T) {
  for (const ev of eventsNow()) {
    const ek = (ev._b ? 'b:' : '') + ev.id;
    if (ev.d > T || S.shown.has(ek)) continue;
    const row = eventRow(ev); if (!row) continue;
    S.shown.add(ek);
    const x = B.x(ev.d), y = B.y(row) - B.rowH * 0.36;
    const col = {utility_alarm: '#ff5d5d', changeover: '#c39bff', pm_service: '#3ddc84', param_change: '#ffd08a', material_change: '#d9a46b'}[ev.kind] || '#ff5d5d';
    el('rect', {x: x - 2, y: y - 3, width: 4, height: 6, fill: col, opacity: .85}, B.evG);
  }
  const branch = S.phase !== 'play1' && S.phase !== 'loading' && S.fix;
  const list = branch ? S.fix.tickets_after : S.card.timeline.tickets;
  for (const t of list) {
    const key = (branch ? 'b:' : '') + t.id;
    if (t.d > T || S.shown.has(key)) continue;
    if (!t.eq || !(t.eq in B.rowIdx)) continue;
    S.shown.add(key);
    const x = B.x(t.d), y = B.y(t.eq) + jitter(t.id) * B.rowH;
    const spoken = (t.clues || []).some(c => c.kind && c.kind !== 'symptom');
    const c = el('circle', {cx: x, cy: y, r: 0, fill: t.safety ? '#ff5d5d' : '#5fd4f2', 'fill-opacity': .78,
      stroke: spoken ? '#ffffff' : 'none', 'stroke-width': spoken ? 1.6 : 0}, B.tkG);
    if (t.safety) c.dataset.safety = '1';
    c.style.cursor = 'pointer';
    c.addEventListener('click', () => showTicket(t));
    c.animate([{r: 0}, {r: 7}, {r: 4.2}], {duration: 520});
    c.setAttribute('r', 4.2);
    B.dots[t.id] = c;
  }
  B.now.setAttribute('x1', B.x(T)); B.now.setAttribute('x2', B.x(T));
}
function resetBoardFrom(D) {
  // 选整改后：决定日之后的点改由分支提供
  [...B.tkG.querySelectorAll('circle')].forEach(c => { if (Number(c.getAttribute('cx')) >= B.x(D) - 0.01) c.remove(); });
  B.decision.setAttribute('x1', B.x(D)); B.decision.setAttribute('x2', B.x(D)); B.decision.setAttribute('opacity', 1);
  B.decisionTx.setAttribute('x', B.x(D) + 6); B.decisionTx.setAttribute('opacity', 1); B.decisionTx.textContent = '整改生效';
  const sc = new Set(S.card.effect_scope.equipment);
  B.rows.forEach((r, i) => { if (sc.has(r.eq)) el('rect', {x: B.x(D), y: B.top + B.rowH * i, width: B.right - B.x(D), height: B.rowH, fill: 'rgba(61,220,132,.06)'}, B.evG); });
}

/* ------------------------------------------------------------------ 每晚条带 */
function setupNights() {
  const svg = $('#nightSvg'); svg.innerHTML = '';
  const W = svg.clientWidth || 600, H = svg.clientHeight || 60;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  S.nW = W; S.nH = H;
}
function drawNight(n) {
  const svg = $('#nightSvg'), W = S.nW, H = S.nH, days = S.card.days;
  const w = (W - 8) / days, x = 4 + n * w;
  const rec = (S.card.nights.detective || []).find(r => r.n === n);
  if (!rec) return;
  const anyRec = rec.hyps.some(h => h.rec), any = rec.hyps.length > 0;
  el('rect', {x: x + 1, y: H * 0.18, width: Math.max(2, w - 2), height: H * 0.42, rx: 2,
    fill: anyRec ? '#f5a524' : 'none', stroke: any ? '#f5a524' : '#24314f', 'stroke-width': 1, opacity: anyRec ? 1 : .7}, svg);
  for (const c of S.card.checks) {
    if (c.result_day === n + 1 || (c.result_day == null && c.night === n)) {
      const col = c.verdict === 'confirmed' ? '#3ddc84' : c.verdict === 'refuted' ? '#ff5d5d' : '#8a97b2';
      el('text', {x: x + w / 2, y: H * 0.95, fill: col, 'font-size': Math.min(14, w * 0.9), 'text-anchor': 'middle'}, svg).textContent =
        c.verdict === 'confirmed' ? '✓' : c.verdict === 'refuted' ? '✗' : '?';
    }
  }
  if (n % 7 === 0) el('text', {x, y: H * 0.12, fill: '#5b6782', 'font-size': 10}, svg).textContent = `${n}`;
}

/* ------------------------------------------------------------------ 侦探卡与基线 */
function keyName(type, key) {
  const f = S.deck.factory;
  if (type === 'shift') return (f.shifts[key] || key) + `（${key} 班）`;
  if (f.equipment[key]) return `${key}（${f.equipment[key].name}）`;
  if (f.assets && f.assets[key]) return `${key}（${f.assets[key]}）`;
  return key;
}
function statLine(h) {
  const s = Object.values(h.stats || {})[0];
  if (!s) return h.ev && h.ev.length ? `引用 ${h.ev.length} 条记录` : '';
  const rr = s.rate_ratio ? `，是对照的 <b>${s.rate_ratio} 倍</b>` : '';
  return `按运行小时归一：观察 <b>${s.observed}</b> 次，应约 ${s.expected} 次${rr}；校正后 p = <b>${s.p_adj}</b>（当晚共做了多次检验，已校正）`;
}
function checkFor(h) { return S.card.checks.find(c => c.hyp_id === h.id); }
function renderDet(n) {
  const rec = (S.card.nights.detective || []).find(r => r.n === n);
  if (!rec) return;
  S.nightShown = n;
  const list = $('#detList');
  $('#detSub').textContent = `第 ${n} 晚 23:30 · ${rec.hyps.length ? `提了 ${rec.hyps.length} 条` : '没有值得提的，不乱报'}`;
  if (!rec.hyps.length) { list.innerHTML = `<div class="empty">第 ${n} 晚：没有值得提的（不凑数）</div>`; drawWires(null); S.wiredKey = null; return; }
  // 路演模式：只展开建议核查的假设，观察项折成一行；统计明细收进可展开区
  const shown = PITCH && rec.hyps.some(h => h.rec) ? rec.hyps.filter(h => h.rec) : rec.hyps;
  const folded = rec.hyps.length - shown.length;
  list.innerHTML = shown.map(h => {
    const ck = checkFor(h);
    const ckTxt = ck && ck.result_day != null && S.T >= ck.result_day + 0.43
      ? `<div class="chk">派给 ${esc(ck.assignee)} 核查 → 第 ${ck.result_day} 天回报：<b style="color:${ck.verdict === 'confirmed' ? '#3ddc84' : ck.verdict === 'refuted' ? '#ff5d5d' : '#8a97b2'}">${{confirmed: '证实', refuted: '证伪', inconclusive: '待定'}[ck.verdict] || ck.verdict}</b>「${esc(ck.result_text)}」</div>`
      : ck ? `<div class="chk">已派 ${esc(ck.assignee)} 核查：${esc(ck.what)}</div>` : (h.rec ? `<div class="chk">建议核查：${esc(h.action || '')}</div>` : '');
    return `<div class="hyp ${h.rec ? 'rec' : 'watch'}" data-h="${h.id}">
      <div class="row1"><span class="chip ${h.rec ? 'ai' : ''}">${h.rec ? '建议派核查' : '观察'}</span><span class="chip">${TYPE_ZH[h.type] || h.type} · ${esc(keyName(h.type, h.key))}</span>
        <span class="chip">置信 ${{high: '高', medium: '中', low: '低'}[h.conf]}</span>${h.reopened ? '<span class="chip bad">曾被证伪，证据增强</span>' : ''}</div>
      <div class="stmt">${esc(h.statement)}</div>
      ${PITCH ? `<details class="stat"><summary>统计明细</summary>${statLine(h)}</details>` : `<div class="stat">${statLine(h)}</div>`}
      <div class="evs">${h.ev.slice(0, PITCH ? 5 : 8).map(id => `<span class="chip ev" data-ev="${id}">${id}</span>`).join('')}${(h.st || []).map(s => `<span class="chip ev" data-st="${s}" data-h="${h.id}">${s}</span>`).join('')}</div>
      ${ckTxt}</div>`;
  }).join('') + (folded ? `<div class="folded">另有 ${folded} 条只作观察（未建议核查）</div>` : '');
  list.querySelectorAll('[data-ev]').forEach(c => c.onclick = () => {
    const id = c.dataset.ev; const t = ticketsNow().find(x => x.id === id); if (t) showTicket(t); else { const v = S.card.timeline.events.find(x => x.id === id); if (v) showEvent(v); }
  });
  list.querySelectorAll('[data-st]').forEach(c => c.onclick = () => {
    const h = rec.hyps.find(x => x.id === c.dataset.h); showStat(h.stats[c.dataset.st]);
  });
  const top = rec.hyps.find(h => h.rec) || null;
  // 证据连线是招牌画面：新的建议核查第一次出现时慢放连线、证据单脉冲高亮，并让快进暂时放慢；同一条假设次晚只静态重画
  const key = top ? top.type + '|' + top.key : null;
  const fresh = !!top && key !== S.wiredKey;
  S.wiredKey = key;
  highlightEvidence(top, fresh);
  drawWires(top, fresh);
  if (fresh) S.slowUntil = performance.now() + 2600;
}
function highlightEvidence(h, pulse) {
  B.tkG.querySelectorAll('.ring').forEach(r => r.remove());
  Object.values(B.dots).forEach(c => { c.setAttribute('fill', c.dataset.safety ? '#ff5d5d' : '#5fd4f2'); c.setAttribute('r', 4.2); c.setAttribute('fill-opacity', .78); });
  if (!h) return;
  h.ev.forEach((id, i) => {
    const c = B.dots[id]; if (!c) return;
    c.setAttribute('fill', '#f5a524'); c.setAttribute('r', PITCH ? 7 : 6); c.setAttribute('fill-opacity', 1);
    c.parentNode.appendChild(c);                       // 被引用的单画在最上层
    if (!pulse) return;
    const ring = el('circle', {class: 'ring', cx: c.getAttribute('cx'), cy: c.getAttribute('cy'), r: 6, fill: 'none', stroke: '#ffcf70', 'stroke-width': 2.2}, B.tkG);
    const a = ring.animate([{r: 6, opacity: 1}, {r: 24, opacity: 0}], {duration: 1100, delay: 250 + i * 110, iterations: 2, easing: 'ease-out', fill: 'both'});
    a.onfinish = () => ring.remove();
  });
}
function drawWires(h, slow) {
  const svg = $('#wires'); svg.innerHTML = '';
  if (!h || S.phase === 'summary') return;
  const card = document.querySelector(`.hyp[data-h="${h.id}"]`); if (!card) return;
  const cb = card.getBoundingClientRect();
  const tx = cb.left - 4, ty = cb.top + 22;
  const dur = slow ? 1500 : 0, stag = slow ? 140 : 0;
  h.ev.filter(id => B.dots[id]).slice(0, 10).forEach((id, i) => {
    const r = B.dots[id].getBoundingClientRect();
    const sx = r.left + r.width / 2, sy = r.top + r.height / 2;
    const mx = sx + (tx - sx) * 0.55;
    const p = el('path', {d: `M${sx},${sy} C${mx},${sy} ${mx},${ty} ${tx},${ty}`, fill: 'none', stroke: '#f5a524', 'stroke-width': PITCH ? 2 : 1.4, opacity: .8}, svg);
    if (!dur) return;
    const L = p.getTotalLength(); p.style.strokeDasharray = L; p.style.strokeDashoffset = L;
    p.animate([{strokeDashoffset: L}, {strokeDashoffset: 0}], {duration: dur, delay: i * stag, fill: 'forwards', easing: 'ease-in-out'});
  });
  el('circle', {cx: tx, cy: ty, r: PITCH ? 6 : 4, fill: '#f5a524'}, svg);
}
function renderBase(n) {
  const recCount = s => { const ks = new Set(); for (const r of (S.card.nights[s] || [])) { if (r.n > n) break; for (const h of r.hyps) if (h.rec) ks.add(h.type + '|' + h.key); } return ks.size; };
  for (const s of ['b1', 'b2', 'b3']) {
    const rec = (S.card.nights[s] || []).find(r => r.n === n);
    const top = rec && rec.hyps[0];
    const tx = $(`#${s}tx`);
    tx.className = 'tx' + (top && top.rec ? ' rec' : '');
    tx.textContent = !ran(s) ? skipNote(s)
      : top ? `${top.rec ? '【建议核查】' : '【观察】'}${TYPE_ZH[top.type] || top.type} ${keyName(top.type, top.key)}：${top.statement}` : '今晚没有提出';
    const R = S.reveal && S.reveal[s];
    $(`#${s}f`).innerHTML = !ran(s) ? '未运行'
      : R ? (S.card.blank ? `误报 <b>${R.fa}</b>` : R.first ? `第 <b>${R.first.n}</b> 天 ✓` : '<b>没找到 ✗</b>')
      : `累计建议 <b>${recCount(s)}</b> 条`;
  }
}

/* ------------------------------------------------------------------ 弹层 */
function modal(html) { $('#mbox').innerHTML = `<button class="x" onclick="document.querySelector('#modal').classList.add('hidden')">×</button>` + html; $('#modal').classList.remove('hidden'); }
$('#modal').addEventListener('click', e => { if (e.target.id === 'modal') $('#modal').classList.add('hidden'); });
function showTicket(t) {
  const clues = (t.clues || []).map(c => `<span class="chip">${esc(c.kind)}：${esc(c.value)}</span>`).join(' ') || '无';
  modal(`<h3>异常单 ${t.id}</h3><div class="quote">「${esc(t.text)}」</div>
    <table><tr><td>上报时间</td><td>第 ${Math.floor(t.d)} 天 ${esc(t.t.slice(11, 16))}（${esc(t.rep || '未填上报人')}）</td></tr>
    <tr><td>系统抽取</td><td>设备 <b>${esc(t.eq || '待补充')}</b> · 部件 ${esc(t.comp || '-')} · 大类 ${esc(t.cat || '-')} · 紧急度 ${esc(t.urg)}</td></tr>
    ${t.fq ? `<tr><td>追问</td><td>${esc(t.fq)} → ${esc(t.fa)}</td></tr>` : ''}
    <tr><td>口语线索</td><td>${clues}</td></tr>
    <tr><td>停机</td><td>${t.dt_min != null ? t.dt_min + ' 分钟' : '-'}</td></tr>
    ${t.safety ? `<tr><td>安全兜底</td><td style="color:#ff9a9a">命中：${esc((t.safety_terms || []).join('、'))}</td></tr>` : ''}</table>
    <p style="color:#5b6782;margin-top:1em">合成场景：上报原文由模拟器生成</p>`);
}
function showEvent(v) { modal(`<h3>事件记录 ${v.id}</h3><table><tr><td>类型</td><td>${esc(v.label)}（${esc(v.kind)}）</td></tr><tr><td>设备 / 设施</td><td>${esc(v.asset)}</td></tr><tr><td>时间</td><td>第 ${Math.floor(v.d)} 天 ${esc(v.t.slice(11, 16))}</td></tr></table>`); }
function showStat(s) {
  if (!s) return;
  modal(`<h3>统计 ${s.sid} · 代码算的事实</h3><p>${esc(s.desc)}</p><table>
    <tr><td>维度</td><td>${esc(s.dim)}</td></tr><tr><td>观察 / 期望</td><td><b>${s.observed}</b> / ${s.expected}（按运行小时归一）</td></tr>
    <tr><td>率比</td><td>${s.rate_ratio ?? '—'}</td></tr><tr><td>暴露量</td><td>相关时段 ${s.in_exposure_h} 小时 / 全部 ${s.total_exposure_h} 小时</td></tr>
    <tr><td>p / 校正后 p</td><td>${s.p} / <b>${s.p_adj}</b></td></tr><tr><td>范围</td><td>${esc((s.scope || []).join('、'))}</td></tr>
    <tr><td>涉及单</td><td>${esc((s.tickets || []).join('、'))}</td></tr></table>`);
}

/* ------------------------------------------------------------------ 定格 */
async function freeze(kind, html, cls) {
  S.frozen = true; S.freezeKind = kind;
  const logRec = {kind, at: Math.round(performance.now()), T: Math.round(S.T * 100) / 100}; S.freezeLog.push(logRec);
  const fz = $('#fz'); fz.className = cls || ''; fz.innerHTML = html + `<div class="tap">${AUTO ? '' : '点击或按空格继续'}</div>`;
  $('#freeze').className = 'on k-' + kind;
  const t0 = performance.now(), minMs = FREEZE_MIN_MS[kind] || 0;
  await new Promise(res => {
    let t = null;
    const go = () => {
      if (performance.now() - t0 < minMs) return;      // 翻牌定格至少 3 秒
      if (t) clearTimeout(t); $('#freeze').onclick = null; document.removeEventListener('keydown', key); res();
    };
    const key = e => { if (e.code === 'Space' || e.code === 'Enter' || e.code === 'ArrowRight') { e.preventDefault(); go(); } };
    if (AUTO) t = setTimeout(go, FREEZE_MS[kind] || 4000);
    else { $('#freeze').onclick = go; document.addEventListener('keydown', key); }
  });
  logRec.ms = Math.round(performance.now() - t0);
  $('#freeze').className = ''; S.frozen = false; S.freezeKind = null;
  await sleep(350);
}
function evCards(h) {
  return h.ev.filter(id => id.startsWith('T')).slice(0, 3).map(id => {
    const t = ticketsNow().find(x => x.id === id);
    return t ? `<div class="ev"><b>${id} · 第 ${Math.floor(t.d)} 天 ${t.t.slice(11, 16)} · ${esc(t.eq || '')}</b>「${esc(t.text)}」</div>` : '';
  }).join('');
}
async function checkMoments(n) {
  // 侦探第一次建议派核查（不论对错，产品可见）→ 该假设的核查回报；若不是证实，再定格第一次证实
  const det = S.card.nights.detective || [];
  const rec = det.find(r => r.n === n);
  if (rec && !S.firedMoments.has('push')) {
    const h = rec.hyps.find(x => x.rec);
    if (h) {
      S.firedMoments.add('push'); S.pushHyp = h;
      await sleep(2600);                       // 时间停住，先看证据连线慢慢连到假设卡上，再定格
      const s = Object.values(h.stats || {})[0];
      await freeze('push', `<div class="when">第 ${n} 天 23:30 · ${who()}主动推送</div>
        <div class="what">怀疑：${TYPE_ZH[h.type] || h.type} · ${esc(keyName(h.type, h.key))}</div>
        <div class="sub">${esc(h.statement)}${s ? `<br>按运行小时归一：观察 ${s.observed} 次 / 应约 ${s.expected} 次 · 校正后 p = ${s.p_adj}` : ''}<br>建议：${esc(h.action || '')}</div>
        <div class="evrow">${evCards(h)}</div>`);
    }
  }
}
async function checkResults(day) {
  for (const c of S.card.checks) {
    if (c.result_day == null || c.result_day !== day) continue;
    const key = 'chk' + c.task_id;
    if (S.firedMoments.has(key)) continue;
    const isFirst = S.pushHyp && c.hyp_id === S.pushHyp.id;
    const firstConfirm = c.verdict === 'confirmed' && !S.firedMoments.has('confirmed');
    if (!isFirst && !firstConfirm) continue;
    S.firedMoments.add(key); if (c.verdict === 'confirmed') S.firedMoments.add('confirmed');
    const v = {confirmed: '证实', refuted: '证伪', inconclusive: '待定'}[c.verdict] || c.verdict;
    await freeze('check', `<div class="when">第 ${day} 天 10:00 · 核查回报：${v}</div>
      <div class="what">「${esc(c.result_text)}」</div>
      <div class="sub">核查的假设：${TYPE_ZH[c.type] || c.type} · ${esc(keyName(c.type, c.key))}（第 ${c.night} 晚提出）<br>${esc(c.assignee)} 去现场：${esc(c.what)}<br><span class="syn">现场回报由模拟器按埋的原因生成（合成）；产品里由设备员录入结果</span></div>`,
      c.verdict === 'confirmed' ? 'okc' : 'neu');
  }
}

/* ------------------------------------------------------------------ 时钟 */
function setPlaying(on) { S.playing = on; $('#btnPlay').textContent = on ? '⏸ 暂停' : '▶ 继续'; if (on) loop(); }
let lastTs = 0, looping = false;
function loop() {
  if (looping) return; looping = true; lastTs = performance.now();
  const step = async now => {
    if (!S.playing) { looping = false; return; }
    const dt = Math.min(0.25, Math.max(0, (now - lastTs) / 1000)); lastTs = now;
    const prev = S.T;
    const sp = S.speed * (now < S.slowUntil ? 0.3 : 1);   // 新证据连线出现后快进暂时放慢
    S.T = Math.min(S.target, S.T + dt * sp / SEC_PER_DAY);
    drawUpTo(S.T); updateClock();
    for (let n = Math.floor(prev); n <= Math.floor(S.T); n++) {
      if (S.phase === 'play1') {
        // 次日 10:00 核查回报（先于当晚 23:30）
        if (n + 0.43 <= S.T && !S.firedMoments.has('day' + n)) {
          S.firedMoments.add('day' + n);
          if (S.card.checks.some(c => c.result_day === n)) {
            if (S.nightShown >= 0) renderDet(S.nightShown);
            await checkResults(n);
          }
        }
        if (n + 0.979 <= S.T && n > S.lastNight) {
          S.lastNight = n; drawNight(n); renderDet(n); renderBase(n);
          await checkMoments(n);
        }
      } else if (S.phase === 'play2') {
        await effectTick();
      }
    }
    lastTs = performance.now();
    if (S.T >= S.target) { looping = false; S.playing = false; $('#btnPlay').textContent = '▶ 继续'; return onTarget(); }
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
function updateClock() {
  const d = Math.floor(S.T);
  $('#dayNum').innerHTML = `第 <b>${d}</b> 天`;
  const dt0 = new Date(S.card.start_date + 'T00:00:00+08:00'); dt0.setDate(dt0.getDate() + d);
  const wk = '日一二三四五六'[dt0.getDay()];
  $('#dateTxt').textContent = `${dt0.getFullYear()}-${String(dt0.getMonth() + 1).padStart(2, '0')}-${String(dt0.getDate()).padStart(2, '0')} 周${wk} · 合成场景`;
  $('#railFill').style.width = `${100 * S.T / S.card.days}%`;
}
async function onTarget() {
  if (S.phase === 'play1') {
    if (S.card.blank) {
      const cnt = s => { const ks = new Set(); for (const r of (S.card.nights[s] || [])) for (const h of r.hyps) if (h.rec) ks.add(h.type + '|' + h.key); return ks.size; };
      S.blankCounts = {detective: cnt('detective'), b1: cnt('b1'), b2: cnt('b2'), b3: cnt('b3')};
    }
    $('#hint').textContent = S.card.blank ? '快进到头了。翻牌看看：到底埋没埋原因？' : `第 ${S.card.decision_day} 天：翻牌核对，看 ${who()}说得对不对`;
    $('#btnNext').disabled = false; $('#btnNext').textContent = '翻牌核对';
    S.phase = 'await_flip';
    if (AUTO) { await sleep(900); next(); }
  } else if (S.phase === 'play2') {
    await effectTick(true);
    S.phase = 'await_summary';
    $('#hint').textContent = '快进结束。看月度小结。';
    $('#btnNext').disabled = false; $('#btnNext').textContent = '月度小结';
    if (AUTO) { await sleep(1200); next(); }
  }
}

/* ------------------------------------------------------------------ 翻牌 */
function skipNote(s) { return (S.card.skipped_systems || {})[s] || (s === 'b2' ? '需平台模型，未运行' : '未运行'); }
function ran(s) { return !(S.card.skipped_systems || {})[s] && Array.isArray(S.card.nights[s]) && S.card.nights[s].length > 0; }
function revealStats() {
  // 同一份记录、同一个窗口（整改前；空白局为全程）：每个系统第一次「建议核查」且命中的天数，以及没命中的建议（去重）条数
  const c = S.card, D = c.blank ? c.days : c.decision_day, out = {};
  for (const [s] of SYS) {
    let first = null, firstPush = null; const fa = new Set();
    for (const r of (c.nights[s] || [])) {
      if (r.n >= D) break;
      for (const h of r.hyps) {
        if (!h.rec) continue;
        if (!firstPush) firstPush = {n: r.n, h};
        if (h.hit && h.hit !== 'pending') { if (!first) first = {n: r.n, h}; }
        else if (h.hit == null) fa.add(h.type + '|' + h.key);
      }
    }
    out[s] = {ran: ran(s), first, firstPush, fa: fa.size};
  }
  out.D = D;
  return out;
}
function hitMark(h) { return h.hit && h.hit !== 'pending' ? '<b class="ok">✓</b>' : h.hit === 'pending' ? '<b class="mu">?</b>' : '<b class="bad">✗</b>'; }
function revealHtml(R) {
  const c = S.card, D = R.D;
  const rows = SYS.map(([s, nm, sub]) => {
    const r = R[s];
    if (!r.ran) return `<div class="rvRow ${s}"><div class="nm">${nm}<small>${sub}</small></div><div class="mk mu">—</div>
      <div class="day mu">${esc(skipNote(s))}</div><div class="fa"></div></div>`;
    if (c.blank) return `<div class="rvRow ${s}"><div class="nm">${nm}<small>${sub}</small></div>
      <div class="mk ${r.fa ? 'bad' : 'ok'}">${r.fa}</div><div class="day">条误报</div><div class="fa">${r.fa ? `白跑 <b>${r.fa}</b> 趟` : '没有乱报'}</div></div>`;
    const late = s === 'detective' && r.firstPush && r.first && r.firstPush.h.id !== r.first.h.id
      ? `<small>第 ${r.firstPush.n} 天首推未中</small>` : '';
    return `<div class="rvRow ${s}"><div class="nm">${nm}<small>${sub}</small></div>
      <div class="mk ${r.first ? 'ok' : 'bad'}">${r.first ? '✓' : '✗'}</div>
      <div class="day">${r.first ? `第 <b>${r.first.n}</b> 天` : '没找到'}${late}</div>
      <div class="fa">误报 <b>${r.fa}</b> 条</div></div>`;
  }).join('');
  if (c.blank) {
    return `<div class="when">翻牌 · ${c.days} 天 · 空白局</div><div class="what">这张牌里没有埋原因</div>
      <div class="sub">设备照常出毛病，但没有共同原因。每条误报都要设备员白跑一趟现场：</div>
      <div class="rvGrid">${rows}</div><div class="rvFoot">合成场景 · 误报 = 建议核查的原因（去重）</div>`;
  }
  const rcs = c.reveal.root_causes, fp = R.detective.firstPush;
  const push = fp ? `${who()}第 ${fp.n} 天首次推送：「${esc(fp.h.statement)}」 ${hitMark(fp.h)}` : `${who()}在整改前没有推送建议核查`;
  const name = rc => `${esc(TYPE_ZH[rc.type] || rc.type)} · ${esc(keyName(rc.type, rc.key))}`;
  return `<div class="when">翻牌 · 评委藏的原因${rcs.length > 1 ? `（埋了 ${rcs.length} 个，说中任一个算找到）` : ''}</div>
    <div class="what">${rcs.map(name).join(' ＋ ')}</div>
    <div class="sub">${rcs.map(rc => esc(rc.summary)).join('；')}</div>
    <div class="rvGrid">${rows}</div>
    <div class="rvFoot">${push}<br>同一份记录，都只看到第 ${D} 天（整改前）· 合成场景 · 误报 = 没命中的建议核查（去重）</div>`;
}
async function flip() {
  S.revealed = true;
  const rv = S.card.reveal, R = revealStats();
  S.reveal = R;
  $('#hidCard').classList.add('flipped');
  $('#hidFace').textContent = S.card.blank ? '空白局' : (TYPE_ZH[rv.root_causes[0].type] || '');
  if (S.card.blank) {
    $('#hidH1').textContent = '这张牌里没有埋原因（空白对照）';
    $('#hidH2').textContent = `${S.card.days} 天里设备照常出毛病，但没有共同原因。`;
    $('#hidV').innerHTML = SYS.map(([s, nm]) => R[s].ran ? `${nm} 误报 ${R[s].fa}` : `${nm} 未运行`).join(' · ');
  } else {
    const d = R.detective;
    $('#hidH1').textContent = '埋的是：' + rv.root_causes.map(rc => `${TYPE_ZH[rc.type]} · ${keyName(rc.type, rc.key)}`).join(' ＋ ');
    $('#hidH2').textContent = rv.root_causes.map(rc => rc.summary).join('；');
    $('#hidV').innerHTML = d.first ? `<span style="color:#3ddc84">侦探第 ${d.first.n} 天说中</span>（误报 ${d.fa} 条${S.card.moments.confirm ? `，第 ${S.card.moments.confirm.result_day} 天证实` : ''}）`
      : '<span style="color:#ff9a9a">侦探整改前没在建议核查里说中</span>';
  }
  renderBase(S.lastNight);
  drawWires(null);
  await sleep(AUTO ? 1300 : 900);           // 先看牌翻过来
  await freeze('reveal', revealHtml(R), 'rv');
  if (S.card.blank) {
    S.phase = 'await_summary'; $('#btnNext').textContent = '月度小结'; $('#hint').textContent = '看月度小结';
    if (AUTO) { await sleep(600); next(); }
    return;
  }
  S.phase = 'await_fix'; $('#btnNext').textContent = '选整改'; $('#hint').textContent = '翻牌了。现在由你选整改。';
  if (AUTO) { await sleep(1200); next(); }
}

/* ------------------------------------------------------------------ 选整改 */
/* 两个选项怎么取（D-025）。效果对比在本卡 effect_scope 的设备范围里做，所以「对的」选项要针对同一个根因：
   在正确整改里，取所针对根因（targets → reveal.root_causes[].scope.equipment）与 effect_scope.equipment 有交集的第一条；
   都没有交集才退回第一条正确整改。「错的」选项仍是第一条错误整改。只读卡组数据，不改任何数。
   纯函数，tests/test_tm_fixpick.py 用 node 把 fixpick 两个标记之间的这一段抽出来，直接拿正式卡组测。 */
/* fixpick:begin */
function pickFixes(card) {
  const fixes = card.fixes || [];
  const rcs = (card.reveal && card.reveal.root_causes) || [];
  const scope = new Set((card.effect_scope && card.effect_scope.equipment) || []);
  const rcEquip = id => { const rc = rcs.find(r => r.rc_id === id); return (rc && rc.scope && rc.scope.equipment) || []; };
  const right = fixes.filter(f => f.correct);
  const inScope = right.find(f => (f.targets || []).some(t => rcEquip(t).some(e => scope.has(e))));
  return {correct: inScope || right[0] || null, wrong: fixes.find(f => !f.correct) || null};
}
/* fixpick:end */
function showFixes() {
  const pk = pickFixes(S.card);
  const fx = [pk.correct, pk.wrong].filter(Boolean);
  const seed = S.card.card_id.charCodeAt(1) % 2;
  const order = seed ? fx.reverse() : fx;
  $('#fixRow').innerHTML = order.map((f, i) => `<button class="fixc" data-f="${f.fix_id}"><small>整改 ${'甲乙'[i]}</small>${esc(f.label)}</button>`).join('');
  $('#stage2').classList.remove('hidden');
  $('#fixRow').querySelectorAll('button').forEach(b => b.onclick = () => chooseFix(b.dataset.f));
  if (AUTO) {
    const want = (Q.get('fix') || 'correct') === 'correct';
    const f = (want ? pk.correct : pk.wrong) || S.card.fixes[0];   // 与页面上的两个选项同一规则
    setTimeout(() => chooseFix(f.fix_id), 2200);
  }
}
async function chooseFix(id) {
  if (S.phase !== 'choosing') return;
  const fix = S.card.fixes.find(f => f.fix_id === id);
  $('#stage2').classList.add('hidden');
  // 效果区放大后线索板变矮：按新尺寸重画决定日之前的历史，再接整改分支
  document.body.classList.add('p2');
  S.fix = null; setupBoard(); drawUpTo(S.card.decision_day - 1e-6);
  const pushed = S.pushHyp || null;
  if (pushed) highlightEvidence(pushed);
  S.fix = fix;
  S.phase = 'play2';
  resetBoardFrom(S.card.decision_day);
  drawWires(null);
  $('#detSub').textContent = `已选整改：${S.fix.label}`;
  $('#btnNext').textContent = '月度小结'; $('#btnNext').disabled = true;
  $('#effTitle').textContent = `整改效果 · 第 ${S.card.decision_day} 天生效 · 与生效前同口径、按运行小时归一`;
  $('#effBody').className = ''; $('#effBody').innerHTML = '<svg id="effChart"></svg><div id="wkList"></div>';
  S.wkShown = new Set(); S.effFrozen = false;
  S.T = S.card.decision_day; S.target = S.card.days;
  $('#hint').textContent = '快进 ≥ 3 周：数据不够时只写「数据不足，暂不下结论」';
  drawEffChart();
  setPlaying(true);
}
function drawEffChart() {
  const svg = $('#effChart'); if (!svg) return;
  const W = svg.clientWidth || 500, H = svg.clientHeight || 60; svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.innerHTML = '';
  const D = S.card.decision_day, days = S.card.days;
  const pre = S.card.daily_scope_nofix.filter(x => x.d < D), post = S.fix.daily_scope.filter(x => x.d >= D && x.d <= S.T);
  const all = pre.concat(post); const mx = Math.max(1, ...S.card.daily_scope_nofix.map(x => x.n), ...S.fix.daily_scope.map(x => x.n));
  const w = W / days;
  all.forEach(x => el('rect', {x: x.d * w + 1, y: H - (H - 12) * x.n / mx - 2, width: Math.max(1, w - 2), height: (H - 12) * x.n / mx, fill: x.d < D ? '#5fd4f2' : '#3ddc84', opacity: .8}, svg));
  el('line', {x1: D * w, x2: D * w, y1: 0, y2: H, stroke: '#3ddc84', 'stroke-dasharray': '4 3'}, svg);
  el('text', {x: 4, y: PITCH ? 16 : 10, fill: '#8a97b2', 'font-size': PITCH ? 16 : 10}, svg).textContent = `范围内每日故障数（${S.card.effect_scope.equipment.join(' ')}）`;
}
/* 平行世界（D-013 §1.3）：同一种子「不整改」与所选整改的模拟故障数，只有模拟车间才有；只在定格右栏展示，
   不进产品结论、月度小结与金额 */
function pwSums(asOf) {
  const pw = S.fix && S.fix.parallel_world; if (!pw) return null;
  const k = Math.max(0, Math.min(pw.daily_nofix.length, Math.round(asOf - pw.from_day)));
  const sum = a => a.slice(0, k).reduce((x, y) => x + y, 0);
  return {nofix: sum(pw.daily_nofix), fix: sum(pw.daily_fix), days: k};
}
function pwHtml(asOf) {
  const p = pwSums(asOf); if (!p) return '';
  const diff = p.nofix - p.fix, pct = p.nofix ? Math.round(100 * diff / p.nofix) : 0;
  const v = diff > 0 ? `少了 <b>${diff}</b> 次（−${pct}%）` : diff < 0 ? `反而多了 <b>${-diff}</b> 次` : '一次也没少';
  return `<div class="pw"><div class="pwt">平行世界 · 只有模拟车间才看得到</div>
    <div class="pwr"><span>不整改</span><b>${p.nofix}</b><span>次故障</span></div>
    <div class="pwr fx"><span>选了这个整改</span><b>${p.fix}</b><span>次故障</span></div>
    <div class="pwv">${v}</div>
    <div class="pwn">真实工厂里看不到平行世界，所以系统只按对照组下结论，不够就说数据不足</div>
    <div class="pws">同一车间模拟两遍，生效后 ${p.days} 天、同一范围的全部故障（含没上报的）；这个数不进系统结论、月度小结与金额</div></div>`;
}
function ctrlTxt(w) {
  // 对照来源的说法以卡里的 control_label 为准（effect.compare.CONTROL_LABELS），旧卡组没有时用同样的文字
  if (w.control_kind === 'same_type') return `${w.control_label || '对照：同类未整改设备'}，同期比值 ${w.control_rate_ratio}`;
  if (w.control_kind === 'background') return `${w.control_label || '对照：全厂其他设备（不同类型，只扣除全厂共同趋势）'}，同期比值 ${w.background_rate_ratio}`;
  return '没有可用的对照组：同期趋势排除不了，不把波动当成整改效果';
}
function effFreezeHtml(w, when) {
  const descr = w.rate_ratio != null && w.status === 'insufficient_data' ? `生效前后率比 <b>${w.rate_ratio}</b>（只作描述，不下结论）<br>` : '';
  return `<div class="effGrid"><div class="prod"><div class="ptag">系统结论 · 只按对照组</div>
    <div class="when">整改生效 ${w.as_of_day - S.card.decision_day} 天 · ${when}</div>
    <div class="what">${esc(String(w.conclusion || '').split('；')[0])}</div>
    <div class="sub">${w.pre ? `生效前 ${w.pre.failures} 次 / ${w.pre.run_hours} 运行小时 → 生效后 ${w.post.failures} 次 / ${w.post.run_hours} 运行小时<br>` : ''}${descr}${esc(ctrlTxt(w))}</div></div>
    ${pwHtml(w.as_of_day)}</div>`;
}
async function effectTick(final) {
  if (!S.fix) return;
  drawEffChart();
  for (const w of S.fix.weekly_effect) {
    if (S.T + 1e-6 < w.as_of_day || S.wkShown.has(w.as_of_day)) continue;
    S.wkShown.add(w.as_of_day);
    const cls = w.status === 'decreased' ? 'dec' : w.status === 'insufficient_data' ? 'ins' : 'no';
    const why = w.status === 'insufficient_data' && w.reasons && w.reasons.length ? `（${esc(w.reasons[0])}）` : '';
    const div = document.createElement('div'); div.className = 'wk';
    // 在括号外的第一个「；」处分成主结论与说明（括号里的「；」不拆）
    const txt = String(w.conclusion || ''); let depth = 0, cut = -1;
    for (let i = 0; i < txt.length; i++) { const ch = txt[i]; if (ch === '（') depth++; else if (ch === '）') depth--; else if (ch === '；' && depth === 0) { cut = i; break; } }
    const head = cut < 0 ? txt : txt.slice(0, cut);
    const tail = (cut < 0 ? '' : txt.slice(cut + 1)) + why;
    div.innerHTML = `<span class="d">生效 ${w.as_of_day - S.card.decision_day} 天</span><span class="c ${cls}">${esc(head)}${tail ? `<span class="rest">${esc(tail).replace(/^（|）$/g, '')}</span>` : ''}</span>`;
    $('#wkList').prepend(div);
    if (!S.effFrozen && (w.status === 'decreased' || w.status === 'no_significant_change')) {
      S.effFrozen = true;
      const dec = w.status === 'decreased';
      const when = dec ? (w.control_kind === 'background' ? '同类故障降了，扣除全厂共同趋势后仍降（初步）'
        : w.preliminary ? '同类故障降了（无对照，初步）' : '同类故障降了，同类未整改设备没降') : '没看到下降';
      await freeze('effect', effFreezeHtml(w, when), (dec ? 'okc' : 'neu') + ' eff');
    }
  }
  if (final && !S.effFrozen && S.fix.weekly_effect.length) {
    // 快进到头还没有过门槛的结论：照实定格最后一周的结论，前后率比只作描述
    S.effFrozen = true;
    const w = S.fix.weekly_effect[S.fix.weekly_effect.length - 1];
    const inc = w.status === 'increased';
    await freeze('effect_end', effFreezeHtml(w, inc ? '同类故障反而多了' : '还不能下结论'), 'neu eff');
  }
}

/* ------------------------------------------------------------------ 月度小结与平台调用 */
function summary() {
  S.phase = 'summary'; drawWires(null);
  const p = $('#sumPanel'); p.classList.remove('hidden');
  const c = S.card, f = S.fix, final = f ? f.weekly_effect[f.weekly_effect.length - 1] : null;
  const det = c.nights.detective || [];
  const recKeys = new Set(); det.forEach(r => r.n < (c.blank ? c.days : c.decision_day) && r.hyps.forEach(h => h.rec && recKeys.add(h.type + '|' + h.key)));
  const ck = c.checks.filter(k => k.result_day != null && k.result_day <= (c.blank ? c.days : c.decision_day));
  const nC = ck.filter(k => k.verdict === 'confirmed').length, nR = ck.filter(k => k.verdict === 'refuted').length, nI = ck.filter(k => k.verdict === 'inconclusive').length;
  const calls = c.calls.by_role, roles = Object.keys(calls);
  const GW = S.deck.provider === 'gateway', OFF = S.deck.provider === 'offline';
  const prov = GW ? '平台实测（gateway）' : OFF ? '统计模式 · 未接平台模型' : 'mock（流程演示，无真实调用，数字不作材料）';
  const strengths = c.strength || [];
  p.innerHTML = `
  <div class="panel"><h3>月度小结（草稿）</h3>
    <div class="kv">
      <div>侦探建议核查</div><div>${recKeys.size} 条（去重）</div>
      <div>核查结果</div><div>证实 ${nC} · 证伪 ${nR} · 待定 ${nI}（<b>证实率公开</b>：${ck.length ? Math.round(100 * nC / ck.length) : 0}%）</div>
      <div>整改</div><div>${f ? esc(f.label) + `（第 ${c.decision_day} 天生效）` : '空白局：无整改'}</div>
      <div>效果结论</div><div>${final ? esc(final.conclusion) : '—'}</div>
    </div>
    <div style="margin-top:1.2em">停机单价 <input class="price" id="price" type="number" min="0" step="50" placeholder="元/小时"> 元 / 停机小时 <span class="pnote">示例单价，由客户填写</span></div>
    <div id="money" style="margin-top:.6em"></div>
    <details id="formula"><summary>计算过程</summary><div id="fx"></div></details>
    <h3 style="margin-top:1.4em">安全类事项清单（草稿）</h3>
    <div>${c.safety_items.length ? c.safety_items.map(s => `<div class="wk"><span class="d">第 ${Math.floor(s.d)} 天</span><span>${esc(s.eq || '')}「${esc(s.text)}」<span class="chip bad">${esc((s.terms || []).join('、'))}</span></span></div>`).join('') : '<span style="color:#8a97b2">本期上报里没有命中安全兜底的事项</span>'}</div>
    <p style="color:#5b6782;font-size:.88em">清单只形成记录草稿，由企业按其制度确认签字；不替代企业法定制度。</p>
  </div>
  <div class="panel"><h3>平台调用 · ${esc(prov)}</h3>
    <div style="color:#8a97b2;margin-bottom:.6em">${esc(S.deck.platform_note)}；${esc(S.deck.replay_label)}</div>
    ${OFF ? `<div class="offcalls">统计模式：本卡没有任何模型调用（抽取用规则、侦探只用统计、B2 ${esc(skipNote('b2'))}）。接入平台后这里列出每类调用的次数、模型、令牌、花费与时延。</div>` : `
    <table class="calls"><tr><th>用途</th><th>次数</th><th>模型</th><th>输入 token${GW ? '' : '（字数估算）'}</th><th>输出 token${GW ? '' : '（估算）'}</th><th>花费（元）</th><th>时延中位</th></tr>
      ${roles.map(r => `<tr><td>${ROLE_ZH[r] || r}</td><td>${calls[r].calls}</td><td>${GW ? esc(calls[r].models.join(' ')) : '—'}</td><td>${calls[r].prompt_tokens.toLocaleString()}</td><td>${calls[r].completion_tokens.toLocaleString()}</td><td>${GW ? calls[r].cost_cny : '—'}</td><td>${calls[r].latency_ms_p50 != null && GW ? Math.round(calls[r].latency_ms_p50) + ' ms' : '—'}</td></tr>`).join('')}
    </table>
    <details><summary>请求编号（抽样）</summary><div style="font-family:monospace;font-size:.85em;line-height:1.6">${c.calls.request_ids_sample.map(esc).join('<br>')}</div></details>`}
    <div id="strengthBox"><h3 style="margin:1.2em 0 .4em">根因强度滑块 · 信号越弱发现越晚，直至找不到</h3>
      ${c.blank ? '<span style="color:#8a97b2">空白局没有根因</span>' : `<input type="range" id="sl" min="0" max="${strengths.length - 1}" step="1" value="0"><div id="sbars"></div>`}
    </div>
  </div>`;
  const upd = () => {
    const v = Number($('#price').value);
    if (!final || final.status !== 'decreased') { $('#money').innerHTML = '<span style="color:#8a97b2">效果未达结论门槛（或空白局），不折算金额。</span>'; $('#fx').textContent = (final && final.conclusion) || ''; return; }
    const mins = Math.max(0, final.downtime_saved_min || 0);
    if (!v) { $('#money').innerHTML = `省下停机约 <b>${mins.toLocaleString()}</b> 分钟；填写单价后折算金额`; $('#fx').textContent = final.downtime_formula + ` = ${mins} 分钟`; return; }
    const amt = Math.round(mins / 60 * v * 100) / 100;
    $('#money').innerHTML = `<span class="money">${amt.toLocaleString()} 元</span><span style="color:#8a97b2"> · 按示例单价 ${v} 元/小时（由客户填写）· 合成场景，非真实工厂数据${final.preliminary ? ' · 无对照，初步' : ''}</span>`;
    $('#fx').textContent = `${final.downtime_formula} = ${mins} 分钟；${mins} ÷ 60 × 示例单价 ${v} 元/小时 = ${amt} 元`;
  };
  $('#price').oninput = upd; upd();
  if (!c.blank && strengths.length) {
    const maxD = c.days;
    const sb = () => {
      const k = Number($('#sl').value);
      $('#sbars').innerHTML = strengths.map((s, i) => {
        const att = Object.values(s.attributed_in_window || {})[0];
        const bar = (d, col) => d == null ? `<div class="bar"><span style="width:0"></span></div><span style="color:#8a97b2">没找到</span>` :
          `<div class="bar"><span style="width:${100 * (d + 1) / maxD}%;background:${col}"></span></div>`;
        return `<div class="sbar ${i === k ? 'cur' : ''}"><div>强度 ${Math.round(s.strength * 100)}%<br><small style="color:#8a97b2">窗口内归因 ${att ?? '-'} 条</small></div>
          <div>侦探 ${s.detective != null ? `第 ${s.detective} 天` : ''}${bar(s.detective, '#f5a524')}</div><div>B1 ${s.b1 != null ? `第 ${s.b1} 天` : ''}${bar(s.b1, '#9aa6c4')}</div></div>`;
      }).join('');
    };
    $('#sl').oninput = sb; sb();
  }
  if (AUTO) {
    (async () => {
      await sleep(2500); $('#price').value = 600; upd(); $('#formula').open = true;
      if ($('#sl')) for (let k = 1; k < strengths.length; k++) { await sleep(1100); $('#sl').value = k; $('#sl').oninput(); }
      await sleep(2500);
      S.done = true; document.title += ' ✓'; console.log('[tm] done', JSON.stringify({card: c.card_id, fix: f && f.fix_id, errors: S.errors}));
    })();
  }
}

/* ------------------------------------------------------------------ 控件 */
async function next() {
  $('#btnNext').disabled = true;
  if (S.phase === 'await_flip') { S.phase = 'flipping'; await flip(); if (S.phase === 'await_fix' || S.phase === 'await_summary') $('#btnNext').disabled = false; }
  else if (S.phase === 'await_fix') { S.phase = 'choosing'; showFixes(); }
  else if (S.phase === 'await_summary') { summary(); $('#btnSum').disabled = false; $('#hint').textContent = AUTO ? '自动演示' : '按 Esc 回到开场重新选牌'; }
}
$('#btnNext').onclick = next;
$('#btnPlay').onclick = () => { if (S.phase === 'play1' || S.phase === 'play2') setPlaying(!S.playing); };
$('#btnSum').onclick = () => $('#sumPanel').classList.toggle('hidden');
document.querySelectorAll('#ctrls button').forEach(b => b.onclick = () => {
  document.querySelectorAll('#ctrls button').forEach(x => x.classList.remove('on')); b.classList.add('on'); S.speed = Number(b.dataset.sp);
});
document.addEventListener('keydown', e => {
  if (S.frozen || !$('#modal').classList.contains('hidden')) { if (e.code === 'Escape') $('#modal').classList.add('hidden'); return; }
  if (e.code === 'Space') { e.preventDefault(); $('#btnPlay').click(); }
  if (e.code === 'ArrowRight' && !$('#btnNext').disabled) next();
  if (e.code === 'Escape' && S.phase === 'summary') location.href = location.pathname + (S.deckId ? `?deck=${S.deckId}` : '');
});
window.addEventListener('resize', () => { if (S.card && S.nightShown >= 0) { const rec = (S.card.nights.detective || []).find(r => r.n === S.nightShown); drawWires(rec && rec.hyps.find(h => h.rec)); } });

/* ------------------------------------------------------------------ 路演模式 */
if (PITCH) {
  const bt = $('#base .ptitle'); bt.textContent = '同屏基线 B1 / B2 / B3 · 点开看每晚输出'; bt.classList.add('tog');
  bt.onclick = () => $('#base').classList.toggle('open');
  $('#board .ptitle').textContent = '线索板 · 每个点 = 一张口语异常单';
}

/* ------------------------------------------------------------------ 启动 */
(async () => {
  try {
    await loadDeck(); intro();
    if (AUTO) {
      if (Q.get('speed')) { S.speed = Number(Q.get('speed')); }
      await sleep(4200);
      const want = Q.get('card');
      const i = want ? S.deck.cards.findIndex(c => c.card_id === want) : S.deck.cards.findIndex(c => !c.blank);
      pick(Math.max(0, i));
    }
  } catch (e) { S.errors.push(String(e)); $('#hint').textContent = '卡组载入失败：' + e.message; console.error(e); }
})();
})();
