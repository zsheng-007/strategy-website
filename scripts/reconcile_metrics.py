#!/usr/bin/env python3
"""数据一致性修复器（幂等，可反复运行）。

用法：
  python scripts/reconcile_metrics.py            # 打印将发生的变更
  python scripts/reconcile_metrics.py --write   # 写回 data/*.json

做三件事：
  1. 各策略 metrics 一律由 nav 反算（见 metrics_from_nav.py），清理错字段与空仓假持仓
  2. returns_matrix.json 由 nav 重建（窗口收益、全样本回测、数据截止与陈旧标注）
  3. summary.json 登记全部策略、修正数据区间与基准命名

日更脚本 update_daily.py 在末尾调用 run(write=True)，保证每次更新后自动对齐。
"""
import json
import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from metrics_from_nav import compute_from_nav, METRICS_BASIS  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, 'data')
SDIR = os.path.join(DATA, 'strategies')

WINDOWS = [
    ('d1', '近一日', 1), ('w1', '近一周', 5), ('m1', '近一月', 21),
    ('q1', '近一季', 63), ('y1', '近一年', 252), ('y3', '近三年', 756),
]

STRATEGY_ORDER = [
    'momentum', 'equal_weight', 'relative_strength', 'industry_rotation_v2',
    'no_industry', 'multi_asset', 'value_growth_rotation_2',
]


def jload(p):
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def jdump(p, obj, pretty=False):
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2 if pretty else None)
        f.write('\n')


def geom_annual(total, days):
    if days <= 0 or total <= -1:
        return None
    return (1 + total) ** (252.0 / days) - 1


def window_return(vals, wdays):
    n = len(vals)
    if n < 2:
        return None
    need = wdays + 1
    if n < need:
        if wdays == 1 and n >= 2:
            start = n - 2
        else:
            return None
    else:
        start = n - need
    seg = vals[start:]
    actual = len(seg) - 1
    return (seg[-1] / seg[0] - 1), actual, start


def build_matrix(strats, infos):
    out = {
        'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'windows': [{'key': k, 'name': n} for k, n, _ in WINDOWS],
        'strategies': [],
    }
    for key in STRATEGY_ORDER:
        d = strats[key]
        vals, dates = infos[key]
        m = d['metrics']
        n = len(vals) - 1
        full_total = vals[-1] / vals[0] - 1
        full_annual = geom_annual(full_total, n)
        backtest = {
            'total_return': round(full_total * 100, 2),
            'annual_return': round((full_annual or 0) * 100, 2),
            'start_date': dates[0],
            'end_date': dates[-1],
            'trading_days': n,
            'max_drawdown': m['max_drawdown'],
            'sharpe': m['sharpe'],
        }
        windows = {}
        for wkey, _wname, wdays in WINDOWS:
            r = window_return(vals, wdays)
            if r is None:
                windows[wkey] = {'total_return': None, 'annual_return': None,
                                 'trading_days': 0, 'sufficient': False,
                                 'start_date': None, 'end_date': None}
                continue
            total, actual, start = r
            annual = geom_annual(total, actual) if actual >= 20 else None
            windows[wkey] = {
                'total_return': round(total * 100, 2),
                'annual_return': round(annual * 100, 2) if annual is not None else None,
                'trading_days': actual,
                'start_date': dates[start],
                'end_date': dates[-1],
                'sufficient': True,
            }
        out['strategies'].append({
            'strategy_type': key,
            'name': m['name'],
            'data_start': dates[0],
            'data_end': dates[-1],
            'backtest': backtest,
            'windows': windows,
        })
    ends = [date.fromisoformat(s['data_end']) for s in out['strategies']]
    latest = max(ends)
    out['latest_data_date'] = latest.isoformat()
    out['latest_data_date_note'] = '全站最新净值日；各策略实际截止日见每行「数据截止」列'
    for s in out['strategies']:
        gap = (latest - date.fromisoformat(s['data_end'])).days
        s['stale_days'] = gap
        s['stale'] = gap > 5
    return out


CHANGES = []


