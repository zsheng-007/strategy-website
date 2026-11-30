# 策略代码审查报告

- 审查日期：2026-11-30
- 审查范围：`scripts/` 全部 9 个脚本、`index.html` 数据展示逻辑、`data/` 全部策略与基准 JSON、GitHub Actions workflow
- 审查维度：前视偏差、交易成本、指标口径、数据新鲜度、展示完整性、代码健壮性
- 结论摘要：6 个既有策略中，**2 个已停更**（multi_asset 约 39 天、no_industry 约 11 天），**1 个是"假再平衡"**（equal_weight 从未真正调仓），**2 个策略有数据但页面不展示**（本次已修复）。

---

## 一、严重问题（按影响排序）

| # | 问题 | 证据 | 影响 | 状态 |
|---|---|---|---|---|
| 1 | `multi_asset.py` 引用未定义变量 `selected_codes` | `multi_asset.py` L344-345（`elif len(valid_vol) >= 1:` 分支） | 某调仓月有效标的恰为 1 个时抛 `NameError`，整脚本崩溃 → 数据停更 | **已修**（第二轮） |
| 2 | 每日更新对 3 个策略静默吞异常 | `update_daily.py` 仅 `print`，不重抛、不告警 | 脚本崩溃 → 旧 JSON 保留 → summary 少条目 → 页面少卡片，全链路无人察觉 | **已修**（第二轮） |
| 3 | `equal_weight` 从未真正再平衡 | `backtest.py` L311 `positions = pd.DataFrame(0.5, ...)` 后从未修改；L321-324 偏离恒为 0、成本恒为 0 | 名为"每周再平衡、高抛低吸"，实为初始 50/50 买入持有；作为对照基线失真 | **已修**（第二轮） |
| 4 | 收益矩阵把陈旧数据当近期实盘 | `returns_matrix.py` 直接读磁盘旧 JSON，不校验日期；前端不显示窗口结束日 | `multi_asset` 的"近一日"实为 2026-10-19 的数据，用户会误读 | **已修**（第二轮） |
| 5 | `summary.json` 只登记部分策略，其余成展示死角 | 前端原 `for (const s of SUMMARY.strategies)`（总览 L508、详情 L627、对比表 L898） | 有数据、有 META 的策略无卡片、无详情、无对比行；"6大策略"文案与实际卡片数矛盾 | **已修**（第一轮：新增 `strategyList()`，以 META 为准枚举） |
| 6 | 各策略回测区间不一致且无说明 | `index.html` 原仅显示单一 `summary.data_range`（302 日） | 用户把 1812 日与 224 日的年化直接横比 | **已修**（第一轮：总览加区间差异提示、矩阵注脚改为"各自区间"） |
| 7 | `no_industry` 的 `current_holding` 只有 date 无权重 | `no_industry.py` L479-482 仅在权重 >0.01 时写入；空仓时仅剩 date | 前端 `fmtCurrentHolding` 回退成"中证A200ETF 100%"的虚假持仓 | **已修**（第二轮：空仓写 `现金:1.0`，部分仓位补差额） |
| 8 | 固定 6 列解析 K 线 | `no_industry.py` L153、`multi_asset.py` L120、`backtest.py` L128 | 任一标的返回列数变化即 `ValueError` 全脚本崩溃（与停更现象吻合） | **已修**（第二轮：统一 `_normalize_klines` 列数容错） |
| 9 | `backtest.py` 独立运行会覆盖 summary | `backtest.py` L504-516 用仅含 3 个策略的 `all_metrics` 覆盖写 `data/summary.json` | 任何人按文档手动跑一次，线上总览就掉一半卡片 | **已修**（第二轮：改为按 strategy_type 合并） |
| 10 | 备域域名多拼一层 `/app` | 5 个脚本均为 `['proxy.finance.qq.com/ifzqgtimg', 'web.ifzq.gtimg.cn/app']` | 拼成 `.../app/appstock/...` 返回 `code=11` 空数据；主域一旦不可达就没有有效备份 | **已修**（第二轮：改为 `web.ifzq.gtimg.cn`） |
| 11 | 新上市标的把全样本压成它的存活期 | `multi_asset.py` `prices = pd.DataFrame(close_dict).ffill().dropna()`（末位 dropna 即内连接） | 巴西ETF(159100, 2025-11-13 上市) 一进池，7 年历史被压成 254 天，且此后每加一只新 ETF 都会再缩一次 | **已修**（第二轮：并集日期 + 可用性掩码） |
| 12 | 死代码与废弃原型 | `industry_rotation.py`（不产出、不展示）、`smallrabbit.py`（全仓无引用）、`walk_forward.py`（报告停在 2026-08-19） | 维护成本与误导风险 | **待清理** |

