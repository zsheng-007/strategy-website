#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日更接入：红利低波+纳指等权(半年再平衡)。

由 scripts/update_daily.py 调用，与 no_industry / multi_asset 同一接入风格：
  - 独立数据源（不依赖 backtest.py 的 ETF_CONFIG）
  - 失败只记录告警，不中断其他策略的更新
  - 返回 metrics 供 summary 登记

用法：
  from dividend_nasdaq_equal import run_daily
  metrics = run_daily()          # 成功返回 metrics dict，失败返回 None
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dividend_nasdaq_equal as dn


def run_daily():
    """拉取最新行情并重算策略，写入 data/strategies/dividend_nasdaq_equal.json。

    返回 metrics（含 strategy_type），供 update_daily.py 登记进 summary。
    任何异常向上抛出，由调用方用 record_failure 记录，不影响其他策略。
    """
    prices = {}
    for code, info in dn.ASSETS.items():
        d = dn.fetch_kline(code, info['market'])
        if not d:
            raise RuntimeError(f"{info['fullname']}({code}) 行情获取失败")
        prices[code] = d

    nav, holdings, metrics, current_holding, trades = dn.backtest(prices)
    dn.save_json(nav, holdings, metrics, current_holding)
    return metrics


if __name__ == '__main__':
    m = run_daily()
    print(f"{m['name']}: 年化 {m['annual_return']}%  夏普 {m['sharpe']}  "
          f"回撤 {m['max_drawdown']}%  区间 {m['start_date']} ~ {m['end_date']}")
