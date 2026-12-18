# -*- coding: utf-8 -*-
"""市场温度计 · 云端同步（GitHub Actions runner 内运行，零本地依赖）。

v2 修复（2026-12-18，口径错配）：
  1. 发布口径固定为「各标的当日 PE(TTM) 近 10 年分位等权平均」（望京博格/技能转录），
     由人工或技能按参考图更新，不用公开行情接口覆盖；
  2. 公开行情接口只能取「近十年周收盘价分位」，与估值分位不是同一量纲。
     默认（探针模式）只把它写入 data/market_temperature.json 的
     price_percentile_probe 字段，作为口径对照与漂移诊断，**绝不改 markets[].value**；
  3. 需显式 --publish-price 才允许用价格分位覆盖发布值（应急/诊断用，默认关闭），
     且要通过与 config/temperature_source.json 的 reference_snapshot 偏差护栏；
  4. 护栏：外部基准偏差、有效覆盖度、交易日、结构自洽、幂等、无过时表述。

被 scripts/update_daily.py 调用，复用 .github/workflows/daily_update.yml 已有的
cron（交易日 15:30 CST）与 workflow_dispatch 手动触发，以及 bot 的云端自动提交。
刻意不新增/修改任何工作流文件，避免 fine-grained token 缺 workflow 写权限的问题。

用法：
  python scripts/sync_temperature.py                    # 探针模式（默认）
  python scripts/sync_temperature.py --dry-run          # 只算不写
  python scripts/sync_temperature.py --publish-price    # 应急：价格分位覆盖发布值
  python scripts/sync_temperature.py --date YYYY-MM-DD
"""
import argparse
import datetime
import json
import os
import sys
import time
import urllib.request

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_PATH = os.path.join(ROOT, 'config', 'temperature_source.json')
DATA_PATH = os.path.join(ROOT, 'data', 'market_temperature.json')
MAINT_CONF = os.path.join(ROOT, 'maintenance', 'config.json')
CST = datetime.timezone(datetime.timedelta(hours=8))


def log(msg):
    print('[temperature] ' + msg, flush=True)


def read_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def http_get(url, timeout, ua):
    req = urllib.request.Request(url, headers={'User-Agent': ua})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode('utf-8', 'replace')


def fetch_weekly_closes(symbol, api, start, end, min_points):
    """多域名串行回退取近十年周收盘序列。

    返回 (closes, status, field)：
      'ok' / 'insufficient' / 'error'；field 记录实际使用的数组名（qfqweek / week），
      便于发现跨标的口径不一致。固定优先 qfqweek，避免与不复权 week 混用。
    """
    for domain in api['kline_domains']:
        url = api['kline_template'].format(domain=domain, symbol=symbol,
                                          start=start, end=end)
        for _ in range(int(api.get('retry_per_symbol', 2))):
            try:
                j = json.loads(http_get(url, api['timeout_sec'], api['user_agent']))
                node = (j.get('data') or {}).get(symbol) or {}
                arr, field = (node.get('qfqweek'), 'qfqweek') if node.get('qfqweek') \
                    else (node.get('week'), 'week')
                closes = []
                for row in (arr or []):
                    try:
                        c = float(row[2])   # [date, open, close, high, low, ...]
                    except (IndexError, TypeError, ValueError):
                        continue
                    if c > 0:
                        closes.append(c)
                if closes:
                    return closes, ('ok' if len(closes) >= min_points else 'insufficient'), field
            except Exception:
                pass
            time.sleep(0.15)
    return None, 'error', None


def percentile_10y(closes):
    """当前收盘在近十年序列中的百分位（中点法，0~1），避免端点恒为 0/1。"""
    cur = closes[-1]
    n = len(closes)
    le = sum(1 for x in closes if x <= cur)
    return (le - 0.5) / n


