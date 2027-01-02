#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
红利低波 + 纳指ETF 等权半年再平衡策略（零依赖，纯标准库）
=========================================================

标的：
  - 红利低波ETF (512890, sh)  —— A股高股息低波动，防御端
  - 纳指ETF     (513100, sh)  —— 美股科技成长，进攻端

规则：
  - 目标权重恒为 50% / 50%
  - 每半年再平衡一次：到达再平衡日（每年 6 月与 12 月的最后一个交易日），
    按目标权重把漂移的权重调回等权
  - 半年内权重自然漂移，不做任何干预（无止盈止损、无阈值触发）

口径：
  - T 日收盘判定，T+1 日按开盘价执行调仓（无前视偏差）
  - 单边交易成本 TRANSACTION_COST，卖出与买入两侧分别计提
  - 净值 = 组合总市值 / 初始资金，起点归一化为 1.00

输出：
  data/strategies/dividend_nasdaq_equal.json
    含 params / metrics / nav / holdings（调仓明细）/ current_holding
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, date, timedelta, timezone

# ============================================================
# 策略参数配置
# ============================================================
STRATEGY_TYPE = 'dividend_nasdaq_equal'
STRATEGY_NAME = '红利低波+纳指等权(半年再平衡)'

ASSETS = {
    '512890': {'name': '红利低波ETF', 'fullname': '红利低波ETF华泰柏瑞', 'market': 'sh',
               'role': '防御端 · A股高股息低波动'},
    '513100': {'name': '纳指ETF', 'fullname': '纳指ETF国泰', 'market': 'sh',
               'role': '进攻端 · 美股科技成长'},
}

TARGET_WEIGHTS = {'512890': 0.5, '513100': 0.5}

# 各标的预期首个交易日（用于校验数据完整性，防止起点静默漂移）
EXPECTED_START = {
    '512890': '2019-01-18',   # 红利低波ETF 成立日
    '513100': '2019-01-02',   # 纳指ETF 在回测区间内的首个交易日
}

# 再平衡周期：每半年一次，落在 6 月与 12 月的最后一个交易日
REBALANCE_MONTHS = (6, 12)
REBALANCE_FREQ = '半年（每年6月/12月最后一个交易日）'

TRANSACTION_COST = 0.001      # 单边 0.1%
INITIAL_CAPITAL = 1_000_000.0
START_DATE = '2019-01-01'     # 实际起点受 512890 成立日（2019-01-18）约束
END_DATE = datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d')  # 原硬编码 '2026-12-31'，跨年后会截断新交易日

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
# 三个域名同属腾讯 fqkline 接口，返回口径完全一致（qfqday 前复权），
# 因此可以互相兜底，不存在复权基准不一致的问题。
#   - proxy.finance.qq.com/ifzqgtimg ：海外 runner 曾不可达
#   - web.ifzq.gtimg.cn              ：本机 2026-12-05 稳定返回 HTTP 501（WAF 拦截页）
#   - ifzq.gtimg.cn                  ：去掉 web 前缀的同接口域名，实测 200 且返回完整 qfqday
DOMAINS = ['proxy.finance.qq.com/ifzqgtimg', 'web.ifzq.gtimg.cn', 'ifzq.gtimg.cn']

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_DIR = os.path.join(BASE_DIR, 'data')
STRATEGY_DIR = os.path.join(OUTPUT_DIR, 'strategies')


