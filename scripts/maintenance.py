#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""志胜投资策略网站 · 自动化维护入口（纯标准库，Python 3.9+）

子任务
  health    健康检查：本地静态完整性 + 线上可用性 + 数据新鲜度 + 与线上一致性
  deps      依赖与安全更新检查：requirements 固定性 / 已装版本 / OSV 漏洞 / Python EOL / 前端 CDN 版本
  security  仓库安全自查：密钥泄露 / 混合内容 / .gitignore 覆盖 / 工作流权限
  cert      证书与域名到期：TLS 剩余天数 / RDAP 注册到期
  backup    数据备份：tar.gz + 清单 + 完整性校验 + 轮转
  cleanup   日志与临时文件清理：只删已知模式且未被 git 跟踪的文件
  config    维护配置自检：cron 与工作流一致性、必需文件齐备
  all       依次执行 config → health → deps → security → cert

典型用法
  python scripts/maintenance.py --task all                  # 全量巡检
  python scripts/maintenance.py --task health --offline      # 只做本地检查（不联网）
  python scripts/maintenance.py --task cleanup --dry-run     # 演练清理，不删除
  python scripts/maintenance.py --task backup                # 生成备份
  python scripts/maintenance.py --list-backups               # 列出备份
  python scripts/maintenance.py --restore latest             # 恢复并自动校验，校验失败自动回滚

退出码
  0 通过（允许 WARN）  1 --strict 下出现 WARN  2 出现 FAIL  3 运行异常
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, 'maintenance', 'config.json')
STATUS_PATH = os.path.join(ROOT, 'data', 'maintenance', 'status.json')
LOG_DIR = os.path.join(ROOT, 'logs')
TMP_DIR = os.path.join(ROOT, '.maintenance', 'tmp')

SEV = {'SKIP': -1, 'OK': 0, 'WARN': 1, 'FAIL': 2}
TASK_LABEL = {
    'config': '配置自检', 'health': '健康检查', 'deps': '依赖与安全更新',
    'security': '仓库安全', 'cert': '证书与域名', 'backup': '数据备份',
    'cleanup': '日志与临时文件清理',
}

# ---------------------------------------------------------------- 基础设施


class Log:
    """同时写控制台与日志文件；所有输出统一脱敏。"""

    PATTERNS = [
        (re.compile(r'github_pat_[A-Za-z0-9_]{10,}'), 'github_pat_***'),
        (re.compile(r'ghp_[A-Za-z0-9]{20,}'), 'ghp_***'),
        (re.compile(r'(?i)(authorization:\s*(bearer|token)\s+)\S+'), r'\1***'),
        (re.compile(r'\b[0-9a-f]{40}\b'), '<sha1>'),
    ]

    def __init__(self, path=None):
        self.path = path
        self.lines = []
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)

    @classmethod
    def redact(cls, s):
        s = str(s)
        for pat, rep in cls.PATTERNS:
            s = pat.sub(rep, s)
        return s

    def __call__(self, msg=''):
        line = self.redact(msg)
        print(line, flush=True)
        self.lines.append(line)
        if self.path:
            try:
                with open(self.path, 'a', encoding='utf-8') as f:
                    f.write(f'[{datetime.now().strftime("%H:%M:%S")}] {line}\n')
            except OSError:
                pass


class Reporter:
    def __init__(self):
        self.items = []

    def add(self, task, cid, status, msg, detail=None):
        self.items.append({'task': task, 'id': cid, 'status': status,
                           'msg': msg, 'detail': detail})

    def ok(self, task, cid, msg, detail=None):
        self.add(task, cid, 'OK', msg, detail)

    def warn(self, task, cid, msg, detail=None):
        self.add(task, cid, 'WARN', msg, detail)

    def fail(self, task, cid, msg, detail=None):
        self.add(task, cid, 'FAIL', msg, detail)

    def skip(self, task, cid, msg, detail=None):
        self.add(task, cid, 'SKIP', msg, detail)

    def task_items(self, task):
        return [x for x in self.items if x['task'] == task]

    def task_status(self, task):
        items = self.task_items(task)
        if not items:
            return 'SKIP'
        return max((x['status'] for x in items), key=lambda s: SEV[s])

    def overall(self):
        if not self.items:
            return 'SKIP'
        return max((x['status'] for x in self.items), key=lambda s: SEV[s])

    def counts(self):
        c = {'OK': 0, 'WARN': 0, 'FAIL': 0, 'SKIP': 0}
        for x in self.items:
            c[x['status']] = c.get(x['status'], 0) + 1
        return c


def load_config():
    with open(CONFIG_PATH, encoding='utf-8') as f:
        return json.load(f)


def read_json(path, default=None):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def sha256_file(path, limit=None):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
            if limit and f.tell() > limit:
                break
    return h.hexdigest()


def human(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if abs(n) < 1024:
            return f'{n:.0f}{unit}' if unit == 'B' else f'{n:.1f}{unit}'
        n /= 1024.0
    return f'{n:.1f}TB'


def _opener():
    """默认直连（本机代理曾导致 github 访问异常），MAINT_USE_PROXY=1 时尊重环境代理。"""
    handlers = []
    if os.environ.get('MAINT_USE_PROXY') != '1':
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def http_get(url, timeout=20, headers=None):
    req = urllib.request.Request(url, headers=headers or {'User-Agent': 'maint-bot/1.0',
                                                          'Cache-Control': 'no-cache'})
    t0 = time.time()
    with _opener().open(req, timeout=timeout) as r:
        body = r.read()
        return r.status, body, dict(r.headers), int((time.time() - t0) * 1000)


def http_post_json(url, payload, timeout=15):
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST',
                                 headers={'Content-Type': 'application/json',
                                          'User-Agent': 'maint-bot/1.0'})
    with _opener().open(req, timeout=timeout) as r:
        return r.status, r.read()


def git(args, timeout=30):
    try:
        p = subprocess.run(['git'] + args, cwd=ROOT, capture_output=True, text=True,
                           timeout=timeout, encoding='utf-8', errors='replace')
        return p.returncode, (p.stdout or '') + (p.stderr or '')
    except Exception as e:  # git 不存在时不让维护任务整体失败
        return 127, str(e)


def is_tracked(relpath):
    return git(['ls-files', '--error-unmatch', relpath])[0] == 0


def weekday_gap(d1, d2, holidays=()):
    """d1 → d2 之间的工作日数（不含 d1，含 d2，跳过配置的休市日）。"""
    if d2 <= d1:
        return 0
    hs = set(holidays)
    n, d = 0, d1
    while d < d2:
        d += timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in hs:
            n += 1
    return n


# ---------------------------------------------------------------- config 自检


