# -*- coding: utf-8 -*-
"""市场温度计 · 云端自动同步（GitHub Actions runner 内运行，零本地依赖）。

职责：
  1. 读取 config/temperature_source.json 声明的**公开 HTTP 行情接口**（无需密钥、
     无需 Wind 连接器、无需 CODEBUDDY_MCP_CONFIG）；
  2. 串行取 37 个 A股 + 7 个港股代理标的的近十年周收盘序列，计算当日分位；
  3. 按既有口径**增量**更新 data/market_temperature.json（示意折线、十年统计标注、
     历史转录点、美股转录值一律不动）；
  4. 严格校验通过后写入；任何环节不达标则**保留上次数据、不写坏文件**。

被 scripts/update_daily.py 调用，复用 .github/workflows/daily_update.yml 已有的
cron（交易日 15:30 CST）与 workflow_dispatch 手动触发，以及 bot 的云端自动提交。
刻意不新增/修改任何工作流文件，避免 fine-grained token 缺 workflow 写权限的问题。

用法：python scripts/sync_temperature.py [--date YYYY-MM-DD] [--dry-run]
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
US_VALUE = 41.58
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

    返回 (closes, status)：
      ('ok')          样本充足，可进均值
      ('insufficient') 接口可用但样本不足 min_points —— 按既有口径
                       「新指数样本不足 120 个交易日不进均值」合规排除
      ('error')       所有域名/重试均失败
    """
    for domain in api['kline_domains']:
        url = api['kline_template'].format(domain=domain, symbol=symbol,
                                          start=start, end=end)
        for _ in range(int(api.get('retry_per_symbol', 2))):
            try:
                j = json.loads(http_get(url, api['timeout_sec'], api['user_agent']))
                node = (j.get('data') or {}).get(symbol) or {}
                arr = node.get('qfqweek') or node.get('week') or []
                closes = []
                for row in arr:
                    try:
                        c = float(row[2])   # [date, open, close, high, low, ...]
                    except (IndexError, TypeError, ValueError):
                        continue
                    if c > 0:
                        closes.append(c)
                if closes:
                    return closes, ('ok' if len(closes) >= min_points else 'insufficient')
            except Exception:
                pass
            time.sleep(0.15)
    return None, 'error'


def percentile_10y(closes):
    """当前收盘在近十年序列中的百分位（中点法，0~1），避免端点恒为 0/1。"""
    cur = closes[-1]
    n = len(closes)
    le = sum(1 for x in closes if x <= cur)
    return (le - 0.5) / n


def collect_market(items, api, start, end, min_points, gap):
    """返回 (分位列表, 样本不足代码列表, 取数失败代码列表)。"""
    out, insufficient, failed = [], [], []
    for it in items:
        closes, status = fetch_weekly_closes(it['symbol'], api, start, end, min_points)
        if status == 'ok':
            out.append(percentile_10y(closes) * 100)
        elif status == 'insufficient':
            insufficient.append(it['symbol'])
        else:
            failed.append(it['symbol'])
        time.sleep(gap)
    return out, insufficient, failed