def collect_market(items, api, start, end, min_points, gap):
    """返回 (分位列表, 样本不足代码, 取数失败代码, 使用的数组名集合)。"""
    out, insufficient, failed, fields = [], [], [], set()
    for it in items:
        closes, status, field = fetch_weekly_closes(it['symbol'], api, start, end, min_points)
        if status == 'ok':
            out.append(percentile_10y(closes) * 100)
            if field:
                fields.add(field)
        elif status == 'insufficient':
            insufficient.append(it['symbol'])
        else:
            failed.append(it['symbol'])
        time.sleep(gap)
    return out, insufficient, failed, sorted(fields)


def is_trading_day(day, holidays):
    return day.weekday() < 5 and day.isoformat() not in set(holidays)


def load_holidays():
    try:
        return read_json(MAINT_CONF).get('market_holidays', [])
    except Exception:
        return []


def build_probe(base, va, vh, date, coverage, elapsed, caliber, trading, fields):
    """只写探针字段：价格分位对照，绝不触碰发布值与其他业务字段。"""
    d = json.loads(json.dumps(base))
    ref = caliber.get('reference_snapshot') or {}
    dev_a = round(va - float(ref['a_share']), 2) if ref.get('a_share') is not None else None
    dev_h = round(vh - float(ref['hk']), 2) if ref.get('hk') is not None else None
    warn = caliber.get('max_probe_deviation_degrees', 10)
    d['price_percentile_probe'] = {
        'schema': 'price-percentile-probe/v1',
        'date': date,
        'vendor': '腾讯财经公开行情接口（周线，前复权优先）',
        'rule': '当前周收盘价在近十年周收盘序列中的百分位（中点法），等权平均 ×100；价格位置，非估值位置',
        'a_share': va,
        'hk': vh,
        'effective_coverage': {'a_share': coverage['effective_a_share'],
                               'hk': coverage['effective_hk']},
        'nominal_coverage': {'a_share': coverage['a_share'], 'hk': coverage['hk']},
        'excluded': coverage['excluded'],
        'failed': coverage['failed'],
        'kline_fields_used': fields,
        'reference': {'date': ref.get('date'), 'a_share': ref.get('a_share'),
                      'hk': ref.get('hk'), 'rule': 'PE(TTM) 十年分位等权（发布口径）'},
        'deviation_vs_reference': {'a_share': dev_a, 'hk': dev_h},
        'deviation_note': (
            '与 PE 分位发布口径显著偏离，属口径差异（价格分位在上涨后系统性偏高），'
            '两者不可比、不可互相替代。' if (dev_a is not None and abs(dev_a) > warn)
            or (dev_h is not None and abs(dev_h) > warn) else '偏离在提示阈值内，仍属不同口径。'
        ),
        'elapsed_sec': round(elapsed, 2),
        'is_trading_day': trading,
        'note': '仅作口径对照与漂移诊断，不参与 markets[].value 发布；发布口径见 method.formula。'
    }
    return d


