#!/usr/bin/env python3
"""
志胜投资策略 - 数据获取与回测引擎
标的: 价值ETF(512040) + 成长ETF(159259)
基准: 中证红利(000922) + 标普500(us.INX)；000922 曾误标为中证A500，已更正
数据源: 腾讯行情API
调仓频率: 周频（每周五）
"""

import json
import os
import sys
import time
import warnings
from datetime import datetime

import numpy as np
import pandas as pd
import requests

warnings.filterwarnings('ignore')

# ============================================================
# 配置
# ============================================================
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

ETF_CONFIG = {
    '512040': {
        'name': '价值ETF',
        'fullname': '价值ETF富国',
        'market': 'sh',
        'track_index': '国证价值100(980013)',
        'fund_date': '2018-11-15',
    },
    '159259': {
        'name': '成长ETF',
        'fullname': '成长ETF易方达',
        'market': 'sz',
        'track_index': '国证成长100(980080)',
        'fund_date': '2025-08-20',
    },
}

BENCHMARK_CONFIG = {
    # 000922 = 中证红利。中证A500 代码为 000510（2024 年才发布），旧版误标已更正。
    '000922': {'name': '中证红利', 'market': 'sh', 'file': 'csi_dividend'},
    'us.INX': {'name': '标普500', 'market': 'us', 'file': 'sp500'},
}

# 偏股混合基金指数885001(Wind独家)无法从免费源获取，改用标普500作为海外基准

REBALANCE_WEEKDAY = 4  # 周五
MOMENTUM_LOOKBACK = 4  # 动量回看周数
TRANSACTION_COST = 0.001  # 单边交易成本0.1%

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_DIR = os.path.join(BASE_DIR, 'data')
STRATEGY_DIR = os.path.join(OUTPUT_DIR, 'strategies')
BENCHMARK_DIR = os.path.join(OUTPUT_DIR, 'benchmarks')


# ============================================================
# 数据获取 - 腾讯行情API
# ============================================================

def _today_cst():
    """当前北京时间日期（YYYY-MM-DD）。GitHub runner 为 UTC，固定用 UTC+8 避免跨日错位。"""
    from datetime import timezone as _tz, timedelta as _td
    return datetime.now(_tz(_td(hours=8))).strftime('%Y-%m-%d')

def _normalize_klines(klines, width=6):
    """把接口返回的K线行统一成 width 列（date, open, close, high, low, volume）。

    腾讯接口不同标的/不同时期返回的列数不一致（常见 6 列，偶见 7 列带附加字段），
    直接按固定 6 列构造 DataFrame 会抛 ValueError 并让整个脚本崩溃。
    这里做列数容错：行尾多余字段丢弃，不足则补 None。
    """
    out = []
    for row in klines:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        if len(row) < width:
            row = list(row) + [None] * (width - len(row))
        out.append(list(row[:width]))
    return out


# 域名健康度：成功过的域名排到最前。
# 2026-12-05 实测本机只有 ifzq.gtimg.cn 可用（另两个域名稳定返回 HTTP 501），
# 固定顺序会发出 3 倍请求量、触发限流；优先复用可用域名可显著降低失败率与耗时。
_PREFERRED_DOMAIN = []


def _ordered_domains(domains):
    if _PREFERRED_DOMAIN and _PREFERRED_DOMAIN[0] in domains:
        p = _PREFERRED_DOMAIN[0]
        return [p] + [d for d in domains if d != p]
    return list(domains)


