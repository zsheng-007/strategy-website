#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
行业轮动3.0（轮动速度 × 集中度 三象限分域） — 策略引擎
================================================================
依据：中金公司《行业轮动系列（6）：轮动速度×集中度三象限分域的行业轮动3.0模型》
      报告发布 2026-11-09，公众号原文 2026-11-12
      https://mp.weixin.qq.com/s/rI17No8wKJZl8ohFz7m0sA

【重要声明 · 必读】
本站是「基于研报框架的公开数据可复现近似实现」，**不是研报原模型复现**：
  1. 研报标的是 30 个中信一级行业指数 + 146 个月频个股因子（Wind 数据），
     本站不具备该数据；改以 12 只行业/宽基 ETF 日线（腾讯行情）为标的池。
  2. 研报的成长/盈利质量/资金流/调研/高频拥挤度等基本面因子不可得，
     本站改用公开行情可计算的量价代理因子，结构沿用「大类内等权→大类间等权」。
  3. 研报的 5 年 / 60 月滚动窗口需 2010 年起数据，本站样本仅 2019 年起，
     改用「扩展窗口 + 最短 24 个月」近似，属数据限制下的工程适配。
  4. 本站净值、指标均为自身回测结果，不引用、不展示研报的任何业绩数字
     （研报仅披露年化超额/IR/超额回撤，未披露绝对净值序列）。
  5. 原文图表7/图表8 的完整因子名单为图片，正文未给出，故未纳入实现。

【研报框架中已严格照搬的部分】
  - 三象限分域：高集中 / 慢轮动-低集中 / 快轮动-低集中
  - 轮动速度：相邻两月月频收益排名变动绝对值之和 → 12 月滚动均值 → 5 年滚动均值阈值
  - 集中度：成交额前三占比 + 收益平移非负后前三占比，各取 5 年滚动分位后等权
            → 3 个月移动平均 → 不低于过去 60 个月 80% 分位记为高集中
  - 持仓：每月最后一个交易日收盘生成信号，次月首个交易日收盘成交，
          持有 6 个行业、等权、月频调仓、单边交易费率千分之一
  - 高集中象限：拥挤度得分（滚动一年分位数，大类内/大类间等权合成）
          不低于 0.95 的行业从候选中剔除后再取前 6
  - 快轮动-低集中象限：负面筛选（先剔除得分最低行业）+ 量价正向排序选优

【接口约束】保持与旧版完全一致的 4 个函数签名与 JSON 结构，确保
update_daily.py、index.html、returns_matrix.py 无需改动即可调用：
  fetch_all_etf_data() / backtest_industry_rotation_v2(etf_data)
  calc_metrics(returns, name) / save_strategy_json(...)
