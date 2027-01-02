#!/usr/bin/env python3
"""
多元配置策略 - 全天候全球资产配置
策略原型：广发金工全天候多元配置ETF组合（年化9.22%，最大回撤3.64%，夏普~2.4）
简化实现：风险平价模型 + 动量过滤，利用跨境ETF实现全球分散配置

标的池：A股宽基 + 跨境ETF（美股/日股/港股/欧洲/中概/商品）
配置模型：风险平价（按波动率反比分配，各资产风险贡献相等）
再平衡频率：月频
动态调整：12月动量过滤（剔除趋势向下标的）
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

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

# ============================================================
# 全球多元资产ETF池
# ============================================================
GLOBAL_ETF_POOL = {
    # A股宽基
    '510300': {'name': '沪深300ETF', 'market': 'sh', 'region': 'A股', 'class': '股票'},
    '159915': {'name': '创业板ETF', 'market': 'sz', 'region': 'A股', 'class': '股票'},
    # 跨境ETF - 美股
    '513100': {'name': '纳指ETF', 'market': 'sh', 'region': '美国', 'class': '股票'},
    '513500': {'name': '标普500ETF', 'market': 'sh', 'region': '美国', 'class': '股票'},
    # 跨境ETF - 港股（保留港股通科技，夏普1.274远优于恒生科技0.166）
    '159632': {'name': '港股通科技ETF', 'market': 'sz', 'region': '中国香港', 'class': '股票'},
    # 跨境ETF - 日本
    '513520': {'name': '日经ETF', 'market': 'sh', 'region': '日本', 'class': '股票'},
    # 跨境ETF - 欧洲
    '513030': {'name': '德国ETF', 'market': 'sh', 'region': '德国', 'class': '股票'},
    '513980': {'name': '法国CAC40ETF', 'market': 'sh', 'region': '法国', 'class': '股票'},
    # 跨境ETF - 新兴市场
    '164824': {'name': '印度基金LOF', 'market': 'sz', 'region': '印度', 'class': '股票'},
    '159100': {'name': '巴西ETF', 'market': 'sz', 'region': '巴西', 'class': '股票'},
    # 商品ETF - 黄金
    '518880': {'name': '黄金ETF', 'market': 'sh', 'region': '全球', 'class': '商品'},
    # 商品ETF - 有色金属
    '515170': {'name': '有色金属ETF', 'market': 'sh', 'region': 'A股', 'class': '商品'},
    # 商品ETF - 煤炭（保留煤炭，收益+17.3%优于能源化工-5.2%）
    '515220': {'name': '煤炭ETF', 'market': 'sh', 'region': 'A股', 'class': '商品'},
    # 债券ETF - 国债（低波动，降低组合回撤）
    '511260': {'name': '十年国债ETF', 'market': 'sh', 'region': '中国', 'class': '债券'},
    # 货币ETF - 现金管理（替代空仓时的现金）
    '511990': {'name': '华宝添益', 'market': 'sh', 'region': '中国', 'class': '货币'},
}

REBALANCE_WEEKDAY = 4  # 周五（月频的第一个周五）
MOMENTUM_LOOKBACK = 60  # 60日动量（约3个月）
VOLATILITY_WINDOW = 60  # 60日波动率
TRANSACTION_COST = 0.0004  # 单边万分之四（跨境ETF流动性好但有时差滑点）
MIN_WEIGHT = 0.03  # 最小权重3%
MAX_WEIGHT = 0.30  # 最大权重30%
WEIGHT_CLIP = 0.20  # 单只权重上限20%（降低集中度）

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_DIR = os.path.join(BASE_DIR, 'data')
STRATEGY_DIR = os.path.join(OUTPUT_DIR, 'strategies')


# ============================================================
# 数据获取
# ============================================================

def _today_cst():
    """当前北京时间日期（YYYY-MM-DD）。GitHub runner 为 UTC，固定用 UTC+8 避免跨日错位。"""
    from datetime import timezone as _tz, timedelta as _td
    return datetime.now(_tz(_td(hours=8))).strftime('%Y-%m-%d')

def _normalize_klines(klines, width=6):
    """把接口返回的K线行统一成 width 列（date, open, close, high, low, volume）。

    腾讯接口不同标的/不同时期返回的列数不一致（常见 6 列，偶见 7 列带附加字段），
    直接按固定 6 列构造 DataFrame 会抛 "6 columns passed, passed data had 7 columns"
    并让整个脚本崩溃（历史上就是这类问题导致策略静默停更）。这里做列数容错：
    行尾多余字段直接丢弃，不足则补 None。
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