def _fetch_kline_segment(symbol, start_date, end_date, adjust, domains, retry=2):
    """拉取单段K线（腾讯API单次上限约640条，超过会截断）"""
    rounds = max(retry, 4)   # 2026-12-31 加固：分段重试 3 轮 → 4 轮
    for i in range(rounds):
        for domain in _ordered_domains(domains):
            url = f'https://{domain}/appstock/app/fqkline/get?param={symbol},day,{start_date},{end_date},640,{adjust}'
            try:
                r = requests.get(url, headers=HEADERS, timeout=20)
                data = r.json()
                if data.get('code') != 0:
                    continue
                inner = data.get('data', {}).get(symbol, {})

                # 数据在 qfqday(前复权) 或 day(不复权) 键下
                data_key = f'{adjust}day' if adjust else 'day'
                klines = inner.get(data_key, []) or inner.get('day', [])

                if not klines:
                    # 尝试不带前缀
                    for k, v in inner.items():
                        if isinstance(v, list) and len(v) > 0 and isinstance(v[0], list):
                            klines = v
                            break
                if klines:
                    _PREFERRED_DOMAIN[:] = [domain]
                    return _normalize_klines(klines)
            except Exception:
                continue
            time.sleep(0.8)
        if i < rounds - 1:
            time.sleep(min(20.0, 2.0 ** (i + 1)))  # 指数退避 2s→4s→8s，频控空返回多等一会再试
    return []


def fetch_kline_tencent(code, market, start_date='2016-01-01', end_date=None,
                        adjust='qfq', retry=3):
    """从腾讯API获取日K线数据（分段拉取，突破单次640条上限）

    A股: market=sh/sz, code=数字代码 → symbol=sh512040
    美股: market=us, code=us.INX → symbol=us.INX

    腾讯API单次最多返回640条日线（约2.5年），因此按自然年分段请求后拼接去重，
    可获取从2016年至今约10年的完整历史，以支持"近三年"等长周期窗口统计。
    """
    if end_date is None:
        end_date = _today_cst()   # 原硬编码 '2026-12-31'，跨年后会截断新交易日
    if market == 'us':
        symbol = code  # 美股code本身就是完整symbol（如us.INX）
    else:
        symbol = f'{market}{code}'

    # 三域名 fallback（同属腾讯 fqkline 接口，返回口径完全一致，均为前复权）：
    #   - proxy.finance.qq.com/ifzqgtimg ：海外 runner 曾不可达
    #   - web.ifzq.gtimg.cn              ：本机 2026-12-05 稳定返回 HTTP 501（WAF 拦截页）
    #   - ifzq.gtimg.cn                  ：去掉 web 前缀的同接口域名，实测 200 且数据逐日一致
    # 注意域名后不要再带 /app：下方拼的是 /appstock/app/fqkline/get，
    # 旧写法会拼成 .../app/appstock/... 返回 code=11 空数据。
    domains = ['proxy.finance.qq.com/ifzqgtimg', 'web.ifzq.gtimg.cn', 'ifzq.gtimg.cn']

    start_year = int(str(start_date)[:4])
    end_year = int(str(end_date)[:4])

    all_klines = []
    got_years = {}
    for year in range(start_year, end_year + 1):
        seg_start = f'{year}-01-01' if year > start_year else start_date
        seg_end = f'{year}-12-31' if year < end_year else end_date
        kl = _fetch_kline_segment(symbol, seg_start, seg_end, adjust, domains, retry)
        if kl:
            all_klines.extend(kl)
            got_years[year] = True
        else:
            got_years[year] = False

    # 中间年份缺口校验：成立日之前的空段正常，首个有数据年份之后的空段都是缺口
    # （含末尾年份缺失——那会让数据看起来"没更新"而不是"缺历史"）。
    # 限流会造成随机空段，先等待再补拉三轮；仍缺失则抛错，宁可当日不更新也不写残缺历史。
    if all_klines and not all(got_years.values()):
        ok_years = [y for y, ok in got_years.items() if ok]
        gaps = [y for y in range(min(ok_years), end_year + 1) if not got_years.get(y, False)]
        for wait in (10, 30, 60):   # 2026-12-31 加固：补拉两轮 → 三轮，间隔拉长
            if not gaps:
                break
            print(f'    ! {symbol} 中间年份缺口 {gaps}，等待 {wait}s 后补拉')
            time.sleep(wait)
            still = []
            for year in gaps:
                seg_start = f'{year}-01-01' if year > start_year else start_date
                seg_end = f'{year}-12-31' if year < end_year else end_date
                kl = _fetch_kline_segment(symbol, seg_start, seg_end, adjust, domains, retry)
                if kl:
                    all_klines.extend(kl)
                    got_years[year] = True
                else:
                    still.append(year)
            gaps = still
        if gaps:
            raise RuntimeError(
                f'{symbol} 中间年份缺口 {gaps} 补拉失败，拒绝写入不完整历史'
                f'（会导致回测起点漂移、指标失真）'
            )

    if not all_klines:
        return None

    # 格式: [date, open, close, high, low, volume]
    df = pd.DataFrame(all_klines, columns=['date', 'open', 'close', 'high', 'low', 'volume'])
    df['date'] = pd.to_datetime(df['date'])
    for col in ['open', 'close', 'high', 'low', 'volume']:
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df = df.drop_duplicates(subset=['date']).sort_values('date').reset_index(drop=True)

    # 按请求区间裁剪
    df = df[(df['date'] >= pd.Timestamp(start_date)) & (df['date'] <= pd.Timestamp(end_date))]
    return df.reset_index(drop=True) if len(df) else None