================================================================
纯 Python 标准库实现（无 pandas / numpy / requests 依赖），本地与
GitHub Actions 均可直接运行。
"""

import json
import math
import os
import statistics
import sys
import time
import urllib.request
from datetime import date

# ============================================================
# 标的池（保持旧版 12 只，页面 etf_pool 字段不变）
# ============================================================
INDUSTRY_ETF_POOL = {
    '510300': {'name': '沪深300ETF', 'market': 'sh', 'sector': '宽基'},
    '510500': {'name': '中证500ETF', 'market': 'sh', 'sector': '宽基'},
    '512100': {'name': '中证1000ETF', 'market': 'sh', 'sector': '宽基'},
    '159915': {'name': '创业板ETF', 'market': 'sz', 'sector': '成长'},
    '512760': {'name': '半导体ETF', 'market': 'sh', 'sector': '科技'},
    '512660': {'name': '军工ETF', 'market': 'sh', 'sector': '军工'},
    '512690': {'name': '酒ETF', 'market': 'sh', 'sector': '消费'},
    '512010': {'name': '医药ETF', 'market': 'sh', 'sector': '医药'},
    '515030': {'name': '新能源车ETF', 'market': 'sh', 'sector': '新能源'},
    '512800': {'name': '银行ETF', 'market': 'sh', 'sector': '金融'},
    '515790': {'name': '光伏ETF', 'market': 'sh', 'sector': '新能源'},
    '159825': {'name': '农业ETF', 'market': 'sz', 'sector': '农业'},
}

# ============================================================
# 参数配置
# ============================================================
# ---- A. 研报原文参数（照搬，勿随意改动） ----
TOP_N = 6                          # 持有 6 个行业
TRANSACTION_COST = 0.001           # 单边交易费率千分之一
SPEED_MA_MONTHS = 12               # 轮动速度 12 个月滚动均值平滑
SPEED_THRESHOLD_MONTHS = 60        # 过去 5 年（60 月）滚动均值为快慢阈值
CONC_ROLL_MONTHS = 60              # 集中度指标取滚动 5 年分位数
CONC_MA_MONTHS = 3                 # 集中度指标 3 个月移动平均
CONC_LOOKBACK_MONTHS = 60          # 过去 60 个月分位阈值
CONC_HIGH_QUANTILE = 0.80          # 80% 分位 → 高集中
CROWD_ROLL_DAYS = 252              # 拥挤度指标滚动一年分位数
CROWD_CUTOFF = 0.95                # 拥挤度得分 >= 0.95 的行业剔除
CROWD_EXCLUDE_RATIO = 6 / 30       # 快轮动象限负面筛选比例（30 行业剔除 6 个）

# ---- B. 本站工程适配参数（非研报，因数据与标的池不同） ----
MIN_HISTORY_MONTHS = 24            # 分域 warm-up：最短 24 个信号月（研报用 5 年）
MIN_PRICE_DAYS = 60                # 单标的最少有效交易日（因子/分位计算）
MOM_LONG_DAYS = 252                # 中期动量窗口（12 个月）
MOM_SKIP_DAYS = 21                 # 剔除最近 1 个月
VOL_WINDOW = 60                    # 波动率窗口
AMT_TREND_SHORT = 20               # 成交额趋势短窗
AMT_TREND_LONG = 60                # 成交额趋势长窗
SHORT_REV_DAYS = 20                # 短期反转窗口
START_DATE = '2019-01-01'
END_DATE = '2026-12-31'

STRATEGY_NAME = '行业轮动3.0(三象限分域)'
STRATEGY_TYPE = 'industry_rotation_v2'
MODEL_NOTE = (
    '依据中金《行业轮动系列(6)》(2026-11-09)三象限分域框架实现；'
    '本站为公开数据可复现的近似实现，非研报原模型：标的池为12只ETF（研报为30个中信一级行业），'
    '因子为量价代理（研报为146个月频个股因子），5年/60月回溯以扩展窗口(最短24月)近似。'
    '本站净值为自身回测结果，不引用研报业绩。'
)

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
           'Accept': '*/*'}
DOMAINS = ['web.ifzq.gtimg.cn', 'proxy.finance.qq.com/ifzqgtimg']

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRATEGY_DIR = os.path.join(BASE_DIR, 'data', 'strategies')
CACHE_DIR = os.environ.get('ROTATION3_CACHE', '')


# ============================================================
# 工具函数
# ============================================================
def _quantile(sorted_vals, q):
    """线性插值分位数（与 numpy.percentile 默认一致）。"""
    if not sorted_vals:
        return 0.0
    s = sorted(sorted_vals)
    if len(s) == 1:
        return float(s[0])
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return float(s[lo] + (s[hi] - s[lo]) * (pos - lo))


def _rank_pct(window, value):
    """value 在历史窗口 window 中的经验分位（<= value 的占比），含当前值。"""
    if len(window) < 2:
        return 0.5
    hist = sorted(window)
    # 二分找插入位置
    lo = 0
    hi = len(hist)
    while lo < hi:
        mid = (lo + hi) // 2
        if hist[mid] < value:
            lo = mid + 1
        else:
            hi = mid
    return min(1.0, max(0.0, lo / (len(hist) - 1)))


def _zscore(values):
    """截面标准化（均值 0、标准差 1）；全相等时返回全 0。"""
    n = len(values)
    if n == 0:
        return []
    mean = sum(values) / n
    sd = statistics.pstdev(values) if n > 1 else 0.0
    if sd < 1e-12:
        return [0.0] * n
    return [(v - mean) / sd for v in values]


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs):
    return statistics.pstdev(xs) if len(xs) > 1 else 0.0


# ============================================================
# 数据获取（腾讯行情，按自然年分段；结果与旧版一致为前复权日线）
# ============================================================
def _fetch_segment(symbol, year, retry=3):
    for attempt in range(retry):
        for dom in DOMAINS:
            url = (f'https://{dom}/appstock/app/fqkline/get?'
                   f'param={symbol},day,{year}-01-01,{year}-12-31,640,qfq')
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    d = json.loads(resp.read().decode('utf-8', 'ignore'))
                if d.get('code') != 0:
                    continue
                inner = d.get('data', {}).get(symbol, {})
                kl = inner.get('qfqday', []) or inner.get('day', [])
                if not kl:
                    for k, v in inner.items():
                        if isinstance(v, list) and v and isinstance(v[0], list):
                            kl = v
                            break
                if kl:
                    return kl
            except Exception:
                continue
        time.sleep(0.6 * (attempt + 1))
    return []


def fetch_etf_data(code, market):
    """返回 [(date, open, close, high, low, volume), ...]，日期升序去重。"""
    symbol = f'{market}{code}'
    rows = {}
    for year in range(int(START_DATE[:4]), int(END_DATE[:4]) + 1):
        for k in _fetch_segment(symbol, year):
            if not k or len(k) < 6:
                continue
            try:
                rows[k[0]] = (k[0], float(k[1]), float(k[2]), float(k[3]),
                              float(k[4]), float(k[5]))
            except (TypeError, ValueError):
                continue
        time.sleep(0.05)
    return [rows[d] for d in sorted(rows)]


def fetch_all_etf_data():
    print('=' * 64)
    print('拉取 12 只行业/宽基 ETF 前复权日线（腾讯行情）...')
    print('=' * 64)
    out = {}
    for code, info in INDUSTRY_ETF_POOL.items():
        cache_file = os.path.join(CACHE_DIR, f'{code}.json') if CACHE_DIR else ''
        if cache_file and os.path.exists(cache_file):
            with open(cache_file, 'r', encoding='utf-8') as f:
                rows = json.load(f)
        else:
            rows = fetch_etf_data(code, info['market'])
        if cache_file and rows and not (os.path.exists(cache_file)):
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(cache_file, 'w', encoding='utf-8') as f:
                json.dump(rows, f)
        if rows:
            out[code] = rows
            print(f"  {info['name']:12s}({code}) {len(rows):5d} 条  "
                  f"{rows[0][0]} ~ {rows[-1][0]}")
        else:
            print(f"  {info['name']:12s}({code}) 拉取失败（跳过）")
    return out


# ============================================================
# 面板构建（交易日并集 + 前向填充，未成立标的标记不可用）
# ============================================================
class Panel:
    def __init__(self, etf_data):
        all_dates = sorted({r[0] for rows in etf_data.values() for r in rows})
        # 截尾：剔除尾部「部分标的已有当日数据、其余尚未更新」的不完整交易日，
        # 避免用残缺截面算出错误净值（例如个别 ETF 当日已出、宽基仍未更新）。
        raw_by_code = {c: {r[0] for r in rows} for c, rows in etf_data.items()}
        first_seen = {c: min(s) for c, s in raw_by_code.items() if s}
        cut = len(all_dates) - 1
        for k in range(len(all_dates) - 1, -1, -1):
            d = all_dates[k]
            est = sum(1 for c in raw_by_code if first_seen.get(c, '9999') <= d)
            hit = sum(1 for c in raw_by_code if d in raw_by_code[c])
            if est > 0 and hit >= est:
                cut = k
                break
        self.dropped_tail = all_dates[cut + 1:]
        all_dates = all_dates[:cut + 1]
        self.dates = all_dates
        self.n = len(all_dates)
        self.codes = [c for c in INDUSTRY_ETF_POOL if c in etf_data]
        idx = {d: i for i, d in enumerate(all_dates)}
        self.close = {c: [None] * self.n for c in self.codes}
        self.vol = {c: [0.0] * self.n for c in self.codes}
        self.avail = {c: [False] * self.n for c in self.codes}
        for c in self.codes:
            raw = {r[0]: r for r in etf_data[c]}
            last_c, last_v, seen = None, 0.0, 0
            first_i = None
            for i, d in enumerate(all_dates):
                if d in raw:
                    last_c, last_v = raw[d][2], raw[d][5]
                    if first_i is None:
                        first_i = i
                    seen += 1
                self.close[c][i] = last_c
                self.vol[c][i] = last_v
                # 需有价格、有成交额、且已有足够历史
                self.avail[c][i] = (
                    last_c is not None and last_c > 0 and last_v > 0
                    and seen >= MIN_PRICE_DAYS and first_i is not None
                )
        self.amount = {c: [(self.close[c][i] or 0.0) * self.vol[c][i]
                          for i in range(self.n)] for c in self.codes}
        # 日收益
        self.ret = {c: [0.0] * self.n for c in self.codes}
        for c in self.codes:
            for i in range(1, self.n):
                a, b = self.close[c][i - 1], self.close[c][i]
                self.ret[c][i] = (b / a - 1.0) if (a and b and a > 0) else 0.0
        self.month_ends = self._month_ends()

    def _month_ends(self):
        out = []
        for i, d in enumerate(self.dates):
            if i + 1 == self.n or self.dates[i + 1][:7] != d[:7]:
                out.append(i)
        return out

    def available_codes(self, i):
        return [c for c in self.codes if self.avail[c][i]]


# ============================================================
# 分域：轮动速度 × 集中度 → 三象限
# ============================================================
def compute_regimes(panel):
    """返回 {月末索引: 'high_conc'|'fast'|'slow'}，以及诊断序列。"""
    me = panel.month_ends
    # 1) 月度收益（仅用月末已可得的收盘价，无前视）
    mret = []
    for j, i in enumerate(me):
        r = {}
        if j > 0:
            prev = me[j - 1]
            for c in panel.codes:
                a, b = panel.close[c][prev], panel.close[c][i]
                if a and b and a > 0 and panel.avail[c][i]:
                    r[c] = b / a - 1.0
        mret.append(r)

    # 2) 轮动速度：相邻两月月频收益排名变动绝对值之和
    speed_raw = [None] * len(me)
    for j in range(1, len(me)):
        cur, prv = mret[j], mret[j - 1]
        common = [c for c in cur if c in prv]
        if len(common) < 3:
            continue
        rank_cur = {c: k for k, c in enumerate(sorted(common, key=lambda x: cur[x]))}
        rank_prv = {c: k for k, c in enumerate(sorted(common, key=lambda x: prv[x]))}
        speed_raw[j] = sum(abs(rank_cur[c] - rank_prv[c]) for c in common) / len(common)

    # 12 个月滚动均值
    speed_ma = [None] * len(me)
    for j in range(len(me)):
        win = [speed_raw[k] for k in range(max(0, j - SPEED_MA_MONTHS + 1), j + 1)
               if speed_raw[k] is not None]
        if len(win) >= 6:
            speed_ma[j] = _mean(win)

    # 阈值：过去 5 年（60 月）滚动均值，不足则扩展窗口
    speed_thr = [None] * len(me)
    for j in range(len(me)):
        win = [speed_ma[k] for k in range(max(0, j - SPEED_THRESHOLD_MONTHS), j)
               if speed_ma[k] is not None]
        if len(win) >= 12:
            speed_thr[j] = _mean(win)

    # 3) 集中度：成交额前三占比 + 收益平移非负后前三占比
    amt_conc = [None] * len(me)
    ret_conc = [None] * len(me)
    for j, i in enumerate(me):
        start = me[j - 1] + 1 if j > 0 else 0
        amts = {}
        for c in panel.available_codes(i):
            amts[c] = sum(panel.amount[c][k] for k in range(start, i + 1))
        if len(amts) >= 4:
            vals = sorted(amts.values(), reverse=True)
            amt_conc[j] = sum(vals[:3]) / sum(vals) if sum(vals) > 0 else None
        rr = mret[j]
        if len(rr) >= 4:
            mn = min(rr.values())
            shifted = {c: v - mn + 1e-9 for c, v in rr.items()}
            vals = sorted(shifted.values(), reverse=True)
            ret_conc[j] = sum(vals[:3]) / sum(vals) if sum(vals) > 0 else None

    # 各取滚动 5 年分位数（本站扩展窗口，最短 24 月）
    p_amt = [None] * len(me)
    p_ret = [None] * len(me)
    for j in range(len(me)):
        aw = [amt_conc[k] for k in range(max(0, j - CONC_ROLL_MONTHS + 1), j + 1)
              if amt_conc[k] is not None]
        rw = [ret_conc[k] for k in range(max(0, j - CONC_ROLL_MONTHS + 1), j + 1)
              if ret_conc[k] is not None]
        if len(aw) >= MIN_HISTORY_MONTHS // 2 and amt_conc[j] is not None:
            p_amt[j] = _rank_pct(aw, amt_conc[j])
        if len(rw) >= MIN_HISTORY_MONTHS // 2 and ret_conc[j] is not None:
            p_ret[j] = _rank_pct(rw, ret_conc[j])

    conc = [None] * len(me)
    for j in range(len(me)):
        if p_amt[j] is not None and p_ret[j] is not None:
            conc[j] = 0.5 * p_amt[j] + 0.5 * p_ret[j]
    conc_ma = [None] * len(me)
    for j in range(len(me)):
        win = [conc[k] for k in range(max(0, j - CONC_MA_MONTHS + 1), j + 1)
               if conc[k] is not None]
        if len(win) == CONC_MA_MONTHS:
            conc_ma[j] = _mean(win)

    # 高集中：3M 平滑值 >= 过去 60 个月 80% 分位
    conc_thr = [None] * len(me)
    for j in range(len(me)):
        win = [conc_ma[k] for k in range(max(0, j - CONC_LOOKBACK_MONTHS), j)
               if conc_ma[k] is not None]
        if len(win) >= 12:
            conc_thr[j] = _quantile(win, CONC_HIGH_QUANTILE)

    regimes = {}
    for j, i in enumerate(me):
        if j < MIN_HISTORY_MONTHS:          # 分域 warm-up：最短 24 个信号月
            continue
        if conc_ma[j] is None or conc_thr[j] is None or speed_ma[j] is None:
            continue
        if conc_ma[j] >= conc_thr[j]:
            regimes[i] = 'high_conc'
        elif speed_thr[j] is not None and speed_ma[j] > speed_thr[j]:
            regimes[i] = 'fast'
        else:
            regimes[i] = 'slow'
    return regimes, {
        'speed_ma': speed_ma, 'speed_thr': speed_thr,
        'conc_ma': conc_ma, 'conc_thr': conc_thr,
    }


# ============================================================
# 拥挤度（仅高集中象限使用）
# ============================================================
def crowding_scores(panel, i, codes):
    """返回 {code: 拥挤度得分∈[0,1]}。

    研报 6 指标 / 3 大类。本站可得 5 个（高频拥挤度不可得，交易结构大类降级为单指标）：
      交易结构：成交额占比 60 日波动率（资金结构波动率代理）
      交易量  ：成交额、成交额占比、换手率代理（量 / 60 日均量）
      收益波动：相对等权池基准的 20 日超额收益波动率
    各指标先取滚动一年（252 日）分位数，再按「大类内等权 → 大类间等权」合成。
    """
    if i < CROWD_ROLL_DAYS // 4 or not codes:
        return {}
    scores = {}
    # 等权池基准日收益
    bench = [_mean([panel.ret[c][k] for c in codes]) for k in range(max(0, i - 60), i + 1)]
    for c in codes:
        lo = max(0, i - CROWD_ROLL_DAYS + 1)
        amt_hist = [panel.amount[c][k] for k in range(lo, i + 1)]
        share_hist, turn_hist, struct_hist, exvol_hist = [], [], [], []
        for k in range(lo, i + 1):
            tot = sum(panel.amount[x][k] for x in codes)
            share_hist.append(panel.amount[c][k] / tot if tot > 0 else 0.0)
            w = [panel.vol[c][x] for x in range(max(0, k - 59), k + 1)]
            turn_hist.append(panel.vol[c][k] / _mean(w) if _mean(w) > 0 else 0.0)
            sw = share_hist[max(0, len(share_hist) - 60):]
            struct_hist.append(_std(sw))
            ex = [panel.ret[c][x] - bench[min(x - (i - 60), len(bench) - 1)]
                  for x in range(max(0, k - 19), k + 1) if x >= i - 60]
            exvol_hist.append(_std(ex))

        def pct(hist):
            return _rank_pct(hist, hist[-1])

        trade_struct = pct(struct_hist)                      # 单指标（降级）
        trade_volume = _mean([pct(amt_hist), pct(share_hist), pct(turn_hist)])
        ret_vol = pct(exvol_hist)
        scores[c] = (trade_struct + trade_volume + ret_vol) / 3.0
    return scores


# ============================================================
# 因子得分（公开行情量价代理，结构沿用研报「大类内→大类间等权」）
# ============================================================
def _factor_components(panel, i, c):
    cl = panel.close[c]
    if i < MOM_LONG_DAYS + 1:
        return None
    a, b = cl[i - MOM_LONG_DAYS], cl[i - MOM_SKIP_DAYS]
    if a is None or b is None or a <= 0:
        return None
    mom = b / a - 1.0
    vol60 = _std([panel.ret[c][k] for k in range(i - VOL_WINDOW + 1, i + 1)])
    risk_adj = mom / (vol60 * math.sqrt(252)) if vol60 > 1e-9 else 0.0
    a20 = _mean(panel.amount[c][i - AMT_TREND_SHORT + 1:i + 1])
    a60 = _mean(panel.amount[c][i - AMT_TREND_LONG + 1:i + 1])
    amt_trend = a20 / a60 if a60 > 0 else 1.0
    low_vol = -vol60
    sr_base = cl[i - SHORT_REV_DAYS]
    short_rev = -(cl[i] / sr_base - 1.0) if (sr_base and sr_base > 0) else 0.0
    rets = [panel.ret[c][k] for k in range(i - VOL_WINDOW + 1, i + 1)]
    downside = _std([r for r in rets if r < 0]) or 0.0
    peak, dd = -1e9, 0.0
    for k in range(i - VOL_WINDOW + 1, i + 1):
        peak = max(peak, cl[k])
        dd = min(dd, cl[k] / peak - 1.0)
    return {
        'mom': mom, 'risk_adj': risk_adj, 'amt_trend': amt_trend,
        'low_vol': low_vol, 'short_rev': short_rev,
        'downside': downside, 'max_dd': dd,
    }


def select_weights(panel, i, regime):
    """按象限选出 TOP_N 等权持仓，返回 {code: weight}。"""
    codes = panel.available_codes(i)
    if len(codes) < TOP_N:
        return {}
    comp = {c: _factor_components(panel, i, c) for c in codes}
    comp = {c: v for c, v in comp.items() if v is not None}
    codes = list(comp)
    if len(codes) < TOP_N:
        return {}

    def z(key, cs=None):
        cs = cs or codes
        vals = _zscore([comp[c][key] for c in cs])
        return dict(zip(cs, vals))

    if regime in ('slow', 'high_conc'):
        # 研报：大类内等权 → 大类复合因子截面标准化 → 大类间等权 → 总得分前 6
        trend = {c: (z('mom')[c] + z('risk_adj')[c]) / 2 for c in codes}
        capital = {c: z('amt_trend')[c] for c in codes}
        quality = {c: z('low_vol')[c] for c in codes}
        zt, zc, zq = _zscore(list(trend.values())), _zscore(list(capital.values())), _zscore(list(quality.values()))
        tm = dict(zip(codes, zt)); cm = dict(zip(codes, zc)); qm = dict(zip(codes, zq))
        total = {c: (tm[c] + cm[c] + qm[c]) / 3.0 for c in codes}
        pool = list(codes)
        # 高集中象限：先剔除拥挤度 >= 0.95 的行业
        if regime == 'high_conc':
            cr = crowding_scores(panel, i, codes)
            pool = [c for c in codes if cr.get(c, 0.0) < CROWD_CUTOFF]
            if len(pool) < TOP_N:
                pool = sorted(codes, key=lambda c: cr.get(c, 0.0))[:TOP_N]
        ranked = sorted(pool, key=lambda c: total[c], reverse=True)[:TOP_N]
    else:
        # 快轮动-低集中：负面筛选 + 量价正向排序
        neg = {c: (z('downside')[c] + z('max_dd')[c]) / 2 for c in codes}
        k_ex = max(1, int(round(len(codes) * CROWD_EXCLUDE_RATIO)))
        survivors = sorted(codes, key=lambda c: neg[c], reverse=True)
        survivors = survivors[:max(TOP_N, len(survivors) - k_ex)]
        pos = {c: (z('short_rev', survivors)[c] + z('amt_trend', survivors)[c]) / 2
               for c in survivors}
        ranked = sorted(survivors, key=lambda c: pos[c], reverse=True)[:TOP_N]

    w = 1.0 / len(ranked)
    return {c: w for c in ranked}


# ============================================================
# 兼容容器（保持 update_daily.py 对 .iloc[-1] / len() 的调用）
# ============================================================
class ReturnSeries(list):
    def __init__(self, values, dates):
        super().__init__(values)
        self.dates = dates


class _ILoc:
    def __init__(self, rows):
        self.rows = rows

    def __getitem__(self, i):
        return self.rows[i]


class Positions:
    def __init__(self, rows, regime_log=None):
        self.rows = rows
        self.regime_log = regime_log or []

    def __len__(self):
        return len(self.rows)

    @property
    def iloc(self):
        return _ILoc(self.rows)


# ============================================================
# 回测主逻辑
# ============================================================
def backtest_industry_rotation_v2(etf_data):
    print('\n运行行业轮动3.0（三象限分域）回测...')
    panel = Panel(etf_data)
    regimes, diag = compute_regimes(panel)
    me = panel.month_ends
    n = panel.n

    # 每个信号月的次月首个交易日 = 成交日
    exec_by_month = {}
    for j in range(len(me) - 1):
        exec_by_month[me[j]] = me[j] + 1  # 次月首个交易日即月末下一交易日

    # 逐日目标权重：成交日收盘成交 → 当日收益仍归旧持仓（shift(1)）
    target = [dict() for _ in range(n)]
    holdings_log = []
    regime_log = []
    current = {}
    first_exec = None
    for j, sig_i in enumerate(me):
        if sig_i not in regimes or sig_i not in exec_by_month:
            continue
        ex = exec_by_month[sig_i]
        if ex >= n:
            continue
        weights = select_weights(panel, sig_i, regimes[sig_i])
        if not weights:
            continue
        if first_exec is None:
            first_exec = ex
        current = weights
        # 从成交日起持有，直到下一个成交日前
        nxt = exec_by_month.get(me[j + 1], n) if j + 1 < len(me) else n
        for k in range(ex, min(nxt, n)):
            target[k] = dict(weights)
        row = {'date': panel.dates[sig_i]}
        for c in panel.codes:
            row[INDUSTRY_ETF_POOL[c]['name']] = round(weights.get(c, 0.0), 4)
        row['现金'] = 0.0
        holdings_log.append(row)
        regime_log.append({
            'signal_date': panel.dates[sig_i],
            'execute_date': panel.dates[ex],
            'regime': regimes[sig_i],
            'speed_ma': round(diag['speed_ma'][j] or 0, 4),
            'speed_thr': round(diag['speed_thr'][j] or 0, 4),
            'conc_ma': round(diag['conc_ma'][j] or 0, 4),
            'conc_thr': round(diag['conc_thr'][j] or 0, 4),
            'holdings': [INDUSTRY_ETF_POOL[c]['name'] for c in weights],
        })

    if not holdings_log or first_exec is None:
        raise RuntimeError('无有效信号月，回测失败（检查数据长度与 warm-up 参数）')

    first = max(first_exec, 1)
    returns, ret_dates, pos_rows = [], [], []
    prev_w = {}
    for i in range(first, n):
        w = prev_w  # shift(1)：当日收益由昨日收盘持仓决定
        r = sum(w.get(c, 0.0) * panel.ret[c][i] for c in panel.codes)
        # 成本：成交日按 |Δw| 之和计提（单边千分之一，买卖两腿隐含）
        cost = 0.0
        cur_w = target[i]
        if cur_w != prev_w:
            allc = set(cur_w) | set(prev_w)
            cost = sum(abs(cur_w.get(c, 0.0) - prev_w.get(c, 0.0)) for c in allc) * TRANSACTION_COST
            prev_w = dict(cur_w)
        r -= cost
        returns.append(r)
        ret_dates.append(panel.dates[i])
        pos_rows.append(dict(prev_w))

    print(f"  信号月 {len(holdings_log)} 个，回测 {panel.dates[first]} ~ {panel.dates[-1]} "
          f"({len(returns)} 交易日)")
    cnt = {}
    for x in regime_log:
        cnt[x['regime']] = cnt.get(x['regime'], 0) + 1
    print('  象限分布:', cnt)
    positions = Positions(pos_rows, regime_log)
    return (ReturnSeries(returns, ret_dates), positions,
            {'dates': panel.dates, 'regimes': regimes}, holdings_log)


# ============================================================
# 指标计算（口径与站内其它策略一致：252日年化 / rf 2% / 日胜率）
# ============================================================
def calc_nav(returns):
    nav, v = [], 1.0
    for r in returns:
        v *= (1 + r)
        nav.append(v)
    return nav


def calc_metrics(returns, name=''):
    if len(returns) == 0:
        return {}
    nav = calc_nav(returns)
    dates = returns.dates if isinstance(returns, ReturnSeries) else None
    total = nav[-1] - 1.0
    days = len(returns)
    years = days / 252
    annual = (1 + total) ** (1 / years) - 1 if years > 0 else 0.0
    peak, mdd = -1e9, 0.0
    for v in nav:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    rf = 0.02 / 252
    excess = [r - rf for r in returns]
    sd = _std(list(returns))
    sharpe = math.sqrt(252) * _mean(excess) / sd if sd > 0 else 0.0
    return {
        'name': name,
        'total_return': round(total * 100, 2),
        'annual_return': round(annual * 100, 2),
        'max_drawdown': round(mdd * 100, 2),
        'sharpe': round(sharpe, 3),
        'calmar': round(annual / abs(mdd), 3) if mdd else 0.0,
        'win_rate': round(sum(1 for r in returns if r > 0) / days * 100, 2),
        'volatility': round(sd * math.sqrt(252) * 100, 2),
        'start_date': dates[0] if dates else '',
        'end_date': dates[-1] if dates else '',
        'trading_days': int(days),
    }


# ============================================================
# 输出 JSON（保持原有 7 个顶层键，新增可选扩展键）
# ============================================================
def save_strategy_json(returns, positions, holdings_log, metrics, regime_log=None):
    nav = calc_nav(returns)
    dates = returns.dates
    nav_norm = [v / nav[0] for v in nav] if nav else []
    from metrics_from_nav import compute_from_nav, METRICS_BASIS
    metrics = compute_from_nav(nav_norm, dates, STRATEGY_NAME, STRATEGY_TYPE, extra=metrics)
    current = holdings_log[-1] if holdings_log else {}
    # 月频调仓：current_holding 的日期对齐到最后一个净值日，并保留调仓日
    if current and current.get('date') and dates and current['date'] != dates[-1]:
        current = dict(current)
        current['rebalance_date'] = current['date']
        current['date'] = dates[-1]
        current['note'] = '月频调仓，持仓自上个调仓日延续至今'
    if regime_log is None:
        regime_log = getattr(positions, 'regime_log', [])
    data = {
        'strategy_name': STRATEGY_NAME,
        'strategy_type': STRATEGY_TYPE,
        'metrics': metrics,
        'metrics_basis': METRICS_BASIS,
        'current_holding': current,
        'etf_pool': {k: v['name'] for k, v in INDUSTRY_ETF_POOL.items()},
        'nav': [{'date': d, 'nav': round(float(v), 4)}
                for d, v in zip(dates, nav_norm)],
        'holdings': holdings_log[-52:],
        # ---- 新增可选字段（前端忽略，向后兼容） ----
        'model_note': MODEL_NOTE,
        'model_source': {
            'title': '中金｜行业轮动系列（6）：轮动速度×集中度三象限分域的行业轮动3.0模型',
            'report_date': '2026-11-09',
            'article_date': '2026-11-12',
            'url': 'https://mp.weixin.qq.com/s/rI17No8wKJZl8ohFz7m0sA',
        },
        'regime_log': (regime_log or [])[-52:],
        'params': {
            'top_n': TOP_N, 'transaction_cost_one_way': TRANSACTION_COST,
            'speed_ma_months': SPEED_MA_MONTHS,
            'speed_threshold_months': SPEED_THRESHOLD_MONTHS,
            'conc_roll_months': CONC_ROLL_MONTHS, 'conc_ma_months': CONC_MA_MONTHS,
            'conc_lookback_months': CONC_LOOKBACK_MONTHS,
            'conc_high_quantile': CONC_HIGH_QUANTILE,
            'crowd_roll_days': CROWD_ROLL_DAYS, 'crowd_cutoff': CROWD_CUTOFF,
            'min_history_months': MIN_HISTORY_MONTHS,
        },
    }
    os.makedirs(STRATEGY_DIR, exist_ok=True)
    path = os.path.join(STRATEGY_DIR, 'industry_rotation_v2.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    print(f'  -> 已保存: {path}')
    return path


# ============================================================
# 主函数
# ============================================================
def main():
    etf_data = fetch_all_etf_data()
    if len(etf_data) < 6:
        print('\n错误: ETF 数据不足!')
        sys.exit(1)
    result = backtest_industry_rotation_v2(etf_data)
    returns, positions, prices, holdings_log = result
    regime_log = getattr(positions, 'regime_log', [])
    metrics = calc_metrics(returns, STRATEGY_NAME)
    metrics['strategy_type'] = STRATEGY_TYPE
    metrics['description'] = '三象限分域（轮动速度×集中度），月频持有6只等权，高集中象限叠加拥挤度筛选'
    save_strategy_json(returns, positions, holdings_log, metrics, regime_log)
    print('\n' + '=' * 64)
    print(f"{STRATEGY_NAME} 回测结果（本站近似实现，非研报业绩）")
    print('=' * 64)
    print(f"  区间 {metrics['start_date']} ~ {metrics['end_date']} ({metrics['trading_days']} 交易日)")
    print(f"  总收益 {metrics['total_return']}%  年化 {metrics['annual_return']}%  "
          f"回撤 {metrics['max_drawdown']}%  夏普 {metrics['sharpe']}")
    print(f"  最新持仓: {holdings_log[-1] if holdings_log else '无'}")
    return metrics


if __name__ == '__main__':
    main()