def _fetch_etf_segment(symbol, start_date, end_date, domains, retry=2):
    """拉取单段K线（腾讯API单次上限约640条，超过会截断）

    接口在短时间高频请求后会返回 HTTP 501 / code!=0（频控），因此这里做指数退避，
    而不是像旧实现那样"失败即返回空"，让上游误以为该标的不存在。
    """
    rounds = max(retry, 4)   # 2026-12-31 加固：分段重试 3 轮 → 4 轮
    for i in range(rounds):
        for domain in _ordered_domains(domains):
            url = f'https://{domain}/appstock/app/fqkline/get?param={symbol},day,{start_date},{end_date},640,qfq'
            try:
                r = requests.get(url, headers=HEADERS, timeout=20)
                data = r.json()
                if data.get('code') != 0:
                    continue
                inner = data.get('data', {}).get(symbol, {})
                klines = inner.get('qfqday', []) or inner.get('day', [])
                if not klines:
                    for k, v in inner.items():
                        if isinstance(v, list) and len(v) > 0 and isinstance(v[0], list):
                            klines = v
                            break
                if klines:
                    _PREFERRED_DOMAIN[:] = [domain]
                    return _normalize_klines(klines)
            except Exception:
                continue
            time.sleep(0.8)          # 单域失败后稍等再换域，避免连续触发频控
        if i < rounds - 1:
            time.sleep(min(20.0, 2.0 ** (i + 1)))  # 指数退避 2s→4s→8s，频控空返回多等一会再试
    return []


def fetch_etf_data(code, market, start_date='2016-01-01', end_date=None, retry=3):
    """拉取ETF日线（分段拉取突破单次640条上限，支持2016年至今约10年历史）"""
    if end_date is None:
        end_date = _today_cst()   # 原硬编码 '2026-12-31'，跨年后会截断新交易日
    symbol = f'{market}{code}'
    # 三域名 fallback（同属腾讯 fqkline 接口，口径完全一致，均为前复权）：
    #   proxy.finance.qq.com/ifzqgtimg（海外 runner 曾不可达）
    #   web.ifzq.gtimg.cn（本机 2026-12-05 稳定返回 HTTP 501 WAF 拦截页）
    #   ifzq.gtimg.cn（去掉 web 前缀的同接口域名，实测 200 且数据逐日一致）
    # 注意：域名后不要再带 /app —— 下方拼接的是 /appstock/app/fqkline/get，
    # 旧写法 'web.ifzq.gtimg.cn/app' 会拼成 .../app/appstock/... 返回 code=11 空数据。
    domains = ['proxy.finance.qq.com/ifzqgtimg', 'web.ifzq.gtimg.cn', 'ifzq.gtimg.cn']

    start_year = int(str(start_date)[:4])
    end_year = int(str(end_date)[:4])
    all_klines = []
    got_years = {}
    for year in range(start_year, end_year + 1):
        seg_start = f'{year}-01-01' if year > start_year else start_date
        seg_end = f'{year}-12-31' if year < end_year else end_date
        kl = _fetch_etf_segment(symbol, seg_start, seg_end, domains, retry)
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
                kl = _fetch_etf_segment(symbol, seg_start, seg_end, domains, retry)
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

    df = pd.DataFrame(all_klines, columns=['date', 'open', 'close', 'high', 'low', 'volume'])
    df['date'] = pd.to_datetime(df['date'])
    for col in ['open', 'close', 'high', 'low', 'volume']:
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df = df.drop_duplicates(subset=['date']).sort_values('date').reset_index(drop=True)
    df = df[(df['date'] >= pd.Timestamp(start_date)) & (df['date'] <= pd.Timestamp(end_date))]
    return df.reset_index(drop=True) if len(df) else None