def fetch_all_data():
    """拉取全部ETF和指数数据"""
    print("=" * 60)
    print("开始拉取行情数据（腾讯API）...")
    print("=" * 60)

    etf_data = {}
    for code, info in ETF_CONFIG.items():
        print(f"\n拉取ETF: {info['fullname']}({code})")
        df = fetch_kline_tencent(code, info['market'])
        if df is not None and len(df) > 0:
            etf_data[code] = df
            print(f"  成功: {len(df)}条, {df['date'].iloc[0].date()} ~ {df['date'].iloc[-1].date()}")
        else:
            print(f"  失败!")

    benchmark_data = {}
    for code, info in BENCHMARK_CONFIG.items():
        print(f"\n拉取指数: {info['name']}({code})")
        df = fetch_kline_tencent(code, info['market'], adjust='')
        if df is not None and len(df) > 0:
            benchmark_data[code] = df
            print(f"  成功: {len(df)}条, {df['date'].iloc[0].date()} ~ {df['date'].iloc[-1].date()}")
        else:
            print(f"  失败!")

    return etf_data, benchmark_data


# ============================================================
# 数据预处理
# ============================================================
def prepare_prices(etf_data):
    """合并ETF收盘价，对齐日期"""
    price_dict = {}
    for code, df in etf_data.items():
        price_dict[ETF_CONFIG[code]['name']] = df.set_index('date')['close']

    prices = pd.DataFrame(price_dict).dropna(how='all')
    # 前向填充（停牌等情况）
    prices = prices.ffill().dropna()
    return prices


def prepare_benchmarks(benchmark_data):
    """处理基准指数数据"""
    bench_dict = {}
    for code, df in benchmark_data.items():
        name = BENCHMARK_CONFIG[code]['name']
        bench_dict[name] = df.set_index('date')['close']

    bench = pd.DataFrame(bench_dict).dropna(how='all').ffill().dropna()
    return bench


# ============================================================
# 回测核心
# ============================================================
def calc_nav(returns):
    """从日收益率计算净值"""
    return (1 + returns).cumprod()


def calc_metrics(returns, name=''):
    """计算回测指标"""
    if len(returns) == 0:
        return {}
    nav = calc_nav(returns)
    total_return = float(nav.iloc[-1] - 1)

    days = len(returns)
    years = days / 252
    annual_return = (1 + total_return) ** (1 / years) - 1 if years > 0 else 0

    # 最大回撤
    peak = nav.expanding().max()
    drawdown = (nav - peak) / peak
    max_drawdown = float(drawdown.min())

    # 夏普比率（无风险利率2%）
    rf = 0.02 / 252
    excess = returns - rf
    std = returns.std()
    sharpe = float(np.sqrt(252) * excess.mean() / std) if std > 0 else 0

    # Calmar比率
    calmar = annual_return / abs(max_drawdown) if max_drawdown != 0 else 0

    # 胜率
    win_rate = float((returns > 0).sum() / len(returns)) if len(returns) > 0 else 0

    # 波动率
    volatility = float(std * np.sqrt(252))

    return {
        'name': name,
        'total_return': round(total_return * 100, 2),
        'annual_return': round(annual_return * 100, 2),
        'max_drawdown': round(max_drawdown * 100, 2),
        'sharpe': round(sharpe, 3),
        'calmar': round(calmar, 3),
        'win_rate': round(win_rate * 100, 2),
        'volatility': round(volatility * 100, 2),
        'start_date': returns.index[0].strftime('%Y-%m-%d'),
        'end_date': returns.index[-1].strftime('%Y-%m-%d'),
        'trading_days': int(days),
    }


