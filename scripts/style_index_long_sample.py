# -*- coding: utf-8 -*-
"""风格指数长样本验证：成长100 / 价值100 等权，周频 vs 季频再平衡。

背景（2026-12-05）
------------------
站内「等权再平衡」策略用的是 512040（价值ETF）+ 159259（成长ETF），
但两只 ETF 均成立于 2025-08，样本仅约 307 个交易日（1.2 年），
用这么短的样本去判断「周频好还是季频好」，统计上不可靠。

因此改用对应风格指数做长样本验证：
    成长100  980080.CNI
    价值100  980081.CNI
两者共同交易日 3148 个（2012-12-31 ~ 2026-12-04，约 12.5 年）。

本脚本只做验证，不写入 data/strategies/（不参与站内策略与审计），
输出 data/validation/style_index_long_sample.json。

数据来源：Wind Alice-MCP（get_index_kline），已落盘到 wind_cache/style_idx.json。
口径与站内一致：单边成本 0.1%，T+1 生效，无未来函数。

用法：
    python scripts/style_index_long_sample.py [--cache wind_cache/style_idx.json]
"""
import argparse
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from metrics_from_nav import compute_from_nav  # noqa: E402

TRANSACTION_COST = 0.001      # 单边 0.1%，与 backtest.py 一致
QUARTER_END_MONTHS = (3, 6, 9, 12)
REBALANCE_WEEKDAY = 4         # 周五

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load_prices(cache_path):
    """从 Wind 缓存读指数收盘价，返回按共同交易日对齐的 DataFrame。"""
    with open(cache_path, 'r', encoding='utf-8') as f:
        raw = json.load(f)
    series = {}
    for name, rows in raw.items():
        if not isinstance(rows, dict):
            continue
        series[name] = {d: float(v['close']) for d, v in rows.items()}
    if len(series) < 2:
        raise RuntimeError(f'缓存 {cache_path} 中可用的指数不足 2 个：{list(raw.keys())}')

    df = pd.DataFrame(series)
    df.index = pd.to_datetime(df.index)
    df = df.sort_index().dropna(how='any')   # 只保留共同交易日
    if len(df) < 500:
        raise RuntimeError(f'共同交易日仅 {len(df)} 天，样本过短，不足以做长样本验证')
    return df


def weekly_dates(prices):
    dates = [d for d in prices.index if d.weekday() == REBALANCE_WEEKDAY]
    if prices.index[-1] not in dates:
        dates.append(prices.index[-1])
    return dates


def quarterly_dates(prices):
    last_of_month = {}
    for d in prices.index:
        last_of_month[(d.year, d.month)] = d
    dates = [d for (y, m), d in sorted(last_of_month.items()) if m in QUARTER_END_MONTHS]
    if prices.index[-1] not in dates:
        dates.append(prices.index[-1])
    return dates


def run_equal_weight(prices, rebal_dates):
    """与 backtest.strategy_equal_weight 同一套逻辑：漂移 + 调仓日复位 + 成本。

    差异仅在调仓日集合由调用方传入，便于同一套引擎跑周频与季频。
    """
    etf_cols = prices.columns.tolist()
    target = 1.0 / len(etf_cols)
    daily_returns = prices.pct_change().fillna(0)
    rebal_set = set(rebal_dates)

    returns = pd.Series(0.0, index=prices.index, dtype='float64')
    cur = {c: target for c in etf_cols}
    total_cost = 0.0
    n_rebal = 0

    for i, date in enumerate(prices.index):
        if i > 0:
            rets = {c: float(daily_returns[c].iloc[i]) for c in etf_cols}
            returns.iloc[i] = sum(cur[c] * rets[c] for c in etf_cols)
            grown = {c: cur[c] * (1.0 + rets[c]) for c in etf_cols}
            tot = sum(grown.values())
            if tot > 0:
                cur = {c: v / tot for c, v in grown.items()}
            if date in rebal_set:
                turnover = sum(abs(cur[c] - target) for c in etf_cols)
                if turnover > 0:
                    returns.iloc[i] -= turnover * TRANSACTION_COST
                    total_cost += turnover * TRANSACTION_COST
                    cur = {c: target for c in etf_cols}
                    n_rebal += 1

    nav = (1.0 + returns).cumprod()
    nav.iloc[0] = 1.0
    return nav, total_cost, n_rebal


