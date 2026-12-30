#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""价值成长轮动 · 比值信号自动同步（接入每日自动更新链路）。

职责：
  1. 从腾讯财经公开日线接口取创业板指(sz399006) 与中证红利(sh000922) 收盘价；
  2. 按既有口径（收盘比值 6 位 ROUND_HALF_UP、0.40/0.62 双阈值迟滞、T 日收盘判定 / T+1 生效）
     把新交易日追加到 data/value_growth_ratio.json 的 series，并重算 current / switches / date_range；
  3. 用**同一状态机**把新交易日的净值追加到 data/strategies/value_growth_rotation_2.json，
     使策略计算与收益曲线同步使用最新结果；
  4. 指标、收益矩阵、summary 由日更末尾的 reconcile_metrics.run(write=True) 自动反算，本脚本不改。

历史口径（由历史净值反推并回溯校验，勿随意改动）：
  - 持仓腿为指数本身：创业板指 -> sz399006，中证红利 -> sh000922；
  - 信号日 T 仍按旧持仓计收益，但乘 SWITCH_COST_FACTOR=0.9985（卖出+买入两侧成本）；
  - T+1 起按新持仓计收益，不再扣成本；
  - 比值端点归入穿越判定，带内 (0.40, 0.62) 严格开区间保持。

安全约束：
  - 只追加日期严格大于现有末日的数据，绝不重算/覆盖历史；
  - 两腿必须同一数据源、同一交易日都有收盘价，否则该日跳过（不产生信号、不改持仓）；
  - 内置回溯校验：用同一状态机重放最近 N 个已有交易日，偏差超阈值则拒绝写入；
  - --dry-run 只读不写；异常一律返回 False，由调用方（update_daily.py）登记告警并保留上次数据。
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, 'data')
RATIO_PATH = os.path.join(DATA, 'value_growth_ratio.json')
VG_PATH = os.path.join(DATA, 'strategies', 'value_growth_rotation_2.json')

NUM = 'sz399006'   # 创业板指
DEN = 'sh000922'   # 中证红利
POS_CY = '创业板指'
POS_HL = '中证红利'
UPPER, LOWER = 0.62, 0.40
DECIMALS = 6
SWITCH_COST_FACTOR = 0.9985
DOMAINS = ['ifzq.gtimg.cn', 'web.ifzq.gtimg.cn', 'proxy.finance.qq.com/ifzqgtimg']
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

# 护栏阈值
MAX_NEW_POINTS = 60
VERIFY_POINTS = 12
VERIFY_MAX_DEVIATION = 0.003      # 回溯校验末值相对偏差上限 0.3%
MAX_DAILY_RETURN = 0.30          # 单腿单日收益异常上限
MAX_RATIO_JUMP = 0.30            # 相邻交易日比值跳变上限
RATIO_MIN, RATIO_MAX = 0.05, 5.0

VERBOSE = False


def log(msg):
    print('  [ratio] ' + msg)


def vlog(msg):
    if VERBOSE:
        log(msg)


def jload(p):
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def jdump(p, obj):
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False)
        f.write('\n')


def quantize(v):
    """ROUND_HALF_UP 保留 6 位小数，与历史 series 口径一致。"""
    return float(Decimal(str(v)).quantize(Decimal('1e-%d' % DECIMALS), rounding=ROUND_HALF_UP))