def get_rebalance_dates(prices, weekday=REBALANCE_WEEKDAY):
    """获取调仓日（每周指定weekday）"""
    dates = []
    for d in prices.index:
        if d.weekday() == weekday:
            dates.append(d)
    # 包含最后一个交易日
    if prices.index[-1] not in dates:
        dates.append(prices.index[-1])
    return dates


# 季度再平衡：每季最后一个交易日（3/6/9/12 月末）
QUARTER_END_MONTHS = (3, 6, 9, 12)


def get_quarterly_rebalance_dates(prices, months=QUARTER_END_MONTHS):
    """获取季度调仓日：每年 3/6/9/12 月的最后一个交易日。

    与 get_rebalance_dates 的差异：
      · 周频按 weekday 取日；季频按「月份最后一个交易日」取日，
        因此不会落在周末或休市日。
      · 同样在末尾补上最后一个交易日，保证持仓表能显示最新状态。

    供「等权再平衡」使用；动量轮动与相对强弱仍用周频 get_rebalance_dates。
    """
    last_of_month = {}
    for d in prices.index:
        last_of_month[(d.year, d.month)] = d
    dates = [d for (y, m), d in sorted(last_of_month.items()) if m in months]
    if prices.index[-1] not in dates:
        dates.append(prices.index[-1])
    return dates


# ============================================================
# 策略实现
# ============================================================
def strategy_momentum_rotation(prices):
    """
    策略A - 动量轮动
    每周五比较过去N周动量，满仓强势ETF
    """
    print("  运行策略A: 动量轮动...")
    rebal_dates = get_rebalance_dates(prices)
    etf_cols = prices.columns.tolist()

    positions = pd.DataFrame(0.5, index=prices.index, columns=etf_cols)
    daily_returns = prices.pct_change().fillna(0)

    current_pos = {c: 0.5 for c in etf_cols}

    for i in range(len(rebal_dates) - 1):
        date = rebal_dates[i]
        next_date = rebal_dates[i + 1]

        if i >= MOMENTUM_LOOKBACK:
            # 计算过去N周动量
            lookback_date = rebal_dates[i - MOMENTUM_LOOKBACK]
            momentum = prices.loc[date] / prices.loc[lookback_date] - 1

            # 满仓强势ETF
            winner = momentum.idxmax()
            current_pos = {c: 0.0 for c in etf_cols}
            current_pos[winner] = 1.0

        # 设置持仓区间
        mask = (positions.index > date) & (positions.index <= next_date)
        for c in etf_cols:
            positions.loc[mask, c] = current_pos[c]

    strategy_returns = (positions.shift(1) * daily_returns).sum(axis=1).fillna(0)
    # 交易成本
    pos_change = positions.diff().abs().sum(axis=1)
    strategy_returns -= pos_change * TRANSACTION_COST

    return strategy_returns, positions