def fetch_all_etf_data():
    """拉取全部ETF数据"""
    print("=" * 60)
    print("拉取全球多元资产ETF数据...")
    print("=" * 60)

    etf_data = {}
    for code, info in GLOBAL_ETF_POOL.items():
        print(f"  {info['name']}({code})...", end=' ')
        df = fetch_etf_data(code, info['market'])
        if df is not None and len(df) > 0:
            etf_data[code] = df
            print(f"{len(df)}条, {df['date'].iloc[0].date()}~{df['date'].iloc[-1].date()}")
        else:
            print("失败!")

    return etf_data


# ============================================================
# 风险平价模型
# ============================================================
def calc_volatility(prices_df, window=VOLATILITY_WINDOW):
    """计算年化波动率"""
    returns = prices_df.pct_change()
    vol = returns.rolling(window=window).std() * np.sqrt(252)
    return vol


def risk_parity_weights(vol_row, cov_matrix=None):
    """
    风险平价权重分配（考虑相关性）
    使用迭代法求解：使每个资产的风险贡献相等
    若cov_matrix为None则退化为1/波动率方法
    """
    valid_vol = vol_row.dropna()
    if len(valid_vol) == 0:
        return pd.Series(0, index=vol_row.index)

    valid_codes = valid_vol.index.tolist()

    if cov_matrix is not None and len(cov_matrix) > 0:
        # 考虑协方差矩阵的完整风险平价（迭代法）
        cov = cov_matrix.loc[valid_codes, valid_codes].values
        n = len(valid_codes)

        # 初始权重：1/波动率
        vols = np.array([valid_vol[c] for c in valid_codes])
        w = (1.0 / vols)
        w = w / w.sum()

        # 迭代优化：使风险贡献相等
        for _ in range(100):
            # 计算各资产风险贡献
            portfolio_var = w @ cov @ w
            if portfolio_var <= 0:
                break
            marginal_contrib = cov @ w
            risk_contrib = w * marginal_contrib
            target_contrib = portfolio_var / n  # 等贡献目标

            # 调整权重
            adj = np.sqrt(target_contrib / np.maximum(risk_contrib, 1e-10))
            w = w * adj
            w = w / w.sum()

        weights = pd.Series(w, index=valid_codes)
    else:
        # 退化：1/波动率方法
        inv_vol = 1.0 / valid_vol
        weights = inv_vol / inv_vol.sum()

    # 裁剪极端权重
    weights = weights.clip(upper=WEIGHT_CLIP)
    weights = weights / weights.sum()

    # 最小权重
    for code in weights.index:
        if weights[code] < MIN_WEIGHT:
            weights[code] = MIN_WEIGHT
    weights = weights / weights.sum()

    # 填充
    full_weights = pd.Series(0.0, index=vol_row.index)
    full_weights[weights.index] = weights
    return full_weights


# ============================================================
# 动量过滤
# ============================================================
def calc_momentum(prices_df, window=MOMENTUM_LOOKBACK):
    """计算过去N日动量（收益率）"""
    momentum = prices_df / prices_df.shift(window) - 1
    return momentum


# ============================================================
# 回测引擎
# ============================================================
def get_monthly_rebalance_dates(prices):
    """获取月频调仓日（每月第一个周五或月末）"""
    dates = []
    last_month = None
    for d in prices.index:
        if d.month != last_month:
            # 当月第一个交易日
            dates.append(d)
            last_month = d.month
    # 包含最后一天
    if prices.index[-1] not in dates:
        dates.append(prices.index[-1])
    return dates


