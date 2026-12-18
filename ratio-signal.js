/* ============================================================
   价值成长轮动 · 比值信号组件 · ratio-signal.js
   零外部依赖：内联 SVG + 悬停十字线 + 时间范围切换 + 曲线绘制动画
   数据优先级：页面内联 JSON（单文件预览） > data/value_growth_ratio.json
   2026-12-18：接入自动更新（30 分钟轮询 + 数据指纹比对），
               并与 publish-boundary.js 共用「回测 / 发布后真实走势」分界视觉样式。
   ============================================================ */
(function () {
  'use strict';

  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const STYPE = 'value_growth_rotation_2';
  const REFRESH_MS = 30 * 60 * 1000;

  let DATA = null;
  let RANGE = 'all';
  let LAST_FP = null;

  function pickData() {
    const inline = $('rs-inline-data');
    if (inline && inline.textContent.trim()) {
      try { return Promise.resolve(JSON.parse(inline.textContent)); } catch (e) { /* ignore */ }
    }
    if (window.fetch) {
      // 带时间戳 + no-cache：绕开 Pages CDN 1~3 分钟延迟，保证日更后能拉到最新结果
      return fetch('data/value_growth_ratio.json?t=' + Date.now(), { cache: 'no-cache' })
        .then(r => r.ok ? r.json() : null).catch(() => null);
    }
    return Promise.resolve(null);
  }

  function ensureBoundary() {
    if (!window.PB) return Promise.resolve();
    // index.html 也会 configure 同一份配置；此处独立加载以避免两个脚本的启动竞态
    return fetch('config/publish_boundaries.json?t=' + Date.now(), { cache: 'no-cache' })
      .then(r => r.ok ? r.json() : null).catch(() => null)
      .then(cfg => { if (cfg) window.PB.configure(cfg); });
  }

  function fingerprint(d) {
    return [d.date_range && d.date_range.end, d.series && d.series.length,
            d.current && d.current.ratio, d.sync && d.sync.last_sync].join('|');
  }

  function visible() {
    const s = DATA.series;
    if (RANGE === 'all') return s;
    const last = s[s.length - 1].date;
    const y = parseInt(last.slice(0, 4), 10) - (RANGE === '3y' ? 3 : 1);
    const cut = String(y) + last.slice(4);
    return s.filter(x => x.date >= cut);
  }

  function renderHead() {
    const c = DATA.current;
    const cls = c.state === '带内保持' ? 'accent' : (c.state === '上轨之上' ? 'up' : 'down');
    $('rsState').textContent = '当前持仓 ' + esc(c.position) + ' · ' + esc(c.state);
    $('rsStats').innerHTML = `
      <div class="rs-stat"><div class="rs-stat-label">当前比值 R（${esc(c.date)}）</div><div class="rs-stat-value big ${cls}">${c.ratio.toFixed(6)}</div></div>
      <div class="rs-stat"><div class="rs-stat-label">上轨 · 切中证红利</div><div class="rs-stat-value up">0.620000</div></div>
      <div class="rs-stat"><div class="rs-stat-label">下轨 · 切创业板指</div><div class="rs-stat-value down">0.400000</div></div>
      <div class="rs-stat"><div class="rs-stat-label">距上轨 / 高于下轨</div><div class="rs-stat-value">${c.to_upper.toFixed(3)} / ${c.to_lower.toFixed(3)}</div></div>
      <div class="rs-stat"><div class="rs-stat-label">累计调仓</div><div class="rs-stat-value">${DATA.switches.length} 次</div></div>
      <div class="rs-stat"><div class="rs-stat-label">数据区间</div><div class="rs-stat-value">${esc(DATA.date_range.start.slice(0, 7))} ~ ${esc(DATA.date_range.end.slice(0, 7))}</div></div>`;
    $('rsHeadSub').textContent = DATA.pair.formula + ' · ' + DATA.date_range.start + ' ~ ' + DATA.date_range.end;
    const boundaryNote = window.PB
      ? '<br><b>回测 / 发布后分界：</b>' + window.PB.note(STYPE, DATA.series.map(x => x.date))
      : '';
    $('rsNote').innerHTML =
      '<b>信号规则：</b>R 上穿 <b>0.62</b> 切中证红利（价值端），下穿 <b>0.40</b> 切创业板指（成长端），(0.40, 0.62) 严格开区间内保持；双阈值迟滞带可抑制阈值附近反复打脸。日频收盘判定、T+1 生效，比值按 6 位 ROUND_HALF_UP 量化后比较，端点归入穿越判定，调仓按 (date, event, target) 去重。<br>' +
      '<b>数据口径：</b>' + esc(DATA.data_source) + '；' + esc(DATA.snapshot_note) + boundaryNote;
    $('rsDisclaimer').textContent = '⚠️ ' + DATA.disclaimer;
    // 分界图例（幂等，自动刷新不会重复插入）
    const lg = document.querySelector('.rs-legend');
    if (lg && !lg.querySelector('.rs-legend-boundary')) {
      lg.insertAdjacentHTML('beforeend',
        '<span class="rs-legend-boundary"><i style="border-color:#58a6ff;border-top-style:solid"></i>回测走势</span>' +
        '<span class="rs-legend-boundary"><i style="border-color:#d4af37;border-top-style:solid;border-top-width:3px"></i>发布后真实走势</span>');
    }
  }

  function draw() {
    const box = $('rsChart');
    if (!box || !DATA) return;
    const W = Math.max(320, Math.round(box.clientWidth - 8));
    const H = window.innerWidth <= 768 ? 230 : 300;
    const L = 46, R = 58, T = 16, B = 28;
    const pw = W - L - R, ph = H - T - B;
    const s = visible();
    const yMin = 0.28, yMax = 0.90;
    const X = i => L + (i / Math.max(1, s.length - 1)) * pw;
    const Y = v => T + (yMax - Math.max(yMin, Math.min(yMax, v))) / (yMax - yMin) * ph;
    const dates = s.map(x => x.date);
    const PB = window.PB;
    // 分界点按「可见区间」求，保证时间范围切换后边界仍准确
    let bIdx = PB ? PB.indexFor(dates, STYPE) : -1;
    let allLive = false;
    if (bIdx < 0 && PB && dates.length && dates[0] >= PB.publishedDate(STYPE)) allLive = true;

    // 抽稀：保留末点、调仓点、分界点，控制路径点数
    const step = Math.max(1, Math.ceil(s.length / 620));
    let idx = [];
    for (let i = 0; i < s.length; i += step) idx.push(i);
    idx.push(s.length - 1);
    if (bIdx >= 0) idx.push(bIdx);
    const sw = [];
    DATA.switches.forEach(k => {
      const j = s.findIndex(x => x.date === k.date);
      if (j >= 0) { sw.push({ i: j, k }); idx.push(j); }
    });
    idx = Array.from(new Set(idx)).sort((a, b) => a - b);

    const pathOf = list => list.map((j, n) => (n ? 'L' : 'M') + X(j).toFixed(1) + ',' + Y(s[j].ratio).toFixed(1)).join(' ');
    const line = pathOf(idx);
    let idxBack = idx, idxLive = null;
    if (allLive) { idxBack = []; idxLive = idx; }
    else if (bIdx >= 0) {
      idxBack = idx.filter(j => j <= bIdx);
      idxLive = idx.filter(j => j >= bIdx);
      if (idxLive[0] !== bIdx) idxLive.unshift(bIdx);
    }
    const lineBack = idxBack.length > 1 ? pathOf(idxBack) : '';
    const lineLive = idxLive && idxLive.length > 1 ? pathOf(idxLive) : '';
    const area = line + ` L${X(s.length - 1).toFixed(1)},${(T + ph).toFixed(1)} L${L},${(T + ph).toFixed(1)} Z`;

    const yTicks = [0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9].map(v =>
      `<text class="rs-tick" x="${L - 7}" y="${(Y(v) + 3.5).toFixed(1)}" text-anchor="end">${v.toFixed(2)}</text>` +
      `<line class="rs-grid" x1="${L}" y1="${Y(v).toFixed(1)}" x2="${L + pw}" y2="${Y(v).toFixed(1)}"/>`).join('');

    let years = [], prevY = null;
    s.forEach((x, i) => {
      const yy = x.date.slice(0, 4);
      if (yy !== prevY) { years.push([i, yy]); prevY = yy; }
    });
    if (years.length > 8) years = years.filter((_, k) => k % 2 === 0 || k === years.length - 1);
    const xTicks = years.map(p =>
      `<text class="rs-tick" x="${X(p[0]).toFixed(1)}" y="${H - 8}" text-anchor="middle">${p[1]}</text>`).join('');

    const uY = Y(0.62), dY = Y(0.40);
    const band = `<rect class="rs-band" x="${L}" y="${uY.toFixed(1)}" width="${pw}" height="${(dY - uY).toFixed(1)}"/>`;
    const thr =
      `<line class="rs-thr-up" x1="${L}" y1="${uY.toFixed(1)}" x2="${L + pw}" y2="${uY.toFixed(1)}"/>` +
      `<text x="${W - 4}" y="${(uY - 5).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#ef4444">0.62</text>` +
      `<line class="rs-thr-dn" x1="${L}" y1="${dY.toFixed(1)}" x2="${L + pw}" y2="${dY.toFixed(1)}"/>` +
      `<text x="${W - 4}" y="${(dY + 13).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#1d9e75">0.40</text>`;

    // 发布分界：淡金底纹 + 金色虚线 + 明确标注发布日期与边界交易日
    let boundary = '';
    if (PB && bIdx >= 0) {
      const bx = X(bIdx), right = X(s.length - 1);
      const anchorEnd = bx > W - 150;
      boundary =
        `<rect class="rs-boundary-area" x="${bx.toFixed(1)}" y="${T}" width="${Math.max(0, right - bx).toFixed(1)}" height="${ph}"/>` +
        `<line class="rs-boundary-line" x1="${bx.toFixed(1)}" y1="${T}" x2="${bx.toFixed(1)}" y2="${T + ph}"/>` +
        `<text class="rs-boundary-label" x="${(bx + (anchorEnd ? -5 : 5)).toFixed(1)}" y="${T + 11}" text-anchor="${anchorEnd ? 'end' : 'start'}">` +
        `发布 ${esc(PB.publishedDate(STYPE))}（分界 ${esc(dates[bIdx])}）</text>`;
    }

    const swMarks = sw.map((o, n) => {
      const x = X(o.i), y = Y(s[o.i].ratio);
      const up = o.k.event === 'CROSS_UP_0.62';
      const color = up ? '#ef4444' : '#1d9e75';
      const label = up ? '切红利' : '切创业板';
      const dy = n % 2 === 0 ? -11 : 17;
      return `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="4.2" fill="${color}" stroke="#0d1117" stroke-width="1.5">` +
             `<title>${esc(o.k.date)} ${label} R=${o.k.ratio.toFixed(6)}</title></circle>` +
             `<text x="${x.toFixed(1)}" y="${(y + dy).toFixed(1)}" text-anchor="middle" font-size="10" fill="${color}">${label}</text>`;
    }).join('');

    const li = s.length - 1, cx = X(li), cy = Y(s[li].ratio);
    const cur =
      `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="5" fill="#58a6ff" stroke="#fff" stroke-width="1.5"/>` +
      `<text x="${(cx - 9).toFixed(1)}" y="${(cy - 10).toFixed(1)}" text-anchor="end" font-size="11" font-weight="600" fill="#58a6ff">${s[li].ratio.toFixed(6)}</text>`;

    const svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="创业板指/中证红利比值走势，含 0.62 与 0.40 阈值线、调仓标记与回测/发布后分界">
  <defs>
    <linearGradient id="rs-area" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#58a6ff" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="#58a6ff" stop-opacity="0.02"/>
    </linearGradient>
  </defs>
  ${band}${yTicks}${xTicks}${boundary}
  <line class="rs-axis" x1="${L}" y1="${T}" x2="${L}" y2="${T + ph}"/>
  <line class="rs-axis" x1="${L}" y1="${T + ph}" x2="${L + pw}" y2="${T + ph}"/>
  <path d="${area}" fill="url(#rs-area)"/>
  ${lineBack ? `<path class="rs-line" d="${lineBack}" pathLength="1"/>` : ''}
  ${lineLive ? `<path class="rs-line-live" d="${lineLive}" pathLength="1"/>` : ''}
  ${thr}${swMarks}${cur}
  <line id="rsCross" class="rs-cross" x1="0" y1="${T}" x2="0" y2="${T + ph}" style="display:none"/>
  <circle id="rsHoverDot" class="rs-hover-dot" cx="0" cy="0" r="4" style="display:none"/>
  <rect id="rsHit" x="${L}" y="${T}" width="${pw}" height="${ph}" fill="transparent" style="cursor:crosshair"/>
</svg>`;
    box.querySelector('.rs-svg-wrap').innerHTML = svg;

    // 悬停十字线 + tooltip（附带回测/发布后阶段标注）
    const hit = box.querySelector('#rsHit');
    const tip = $('rsTip');
    const svgEl = box.querySelector('svg');
    hit.addEventListener('pointermove', e => {
      const sr = svgEl.getBoundingClientRect();
      const mx = e.clientX - sr.left;
      let i = Math.round((mx - L) / pw * (s.length - 1));
      i = Math.max(0, Math.min(s.length - 1, i));
      const x = X(i), y = Y(s[i].ratio);
      const cross = box.querySelector('#rsCross');
      const dot = box.querySelector('#rsHoverDot');
      cross.setAttribute('x1', x.toFixed(1)); cross.setAttribute('x2', x.toFixed(1));
      cross.style.display = '';
      dot.setAttribute('cx', x.toFixed(1)); dot.setAttribute('cy', y.toFixed(1));
      dot.style.display = '';
      const st = s[i].ratio >= 0.62 ? '<span class="rs-tt-hi">上轨之上 · 切中证红利区</span>'
        : (s[i].ratio <= 0.40 ? '<span class="rs-tt-lo">下轨之下 · 切创业板指区</span>' : '迟滞带内 · 保持当前持仓');
      const phase = (allLive || (bIdx >= 0 && i >= bIdx)) ? '发布后真实走势' : '回测走势';
      tip.innerHTML = `<b>${esc(s[i].date)}</b> <span style="color:#d4af37;">${phase}</span><br>R = <b>${s[i].ratio.toFixed(6)}</b><br>${st}`;
      tip.style.display = 'block';
      const rect = box.getBoundingClientRect();
      let tx = e.clientX - rect.left + 14;
      if (tx + 170 > rect.width) tx = e.clientX - rect.left - 170;
      tip.style.left = Math.max(4, tx) + 'px';
      tip.style.top = Math.max(4, e.clientY - rect.top - 52) + 'px';
    });
    hit.addEventListener('pointerleave', () => {
      const cross = box.querySelector('#rsCross');
      const dot = box.querySelector('#rsHoverDot');
      if (cross) cross.style.display = 'none';
      if (dot) dot.style.display = 'none';
      tip.style.display = 'none';
    });
  }

  function attach() {
    document.querySelectorAll('.rs-range-btn').forEach(b => {
      b.addEventListener('click', () => {
        document.querySelectorAll('.rs-range-btn').forEach(x => x.classList.remove('active'));
        b.classList.add('active');
        RANGE = b.dataset.range;
        draw();
      });
    });
    let t = null;
    window.addEventListener('resize', () => {
      clearTimeout(t);
      t = setTimeout(draw, 160);
    });
  }

  /** 自动更新：指纹变化才重绘，避免无谓动画与监听器累积。 */
  function refresh() {
    pickData().then(d => {
      if (!d || !d.series || !d.series.length) return;
      const fp = fingerprint(d);
      if (fp === LAST_FP) return;
      DATA = d;
      LAST_FP = fp;
      renderHead();
      draw();
    }).catch(() => { /* 保留上次数据 */ });
  }

  function boot() {
    if (!$('rsHero')) return;
    ensureBoundary().then(() => pickData()).then(d => {
      DATA = d;
      if (!DATA || !DATA.series || !DATA.series.length) {
        $('rsChart').innerHTML = '<div style="padding:40px;text-align:center;color:var(--text-muted);font-size:13px;">比值数据加载失败，请刷新重试</div>';
        return;
      }
      LAST_FP = fingerprint(DATA);
      renderHead();
      attach();
      draw();
      // 日更 / 比值信号同步后自动刷新（30 分钟；与 index.html 主数据刷新同频）
      setInterval(refresh, REFRESH_MS);
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden) refresh();   // 切回标签页立即复核一次
      });
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