def strategy_equal_weight(prices):
    """
    策略B - 等权再平衡（季度再平衡）
    50/50 起投，每季最后一个交易日回到 50/50，其余时间权重随价格自然漂移

    调仓频率变更（2026-12-05）：周频 → 季频（每年 3/6/9/12 月最后一个交易日）。
    季频显著降低换手与交易成本，代价是漂移偏离 50/50 的幅度会更大。

    修复说明（2026-11-30）：
    旧实现 positions = pd.DataFrame(0.5, ...) 之后从未修改，导致
      · 权重恒定 0.5 —— 实际是"买入持有"，从未再平衡；
      · deviation = |0.5-0.5| = 0 —— 成本恒为 0；
    于是这个"每周再平衡"的对照基线，真实身份是「不计成本的 50/50 买入持有」，
    用它当基准会系统性高估其他策略的相对优势。此处按真实再平衡重建：
    两个调仓日之间权重随价格漂移，调仓日复位到 50/50，并按 |Δw| 计提单边成本。
    """
    print("  运行策略B: 等权再平衡...")
    etf_cols = prices.columns.tolist()
    n_etf = len(etf_cols)
    if n_etf == 0:
        raise ValueError('价格矩阵为空')
    target = 1.0 / n_etf

    daily_returns = prices.pct_change().fillna(0)
    # 2026-12-05：由周频改为季频（每季最后一个交易日）。
    # 动量轮动与相对强弱仍用周频 get_rebalance_dates，不受影响。
    rebal_dates = get_quarterly_rebalance_dates(prices)
    rebal_set = set(rebal_dates)

    returns = pd.Series(0.0, index=prices.index, dtype='float64')
    positions = pd.DataFrame(0.0, index=prices.index, columns=etf_cols, dtype='float64')

    cur = {c: target for c in etf_cols}   # 当前实际持仓权重（含漂移）
    total_cost = 0.0

    for i, date in enumerate(prices.index):
        if i > 0:
            # 当日收益 = 昨日收盘权重 × 当日收益（等价于 positions.shift(1)*ret，无未来函数）
            rets = {c: float(daily_returns[c].iloc[i]) for c in etf_cols}
            returns.iloc[i] = sum(cur[c] * rets[c] for c in etf_cols)
            # 权重随价格自然漂移
            grown = {c: cur[c] * (1.0 + rets[c]) for c in etf_cols}
            tot = sum(grown.values())
            if tot > 0:
                cur = {c: v / tot for c, v in grown.items()}

            # 再平衡日：复位到等权，按 |Δw| 计成本（单边 0.1%，买卖各含在换手里）
            if date in rebal_set:
                turnover = sum(abs(cur[c] - target) for c in etf_cols)
                if turnover > 0:
                    returns.iloc[i] -= turnover * TRANSACTION_COST
                    total_cost += turnover * TRANSACTION_COST
                    cur = {c: target for c in etf_cols}

        for c in etf_cols:
            positions.at[date, c] = cur[c]

    print(f"    季度再平衡 {len(rebal_set)} 次，累计成本 {total_cost*100:.2f}%")
    return returns, positions


def strategy_relative_strength(prices):
    """
    策略C - 相对强弱动态配比
    基于动量强弱动态调整权重，限制在20%-80%之间
    """
    print("  运行策略C: 相对强弱动态配比...")
    rebal_dates = get_rebalance_dates(prices)
    etf_cols = prices.columns.tolist()

    positions = pd.DataFrame(0.5, index=prices.index, columns=etf_cols)
    daily_returns = prices.pct_change().fillna(0)

    current_pos = {c: 0.5 for c in etf_cols}

    for i in range(len(rebal_dates) - 1):
        date = rebal_dates[i]
        next_date = rebal_dates[i + 1]

        if i >= MOMENTUM_LOOKBACK:
            lookback_date = rebal_dates[i - MOMENTUM_LOOKBACK]
            momentum = prices.loc[date] / prices.loc[lookback_date] - 1

            mom_values = np.array([momentum[c] for c in etf_cols])

            # 正动量按比例分配，限制在20%-80%
            positive_mom = np.maximum(mom_values, 0)
            total_pos = positive_mom.sum()

            if total_pos > 0:
                weights = positive_mom / total_pos
                # 限制极端权重
                weights = np.clip(weights, 0.2, 0.8)
                weights = weights / weights.sum()
            else:
                # 全部为负时等权
                weights = np.array([0.5] * len(etf_cols))

            current_pos = {c: float(weights[j]) for j, c in enumerate(etf_cols)}

        mask = (positions.index > date) & (positions.index <= next_date)
        for c in etf_cols:
            positions.loc[mask, c] = current_pos[c]

    strategy_returns = (positions.shift(1) * daily_returns).sum(axis=1).fillna(0)
    pos_change = positions.diff().abs().sum(axis=1)
    strategy_returns -= pos_change * TRANSACTION_COST

    return strategy_returns, positions