def build_json(base, va, vh, date, coverage, elapsed, us_value):
    """应急 publish 模式：用价格分位覆盖发布值（需显式 --publish-price）。

    与 v1 的差别：如实标注价格分位口径、美股值取自配置、delta 明确为跨日值。
    """
    d = json.loads(json.dumps(base))
    if d.get('schema') != 'market-temperature/v1' or len(d.get('markets', [])) != 3:
        raise RuntimeError('基线 schema 异常')

    short_date = date[5:].replace('-', '/')
    prev_a = d['markets'][0]['value']
    prev_h = d['markets'][1]['value']
    prev_u = d['markets'][2]['value']
    da, dh = round(va - prev_a, 2), round(vh - prev_h, 2)
    du = round(us_value - prev_u, 2)

    for idx, new_v, new_d in ((0, va, da), (1, vh, dh), (2, us_value, du)):
        m = d['markets'][idx]
        series = m['history']['series']
        if abs(series[-1] - m['value']) > 1e-9:
            raise RuntimeError('%s 基线折线末点 != 卡片值，schema 异常' % m['id'])
        series[-1] = new_v
        m['value'] = new_v
        m['delta'] = new_d

    d['update_time'] = date.replace('-', '/')
    d['data_as_of'] = date + ' 收盘'
    d['update_label'] = '应急价格分位口径（--publish-price）· 美股转录'
    d['data_note'] = (
        '%s 起当期温度被显式切换为「近十年周收盘价分位」应急口径（实际参与均值 A股 %d / 港股 %d，'
        '样本不足标的按口径排除），得 A股 %.2f° / 港股 %.2f°；美股沿用转录值 %.2f°。'
        '注意：价格分位与望京博格 PE(TTM) 十年分位**不是同一口径**，不可直接比较，'
        '正常发布应恢复 PE 分位转录口径。「十年温度走势」折线为示意形态，真实采样点见 real_history。'
        % (date, coverage['effective_a_share'], coverage['effective_hk'], va, vh, us_value)
    )
    d['method']['source_note'] = (
        '%s 起当期值由 --publish-price 应急切换为公开行情接口的近十年周收盘价分位，'
        '并如实标注口径差异；正常发布口径为 PE(TTM) 十年分位等权（method.formula）。'
        '公开行情接口不提供指数 PE(TTM) 十年分位，二者不可替代。' % date
    )
    d['verification']['checked_at'] = date
    d['verification']['display_note'] = (
        '%s 核对（应急价格分位口径）：A股 %.2f%+.2f=%.2f、港股 %.2f%+.2f=%.2f 自洽；'
        '美股 %.2f 为转录值。变化量为较上一采样点的跨日值，与参考图「较上一交易日」语义不同。'
        % (date, prev_a, da, va, prev_h, dh, vh, us_value)
    )
    d['verification']['current'] = {
        'date': date,
        'rule': '上一采样点温度 + 变化 = 当日温度（非交易日间隔为跨日变化）',
        'results': {
            'a_share': {'prev': prev_a, 'delta': da, 'expected': round(prev_a + da, 2),
                        'actual': va, 'consistent': abs(prev_a + da - va) < 0.005},
            'hk': {'prev': prev_h, 'delta': dh, 'expected': round(prev_h + dh, 2),
                   'actual': vh, 'consistent': abs(prev_h + dh - vh) < 0.005},
            'us': {'prev': prev_u, 'delta': du, 'expected': round(prev_u + du, 2),
                   'actual': us_value, 'consistent': abs(prev_u + du - us_value) < 0.005},
        },
        'source_check': {'a_share_price_percentile': round(va, 4),
                         'hk_price_percentile': round(vh, 4),
                         'note': '应急口径：价格分位，非 PE 分位'},
    }
    prev_stats = json.loads(json.dumps(d['observations'][-1]['stats']))
    obs = {
        'date': date,
        'label': '%s 收盘（应急价格分位口径 --publish-price）' % short_date,
        'values': {'a_share': va, 'hk': vh, 'us': us_value},
        'deltas': {'a_share': da, 'hk': dh, 'us': du},
        'stats': prev_stats,
        'stats_note': '十年统计沿用参考图标注口径，未随示意折线末点重算。',
        'note': '应急口径，与 PE 分位发布口径不可比；delta 为较上一采样点的跨日值。',
    }
    if d['observations'] and d['observations'][-1]['date'] == date:
        d['observations'][-1] = obs
    else:
        d['observations'].append(obs)
    for key, val, n in (('a', va, coverage['a_share']), ('hk', vh, coverage['hk'])):
        arr = d['real_history'][key]
        if arr and arr[-1][0] == date:
            arr[-1] = [date, val, n]
        else:
            arr.append([date, val, n])
    meta = {'va': va, 'vh': vh, 'da': da, 'dh': dh, 'prev_a': prev_a, 'prev_h': prev_h,
            'us': us_value}
    return d, meta