def fetch_close(symbol, start, end):
    """取不复权日线收盘价 {date: close}，多域名串行回退。

    2026-12-31 加固：原实现只轮询一遍域名（间隔 0.4s），频控空返回即失败；
    改为最多 3 轮、轮间退避 3s→12s，与其他策略的取数层保持一致。
    """
    for round_no in range(3):
        for domain in DOMAINS:
            url = ('https://%s/appstock/app/fqkline/get?param=%s,day,%s,%s,640,'
                   % (domain, symbol, start, end))
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=20) as r:
                    j = json.loads(r.read().decode('utf-8'))
                if j.get('code') != 0:
                    continue
                inner = j.get('data', {}).get(symbol, {})
                rows = inner.get('day') or inner.get('qfqday') or []
                out = {}
                for row in rows:
                    if isinstance(row, (list, tuple)) and len(row) >= 3:
                        try:
                            out[str(row[0])] = float(row[2])
                        except (TypeError, ValueError):
                            continue
                if out:
                    vlog('%s <- %s，%d 条，末日 %s' % (symbol, domain, len(out), max(out)))
                    return out
            except Exception as e:
                vlog('%s @ %s 失败：%s' % (symbol, domain, type(e).__name__))
            time.sleep(0.4)
        if round_no < 2:
            time.sleep(3.0 * (round_no + 1) ** 2)   # 轮间退避 3s → 12s
    return None


def leg_symbol(position):
    return NUM if position == POS_CY else DEN


def state_of(r):
    if r >= UPPER:
        return '上轨之上'
    if r <= LOWER:
        return '下轨之下'
    return '带内保持'


def signal_of(r, position):
    """返回 (event, target) 或无信号 None。端点归入穿越判定。"""
    if r >= UPPER and position != POS_HL:
        return ('CROSS_UP_0.62', POS_HL)
    if r <= LOWER and position != POS_CY:
        return ('CROSS_DOWN_0.40', POS_CY)
    return None


def step(d, prev, close, position, nav_prev, last_ratio):
    """按状态机推进一个交易日，返回 (nav, ratio, signal, ret)。

    成本在信号日 T 计提（仍按旧持仓计收益），新持仓于 T+1 生效，
    因此这里只返回 signal，由调用方置 pending 供下一日生效。
    """
    leg = leg_symbol(position)
    c, p = close[leg].get(d), close[leg].get(prev)
    if c is None or p is None or p <= 0:
        raise ValueError('缺腿 %s %s/%s' % (leg, prev, d))
    ret = c / p - 1
    if abs(ret) > MAX_DAILY_RETURN:
        raise ValueError('单日收益异常 %.4f @ %s' % (ret, d))
    r = quantize(close[NUM][d] / close[DEN][d])
    if not (RATIO_MIN < r < RATIO_MAX):
        raise ValueError('比值越界 %.6f @ %s' % (r, d))
    if last_ratio and abs(r - last_ratio) / last_ratio > MAX_RATIO_JUMP:
        raise ValueError('比值跳变 %.6f -> %.6f @ %s' % (last_ratio, r, d))
    sig = signal_of(r, position)
    factor = SWITCH_COST_FACTOR if sig else 1.0
    nav = nav_prev * (1 + ret) * factor
    if nav <= 0:
        raise ValueError('净值非正 @ %s' % d)
    return round(nav, 6), r, sig, ret


def verify_history(close, common, ratio, vg):
    """用同一状态机重放最近 VERIFY_POINTS 个已有交易日，校验口径未漂移。"""
    series = ratio['series']
    switches = {s['date']: s for s in ratio['switches']}
    nav_map = {x['date']: float(x['nav']) for x in vg['nav']}
    hist = [x['date'] for x in series if x['date'] in close[NUM] and x['date'] in close[DEN]]
    if len(hist) < VERIFY_POINTS + 2:
        log('回溯校验跳过：可取历史交易日不足')
        return True
    seg = hist[-(VERIFY_POINTS + 1):]
    # 重放段起点持仓：由该日之前最后一次信号决定
    position = ratio['params']['initial_position']
    for d in hist:
        if d >= seg[0]:
            break
        s = switches.get(d)
        if s and hist.index(d) + 1 < len(hist) and hist[hist.index(d) + 1] <= seg[0]:
            position = s['target']
    # 段内逐日重放
    nav = nav_map[seg[0]]
    okdays = 0
    for i in range(1, len(seg)):
        d, prev = seg[i], seg[i - 1]
        s = switches.get(prev)
        if s:
            position = s['target']
        try:
            nav, r, _sig, _ret = step(d, prev, close, position, nav, quantize(close[NUM][prev] / close[DEN][prev]))
        except ValueError as e:
            log('回溯校验失败：%s' % e)
            return False
        okdays += 1
    actual = nav_map[seg[-1]]
    dev = abs(nav - actual) / actual
    log('回溯校验：重放 %d 日，末值 %.6f vs 历史 %.6f，偏差 %.4f%%' % (okdays, nav, actual, dev * 100))
    if dev > VERIFY_MAX_DEVIATION:
        log('✗ 偏差超阈值 %.2f%%，拒绝写入（口径可能已漂移）' % (VERIFY_MAX_DEVIATION * 100))
        return False
    return True