def task_config(cfg, rep, log, args):
    log('\n=== 配置自检 ===')
    required = [
        'index.html', 'data/summary.json', 'data/returns_matrix.json',
        'data/market_temperature.json', 'data/value_growth_ratio.json',
        'maintenance/config.json', 'config/temperature_source.json',
        'scripts/maintenance.py', 'scripts/audit_data.py', 'scripts/sync_temperature.py',
        '.github/workflows/daily_update.yml',
    ]
    missing = [p for p in required if not os.path.exists(os.path.join(ROOT, p))]
    if missing:
        rep.fail('config', 'REQUIRED_FILES', f'缺少必需文件 {len(missing)} 个: {missing[:5]}')
    else:
        rep.ok('config', 'REQUIRED_FILES', f'必需文件齐备（{len(required)} 项）')

    # 维护工作流（本机制新增，允许尚未推送）
    for key in ('daily_health', 'weekly_backup', 'uptime_probe'):
        s = cfg['schedule'][key]
        wf = os.path.join(ROOT, s['workflow'])
        if not os.path.exists(wf):
            rep.warn('config', f'WORKFLOW_{key}', f"缺工作流文件 {s['workflow']}（该频率尚未生效）")
        else:
            txt = open(wf, encoding='utf-8').read()
            if s['cron_utc'] not in txt:
                rep.fail('config', f'CRON_DRIFT_{key}',
                         f"{s['workflow']} 中的 cron 与 config 不一致（期望 {s['cron_utc']}）")
            else:
                rep.ok('config', f'CRON_{key}', f"{s['workflow']} cron={s['cron_utc']} 与配置一致")

    # 日更工作流 cron 漂移检测
    du = cfg['schedule']['data_update']
    dwf = os.path.join(ROOT, du['workflow'])
    if os.path.exists(dwf):
        crons = re.findall(r"cron:\s*'([^']+)'", open(dwf, encoding='utf-8').read())
        if du['cron_utc'] in crons:
            rep.ok('config', 'CRON_DATA_UPDATE', f"日更 cron={du['cron_utc']} 记录一致")
        else:
            rep.warn('config', 'CRON_DATA_UPDATE',
                     f"日更工作流 cron={crons}，与配置记录 {du['cron_utc']} 不一致（配置需同步更新）")

    # 任务名合法性
    valid = {'config', 'health', 'deps', 'security', 'cert', 'backup', 'cleanup', 'all'}
    for key, s in cfg['schedule'].items():
        if key.startswith('_'):
            continue
        bad = [t for t in s.get('tasks', []) if t not in valid and t != 'update_daily']
        if bad:
            rep.fail('config', f'TASK_NAME_{key}', f'{key} 配置了未知任务 {bad}')

    # 阈值合理性
    th = cfg['thresholds']
    if th['stale_warn_weekdays'] >= th['stale_fail_weekdays']:
        rep.fail('config', 'THRESHOLD', 'stale_warn_weekdays 必须小于 stale_fail_weekdays')
    else:
        rep.ok('config', 'THRESHOLD',
               f"陈旧阈值 警告≥{th['stale_warn_weekdays']} 失败≥{th['stale_fail_weekdays']} 个工作日")

    # 通知通道
    env = cfg['notify']['webhook_env']
    if os.environ.get(env):
        rep.ok('config', 'NOTIFY_CHANNEL', f'通知通道已配置（环境变量 {env}）')
    else:
        rep.warn('config', 'NOTIFY_CHANNEL',
                 f'未配置 {env}，告警将只写日志与工作流注解（建议在仓库 Secrets 中设置）')


# ---------------------------------------------------------------- health


LOCAL_ASSETS = ['market-temperature.css', 'market-temperature.js',
                'ratio-signal.css', 'ratio-signal.js']


