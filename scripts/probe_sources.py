#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据源可用性探测：逐个域名试拉一小段前复权日线，输出可用性矩阵。

用途：腾讯接口在不同网络（本地 / GitHub Actions runner）下可能被 WAF 拦截，
本脚本用于快速定位"哪个域名能用"，不写入任何数据文件。

用法：python scripts/probe_sources.py [symbol]  默认 sh512890
"""
import json
import sys
import urllib.request

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}

TENCENT_DOMAINS = [
    'proxy.finance.qq.com/ifzqgtimg',
    'web.ifzq.gtimg.cn',
    'ifzq.gtimg.cn',
]
# 仅作对照：这些源口径与主源不同（不复权 / 主机不可达），不用于兜底
REFERENCE_SOURCES = [
    ('新浪(不复权,仅对照)', 'https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
                            'CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen=5'),
    ('东财push2his(已知不可达)', 'https://push2his.eastmoney.com/api/qt/stock/kline/get'
                                '?secid=1.{code}&fields1=f1&fields2=f51,f53&klt=101&fqt=1'
                                '&beg=20261101&end=20261205'),
]


def probe(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        raw = urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'ignore')
        return True, raw
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'


def main():
    symbol = sys.argv[1] if len(sys.argv) > 1 else 'sh512890'
    code = symbol[2:]
    print(f'探测标的: {symbol}\n')

    print('=== 腾讯 fqkline（前复权，可用于兜底）===')
    usable = []
    for dom in TENCENT_DOMAINS:
        url = (f'https://{dom}/appstock/app/fqkline/get'
               f'?param={symbol},day,2026-11-25,2026-12-05,640,qfq')
        ok, payload = probe(url)
        if not ok:
            print(f'  [X] {dom:<34} {payload[:70]}')
            continue
        try:
            j = json.loads(payload)
            d = (j.get('data') or {}).get(symbol) or {}
            k = d.get('qfqday') or d.get('day') or []
            if k:
                print(f'  [OK] {dom:<34} {len(k)} 条  {k[0][0]}~{k[-1][0]}  末收盘 {k[-1][2]}')
                usable.append(dom)
            else:
                print(f'  [--] {dom:<34} HTTP 200 但无 K 线（code={j.get("code")}）')
        except Exception as e:
            print(f'  [X] {dom:<34} 解析失败 {type(e).__name__}')

    print('\n=== 对照源（口径不同，不用于兜底）===')
    for name, tpl in REFERENCE_SOURCES:
        ok, payload = probe(tpl.format(sym=symbol, code=code))
        print(f'  [{"OK" if ok else "X"}] {name:<28} {("HTTP 200" if ok else payload[:60])}')

    print(f'\n可用兜底域名: {usable if usable else "无 —— 当日应跳过更新并保留上次数据"}')
    return 0 if usable else 1


if __name__ == '__main__':
    sys.exit(main())