def run(dry_run=False, max_points=MAX_NEW_POINTS, verify=True, verbose=False):
    """返回 True 表示成功（含「无新增数据」），False 表示失败并应保留上次数据。"""
    global VERBOSE
    VERBOSE = verbose
    ratio, vg = jload(RATIO_PATH), jload(VG_PATH)
    last = ratio['date_range']['end']
    nav_last = vg['nav'][-1]['date']
    if last != nav_last:
        log('✗ 比值末日 %s 与净值末日 %s 不一致，拒绝同步' % (last, nav_last))
        return False

    today = date.today().isoformat()
    start = (date.fromisoformat(last) - timedelta(days=45)).isoformat()
    end = (date.today() + timedelta(days=1)).isoformat()
    close = {}
    for sym in (NUM, DEN):
        c = fetch_close(sym, start, end)
        if not c:
            log('✗ %s 取数失败，保留上次数据' % sym)
            return False
        close[sym] = c
    common = sorted(set(close[NUM]) & set(close[DEN]))
    common = [d for d in common if d <= today]
    if last not in common:
        log('✗ 历史末日 %s 不在两腿共同日期内（口径不连续），拒绝同步' % last)
        return False
    new_dates = [d for d in common if d > last]
    if not new_dates:
        log('无新增交易日（末日 %s），数据已是最新' % last)
        return True
    if len(new_dates) > max_points:
        log('✗ 待补 %d 日 > 上限 %d，拒绝一次补过多历史' % (len(new_dates), max_points))
        return False
    log('待补 %d 个交易日：%s ~ %s' % (len(new_dates), new_dates[0], new_dates[-1]))

    if verify and not verify_history(close, common, ratio, vg):
        return False

    # 初始状态：current.position 为末日已生效持仓；current.signal_date 的最近信号已生效
    position = ratio['current']['position']
    if position not in (POS_CY, POS_HL):
        log('✗ 初始持仓字段异常：%s' % position)
        return False
    pending = None
    last_signal = ratio['current'].get('signal_date') or (ratio['switches'][-1]['date'] if ratio['switches'] else None)
    nav = float(vg['nav'][-1]['nav'])
    last_ratio = quantize(ratio['series'][-1]['ratio'])
    prev = last

    added_series, added_switches, added_nav, added_holdings = [], [], [], []
    for d in new_dates:
        if pending:
            position = pending
            pending = None
        try:
            nav, r, sig, ret = step(d, prev, close, position, nav, last_ratio)
        except ValueError as e:
            log('✗ %s，保留上次数据' % e)
            return False
        added_series.append({'date': d, 'ratio': r})
        added_nav.append({'date': d, 'nav': nav})
        if sig:
            event, target = sig
            added_switches.append({'date': d, 'ratio': r, 'event': event, 'target': target})
            added_holdings.append({'date': d, POS_HL: 1.0 if target == POS_HL else 0.0,
                                   POS_CY: 1.0 if target == POS_CY else 0.0})
            pending = target
            last_signal = d
        vlog('%s R=%.6f 持仓=%s 收益=%.4f%% nav=%.6f%s'
             % (d, r, position, ret * 100, nav, ' [信号→%s]' % sig[1] if sig else ''))
        last_ratio, prev = r, d

    # 硬校验：追加后序列自洽
    if [x['date'] for x in added_nav] != [x['date'] for x in added_series]:
        log('✗ 比值与净值新增日期不一致')
        return False
    if added_series[0]['date'] <= last:
        log('✗ 新增日期非严格递增')
        return False

    if dry_run:
        log('DRY RUN：校验通过，未写文件（将新增 %d 日、%d 次信号）'
            % (len(added_series), len(added_switches)))
        return True

    # ---- 写回比值数据 ----
    ratio['series'].extend(added_series)
    ratio['switches'].extend(added_switches)
    ratio['date_range']['end'] = added_series[-1]['date']
    ratio['date_range']['trading_days'] = len(ratio['series'])
    c = ratio['current']
    c.update({
        'date': added_series[-1]['date'],
        'ratio': last_ratio,
        'state': state_of(last_ratio),
        'position': position,
        'signal_date': last_signal,
        'to_upper': round(UPPER - last_ratio, DECIMALS),
        'to_lower': round(last_ratio - LOWER, DECIMALS),
    })
    ratio['schema'] = 'value-growth-ratio/v2'
    ratio['data_source'] = ('腾讯财经公开日线接口（不复权收盘价）：创业板指 sz399006 / 中证红利 sh000922；'
                            '历史段与本地回测 index_prices.csv 同源口径，新增段按同一状态机延长')
    ratio['snapshot_note'] = ('已接入每日自动更新：由 scripts/sync_ratio_signal.py 在日更链路内追加新交易日；'
                              '同一状态机同步延长 data/strategies/value_growth_rotation_2.json 的净值，'
                              '指标与收益矩阵由 reconcile_metrics 反算。')
    ratio['sync'] = {
        'last_sync': datetime.now().astimezone().isoformat(timespec='seconds'),
        'added_points': len(added_series),
        'added_switches': len(added_switches),
        'last_date': added_series[-1]['date'],
        'source': 'tencent-fqkline/day',
        'switch_cost_factor': SWITCH_COST_FACTOR,
        'note': '只追加严格晚于历史末日的交易日；两腿缺一即跳过该日',
    }
    jdump(RATIO_PATH, ratio)

    # ---- 写回策略净值（指标交给 reconcile_metrics） ----
    vg['nav'].extend(added_nav)
    vg['holdings'].extend(added_holdings)
    vg['switch_dates'].extend([s['date'] for s in added_switches])
    vg['current_holding'] = {
        'date': added_series[-1]['date'],
        POS_HL: 1.0 if position == POS_HL else 0.0,
        POS_CY: 1.0 if position == POS_CY else 0.0,
        'signal_date': last_signal,
        'note': '最后一次信号日，T+1 起生效并延续至今',
    }
    vg['model_note'] = ('R = 创业板指(sz399006)/中证红利(sh000922) 收盘点位比；日频收盘判定、T+1 生效；'
                        '阈值 0.40/0.62，带内保持。已接入每日自动更新：'
                        '由 scripts/sync_ratio_signal.py 与比值信号共用同一状态机延长净值。')
    vg['sync'] = {
        'last_sync': ratio['sync']['last_sync'],
        'added_points': len(added_nav),
        'last_date': added_series[-1]['date'],
        'source': 'sync_ratio_signal.py',
        'note': 'metrics / returns_matrix / summary 由 reconcile_metrics.run(write=True) 反算',
    }
    jdump(VG_PATH, vg)
    log('✓ 已同步 %d 个交易日、%d 次信号；末日 %s，末值 R=%.6f / nav=%.6f'
        % (len(added_series), len(added_switches), added_series[-1]['date'], last_ratio, nav))
    return True


def main():
    ap = argparse.ArgumentParser(description='价值成长轮动比值信号自动同步')
    ap.add_argument('--dry-run', action='store_true', help='只读校验，不写文件')
    ap.add_argument('--max-points', type=int, default=MAX_NEW_POINTS)
    ap.add_argument('--no-verify', action='store_true', help='跳过历史回溯校验')
    ap.add_argument('--verbose', action='store_true')
    a = ap.parse_args()
    ok = run(dry_run=a.dry_run, max_points=a.max_points,
             verify=not a.no_verify, verbose=a.verbose)
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