def task_health(cfg, rep, log, args):
    log('\n=== 健康检查 ===')
    th = cfg['thresholds']
    offline = getattr(args, 'offline', False)

    # 1) 策略与数据文件
    sdir = os.path.join(ROOT, 'data', 'strategies')
    files = sorted(f for f in os.listdir(sdir) if f.endswith('.json'))
    strategies = {}
    for f in files:
        p = os.path.join(sdir, f)
        d = read_json(p)
        if d is None:
            rep.fail('health', f'JSON_PARSE_{f}', f'{f} 无法解析')
        else:
            strategies[f[:-5]] = d
    if strategies:
        rep.ok('health', 'STRATEGY_FILES', f'策略文件 {len(strategies)} 个全部可解析')

    # 2) 所有 JSON 可解析
    bad, total = [], 0
    for dirpath, dirnames, fnames in os.walk(os.path.join(ROOT, 'data')):
        dirnames[:] = [d for d in dirnames if d not in ('maintenance',)]
        for fn in fnames:
            if not fn.endswith('.json'):
                continue
            total += 1
            if read_json(os.path.join(dirpath, fn)) is None:
                bad.append(os.path.relpath(os.path.join(dirpath, fn), ROOT))
    if bad:
        rep.fail('health', 'JSON_ALL', f'{len(bad)} 个 JSON 解析失败: {bad[:3]}')
    else:
        rep.ok('health', 'JSON_ALL', f'data/ 下 {total} 个 JSON 全部可解析')

    # 3) 页面引用的本地资源
    html_path = os.path.join(ROOT, 'index.html')
    html = open(html_path, encoding='utf-8').read() if os.path.exists(html_path) else ''
    refs = re.findall(r'(?:src|href)="([^"]+)"', html)
    local_refs = [r for r in refs if not re.match(r'^(https?:)?//|^#|^data:|^mailto:', r)]
    missing = [r for r in local_refs if not os.path.exists(os.path.join(ROOT, r.split('?')[0]))]
    if missing:
        rep.fail('health', 'ASSET_MISSING', f'页面引用但文件不存在: {missing[:5]}')
    else:
        rep.ok('health', 'ASSET_MISSING', f'页面本地引用 {len(local_refs)} 项全部存在')
    for a in LOCAL_ASSETS:
        p = os.path.join(ROOT, a)
        if os.path.exists(p) and os.path.getsize(p) < th['min_asset_bytes']:
            rep.warn('health', f'ASSET_SMALL_{a}', f'{a} 仅 {os.path.getsize(p)} 字节，疑似被截断')
    if 'id="marketTemperature"' in html and 'id="rsHero"' in html:
        rep.ok('health', 'COMPONENT_MARKERS', '首页温度计与比值信号组件挂载点存在')
    else:
        rep.fail('health', 'COMPONENT_MARKERS', '首页缺少温度计/比值组件挂载点')
    for js in ('market-temperature.js', 'ratio-signal.js'):
        if js not in html:
            rep.fail('health', f'COMPONENT_SCRIPT_{js}', f'首页未引用 {js}')
    # 组件数据文件与脚本同时存在才算完整，避免"有壳无数据"
    for dpair in (('data/market_temperature.json', 'market-temperature.js'),
                  ('data/value_growth_ratio.json', 'ratio-signal.js')):
        if os.path.exists(os.path.join(ROOT, dpair[0])) and dpair[1] not in html:
            rep.warn('health', f'COMPONENT_ORPHAN_{dpair[0]}', f'{dpair[0]} 存在但页面未加载 {dpair[1]}')

    # 4) JS 语法
    node = shutil.which('node')
    if node:
        broken = []
        for a in [x for x in LOCAL_ASSETS if x.endswith('.js')]:
            p = os.path.join(ROOT, a)
            if os.path.exists(p):
                rc, out = 0, ''
                try:
                    pr = subprocess.run([node, '--check', p], capture_output=True, text=True, timeout=30)
                    rc, out = pr.returncode, pr.stderr
                except Exception as e:
                    rc, out = 1, str(e)
                if rc != 0:
                    broken.append(f'{a}: {out.strip().splitlines()[0] if out.strip() else rc}')
        if broken:
            rep.fail('health', 'JS_SYNTAX', f'JS 语法错误: {broken}')
        else:
            rep.ok('health', 'JS_SYNTAX', '前端脚本 node --check 通过')
    else:
        rep.skip('health', 'JS_SYNTAX', '未安装 node，跳过 JS 语法检查')

    # 5) 数据一致性审计（复用既有硬闸门）
    audit = os.path.join(ROOT, 'scripts', 'audit_data.py')
    if os.path.exists(audit):
        t0 = time.time()
        pr = subprocess.run([sys.executable, audit, '--strict'], cwd=ROOT,
                            capture_output=True, text=True, encoding='utf-8', errors='replace')
        tail = [l for l in (pr.stdout or '').splitlines() if l.startswith('通过项')]
        if pr.returncode == 0:
            rep.ok('health', 'AUDIT', f"一致性审计通过 {tail[0] if tail else ''} "
                                      f"({time.time()-t0:.1f}s)")
        else:
            fails = [l for l in (pr.stdout or '').splitlines() if l.strip().startswith('X ')]
            rep.fail('health', 'AUDIT', f'一致性审计失败 {len(fails)} 项: {fails[:3]}')

    # 6) 体积守卫
    data_dir = os.path.join(ROOT, 'data')
    data_mb = sum(os.path.getsize(os.path.join(dp, f))
                  for dp, _, fs in os.walk(data_dir) for f in fs) / 1048576
    if data_mb > th['max_data_dir_mb']:
        rep.warn('health', 'DATA_SIZE', f'data/ 体积 {data_mb:.1f}MB 超过阈值 {th["max_data_dir_mb"]}MB')
    else:
        rep.ok('health', 'DATA_SIZE', f'data/ 体积 {data_mb:.1f}MB（阈值 {th["max_data_dir_mb"]}MB）')
    big = []
    for dp, dns, fs in os.walk(ROOT):
        dns[:] = [d for d in dns if d not in ('.git', 'backups', 'logs', 'node_modules', '.maintenance')]
        for f in fs:
            p = os.path.join(dp, f)
            try:
                if os.path.getsize(p) / 1048576 > th['max_single_file_mb']:
                    big.append(os.path.relpath(p, ROOT))
            except OSError:
                pass
    if big:
        rep.warn('health', 'BIG_FILE', f'单文件超 {th["max_single_file_mb"]}MB: {big[:3]}')
    else:
        rep.ok('health', 'BIG_FILE', f'无单文件超过 {th["max_single_file_mb"]}MB')

    # 7) 数据新鲜度（本地快照）
    summary = read_json(os.path.join(ROOT, 'data', 'summary.json'), {}) or {}
    dr = summary.get('data_range') or {}
    if dr.get('end'):
        end = date.fromisoformat(dr['end'])
        gap = weekday_gap(end, date.today(), cfg.get('market_holidays', []))
        if gap >= th['stale_fail_weekdays']:
            rep.fail('health', 'FRESHNESS',
                     f'数据末日 {dr["end"]}，已过 {gap} 个交易日未更新（阈值 {th["stale_fail_weekdays"]}）')
        elif gap >= th['stale_warn_weekdays']:
            rep.warn('health', 'FRESHNESS',
                     f'数据末日 {dr["end"]}，已过 {gap} 个交易日（警告阈值 {th["stale_warn_weekdays"]}）')
        else:
            rep.ok('health', 'FRESHNESS', f'数据末日 {dr["end"]}，滞后 {gap} 个交易日，正常')
    else:
        rep.fail('health', 'FRESHNESS', 'summary.json 缺 data_range.end')

    # 7b) 市场温度计新鲜度（独立于 summary.json 的转录取数链路）
    # 背景：当期温度为望京博格参考图 PE(TTM) 十年分位等权转录，需按每日参考图/技能维护；
    # 公开行情接口仅作价格分位探针（scripts/sync_temperature.py 探针模式），不参与发布。
    # 只看 summary.json 的 FRESHNESS 会漏检该组件停更，故单独校验 data_as_of。
    mt = read_json(os.path.join(ROOT, 'data', 'market_temperature.json'), {}) or {}
    mt_raw = str(mt.get('data_as_of') or mt.get('update_time') or '')
    mt_m = re.search(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', mt_raw)
    if mt_m:
        mt_end = date(int(mt_m.group(1)), int(mt_m.group(2)), int(mt_m.group(3)))
        mt_gap = weekday_gap(mt_end, date.today(), cfg.get('market_holidays', []))
        if mt_gap >= th['stale_fail_weekdays']:
            rep.fail('health', 'TEMP_FRESHNESS',
                     f'温度计数据日 {mt_end.isoformat()}，已过 {mt_gap} 个交易日未更新'
                     f'（阈值 {th["stale_fail_weekdays"]}；需把当日参考图/技能转录值写入 '
                     f'config/temperature_source.json 的 caliber.reference_snapshot，云端日更自动发布）')
        elif mt_gap >= th['stale_warn_weekdays']:
            rep.warn('health', 'TEMP_FRESHNESS',
                     f'温度计数据日 {mt_end.isoformat()}，已过 {mt_gap} 个交易日'
                     f'（警告阈值 {th["stale_warn_weekdays"]}；需更新 caliber.reference_snapshot 转录值）')
        else:
            rep.ok('health', 'TEMP_FRESHNESS',
                   f'温度计数据日 {mt_end.isoformat()}，滞后 {mt_gap} 个交易日，正常')
    else:
        rep.warn('health', 'TEMP_FRESHNESS',
                 f'温度计缺可解析的数据日期（data_as_of={mt_raw!r}），新鲜度不可判定')

    # 8) 上次更新是否有失败环节
    wc = summary.get('update_warnings_count', 0)
    if wc:
        ws = summary.get('update_warnings') or []
        rep.warn('health', 'UPDATE_WARNINGS',
                 f'上次日更 {wc} 个环节未成功: {[w.get("stage") for w in ws][:4]}')
    else:
        rep.ok('health', 'UPDATE_WARNINGS', '上次日更无告警')

    # 8.5 单策略陈旧度（日更某个策略静默停更时，页面照常显示旧值）
    if dr.get('end'):
        ref = date.fromisoformat(dr['end'])
        static_keys = set((cfg.get('static_strategies') or {}).keys())
        stale_w, stale_f = th['strategy_stale_warn_weekdays'], th['strategy_stale_fail_weekdays']
        worst, probs, statics = 'OK', [], []
        for k, d in strategies.items():
            nav = d.get('nav') or []
            if not nav:
                continue
            end = date.fromisoformat(nav[-1]['date'])
            gap = weekday_gap(end, ref, cfg.get('market_holidays', []))
            if k in static_keys:
                statics.append(f'{k}(静态快照 {nav[-1]["date"]})')
                continue
            if gap >= stale_f:
                worst = 'FAIL'
                probs.append(f'{k} 停更 {gap} 个交易日（末日 {nav[-1]["date"]}）')
            elif gap >= stale_w:
                worst = 'WARN' if worst == 'OK' else worst
                probs.append(f'{k} 落后 {gap} 个交易日（末日 {nav[-1]["date"]}）')
        if worst == 'FAIL':
            rep.fail('health', 'STRATEGY_STALE', '; '.join(probs))
        elif worst == 'WARN':
            rep.warn('health', 'STRATEGY_STALE', '; '.join(probs))
        else:
            rep.ok('health', 'STRATEGY_STALE',
                   '各策略净值均更新至最新交易日' +
                   (f'（静态快照除外: {", ".join(statics)}）' if statics else ''))

    # 9) 线上可用性
    if offline:
        rep.skip('health', 'LIVE', 'offline 模式，跳过线上检查')
        return
    base = cfg['site']['url'].rstrip('/') + '/'
    ts = str(int(time.time()))
    live_summary = None
    checks = [
        ('index.html', None), ('data/summary.json', 'json'),
        ('data/returns_matrix.json', 'json'),
        ('data/market_temperature.json', 'json'),
        ('data/value_growth_ratio.json', 'json'),
        ('market-temperature.css', None), ('market-temperature.js', None),
        ('ratio-signal.css', None), ('ratio-signal.js', None),
    ]
    checks += [(f'data/strategies/{k}.json', 'json') for k in strategies]
    checks += [('data/benchmarks/csi_dividend.json', 'json'),
               ('data/benchmarks/sp500.json', 'json')]

    bad, slow = [], []
    for path, kind in checks:
        url = f'{base}{path}?v={ts}'
        try:
            status, body, _h, ms = http_get(url)
        except urllib.error.HTTPError as e:
            bad.append(f'{path}(HTTP {e.code})')
            continue
        except Exception as e:
            bad.append(f'{path}({type(e).__name__})')
            continue
        if status != 200:
            bad.append(f'{path}(HTTP {status})')
            continue
        if ms > th['slow_response_warn_ms']:
            slow.append(f'{path}={ms}ms')
        if kind == 'json':
            try:
                d = json.loads(body.decode('utf-8'))
            except Exception:
                bad.append(f'{path}(JSON 解析失败)')
                continue
            if path.endswith('summary.json'):
                live_summary = d
            if path.endswith('value_growth_ratio.json'):
                series = d.get('series') or []
                if not series:
                    bad.append('value_growth_ratio.json(series 为空)')
        else:
            txt = body.decode('utf-8', 'replace')
            need = 500 if path.endswith(('.css', '.js')) else 2000
            if len(txt) < need:
                bad.append(f'{path}(内容过短 {len(txt)}B)')

    if bad:
        rep.fail('health', 'LIVE_RESOURCES', f'{len(bad)} 个线上资源异常: {bad[:5]}')
    else:
        rep.ok('health', 'LIVE_RESOURCES', f'{len(checks)} 个线上资源全部 200 且内容完整')
    if slow:
        rep.warn('health', 'LIVE_SLOW', f'{len(slow)} 个资源响应偏慢: {slow[:3]}')

    # 10) 线上与本地一致性（构建是否落后）
    if live_summary:
        lc = live_summary.get('strategy_count')
        local_n = len(strategies)
        if isinstance(lc, int) and lc != local_n:
            rep.warn('health', 'LIVE_COUNT',
                     f'线上 strategy_count={lc}，本地策略文件 {local_n} 个（Pages 可能未完成构建）')
        else:
            rep.ok('health', 'LIVE_COUNT', f'线上策略数与本地一致（{local_n}）')
        lend = (live_summary.get('data_range') or {}).get('end')
        if lend and dr.get('end') and lend != dr.get('end'):
            rep.warn('health', 'LIVE_RANGE',
                     f'线上数据末日 {lend} != 本地 {dr["end"]}（部署延迟或构建失败）')
        else:
            rep.ok('health', 'LIVE_RANGE', f'线上/本地数据末日一致（{dr.get("end")}）')

    # 11) Pages 构建状态（有 token 时）
    tok = read_token()
    if tok:
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{cfg['site']['repo']}/pages/builds/latest",
                headers={'Authorization': 'Bearer ' + tok,
                         'Accept': 'application/vnd.github+json',
                         'User-Agent': 'maint-bot'})
            with _opener().open(req, timeout=20) as r:
                b = json.loads(r.read().decode())
            st = b.get('status')
            if st == 'built':
                rep.ok('health', 'PAGES_BUILD', f"Pages 最近构建 built @ {str(b.get('commit'))[:7]}")
            else:
                rep.warn('health', 'PAGES_BUILD', f'Pages 最近构建状态 {st}（{b.get("error",{}).get("message","")}）')
        except Exception as e:
            rep.skip('health', 'PAGES_BUILD', f'Pages 构建状态不可用: {type(e).__name__}')
    else:
        rep.skip('health', 'PAGES_BUILD', '无 GitHub token，跳过 Pages 构建状态查询')