# ============================================================
# 数据获取
# ============================================================
# ------------------------------------------------------------
# 备用源结论（2026-12-05 定稿，替换原东方财富方案）
# ------------------------------------------------------------
# 1) 东方财富 push2his 不可用：该主机连接被直接重置。push2.eastmoney.com 正常
#    （HTTP 200），但 push2his.eastmoney.com 无论 http/https、是否带 ut/Referer
#    均返回 http_code=000 / RemoteDisconnected，K 线拿不到。
# 2) 新浪 CN_MarketData.getKLineData 可用（单次 2000 条，覆盖 512890 全历史），
#    但它返回【不复权】价格，而本策略主源是【前复权】：
#      最近交易日两者相同（已用 Wind 前复权逐日核对 2026-11-25~12-04 八个交易日，
#      512890/513100 全部一致），但历史段差异巨大
#      （512890 在 2019-01-18：前复权 0.490 vs 不复权 1.003）。
#    若用「本地前复权缓存 + 新浪补新交易日」的方式兜底，一旦缓存基准日之后
#    发生现金分红，历史前复权需要整体重算，而不复权数据无法识别这一事件，
#    会静默写入口径错误的数据。该方案已废弃。
# 3) 最终方案：增加同接口的第三个腾讯域名 ifzq.gtimg.cn。实测返回完整 qfqday，
#    与 Wind 前复权一致（512890 2024-12-31 / 2026-12-01 完全相同；
#    2019-01-18 腾讯 0.502 vs Wind 0.490，属腾讯与 Wind 的既有口径微差）。
#    同源同口径，无需任何复权换算，也不引入除权风险。
#    代价：三个域名全部不可用时本策略当日不更新（保留上一次正确数据），
#    而不是用口径不一致的数据凑数。


# 域名健康度：成功过的域名排到最前，避免每段都先撞 501（既慢又容易被限流）
_PREFERRED_DOMAIN = []


def _ordered_domains():
    if _PREFERRED_DOMAIN and _PREFERRED_DOMAIN[0] in DOMAINS:
        p = _PREFERRED_DOMAIN[0]
        return [p] + [d for d in DOMAINS if d != p]
    return list(DOMAINS)


def _fetch_segment_tencent(symbol, start, end, adjust='qfq', retry=3):
    """腾讯行情单段日线。单次上限 640 条，故调用方按年分段。"""
    rounds = max(retry, 4)   # 2026-12-31 加固：分段重试 3 轮 → 4 轮
    for attempt in range(rounds):
        for domain in _ordered_domains():
            url = (f'https://{domain}/appstock/app/fqkline/get'
                   f'?param={symbol},day,{start},{end},640,{adjust}')
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                raw = urllib.request.urlopen(req, timeout=25).read().decode('utf-8')
                j = json.loads(raw)
                d = (j.get('data') or {}).get(symbol) or {}
                klines = d.get('qfqday') or d.get('day') or []
                if klines:
                    _PREFERRED_DOMAIN[:] = [domain]
                    return klines
            except Exception:
                continue
        if attempt < rounds - 1:
            time.sleep(min(20.0, 2.0 ** (attempt + 1)))  # 指数退避 2s→4s→8s
    return []