## 二、策略级判定

| 策略 | 前视偏差 | 成本假设 | 指标口径 | 数据新鲜度 | 结论 |
|---|---|---|---|---|---|
| 动量轮动 | 无（T 收盘信号 → T+1 持仓 → T+2 计收益） | 单边 0.1%，\|Δw\| 之和隐含双边 | 252 日年化 / rf 2% / 含成本净值回撤 / 日胜率，与 summary 一致 | 2026-11-27 | 基本健康 |
| 等权再平衡 | 无（实际无调仓） | **恒为 0** | 同上，但净值不代表宣称策略 | 2026-11-27 | **严重**（假再平衡） |
| 相对强弱动态配比 | 无 | 单边 0.1%，双边隐含 | 一致 | 2026-11-27 | 健康 |
| 行业轮动3.0（原高频三因子） | 无（T 收盘因子 → T+1 成交） | 单边 0.1%（研报口径千分之一） | 一致 | 2026-11-27 | **已按研报框架重写** |
| 无行业ETF轮动 | 无且最严格（T-1 信号 → T 成交）；但"开盘建仓"未用开盘价，"即时清仓"实为 T+1 | 单边 0.05%，显式双边 | 一致 | **2026-11-19（停更 11 天）** | 需修停更 + current_holding |
| 多元配置（风险平价） | 无 | 单边 0.04%，双边隐含 | 一致 | **2026-10-19（停更 39 天）** | **严重**（停更 + NameError） |

## 三、本次已完成的修改

1. `scripts/industry_rotation_v2.py` —— 按中金 3.0 研报框架重写（三象限分域 + 拥挤度筛选 + 6只等权 + 月频 + 千分之一），改为纯标准库实现，保持 4 个函数签名与 JSON 结构不变；新增数据尾部不完整交易日的自动截断。
2. `index.html` —— 重写该策略的名称与说明文案（含"近似实现、非研报原模型"的显式声明）；新增「价值成长轮动策略2」条目；新增 `strategyList()` 修复展示死角；补区间差异提示；修正"2016 年至今"的错误注脚；"6大策略"改为"7大策略"；关于页策略体系说明更新。
3. `data/strategies/industry_rotation_v2.json` —— 用 12 只 ETF 真实日线重算（2021-06-01 ~ 2026-11-27，1333 个交易日），新增 `model_note` / `model_source` / `regime_log` / `params` 等可选字段（前端忽略，向后兼容）。
4. `data/strategies/value_growth_rotation_2.json` —— 新增（2019-01-02 ~ 2026-11-27，1917 个交易日，5 次切换），指标按站内统一口径（252 日年化）重算。
5. `data/summary.json` —— 更新行业轮动指标与名称，新增价值成长轮动2 条目。
6. `scripts/update_daily.py` —— 策略名称更新（3 处）；新增「静态策略挂载」，每日更新不再丢失价值成长轮动2。
7. `scripts/returns_matrix.py` —— 策略 key 列表加入 `value_growth_rotation_2`。
8. `README.md` —— 策略表更新为 7 个，补充行业轮动3.0 的实现边界说明。

## 四、待修复清单（建议顺序）

1. **修 `multi_asset.py` L344-345 的 `NameError`**（改用 `valid_vol.index`），并给 K 线解析加列数容错 → 恢复停更策略。
2. **把 `update_daily.py` 的静默 `except` 改为失败告警**（至少打印明确标记并让 workflow 失败可见），否则停更仍会复发。
3. **修 `equal_weight` 的真实再平衡与成本计提**（`deviation` 阈值触发、按 \|Δw\| 计成本），否则该基线的所有对比结论无效。
4. **收益矩阵增加窗口结束日期列**，陈旧数据必须显式标注。
5. **修 `no_industry` 的 `current_holding`**（空仓时输出 `{'date':..., '现金':1.0}`），并去掉 `max_drawdraw` 冗余键。
6. 清理死代码（`industry_rotation.py` / `smallrabbit.py` / `walk_forward.py`）或移入 `archive/`。
7. 给 `backtest.py` 的独立运行加保护，避免覆盖线上 `summary.json`。

> 说明：以上清单在**第二轮修复**中已全部处理（除死代码清理），逐项验证见第五节。

---

## 五、第二轮修复记录（2026-11-30，已用合成数据验证）