# ---------------------------------------------------------------- deps


PY_EOL = {'3.8': '2024-10-07', '3.9': '2025-10-31', '3.10': '2026-10-31',
          '3.11': '2027-10-31', '3.12': '2028-10-31', '3.13': '2029-10-31',
          '3.14': '2030-10-31'}


def installed_version(name):
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return None


def task_deps(cfg, rep, log, args):
    log('\n=== 依赖与安全更新检查 ===')
    conf = cfg['deps']
    reqp = os.path.join(ROOT, conf['requirements'])
    if not os.path.exists(reqp):
        rep.warn('deps', 'REQUIREMENTS', f'缺 {conf["requirements"]}，依赖无固定基线')
        reqs = []
    else:
        lines = [l.strip() for l in open(reqp, encoding='utf-8')
                 if l.strip() and not l.strip().startswith('#')]
        reqs = lines
        unpinned = [l for l in lines if '==' not in l and '~=' not in l]
        if unpinned:
            rep.warn('deps', 'PINNED', f'{len(unpinned)} 个依赖未精确固定: {unpinned[:4]}')
        else:
            rep.ok('deps', 'PINNED', f'{len(lines)} 个依赖全部 == 固定版本')

    # 已安装版本可解析
    missing = []
    for l in reqs:
        name = re.split(r'[=<>!~]', l, 1)[0].strip()
        if not name:
            continue
        if installed_version(name) is None:
            missing.append(name)
    if not reqs:
        rep.skip('deps', 'INSTALLED', '无依赖基线可比对（先补 requirements.txt）')
    elif missing:
        rep.warn('deps', 'INSTALLED', f'当前环境缺少依赖 {missing}（CI 会安装，本地仅影响回测脚本）')
    else:
        rep.ok('deps', 'INSTALLED', f'{len(reqs)} 个依赖在当前环境均可导入')

    # Python 版本 EOL
    pv = f'{sys.version_info.major}.{sys.version_info.minor}'
    eol = PY_EOL.get(pv)
    if eol:
        left = (date.fromisoformat(eol) - date.today()).days
        if left < 0:
            rep.fail('deps', 'PY_EOL', f'当前 Python {pv} 已于 {eol} 停止维护')
        elif left < conf['python_eol_warn_days']:
            rep.warn('deps', 'PY_EOL', f'Python {pv} 将于 {eol} 停止维护（剩余 {left} 天）')
        else:
            rep.ok('deps', 'PY_EOL', f'Python {pv} 距 EOL {eol} 还有 {left} 天')
    else:
        rep.skip('deps', 'PY_EOL', f'Python {pv} 不在 EOL 表中')

    # OSV 漏洞库
    if conf.get('osv_lookup') and not getattr(args, 'offline', False):
        queries, names = [], []
        for l in reqs:
            name = re.split(r'[=<>!~]', l, 1)[0].strip()
            v = installed_version(name) if name else None
            if v:
                queries.append({'package': {'name': name, 'ecosystem': 'PyPI'}, 'version': v})
                names.append(f'{name}=={v}')
        if queries:
            try:
                st, body = http_post_json('https://api.osv.dev/v1/querybatch', {'queries': queries})
                res = json.loads(body.decode()).get('results', [])
                vulns = []
                for i, r in enumerate(res):
                    for v in (r.get('vulns') or []):
                        vulns.append(f'{names[i]}:{v.get("id")}')
                if vulns:
                    rep.fail('deps', 'OSV', f'发现 {len(vulns)} 条已知漏洞: {vulns[:5]}')
                else:
                    rep.ok('deps', 'OSV', f'{len(queries)} 个依赖在 OSV 漏洞库中无已知问题')
            except Exception as e:
                rep.skip('deps', 'OSV', f'OSV 查询失败: {type(e).__name__}: {e}')
        else:
            rep.skip('deps', 'OSV', '无可查询的已安装依赖版本')
    else:
        rep.skip('deps', 'OSV', 'offline 或已关闭 osv_lookup')

    # 前端 CDN 版本
    html = open(os.path.join(ROOT, 'index.html'), encoding='utf-8').read()
    used = dict(re.findall(r'cdn\.jsdelivr\.net/npm/([\w.\-]+)@([\d.]+)/', html))
    if not used:
        rep.ok('deps', 'FRONTEND', '首页无第三方 CDN 依赖')
    for pkg, ver in used.items():
        if getattr(args, 'offline', False):
            rep.skip('deps', f'CDN_{pkg}', f'offline：跳过 {pkg}@{ver} 版本比对')
            continue
        try:
            st, body, _h, _ms = http_get(f'https://registry.npmjs.org/{pkg}/latest', timeout=15)
            latest = json.loads(body.decode()).get('version', '')
            if latest and latest != ver:
                older = tuple(int(x) for x in latest.split('.')) > tuple(int(x) for x in ver.split('.'))
                msg = f'{pkg} 首页引用 {ver}，npm 最新 {latest}'
                (rep.warn if older else rep.ok)('deps', f'CDN_{pkg}', msg)
            else:
                rep.ok('deps', f'CDN_{pkg}', f'{pkg}@{ver} 已是最新')
        except Exception as e:
            rep.skip('deps', f'CDN_{pkg}', f'npm registry 查询失败: {type(e).__name__}')
        if pkg == 'echarts' and 'integrity=' not in html:
            rep.warn('deps', 'CDN_SRI', 'ECharts 外链未加 integrity（SRI），CDN 被篡改时无法拦截')