def _fetch_tencent_full(symbol, start_date, end_date, adjust):
    """腾讯全量分段拉取（三个同口径域名轮询 + 缺失年份二次补拉）。

    可靠性约束（重要）：
      腾讯接口对某些早期年份段会返回 HTTPError（web.ifzq.gtimg.cn 在本机
      稳定返回 HTTP 501 WAF 拦截页），_fetch_segment_tencent 会静默返回空列表。
      若不校验，回测起点会悄悄漂移（512890 曾从 2019-01-18 漂到 2020-01-02），
      导致年化等指标大幅失真且两次运行结果不一致。因此这里把「分段缺失」升级为
      显式异常，并加了熔断：连续两段为空即判定接口整体不可用，避免 8 年 × 重试
      的长等待。

      二次补拉（2026-12-05 新增）：整轮日更会连发上千个请求，腾讯会按频次限流，
      表现为个别年份分段随机返回空（当日 sh513100 缺 2019/2022 两段，单独重跑
      却正常）。因此首轮缺失的年份先等待再补拉两轮，仍缺失才报错。
    """
    start_year = int(start_date[:4])
    end_year = int(end_date[:4])

    def seg_range(year):
        return (f'{year}-01-01' if year > start_year else start_date,
                f'{year}-12-31' if year < end_year else end_date)

    rows = {}
    missing_years = []
    consecutive_empty = 0
    for year in range(start_year, end_year + 1):
        seg_start, seg_end = seg_range(year)
        klines = _fetch_segment_tencent(symbol, seg_start, seg_end, adjust)
        if not klines and consecutive_empty >= 1:
            # 2026-12-31 加固：熔断前长等待重拉一次。频控也会造成连续空段
            # （12-28 sh512890 即如此，同轮其他策略取数正常），直接判定整体
            # 不可用会白白停更一天；等 30s 让频控窗口过去再试，仍空才熔断。
            print(f'    ! {symbol} 连续分段返回空，等待 30s 后重拉 {year} 段再判定')
            time.sleep(30)
            klines = _fetch_segment_tencent(symbol, seg_start, seg_end, adjust)
        if not klines:
            consecutive_empty += 1
            if consecutive_empty >= 2:
                raise RuntimeError(
                    f'{symbol} 腾讯接口连续 {consecutive_empty} 个年度分段返回空'
                    f'（已轮询 {len(DOMAINS)} 个域名），判定整体不可用'
                )
            # 末年（当年）可能尚未结束，允许为空；历史年份缺失先记下、稍后补拉
            if year < end_year:
                missing_years.append(year)
            continue
        consecutive_empty = 0
        for r in klines:
            try:
                rows[r[0]] = {'open': float(r[1]), 'close': float(r[2])}
            except (ValueError, IndexError):
                continue

    # 二次补拉：限流造成的随机空段，等待后再试三轮（2026-12-31 加固：间隔拉长）
    for wait in (10, 30, 60):
        if not missing_years:
            break
        print(f'    ! {symbol} 首轮缺失年份 {missing_years}，等待 {wait}s 后补拉')
        time.sleep(wait)
        still_missing = []
        for year in missing_years:
            seg_start, seg_end = seg_range(year)
            klines = _fetch_segment_tencent(symbol, seg_start, seg_end, adjust)
            if not klines:
                still_missing.append(year)
                continue
            for r in klines:
                try:
                    rows[r[0]] = {'open': float(r[1]), 'close': float(r[2])}
                except (ValueError, IndexError):
                    continue
        missing_years = still_missing

    if missing_years:
        raise RuntimeError(
            f'{symbol} 历史分段缺失年份 {missing_years}（首轮与三轮补拉均返回空），'
            f'回测起点会漂移、指标失真，本次中止以避免写入错误数据'
        )
    return rows


def fetch_kline(code, market, start_date=START_DATE, end_date=END_DATE, adjust='qfq',
                expected_start=None):
    """拉取完整前复权日线。

    返回 dict: { 'YYYY-MM-DD': {'open': float, 'close': float} }

    只使用腾讯同口径域名（见文件头「备用源结论」）。三个域名全部不可用时抛错，
    由调用方记录失败并保留上一次正确数据，不做跨口径兜底。
    """
    symbol = f'{market}{code}'
    rows = _fetch_tencent_full(symbol, start_date, end_date, adjust)
    if not rows:
        return None

    out = {d: v for d, v in rows.items() if start_date <= d <= end_date}
    if not out:
        return None

    if expected_start:
        first = min(out)
        if first > expected_start:
            raise RuntimeError(
                f'{symbol} 首个交易日 {first} 晚于预期 {expected_start}，'
                f'数据不完整，本次中止'
            )
    return out


# ============================================================
# 再平衡日判定
# ============================================================
def rebalance_dates(dates):
    """返回再平衡日集合：每年 6 月与 12 月的最后一个交易日。

    用「月度最后一个交易日」而非固定日期，避免落在周末或休市日。
    dates 必须已升序排列。
    """
    last_of_month = {}
    for d in dates:
        last_of_month[(d[:4], int(d[5:7]))] = d
    return {d for (y, m), d in last_of_month.items() if m in REBALANCE_MONTHS}