def yearly_returns(nav):
    """按自然年切分年收益，用于看季频相对周频的逐年胜负。"""
    out = {}
    s = nav.copy()
    s.index = pd.to_datetime(s.index)
    for year, grp in s.groupby(s.index.year):
        if len(grp) < 20:
            continue
        prev = s[s.index < grp.index[0]]
        base = prev.iloc[-1] if len(prev) else grp.iloc[0]
        out[int(year)] = round((grp.iloc[-1] / base - 1) * 100, 2)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cache', default=os.path.join(ROOT, 'wind_cache', 'style_idx.json'))
    args = ap.parse_args()

    prices = load_prices(args.cache)
    names = prices.columns.tolist()
    print(f'标的：{" / ".join(names)}')
    print(f'共同交易日 {len(prices)} 天：{prices.index[0].date()} ~ {prices.index[-1].date()}')

    results = {}
    for label, dates in (('weekly', weekly_dates(prices)), ('quarterly', quarterly_dates(prices))):
        nav, cost, n_rebal = run_equal_weight(prices, dates)
        dates_str = [d.strftime('%Y-%m-%d') for d in nav.index]
        m = compute_from_nav([float(v) for v in nav.values], dates_str, f'风格指数等权-{label}', 'validation')
        m['rebalance_count'] = n_rebal
        m['cost_total'] = round(cost * 100, 4)
        m['yearly'] = yearly_returns(nav)
        results[label] = m
        print(f'  {label:9s} 调仓 {n_rebal:4d} 次  年化 {m["annual_return"]:7.2f}%  '
              f'夏普 {m["sharpe"]:.3f}  回撤 {m["max_drawdown"]:.2f}%  成本 {m["cost_total"]:.2f}%')

    w, q = results['weekly'], results['quarterly']
    wins = sum(1 for y in w['yearly'] if y in q['yearly'] and q['yearly'][y] > w['yearly'][y])
    losses = sum(1 for y in w['yearly'] if y in q['yearly'] and q['yearly'][y] < w['yearly'][y])
    total_years = wins + losses

    payload = {
        'purpose': '用风格指数长样本验证「等权再平衡」周频 vs 季频，弥补 512040/159259 样本仅约 307 日的不足',
        'source': 'Wind Alice-MCP get_index_kline（980080.CNI 成长100 / 980081.CNI 价值100）',
        'instruments': names,
        'common_trading_days': len(prices),
        'start_date': prices.index[0].strftime('%Y-%m-%d'),
        'end_date': prices.index[-1].strftime('%Y-%m-%d'),
        'cost_basis': '单边 0.1%，与 backtest.py 一致；T+1 生效，无未来函数',
        'weekly': w,
        'quarterly': q,
        'diff': {
            'annual_return': round(q['annual_return'] - w['annual_return'], 2),
            'sharpe': round(q['sharpe'] - w['sharpe'], 3),
            'max_drawdown': round(q['max_drawdown'] - w['max_drawdown'], 2),
            'rebalance_count': q['rebalance_count'] - w['rebalance_count'],
        },
        'yearly_win_loss': {'quarterly_wins': wins, 'quarterly_losses': losses, 'years': total_years},
        'conclusion': (
            f'季频相对周频：年化 {q["annual_return"] - w["annual_return"]:+.2f} 个百分点、'
            f'夏普 {q["sharpe"] - w["sharpe"]:+.3f}、最大回撤 {q["max_drawdown"] - w["max_drawdown"]:+.2f} 个百分点，'
            f'调仓次数 {w["rebalance_count"]} → {q["rebalance_count"]}；'
            f'逐年 {total_years} 年中季频 {wins} 胜 {losses} 负。'
        ),
    }

    out_dir = os.path.join(ROOT, 'data', 'validation')
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, 'style_index_long_sample.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f'\n逐年：季频 {wins} 胜 {losses} 负（共 {total_years} 年）')
    print(f'结论：{payload["conclusion"]}')
    print(f'已写出 {out_path}')


if __name__ == '__main__':
    main()
