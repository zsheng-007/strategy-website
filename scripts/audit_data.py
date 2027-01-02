#!/usr/bin/env python3
"""策略数据 / 时间点 / 图表一致性审计（零依赖，纯标准库）。

用法：
  python scripts/audit_data.py            # 报告
  python scripts/audit_data.py --strict  # 有问题时返回非零退出码（供 CI 用）

校验基线见 scripts/metrics_from_nav.py：所有指标必须由 nav 反算。
"""
import json
import os
import re
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from metrics_from_nav import compute_from_nav  # noqa: E402

STRICT = '--strict' in sys.argv
ISSUES, WARNINGS, OKS = [], [], []


def issue(c, m): ISSUES.append((c, m))
def warn(c, m): WARNINGS.append((c, m))
def ok(m): OKS.append(m)


def load(p):
    with open(os.path.join(ROOT, p), encoding='utf-8') as f:
        return json.load(f)


def stdev(xs, ddof=1):
    import math
    if len(xs) <= ddof:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - ddof))


def geom_annual(total, days):
    if days <= 0 or total <= -1:
        return None
    return (1 + total) ** (252.0 / days) - 1


def window_return(vals, wdays):
    n = len(vals)
    need = wdays + 1
    if n < need:
        if wdays == 1 and n >= 2:
            start = n - 2
        else:
            return None
    else:
        start = n - need
    seg = vals[start:]
    return seg[-1] / seg[0] - 1, len(seg) - 1, start


WINDOWS = [('d1', 1), ('w1', 5), ('m1', 21), ('q1', 63), ('y1', 252), ('y3', 756)]


def check_strategy(key, d):
    tag = f'[{key}]'
    nav = d.get('nav') or []
    m = d.get('metrics') or {}
    if not nav:
        issue('NAV_EMPTY', f'{tag} nav 为空'); return None
    dates = [x['date'] for x in nav]
    vals = [float(x['nav']) for x in nav]
    if dates != sorted(dates): issue('NAV_ORDER', f'{tag} nav 日期非升序')
    if len(set(dates)) != len(dates): issue('NAV_DUP', f'{tag} nav 日期重复')
    if any(v <= 0 for v in vals): issue('NAV_VALUE', f'{tag} nav 存在非正值')
    if abs(vals[0] - 1.0) > 1e-6: issue('NAV_BASE', f'{tag} nav 首值 {vals[0]} != 1.0')

    exp = compute_from_nav(vals, dates, m.get('name', key), key)
    for f in ('total_return', 'annual_return', 'max_drawdown', 'sharpe',
              'calmar', 'win_rate', 'volatility', 'trading_days',
              'sample_days', 'start_date', 'end_date'):
        if m.get(f) != exp.get(f):
            issue('METRIC_MISMATCH', f'{tag} {f}: JSON={m.get(f)} 由nav反算={exp.get(f)}')
    if m.get('trading_days') != len(vals) - 1:
        issue('DAYS', f"{tag} trading_days={m.get('trading_days')} 应为 len(nav)-1={len(vals)-1}")
    if 'max_drawdraw' in m:
        issue('TYPO_FIELD', f'{tag} 残留拼写错误字段 max_drawdraw')
    if not d.get('metrics_basis'):
        warn('NO_BASIS', f'{tag} 缺 metrics_basis 说明')
    ok(f'{tag} 指标与 nav 完全一致（{len(vals)}点 / {len(vals)-1}收益，'
       f'总收益{exp["total_return"]}%，年化{exp["annual_return"]}%）')

    # 持仓时间点
    hs = d.get('holdings') or []
    if hs:
        hd = [h['date'] for h in hs]
        if not (hd == sorted(hd) or hd == sorted(hd, reverse=True)):
            issue('HOLDINGS_ORDER', f'{tag} holdings 乱序')
        out = [x for x in hd if x < dates[0] or x > dates[-1]]
        if out:
            issue('HOLDINGS_RANGE', f'{tag} holdings 有 {len(out)} 条日期超出净值区间')
    ch = d.get('current_holding') or {}
    if ch.get('date') != dates[-1]:
        issue('CURRENT_DATE',
              f"{tag} current_holding.date={ch.get('date')} != nav 末日 {dates[-1]}")
    weights = [k for k in ch if k not in
               ('date', 'note', 'rebalance_date', 'signal_date', 'action',
                'etf', 'etf2', 'from', 'score', 'weight')]
    if not weights:
        issue('CURRENT_EMPTY', f'{tag} current_holding 无权重且未写现金')
    sd = d.get('switch_dates') or []
    bad = [x for x in sd if x < dates[0] or x > dates[-1]]
    if bad:
        issue('SWITCH_RANGE', f'{tag} switch_dates 越界 {bad[:3]}')
    ok(f'{tag} 持仓时点对齐（current_holding={ch.get("date")}，holdings {len(hs)} 条）')
    return dates, vals, exp