# ============================================================
# 回测主流程
# ============================================================
def backtest(prices):
    """执行回测。

    参数：
      prices : dict[code] -> dict[date] -> {'open','close'}
    返回：
      nav(list), holdings(list), metrics(dict), current_holding(dict), trades(list)
    """
    codes = list(ASSETS.keys())
    common = set(prices[codes[0]].keys())
    for c in codes[1:]:
        common &= set(prices[c].keys())
    dates = sorted(common)
    if len(dates) < 2:
        raise RuntimeError('两只标的共同交易日不足，无法回测')

    rb_dates = rebalance_dates(dates)

    cash = INITIAL_CAPITAL
    shares = {c: 0.0 for c in codes}
    nav_records = []
    holdings = []
    trades = []
    pending = False          # T 日收盘判定 → T+1 开盘执行
    prev_dt = None

    for i, dt in enumerate(dates):
        px_o = {c: prices[c][dt]['open'] for c in codes}
        px_c = {c: prices[c][dt]['close'] for c in codes}

        # ---- T+1 开盘执行上一日判定的再平衡 ----
        if pending:
            total = cash + sum(shares[c] * px_o[c] for c in codes)
            before_w = {c: (shares[c] * px_o[c]) / total if total > 0 else 0.0 for c in codes}

            legs = []
            cost_total = 0.0
            for c in codes:
                cur_val = shares[c] * px_o[c]
                diff = total * TARGET_WEIGHTS[c] - cur_val
                if abs(diff) < 1e-6:
                    continue
                if diff > 0:      # 买入
                    cost = diff * TRANSACTION_COST
                    shares[c] += (diff - cost) / px_o[c]
                    cash -= diff
                    legs.append({'asset': ASSETS[c]['name'], 'code': c, 'action': 'buy',
                                 'amount': round(diff, 2), 'price': round(px_o[c], 4),
                                 'cost': round(cost, 2)})
                    cost_total += cost
                else:             # 卖出
                    sell_val = -diff
                    cost = sell_val * TRANSACTION_COST
                    shares[c] -= sell_val / px_o[c]
                    cash += sell_val - cost
                    legs.append({'asset': ASSETS[c]['name'], 'code': c, 'action': 'sell',
                                 'amount': round(sell_val, 2), 'price': round(px_o[c], 4),
                                 'cost': round(cost, 2)})
                    cost_total += cost

            after_total = cash + sum(shares[c] * px_o[c] for c in codes)
            after_w = {c: (shares[c] * px_o[c]) / after_total if after_total > 0 else 0.0
                       for c in codes}

            if legs:
                holdings.append({
                    'date': dt,
                    'signal_date': prev_dt,
                    'action': 'rebalance',
                    # 顶层扁平权重（调后）：兼容站点 renderHoldingsTable 的权重矩阵格式
                    **{ASSETS[c]['name']: round(after_w[c], 4) for c in codes},
                    'weights_before': {ASSETS[c]['name']: round(before_w[c], 4) for c in codes},
                    'weights_after': {ASSETS[c]['name']: round(after_w[c], 4) for c in codes},
                    'drift_before': {ASSETS[c]['name']: round(before_w[c] - TARGET_WEIGHTS[c], 4)
                                     for c in codes},
                    'trades': legs,
                    'cost_total': round(cost_total, 2),
                    'portfolio_value': round(after_total, 2),
                })
                trades.extend(legs)
            pending = False

        # ---- 首日建仓（按目标权重等权买入）----
        # 注意：必须先锁定初始总资金再分配。
        # 若边买边扣 cash，第二只资产会拿到「剩余现金的一半」而非目标权重，
        # 导致首日实际权重偏离 50/50（曾出现 50% / 25% 的错误）。
        if i == 0:
            legs = []
            cost_total = 0.0
            base_capital = cash
            for c in codes:
                target_val = base_capital * TARGET_WEIGHTS[c]
                cost = target_val * TRANSACTION_COST
                shares[c] = (target_val - cost) / px_o[c]
                cash -= target_val
                legs.append({'asset': ASSETS[c]['name'], 'code': c, 'action': 'buy',
                             'amount': round(target_val, 2), 'price': round(px_o[c], 4),
                             'cost': round(cost, 2)})
                cost_total += cost
            trades.extend(legs)
            holdings.append({
                'date': dt,
                'signal_date': dt,
                'action': 'init',
                # 顶层扁平权重：兼容站点 renderHoldingsTable 的权重矩阵格式
                **{ASSETS[c]['name']: TARGET_WEIGHTS[c] for c in codes},
                'weights_before': {ASSETS[c]['name']: 0.0 for c in codes},
                'weights_after': {ASSETS[c]['name']: TARGET_WEIGHTS[c] for c in codes},
                'drift_before': {ASSETS[c]['name']: 0.0 for c in codes},
                'trades': legs,
                'cost_total': round(cost_total, 2),
                'portfolio_value': round(cash + sum(shares[c] * px_o[c] for c in codes), 2),
            })

        # ---- 收盘结算净值 ----
        total_close = cash + sum(shares[c] * px_c[c] for c in codes)
        nav_records.append({'date': dt, 'nav': total_close / INITIAL_CAPITAL})

        # ---- 收盘判定：当日是再平衡日 → 标记次日执行 ----
        if dt in rb_dates and i < len(dates) - 1:
            pending = True
        prev_dt = dt

    # 当前持仓（按最新收盘）
    last_dt = dates[-1]
    last_px = {c: prices[c][last_dt]['close'] for c in codes}
    total_last = cash + sum(shares[c] * last_px[c] for c in codes)
    current_holding = {'date': last_dt}
    for c in codes:
        current_holding[ASSETS[c]['name']] = round((shares[c] * last_px[c]) / total_last, 4)
    current_holding['note'] = '权重按最新收盘价计算；下次再平衡为下一个6月/12月最后交易日'

    # 归一化：站点统一口径要求 nav 首值严格为 1.00（见 scripts/audit_data.py 的 NAV_BASE 校验）。
    # 本策略首日按开盘建仓、收盘结算，首日已含涨跌，原始首值会略高于 1.0；
    # 这里整体除以首值，等价于把首日收益计入后续序列，不改变任何一日的相对涨跌。
    base = nav_records[0]['nav']
    for r in nav_records:
        r['nav'] = r['nav'] / base

    metrics = calc_metrics(nav_records, STRATEGY_NAME)
    metrics['strategy_type'] = STRATEGY_TYPE
    return nav_records, holdings, metrics, current_holding, trades