# ============================================================
# 输出JSON
# ============================================================
def strategy_to_json(nav, name, stype, metrics, positions=None, etf_names=None,
                      rebal_dates=None):
    """策略净值转JSON

    etf_names: {code: 显示名} 映射，提供时 current_holding 用可读名，
               否则直接用code。前端 fmtCurrentHolding 兼容两种格式。

    rebal_dates: 显式指定调仓日列表。不同策略调仓频率不同
               （周频 / 季频），若统一用 get_rebalance_dates 会让季频策略的
               持仓记录按周生成，与真实调仓日不符。缺省时回退到周频。

    重要：metrics 一律由「将要写进 JSON 的 nav」反算，保证卡片数字与曲线
    终点完全一致（旧版 calc_metrics 用完整收益率序列，而 nav/nav[0] 会丢掉
    首日收益，两者不一致）。
    """
    from metrics_from_nav import compute_from_nav, METRICS_BASIS
    nav_norm = nav / nav.iloc[0]
    vals = [float(v) for v in nav_norm.values]
    dates = [d.strftime('%Y-%m-%d') for d in nav_norm.index]
    metrics = compute_from_nav(vals, dates, name, stype, extra=metrics)

    data = {
        'strategy_name': name,
        'strategy_type': stype,
        'metrics': metrics,
        'metrics_basis': METRICS_BASIS,
        'nav': [
            {
                'date': d.strftime('%Y-%m-%d'),
                'nav': round(float(v), 4),
            }
            for d, v in nav_norm.items()
        ],
    }

    # 持仓记录（最近52周）
    if positions is not None:
        holdings = []
        # 必须与策略内部使用同一套调仓日（含最后交易日），
        # 否则最后一天若非调仓日，调仓记录会缺失，造成持仓表"没更新"的假象。
        # 调用方可用 rebal_dates 传入该策略自己的频率（等权为季频）。
        if rebal_dates is None:
            rebal_dates = get_rebalance_dates(positions)
        for d in rebal_dates[-52:]:
            h = {'date': d.strftime('%Y-%m-%d')}
            for c in positions.columns:
                h[c] = round(float(positions.loc[d, c]), 4)
            holdings.append(h)
        data['holdings'] = holdings

        # 当前持仓（最后一行的实际权重，供前端直接展示，无需从holdings推导）
        last = positions.iloc[-1]
        cur = {'date': positions.index[-1].strftime('%Y-%m-%d')}
        for c in positions.columns:
            w = float(last[c])
            if w > 0.001:
                label = (etf_names or {}).get(c, c)
                cur[label] = round(w, 4)
        data['current_holding'] = cur

    return data


def benchmark_to_json(series, name, code):
    """基准指数转JSON"""
    nav_norm = series / series.iloc[0]
    out = {
        'name': name,
        'code': code,
        'nav': [
            {'date': d.strftime('%Y-%m-%d'), 'nav': round(float(v), 4)}
            for d, v in nav_norm.items()
        ],
    }
    # 标普500 被对齐到 A 股交易日历（美股休市日沿用前收），需显式标注，
    # 否则读者会误以为这些日期都是美股真实交易日。
    if code == 'us.INX':
        out['calendar'] = 'A股交易日历（前值填充）'
        out['note'] = ('标普500(us.INX)按A股交易日历对齐后落盘，美股休市日沿用前一收盘净值；'
                       '仅作跨市场走势参照，不代表美股真实交易日序列。')
    return out