# ---------------------------------------------------------------- security


def task_security(cfg, rep, log, args):
    log('\n=== 仓库安全自查 ===')
    conf = cfg['security']
    pats = {k: re.compile(v) for k, v in conf['patterns'].items()}
    hits, scanned = [], 0
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if d not in conf['skip_dirs']]
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in conf['scan_ext']:
                continue
            p = os.path.join(dp, fn)
            try:
                if os.path.getsize(p) > conf['max_scan_bytes']:
                    continue
                txt = open(p, encoding='utf-8', errors='ignore').read()
            except OSError:
                continue
            scanned += 1
            for name, pat in pats.items():
                for m in pat.finditer(txt):
                    # 配置文件里写的是正则定义本身，不算泄露
                    if os.path.relpath(p, ROOT).replace('\\', '/') == 'maintenance/config.json':
                        continue
                    if '***' in m.group(0) or '<sha' in m.group(0):
                        continue
                    hits.append(f'{os.path.relpath(p, ROOT)}:{name}')
                    break
    if hits:
        rep.fail('security', 'SECRET_SCAN', f'疑似凭据泄露 {len(hits)} 处: {sorted(set(hits))[:5]}')
    else:
        rep.ok('security', 'SECRET_SCAN', f'扫描 {scanned} 个文本文件，未发现硬编码凭据')

    # 混合内容
    html = open(os.path.join(ROOT, 'index.html'), encoding='utf-8').read()
    mixed = re.findall(r'(?:src|href)="(http://[^"]+)"', html)
    if mixed:
        rep.fail('security', 'MIXED_CONTENT', f'HTTPS 页面引用了 http 资源: {mixed[:3]}')
    else:
        rep.ok('security', 'MIXED_CONTENT', '页面无 http:// 混合内容')

    # .gitignore 覆盖
    gi = open(os.path.join(ROOT, '.gitignore'), encoding='utf-8').read() if \
        os.path.exists(os.path.join(ROOT, '.gitignore')) else ''
    need = {'backups/': '备份目录', 'logs/': '运行日志', '.maintenance/': '维护临时目录'}
    miss = [f'{v}({k})' for k, v in need.items() if k.rstrip('/') not in gi]
    if miss:
        rep.warn('security', 'GITIGNORE', f'.gitignore 未覆盖: {miss}')
    else:
        rep.ok('security', 'GITIGNORE', '.gitignore 已覆盖备份/日志/临时目录')

    # 仓库里不应出现的东西
    for bad in ('.env', '.venv', 'node_modules', 'id_rsa'):
        if os.path.exists(os.path.join(ROOT, bad)):
            rep.warn('security', f'STRAY_{bad}', f'仓库根目录存在 {bad}，确认不应提交')

    # 工作流最小权限
    wfs = glob.glob(os.path.join(ROOT, '.github', 'workflows', '*.yml'))
    problems = []
    for w in wfs:
        txt = open(w, encoding='utf-8').read()
        name = os.path.basename(w)
        if 'permissions:' not in txt:
            problems.append(f'{name} 未声明 permissions')
        for m in re.finditer(r'uses:\s*([\w.\-]+/[\w.\-]+)@(\S+)', txt):
            if re.match(r'^v\d', m.group(2)) is None and len(m.group(2)) < 20:
                problems.append(f'{name} 使用可变引用 {m.group(1)}@{m.group(2)}')
    if problems:
        rep.warn('security', 'WORKFLOW_PERM', f'{len(problems)} 项: {problems[:4]}')
    else:
        rep.ok('security', 'WORKFLOW_PERM', f'{len(wfs)} 个工作流均声明最小权限、action 版本可追踪')

    # 维护脚本自身的凭据读取方式
    tok = read_token()
    if tok and os.environ.get('GITHUB_TOKEN'):
        rep.ok('security', 'TOKEN_SOURCE', 'CI 使用 GITHUB_TOKEN，本地使用凭据文件')
    elif tok:
        rep.ok('security', 'TOKEN_SOURCE', '本地凭据文件存在（仅本机，不入库）')
    else:
        rep.skip('security', 'TOKEN_SOURCE', '无本地凭据文件（CI 用 GITHUB_TOKEN 即可）')


# ---------------------------------------------------------------- cert


def read_token():
    """优先级：环境变量 GITHUB_TOKEN > 本地凭据文件。"""
    for env in ('GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_PAT'):
        v = os.environ.get(env)
        if v and v.strip():
            return v.strip()
    p = os.path.expanduser('~/.workbuddy/credentials/github_pat_strategy-website.txt')
    if os.path.exists(p):
        try:
            v = open(p, encoding='utf-8').read().strip()
            if v:
                return v
        except OSError:
            pass
    return ''


def tls_expiry(host, port=443, timeout=15):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as ss:
            cert = ss.getpeercert()
            issuer = dict(x[0] for x in cert.get('issuer', []) if x)
            not_after = ssl.cert_time_to_seconds(cert['notAfter'])
            return datetime.fromtimestamp(not_after, tz=timezone.utc), issuer


def rdap_expiry(host, timeout=15):
    st, body, _h, _ms = http_get(f'https://rdap.org/domain/{host}', timeout=timeout)
    d = json.loads(body.decode())
    for ev in d.get('events', []):
        if ev.get('eventAction') in ('expiration', 'registrar expiration'):
            return ev.get('eventDate', '')[:10]
    return ''


def task_cert(cfg, rep, log, args):
    log('\n=== 证书与域名到期检查 ===')
    if getattr(args, 'offline', False):
        rep.skip('cert', 'TLS', 'offline 模式，跳过证书检查')
        return
    for h in cfg['cert']['hosts']:
        try:
            exp, issuer = tls_expiry(h['host'], h.get('port', 443))
            days = (exp.date() - date.today()).days
            org = issuer.get('organizationName') or issuer.get('commonName') or '?'
            msg = f"{h['host']} TLS 到期 {exp.date()}（剩余 {days} 天，签发方 {org}）"
            if days <= h['fail_days']:
                rep.fail('cert', f"TLS_{h['host']}", msg)
            elif days <= h['warn_days']:
                rep.warn('cert', f"TLS_{h['host']}", msg)
            else:
                rep.ok('cert', f"TLS_{h['host']}", msg)
        except Exception as e:
            rep.fail('cert', f"TLS_{h['host']}", f"TLS 连接失败: {type(e).__name__}: {e}")

    for d in cfg['cert']['domains']:
        if not d.get('rdap'):
            rep.skip('cert', f"DOMAIN_{d['host']}", d.get('note', '未启用 RDAP 查询'))
            continue
        try:
            exp = rdap_expiry(d['host'])
            if not exp:
                rep.skip('cert', f"DOMAIN_{d['host']}", 'RDAP 未返回到期日')
                continue
            days = (date.fromisoformat(exp) - date.today()).days
            msg = f"{d['host']} 注册到期 {exp}（剩余 {days} 天）"
            if days <= 30:
                rep.fail('cert', f"DOMAIN_{d['host']}", msg)
            elif days <= 60:
                rep.warn('cert', f"DOMAIN_{d['host']}", msg)
            else:
                rep.ok('cert', f"DOMAIN_{d['host']}", msg)
        except Exception as e:
            rep.skip('cert', f"DOMAIN_{d['host']}", f'RDAP 查询失败: {type(e).__name__}')