# ============================================================
# 指标计算（与站点统一口径：由 nav 反算）
# ============================================================
def _stdev(xs, ddof=1):
    n = len(xs)
    if n <= ddof:
        return 0.0
    m = sum(xs) / n
    return (sum((x - m) ** 2 for x in xs) / (n - ddof)) ** 0.5


def calc_metrics(nav_records, name):
    dates = [r['date'] for r in nav_records]
    vals = [r['nav'] for r in nav_records]
    n = len(vals) - 1
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]

    total = vals[-1] / vals[0] - 1
    annual = (1 + total) ** (252.0 / n) - 1 if n > 0 else 0.0
    rf = 0.02 / 252
    std = _stdev(rets)
    mean = sum(rets) / len(rets) if rets else 0.0
    sharpe = (252 ** 0.5) * (mean - rf) / std if std > 0 else 0.0

    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v - peak) / peak)
    calmar = annual / abs(mdd) if mdd < 0 else 0.0

    downside = [r for r in rets if r < rf]
    dstd = _stdev(downside)
    sortino = (252 ** 0.5) * (mean - rf) / dstd if dstd > 0 else 0.0

    win = (sum(1 for r in rets if r > 0) / len(rets) * 100) if rets else 0.0

    return {
        'name': name,
        'total_return': round(total * 100, 2),
        'annual_return': round(annual * 100, 2),
        'max_drawdown': round(mdd * 100, 2),
        'sharpe': round(sharpe, 3),
        'calmar': round(calmar, 3),
        'sortino': round(sortino, 3),
        'win_rate': round(win, 2),
        'volatility': round(std * (252 ** 0.5) * 100, 2),
        'start_date': dates[0],
        'end_date': dates[-1],
        'trading_days': n,
        'sample_days': len(vals),
    }