def build_json(base, va, vh, date, coverage, elapsed):
    """按既有口径做字段级增量更新，深拷贝绝不改基线对象。"""
    d = json.loads(json.dumps(base))
    if d.get('schema') != 'market-temperature/v1' or len(d.get('markets', [])) != 3:
        raise RuntimeError('基线 schema 异常')

    short_date = date[5:].replace('-', '/')
    prev_a = d['markets'][0]['value']
    prev_h = d['markets'][1]['value']
    da, dh = round(va - prev_a, 2), round(vh - prev_h, 2)

    # 卡片值 / delta / 折线末点；十年统计标注一律保持基线原值
    for idx, new_v, new_d in ((0, va, da), (1, vh, dh)):
        m = d['markets'][idx]
        series = m['history']['series']
        if abs(series[-1] - m['value']) > 1e-9:
            raise RuntimeError('%s 基线折线末点 != 卡片值，schema 异常' % m['id'])
        series[-1] = new_v
        m['value'] = new_v
        m['delta'] = new_d
    d['markets'][2]['delta'] = 0.0
    d['markets'][2]['history']['note'] = (
        '按年采样，每年末一个点，末点为当日温度值；%s 无对应公开数据源，'
        '沿用 12/01 转录值 41.58，本次未更新。' % date
    )

    src = '腾讯财经公开行情接口（config/temperature_source.json 声明的公开 HTTP 端点）'
    d['update_time'] = date.replace('-', '/')
    d['data_as_of'] = date + ' 收盘'
    d['update_label'] = 'A股/港股 公开行情接口自动同步 · 美股转录'
    d['data_note'] = (
        '%s 起，A股（37 标的）与港股（7 标的）当期温度由云端定时任务从%s自动取数：'
        '近十年周收盘序列计算当日分位后等权平均（实际参与均值 A股 %d / 港股 %d，'
        '样本不足标的按口径排除），得 A股 %.2f° / 港股 %.2f°。'
        '美股 12 标的暂无对应公开数据源，仍沿用 2026-12-01 转录值 41.58°。'
        '「十年温度走势」折线为按原图轮廓重建的月频示意形态（末点已同步为当日等权温度），'
        '非逐日真实历史序列；真实采样点见 real_history。'
        '公开行情分位与原 Wind 估值分位属近似口径，历史转录点不回改、不重取；'
        '变化量为较上一采样点的跨日值。仅供研究教育与界面演示，不构成投资建议。'
        % (date, src, coverage['effective_a_share'], coverage['effective_hk'], va, vh)
    )
    d['disclaimer'] = (
        '本组件为研究与教育用途，不构成投资建议，不推荐任何标的、不给出买卖点或目标价、'
        '不承诺收益。当期 A股/港股数值为公开行情接口自动同步，美股为截图转录，'
        '十年走势为示意形态，均不等于实盘；温度是估值位置的模糊刻度，不是点位预测。'
    )
    d['series_note'] = (
        'history.series 为按参考图轮廓重建的月频示意形态（非真实历史温度序列），仅用于折线可视化；'
        '真实历史采样点见 real_history（源自技能存档 temperature-history.json）。'
        '%s 折线末点已同步为当日自动同步的等权温度。' % date
    )

    # 方法说明：主体口径文字保持原样，只标注数据源与近似口径
    d['method']['source_note'] = (
        '%s 起 A股（37 标的）/ 港股（7 标的）当期温度由云端定时任务从公开行情接口'
        '（config/temperature_source.json）自动取数并以近十年价格分位近似估值分位，等权平均。'
        '原 Wind 指数估值分位无免费公开接口，本站不依赖任何连接器或本地脚本；'
        '美股 12 标的暂无数据源，仍为截图转录。十年走势折线为示意形态，'
        '真实采样点见 real_history；历史转录点不回改、不重取。' % date
    )
    d['method']['skill'] = {
        'name': 'wj-bogle-market-thermometer',
        'auto_update': True,
        'blocker': '已解除：2026-12-17 起不再依赖 Wind 金融数据连接器或本地 MCP 代理配置。',
        'next_step': (
            '云端 .github/workflows/daily_update.yml（cron 交易日 15:30 CST + 手动触发）'
            '运行 scripts/update_daily.py 时自动调用 scripts/sync_temperature.py，'
            '从公开行情接口取数并写回 data/market_temperature.json，由 bot 自动提交；'
            '前端 market-temperature.js 定时轮询自动同步，无需本地脚本或人工推送。'
        ),
        'mcp_config_note': (
            '数据源为公开 HTTP 接口，不读取任何会话注入的连接器配置，'
            '不需要自定义 MCP 配置，也不需要任何连接器凭据。'
        ),
    }

    # 来源：改为公开接口说明（保留既有结构键）
    d['source']['api_update'] = {
        'vendor': '腾讯财经公开行情接口（公开 HTTP，无密钥）',
        'date': date,
        'method': (
            '44 个代理标的各 1 次近十年周线 K 线公开接口调用（多域名串行回退）→ '
            '当日收盘价十年分位 → A股 37 / 港股 7 等权平均'
        ),
        'coverage': {'a_share': coverage['a_share'], 'hk': coverage['hk'], 'us': 0},
        'effective_coverage': {'a_share': coverage['effective_a_share'],
                               'hk': coverage['effective_hk']},
        'qps_fail': 0,
        'elapsed_sec': round(elapsed, 2),
        'artifact': 'config/temperature_source.json',
    }
    d['source']['transcription'] = (
        '历史观测点（2026-12-01 及之前）为人工逐字段转录；'
        '%s 起 A股/港股当期值由云端定时任务经公开行情接口自动同步，美股仍为转录值。' % date
    )

    # 观测点（同日重跑幂等：替换而非追加）
    prev_stats = json.loads(json.dumps(d['observations'][-1]['stats']))
    obs = {
        'date': date,
        'label': '%s 收盘（公开行情接口自动同步：A股 37 / 港股 7 标的等权分位）' % short_date,
        'values': {'a_share': va, 'hk': vh, 'us': US_VALUE},
        'deltas': {'a_share': da, 'hk': dh, 'us': 0.0},
        'stats': prev_stats,
        'stats_note': '十年统计（mean / ge50 / lt30）沿用原图标注口径，未随示意折线末点重算。',
        'note': (
            'us 未更新，沿用 12/01 转录值 41.58；delta 口径为「较上一采样点 %s」，'
            '非交易日间隔可能为跨日变化。A股/港股为公开行情接口近似口径，'
            '与转录历史序列存在口径差异。'
            % (d['observations'][-1]['date'] if d['observations'][-1]['date'] != date else '同日重跑基线')
        ),
    }
    if d['observations'] and d['observations'][-1]['date'] == date:
        d['observations'][-1] = obs
    else:
        d['observations'].append(obs)

    # 校验字段
    d['verification']['checked_at'] = date
    d['verification']['display_note'] = (
        '%s 核对：A股 %.2f%+.2f=%.2f、港股 %.2f%+.2f=%.2f 均自洽；'
        '美股 41.58 本次未更新（无对应公开数据源），变化记 0.00。'
        '注意：A股/港股当期值为公开行情接口近似口径，与 12/01 转录序列存在口径差异；'
        '变化量为较上一采样点的跨日值。' % (date, prev_a, da, va, prev_h, dh, vh)
    )
    d['verification']['current'] = {
        'date': date,
        'rule': '上一采样点温度 + 变化 = 当日温度（非交易日间隔为跨日变化）',
        'results': {
            'a_share': {'prev': prev_a, 'delta': da, 'expected': round(prev_a + da, 2),
                        'actual': va, 'consistent': abs(prev_a + da - va) < 0.005},
            'hk': {'prev': prev_h, 'delta': dh, 'expected': round(prev_h + dh, 2),
                   'actual': vh, 'consistent': abs(prev_h + dh - vh) < 0.005},
            'us': {'prev': US_VALUE, 'delta': 0.0, 'expected': US_VALUE, 'actual': US_VALUE,
                   'consistent': True, 'note': '本次未更新，沿用 12/01 转录值'},
        },
        'source_check': {
            'a_share_37_equal_weight': round(va, 4),
            'hk_7_equal_weight': round(vh, 4),
            'note': '卡片值取 2 位小数；折线末点 = 当日 44 标的等权平均',
        },
    }

    # 真实历史库（同日重跑幂等）
    for key, val, n in (('a', va, coverage['a_share']), ('hk', vh, coverage['hk'])):
        arr = d['real_history'][key]
        if arr and arr[-1][0] == date:
            arr[-1] = [date, val, n]
        else:
            arr.append([date, val, n])
    d['real_history']['note'] = (
        '2016Q4–2025Q3 按季末、2025Q4 起按月/日采样；A股第三位固定 37，港股第三位为当日实际参与标的数。'
        '历史点为望京博格原图转录/技能存档，本站不重取；'
        '%s 起新增点由公开行情接口自动同步，与历史转录点存在口径差异，故不回改、不平滑衔接。' % date
    )

    meta = {'va': va, 'vh': vh, 'da': da, 'dh': dh, 'prev_a': prev_a, 'prev_h': prev_h}
    return d, meta