def validate(d, base, meta, date, coverage, caliber, publish):
    """结构与口径校验：结构不变、delta 自洽、幂等、外部基准护栏、覆盖度护栏。"""
    errs = []
    if d['schema'] != 'market-temperature/v1' or len(d['markets']) != 3:
        errs.append('schema / markets 数量变了')
    ms = d['markets']
    if publish:
        if abs(ms[0]['value'] - meta['va']) > 1e-9 or abs(ms[1]['value'] - meta['vh']) > 1e-9:
            errs.append('卡片值与价格分位不一致')
        if abs(ms[2]['value'] - meta['us']) > 1e-9:
            errs.append('美股转录值不一致')
        cov = caliber.get('require_full_coverage', True)
        if cov and (coverage['effective_a_share'] < coverage['a_share']
                    or coverage['effective_hk'] < coverage['hk']):
            errs.append('有效覆盖不足（A股 %d/%d、港股 %d/%d），拒绝用缩水样本发布'
                        % (coverage['effective_a_share'], coverage['a_share'],
                           coverage['effective_hk'], coverage['hk']))
        ref = caliber.get('reference_snapshot') or {}
        lim = float(caliber.get('max_publish_deviation_degrees', 5))
        for key, val in (('a_share', meta['va']), ('hk', meta['vh'])):
            if ref.get(key) is not None and abs(val - float(ref[key])) > lim:
                errs.append('%s 价格分位 %.2f 与 PE 分位基准 %.2f 偏差 %.2f° > %.1f°，拒绝发布'
                            % (key, val, float(ref[key]), abs(val - float(ref[key])), lim))
        for m in ms:
            if abs(m['history']['series'][-1] - m['value']) > 1e-9:
                errs.append('%s 折线末点 != 当日值' % m['id'])
        for i in (0, 1, 2):
            for k in ('mean', 'ge50', 'lt30'):
                if ms[i]['history'][k] != base['markets'][i]['history'][k]:
                    errs.append('%s 十年统计 %s 被意外重算' % (ms[i]['id'], k))
        for k, r in d['verification']['current']['results'].items():
            if not r['consistent']:
                errs.append('%s delta 校验不自洽' % k)
        dates = [o['date'] for o in d['observations']]
        if len(dates) != len(set(dates)):
            errs.append('observations 出现重复日期（幂等失效）')
        if dates[-1] != date:
            errs.append('observations 末点不是目标日期')
        if d['real_history']['a'][-1] != [date, meta['va'], coverage['a_share']]:
            errs.append('real_history.a 末点不对')
        if d['real_history']['hk'][-1] != [date, meta['vh'], coverage['hk']]:
            errs.append('real_history.hk 末点不对')
        for field, val in (('update_time', date.replace('-', '/')),
                           ('data_as_of', date + ' 收盘'), ('checked_at', date)):
            got = d['verification'].get(field) if field == 'checked_at' else d.get(field)
            if got != val:
                errs.append('%s 未同步为 %s（实际 %s）' % (field, val, got))
    else:
        # 探针模式：发布值必须与基线完全一致
        for i in range(3):
            if ms[i]['value'] != base['markets'][i]['value']:
                errs.append('探针模式意外改动了 %s 发布值' % ms[i]['id'])
        p = d.get('price_percentile_probe') or {}
        if p.get('date') != date:
            errs.append('探针字段日期不对')
    blob = json.dumps(d, ensure_ascii=False)
    for bad in ('未接入金融数据 MCP', '无法自动重算分位', '本组件未接入',
                'wind-finance', 'CODEBUDDY_MCP_CONFIG'):
        if bad in blob:
            errs.append('JSON 仍有已废弃依赖表述: ' + bad)
    return errs