# ---------------------------------------------------------------- backup


def backup_dir(cfg):
    return os.path.join(ROOT, cfg['backup']['dir'])


def list_backups(cfg):
    d = backup_dir(cfg)
    if not os.path.isdir(d):
        return []
    out = []
    for f in sorted(os.listdir(d)):
        if f.endswith('.tar.gz'):
            p = os.path.join(d, f)
            st = os.stat(p)
            out.append({'name': f, 'path': p, 'bytes': st.st_size,
                        'mtime': datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S')})
    return sorted(out, key=lambda x: x['mtime'])


def task_backup(cfg, rep, log, args):
    log('\n=== 数据备份 ===')
    conf = cfg['backup']
    d = backup_dir(cfg)
    os.makedirs(d, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    name = f"data-{stamp}.tar.gz"
    out = os.path.join(d, name)

    sources = []
    for item in conf['include']:
        p = os.path.join(ROOT, item)
        if os.path.isdir(p):
            for dp, dns, fns in os.walk(p):
                dns[:] = [x for x in dns if x not in ('__pycache__',)]
                for fn in fns:
                    sources.append(os.path.join(dp, fn))
        elif os.path.exists(p):
            sources.append(p)
    if not sources:
        rep.fail('backup', 'SOURCE_EMPTY', '备份源为空，未生成备份')
        return

    manifest = {'created_at': datetime.now().isoformat(timespec='seconds'),
                'root': os.path.basename(ROOT), 'files': []}
    for p in sources:
        rel = os.path.relpath(p, ROOT).replace('\\', '/')
        manifest['files'].append({'path': rel, 'bytes': os.path.getsize(p),
                                  'sha256': sha256_file(p)})
    if getattr(args, 'dry_run', False):
        total = sum(x['bytes'] for x in manifest['files'])
        log(f'  [dry-run] 将打包 {len(sources)} 个文件，共 {human(total)} → {name}')
        rep.ok('backup', 'DRY_RUN', f'[dry-run] 预计打包 {len(sources)} 个文件 {human(total)}')
        return

    with tarfile.open(out, 'w:gz') as tar:
        for p in sources:
            tar.add(p, arcname=os.path.relpath(p, ROOT).replace('\\', '/'))
        mb = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8')
        info = tarfile.TarInfo('MANIFEST.json')
        info.size = len(mb)
        info.mtime = int(time.time())
        import io
        tar.addfile(info, io.BytesIO(mb))

    # 完整性校验：重新打开、逐个 JSON 解析
    errors = []
    if conf.get('verify_json'):
        try:
            with tarfile.open(out, 'r:gz') as tar:
                names = tar.getnames()
                if 'MANIFEST.json' not in names:
                    errors.append('缺 MANIFEST.json')
                for m in tar.getmembers():
                    if not m.isfile() or not m.name.endswith('.json') or m.name == 'MANIFEST.json':
                        continue
                    try:
                        json.loads(tar.extractfile(m).read().decode('utf-8'))
                    except Exception as e:
                        errors.append(f'{m.name}: {type(e).__name__}')
        except Exception as e:
            errors.append(f'压缩包无法打开: {e}')

    size = os.path.getsize(out)
    digest = sha256_file(out)
    if errors:
        os.remove(out)
        rep.fail('backup', 'VERIFY', f'备份校验失败，已删除损坏包: {errors[:3]}')
        return
    total_src = sum(x['bytes'] for x in manifest['files'])
    rep.ok('backup', 'CREATED',
           f'备份完成 {name}（{len(sources)} 文件 / 源 {human(total_src)} / 包 {human(size)} / '
           f'sha256 {digest[:12]}），JSON 完整性校验通过')

    # 轮转
    keep = conf['keep']
    olds = [b for b in list_backups(cfg) if b['name'].startswith(('data-', 'pre-restore-'))]
    removed = []
    if len(olds) > keep:
        for b in olds[:len(olds) - keep]:
            if getattr(args, 'dry_run', False):
                removed.append(b['name'] + '(dry-run)')
            else:
                os.remove(b['path'])
                removed.append(b['name'])
    if removed:
        rep.ok('backup', 'ROTATE', f'按保留策略 {keep} 份删除旧备份 {len(removed)} 个: {removed[:3]}')
    else:
        rep.ok('backup', 'ROTATE', f'备份总数 {len(olds)} 份，未触发轮转（上限 {keep}）')

    # 记录到状态文件
    st = read_json(STATUS_PATH, {}) or {}
    st.setdefault('backups', [])
    st['backups'] = ([{'name': name, 'bytes': size, 'sha256': digest,
                       'at': manifest['created_at']}] + st['backups'])[:5]
    write_json(STATUS_PATH, st)


def _extract_data_snapshot(tar_path, log, prune=True):
    """把备份包里的 data/ 还原到仓库：先删掉快照中不存在的文件（真还原），再解包。

    只接受相对路径，拒绝路径穿越；只处理 data/ 下的内容（config/requirements 由 git 管理，不参与还原）。
    """
    with tarfile.open(tar_path, 'r:gz') as tar:
        members = [m for m in tar.getmembers()
                   if m.isfile() and m.name.startswith('data/')]
        keep = {m.name for m in members}
        removed = 0
        if prune:
            data_root = os.path.join(ROOT, 'data')
            for dp, _dns, fns in os.walk(data_root):
                for fn in fns:
                    rel = os.path.relpath(os.path.join(dp, fn), ROOT).replace('\\', '/')
                    if rel not in keep:
                        os.remove(os.path.join(dp, fn))
                        removed += 1
        for m in members:
            if m.name.startswith('/') or '..' in m.name.split('/'):
                raise RuntimeError(f'非法成员路径 {m.name}')
            try:
                tar.extract(m, ROOT, filter='data')   # 3.12+：按数据过滤器解包，拒绝异常元数据
            except TypeError:
                tar.extract(m, ROOT)                  # 3.9~3.11 无 filter 参数
    return len(members), removed


def do_restore(cfg, name, log, assume_yes=False):
    d = backup_dir(cfg)
    backs = list_backups(cfg)
    if not backs:
        return 1, '没有任何备份可恢复'
    if name in ('latest', '', None):
        target = backs[-1]
    else:
        cand = [b for b in backs if b['name'] == name or b['name'].startswith(name)]
        if not cand:
            return 1, f'找不到备份 {name}，可用: {[b["name"] for b in backs][-5:]}'
        target = cand[-1]

    log(f'将恢复备份 {target["name"]}（{human(target["bytes"])}，{target["mtime"]}）')

    # 1) 恢复前快照（任何情况下都能退回去）
    snap = None
    if cfg['backup'].get('pre_restore_snapshot'):
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        snap = os.path.join(d, f'pre-restore-{stamp}.tar.gz')
        os.makedirs(d, exist_ok=True)
        with tarfile.open(snap, 'w:gz') as tar:
            p = os.path.join(ROOT, 'data')
            for dp, _dns, fns in os.walk(p):
                for fn in fns:
                    fp = os.path.join(dp, fn)
                    tar.add(fp, arcname=os.path.relpath(fp, ROOT).replace('\\', '/'))
        log(f'  已生成恢复前快照 {os.path.basename(snap)}')

    # 2) 解包（真还原：删除快照中不存在的 data/ 文件）
    try:
        n, removed = _extract_data_snapshot(target['path'], log)
        log(f'  已还原 {n} 个文件，清理快照外文件 {removed} 个')
    except Exception as e:
        log(f'  解包失败: {e}')
        if snap:
            log('  使用恢复前快照回滚…')
            _extract_data_snapshot(snap, log)
        return 2, f'解包失败: {e}'

    # 3) 校验；失败自动回滚
    audit = os.path.join(ROOT, 'scripts', 'audit_data.py')
    pr = subprocess.run([sys.executable, audit, '--strict'], cwd=ROOT,
                        capture_output=True, text=True, encoding='utf-8', errors='replace')
    if pr.returncode != 0:
        log('  恢复后审计未通过，执行自动回滚…')
        if snap:
            _extract_data_snapshot(snap, log)
            return 2, '恢复后审计未通过，已自动回滚到恢复前状态（数据未被破坏）'
        return 2, '恢复后审计未通过，且无快照可回滚'
    log('  恢复后审计通过')
    return 0, f'已恢复 {target["name"]}，审计通过'


# ---------------------------------------------------------------- cleanup


def task_cleanup(cfg, rep, log, args):
    log('\n=== 日志与临时文件清理 ===')
    conf = cfg['cleanup']
    dry = getattr(args, 'dry_run', False)
    removed, freed, skipped = [], 0, []

    def kill(p, kind):
        nonlocal freed
        rel = os.path.relpath(p, ROOT).replace('\\', '/')
        if conf.get('protect_tracked') and is_tracked(rel):
            skipped.append(rel)
            return
        try:
            size = os.path.getsize(p) if os.path.isfile(p) else \
                sum(os.path.getsize(os.path.join(dp, f)) for dp, _d, fs in os.walk(p) for f in fs)
        except OSError:
            size = 0
        if not dry:
            try:
                shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            except OSError as e:
                skipped.append(f'{rel}({type(e).__name__})')
                return
        removed.append(f'{rel}({kind},{human(size)})')
        freed += size

    # 1) 根目录临时文件
    for pat in conf['temp_globs']:
        for p in glob.glob(os.path.join(ROOT, pat)):
            if os.path.isfile(p):
                kill(p, '临时文件')

    # 2) 缓存目录
    for tdir in conf['temp_dirs']:
        base = os.path.join(ROOT, tdir)
        if tdir == '__pycache__':
            for dp, dns, _f in os.walk(ROOT):
                dns[:] = [d for d in dns if d not in ('.git', 'node_modules', 'backups')]
                for d in list(dns):
                    if d == '__pycache__':
                        kill(os.path.join(dp, d), '缓存')
        elif os.path.isdir(base):
            kill(base, '临时目录')

    # 3) 过期日志
    cut = datetime.now() - timedelta(days=conf['logs_keep_days'])
    if os.path.isdir(LOG_DIR):
        for f in os.listdir(LOG_DIR):
            p = os.path.join(LOG_DIR, f)
            if os.path.isfile(p) and datetime.fromtimestamp(os.path.getmtime(p)) < cut:
                kill(p, f'日志>{conf["logs_keep_days"]}天')

    # 4) 过期备份
    bcut = datetime.now() - timedelta(days=conf['backups_keep_days'])
    bd = backup_dir(cfg)
    if os.path.isdir(bd):
        for f in os.listdir(bd):
            p = os.path.join(bd, f)
            if f.endswith('.tar.gz') and datetime.fromtimestamp(os.path.getmtime(p)) < bcut:
                kill(p, f'备份>{conf["backups_keep_days"]}天')

    if removed:
        rep.ok('cleanup', 'REMOVED',
               f'{"[dry-run] 待清理" if dry else "已清理"} {len(removed)} 项，释放 {human(freed)}: {removed[:5]}')
    else:
        rep.ok('cleanup', 'REMOVED', '无过期日志/临时文件需要清理')
    if skipped:
        rep.warn('cleanup', 'SKIPPED', f'{len(skipped)} 项跳过（被 git 跟踪或占用）: {skipped[:3]}')

    # 报告体积
    for label, p in (('logs/', LOG_DIR), ('backups/', bd)):
        if os.path.isdir(p):
            sz = sum(os.path.getsize(os.path.join(dp, f)) for dp, _d, fs in os.walk(p) for f in fs)
            rep.ok('cleanup', f'SIZE_{label.strip("/")}', f'{label} 当前 {human(sz)}')


# ---------------------------------------------------------------- 状态 / 通知


def update_status(cfg, rep, log, args, started, tasks_run):
    prev = read_json(STATUS_PATH, {}) or {}
    now = datetime.now().astimezone()
    overall = rep.overall()
    tasks = {}
    for t in tasks_run:
        items = rep.task_items(t)
        tasks[t] = {
            'status': rep.task_status(t),
            'checks': len(items),
            'failed': [f'{x["id"]}: {x["msg"]}' for x in items if x['status'] == 'FAIL'],
            'warned': [f'{x["id"]}: {x["msg"]}' for x in items if x['status'] == 'WARN'],
        }
    st = dict(prev)
    st.update({
        'schema': 1,
        'updated_at': now.strftime('%Y-%m-%d %H:%M:%S%z'),
        'overall': overall,
        'last_run': {
            'source': getattr(args, 'source', 'local'),
            'tasks': tasks_run,
            'duration_s': round(time.time() - started, 1),
            'counts': rep.counts(),
            'python': sys.version.split()[0],
        },
        'tasks': tasks,
    })
    hist = (prev.get('history') or [])[-19:]
    hist.append({'at': st['updated_at'], 'overall': overall,
                 'source': st['last_run']['source'],
                 'statuses': {t: tasks[t]['status'] for t in tasks_run}})
    st['history'] = hist
    st.pop('schema_note', None)
    if not getattr(args, 'dry_run', False):
        write_json(STATUS_PATH, st)
        log(f'状态已写入 {os.path.relpath(STATUS_PATH, ROOT)}')
    return st, prev


def notify(cfg, st, prev, rep, log, args, weekly=False):
    conf = cfg['notify']
    url = os.environ.get(conf['webhook_env'], '').strip()
    overall = st['overall']
    prev_overall = (prev or {}).get('overall', 'OK')
    reasons = []
    if overall == 'FAIL':
        reasons.append('FAIL')
    elif overall == 'WARN':
        reasons.append('WARN')
    if overall == 'OK' and prev_overall in ('WARN', 'FAIL'):
        reasons.append('RECOVERED')
    if weekly:
        reasons.append('WEEKLY')
    wanted = [r for r in reasons if r in conf['notify_on'] or r == 'WARN']
    if not wanted:
        log('  无告警事件，不发送通知')
        return
    if overall == 'WARN' and 'WARN' not in conf['notify_on'] and not weekly:
        log('  仅 WARN 且未开启 WARN 通知，跳过')
        return

    fails = [f'{k}: {v["failed"][:2]}' for k, v in st.get('tasks', {}).items() if v.get('failed')]
    warns = [f'{k}: {v["warned"][:2]}' for k, v in st.get('tasks', {}).items() if v.get('warned')]
    title = {'FAIL': '🔴 站点维护巡检失败', 'WARN': '🟡 站点维护巡检告警',
             'RECOVERED': '🟢 站点维护已恢复正常', 'WEEKLY': '📋 站点维护周报'}[wanted[-1]]
    lines = [f"**站点**: {cfg['site']['url']}",
             f"**整体状态**: {overall}",
             f"**运行来源**: {st['last_run']['source']} ｜ 耗时 {st['last_run']['duration_s']}s",
             f"**通过/警告/失败**: {rep.counts()['OK']}/{rep.counts()['WARN']}/{rep.counts()['FAIL']}", '']
    if fails:
        lines.append('**失败项**:')
        lines += [f'- {x}' for x in fails[:6]]
    if warns:
        lines.append('**告警项**:')
        lines += [f'- {x}' for x in warns[:8]]
    if overall == 'OK':
        lines.append('全部检查通过。')
    lines.append(f"\n> 详情见 Actions 运行日志或 `logs/`")

    content = '\n'.join(lines)[:conf['max_chars']]

    # 去重：同状态 + 同失败集合在 dedupe_minutes 内不重复推送
    sig = hashlib.sha256((overall + json.dumps(fails, sort_keys=True)).encode()).hexdigest()[:16]
    last = (prev or {}).get('last_alert') or {}
    if last.get('sig') == sig and wanted == ['WARN']:
        try:
            gap = (datetime.now().astimezone()
                   - datetime.fromisoformat(last['at'])).total_seconds() / 60
            if gap < conf['dedupe_minutes']:
                log(f'  告警去重：{int(gap)} 分钟前已推送同一告警，跳过')
                return
        except Exception:
            pass

    if not url:
        log(f'  [通知] 未配置 {conf["webhook_env"]}，仅记录：{title}')
        print(f'::warning title={title}::{content.replace(chr(10), " ")[:300]}')
        return

    if 'qyapi.weixin.qq.com' in url:
        data = {'msgtype': 'markdown', 'markdown': {'content': f'### {title}\n\n{content}'}}
    elif 'oapi.dingtalk.com' in url:
        data = {'msgtype': 'markdown', 'markdown': {'title': title, 'text': f'### {title}\n\n{content}'}}
    elif 'open.feishu.cn' in url:
        data = {'msg_type': 'text', 'content': {'text': f'{title}\n\n{content}'}}
    else:
        data = {'title': title, 'content': content, 'text': f'{title}\n\n{content}'}
    try:
        st_code, _ = http_post_json(url, data)
        log(f'  [通知] 已推送（HTTP {st_code}）：{title}')
        st['last_alert'] = {'sig': sig, 'at': datetime.now().astimezone().isoformat(timespec='seconds'),
                            'severity': overall}
        if not getattr(args, 'dry_run', False):
            s = read_json(STATUS_PATH, {}) or {}
            s['last_alert'] = st['last_alert']
            write_json(STATUS_PATH, s)
    except Exception as e:
        log(f'  [通知] 推送失败: {type(e).__name__}: {e}')


def write_step_summary(rep, st):
    p = os.environ.get('GITHUB_STEP_SUMMARY')
    if not p:
        return
    c = rep.counts()
    lines = [f"## 站点维护巡检 · {st['overall']}", '',
             f"| 指标 | 值 |", '|---|---|',
             f"| 通过 | {c['OK']} |", f"| 警告 | {c['WARN']} |",
             f"| 失败 | {c['FAIL']} |", f"| 跳过 | {c['SKIP']} |",
             f"| 耗时 | {st['last_run']['duration_s']}s |", '',
             '| 任务 | 状态 | 检查项 |', '|---|---|---|']
    for t, v in st.get('tasks', {}).items():
        lines.append(f"| {TASK_LABEL.get(t, t)} | {v['status']} | {v['checks']} |")
    bad = [x for x in rep.items if x['status'] in ('FAIL', 'WARN')]
    if bad:
        lines += ['', '### 需要关注', '', '| 级别 | 检查项 | 说明 |', '|---|---|---|']
        for x in bad[:20]:
            lines.append(f"| {x['status']} | {x['id']} | {x['msg'][:150]} |")
    try:
        with open(p, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
    except OSError:
        pass


# ---------------------------------------------------------------- main

TASKS = {
    'config': task_config, 'health': task_health, 'deps': task_deps,
    'security': task_security, 'cert': task_cert, 'backup': task_backup,
    'cleanup': task_cleanup,
}
ALL = ['config', 'health', 'deps', 'security', 'cert']


def apply_suppressions(cfg, rep, log):
    """已知问题登记：把指定检查降级，到期自动恢复，避免长期红榜造成告警疲劳。"""
    items = cfg.get('known_issues') or []
    if not items:
        return
    for it in rep.items:
        key = f"{it['task']}/{it['id']}"
        for k in items:
            m = (k.get('match') or '').strip()
            if not m:
                continue
            hit = m in (key, it['id']) or (m.endswith('*') and key.startswith(m[:-1]))
            if not hit:
                continue
            until = k.get('until')
            if until and date.today() > date.fromisoformat(until):
                log(f"  已知问题已到期（{until}），恢复原级别: {key}")
                continue
            lvl = k.get('level', 'WARN')
            if SEV.get(lvl, 1) < SEV[it['status']]:
                log(f"  已知问题抑制 {key}: {it['status']}→{lvl}（至 {until}）")
                it['status'] = lvl
                it['msg'] = f"{it['msg']} ［已知问题，抑制至 {until}］"
            break


def main(argv=None):
    global CONFIG_PATH
    ap = argparse.ArgumentParser(description='志胜策略网站自动化维护')
    ap.add_argument('--task', default='all',
                    help='all | config,health,deps,security,cert,backup,cleanup（逗号分隔）')
    ap.add_argument('--offline', action='store_true', help='不访问网络')
    ap.add_argument('--dry-run', action='store_true', help='只报告，不写盘/不删除')
    ap.add_argument('--strict', action='store_true', help='WARN 也返回非零退出码')
    ap.add_argument('--source', default='local', help='运行来源标记（local / ci / manual）')
    ap.add_argument('--weekly', action='store_true', help='附带发送周报通知')
    ap.add_argument('--list-backups', action='store_true')
    ap.add_argument('--restore', nargs='?', const='latest', default=None,
                    help='从备份恢复数据（默认 latest），失败自动回滚')
    ap.add_argument('--config', default=CONFIG_PATH)
    args = ap.parse_args(argv)

    CONFIG_PATH = args.config
    cfg = load_config()

    if args.list_backups:
        backs = list_backups(cfg)
        if not backs:
            print('（暂无备份）')
        for b in backs:
            print(f"{b['name']:<34} {human(b['bytes']):>9}  {b['mtime']}")
        return 0

    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(TMP_DIR, exist_ok=True)
    log = Log(os.path.join(LOG_DIR, f"maintenance-{datetime.now().strftime('%Y%m%d')}.log"))
    started = time.time()

    log('=' * 70)
    log(f"站点维护 {'（dry-run）' if args.dry_run else ''} ｜ {datetime.now():%Y-%m-%d %H:%M:%S} ｜ source={args.source}")
    log(f'仓库 {ROOT}')
    log('=' * 70)

    if args.restore:
        rc, msg = do_restore(cfg, args.restore, log)
        log(('✓ ' if rc == 0 else '✗ ') + msg)
        return rc

    rep = Reporter()
    tasks = ALL if args.task == 'all' else [t.strip() for t in args.task.split(',') if t.strip()]
    tasks = [t for t in tasks if t in TASKS]
    if not tasks:
        log(f'未知任务: {args.task}')
        return 3

    for t in tasks:
        try:
            TASKS[t](cfg, rep, log, args)
        except Exception as e:
            rep.fail(t, 'EXCEPTION', f'{type(e).__name__}: {e}')
            log(traceback.format_exc())

    apply_suppressions(cfg, rep, log)

    log('\n' + '=' * 70)
    c = rep.counts()
    log(f"结果：通过 {c['OK']} ｜ 警告 {c['WARN']} ｜ 失败 {c['FAIL']} ｜ 跳过 {c['SKIP']} ｜ 总状态 {rep.overall()}")
    log('=' * 70)
    for x in rep.items:
        if x['status'] in ('FAIL', 'WARN'):
            log(f"  {'X' if x['status'] == 'FAIL' else 'W'} [{x['task']}/{x['id']}] {x['msg']}")
    for x in rep.items:
        if x['status'] == 'OK':
            log(f"  . [{x['task']}/{x['id']}] {x['msg']}")

    st, prev = update_status(cfg, rep, log, args, started, tasks)
    notify(cfg, st, prev, rep, log, args, weekly=args.weekly)
    write_step_summary(rep, st)

    if rep.overall() == 'FAIL':
        return 2
    if args.strict and rep.overall() == 'WARN':
        return 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        sys.exit(3)