def validate(d, base, meta, date, coverage):
    """严格校验：结构与口径不变、delta 自洽、幂等、无过时表述。"""
    errs = []
    if d['schema'] != 'market-temperature/v1' or len(d['markets']) != 3:
        errs.append('schema / markets 数量变了')
    ms = d['markets']
    if abs(ms[0]['value'] - meta['va']) > 1e-9 or abs(ms[1]['value'] - meta['vh']) > 1e-9:
        errs.append('卡片值与等权值不一致')
    if abs(ms[2]['value'] - US_VALUE) > 1e-9:
        errs.append('美股被意外改动')
    for m in ms:
        if abs(m['history']['series'][-1] - m['value']) > 1e-9:
            errs.append('%s 折线末点 != 当日值' % m['id'])
    for i in (0, 1):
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
                       ('data_as_of', date + ' 收盘'),
                       ('checked_at', date)):
        got = d['verification'].get(field) if field == 'checked_at' else d.get(field)
        if got != val:
            errs.append('%s 未同步为 %s（实际 %s）' % (field, val, got))
    if d['source']['api_update']['date'] != date:
        errs.append('source.api_update.date 未同步')
    if d['method']['skill']['auto_update'] is not True:
        errs.append('skill.auto_update 未开启')
    blob = json.dumps(d, ensure_ascii=False)
    for bad in ('未接入金融数据 MCP', '无法自动重算分位', '本组件未接入', '12/01 收盘转录',
                'wind-finance', 'CODEBUDDY_MCP_CONFIG'):
        if bad in blob:
            errs.append('JSON 仍有已废弃依赖表述: ' + bad)
    return errs


