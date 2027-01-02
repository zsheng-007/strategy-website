#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V4 复合策略（零依赖，纯标准库）
=========================================================

定版：2026-12-31（A5 / B2.5 / C2.5，10 层仓）。2027-01-02 上线本站，
替换已退役的动量轮动策略；以后策略更新版本时同步变更本脚本与页面说明。

结构：
  - A 防守仓 5 层：红利低波512890 : 黄金518880 : 国债511010 : 货币511880
    = 2.5 : 1 : 0.5 : 0.5（占总仓位约 27.8% / 11.1% / 5.6% / 5.6%）
  - B 进攻仓 2.5 层（25%）：纳指 ETF 固定比例
  - C 机动仓 2.5 层（25%）：纳指 vs 创业板50(159949) 12 月（252 交易日）
    动量全仓较强者；双负转 A 防守仓内部配比。每月第一个交易日检查，
    信号用前一交易日数据。

口径（与规则手册回测一致）：
  - 数据源：东方财富累计净值（pingzhongdata 的 Data_ACWorthTrend），
    含分红再投资的总回报口径；2019-07 起，月度再平衡近似
    （月内按目标权重计日收益），净值起点归一化为 1.00。
  - 净值口径不含纳指 ETF 场内溢价损益。实盘规则另有溢价门控：
    纳指溢价 >3% 时禁止新买入（未买部分停货币），执行标的在主要纳指
    ETF 中选溢价最低者；门控不进入本站回测净值。
  - 参考基准：50% 红利低波 + 50% 标普500，月度再平衡（手册口径，
    本站基准图仍用中证红利 / 标普500）。
  - 指标由 nav 序列按全站统一口径反算（scripts/metrics_from_nav.py）。

完整性守卫：任一标的取数失败、历史不足 252 个交易日动量窗口、
或共同交易日过少时抛错中止，绝不写坏数据（保留上一次正确 JSON）。

输出：data/strategies/v4_composite.json
  含 params / metrics / nav / holdings（月度）/ current_holding
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from metrics_from_nav import compute_from_nav, METRICS_BASIS  # noqa: E402

STRATEGY_TYPE = 'v4_composite'
STRATEGY_NAME = 'V4复合策略'
VERSION = 'V4'
FROZEN_DATE = '2026-12-31'
START_DATE = '2019-07-01'
MOMENTUM_DAYS = 252

ASSETS = {
    '512890': {'name': '红利低波ETF', 'fullname': '红利低波ETF华泰柏瑞', 'market': 'sh',
               'role': 'A防守仓 · 高股息低波动'},
    '518880': {'name': '黄金ETF', 'fullname': '黄金ETF华安', 'market': 'sh',
               'role': 'A防守仓 · 避险对冲'},
    '511010': {'name': '国债ETF', 'fullname': '国债ETF国泰', 'market': 'sh',
               'role': 'A防守仓 · 利率债'},
    '511880': {'name': '货币ETF', 'fullname': '货币ETF银华', 'market': 'sh',
               'role': 'A防守仓 · 现金管理（溢价门控时亦承接未买入的B/C资金）'},
    '513100': {'name': '纳指ETF', 'fullname': '纳指ETF国泰', 'market': 'sh',
               'role': 'B进攻仓固定比例 + C机动仓动量候选'},
    '159949': {'name': '创业板50ETF', 'fullname': '创业板50ETF华安', 'market': 'sz',
               'role': 'C机动仓动量候选'},
}

# A 防守仓内部配比（层数）；A 共 5 层
A_LAYERS = {'512890': 2.5, '518880': 1.0, '511010': 0.5, '511880': 0.5}
A_TOTAL_LAYERS = 5.0
B_LAYERS = 2.5
C_LAYERS = 2.5
TOTAL_LAYERS = 10.0

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRATEGY_DIR = os.path.join(BASE_DIR, 'data', 'strategies')


# ============================================================
# 数据获取：东方财富累计净值
# ============================================================
def fetch_ac_worth(code, retry=4):
    """拉取单只基金累计净值序列，返回 dict[date_str] -> float。

    失败重试后仍无数据则抛错，由调用方登记失败并保留上一次正确数据，
    不做跨口径兜底（与站内其他策略的完整性守卫原则一致）。
    """
    url = f'https://fund.eastmoney.com/pingzhongdata/{code}.js'
    last_err = None
    for attempt in range(retry):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            raw = urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'ignore')
            m = re.search(r'Data_ACWorthTrend\s*=\s*(\[\[.*?\]\]);', raw, re.S)
            if not m:
                raise RuntimeError('响应中无 Data_ACWorthTrend 字段')
            rows = json.loads(m.group(1))
            out = {}
            for ts_ms, val in rows:
                # 时间戳为北京时间零点，直接按 UTC 转换会退到前一天（周日），须 +8h
                d = datetime.fromtimestamp(ts_ms / 1000 + 8 * 3600,
                                           tz=timezone.utc).strftime('%Y-%m-%d')
                if val and float(val) > 0:
                    out[d] = float(val)
            if len(out) < MOMENTUM_DAYS + 60:
                raise RuntimeError(f'累计净值仅 {len(out)} 条，不足动量窗口')
            return out
        except Exception as e:  # noqa: BLE001 - 重试后统一抛错
            last_err = e
            if attempt < retry - 1:
                time.sleep(min(20.0, 2.0 ** (attempt + 1)))
    raise RuntimeError(f'{code} 东方财富累计净值获取失败: {last_err}')