# ============================================================
# 主函数
# ============================================================
def main():
    os.makedirs(STRATEGY_DIR, exist_ok=True)
    os.makedirs(BENCHMARK_DIR, exist_ok=True)

    # 1. 拉取数据
    etf_data, benchmark_data = fetch_all_data()

    if len(etf_data) < 2:
        print("\n错误: 需要两只ETF数据才能回测!")
        sys.exit(1)

    # 2. 数据预处理
    prices = prepare_prices(etf_data)
    bench = prepare_benchmarks(benchmark_data) if benchmark_data else None

    print(f"\n对齐后交易日: {len(prices)}")
    print(f"日期范围: {prices.index[0].date()} ~ {prices.index[-1].date()}")
    print(f"ETF列: {prices.columns.tolist()}")

    # 3. 运行策略
    strategies = [
        ('动量轮动', 'momentum', strategy_momentum_rotation),
        ('等权再平衡', 'equal_weight', strategy_equal_weight),
        ('相对强弱动态配比', 'relative_strength', strategy_relative_strength),
    ]

    all_metrics = []
    for name, stype, func in strategies:
        print(f"\n[{name}]")
        returns, positions = func(prices)
        nav = calc_nav(returns)
        metrics = calc_metrics(returns, name)
        metrics['strategy_type'] = stype
        all_metrics.append(metrics)

        # 保存JSON（等权为季频调仓，持仓记录须用同一套调仓日）
        rb = get_quarterly_rebalance_dates(prices) if stype == 'equal_weight' else None
        jdata = strategy_to_json(nav, name, stype, metrics, positions, rebal_dates=rb)
        path = os.path.join(STRATEGY_DIR, f'{stype}.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(jdata, f, ensure_ascii=False)
        print(f"  -> {path}")

    # 4. 保存基准
    if bench is not None:
        for code, info in BENCHMARK_CONFIG.items():
            name = info['name']
            if name in bench.columns:
                jdata = benchmark_to_json(bench[name], name, code)
                path = os.path.join(BENCHMARK_DIR, f"{info['file']}.json")
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump(jdata, f, ensure_ascii=False)
                print(f"  基准 -> {path}")

    # 5. 汇总
    #
    # 注意：本脚本只重算 momentum / equal_weight / relative_strength 三条策略。
    # 旧实现直接覆盖 summary.json，会把其余策略（无行业轮动、多元配置、
    # 价值成长轮动2）从总览里抹掉 —— 任何人按 README 手动跑一次就会"掉一半卡片"。
    # 因此改为与已有 summary.json 合并：只替换本脚本产出的条目，其余原样保留。
    summary_path = os.path.join(OUTPUT_DIR, 'summary.json')
    prev = {}
    if os.path.exists(summary_path):
        try:
            with open(summary_path, 'r', encoding='utf-8') as f:
                prev = json.load(f)
        except Exception as e:
            print(f"  [警告] 读取旧 summary.json 失败，将按新建处理: {e}")
            prev = {}
    own_types = {m.get('strategy_type') for m in all_metrics}
    kept = [s for s in prev.get('strategies', [])
            if s.get('strategy_type') not in own_types]
    if kept:
        print(f"  保留其它脚本维护的策略条目: {[s.get('strategy_type') for s in kept]}")

    summary = {
        'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'etfs': {k: {kk: vv for kk, vv in v.items()} for k, v in ETF_CONFIG.items()},
        'benchmarks': {k: {kk: vv for kk, vv in v.items()} for k, v in BENCHMARK_CONFIG.items()},
        'benchmark_note': ('偏股混合基金指数885001为Wind独家编制，免费数据源无法获取，改用标普500(us.INX)作为海外基准；'
                           'A股基准000922实为中证红利（中证A500代码为000510），旧版误标已更正'),
        'strategies': kept + all_metrics,
        'data_range': {
            'start': prices.index[0].strftime('%Y-%m-%d'),
            'end': prices.index[-1].strftime('%Y-%m-%d'),
            'trading_days': len(prices),
        },
        'rebalance_freq': '周频（每周五）',
        'momentum_lookback': f'{MOMENTUM_LOOKBACK}周',
        'transaction_cost': f'{TRANSACTION_COST*100}%',
    }
    # 保留旧 summary 里本脚本不负责的其它顶层字段（如 strategy_count）
    for k, v in prev.items():
        if k not in summary:
            summary[k] = v
    summary['strategy_count'] = len(summary['strategies'])

    with open(summary_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(f"  -> 汇总已合并写入（{len(summary['strategies'])} 条策略）")

    # 6. 打印汇总
    print("\n" + "=" * 60)
    print("回测结果汇总")
    print("=" * 60)
    df = pd.DataFrame(all_metrics)
    cols = ['name', 'total_return', 'annual_return', 'max_drawdown', 'sharpe', 'calmar', 'win_rate', 'volatility']
    print(df[cols].to_string(index=False))
    print(f"\n数据区间: {summary['data_range']['start']} ~ {summary['data_range']['end']} ({summary['data_range']['trading_days']}个交易日)")
    print(f"更新时间: {summary['update_time']}")


if __name__ == '__main__':
    main()
