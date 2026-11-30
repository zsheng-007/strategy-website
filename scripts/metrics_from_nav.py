#!/usr/bin/env python3
"""指标唯一口径：所有展示指标一律由已发布的净值序列 nav 反算。

背景（2026-11-30 审计）：
  旧版各脚本用 `nav / nav[0]` 归一化，把「首日收益」从图线里丢掉，
  但 metrics 仍按完整收益率序列计算，导致卡片数字与曲线终点不一致
  （行业轮动3.0 卡片 -18.65% vs 曲线 -18.57%），win_rate / volatility
  也有 0.05~0.17pp 的偏差。

口径（全站统一，audit_data.py 会按同一公式校验）：
  - nav[0] = 1.0 为基准点，nav[i]/nav[i-1]-1 为第 i 个日收益，共 n = len(nav)-1 个
  - total_return  = nav[-1]/nav[0] - 1
  - annual_return = (1+total)^(252/n) - 1        （252 交易日折算）
  - max_drawdown  = min(nav/expanding_peak - 1)
  - sharpe        = sqrt(252) * mean(r - rf) / std(r, ddof=1)，rf = 2%/252
  - calmar        = annual_return / |max_drawdown|
  - win_rate      = count(r > 0) / n
  - volatility    = std(r, ddof=1) * sqrt(252)
  - trading_days  = n（参与计算的日收益样本数）
  - sample_days   = len(nav)（净值序列覆盖的交易日数）

注意：nav 以 4 位小数落盘，反算的 win_rate / volatility 与上游高精度结果
可能有 ±0.2pp / ±0.1pp 的舍入差，这是数据精度限制，不是逻辑错误。
"""
import math


def _std(xs, ddof=1):
    if len(xs) <= ddof:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - ddof))


def compute_from_nav(nav, dates, name, stype, extra=None):
    """由净值序列计算全站统一指标。

    nav   : [float, ...]，要求 nav[0] == 1.0
    dates : ['YYYY-MM-DD', ...]，与 nav 等长
    extra : 需要保留的额外指标（如 sortino / pl_ratio / description）
    """
    vals = [float(v) for v in nav]
    if len(vals) != len(dates) or len(vals) < 2:
        raise ValueError('nav 与 dates 长度不一致或不足 2 个点')
    if abs(vals[0] - 1.0) > 1e-6:
        raise ValueError(f'nav 首值应为 1.0，实际 {vals[0]}')

    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
    n = len(rets)
    total = vals[-1] / vals[0] - 1
    annual = (1 + total) ** (252 / n) - 1

    peak, mdd = -1e18, 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)

    sd = _std(rets)
    rf = 0.02 / 252
    sharpe = math.sqrt(252) * (sum(r - rf for r in rets) / n) / sd if sd > 0 else 0.0
    calmar = annual / abs(mdd) if mdd else 0.0
    win = sum(1 for r in rets if r > 0) / n
    vol = sd * math.sqrt(252)

    out = {
        'name': name,
        'total_return': round(total * 100, 2),
        'annual_return': round(annual * 100, 2),
        'max_drawdown': round(mdd * 100, 2),
        'sharpe': round(sharpe, 3),
        'calmar': round(calmar, 3),
        'win_rate': round(win * 100, 2),
        'volatility': round(vol * 100, 2),
        'start_date': dates[0],
        'end_date': dates[-1],
        'trading_days': n,
        'sample_days': len(vals),
        'strategy_type': stype,
    }
    if extra:
        for k, v in extra.items():
            if k not in out and not k.startswith('max_drawdraw'):
                out[k] = v
    return out


METRICS_BASIS = (
    '全部指标由 data/strategies/*.json 的 nav 净值序列按统一口径反算'
    '（n=len(nav)-1 个日收益，252 交易日年化，rf=2%/252，样本标准差 ddof=1）；'
    '图线与指标共用同一序列，见 scripts/metrics_from_nav.py。'
)