# ============================================================
# 策略逻辑
# ============================================================
def target_weights(c_asset):
    """给定 C 机动仓指向，返回全组合目标权重 dict[code] -> weight。

    c_asset: '513100' / '159949' / 'defensive'（双负转 A 防守配比）
    """
    w = {c: 0.0 for c in ASSETS}
    # A 内部比 2.5:1:0.5:0.5 合计 4.5 份，须按 A 总层数 5 缩放：
    # 红利低波 = 5×(2.5/4.5)/10 ≈ 27.8%，黄金 ≈ 11.1%，国债/货币各 ≈ 5.6%
    a_inner_total = sum(A_LAYERS.values())
    for code, layers in A_LAYERS.items():
        w[code] += (A_TOTAL_LAYERS / TOTAL_LAYERS) * (layers / a_inner_total)
    w['513100'] += B_LAYERS / TOTAL_LAYERS
    if c_asset == 'defensive':
        for code, layers in A_LAYERS.items():
            w[code] += (C_LAYERS / TOTAL_LAYERS) * (layers / a_inner_total)
    else:
        w[c_asset] += C_LAYERS / TOTAL_LAYERS
    return w


def momentum(series, dates_sorted, asof_idx):
    """截至 dates_sorted[asof_idx] 的 252 交易日收益（用该标的自身净值日历）。"""
    if asof_idx < MOMENTUM_DAYS:
        return None
    end = series[dates_sorted[asof_idx]]
    start = series[dates_sorted[asof_idx - MOMENTUM_DAYS]]
    return end / start - 1.0


def backtest(prices):
    """prices: dict[code] -> dict[date] -> 累计净值。返回 nav/holdings/metrics/current。"""
    # 共同交易日（QDII 净值滞后，取交集保证同窗口；起点 2019-07-01）
    common = None
    for code in ASSETS:
        ds = set(prices[code].keys())
        common = ds if common is None else (common & ds)
    dates = sorted(d for d in common if d >= START_DATE)
    if len(dates) < 252:
        raise RuntimeError(f'共同交易日仅 {len(dates)} 天，不足一年，中止以避免写入错误数据')

    # 动量候选各自的净值日历（信号用前一交易日数据）
    cand = {}
    for code in ('513100', '159949'):
        ds = sorted(prices[code].keys())
        cand[code] = (ds, {d: i for i, d in enumerate(ds)})

    def signal(prev_date):
        """用 <= prev_date 的最新净值算 12 月动量，返回 (c_asset, m_nasdaq, m_cyb50)。"""
        ms = {}
        for code, (ds, pos) in cand.items():
            # prev_date 可能不在该标的日历上（QDII 滞后），取不晚于它的最后一日
            idx = pos.get(prev_date)
            if idx is None:
                prior = [d for d in ds if d <= prev_date]
                if not prior:
                    raise RuntimeError(f'{code} 在 {prev_date} 前无净值数据')
                idx = pos[prior[-1]]
            ms[code] = momentum(prices[code], ds, idx)
            if ms[code] is None:
                raise RuntimeError(f'{code} 动量窗口不足（{prev_date}）')
        if max(ms.values()) < 0:
            return 'defensive', ms['513100'], ms['159949']
        return ('513100' if ms['513100'] >= ms['159949'] else '159949'), ms['513100'], ms['159949']

    # 月度再平衡：每月第一个共同交易日定权重（信号用前一交易日），月内不变
    nav_records = [{'date': dates[0], 'nav': 1.0}]
    holdings = []
    weights = None
    cur_month = None
    nav_val = 1.0
    for i, dt in enumerate(dates):
        month = dt[:7]
        if month != cur_month:
            cur_month = month
            prev_date = dates[i - 1] if i > 0 else dt
            c_asset, m_nas, m_cyb = signal(prev_date)
            weights = target_weights(c_asset)
            holdings.append({
                'date': dt,
                'signal_date': prev_date,
                'action': 'init' if i == 0 else 'rebalance',
                **{ASSETS[c]['name']: round(weights[c], 4) for c in ASSETS},
                'c_sleeve': ('A防守配比（双负）' if c_asset == 'defensive'
                             else ASSETS[c_asset]['name']),
                'momentum_12m': {'纳指ETF': round(m_nas, 4), '创业板50ETF': round(m_cyb, 4)},
            })
        if i == 0:
            continue
        prev = dates[i - 1]
        day_ret = sum(weights[c] * (prices[c][dt] / prices[c][prev] - 1.0) for c in ASSETS)
        nav_val *= (1.0 + day_ret)
        nav_records.append({'date': dt, 'nav': nav_val})

    # 当前持仓：最新月度目标权重（月度再平衡近似口径）
    last = holdings[-1]
    current_holding = {'date': dates[-1]}
    for c in ASSETS:
        current_holding[ASSETS[c]['name']] = last[ASSETS[c]['name']]
    current_holding['note'] = (f"C机动仓指向{last['c_sleeve']}；目标权重为月度再平衡口径，"
                               '实盘纳指溢价>3%时B/C新买入以货币替代（门控不进入回测净值）')

    vals = [r['nav'] for r in nav_records]
    ds = [r['date'] for r in nav_records]
    metrics = compute_from_nav(vals, ds, STRATEGY_NAME, STRATEGY_TYPE,
                               extra={'sortino': _sortino(vals)})
    return nav_records, holdings, metrics, current_holding