def backtest_multi_asset(etf_data):
    """
    多元配置策略回测
    - 月频调仓
    - 风险平价模型分配权重
    - 动量过滤：剔除过去60日收益为负的标的
    """
    print("\n运行多元配置策略(风险平价)...")

    # 构建收盘价矩阵：日期取并集，各标的在"累计有效观测 >= MIN_DATA_POINTS"后才纳入
    #
    # 旧实现 `pd.DataFrame(close_dict).ffill().dropna()` 末位的 dropna() 等价于对所有
    # 标的做内连接：池子里只要有一个新上市标的（2025-11-13 上市的巴西ETF 159100），
    # 整段历史就会被压成该标的的存活期（实测从 ~10 年压到 254 天），
    # 且此后每新增一只新 ETF 都会再次缩短样本。
    # 改为：日期并集 + 可用性掩码，标的未上市期间权重恒为 0，不参与选股与配权。
    MIN_DATA_POINTS = 200
    skipped = []
    raw_close = {}
    for code, df in etf_data.items():
        s = df.set_index('date')['close']
        if len(s) < MIN_DATA_POINTS:
            skipped.append(f"{GLOBAL_ETF_POOL[code]['name']}({code}, {len(s)}天)")
            continue
        raw_close[code] = s
    if skipped:
        print(f"  跳过数据不足的标的: {', '.join(skipped)}")

    # 守卫：行情拉取大面积失败时，绝不静默发布"缺腿"组合
    # （例如债券/货币腿缺失会让组合风险特征完全变形，却被当成正常结果公布）
    MIN_POOL = 8
    if len(raw_close) < MIN_POOL:
        raise RuntimeError(
            f"可用标的仅 {len(raw_close)} 只（最低要求 {MIN_POOL} 只），"
            f"疑似行情接口频控或失败，本次跳过更新以免发布残缺组合")
    if not any(c in raw_close for c in ('511260', '511990')):
        raise RuntimeError("债券/货币腿（511260/511990）缺失，本次跳过更新以免风险特征失真")

    raw = pd.DataFrame(raw_close).sort_index()
    raw = raw[~raw.index.duplicated(keep='last')]
    prices = raw.ffill()

    # 可用性掩码：某标的累计有效观测达到 MIN_DATA_POINTS 后，才允许被配置
    avail = pd.DataFrame(False, index=raw.index, columns=raw.columns)
    for code in raw.columns:
        valid_idx = raw[code].dropna().index
        if len(valid_idx) < MIN_DATA_POINTS:
            continue
        avail.loc[avail.index >= valid_idx[MIN_DATA_POINTS - 1], code] = True

    keep = avail.any(axis=1)
    prices = prices.loc[keep]
    avail = avail.loc[keep]
    if len(prices) < 2:
        raise RuntimeError('可用交易日不足，无法回测（检查行情拉取是否成功）')
    print(f"  面板区间: {prices.index[0].date()} ~ {prices.index[-1].date()} "
          f"（{len(prices)} 个交易日 / {len(prices.columns)} 只标的）")

    # 计算波动率和动量
    vol_df = calc_volatility(prices)
    mom_df = calc_momentum(prices)
    # 计算滚动协方差矩阵（用于考虑相关性的风险平价）
    daily_returns_raw = prices.pct_change().fillna(0)
    cov_window = VOLATILITY_WINDOW  # 60日协方差窗口

    # 获取调仓日（月频）
    rebal_dates = get_monthly_rebalance_dates(prices)

    etf_codes = prices.columns.tolist()
    positions = pd.DataFrame(0.0, index=prices.index, columns=etf_codes + ['现金'])
    daily_returns = prices.pct_change().fillna(0)

    current_pos = {c: 0.0 for c in etf_codes}
    current_pos['现金'] = 1.0  # 初始全仓现金

    holdings_log = []

    for i in range(len(rebal_dates) - 1):
        date = rebal_dates[i]
        next_date = rebal_dates[i + 1]

        if i >= 3:  # 至少3个月后开始
            vol_row = vol_df.loc[date]
            mom_row = mom_df.loc[date]

            # 动量过滤：只保留动量>0的标的（债券/货币不参与动量过滤）
            BOND_CODES = ['511260', '511990']  # 债券和货币ETF
            # 未上市公司（或有效观测不足）不参与配置，权重恒为 0
            avail_row = avail.loc[date].reindex(vol_row.index).fillna(False).astype(bool)
            valid_mask = (mom_row > 0) & vol_row.notna() & (vol_row > 0) & avail_row
            # 只有权益/商品做动量过滤；债券/货币按下方的固定比例配置
            for c in BOND_CODES:
                if c in valid_mask.index:
                    valid_mask[c] = False
            valid_vol = vol_row[valid_mask]

            # 固定债券配置比例（walk-forward最优参数）
            BOND_ALLOC = 0.05  # 国债5%
            CASH_ALLOC = 0.05  # 货币5%
            EQUITY_ALLOC = 1.0 - BOND_ALLOC - CASH_ALLOC  # 权益/商品90%

            if len(valid_vol) >= 2:
                # 计算当日协方差矩阵（考虑相关性）
                ret_up_to_date = daily_returns_raw.loc[:date]
                if len(ret_up_to_date) > cov_window:
                    cov_matrix = ret_up_to_date.iloc[-cov_window:].cov() * 252
                else:
                    cov_matrix = None

                # 风险平价权重（在权益/商品标的内分配85%）
                weights = risk_parity_weights(vol_row[valid_mask], cov_matrix)
                weights = weights[weights > 0] * EQUITY_ALLOC  # 按比例缩放

                current_pos = {c: 0.0 for c in etf_codes}
                current_pos['现金'] = 0.0
                for code in weights.index:
                    current_pos[code] = float(weights[code])
                # 固定配置债券和货币
                if '511260' in etf_codes:
                    current_pos['511260'] = BOND_ALLOC
                if '511990' in etf_codes:
                    current_pos['511990'] = CASH_ALLOC
            elif len(valid_vol) >= 1:
                # 仅 1 只标的通过动量过滤：沿用原设计的"半仓现金 + 半仓该标的"防御配置。
                # 旧代码此处引用未定义变量 selected_codes（该分支一旦命中即 NameError，
                # 整个脚本崩溃、JSON 不更新 —— 这正是本策略停更 39 天的直接原因）。
                current_pos = {c: 0.0 for c in etf_codes}
                current_pos['现金'] = 0.5
                share = 0.5 / len(valid_vol)
                for code in valid_vol.index:
                    current_pos[code] = share
            else:
                # 全部权益/商品动量为负，配置债券+货币ETF（避险）
                current_pos = {c: 0.0 for c in etf_codes}
                current_pos['现金'] = 0.0
                # 配置国债和货币ETF
                bond_codes = [c for c in ['511260', '511990'] if c in etf_codes]
                for code in bond_codes:
                    current_pos[code] = 1.0 / len(bond_codes)

        # 记录持仓（转中文名）
        holding = {'date': date.strftime('%Y-%m-%d')}
        for c, v in current_pos.items():
            if c == '现金':
                holding['现金'] = round(v, 4)
            else:
                holding[GLOBAL_ETF_POOL[c]['name']] = round(v, 4)
        holdings_log.append(holding)

        # 设置持仓区间
        mask = (positions.index > date) & (positions.index <= next_date)
        for c in positions.columns:
            positions.loc[mask, c] = current_pos.get(c, 0.0)

    # 补最后一档持仓记录：循环右端点 rebal_dates[-1] 仅作 next_date 出现，
    # 会漏记最后一段持仓状态，导致前端持仓表看似"未更新"。此处补记以对齐 nav 末端。
    if rebal_dates:
        last_date = rebal_dates[-1]
        last_holding = {'date': last_date.strftime('%Y-%m-%d')}
        for c2, v in current_pos.items():
            if c2 == '现金':
                last_holding['现金'] = round(v, 4)
            else:
                last_holding[GLOBAL_ETF_POOL[c2]['name']] = round(v, 4)
        if not holdings_log or holdings_log[-1]['date'] != last_holding['date']:
            holdings_log.append(last_holding)
        mask = (positions.index > last_date)
        for c2 in positions.columns:
            positions.loc[mask, c2] = current_pos.get(c2, 0.0)

    # 计算策略收益
    strategy_returns = pd.Series(0.0, index=prices.index)
    for col in etf_codes:
        if col in positions.columns:
            strategy_returns += positions[col].shift(1) * daily_returns[col]

    strategy_returns = strategy_returns.fillna(0)

    # 交易成本
    pos_change = positions[etf_codes].diff().abs().sum(axis=1)
    strategy_returns -= pos_change * TRANSACTION_COST

    return strategy_returns, positions, prices, holdings_log


