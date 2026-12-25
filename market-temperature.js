/* ============================================================
   市场温度计组件 · market-temperature.js
   零外部依赖：纯内联 SVG + CSS 动画 + requestAnimationFrame
   数据优先级：页面内联 JSON（单文件预览） > 公开主源 raw.githubusercontent.com
                > 同源备源 data/market_temperature.json > 精简兜底
   自动同步：定时轮询 + 标签页可见/网络恢复/手动刷新，取最新一份并增量重渲染；
             端点与间隔由 config/temperature_source.json 声明（加载失败用内置默认）。
   ============================================================ */
(function () {
  'use strict';

  /* ---------- 精简兜底（fetch 与内联数据都不可用时保底显示） ----------
     degraded=true 表示这是离线占位数据，不是真实行情；数值保留仅为不让 SVG 渲染报错，
     boot() 会覆盖日期/徽标文案并给出醒目降级提示，避免与「取到旧数据文件」混淆。 */
  const FALLBACK = {
    degraded: true,
    schema: 'market-temperature/v1',
    update_label: '望京博格 PE 分位口径转录 · 12/17 收盘',
    update_time: '2026/12/17',
    data_note: '当期温度按望京博格参考图 PE(TTM) 十年分位等权口径转录；公开行情接口价格分位仅作探针，不参与发布。十年走势为示意形态。不构成投资建议。',
    method: {
      source_note: '当期温度由参考图 PE 分位分项表转录维护，公开行情接口价格分位仅作探针；前端文案由数据文件驱动。',
      name: '市场温度（估值分位等权法）',
      formula: 'T = ( 1 / N ) × Σ percentile_10y( PE_TTM_i ) × 100',
      formula_note: '各标的当日 PE(TTM) 在近 10 年历史序列中的百分位，乘以 100 换算为 0~100 度；37 个（A股）/ 7 个（港股）分位数等权算术平均，不是市值加权。',
      universe_a: '申万 31 个一级行业 + 6 个宽基指数：中证A500(000510.SH)、上证50、沪深300、中证500、创业板指、中证1000，共 37 个标的等权。',
      universe_other: '港股 7 个标的（含港股通非银 931024.CSI）；美股 12 个标的（标普500、纳斯达克100 + 10 个 GICS 一级行业）。三者标的池与采样节奏不同，不宜直接横向比较。',
      window: '滚动近 10 年：取各标的当日 PE(TTM) 在近 10 年历史序列中的分位数，等权平均；每个交易日以当日为终点向前推 10 年重算分位。',
      range: '0~100 度；A股近十年最高 71.64°（2026-02）、最低 8.45°（2018-12）。',
      thresholds: [
        { value: 30, label: '30 度以下 开始买入（可提高仓位）', side: 'buy' },
        { value: 50, label: '50 度以上 开始卖出（不可提高仓位）', side: 'sell' }
      ],
      extra: '30 度以下开始买入（可提高仓位），50 度以上开始卖出（不可提高仓位）；20 度以下可加倍买入，30~50 度之间正常定投/持有。',
      caveats: ['「开始买入」≠ 直接满仓', '「开始卖出」≠ 立刻清仓'],
      rules: [
        '等权，不是市值加权；',
        '新指数的 PE 分位数历史不足 3 年时不计入当日均值；',
        '港股标的池由 2 只扩展至 7 只，曲线两端不完全可比；',
        '历史序列只补新点，末点必须等于当日等权平均；',
        '美股按年采样，与 A股/港股日频口径不同。'
      ],
      reference: '参考微信公众号「望京博格」市场温度计 2026/12/17 图及编制方法说明；标的清单与硬规则依据本地技能 wj-bogle-market-thermometer（44 标的定版）。'
    },
    disclaimer: '本组件为研究与教育用途，不构成投资建议。当期值为参考图 PE 分位等权转录，十年走势为示意形态；公开接口价格分位探针为另一口径，不可直接比较。',
    series_note: 'history.series 为按参考图轮廓重建的月频示意形态（非真实历史温度序列）；真实历史采样点另存于 real_history。2026-12-17 末点已同步为当日等权温度。',
    markets: [
      { id: 'a_share', name: 'A股市场温度', short: 'A股', universe_label: '37个标的', value: 46.71, delta: -0.17, strategy: '常温 · 持有观察', color: '#e8a600', liquid_dark: '#c98600', liquid_light: '#f7cd4a', bar: '#ef4444', top_from: '#ff6b4a', top_to: '#ffd28a', history: { start: '2016/12', end: '2026/12', high: 71.64, high_date: '2026-02', low: 8.45, low_date: '2018-12', mean: 46.52, ge50: 32, lt30: 9, note: '37 个标的口径固定，全程可比。', series: [] } },
      { id: 'hk', name: '港股市场温度', short: '港股', universe_label: '7个标的', value: 20.54, delta: -0.03, strategy: '低温 · 可逐步买入', color: '#17a398', liquid_dark: '#0c837c', liquid_light: '#3ac9b7', bar: '#3b82f6', top_from: '#3b82f6', top_to: '#5eead4', history: { start: '2016/12', end: '2026/12', high: 87.37, high_date: '2020-12', low: 15.53, low_date: '2020-03', mean: 37.98, ge50: 26, lt30: 46, note: '标的由 2 只增至 7 只，早期与当前不完全可比。', series: [] } },
      { id: 'us', name: '美股市场温度', short: '美股', universe_label: '12个标的', value: 33.34, delta: 0.00, strategy: '常温 · 持有观察', color: '#5bae3f', liquid_dark: '#3d8a28', liquid_light: '#8ed05a', bar: '#7c3aed', top_from: '#7c3aed', top_to: '#a5b4fc', history: { start: '2016/12', end: '2026/12', high: 79.86, high_date: '2020-12', low: 17.16, low_date: '2018-12', mean: 42.99, ge50: 5, lt30: 2, note: '按年采样，每年末一个点；美股 12 标的无公开 PE 分位源，沿用 12/17 转录值 33.34。', series: [] } }
    ]
  };

  /* ---------- 温度计几何（viewBox 0 0 100 220） ---------- */
  const G = { x: 34, w: 22, top: 12, bottom: 172, cx: 45, bulbY: 190, bulbR: 19, colX: 39, colW: 12, colR: 14.5 };
  const TICKS = [100, 80, 60, 40, 20, 0];
  const yOf = v => G.bottom - (Math.max(0, Math.min(100, v)) / 100) * (G.bottom - G.top);

  let DATA = null;
  let activeIdx = -1;

  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  /* ---------- 自动同步配置（默认值与 config/temperature_source.json 对齐） ---------- */
  const SYNC = {
    config: 'config/temperature_source.json',
    primary: 'https://raw.githubusercontent.com/zsheng-007/strategy-website/main/data/market_temperature.json',
    fallback: 'data/market_temperature.json',
    intervalMinutes: 30,
    timeoutMs: 12000,
    cacheBust: true,
    onVisibility: true,
    onOnline: true,
    onPageshow: true,
    manualRefresh: true
  };
  let syncing = false;
  let lastFingerprint = '';
  let lastProbeKey = '';
  let lastSyncAt = 0;
  let resizeBound = false;

  function validData(d) {
    return !!(d && d.schema === 'market-temperature/v1'
      && Array.isArray(d.markets) && d.markets.length === 3);
  }

  // 数据指纹：只有内容真正变化才重渲染，避免轮询造成无谓动画与监听器累积。
  // 纳入 method.source_note / data_note，口径说明变更也能触发重渲染，避免旧文案残留。
  function fingerprint(d) {
    return [d.update_time, d.data_as_of, d.update_label,
            (d.method && d.method.source_note) || '', d.data_note || '']
      .concat(d.markets.map(m => m.value + '/' + m.delta)).join('|');
  }

  // 诊断探针的变化不改变发布值，不应触发卡片重绘（会打断动画与展开状态），
  // 但需要让同步状态如实反映「已取到新的诊断结果」。
  function probeKey(d) {
    const p = d && d.price_percentile_probe;
    return p ? [p.date, p.a_share, p.hk].join('/') : '';
  }

  // 如实展示数据来源标签，不做口径归一化。
  // 历史版本曾把含 "Wind" 的标签强制改写为「公开行情接口自动同步」，掩盖了真实取数口径。
  function labelOf(d) {
    return String(d.update_label || 'PE 分位口径转录');
  }

  function asOfKey(d) {
    const m = String(d.data_as_of || d.update_time || '')
      .match(/(\d{4})[-/](\d{1,2})[-/](\d{1,2})/);
    return m ? Number(m[1]) * 10000 + Number(m[2]) * 100 + Number(m[3]) : 0;
  }

  /* ---------- 数据获取：内联 > 公开主源 > 同源备源 > 精简兜底 ---------- */
  function readInline() {
    const inline = $('temp-inline-data');
    if (inline && inline.textContent.trim()) {
      try {
        const d = JSON.parse(inline.textContent);
        if (validData(d)) return d;
      } catch (e) { /* ignore */ }
    }
    return null;
  }

  function fetchOne(url, timeoutMs) {
    if (!window.fetch) return Promise.resolve(null);
    const target = SYNC.cacheBust
      ? url + (url.indexOf('?') === -1 ? '?' : '&') + 't=' + Date.now()
      : url;
    const ctrl = window.AbortController ? new AbortController() : null;
    const opts = Object.assign({ cache: 'no-cache' }, ctrl ? { signal: ctrl.signal } : {});
    const p = window.fetch(target, opts)
      .then(r => r.ok ? r.json() : null)
      .then(d => validData(d) ? d : null)
      .catch(() => null);
    if (!ctrl) return p;
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    return p.then(d => { clearTimeout(timer); return d; },
                  () => { clearTimeout(timer); return null; });
  }

  function pickData() {
    const inline = readInline();
    if (inline) return Promise.resolve(inline);
    // 主源 raw.githubusercontent.com 可能受 CDN 缓存短暂滞后，同源备源可能已更新。
    // 两源并行取回后按 data_as_of 择优，避免「主源返回旧值 → 前端长期不刷新」。
    return Promise.all([
      fetchOne(SYNC.primary, SYNC.timeoutMs),
      fetchOne(SYNC.fallback, SYNC.timeoutMs)
    ]).then(pair => {
      const a = pair[0], b = pair[1];
      if (a && b) return asOfKey(a) >= asOfKey(b) ? a : b;
      return a || b;
    });
  }

  // 可选：读取公开配置文件覆盖默认端点与轮询参数；失败静默沿用内置默认值
  function loadSyncConfig() {
    if (!window.fetch) return Promise.resolve();
    return window.fetch(SYNC.config, { cache: 'no-cache' })
      .then(r => r.ok ? r.json() : null)
      .then(c => {
        if (!c) return;
        const pub = c.publish || {}, s = c.auto_sync || {};
        if (pub.primary) SYNC.primary = pub.primary;
        if (pub.fallback) SYNC.fallback = pub.fallback;
        if (typeof s.interval_minutes === 'number') SYNC.intervalMinutes = s.interval_minutes;
        if (typeof s.timeout_ms === 'number') SYNC.timeoutMs = s.timeout_ms;
        if (typeof s.cache_bust === 'boolean') SYNC.cacheBust = s.cache_bust;
        if (typeof s.on_visibility_change === 'boolean') SYNC.onVisibility = s.on_visibility_change;
        if (typeof s.on_online === 'boolean') SYNC.onOnline = s.on_online;
        if (typeof s.on_pageshow === 'boolean') SYNC.onPageshow = s.on_pageshow;
        if (typeof s.manual_refresh === 'boolean') SYNC.manualRefresh = s.manual_refresh;
      })
      .catch(() => null);
  }

  function setSyncStatus(text) {
    let el = $('tempSyncStatus');
    if (!el) {
      const actions = document.querySelector('.temp-head-actions');
      if (!actions) return;
      el = document.createElement('span');
      el.id = 'tempSyncStatus';
      el.className = 'temp-sync-status';
      el.setAttribute('aria-live', 'polite');
      actions.appendChild(el);
    }
    el.textContent = text;
  }

  function injectRefreshButton() {
    if (!SYNC.manualRefresh) return;
    const actions = document.querySelector('.temp-head-actions');
    if (!actions || $('tempRefreshBtn')) return;
    const btn = document.createElement('button');
    btn.id = 'tempRefreshBtn';
    btn.type = 'button';
    btn.className = 'temp-btn';
    btn.textContent = '刷新数据';
    btn.setAttribute('aria-label', '刷新市场温度计最新数据');
    btn.addEventListener('click', () => {
      btn.disabled = true;
      Promise.resolve()
        .then(() => syncLatest(true))
        .catch(() => {})
        .then(() => { btn.disabled = false; });
    });
    actions.appendChild(btn);
  }

  /* ---------- 新鲜度估算（前端只做提示，精确交易日口径以巡检脚本为准） ---------- */
  const STALE_WARN_DAYS = 3;  // 与 maintenance/config.json 的 thresholds.stale_warn_weekdays 对齐
  const STALE_FAIL_DAYS = 5;

  function parseAsOf(raw) {
    const m = String(raw || '').match(/(\d{4})[-/](\d{1,2})[-/](\d{1,2})/);
    if (!m) return null;
    const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    d.setHours(0, 0, 0, 0);
    return isNaN(d.getTime()) ? null : d;
  }

  // 仅按周一~周五计数、不含法定休市日，故为「约 N 个工作日」的估算，非精确交易日口径。
  // 精确口径（含 market_holidays）由 maintenance.py 的巡检报告给出。
  function estimateWeekdayGap(raw) {
    const start = parseAsOf(raw);
    if (!start) return null;
    const today = new Date(); today.setHours(0, 0, 0, 0);
    if (start >= today) return 0;
    let n = 0, d = new Date(start);
    while (d < today) {
      d.setDate(d.getDate() + 1);
      const w = d.getDay();
      if (w !== 0 && w !== 6) n++;
    }
    return n;
  }

  function renderFreshness(root, asOfRaw, degraded) {
    let box = $('tempStaleNotice');
    if (!box) {
      box = document.createElement('div');
      box.id = 'tempStaleNotice';
      box.className = 'temp-stale-notice';
      box.hidden = true;
      const head = root.querySelector('.temp-head');
      if (head && head.parentNode) head.parentNode.insertBefore(box, head.nextSibling);
      else root.appendChild(box);
    }
    if (degraded) {
      box.textContent = '数据文件加载失败，当前为离线降级占位数值，所有温度与说明均不代表最新数据，请勿据此判断市场位置。';
      box.classList.add('is-degraded');
      box.hidden = false;
      return;
    }
    const gap = estimateWeekdayGap(asOfRaw);
    if (gap === null || gap < STALE_WARN_DAYS) { box.hidden = true; return; }
    const day = parseAsOf(asOfRaw);
    const hint = gap >= STALE_FAIL_DAYS ? '数据已明显滞后' : '数据可能滞后';
    box.textContent = `${hint}约 ${gap} 个工作日（数据日 ${day ? day.toLocaleDateString('zh-CN') : asOfRaw}；未扣除法定休市日），请核实后再使用；精确交易日口径见站点巡检报告。`;
    box.classList.remove('is-degraded');
    box.hidden = false;
  }

  /* ---------- 温度计 SVG ---------- */
  function thermoSvg(m) {
    const uid = 'mt-' + m.id;
    const bands = [
      [G.top, 32, '#fbe6e6'], [44, 32, '#ffefd2'], [76, 32, '#fbf7dc'],
      [108, 32, '#e2f2e8'], [140, 32, '#e9f2f6']
    ];
    const bandRect = bands.map(b =>
      `<rect x="${G.x}" y="${b[0]}" width="${G.w}" height="${b[1]}" fill="${b[2]}"/>`).join('');
    const ticks = TICKS.map(t => {
      const y = yOf(t);
      return `<text class="temp-tick" x="27" y="${(y + 3.4).toFixed(1)}" text-anchor="end">${t}</text>` +
             `<line class="temp-tickline" x1="29" y1="${y}" x2="33" y2="${y}"/>`;
    }).join('');

    return `<svg viewBox="0 0 100 220" role="img" aria-label="${esc(m.name)} ${m.value.toFixed(2)} 度">
  <defs>
    <linearGradient id="${uid}-liquid" x1="0" y1="1" x2="0" y2="0">
      <stop offset="0%" stop-color="${m.liquid_dark}"/>
      <stop offset="100%" stop-color="${m.liquid_light}"/>
    </linearGradient>
    <clipPath id="${uid}-glass">
      <rect x="${G.x}" y="${G.top}" width="${G.w}" height="${G.bottom - G.top}" rx="${G.w / 2}"/>
      <circle cx="${G.cx}" cy="${G.bulbY}" r="${G.bulbR}"/>
    </clipPath>
  </defs>
  <g clip-path="url(#${uid}-glass)">
    ${bandRect}
    <circle cx="${G.cx}" cy="${G.bulbY}" r="${G.bulbR}" fill="#eef3f6"/>
    <g class="temp-liquid">
      <rect class="temp-liquid-col" x="${G.colX}" y="${G.bottom}" width="${G.colW}" height="0" rx="6" fill="url(#${uid}-liquid)"/>
      <circle cx="${G.cx}" cy="${G.bulbY}" r="${G.colR}" fill="url(#${uid}-liquid)"/>
      <circle class="temp-bulb-glow" cx="${G.cx}" cy="${G.bulbY}" r="${G.colR}" fill="#ffffff"/>
    </g>
  </g>
  <rect class="temp-glass" x="${G.x}" y="${G.top}" width="${G.w}" height="${G.bottom - G.top}" rx="${G.w / 2}"/>
  <circle class="temp-glass" cx="${G.cx}" cy="${G.bulbY}" r="${G.bulbR}"/>
  <rect x="37.5" y="20" width="2.5" height="142" rx="1.25" fill="#ffffff" opacity="0.30"/>
  <g class="temp-ticks">${ticks}</g>
</svg>`;
  }

  /* ---------- 卡片 ---------- */
  function cardHtml(m, i) {
    const d = Number(m.delta) || 0;
    const dCls = d > 0 ? 'up' : (d < 0 ? 'down' : 'flat');
    const dTxt = (d > 0 ? '+' : '') + d.toFixed(2) + '°';
    const style = `--temp-color:${m.color};--temp-bar:${m.bar};--temp-from:${m.top_from};--temp-to:${m.top_to}`;
    const degradedTag = (DATA && DATA.degraded)
      ? '<div class="temp-degraded-tag">降级占位 · 非最新数据</div>' : '';
    return `<div class="temp-card" data-idx="${i}" style="${style}" role="button" tabindex="0"
                 aria-expanded="false" aria-label="${esc(m.name)} ${m.value.toFixed(2)} 度，点击展开十年温度走势">
    <div class="temp-left">
      <div class="temp-title">${esc(m.name)}</div>
      ${degradedTag}
      <div class="temp-tag">${esc(m.universe_label)}</div>
      <div class="temp-value"><span class="temp-num">0.00</span><span class="temp-unit">℃</span></div>
      <div class="temp-delta">较上一采样点 <b class="${dCls}">${dTxt}</b></div>
      <div class="temp-strategy"><span class="temp-dot"></span>策略 · ${esc(m.strategy)}</div>
      <div class="temp-card-hint">点击查看十年温度走势 ›</div>
    </div>
    <div class="temp-thermo">${thermoSvg(m)}</div>
  </div>`;
  }

  /* ---------- 十年走势 SVG ---------- */
  function historySvg(m, W) {
    const s = (m.history && m.history.series) || [];
    if (!s.length) return '<div class="temp-hist-note">示意序列未加载（离线模式），仅显示统计口径。</div>';
    // viewBox 宽度跟随容器实际宽度：避免固定 720 在宽屏下居中留白、文字被拉伸
    W = Math.max(320, Math.round(W || 720));
    const H = 200, L = 34, R = 60, T = 12, B = 24;
    const pw = W - L - R, ph = H - T - B;
    const X = i => L + (i / (s.length - 1)) * pw;
    const Y = v => T + (1 - Math.max(0, Math.min(100, v)) / 100) * ph;
    const line = s.map((v, i) => (i ? 'L' : 'M') + X(i).toFixed(1) + ',' + Y(v).toFixed(1)).join(' ');
    const area = line + ` L${X(s.length - 1).toFixed(1)},${(T + ph).toFixed(1)} L${L},${(T + ph).toFixed(1)} Z`;

    const bands = [[80, 100, '#fbe6e6'], [60, 80, '#ffefd2'], [40, 60, '#fbf7dc'], [20, 40, '#e2f2e8'], [0, 20, '#e9f2f6']];
    const bandRect = bands.map(b =>
      `<rect x="${L}" y="${Y(b[1]).toFixed(1)}" width="${pw}" height="${(Y(b[0]) - Y(b[1])).toFixed(1)}" fill="${b[2]}" opacity="0.55"/>`).join('');
    const yTicks = [100, 80, 60, 40, 20, 0].map(t =>
      `<text x="${L - 7}" y="${(Y(t) + 3.5).toFixed(1)}" text-anchor="end" font-size="10" fill="#6e7681">${t}</text>`).join('');
    const xTicks = [[12, '2017'], [36, '2019'], [60, '2021'], [84, '2023'], [108, '2025']].map(p =>
      `<text x="${X(p[0]).toFixed(1)}" y="${H - 6}" text-anchor="middle" font-size="10" fill="#6e7681">${p[1]}</text>`).join('');

    // 最高 / 最低 / 当前 标注
    let iMax = 0, iMin = 0;
    s.forEach((v, i) => { if (v > s[iMax]) iMax = i; if (v < s[iMin]) iMin = i; });
    const cur = s[s.length - 1];
    const marks =
      `<circle cx="${X(iMax).toFixed(1)}" cy="${Y(s[iMax]).toFixed(1)}" r="3.5" fill="#ef4444"/>` +
      `<text x="${X(iMax).toFixed(1)}" y="${(Y(s[iMax]) - 8).toFixed(1)}" text-anchor="middle" font-size="10.5" fill="#ef4444">${s[iMax].toFixed(2)}° 最高</text>` +
      `<circle cx="${X(iMin).toFixed(1)}" cy="${Y(s[iMin]).toFixed(1)}" r="3.5" fill="#3b82f6"/>` +
      `<text x="${X(iMin).toFixed(1)}" y="${(Y(s[iMin]) + 15).toFixed(1)}" text-anchor="middle" font-size="10.5" fill="#3b82f6">${s[iMin].toFixed(2)}° 最低</text>` +
      `<circle cx="${X(s.length - 1).toFixed(1)}" cy="${Y(cur).toFixed(1)}" r="4.5" fill="${m.color}" stroke="#fff" stroke-width="1.5"/>` +
      `<text x="${(X(s.length - 1) + 9).toFixed(1)}" y="${(Y(cur) + 3.5).toFixed(1)}" font-size="11" font-weight="600" fill="${m.color}">${cur.toFixed(2)}°</text>`;

    return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(m.name)}十年温度示意走势">
  <defs>
    <linearGradient id="mt-area-${m.id}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#ef6a3d" stop-opacity="0.34"/>
      <stop offset="55%" stop-color="#e8c65a" stop-opacity="0.18"/>
      <stop offset="100%" stop-color="#17a398" stop-opacity="0.20"/>
    </linearGradient>
    <linearGradient id="mt-line-${m.id}" x1="0" y1="1" x2="0" y2="0">
      <stop offset="0%" stop-color="#17a398"/>
      <stop offset="50%" stop-color="#e8c65a"/>
      <stop offset="100%" stop-color="#ef6a3d"/>
    </linearGradient>
  </defs>
  ${bandRect}
  <line x1="${L}" y1="${Y(50).toFixed(1)}" x2="${L + pw}" y2="${Y(50).toFixed(1)}" stroke="#ef4444" stroke-width="1" stroke-dasharray="5 4" opacity="0.75"/>
  <line x1="${L}" y1="${Y(30).toFixed(1)}" x2="${L + pw}" y2="${Y(30).toFixed(1)}" stroke="#3b82f6" stroke-width="1" stroke-dasharray="5 4" opacity="0.75"/>
  <path d="${area}" fill="url(#mt-area-${m.id})"/>
  <path d="${line}" fill="none" stroke="url(#mt-line-${m.id})" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
  ${yTicks}${xTicks}${marks}
</svg>`;
  }

  /* ---------- 各区块渲染 ---------- */
  function renderLegend(method) {
    const th = method.thresholds || [];
    const items = th.map(t => {
      const cls = t.side === 'buy' ? 'buy' : 'sell';
      return `<span class="temp-lg-item ${cls}"><span class="temp-lg-bullet" style="background:${cls === 'buy' ? '#ef4444' : '#3b82f6'}"></span>${esc(t.label)}</span>`;
    }).join('');
    const caveats = (method.caveats || []).map(c => `<span class="temp-lg-item caveat">${esc(c)}</span>`).join('');
    $('tempLegend').innerHTML = items + caveats;
  }

  function renderMethod(method) {
    const ul = (arr) => (arr || []).map(x => `<li>${esc(x)}</li>`).join('');
    const rules = (method.rules || []).map(x => `<li>${esc(x)}</li>`).join('');
    const ver = (DATA && DATA.verification) || {};
    const verNote = ver.display_note
      ? `<div style="color:#f59e0b;margin-top:6px;">⚠️ ${esc(ver.display_note)}</div>`
      : '';
    $('tempMethodPanel').innerHTML = `
      <b>${esc(method.name)}</b>
      <span class="temp-formula">${esc(method.formula)}</span>
      <div>${esc(method.formula_note)}</div>
      <ul>
        <li><b>A股标的池：</b>${esc(method.universe_a)}</li>
        <li><b>港股 / 美股：</b>${esc(method.universe_other)}</li>
        <li><b>滚动窗口：</b>${esc(method.window)}</li>
        <li><b>取值范围：</b>${esc(method.range)}</li>
        <li><b>分档参考：</b>${esc(method.extra)}</li>
        <li><b>来源：</b>${esc(method.reference)}</li>
      </ul>
      ${rules ? `<div style="margin-top:6px;"><b>编制硬规则（技能定版）：</b></div><ul>${rules}</ul>` : ''}
      <div style="color:#f59e0b;">⚠️ ${esc((DATA.method && DATA.method.source_note) || '')}</div>
      ${verNote}`;
  }

  function renderHistory(idx) {
    const m = DATA.markets[idx];
    const h = m.history || {};
    const box = $('tempHistory');
    box.style.setProperty('--hist-bar', m.bar);
    box.classList.add('open');
    const W = Math.max(320, Math.round(box.clientWidth - 32));
    box.innerHTML = `
      <div class="temp-hist-head">
        <div class="temp-hist-title">${esc(m.short)} 十年温度走势</div>
        <div class="temp-hist-range">${esc(h.start || '')} — ${esc(h.end || '')} ｜ 示意形态</div>
      </div>
      <div class="temp-hist-stats">
        <span>最高 <b class="hi">${Number(h.high || 0).toFixed(2)}°</b> ${esc(h.high_date || '')}</span>
        <span>最低 <b class="lo">${Number(h.low || 0).toFixed(2)}°</b> ${esc(h.low_date || '')}</span>
        <span>均值 <b>${Number(h.mean || 0).toFixed(2)}°</b></span>
        <span>≥50° <b>${h.ge50 != null ? h.ge50 : '--'}</b> 期</span>
        <span>&lt;30° <b>${h.lt30 != null ? h.lt30 : '--'}</b> 期</span>
      </div>
      <div class="temp-hist-chart">${historySvg(m, W)}</div>
      <div class="temp-hist-legend">
        <span><i style="border-color:#ef4444"></i>50° 卖出线</span>
        <span><i style="border-color:#3b82f6"></i>30° 买入线</span>
      </div>
      <div class="temp-hist-note">${esc(h.note || '')} ${esc(DATA.series_note || '')}</div>`;
  }

  function closeHistory() {
    const box = $('tempHistory');
    box.classList.remove('open');
    box.innerHTML = '';
  }

  /* ---------- 动画 ---------- */
  function setLiquid(col, v) {
    const y = yOf(v);
    col.setAttribute('y', y.toFixed(2));
    col.setAttribute('height', Math.max(0, G.bottom - y).toFixed(2));
  }

  function animateAll() {
    const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const dur = reduce ? 0 : 1250;
    document.querySelectorAll('#tempGrid .temp-card').forEach((card, i) => {
      const m = DATA.markets[i];
      const num = card.querySelector('.temp-num');
      const col = card.querySelector('.temp-liquid-col');
      if (!m || !num || !col) return;
      if (!dur) { num.textContent = m.value.toFixed(2); setLiquid(col, m.value); return; }
      let start = null;
      const step = ts => {
        if (start === null) start = ts;
        const p = Math.min(1, (ts - start) / (dur + i * 110));
        const e = 1 - Math.pow(1 - p, 3);
        num.textContent = (m.value * e).toFixed(2);
        setLiquid(col, m.value * e);
        if (p < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    });
  }

  /* ---------- 交互 ---------- */
  function attach() {
    const cards = Array.from(document.querySelectorAll('#tempGrid .temp-card'));
    const toggle = idx => {
      if (activeIdx === idx) {
        cards[idx].classList.remove('is-active');
        cards[idx].setAttribute('aria-expanded', 'false');
        cards[idx].querySelector('.temp-card-hint').textContent = '点击查看十年温度走势 ›';
        closeHistory();
        activeIdx = -1;
        return;
      }
      cards.forEach((c, i) => {
        c.classList.toggle('is-active', i === idx);
        c.setAttribute('aria-expanded', i === idx ? 'true' : 'false');
        c.querySelector('.temp-card-hint').textContent = i === idx ? '点击收起走势 ‹' : '点击查看十年温度走势 ›';
      });
      activeIdx = idx;
      renderHistory(idx);
    };
    cards.forEach((c, i) => {
      c.addEventListener('click', () => toggle(i));
      c.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(i); }
      });
    });

    const btn = $('tempMethodBtn');
    const panel = $('tempMethodPanel');
    if (btn && panel) {
      btn.addEventListener('click', () => {
        const open = panel.classList.toggle('open');
        btn.setAttribute('aria-expanded', open ? 'true' : 'false');
        btn.textContent = open ? '收起口径' : '计算口径';
      });
    }

    // 容器宽度变化时重绘走势图（保持展开状态）；只注册一次，避免自动同步后监听器累积
    if (!resizeBound) {
      resizeBound = true;
      let resizeTimer = null;
      window.addEventListener('resize', () => {
        if (activeIdx < 0) return;
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => renderHistory(activeIdx), 160);
      });
    }
  }

  /* ---------- 渲染（可重复调用：首次加载与自动同步共用同一入口） ---------- */
  function applyData(d) {
    DATA = validData(d) ? d : FALLBACK;
    lastFingerprint = fingerprint(DATA);
    lastProbeKey = probeKey(DATA);
    const root = $('marketTemperature');
    const degraded = !!(DATA && DATA.degraded);
    const asOf = DATA.data_as_of || DATA.update_time || '';

    // 文案全部由数据文件驱动，不再硬编码任何取数通道名称
    const upd = $('tempUpdateTime');
    if (upd) upd.textContent = degraded
      ? '离线降级 · 数据文件未加载'
      : labelOf(DATA) + ' · ' + (asOf || '--');
    const badge = $('tempBadge');
    if (badge) {
      badge.textContent = degraded ? '数据未加载 · 离线降级'
        : (DATA.update_time || '--') + ' 自动同步';
      badge.classList.toggle('is-degraded', degraded);
    }
    renderFreshness(root, asOf, degraded);

    const keepIdx = activeIdx;
    $('tempGrid').innerHTML = DATA.markets.map(cardHtml).join('');
    renderLegend(DATA.method || {});
    renderMethod(DATA.method || {});
    const dis = $('tempDisclaimer');
    if (dis) dis.textContent = degraded
      ? '注意：当前为离线降级占位内容，所有数值与口径说明均不代表最新数据。'
      : '⚠️ ' + (DATA.disclaimer || '') + ' ' + (DATA.data_note || '');
    attach();

    // 数据变化后恢复走势图展开状态，保持原有交互体验
    if (keepIdx >= 0 && keepIdx < DATA.markets.length) {
      activeIdx = keepIdx;
      const cards = Array.from(document.querySelectorAll('#tempGrid .temp-card'));
      const card = cards[keepIdx];
      if (card) {
        card.classList.add('is-active');
        card.setAttribute('aria-expanded', 'true');
        const hint = card.querySelector('.temp-card-hint');
        if (hint) hint.textContent = '点击收起走势 ‹';
        renderHistory(keepIdx);
      }
    } else {
      activeIdx = -1;
      closeHistory();
    }
    animateAll();
  }

  /* ---------- 自动同步：定时 / 可见性 / 网络恢复 / 手动触发 ---------- */
  function syncLatest(force) {
    if (syncing) return Promise.resolve(false);
    syncing = true;
    setSyncStatus('同步中…');
    // 包一层 Promise，确保 pickData() 的同步异常也进入 catch 并复位 syncing。
    return Promise.resolve().then(() => pickData()).then(d => {
      syncing = false;
      lastSyncAt = Date.now();
      if (!validData(d)) {
        setSyncStatus(DATA ? '同步失败 · 沿用已加载数据' : '数据文件加载失败');
        return false;
      }
      // 主源 CDN 可能短暂滞后于同源备源：禁止数据倒退（手动刷新同样不绕过）。
      // force 仅用于跳过「指纹相同」判断，不再允许把旧备源盖回新数据。
      if (DATA && !DATA.degraded && asOfKey(d) < asOfKey(DATA)) {
        setSyncStatus('已是最新数据');
        return false;
      }
      if (!force && fingerprint(d) === lastFingerprint) {
        // 发布值未变但诊断探针已更新：只同步状态文案，不重绘卡片。
        if (probeKey(d) !== lastProbeKey) {
          lastProbeKey = probeKey(d);
          setSyncStatus('已同步最新数据 · 探针 ' +
            ((d.price_percentile_probe && d.price_percentile_probe.date) || ''));
        } else {
          setSyncStatus('已是最新数据');
        }
        return false;
      }
      applyData(d);
      setSyncStatus('已同步最新数据');
      return true;
    }).catch(() => {
      syncing = false;
      setSyncStatus(DATA ? '同步失败 · 沿用已加载数据' : '数据文件加载失败');
      return false;
    });
  }

  function scheduleAutoSync() {
    injectRefreshButton();
    if (SYNC.intervalMinutes > 0) {
      setInterval(() => syncLatest(false), Math.max(1, SYNC.intervalMinutes) * 60000);
    }
    if (SYNC.onVisibility) {
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && Date.now() - lastSyncAt > 60000) {
          syncLatest(false);
        }
      });
    }
    if (SYNC.onOnline) window.addEventListener('online', () => syncLatest(false));
    if (SYNC.onPageshow) window.addEventListener('pageshow', () => syncLatest(false));
  }

  /* ---------- 启动 ---------- */
  function boot() {
    if (!$('marketTemperature')) return;
    loadSyncConfig().then(() => pickData()).then(d => {
      applyData(d);
      lastSyncAt = Date.now();
      setSyncStatus(DATA.degraded ? '数据文件加载失败 · 离线降级' : '已加载最新数据');
      scheduleAutoSync();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