def _sortino(vals):
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
    rf = 0.02 / 252
    mean = sum(rets) / len(rets)
    downside = [r for r in rets if r < rf]
    if len(downside) <= 1:
        return 0.0
    m = sum(downside) / len(downside)
    dstd = (sum((x - m) ** 2 for x in downside) / (len(downside) - 1)) ** 0.5
    return round((252 ** 0.5) * (mean - rf) / dstd, 3) if dstd > 0 else 0.0


# ============================================================
# 输出
# ============================================================
def save_json(nav_records, holdings, metrics, current_holding):
    os.makedirs(STRATEGY_DIR, exist_ok=True)
    jdata = {
        'strategy_name': STRATEGY_NAME,
        'strategy_type': STRATEGY_TYPE,
        'params': {
            'version': VERSION,
            'frozen_date': FROZEN_DATE,
            'structure': ('A防守仓5层（红利低波:黄金:国债:货币=2.5:1:0.5:0.5）'
                          '+ B进攻仓2.5层纳指固定比例 '
                          '+ C机动仓2.5层纳指/创业板50按12月动量全仓较强者、双负转防守配比'),
            'assets': {c: {'name': v['name'], 'fullname': v['fullname'],
                           'market': v['market'], 'role': v['role']}
                       for c, v in ASSETS.items()},
            'a_sleeve_layers': A_LAYERS,
            'b_sleeve': '纳指ETF 2.5层（25%）固定比例，月度再平衡',
            'c_sleeve': '2.5层（25%），每月第一个交易日以252交易日动量判定（信号用前一交易日数据）',
            'premium_gate': ('实盘规则（不进入回测净值）：纳指ETF场内溢价>3%禁止新买入，'
                             '未买部分停货币ETF；执行标的在主要纳指ETF中选溢价最低者'),
            'benchmark': '参考基准（手册口径）：50%红利低波512890 + 50%标普500 513500，月度再平衡',
            'data_source': '东方财富累计净值（pingzhongdata Data_ACWorthTrend），含分红再投资',
            'basis': '净值口径、月度再平衡近似，不含纳指ETF场内溢价损益；2019-07起，起点归一化为1.00',
            'risk_note': ('C指向纳指时B+C合计5层纳指、集中度高；样本期纳指为全球最强资产之一；'
                          '2015年创业板崩盘不在样本内（159949于2017年成立），真实尾部风险深于回测；'
                          '回测不构成投资建议、不承诺收益'),
        },
        'metrics_basis': METRICS_BASIS,
        'metrics': metrics,
        'nav': [{'date': r['date'], 'nav': round(r['nav'], 6)} for r in nav_records],
        'holdings': holdings,
        'current_holding': current_holding,
    }
    path = os.path.join(STRATEGY_DIR, f'{STRATEGY_TYPE}.json')
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(jdata, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)  # 原子替换，失败不写坏旧数据
    print(f'  -> 已保存: {path}')
    return path


def run_daily():
    """日更入口：拉取累计净值并重算，写入 JSON，返回 metrics。

    任何异常向上抛出，由 update_daily.py 登记告警并保留上一次正确数据。
    """
    prices = {}
    for code, info in ASSETS.items():
        d = fetch_ac_worth(code)
        ds = sorted(d.keys())
        print(f"    {info['fullname']}({code}): {len(d)}条, {ds[0]} ~ {ds[-1]}")
        prices[code] = d
    nav, holdings, metrics, current_holding = backtest(prices)
    save_json(nav, holdings, metrics, current_holding)
    return metrics


def main():
    print('=' * 70)
    print(f'回测：{STRATEGY_NAME}（{VERSION}，定版 {FROZEN_DATE}）')
    print('=' * 70)
    metrics = run_daily()
    print(f"  区间 {metrics['start_date']} ~ {metrics['end_date']}（{metrics['trading_days']}个交易日）")
    print(f"  总收益 {metrics['total_return']}%  年化 {metrics['annual_return']}%  "
          f"最大回撤 {metrics['max_drawdown']}%")
    print(f"  夏普 {metrics['sharpe']}  Calmar {metrics['calmar']}  "
          f"波动 {metrics['volatility']}%  胜率 {metrics['win_rate']}%")
    print('\n完成')


if __name__ == '__main__':
    main()