# ============================================================
# 指标计算
# ============================================================
def calc_nav(returns):
    return (1 + returns).cumprod()


def calc_metrics(returns, name=''):
    if len(returns) == 0:
        return {}
    nav = calc_nav(returns)
    total_return = float(nav.iloc[-1] - 1)
    days = len(returns)
    years = days / 252
    annual_return = (1 + total_return) ** (1 / years) - 1 if years > 0 else 0

    peak = nav.expanding().max()
    drawdown = (nav - peak) / peak
    max_drawdown = float(drawdown.min())

    rf = 0.02 / 252
    excess = returns - rf
    std = returns.std()
    sharpe = float(np.sqrt(252) * excess.mean() / std) if std > 0 else 0
    calmar = annual_return / abs(max_drawdown) if max_drawdown != 0 else 0
    win_rate = float((returns > 0).sum() / len(returns)) if len(returns) > 0 else 0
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


# ============================================================
# 输出JSON
# ============================================================
def save_strategy_json(returns, positions, holdings_log, metrics):
    """保存策略净值JSON"""
    nav = calc_nav(returns)
    nav_norm = nav / nav.iloc[0]
    from metrics_from_nav import compute_from_nav, METRICS_BASIS
    metrics = compute_from_nav(
        [float(v) for v in nav_norm.values],
        [d.strftime('%Y-%m-%d') for d in nav_norm.index],
        '多元配置(风险平价)', 'multi_asset', extra=metrics)

    current_holding = holdings_log[-1] if holdings_log else {}

    data = {
        'strategy_name': '多元配置(风险平价)',
        'strategy_type': 'multi_asset',
        'metrics': metrics,
        'metrics_basis': METRICS_BASIS,
        'current_holding': current_holding,
        'etf_pool': {k: {'name': v['name'], 'region': v['region']} for k, v in GLOBAL_ETF_POOL.items()},
        'nav': [
            {'date': d.strftime('%Y-%m-%d'), 'nav': round(float(v), 4)}
            for d, v in nav_norm.items()
        ],
        'holdings': holdings_log[-52:],
    }

    path = os.path.join(STRATEGY_DIR, 'multi_asset.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    print(f"  -> 已保存: {path}")
    return path


# ============================================================
# 主函数
# ============================================================
def main():
    os.makedirs(STRATEGY_DIR, exist_ok=True)

    # 1. 拉取数据
    etf_data = fetch_all_etf_data()

    if len(etf_data) < 5:
        print("\n错误: ETF数据不足!")
        sys.exit(1)

    # 2. 回测
    returns, positions, prices, holdings_log = backtest_multi_asset(etf_data)

    # 3. 计算指标
    metrics = calc_metrics(returns, '多元配置(风险平价)')
    metrics['strategy_type'] = 'multi_asset'
    metrics['description'] = '风险平价模型，12只全球ETF月频再平衡，动量过滤'

    # 4. 保存JSON
    save_strategy_json(returns, positions, holdings_log, metrics)

    # 5. 打印结果
    print("\n" + "=" * 60)
    print("多元配置策略回测结果")
    print("=" * 60)
    print(f"  策略: {metrics['name']}")
    print(f"  总收益: {metrics['total_return']}%")
    print(f"  年化: {metrics['annual_return']}%")
    print(f"  最大回撤: {metrics['max_drawdown']}%")
    print(f"  夏普: {metrics['sharpe']}")
    print(f"  Calmar: {metrics['calmar']}")
    print(f"  胜率: {metrics['win_rate']}%")
    print(f"  波动率: {metrics['volatility']}%")
    print(f"  区间: {metrics['start_date']} ~ {metrics['end_date']} ({metrics['trading_days']}交易日)")

    # 当前持仓
    if holdings_log:
        latest = holdings_log[-1]
        print(f"\n  最新持仓 ({latest['date']}):")
        for k, v in latest.items():
            if k != 'date' and v > 0:
                print(f"    {k}: {v*100:.1f}%")

    return metrics


if __name__ == '__main__':
    main()