# ============================================================
# 输出
# ============================================================
def save_json(nav_records, holdings, metrics, current_holding):
    os.makedirs(STRATEGY_DIR, exist_ok=True)
    jdata = {
        'strategy_name': STRATEGY_NAME,
        'strategy_type': STRATEGY_TYPE,
        'params': {
            'assets': {c: {'name': v['name'], 'fullname': v['fullname'],
                           'market': v['market'], 'role': v['role']}
                       for c, v in ASSETS.items()},
            'target_weights': {ASSETS[c]['name']: w for c, w in TARGET_WEIGHTS.items()},
            'rebalance_freq': REBALANCE_FREQ,
            'rebalance_months': list(REBALANCE_MONTHS),
            'rebalance_rule': '再平衡日收盘判定，T+1 开盘执行；半年内权重自然漂移不干预',
            'transaction_cost': f'{TRANSACTION_COST * 100}%（单边，卖出与买入分别计提）',
            'initial_capital': INITIAL_CAPITAL,
        },
        'metrics_basis': ('全部指标由 nav 净值序列反算：n=len(nav)-1 个日收益，252 交易日年化，'
                          'rf=2%/252，样本标准差 ddof=1；与 scripts/metrics_from_nav.py 口径一致。'),
        'metrics': metrics,
        'nav': [{'date': r['date'], 'nav': round(r['nav'], 6)} for r in nav_records],
        'holdings': holdings,
        'current_holding': current_holding,
    }
    path = os.path.join(STRATEGY_DIR, f'{STRATEGY_TYPE}.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(jdata, f, ensure_ascii=False, indent=2)
    print(f'  -> 已保存: {path}')
    return path


def main():
    print('=' * 70)
    print(f'回测：{STRATEGY_NAME}')
    print('=' * 70)

    print('\n=== 拉取行情 ===')
    prices = {}
    for code, info in ASSETS.items():
        print(f"  拉取 {info['fullname']}({code})...")
        d = fetch_kline(code, info['market'], expected_start=EXPECTED_START.get(code))
        if not d:
            print(f'    X {code} 数据获取失败')
            sys.exit(1)
        ds = sorted(d.keys())
        print(f'    -> {len(d)}条, {ds[0]} ~ {ds[-1]}')
        prices[code] = d

    print('\n=== 执行回测 ===')
    nav, holdings, metrics, current_holding, trades = backtest(prices)

    print(f"  区间 {metrics['start_date']} ~ {metrics['end_date']}（{metrics['trading_days']}个交易日）")
    print(f"  总收益 {metrics['total_return']}%  年化 {metrics['annual_return']}%  "
          f"最大回撤 {metrics['max_drawdown']}%")
    print(f"  夏普 {metrics['sharpe']}  Calmar {metrics['calmar']}  "
          f"索提诺 {metrics['sortino']}  波动 {metrics['volatility']}%  胜率 {metrics['win_rate']}%")
    print(f'  再平衡次数: {sum(1 for h in holdings if h["action"] == "rebalance")}')

    print('\n=== 调仓明细 ===')
    for h in holdings:
        print(f"  {h['date']} [{h['action']}] 信号日 {h['signal_date']}")
        print(f"      调前 {h['weights_before']}")
        print(f"      调后 {h['weights_after']}")
        print(f"      成本 {h['cost_total']} 元  组合市值 {h['portfolio_value']:,.2f} 元")
        for t in h['trades']:
            print(f"        {t['action']:>4} {t['asset']:<8} {t['amount']:>12,.2f}元 "
                  f"@ {t['price']}  成本 {t['cost']} 元")

    print('\n=== 当前持仓 ===')
    print(' ', current_holding)

    save_json(nav, holdings, metrics, current_holding)
    print('\n完成')


if __name__ == '__main__':
    main()
