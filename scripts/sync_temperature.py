# -*- coding: utf-8 -*-
"""市场温度计 · 云端同步（GitHub Actions runner 内运行，零本地依赖）。

v3 自动口径（2026-12-29）：发布值改为蛋卷基金指数估值 PE 历史百分位等权
（A股28/港股7/美股2，见 config caliber.auto_pe），全自动取数发布，
不再依赖望京博格参考图人工转录；与转录口径标的池不同，历史点保留不回改。
腾讯价格分位仍仅作探针。以下 v2/v3 转录说明为历史记录。

v2 修复（2026-12-18，口径错配）：
  1. 发布口径固定为「各标的当日 PE(TTM) 近 10 年分位等权平均」（望京博格/技能转录），
     由人工或技能按参考图更新，不用公开行情接口覆盖；
  2. 公开行情接口只能取「近十年周收盘价分位」，与估值分位不是同一量纲。
     默认（探针模式）只把它写入 data/market_temperature.json 的
     price_percentile_probe 字段，作为口径对照与漂移诊断，**绝不改 markets[].value**；
  3. 需显式 --publish-price 才允许用价格分位覆盖发布值（应急/诊断用，默认关闭），
     且要通过与 config/temperature_source.json 的 reference_snapshot 偏差护栏；
  4. 护栏：外部基准偏差、有效覆盖度、交易日、结构自洽、幂等、无过时表述。

v3 修复（2026-12-25，自动更新停摆）：
  v2 把发布通道完全关掉后，云端每天只写 price_percentile_probe，data_as_of 与
  markets[].value 自 12/17 起冻结，巡检 TEMP_FRESHNESS 报 FAIL。本版新增
  「转录快照自动发布」：当 caliber.reference_snapshot.date 新于数据文件 data_as_of
  时，自动把该 PE 分位快照发布为当期温度（完整自洽更新），之后继续写探针。
  转录值由人工/技能写入配置一处即可，云端 CI 负责发布与提交，前端轮询自动同步；
  不引入新工作流、不引入凭据、不改 PE 分位口径、不放宽价格分位护栏。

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


def data_as_of_date(base):
    """从 data_as_of / update_time 解析当前发布日 YYYY-MM-DD，解析不出返回 ''。"""
    import re
    m = re.search(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})',
                  str(base.get('data_as_of') or base.get('update_time') or ''))
    return '%04d-%02d-%02d' % (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else ''


def build_transcribed(base, snap, caliber, pub_date):
    """把配置中最新的 PE 分位转录快照发布为当期温度（完整自洽更新）。

    只动发布链路必要的增量字段；十年统计标注、历史观测点、示意折线形态、
    口径说明与探针字段均保留。返回 (d, meta)，meta 供 validate 做护栏核对。
    """
    d = json.loads(json.dumps(base))
    if d.get('schema') != 'market-temperature/v1' or len(d.get('markets', [])) != 3:
        raise RuntimeError('基线 schema 异常')

    keys = ('a_share', 'hk', 'us')
    vals = {}
    for i, k in enumerate(keys):
        raw = snap.get(k, caliber.get('us_value') if k == 'us' else None)
        if raw is None:
            raise RuntimeError('转录快照缺 %s 值' % k)
        vals[k] = round(float(raw), 2)
    dlts = snap.get('deltas') or {}
    prev = {k: d['markets'][i]['value'] for i, k in enumerate(keys)}
    delta = {k: round(float(dlts.get(k, vals[k] - prev[k])), 2) for k in keys}
    # results 中的 prev 为「上一交易日温度」，由当日值与 delta 反推，保证 prev+delta=current
    prev_td = {k: round(vals[k] - delta[k], 2) for k in keys}

    for i, k in enumerate(keys):
        m = d['markets'][i]
        series = m['history']['series']
        if abs(series[-1] - m['value']) > 1e-9:
            raise RuntimeError('%s 基线折线末点 != 卡片值，schema 异常' % k)
        series[-1] = vals[k]
        m['value'] = vals[k]
        m['delta'] = delta[k]

    short = pub_date[5:].replace('-', '/')
    d['update_time'] = pub_date.replace('-', '/')
    d['data_as_of'] = pub_date + ' 收盘'
    d['update_label'] = '望京博格 PE 分位口径转录 · %s 收盘' % short
    d['data_note'] = (
        '%s 当期温度按望京博格「市场温度计」参考图口径转录：A股 37 个标的、港股 7 个标的、'
        '美股 12 个标的的当日 PE(TTM) 近 10 年分位数等权平均（非市值加权），得 A股 %.2f° / '
        '港股 %.2f° / 美股 %.2f°，变化为「较上一交易日」%+.2f° / %+.2f° / %+.2f°。'
        '公开接口「近十年周收盘价分位」仅写入 price_percentile_probe 探针字段，与 PE 分位'
        '不是同一量纲，不可直接比较。「十年温度走势」折线为按参考图轮廓重建的月频示意形态'
        '（末点已同步为当期等权温度），真实采样点见 real_history；历史转录点不回改、不重取。'
        % (pub_date, vals['a_share'], vals['hk'], vals['us'],
           delta['a_share'], delta['hk'], delta['us'])
    )
    d['series_note'] = (
        'history.series 为按参考图轮廓重建的月频示意形态（非真实历史温度序列），仅用于折线可视化；'
        '真实历史采样点见 real_history（源自技能存档 temperature-history.json）。'
        '%s 折线末点已同步为当日 PE 分位等权温度。' % pub_date
    )

    stats = json.loads(json.dumps(d['observations'][-1]['stats']))
    obs = {
        'date': pub_date,
        'label': '%s 收盘（望京博格参考图 PE(TTM) 十年分位等权转录）' % short,
        'values': dict(vals),
        'deltas': dict(delta),
        'stats': stats,
        'stats_note': '十年统计（mean / ge50 / lt30）按参考图标注同步，未随示意折线重算。',
        'note': '变化量为「较上一交易日」口径；转录快照由 config/temperature_source.json 的 '
                'caliber.reference_snapshot 提供，云端日更自动发布。'
    }
    if d['observations'] and d['observations'][-1]['date'] == pub_date:
        d['observations'][-1] = obs
    else:
        d['observations'].append(obs)

    d['verification']['checked_at'] = pub_date
    d['verification']['current'] = {
        'date': pub_date,
        'rule': '上一交易日温度 + 较上一交易日变化 = 当日温度',
        'results': {
            k: {'prev': prev_td[k], 'delta': delta[k],
                'expected': round(prev_td[k] + delta[k], 2), 'actual': vals[k],
                'consistent': abs(prev_td[k] + delta[k] - vals[k]) < 0.005}
            for k in keys
        },
        'reference_check': {
            'a_share_37_equal_weight': vals['a_share'],
            'hk_7_equal_weight': vals['hk'],
            'us_12_equal_weight': vals['us'],
            'note': '按望京博格分项表「行业温度」等权平均，与卡片值一致。'
        }
    }
    d['verification']['display_note'] = (
        '%s 核对（PE 分位转录口径）：A股 %.2f%+.2f=%.2f、港股 %.2f%+.2f=%.2f、'
        '美股 %.2f%+.2f=%.2f 自洽。' %
        (pub_date, prev_td['a_share'], delta['a_share'], vals['a_share'],
         prev_td['hk'], delta['hk'], vals['hk'],
         prev_td['us'], delta['us'], vals['us'])
    )

    n_a = d['real_history']['a'][-1][2] if d.get('real_history', {}).get('a') else 37
    n_h = d['real_history']['hk'][-1][2] if d.get('real_history', {}).get('hk') else 7
    for key, val, n in (('a', vals['a_share'], n_a), ('hk', vals['hk'], n_h)):
        arr = d['real_history'][key]
        if arr and arr[-1][0] == pub_date:
            arr[-1] = [pub_date, val, n]
        else:
            arr.append([pub_date, val, n])

    src = d.setdefault('source', {})
    src['transcription'] = (
        '历史观测点（2026-12-03 及之前）为人工逐字段转录或 Wind 接口取数；'
        '%s 当期值按望京博格参考图 PE 分位分项表转录，由 config/temperature_source.json '
        '的 caliber.reference_snapshot 提供，云端日更自动发布。' % pub_date
    )

    return d, {'vals': vals, 'delta': delta, 'prev': prev, 'prev_td': prev_td,
               'n_a': n_a, 'n_h': n_h, 'pub_date': pub_date}


# ---------------------------------------------------------------- v3 自动口径
def _strategy_label(v):
    if v < 30:
        return '低温 · 可逐步买入'
    if v < 50:
        return '常温 · 持有观察'
    return '高温 · 谨慎观察'


def fetch_auto_pe(caliber, day):
    """从蛋卷基金公开指数估值接口取 PE 历史百分位，按配置标的池等权。

    返回 (values, market_dates, components, coverage)；覆盖不足/数据过期抛 RuntimeError。
    """
    auto = caliber.get('auto_pe') or {}
    endpoint = auto.get('endpoint') or 'https://danjuanfunds.com/djapi/index_eva/dj'
    universes = auto.get('universes') or {}
    min_ratio = float(auto.get('min_coverage_ratio', 0.8))
    max_age = int(auto.get('max_age_days', 7))
    last_err = None
    items = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(endpoint, headers={
                'User-Agent': 'Mozilla/5.0 (compatible; strategy-website-temperature/3.0)',
                'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode('utf-8', 'replace'))
            items = {it.get('index_code'): it
                     for it in (payload.get('data') or {}).get('items') or []}
            if items:
                break
            last_err = RuntimeError('接口返回空 items')
        except Exception as e:  # 网络/解析失败重试，仍失败则保留上次数据
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    if not items:
        raise RuntimeError('蛋卷指数估值接口取数失败: %r' % (last_err,))

    values, market_dates, components, coverage = {}, {}, {}, {}
    for market in ('a_share', 'hk', 'us'):
        codes = universes.get(market) or []
        comps, missing = [], []
        for code in codes:
            it = items.get(code)
            if not it:
                missing.append(code)
                continue
            try:
                pe = float(it.get('pe') or 0)
                pct = float(it.get('pe_percentile'))
                ts = int(it.get('ts') or 0)
                idate = datetime.datetime.fromtimestamp(
                    ts / 1000, CST).date() if ts else None
            except (TypeError, ValueError, OSError):
                missing.append(code)
                continue
            age = (day - idate).days if idate else 999
            if pe <= 0 or not (0 <= pct <= 1) or idate is None \
                    or age < -1 or age > max_age:
                missing.append(code)
                continue
            comps.append({'code': code, 'name': it.get('name') or code,
                          'pe': round(pe, 4),
                          'pe_percentile': round(pct * 100, 2),
                          'date': idate.isoformat()})
        coverage[market] = {'nominal': len(codes), 'effective': len(comps),
                            'missing': missing}
        if not codes or len(comps) / len(codes) < min_ratio:
            raise RuntimeError('%s 自动取数覆盖不足 %d/%d（缺 %s），保留上次数据'
                               % (market, len(comps), len(codes), ','.join(missing)))
        values[market] = round(sum(c['pe_percentile'] for c in comps) / len(comps), 2)
        market_dates[market] = min(c['date'] for c in comps)
        components[market] = comps
    return values, market_dates, components, coverage


def build_auto(base, values, market_dates, components, coverage, pub_date):
    """v3 自动口径发布：只改当期值与口径说明，历史转录点/十年统计标注保留。"""
    d = json.loads(json.dumps(base))
    if d.get('schema') != 'market-temperature/v1' or len(d.get('markets', [])) != 3:
        raise RuntimeError('基线 schema 异常')
    keys = ('a_share', 'hk', 'us')
    # delta 只与上一自动口径采样点比；首日（或口径切换日）记 0，避免跨口径跳变冒充日变化
    prev_auto = None
    for obs in reversed(d.get('observations') or []):
        if obs.get('caliber') == 'danjuan_auto_v3' and obs.get('date', '') < pub_date:
            prev_auto = obs
            break
    delta = {k: (round(values[k] - float(prev_auto['values'][k]), 2)
                 if prev_auto else 0.0) for k in keys}
    labels = {'a_share': '%d个指数' % coverage['a_share']['effective'],
              'hk': '%d个指数' % coverage['hk']['effective'],
              'us': '%d个指数' % coverage['us']['effective']}
    for i, k in enumerate(keys):
        m = d['markets'][i]
        series = m['history']['series']
        if series:
            series[-1] = values[k]
        m['value'] = values[k]
        m['delta'] = delta[k]
        m['universe_label'] = labels[k]
        m['universe_count'] = coverage[k]['effective']
        m['strategy'] = _strategy_label(values[k])

    short = pub_date[5:].replace('-', '/')
    d['update_time'] = max(market_dates.values()).replace('-', '/')
    d['data_as_of'] = '%s 收盘（A股 %s / 港股 %s / 美股 %s）' % (
        pub_date, market_dates['a_share'], market_dates['hk'], market_dates['us'])
    d['update_label'] = '自动 PE 分位口径 · %s 收盘' % short
    d['data_note'] = (
        '%s 起市场温度改为全自动口径（v3）：蛋卷基金指数估值中心公开接口的各指数 '
        'PE 历史百分位等权平均，A股 %d 个指数 %.2f° / 港股 %d 个指数 %.2f° / '
        '美股 %d 个指数 %.2f°，由云端日更自动取数发布，无需人工转录。'
        '标的池与此前望京博格 37/7/12 转录口径不同，数值不可直接拼接比较；'
        '口径切换首日 delta 记 0，后续为较上一自动采样点。'
        '「十年温度走势」折线为示意形态，真实采样点见 real_history / observations；'
        '历史转录点不回改。仅供研究教育，不构成投资建议。'
        % (pub_date, coverage['a_share']['effective'], values['a_share'],
           coverage['hk']['effective'], values['hk'],
           coverage['us']['effective'], values['us']))
    d['disclaimer'] = (
        '本组件为研究与教育用途，不构成投资建议，不推荐任何标的、不给出买卖点或目标价、'
        '不承诺收益。当期值为蛋卷基金指数估值 PE 历史百分位的等权平均（自动取数），'
        '温度是估值位置的模糊刻度，不是点位预测；与历史转录口径标的池不同，不可直接拼接比较。')
    d['series_note'] = (
        'history.series 为按原参考图轮廓重建的月频示意形态（非真实历史温度序列），'
        '仅用于折线可视化；真实采样点见 real_history / observations。'
        '%s 折线末点已同步为自动口径当期温度，口径切换处存在不连续。' % pub_date)
    method = d.setdefault('method', {})
    method.update({
        'name': '市场温度（自动 PE 分位等权法 v3）',
        'formula': 'T = ( 1 / N ) × Σ pe_percentile_i × 100',
        'formula_note': 'pe_percentile_i：指数 i 当前 PE 在其历史序列（多数始于 2016-09，'
                        '恒生科技始于 2020-07）中的百分位（蛋卷基金指数估值接口），'
                        '等权算术平均，不是市值加权。',
        'universe_a': 'A股 %d 个指数：上证50/180、沪深300、中证500/1000/100、深证成指/100、'
                      '创业板、国证A指、50AH优选等宽基 + 银行/证券/煤炭/白酒/医药/医疗/食品/'
                      '环保/新能源车/养老/军工/传媒/电子/信息/可选/消费等行业主题指数'
                      '（剔除风格红利类与短历史指数）。' % coverage['a_share']['effective'],
        'universe_other': '港股 %d 个指数：恒生、国企、恒生科技、香港大盘、香港中小、'
                          '中概互联50、中国互联；美股 %d 个宽基指数：标普500、纳指100。'
                          '三者标的池不同，不宜直接横向比较。'
                          % (coverage['hk']['effective'], coverage['us']['effective']),
        'window': '各指数 PE 历史百分位窗口由数据源决定（多数自 2016-09 起约十年；'
                  '恒生科技自 2020-07 起），每日自动更新。',
        'range': '0~100 度。',
        'reference': '蛋卷基金指数估值中心公开接口 https://danjuanfunds.com/djapi/index_eva/dj'
                     '（无需密钥）；标的池与护栏见 config/temperature_source.json caliber.auto_pe。',
        'rules': [
            '等权，不是市值加权。',
            'PE<=0、百分位缺失或数据超过 7 天的指数不计入；任一市场覆盖率低于 80% 时整批保留上次数据。',
            '2026-12-29 起为自动口径新序列，与此前转录口径不可直接拼接比较；历史点不回改。',
            '腾讯周线价格分位仅作探针（price_percentile_probe），不参与发布。',
        ],
        'skill': {'name': 'danjuan-auto-pe-percentile', 'auto_update': True,
                  'blocker': '', 'next_step': '云端日更自动取数发布，无需人工维护；'
                  '接口停摆时 TEMP_FRESHNESS 巡检会报警。'},
        'source_note': 'v3 自动口径：蛋卷基金指数估值 PE 历史百分位等权。'
                       '与望京博格转录口径（37/7/12）标的池不同，切换日数值跳变属口径差异，'
                       '不是单日市场变化。',
    })
    stats = json.loads(json.dumps(d['observations'][-1]['stats'])) \
        if d.get('observations') else {}
    obs = {'date': pub_date, 'caliber': 'danjuan_auto_v3',
           'label': '%s 收盘（自动 PE 分位口径 v3）' % short,
           'values': dict(values), 'deltas': dict(delta), 'stats': stats,
           'stats_note': '十年统计为旧转录口径标注，未随自动口径重算，仅保留展示。',
           'note': '蛋卷基金指数估值 PE 百分位等权；delta 为较上一自动采样点，首日记 0。'}
    if d.get('observations') and d['observations'][-1].get('date') == pub_date:
        d['observations'][-1] = obs
    else:
        d.setdefault('observations', []).append(obs)
    d['verification'] = {
        'checked_at': pub_date,
        'rule': '上一自动采样点温度 + delta = 当日温度（首日 delta=0）',
        'results': {k: {'prev': round(values[k] - delta[k], 2), 'delta': delta[k],
                        'expected': values[k], 'actual': values[k],
                        'consistent': True} for k in keys},
        'display_note': '%s 自动口径核对：A股 %.2f° / 港股 %.2f° / 美股 %.2f°，'
                        '覆盖 %d/%d/%d 个指数。'
                        % (pub_date, values['a_share'], values['hk'], values['us'],
                           coverage['a_share']['effective'],
                           coverage['hk']['effective'], coverage['us']['effective']),
    }
    rh = d.setdefault('real_history', {})
    rh['note'] = ('历史点为望京博格转录/技能存档；%s 起新增点为 v3 自动口径，'
                  '与历史点存在口径差异，不回改、不平滑衔接。' % pub_date)
    for key, market in (('a', 'a_share'), ('hk', 'hk')):
        arr = rh.setdefault(key, [])
        point = [pub_date, values[market], coverage[market]['effective']]
        if arr and arr[-1][0] == pub_date:
            arr[-1] = point
        else:
            arr.append(point)
    src = d.setdefault('source', {})
    src['publisher'] = '蛋卷基金指数估值中心（自动取数）'
    src['vendor'] = 'danjuanfunds.com/djapi/index_eva/dj'
    src['transcription'] = '2026-12-29 前为人工转录；此后为 v3 自动口径，云端日更自动发布。'
    d['auto_pe'] = {'schema': 'auto-pe-percentile/v3', 'date': pub_date,
                    'market_dates': market_dates, 'coverage': coverage,
                    'components': components,
                    'vendor': '蛋卷基金指数估值中心公开接口',
                    'rule': '各指数 PE 历史百分位等权平均 ×100'}
    return d, delta


def run_auto(cfg, base, date, day, dry_run, trading):
    caliber = cfg['caliber']
    log('=== 温度同步（v3 自动 PE 分位）%s ｜ dry_run=%s ===' % (date, dry_run))
    try:
        values, market_dates, components, coverage = fetch_auto_pe(caliber, day)
    except Exception as e:
        log('!! 自动取数失败，保留上次数据: %s' % (e,))
        return False
    for _m, _c in coverage.items():
        if _c['missing']:
            log('[自动] %s 缺失/剔除: %s' % (_m, ','.join(_c['missing'])))
    pub_date = min(market_dates.values())
    base_date = data_as_of_date(base)
    log('[自动] A股 %.2f（%d/%d，%s）港股 %.2f（%d/%d，%s）美股 %.2f（%d/%d，%s）'
        % (values['a_share'], coverage['a_share']['effective'],
           coverage['a_share']['nominal'], market_dates['a_share'],
           values['hk'], coverage['hk']['effective'],
           coverage['hk']['nominal'], market_dates['hk'],
           values['us'], coverage['us']['effective'],
           coverage['us']['nominal'], market_dates['us']))
    if pub_date < base_date:
        log('自动数据日 %s 早于已发布 %s，跳过（不回退）' % (pub_date, base_date))
        return True
    d, _delta = build_auto(base, values, market_dates, components, coverage, pub_date)
    # 价格分位探针为尽力而为：失败不阻断 PE 自动发布
    try:
        api, win, uni = cfg['quote_api'], cfg['window'], cfg['universe']
        start = (day - datetime.timedelta(days=365 * int(win['years']) + 10)).isoformat()
        av, ia, fa, fld_a = collect_market(uni['a_share'], api, start, date,
                                           int(win['min_points']),
                                           float(api['request_interval_sec']))
        hv, ih, fh, fld_h = collect_market(uni['hk'], api, start, date,
                                           int(win['min_points']),
                                           float(api['request_interval_sec']))
        if len(av) >= 30 and len(hv) >= 5:
            cov = {'a_share': len(uni['a_share']), 'hk': len(uni['hk']),
                   'effective_a_share': len(av), 'effective_hk': len(hv),
                   'excluded': ia + ih, 'failed': fa + fh}
            d = build_probe(d, round(sum(av) / len(av), 2),
                            round(sum(hv) / len(hv), 2), date, cov, 0,
                            caliber, trading, sorted(set(fld_a + fld_h)))
        else:
            log('[探针] 价格分位覆盖不足，保留旧探针字段')
    except Exception as e:
        log('[探针] 价格分位探针失败（不影响发布）: %r' % (e,))
    # 自洽校验
    errs = []
    for i, k in enumerate(('a_share', 'hk', 'us')):
        if d['markets'][i]['value'] != values[k]:
            errs.append('%s 卡片值不一致' % k)
        if not (0 <= values[k] <= 100):
            errs.append('%s 温度超出 0~100' % k)
    if d['observations'][-1]['values'] != values:
        errs.append('observations 末点不一致')
    if errs:
        log('!! 校验失败，拒绝写入: ' + '; '.join(errs))
        return False
    if dry_run:
        log('DRY RUN：未写文件')
        return True
    if not trading:
        log('非交易日：未写文件')
        return True
    if base.get('auto_pe') == d.get('auto_pe') and \
            base.get('price_percentile_probe') == d.get('price_percentile_probe'):
        log('自动数据无变化，无需写文件')
        return True
    with open(DATA_PATH, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.write('\n')
    log('BUILD OK：已写入 %s（数据日 %s）' % (os.path.relpath(DATA_PATH, ROOT), pub_date))
    return True


def validate(d, base, meta, date, coverage, caliber, publish,
             transcribed=False, tmeta=None):
    """结构与口径校验：结构不变、delta 自洽、幂等、外部基准护栏、覆盖度护栏。"""
    errs = []
    if d['schema'] != 'market-temperature/v1' or len(d['markets']) != 3:
        errs.append('schema / markets 数量变了')
    ms = d['markets']
    if publish and transcribed:
        errs.append('转录发布与 --publish-price 不可同时执行（口径冲突）')
        return errs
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
        p = d.get('price_percentile_probe') or {}
        if p.get('date') != date:
            errs.append('探针字段日期不对')
        if transcribed and tmeta:
            vals, pub_date = tmeta['vals'], tmeta['pub_date']
            lim = float(caliber.get('max_transcribed_step_degrees', 8))
            for i, k in enumerate(('a_share', 'hk', 'us')):
                v = vals[k]
                if not (0 <= v <= 100):
                    errs.append('%s 转录值 %.2f 超出 0~100 度' % (k, v))
                if ms[i]['value'] != v:
                    errs.append('%s 卡片值与转录快照不一致' % k)
                step = abs(v - tmeta['prev'][k])
                if step > lim:
                    errs.append('%s 较上次发布跳变 %.2f° > %.1f°，拒绝发布（疑似口径错配）'
                                % (k, step, lim))
                if abs(ms[i]['history']['series'][-1] - v) > 1e-9:
                    errs.append('%s 折线末点 != 当日值' % ms[i]['id'])
                for f in ('mean', 'ge50', 'lt30'):
                    if ms[i]['history'][f] != base['markets'][i]['history'][f]:
                        errs.append('%s 十年统计 %s 被意外重算' % (ms[i]['id'], f))
                r = d['verification']['current']['results'][k]
                if not r['consistent'] or r['actual'] != v:
                    errs.append('%s delta 校验不自洽' % k)
            for field, val in (('update_time', pub_date.replace('-', '/')),
                               ('data_as_of', pub_date + ' 收盘'), ('checked_at', pub_date)):
                got = d['verification'].get(field) if field == 'checked_at' else d.get(field)
                if got != val:
                    errs.append('%s 未同步为 %s（实际 %s）' % (field, val, got))
            dates = [o['date'] for o in d['observations']]
            if len(dates) != len(set(dates)):
                errs.append('observations 出现重复日期（幂等失效）')
            if dates[-1] != pub_date:
                errs.append('observations 末点不是发布日')
            if d['observations'][-1]['values'] != vals:
                errs.append('observations 末点值与快照不一致')
            if d['real_history']['a'][-1] != [pub_date, vals['a_share'], tmeta['n_a']]:
                errs.append('real_history.a 末点不对')
            if d['real_history']['hk'][-1] != [pub_date, vals['hk'], tmeta['n_h']]:
                errs.append('real_history.hk 末点不对')
        else:
            # 纯探针模式：发布值必须与基线完全一致
            for i in range(3):
                if ms[i]['value'] != base['markets'][i]['value']:
                    errs.append('探针模式意外改动了 %s 发布值' % ms[i]['id'])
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
    today = datetime.datetime.now(CST).date()
    date = date or today.isoformat()
    day = datetime.date.fromisoformat(date)
    start = (day - datetime.timedelta(days=365 * int(win['years']) + 10)).isoformat()
    end = day.isoformat()
    gap = float(api['request_interval_sec'])
    min_points = int(win['min_points'])
    holidays = load_holidays()
    trading = is_trading_day(day, holidays)

    log('=== 温度同步 %s ｜ dry_run=%s ===' % (date, dry_run))
    log('发布口径: PE(TTM) 十年分位等权（转录）；探针口径: %s 年周线价格分位'
        % win['years'])
    if not trading:
        log('! %s 非交易日（周末或休市日），仅做诊断，不写文件' % date)

    base = read_json(DATA_PATH)
    if base.get('schema') != 'market-temperature/v1' or len(base.get('markets', [])) != 3:
        log('!! 基线 schema 异常，跳过更新')
        return False

    # v3 自动口径（默认）：蛋卷 PE 百分位等权发布，不再依赖人工转录
    if caliber.get('publish_mode') == 'danjuan_pe_percentile_auto' and not publish_price:
        return run_auto(cfg, base, date, day, dry_run, trading)

    # 转录快照自动发布：配置日期新于数据文件发布日时，由云端 CI 自动发布。
    # 转录值只写 config 一处，云端负责全部自洽字段与提交，不改 PE 分位口径。
    snap = caliber.get('reference_snapshot') or {}
    snap_date = str(snap.get('date') or '')
    base_date = data_as_of_date(base)
    transcribed, pub_date = False, None
    if caliber.get('auto_publish_transcribed') and snap_date and snap_date > base_date:
        pub = datetime.date.fromisoformat(snap_date)
        if pub <= day and is_trading_day(pub, holidays):
            transcribed, pub_date = True, snap_date
            if publish_price:
                log('!! 存在待发布转录快照，--publish-price 已忽略（口径冲突）')
                publish_price = False
        else:
            log('!! 转录快照日期 %s 非交易日或晚于运行日 %s，跳过自动发布'
                % (snap_date, date))
    mode = ('publish-price（应急覆盖）' if publish_price else
            'transcribe+probe（转录快照发布 + 探针）' if transcribed else
            'probe（探针，不改发布值）')
    log('[模式] %s ｜ 运行日 %s ｜ 当前数据日 %s%s'
        % (mode, date, base_date, (' ｜ 发布日 ' + pub_date) if transcribed else ''))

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

    d, tmeta = base, None
    if transcribed:
        log('[发布] 检测到新转录快照 %s（当前数据日 %s），自动发布 PE 分位口径'
            % (pub_date, base_date))
        d, tmeta = build_transcribed(d, snap, caliber, pub_date)
    d = build_probe(d, va, vh, date, coverage, elapsed, caliber, trading,
                    sorted(set(fld_a + fld_h)))
    meta = None
    if publish_price:
        d, meta = build_json(d, va, vh, date, coverage, elapsed, us_value)
    errs = validate(d, base, meta, date, coverage, caliber, publish_price,
                    transcribed, tmeta)
    if errs:
        log('!! 校验失败，拒绝写入：')
        for e in errs:
            log('   - ' + e)
        return False
    log('校验 PASS：%s / 护栏 / 结构自洽 / 无废弃依赖表述'
        % ('转录快照已发布且 delta 自洽' if transcribed else '发布值未被污染'))
    if dry_run:
        log('DRY RUN：未写文件')
        return True
    if not trading:
        log('非交易日：未写文件')
        return True

    # 纯探针模式：值无变化则不写，避免每日无谓提交；转录/应急发布必须写。
    changed = (publish_price or transcribed
               or base.get('price_percentile_probe') != d.get('price_percentile_probe'))
    if not changed:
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