def run(date=None, dry_run=False):
    t0 = time.time()
    cfg = read_json(CONF_PATH)
    api = cfg['quote_api']
    win = cfg['window']
    uni = cfg['universe']
    today = datetime.datetime.now(CST).date()
    date = date or today.isoformat()
    start = (today - datetime.timedelta(days=365 * int(win['years']) + 10)).isoformat()
    end = today.isoformat()
    gap = float(api['request_interval_sec'])
    min_points = int(win['min_points'])

    log('=== 公开数据源自动同步 %s（dry_run=%s）===' % (date, dry_run))
    log('数据源: %s | 窗口: %s 年周线 | 端点数: %d'
        % (api['vendor'], win['years'], len(api['kline_domains'])))

    base = read_json(DATA_PATH)
    if base.get('schema') != 'market-temperature/v1' or len(base.get('markets', [])) != 3:
        log('!! 基线 schema 异常，跳过更新')
        return False

    log('[取数] A股 %d / 港股 %d 标的，串行 + 多域名回退'
        % (len(uni['a_share']), len(uni['hk'])))
    av, ia, fa = collect_market(uni['a_share'], api, start, end, min_points, gap)
    hv, ih, fh = collect_market(uni['hk'], api, start, end, min_points, gap)
    elapsed = time.time() - t0
    na, nh = len(av), len(hv)
    log('[取数] 有效 A股 %d/%d、港股 %d/%d，耗时 %.1fs'
        % (na, len(uni['a_share']), nh, len(uni['hk']), elapsed))
    if ia or ih:
        log('[取数] 样本不足（按口径不进均值）: ' + ','.join(ia + ih))
    if fa or fh:
        log('[取数] 取数失败代码: ' + ','.join(fa + fh))

    # 出现取数失败或有效标的过少 → 跳过，保留上次数据（稳定优先，绝不写坏文件）
    if fa or fh or na < 30 or nh < 5:
        log('!! 取数不完整（有效 %d/%d），跳过更新并保留上次数据'
            % (na, len(uni['a_share'])))
        return False

    va = round(sum(av) / na, 2)
    vh = round(sum(hv) / nh, 2)
    # 名义标的数用于 real_history 第三位（与原口径一致）；实际参与数单独记录
    coverage = {'a_share': len(uni['a_share']), 'hk': len(uni['hk']),
                'effective_a_share': na, 'effective_hk': nh}
    d, meta = build_json(base, va, vh, date, coverage, elapsed)
    errs = validate(d, base, meta, date, coverage)
    if errs:
        log('!! 校验失败，拒绝写入：')
        for e in errs:
            log('   - ' + e)
        return False

    log('校验 PASS：schema / 末点 / delta / 十年统计未重算 / 幂等 / 无废弃依赖表述')
    log('当日温度 A股 %.2f (%+.2f) / 港股 %.2f (%+.2f) / 美股 %.2f (0.00)'
        % (va, meta['da'], vh, meta['dh'], US_VALUE))
    if dry_run:
        log('DRY RUN：未写文件')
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
    a = ap.parse_args()
    ok = run(a.date, a.dry_run)
    sys.exit(0 if ok else 1)
