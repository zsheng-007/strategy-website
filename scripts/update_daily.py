#!/usr/bin/env python3
"""
志胜投资策略 - 日频数据更新脚本
拉取最新行情 → 更新策略净值JSON → 更新基准JSON → 更新summary.json
检测调仓日推送消息通知
用于GitHub Actions定时任务，每个交易日收盘后自动运行
"""

import json
import os
import sys
import time
import warnings
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import requests

warnings.filterwarnings('ignore')

# 导入回测模块的配置和函数
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from backtest import (
    ETF_CONFIG, BENCHMARK_CONFIG, REBALANCE_WEEKDAY, MOMENTUM_LOOKBACK,
    TRANSACTION_COST, HEADERS, STRATEGY_DIR, BENCHMARK_DIR, OUTPUT_DIR,
    fetch_kline_tencent, prepare_prices, prepare_benchmarks,
    strategy_momentum_rotation, strategy_equal_weight, strategy_relative_strength,
    calc_nav, calc_metrics, strategy_to_json, benchmark_to_json,
    get_rebalance_dates, get_quarterly_rebalance_dates,
)
import multi_asset
import no_industry
import dividend_nasdaq_daily
import v4_composite

# 推送通知配置（通过环境变量传入，避免硬编码）
# 支持企业微信机器人 / 钉钉机器人 / 飞书机器人 / 自定义webhook
# 在GitHub Actions secrets中设置 NOTIFY_WEBHOOK 和 NOTIFY_SECRET
NOTIFY_WEBHOOK = os.environ.get('NOTIFY_WEBHOOK', '')  # webhook地址
NOTIFY_SECRET = os.environ.get('NOTIFY_SECRET', '')    # 签名密钥(钉钉用)

# 更新失败登记表：
# 旧实现用裸 except + print 吞掉异常，结果是 multi_asset 因 NameError 停更 39 天、
# no_industry 停更 11 天，全链路没有任何人收到信号（数据不更新 → 页面照常显示旧值）。
# 现在统一登记，并同时：
#   1) 输出 GitHub Actions 注解（::error::），在 Actions 页面直接可见；
#   2) 写入 summary.json 的 update_warnings 字段，前端可展示"数据未更新"；
#   3) 结束前打印汇总，并写 $GITHUB_STEP_SUMMARY。
UPDATE_WARNINGS = []


def record_failure(stage, exc):
    """登记并显式暴露单个策略的更新失败（不再静默吞异常）"""
    msg = f"{stage} 更新失败: {type(exc).__name__}: {exc}"
    UPDATE_WARNINGS.append({'stage': stage, 'error': f'{type(exc).__name__}: {exc}'})
    print(f"    [失败] {msg}")
    print(f"::error title={stage}更新失败::{exc}")
    import traceback
    traceback.print_exc()


def record_skip(stage, reason):
    """登记"数据不足/主动跳过"这类非异常但同样会导致停更的情况"""
    UPDATE_WARNINGS.append({'stage': stage, 'error': reason})
    print(f"    [跳过] {stage}: {reason}")
    print(f"::warning title={stage}已跳过::{reason}")


def send_notification(title, content):
    """发送调仓消息通知"""
    if not NOTIFY_WEBHOOK:
        print("\n  [通知] 未配置NOTIFY_WEBHOOK，跳过推送。")
        print(f"  [通知] 标题: {title}")
        print(f"  [通知] 内容:\n{content}")
        return False

    # 判断webhook类型
    if 'qyapi.weixin.qq.com' in NOTIFY_WEBHOOK:
        # 企业微信机器人
        data = {
            'msgtype': 'markdown',
            'markdown': {'content': f"### {title}\n\n{content}"}
        }
    elif 'oapi.dingtalk.com' in NOTIFY_WEBHOOK:
        # 钉钉机器人
        data = {
            'msgtype': 'markdown',
            'markdown': {'title': title, 'text': f"### {title}\n\n{content}"}
        }
    elif 'open.feishu.cn' in NOTIFY_WEBHOOK:
        # 飞书机器人
        data = {
            'msg_type': 'text',
            'content': {'text': f"{title}\n\n{content}"}
        }
    else:
        # 通用webhook
        data = {'title': title, 'content': content, 'text': f"{title}\n\n{content}"}

    try:
        r = requests.post(NOTIFY_WEBHOOK, json=data, timeout=10, headers={'Content-Type': 'application/json'})
        if r.status_code == 200:
            print(f"  [通知] ✓ 推送成功: {title}")
            return True
        else:
            print(f"  [通知] ✗ 推送失败: HTTP {r.status_code} {r.text[:100]}")
            return False
    except Exception as e:
        print(f"  [通知] ✗ 推送异常: {e}")
        return False