def run(date=None, dry_run=False, publish_price=False):
    t0 = time.time()
    cfg = read_json(CONF_PATH)
    api = cfg['quote_api']
    win = cfg['window']
    uni = cfg['universe']
    caliber = cfg['caliber']
    us_value = float(caliber.get('us_value', 33.34))
    mode = 'publish-price（应急覆盖）' if publish_price else 'probe（探针，不改发布值）'
    today = datetime.datetime.now(CST).date()
    date = date or today.isoformat()
    day = datetime.date.fromisoformat(date)
    start = (day - datetime.timedelta(days=365 * int(win['years']) + 10)).isoformat()
    end = day.isoformat()
    gap = float(api['request_interval_sec'])
    min_points = int(win['min_points'])
    holidays = load_holidays()
    trading = is_trading_day(day, holidays)

    log('=== 温度同步 %s ｜ 模式 %s ｜ dry_run=%s ===' % (date, mode, dry_run))
    log('发布口径: PE(TTM) 十年分位等权（转录）；探针口径: %s 年周线价格分位'
        % win['years'])
    if not trading:
        log('! %s 非交易日（周末或休市日），仅做诊断，不写文件' % date)

    base = read_json(DATA_PATH)
    if base.get('schema') != 'market-temperature/v1' or len(base.get('markets', [])) != 3:
        log('!! 基线 schema 异常，跳过更新')
        return False

    log('[取数] A股 %d / 港股 %d 代理标的，串行 + 多域名回退'
        % (len(uni['a_share']), len(uni['hk'])))
    av, ia, fa, fld_a = collect_market(uni['a_share'], api, start, end, min_points, gap)
    hv, ih, fh, fld_h = collect_market(uni['hk'], api, start, end, min_points, gap)
    elapsed = time.time() - t0
    na, nh = len(av), len(hv)
    log('[取数] 有效 A股 %d/%d、港股 %d/%d，耗时 %.1fs，K线字段 %s'
        % (na, len(uni['a_share']), nh, len(uni['hk']), elapsed,
           ','.join(sorted(set(fld_a + fld_h))) or 'none'))
    if ia or ih:
        log('[取数] 样本不足（探针按 %d 周过滤）: %s' % (min_points, ','.join(ia + ih)))
    if fa or fh:
        log('[取数] 取数失败代码: ' + ','.join(fa + fh))
    if fa or fh or na < 30 or nh < 5:
        log('!! 取数不完整（有效 A股 %d/%d、港股 %d/%d），跳过更新并保留上次数据'
            % (na, len(uni['a_share']), nh, len(uni['hk'])))
        return False

    va = round(sum(av) / na, 2)
    vh = round(sum(hv) / nh, 2)
    coverage = {'a_share': len(uni['a_share']), 'hk': len(uni['hk']),
                'effective_a_share': na, 'effective_hk': nh,
                'excluded': ia + ih, 'failed': fa + fh}
    ref = caliber.get('reference_snapshot') or {}
    dev_a = round(va - float(ref['a_share']), 2) if ref.get('a_share') is not None else 0
    dev_h = round(vh - float(ref['hk']), 2) if ref.get('hk') is not None else 0
    log('[护栏] PE 分位基准 %s：A股 %.2f / 港股 %.2f / 美股 %.2f'
        % (ref.get('date', '--'), ref.get('a_share', 0), ref.get('hk', 0), ref.get('us', 0)))
    log('[护栏] 价格分位探针：A股 %.2f (%+.2f) / 港股 %.2f (%+.2f)'
        % (va, dev_a, vh, dev_h))

    d = build_probe(base, va, vh, date, coverage, elapsed, caliber, trading,
                    sorted(set(fld_a + fld_h)))
    meta = None
    if publish_price:
        d, meta = build_json(d, va, vh, date, coverage, elapsed, us_value)
    errs = validate(d, base, meta, date, coverage, caliber, publish_price)
    if errs:
        log('!! 校验失败，拒绝写入：')
        for e in errs:
            log('   - ' + e)
        return False
    log('校验 PASS：发布值未被污染 / 护栏 / 结构自洽 / 无废弃依赖表述')
    if dry_run:
        log('DRY RUN：未写文件')
        return True
    if not trading:
        log('非交易日：未写文件')
        return True

    # 探针模式：值无变化则不写，避免每日无谓提交
    if not publish_price and base.get('price_percentile_probe') == d.get('price_percentile_probe'):
        log('探针值与上次一致，无需写文件')
        return True
    with open(DATA_PATH, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.write('\n')
    log('BUILD OK：已写入 %s' % os.path.relpath(DATA_PATH, ROOT))
    return True


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default=None)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--publish-price', action='store_true',
                    help='应急：用价格分位覆盖发布值（默认关闭，需通过基准偏差与覆盖度护栏）')
    a = ap.parse_args()
    ok = run(a.date, a.dry_run, a.publish_price)
    sys.exit(0 if ok else 1)