def main():
    print('=' * 72)
    print('策略数据 / 时间点 / 图表一致性审计')
    print('=' * 72)
    keys = sorted(f[:-5] for f in os.listdir(os.path.join(DATA, 'strategies'))
                  if f.endswith('.json'))
    infos = {}
    for k in keys:
        r = check_strategy(k, load(f'data/strategies/{k}.json'))
        if r: infos[k] = r

    # ---- summary ----
    print('\n---- summary ----')
    s = load('data/summary.json')
    all_dates = sorted({x for _d, v, _e in infos.values() for x in _d})
    if s.get('strategy_count') != len(infos):
        issue('SUMMARY_COUNT', f"strategy_count={s.get('strategy_count')} != 策略文件数 {len(infos)}")
    if len(s.get('strategies') or []) != len(infos):
        issue('SUMMARY_LIST', f"summary.strategies {len(s.get('strategies') or [])} 条 != {len(infos)}")
    by_type = {x.get('strategy_type'): x for x in s.get('strategies', [])}
    for k, (_d, _v, e) in infos.items():
        rec = by_type.get(k)
        if not rec:
            issue('SUMMARY_MISSING', f'summary 未登记 {k}')
            continue
        for f in ('total_return', 'annual_return', 'max_drawdown', 'sharpe'):
            if rec.get(f) != e.get(f):
                issue('SUMMARY_METRIC', f'[summary.{k}] {f}={rec.get(f)} vs nav {e.get(f)}')
    dr = s.get('data_range') or {}
    if dr.get('start') != all_dates[0] or dr.get('end') != all_dates[-1]:
        issue('SUMMARY_RANGE',
              f"data_range={dr.get('start')}~{dr.get('end')} != 全部策略 {all_dates[0]}~{all_dates[-1]}")
    bm = s.get('benchmarks') or {}
    if '000922' in bm and bm['000922'].get('name') != '中证红利':
        issue('BENCH_NAME', f"summary.benchmarks.000922.name={bm['000922'].get('name')} 应为中证红利")
    ok(f'summary: {len(infos)} 策略 / 区间 {all_dates[0]}~{all_dates[-1]} / 基准 000922={bm.get("000922", {}).get("name")}')

    # ---- returns_matrix ----
    print('\n---- returns_matrix ----')
    rm = load('data/returns_matrix.json')
    rm_by = {x['strategy_type']: x for x in rm.get('strategies', [])}
    for k, (dates, vals, exp) in infos.items():
        r = rm_by.get(k)
        if not r:
            issue('MATRIX_MISSING', f'矩阵缺 {k}'); continue
        if r.get('data_start') != dates[0] or r.get('data_end') != dates[-1]:
            issue('MATRIX_RANGE', f'[matrix.{k}] 区间与 nav 不符')
        bt = r.get('backtest') or {}
        if bt.get('total_return') != exp['total_return']:
            issue('MATRIX_BT_TOTAL', f"[matrix.{k}] backtest.total={bt.get('total_return')} vs {exp['total_return']}")
        if bt.get('annual_return') != exp['annual_return']:
            issue('MATRIX_BT_ANNUAL', f"[matrix.{k}] backtest.annual={bt.get('annual_return')} vs {exp['annual_return']}")
        if bt.get('trading_days') != exp['trading_days']:
            issue('MATRIX_BT_DAYS', f"[matrix.{k}] backtest.days={bt.get('trading_days')} vs {exp['trading_days']}")
        for wk, wdays in WINDOWS:
            w = (r.get('windows') or {}).get(wk) or {}
            exp_w = window_return(vals, wdays)
            if exp_w is None:
                if w.get('sufficient'):
                    issue('MATRIX_WINDOW', f'[matrix.{k}.{wk}] 数据不足却标 sufficient')
                continue
            tot, actual, _ = exp_w
            if not w.get('sufficient') or abs(float(w.get('total_return', 0)) - tot * 100) > 0.011:
                issue('MATRIX_WINDOW', f"[matrix.{k}.{wk}] total={w.get('total_return')} vs nav {tot*100:.2f}")
            if w.get('trading_days') != actual:
                issue('MATRIX_WINDOW_DAYS', f'[matrix.{k}.{wk}] days={w.get("trading_days")} vs {actual}')
    latest = max(date.fromisoformat(x['data_end']) for x in rm['strategies'])
    if rm.get('latest_data_date') != latest.isoformat():
        issue('MATRIX_LATEST', f"latest_data_date={rm.get('latest_data_date')} 应为 {latest}")
    for x in rm['strategies']:
        gap = (latest - date.fromisoformat(x['data_end'])).days
        if x.get('stale_days') != gap or x.get('stale') != (gap > 5):
            issue('MATRIX_STALE', f"[matrix.{x['strategy_type']}] stale 标注与截止日不符")
    ok(f'returns_matrix: {len(rm_by)} 策略 × 6 窗口全部由 nav 校验通过；最新日 {latest}')

    # ---- 策略注册表（在架 / 下架 / 待淘汰）----
    print('\n---- 策略注册表 ----')
    reg_path = os.path.join(DATA, 'strategy_registry.json')
    if os.path.exists(reg_path):
        reg = load('data/strategy_registry.json')
        regs = reg.get('strategies') or {}
        allowed_status = ('active', 'retired')
        allowed_watch = ('pending_retirement',)
        for k, r in regs.items():
            if k not in infos:
                issue('REGISTRY_UNKNOWN', f'[registry.{k}] 登记了不存在的策略')
            st = r.get('status')
            if st not in allowed_status:
                issue('REGISTRY_STATUS', f'[registry.{k}] status={st} 不在允许值 {allowed_status}')
            ws = r.get('watch_status')
            if ws is not None and ws not in allowed_watch:
                issue('REGISTRY_WATCH', f'[registry.{k}] watch_status={ws} 不在允许值 {allowed_watch}')
            if ws == 'pending_retirement' and st != 'active':
                issue('REGISTRY_WATCH', f'[registry.{k}] 待淘汰标记只能用于 status=active 的在架策略（当前 {st}）')
            if ws == 'pending_retirement' and not r.get('reason'):
                issue('REGISTRY_WATCH', f'[registry.{k}] 待淘汰标记缺少 reason 判定依据')
        active_n = sum(1 for k in infos if (regs.get(k) or {}).get('status', 'active') != 'retired')
        pending = [k for k, r in regs.items() if r.get('watch_status') == 'pending_retirement']
        min_active = (reg.get('policy') or {}).get('min_active')
        if isinstance(min_active, int) and active_n < min_active:
            warn('REGISTRY_MIN_ACTIVE', f'在架策略 {active_n} 个，低于 policy.min_active={min_active}')
        ok(f'策略注册表: 登记 {len(regs)} 个 / 在架 {active_n} 个 / 待淘汰 {len(pending)} 个'
           + (f'（{", ".join(pending)}）' if pending else ''))
    else:
        warn('REGISTRY_MISSING', '缺 data/strategy_registry.json（前端降级为全部启用）')

    # ---- 基准文件与图表日期对齐 ----
    print('\n---- 基准与图表对齐 ----')
    html = open(os.path.join(ROOT, 'index.html'), encoding='utf-8').read()
    bench_files = {'csi_dividend': '中证红利', 'sp500': '标普500'}
    bench = {}
    for key, want_name in bench_files.items():
        p = f'data/benchmarks/{key}.json'
        if not os.path.exists(os.path.join(ROOT, p)):
            issue('BENCH_FILE', f'缺基准文件 {p}'); continue
        j = load(p)
        bench[key] = j
        bd = [x['date'] for x in j['nav']]
        if j.get('name') != want_name:
            issue('BENCH_NAME', f'[{key}] name={j.get("name")} 应为 {want_name}')
        if bd != sorted(bd): issue('BENCH_ORDER', f'[{key}] 日期非升序')
        if abs(float(j['nav'][0]['nav']) - 1.0) > 1e-6:
            issue('BENCH_BASE', f'[{key}] 首值非 1.0')
        ok(f'[{key}] {j.get("name")} {j.get("code")} {len(bd)}点 {bd[0]}~{bd[-1]}')
        if key == 'sp500':
            if not j.get('calendar'):
                warn('BENCH_CALENDAR', 'sp500 未标注「按A股交易日历前值填充」的口径')
            else:
                ok(f'[{key}] 日历口径已标注: {j.get("calendar")}')
    for k, (dates, _vals, _e) in infos.items():
        sset = set(dates)
        for b, j in bench.items():
            bset = {x['date'] for x in j['nav']}
            common = len(sset & bset)
            if common < len(dates) * 0.98:
                issue('BENCH_CALENDAR', f'[{k}] 与 {b} 共同日期 {common}/{len(dates)}，按日期对齐会大面积断点')
            else:
                ok(f'[{k}] ↔ {b} 按日期可对齐 {common}/{len(dates)}')
    # 前端静态检查
    if re.search(r'bmNavs\.map', html):
        issue('CHART_INDEX_MAP', '详情图仍用基准切片数组按索引映射（会错位）')
    if 'hs[0]' in html:
        issue('CHART_HOLDING_FALLBACK', '持仓回退仍用 holdings[0]（升序时取到最旧）')
    if re.search(r'navMap\[firstStrategyDate\]\s*\|\|\s*bm\.nav\[0\]', html):
        issue('CHART_BENCH_FALLBACK', '对比图基准归一化仍回退到 2016 全历史首值')
    if 'benchmarkSeries(bm, dates)' not in html:
        issue('CHART_NO_ALIGN', '未找到按日期对齐函数 benchmarkSeries 的调用')
    if '中证A500' in html and '误标' not in html:
        issue('CHART_LABEL', '页面仍有未说明的「中证A500」标签')
    if 'a500.json' in html or "'a500'" in html:
        issue('CHART_OLD_KEY', '页面仍引用旧基准键 a500')
    ok('前端图表：按日期对齐 / 排序 / 空仓显示 / 基准命名静态检查')

    # ---- 输出 ----
    print('\n' + '=' * 72)
    print(f'通过项 {len(OKS)} ｜ 警告 {len(WARNINGS)} ｜ 问题 {len(ISSUES)}')
    print('=' * 72)
    for c, m in WARNINGS: print(f'  W {c}: {m}')
    for c, m in ISSUES: print(f'  X {c}: {m}')
    for o in OKS: print('  . ' + o)
    if STRICT and ISSUES:
        sys.exit(1)


if __name__ == '__main__':
    main()