def run(write=False):
    strats, infos = {}, {}
    for key in STRATEGY_ORDER:
        p = os.path.join(SDIR, key + '.json')
        if not os.path.exists(p):
            print(f'  ! 缺文件 {p}')
            continue
        d = jload(p)
        nav = d['nav']
        vals = [float(x['nav']) for x in nav]
        dates = [x['date'] for x in nav]
        # 保留非标准字段，剔除历史拼写错误字段
        extra = {k: v for k, v in (d.get('metrics') or {}).items()
                 if k not in ('name', 'total_return', 'annual_return', 'max_drawdown',
                              'sharpe', 'calmar', 'win_rate', 'volatility',
                              'start_date', 'end_date', 'trading_days',
                              'sample_days', 'strategy_type')}
        extra.pop('max_drawdraw', None)
        new = compute_from_nav(vals, dates, d.get('strategy_name', key), key, extra=extra)
        old = dict(d.get('metrics') or {})
        for k in ('total_return', 'annual_return', 'max_drawdown', 'sharpe',
                  'calmar', 'win_rate', 'volatility', 'trading_days'):
            if old.get(k) != new.get(k):
                CHANGES.append(f'{key}.{k}: {old.get(k)} -> {new.get(k)}')
        d['metrics'] = new
        d['metrics_basis'] = METRICS_BASIS

        # 当前持仓时间点对齐到净值末日
        ch = d.get('current_holding') or {}
        ch_date = ch.get('date')
        weights = {k: v for k, v in ch.items() if k != 'date'}
        if key == 'no_industry' and not weights:
            d['current_holding'] = {'date': dates[-1], '现金': 1.0}
            CHANGES.append('no_industry.current_holding: 空仓未写现金 -> 现金 1.0')
        if key == 'no_industry':
            d['position_note'] = (
                '末段净值自 2026-10-12 起连续 29 个交易日不变，确为空仓；'
                '事件流仅记录买入/切换、不记录清仓，故最后一笔事件仍显示建仓。'
                '数据截止 2026-11-19，日更恢复后会重算。')
        elif ch_date and ch_date != dates[-1]:
            d['current_holding'] = {'date': dates[-1], **weights}
            if key == 'industry_rotation_v2':
                d['current_holding']['rebalance_date'] = ch_date
                d['current_holding']['note'] = '月频调仓，持仓自上个调仓日延续至今'
            elif key == 'value_growth_rotation_2':
                d['current_holding']['signal_date'] = ch_date
                d['current_holding']['note'] = '最后一次信号日，T+1 起生效并延续至今'
            CHANGES.append(f'{key}.current_holding.date: {ch_date} -> {dates[-1]}')
        if 'max_drawdraw' in old:
            CHANGES.append(f'{key}: 删除拼写错误字段 max_drawdraw')

        strats[key], infos[key] = d, (vals, dates)
        if write:
            jdump(p, d)

    # ---- returns_matrix ----
    new_matrix = build_matrix(strats, infos)
    if write:
        jdump(os.path.join(DATA, 'returns_matrix.json'), new_matrix, pretty=True)

    # ---- summary ----
    sp = os.path.join(DATA, 'summary.json')
    summary = jload(sp) if os.path.exists(sp) else {}
    all_dates = sorted({x for _k, (_v, ds) in infos.items() for x in ds})
    summary['strategies'] = [dict(strats[k]['metrics']) for k in STRATEGY_ORDER if k in strats]
    summary['strategy_count'] = len(summary['strategies'])
    summary['data_range'] = {
        'start': all_dates[0],
        'end': all_dates[-1],
        'trading_days': len(all_dates),
        'note': '全部策略净值日期并集；各策略起点不同，见各自详情页',
    }
    summary['benchmark_note'] = (
        '偏股混合基金指数885001为Wind独家编制，免费数据源无法获取，改用标普500(us.INX)作为海外基准；'
        'A股基准原标注「中证A500(000922)」有误——000922 实为中证红利指数，'
        '中证A500 代码为 000510 且自 2024 年才有数据，故本站保留 000922 的真实数据并更名为中证红利。'
    )
    if isinstance(summary.get('benchmarks'), dict) and '000922' in summary['benchmarks']:
        b = summary['benchmarks']['000922']
        if b.get('name') != '中证红利':
            CHANGES.append(f"summary.benchmarks.000922.name: {b.get('name')} -> 中证红利")
        b['name'] = '中证红利'
        b['file'] = 'csi_dividend'
    summary['metrics_basis'] = METRICS_BASIS
    if write:
        jdump(sp, summary, pretty=True)

    # ---- 输出 ----
    print(f'策略数 {len(strats)}，指标变更 {len(CHANGES)} 处：')
    for c in CHANGES:
        print('  * ' + c)
    print(f'  * summary.data_range -> {summary["data_range"]["start"]} ~ '
          f'{summary["data_range"]["end"]} ({summary["data_range"]["trading_days"]}个交易日并集)')
    print(f'  * summary.strategy_count -> {summary["strategy_count"]}')
    print(f'  * returns_matrix.latest_data_date -> {new_matrix["latest_data_date"]}')
    print('  ' + ('已写回 data/*.json' if write else '仅预演（加 --write 写回）'))
    return strats, new_matrix, summary


if __name__ == '__main__':
    run('--write' in sys.argv)