def check_rebalance_and_notify(prices, positions_dict, all_metrics):
    """检查今日是否为调仓日，若是则推送消息"""
    today = prices.index[-1]
    is_rebal_day = today.weekday() == REBALANCE_WEEKDAY

    # 构建消息内容
    lines = []
    lines.append(f"**日期**: {today.strftime('%Y-%m-%d')} ({'调仓日' if is_rebal_day else '非调仓日'})")
    lines.append("")
    lines.append("**各策略最新持仓**:")
    lines.append("")

    for name, stype, _ in [('等权再平衡', 'equal_weight', None), ('相对强弱动态配比', 'relative_strength', None), ('价值成长轮动2', 'value_growth_rotation_2', None), ('无行业轮动(小白兔)', 'no_industry', None), ('多元配置(风险平价)', 'multi_asset', None)]:
        positions = positions_dict.get(stype)
        if positions is not None and len(positions) > 0:
            latest_pos = positions.iloc[-1]
            # 只显示非零持仓，部分策略的列名是代码需转换
            pos_items = []
            for c, v in latest_pos.items():
                if v > 0.01:
                    if stype == 'no_industry':
                        display_name = no_industry.ETF_POOL.get(c, {}).get('name', c)
                        if c == '现金': display_name = '现金'
                    elif stype == 'multi_asset':
                        display_name = multi_asset.GLOBAL_ETF_POOL.get(c, {}).get('name', c)
                        if c == '现金': display_name = '现金'
                    else:
                        display_name = c
                    pos_items.append(f"{display_name}: {v*100:.0f}%")
            pos_str = ' | '.join(pos_items) if pos_items else '空仓'

            # 找对应metrics
            m = next((x for x in all_metrics if x.get('strategy_type') == stype), {})
            ret = m.get('total_return', 0)

            lines.append(f"- **{name}**: {pos_str}")
            lines.append(f"  累计收益: {'+' if ret >= 0 else ''}{ret}%")

    lines.append("")
    lines.append(f"> 数据更新时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"> [查看网站](https://zsheng-007.github.io/strategy-website/)")

    content = '\n'.join(lines)

    if is_rebal_day:
        title = f"📊 志胜策略调仓提醒 {today.strftime('%m-%d')}"
    else:
        title = f"📈 志胜策略日报 {today.strftime('%m-%d')}"

    return send_notification(title, content), is_rebal_day


def main():
    print(f"[{datetime.now()}] 开始日频数据更新...")

    # 1. 拉取最新数据
    print("\n=== 拉取最新行情数据 ===")
    etf_data = {}
    for code, info in ETF_CONFIG.items():
        print(f"  拉取 {info['fullname']}({code})...")
        df = fetch_kline_tencent(code, info['market'])
        if df is not None and len(df) > 0:
            etf_data[code] = df
            print(f"    -> {len(df)}条, 最新: {df['date'].iloc[-1].date()}")

    benchmark_data = {}
    for code, info in BENCHMARK_CONFIG.items():
        print(f"  拉取 {info['name']}({code})...")
        df = fetch_kline_tencent(code, info['market'], adjust='')
        if df is not None and len(df) > 0:
            benchmark_data[code] = df
            print(f"    -> {len(df)}条, 最新: {df['date'].iloc[-1].date()}")

    if len(etf_data) < 2:
        print("\n错误: ETF数据不足!")
        sys.exit(1)

    # 2. 数据处理
    prices = prepare_prices(etf_data)
    bench = prepare_benchmarks(benchmark_data) if benchmark_data else None

    print(f"\n对齐后交易日: {len(prices)}")
    print(f"日期范围: {prices.index[0].date()} ~ {prices.index[-1].date()}")

    # 3. 重新运行策略回测（全量计算，确保一致性）
    print("\n=== 更新策略净值 ===")
    # 动量轮动已于 2027-01-02 末位淘汰下架、由 V4 复合策略替换：
    # 不再日更重算（data/strategies/momentum.json 保留作历史记录，
    # summary/矩阵仍登记该文件以满足一致性审计，前端按 registry 过滤展示）。
    strategies = [
        ('等权再平衡', 'equal_weight', strategy_equal_weight),
        ('相对强弱动态配比', 'relative_strength', strategy_relative_strength),
    ]

    all_metrics = []
    all_positions = {}

    for name, stype, func in strategies:
        print(f"  计算 {name}...")
        returns, positions = func(prices)
        nav = calc_nav(returns)
        metrics = calc_metrics(returns, name)
        metrics['strategy_type'] = stype
        all_metrics.append(metrics)
        all_positions[stype] = positions

        # 保存JSON
        # 等权为季频调仓，持仓记录须用同一套调仓日，否则会按周生成、与实际不符
        rb = get_quarterly_rebalance_dates(prices) if stype == 'equal_weight' else None
        jdata = strategy_to_json(nav, name, stype, metrics, positions, rebal_dates=rb)
        path = os.path.join(STRATEGY_DIR, f'{stype}.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(jdata, f, ensure_ascii=False)
        print(f"    -> 已更新: {path}")

    # 3.58 无行业轮动策略（小白兔 - 28只ETF，动量+趋势破坏风控）
    print("\n  计算无行业轮动(小白兔)...")
    try:
        ni_etf_data = no_industry.fetch_all_data()
        if len(ni_etf_data) >= 5:
            ni_returns, ni_positions, ni_prices, ni_holdings = no_industry.backtest_no_industry(ni_etf_data)
            ni_metrics = no_industry.calc_metrics(ni_returns, '无行业ETF轮动(小白兔)')
            ni_metrics['strategy_type'] = 'no_industry'
            all_metrics.append(ni_metrics)
            all_positions['no_industry'] = ni_positions
            no_industry.save_strategy_json(ni_returns, ni_positions, ni_holdings, ni_metrics)
            print(f"    -> 已更新: no_industry.json")
        else:
            record_skip('无行业轮动', f'仅拿到 {len(ni_etf_data)} 只ETF数据（需≥5），本次不更新')
    except Exception as e:
        record_failure('无行业轮动', e)

    # 3.6 多元配置策略（跨境ETF，独立数据源）
    print("\n  计算多元配置(风险平价)...")
    try:
        ma_etf_data = multi_asset.fetch_all_etf_data()
        if len(ma_etf_data) >= 5:
            ma_returns, ma_positions, ma_prices, ma_holdings = multi_asset.backtest_multi_asset(ma_etf_data)
            ma_metrics = multi_asset.calc_metrics(ma_returns, '多元配置(风险平价)')
            ma_metrics['strategy_type'] = 'multi_asset'
            all_metrics.append(ma_metrics)
            all_positions['multi_asset'] = ma_positions
            multi_asset.save_strategy_json(ma_returns, ma_positions, ma_holdings, ma_metrics)
            print(f"    -> 已更新: multi_asset.json")
        else:
            record_skip('多元配置', f'仅拿到 {len(ma_etf_data)} 只ETF数据（需≥5），本次不更新')
    except Exception as e:
        record_failure('多元配置', e)

    # 4. 更新基准
    print("\n=== 更新基准数据 ===")
    if bench is not None:
        for code, info in BENCHMARK_CONFIG.items():
            name = info['name']
            if name in bench.columns:
                jdata = benchmark_to_json(bench[name], name, code)
                path = os.path.join(BENCHMARK_DIR, f"{info['file']}.json")
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump(jdata, f, ensure_ascii=False)
                print(f"  -> {path}")

    # 3.7 红利低波+纳指等权（半年再平衡，独立数据源）
    print("\n  计算红利低波+纳指等权(半年再平衡)...")
    try:
        dn_metrics = dividend_nasdaq_daily.run_daily()
        if dn_metrics:
            dn_metrics['strategy_type'] = 'dividend_nasdaq_equal'
            all_metrics.append(dn_metrics)
            print(f"    -> 已更新: dividend_nasdaq_equal.json "
                  f"({dn_metrics.get('start_date')} ~ {dn_metrics.get('end_date')})")
        else:
            record_skip('红利低波+纳指等权', 'run_daily 未返回 metrics')
    except Exception as e:
        record_failure('红利低波+纳指等权', e)

    # 3.8 V4 复合策略（2027-01-02 上线替换动量轮动；累计净值口径，独立数据源）
    print("\n  计算V4复合策略...")
    try:
        v4_metrics = v4_composite.run_daily()
        if v4_metrics:
            v4_metrics['strategy_type'] = 'v4_composite'
            all_metrics.append(v4_metrics)
            print(f"    -> 已更新: v4_composite.json "
                  f"({v4_metrics.get('start_date')} ~ {v4_metrics.get('end_date')})")
        else:
            record_skip('V4复合策略', 'run_daily 未返回 metrics')
    except Exception as e:
        record_failure('V4复合策略', e)

    # 4.4 价值成长轮动 · 比值信号与净值同步（2026-12-18 起接入自动更新）
    #     脚本用与历史回测完全同一的状态机，把新交易日同时追加到
    #     data/value_growth_ratio.json 与 data/strategies/value_growth_rotation_2.json，
    #     因此「比值信号 → 策略净值 → 收益曲线 → 指标/矩阵/summary」全部使用最新结果。
    #     指标不在此处手改：下方 6. 的 reconcile_metrics.run(write=True) 一律由 nav 反算。
    #     与温度计探针同样刻意放在脚本内部（不改 .github/workflows），复用日更 CI 的
    #     cron + 手动触发 + bot 自动提交；失败独立登记告警并保留上次数据。
    print("\n=== 价值成长轮动：比值信号 / 策略净值自动同步 ===")
    try:
        import sync_ratio_signal
        if not sync_ratio_signal.run():
            record_failure('价值成长轮动比值信号同步', RuntimeError('护栏校验未通过，已保留上次数据'))
    except Exception as e:
        record_failure('价值成长轮动比值信号同步', e)

    # 4.5 挂载「价值成长轮动策略2」到 summary（避免日更后总览卡片与对比表丢失该策略）
    # 该策略净值由 4.4 的同一状态机延长；此处挂载的 metrics 会在 6. 一致性收口时
    # 由 nav 反算覆盖，故不在此手改指标。
    vg_path = os.path.join(STRATEGY_DIR, 'value_growth_rotation_2.json')
    if os.path.exists(vg_path):
        try:
            with open(vg_path, 'r', encoding='utf-8') as f:
                vg = json.load(f)
            vm = dict(vg.get('metrics', {}))
            vm['strategy_type'] = 'value_growth_rotation_2'
            if not any(m.get('strategy_type') == 'value_growth_rotation_2' for m in all_metrics):
                all_metrics.append(vm)
            print(f"  -> 已挂载策略: 价值成长轮动策略2 "
                  f"(净值末日 {vg['nav'][-1]['date']}，指标稍后由一致性收口反算)")
        except Exception as e:
            record_failure('价值成长轮动策略2 挂载', e)

    # 5. 更新summary
    summary = {
        'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'etfs': {k: {kk: vv for kk, vv in v.items()} for k, v in ETF_CONFIG.items()},
        'benchmarks': {k: {kk: vv for kk, vv in v.items()} for k, v in BENCHMARK_CONFIG.items()},
        'benchmark_note': ('偏股混合基金指数885001为Wind独家编制，免费数据源无法获取，改用标普500(us.INX)作为海外基准；'
                           'A股基准000922实为中证红利（中证A500代码为000510），旧版误标已更正'),
        'strategies': all_metrics,
        'data_range': {
            'start': prices.index[0].strftime('%Y-%m-%d'),
            'end': prices.index[-1].strftime('%Y-%m-%d'),
            'trading_days': len(prices),
        },
        'rebalance_freq': '周频（每周五）',
        'momentum_lookback': f'{MOMENTUM_LOOKBACK}周',
        'transaction_cost': f'{TRANSACTION_COST*100}%',
        # 本次更新中失败/跳过的策略（正常应为空数组）
        'update_warnings': UPDATE_WARNINGS,
        'update_warnings_count': len(UPDATE_WARNINGS),
    }
    path = os.path.join(OUTPUT_DIR, 'summary.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    # 6. 一致性收口：指标一律由 nav 反算、矩阵由 nav 重建、summary 登记全部策略
    #    （替代旧版单独跑 returns_matrix.build_matrix()，避免指标与图线口径漂移）
    print("\n=== 数据一致性收口（指标/矩阵/汇总由净值反算） ===")
    try:
        import reconcile_metrics
        reconcile_metrics.run(write=True)
    except Exception as e:
        record_failure('数据一致性收口', e)
        # 收口失败也要留痕：重写一次 summary，把新告警同步进去
        summary['update_warnings'] = UPDATE_WARNINGS
        summary['update_warnings_count'] = len(UPDATE_WARNINGS)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

    # 6.5 更新结果自检：把失败策略显式汇总（不再静默）
    if UPDATE_WARNINGS:
        print("\n" + "!" * 60)
        print(f"⚠ 本次有 {len(UPDATE_WARNINGS)} 个环节未成功更新：")
        for w in UPDATE_WARNINGS:
            print(f"   - {w['stage']}: {w['error']}")
        print("   这些策略将保留上一次的 JSON（页面上会显示为'数据陈旧'），请检查上方 traceback。")
        print("!" * 60)
        step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if step_summary:
            try:
                with open(step_summary, 'a', encoding='utf-8') as f:
                    f.write("## ⚠ 数据更新告警\n\n| 环节 | 错误 |\n|---|---|\n")
                    for w in UPDATE_WARNINGS:
                        f.write(f"| {w['stage']} | {w['error']} |\n")
            except Exception:
                pass
    else:
        print("\n✓ 全部策略更新成功，无告警。")

    print(f"\n=== 更新完成 ===")
    print(f"更新时间: {summary['update_time']}")
    print(f"数据区间: {summary['data_range']['start']} ~ {summary['data_range']['end']}")

    # 6. 打印各策略最新净值
    print("\n各策略最新表现:")
    for m in all_metrics:
        print(f"  {m['name']}: 总收益{m['total_return']}% 年化{m['annual_return']}% 回撤{m['max_drawdown']}% 夏普{m['sharpe']}")

    # 7. 调仓检测与推送通知
    print("\n=== 检查调仓与推送通知 ===")
    check_rebalance_and_notify(prices, all_positions, all_metrics)

    # 7.5 市场温度计：公开行情接口「价格分位探针」。
    #     2026-12-18 修复：发布口径为 PE(TTM) 十年分位等权转录，公开接口只能取
    #     近十年周收盘价分位，二者不可混用。此处默认走探针模式，只写
    #     price_percentile_probe 字段，绝不改 markets[].value。
    #     刻意放在脚本内部（不改 .github/workflows），复用日更 CI 已有的
    #     cron 定时 + 手动触发 + bot 云端自动提交。
    #     探针异常独立隔离，只打印告警并保留上次数据，不污染 summary / 一致性闸门。
    print("\n=== 市场温度计：价格分位探针（不改发布值） ===")
    try:
        import sync_temperature
        ok = sync_temperature.run()
        if not ok:
            print("  ⚠ 温度计探针未通过校验/取数不完整，已保留上次数据（发布值不受影响）")
    except Exception as e:
        print(f"  ⚠ 温度计探针跳过（保留上次数据）: {type(e).__name__}: {e}")

    # 8. 一致性闸门：指标/时间点/图表必须全部自洽，否则让工作流失败、不提交脏数据。
    #    放在脚本内部（而非改 .github/workflows），避免 fine-grained token 缺 workflows 写权限。
    print("\n=== 数据一致性审计（硬闸门） ===")
    import subprocess
    import sys as _sys
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    audit = os.path.join(repo_root, 'scripts', 'audit_data.py')
    r = subprocess.run([_sys.executable, audit, '--strict'], cwd=repo_root)
    if r.returncode != 0:
        raise SystemExit('数据一致性审计未通过，本次更新不提交')


if __name__ == '__main__':
    main()
