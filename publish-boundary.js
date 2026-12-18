/* ============================================================
   发布分界共享工具 · publish-boundary.js
   全站唯一口径：解析「发布日 → 首个交易日分界点」，并生成统一的
   ECharts 分界标记 / 发布后段叠加线 / 说明文案 / 数据指纹。
   index.html 与 ratio-signal.js 共用，保证各策略视觉样式一致。
   零外部依赖，挂到 window.PB。
   ============================================================ */
(function () {
  'use strict';

  var DEFAULTS = {
    backtest: { label: '回测走势', line_width: 1.8, opacity: 0.9 },
    live: { label: '发布后真实走势', color: '#d4af37', line_width: 2.8, type: 'solid' },
    marker: { color: '#d4af37', type: 'dashed', width: 1.6 },
    area: 'rgba(212,175,55,0.07)'
  };

  var CFG = null;
  var V = DEFAULTS;

  function configure(cfg) {
    CFG = cfg || {};
    var v = CFG.visual || {};
    V = {
      backtest: Object.assign({}, DEFAULTS.backtest, v.backtest),
      live: Object.assign({}, DEFAULTS.live, v.live),
      marker: Object.assign({}, DEFAULTS.marker, v.marker),
      area: v.area || DEFAULTS.area
    };
    return V;
  }

  function visual() { return V; }

  function siteDate() {
    return (CFG && CFG.site_launch && CFG.site_launch.date)
      || (CFG && CFG.default_published_at) || '2026-11-30';
  }

  /** 策略发布日期（YYYY-MM-DD），未登记则回退到站点发布日。 */
  function publishedDate(stype) {
    var e = CFG && CFG.strategies && CFG.strategies[stype];
    return (e && e.published_at) || (CFG && CFG.default_published_at) || siteDate();
  }

  function publishedAt(stype) {
    var e = CFG && CFG.strategies && CFG.strategies[stype];
    return (e && e.published_at) || (CFG && CFG.site_launch && CFG.site_launch.published_at) || publishedDate(stype);
  }

  /** 分界点索引 = dates 中首个 >= published_at 的交易日；无则返回 -1。 */
  function indexFor(dates, stype) {
    if (!dates || !dates.length) return -1;
    var cut = publishedDate(stype);
    for (var i = 0; i < dates.length; i++) {
      if (String(dates[i]).slice(0, 10) >= cut) return i;
    }
    return -1;
  }

  /** 边界信息：发布日、实际分界交易日、发布后交易日数。 */
  function boundaryInfo(dates, stype) {
    var i = indexFor(dates, stype);
    return {
      published_at: publishedAt(stype),
      published_date: publishedDate(stype),
      index: i,
      date: i >= 0 ? dates[i] : null,
      live_days: i >= 0 ? dates.length - i : 0
    };
  }

  function label(stype) { return '发布 ' + publishedDate(stype); }

  /** 说明文案（含准确边界日期），全站统一措辞。 */
  function note(stype, dates) {
    var b = boundaryInfo(dates, stype);
    if (b.index < 0) {
      return '📌 发布分界：' + b.published_date + '（该策略净值尚未覆盖发布后区间，整段为回测走势）';
    }
    return '📌 回测 / 发布后分界：<b>' + b.date + '</b>（发布于 ' + b.published_at +
      '）｜左侧<b>回测走势</b>（策略原色细线），右侧<b>' + V.live.label +
      '</b>（统一金色加粗实线，共 ' + b.live_days + ' 个交易日）｜分界为金色虚线，发布后区间带淡金底纹';
  }

  /** ECharts 分界竖线（类别轴用 xAxis: 实际交易日，避免非交易日错位）。 */
  function markLine(dates, stype, opts) {
    var i = indexFor(dates, stype);
    if (i < 0) return null;
    opts = opts || {};
    return {
      silent: true,
      symbol: 'none',
      animation: false,
      lineStyle: { color: V.marker.color, type: V.marker.type, width: V.marker.width },
      label: {
        show: opts.hideLabel !== true,
        formatter: opts.label || label(stype),
        color: V.marker.color,
        fontSize: opts.fontSize || 10,
        position: 'insideEndTop',
        backgroundColor: 'rgba(13,17,23,0.72)',
        padding: [2, 4],
        borderRadius: 3
      },
      data: [{ xAxis: dates[i] }]
    };
  }

  /** 发布后区间底纹。 */
  function markArea(dates, stype) {
    var i = indexFor(dates, stype);
    if (i < 0 || i >= dates.length - 1) return null;
    return {
      silent: true,
      animation: false,
      itemStyle: { color: V.area },
      data: [[{ xAxis: dates[i] }, { xAxis: dates[dates.length - 1] }]]
    };
  }

  /** 只加标记（用于多策略共图，避免重复竖线/底纹）。 */
  function markers(dates, stype, opts) {
    var ml = markLine(dates, stype, opts), ma = markArea(dates, stype);
    return { markLine: ml, markArea: ma };
  }

  /** 发布后段叠加线：分界点之前留 null，之后用原值，保持 x 轴严格对齐。 */
  function liveSeries(dates, values, stype, opts) {
    var i = indexFor(dates, stype);
    if (i < 0) return null;
    opts = opts || {};
    return {
      name: opts.name || V.live.label,
      type: 'line',
      smooth: false,
      symbol: 'none',
      connectNulls: false,
      z: 6,
      data: values.map(function (v, k) { return k >= i ? v : null; }),
      color: V.live.color,
      itemStyle: { color: V.live.color },
      lineStyle: { color: V.live.color, width: V.live.line_width, type: V.live.type },
      emphasis: { focus: 'series' },
      xAxisIndex: opts.xAxisIndex || 0,
      yAxisIndex: opts.yAxisIndex || 0
    };
  }

  /**
   * 单策略净值图统一装配：
   *   给主 series 附 markLine/markArea，并返回发布后段叠加线（可能为 null）。
   *   注意不要用 trimLeadingNulls 处理叠加线，否则会裁掉分界前的 null 造成错位。
   */
  function decorate(main, dates, values, stype, opts) {
    var m = markers(dates, stype, opts);
    if (m.markLine) main.markLine = m.markLine;
    if (m.markArea) main.markArea = m.markArea;
    return liveSeries(dates, values, stype, opts);
  }

  function legendNames() { return [V.live.label]; }

  /** 数据指纹：用于自动刷新时判断是否需要重绘（避免无谓动画与实例堆积）。 */
  function fingerprint(parts) {
    return (parts || []).map(function (x) {
      return (x === null || x === undefined) ? '-' : String(x);
    }).join('|');
  }

  window.PB = {
    configure: configure,
    visual: visual,
    siteDate: siteDate,
    publishedDate: publishedDate,
    publishedAt: publishedAt,
    indexFor: indexFor,
    boundaryInfo: boundaryInfo,
    label: label,
    note: note,
    markLine: markLine,
    markArea: markArea,
    markers: markers,
    liveSeries: liveSeries,
    decorate: decorate,
    legendNames: legendNames,
    fingerprint: fingerprint
  };
})();