本轮针对站长确认的 4 项问题做修复，并顺带修掉 3 项会让修复失效的底层缺陷。

### 5.1 逐项改动

| 问题 | 文件 | 改动 |
|---|---|---|
| ① 多元配置停更（NameError） | `multi_asset.py` | `elif len(valid_vol) >= 1` 分支改用 `valid_vol.index` 分配（原 `selected_codes` 未定义），保留"半仓现金 + 半仓单一标的"的原设计意图 |
| ① 附：历史被新 ETF 压成 254 天 | `multi_asset.py` | `pd.DataFrame(close_dict).ffill().dropna()` → 并集日期 + 可用性掩码（累计有效观测 ≥200 才纳入，未上市期间权重恒为 0） |
| ② 等权再平衡是假的 | `backtest.py` | 重写 `strategy_equal_weight`：权重随价格漂移、调仓日复位 50/50、按 \|Δw\| 计提单边 0.1% 成本 |
| ③ 无行业虚假持仓 | `no_industry.py` | 空仓 → `{'date':..., '现金':1.0}`；部分仓位 → 补 `现金=1-Σw`；删除冗余键 `max_drawdraw` |
| ④ 陈旧数据无标注 | `returns_matrix.py` + `index.html` | 每策略新增 `data_start/data_end/stale_days/stale` 与全局 `latest_data_date`；矩阵表新增「数据截止」列，落后 >5 自然日标橙色「落后 N 天」并加 ⚠ |
| 附：异常被静默吞掉 | `update_daily.py` | 新增 `record_failure()` / `record_skip()`：打印 traceback + GitHub Actions `::error::` 注解 + 写入 `summary.json` 的 `update_warnings` + 写 `$GITHUB_STEP_SUMMARY` |
| 附：备域域名拼错 | 5 个脚本 | `web.ifzq.gtimg.cn/app` → `web.ifzq.gtimg.cn`（原拼接会多一层 `/app`，返回 `code=11` 空数据） |
| 附：K 线列数写死 6 列 | 3 个脚本 | 统一 `_normalize_klines()`：多余列丢弃、不足补 None、无效行跳过 |
| 附：接口频控即真空数据 | 3 个脚本 | 拉取加指数退避（1.5s→3s→4.5s）；`multi_asset` 增加守卫：可用标的 <8 只或缺债券/货币腿时**抛错跳过更新**，不再静默发布"缺腿"组合 |
| 附：独立跑 backtest.py 会掉卡片 | `backtest.py` | summary 改为按 `strategy_type` 合并，保留其它脚本维护的条目 |

### 5.2 验证证据（合成数据，34 项全通过）

验证脚本：工作区 `_verify_fixes.py`（不联网，用 `bdate_range` + 固定种子造数据）

- **等权再平衡**：权重最大偏离 0.0040（旧实现恒为 0）；调仓日精确复位 50/50；成本置 0 对照显示成本拖累非零；强趋势（日 +1.2%）下再平衡 **低于**真买入持有，符合高抛低吸的机械特征。
- **多元配置面板**：同一组数据下，旧内连接逻辑样本 **400 日**（被迟到标的截断），新逻辑 **1401 日**；迟到标的在可用日前权重严格为 0，后段确实被配置。
- **无行业持仓**：空仓输出 `{'date': ..., '现金': 1.0}`；六成仓输出 `{黄金ETF:0.6, 现金:0.4}`；满仓不出现多余现金项；`metrics` 已无 `max_drawdraw`。
- **容错与静态检查**：7 列 K 线被裁成 6 列、异常行被丢弃；6 个脚本代码中已无 `selected_codes`、日志中已无 `gtimg.cn/app`。

### 5.3 数据侧遗留（需下一次定时任务完成）

本轮修改时行情接口触发腾讯频控（HTTP 501），**本地无法重新拉取真实行情**，因此：

- `multi_asset.json` / `no_industry.json` **仍是旧数据**（分别截止 2026-10-19、2026-11-19）。代码已修好，下一次 GitHub Actions 定时任务（工作日 15:30 CST）会自动重算并刷新；页面会如实显示"落后 N 天"，不再伪装成最新。
- 重算后 `multi_asset` 的样本区间会从 254 天恢复到约 10 年（2016-10 起），其历史净值与年化会**显著变化**——这是修掉"历史被截断"后的应有结果，不是策略变好或变坏。
- `equal_weight` 重算后净值会与「50/50 买入持有」分离（多出再平衡成本），对照基线的结论需相应重读。

