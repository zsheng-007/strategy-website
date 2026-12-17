# 志胜投资策略网站

个人投资策略研究展示平台，聚焦A股ETF量化策略。

## 当前策略（6 个在架 + 1 个已下架）

| 策略 | 逻辑 | 调仓频率 | 回测起点 | 数据是否日更 |
|---|---|---|---|---|
| 动量轮动 | 过去4周动量最强的ETF满仓持有 | 周频（每周五） | 2025-08-28 | 是 |
| 等权再平衡 | 50/50等权配置，定期再平衡 | **季频（每季最后一个交易日）** | 2025-08-28 | 是 |
| 红利低波+纳指等权 | 512890 与 513100 各 50%，强制高抛低吸 | 半年（每年6月/12月最后交易日） | 2019-01-18 | 是 |
| 价值成长轮动策略2 | 创业板指/中证红利比值：上穿0.62持红利、下穿0.40持创业板，带内保持 | 日频信号 / T+1 生效 | 2019-01-02 | 否（静态快照） |
| 无行业ETF轮动（小白兔） | 28只跨资产ETF，25日回归斜率×R² 打分 + 五层风控 | 信号触发 | 2024-10-15 | 是（近期曾停更） |
| 多元配置（风险平价） | 全球ETF+商品+债券，风险平价权重 | 月频再平衡 | 2025-11-13 | 是（近期曾停更） |
| ~~相对强弱动态配比~~ | 按动量强弱动态分配权重(20%-80%) | 周频（每周五） | 2025-08-28 | **已下架（末位淘汰）** |

> 各策略回测起点不同（受标的成立时间与信号预热期限制），页面已标注；净值对比图中不同起点的曲线不可直接比较绝对水平。

### 调仓频率的长样本验证（等权再平衡）
等权再平衡的实盘标的 512040（价值ETF）/ 159259（成长ETF）均成立于 2025-08，样本仅约 307 个交易日，
不足以判断「周频好还是季频好」。因此改用对应风格指数做长样本验证：

- 标的：成长100（`980080.CNI`）/ 价值100（`980081.CNI`），数据源 Wind Alice-MCP
- 区间：2012-12-31 ~ 2026-12-04，共同交易日 3148 天（约 12.5 年）
- 口径：与站内一致（单边成本 0.1%、T+1 生效、无未来函数）

| 指标 | 周频 | 季频 | 季频 − 周频 |
|---|---|---|---|
| 年化收益 | 16.61% | 17.17% | **+0.56 pp** |
| 夏普比率 | 0.649 | 0.669 | +0.020 |
| 最大回撤 | -46.90% | -47.63% | -0.73 pp |
| 调仓次数 | 622 | 52 | −570 |

逐年 14 年中季频 9 胜 5 负。结论：**季频在收益与夏普上略优、换手成本降至约 1/3，代价是回撤略深**，
故站内等权再平衡采用季频。复算脚本 `scripts/style_index_long_sample.py`，
结果 `data/validation/style_index_long_sample.json`（不参与 `data/strategies/` 与审计闸门）。

### 策略管理（末位淘汰）
`data/strategy_registry.json` 是策略状态的唯一来源：记录每个策略的 `status`（active / retired）、下架时间、原因、证据与复牌条件。
下架**只改变展示与启用状态**，数据文件一律保留（避免破坏 `audit_data.py` 的文件数一致性校验）。
判定规则：年化收益 / 夏普 / 最大回撤 / 近一年收益四个维度分别排名，统计垫底次数，最多者淘汰；数据陈旧、样本不足（<252 交易日）、已下架的策略不参与判定。
2026-12-05 依此规则下架「相对强弱动态配比」（年化 0.63%、夏普 0.106 双项垫底，综合名次和 16 最差）。

### 对比基准
- **中证红利指数(000922)** — A股高股息风格基准。注：本站早期把 000922 误标为「中证A500」，实际 **000922 是中证红利**，中证A500 代码为 **000510** 且 2024 年才发布，不可能有 2016 年至今的数据。已保留真实数据并更正名称/文件名（`csi_dividend.json`）。
- **标普500(us.INX)** — 海外基准（偏股混合基金指数885001为Wind独家编制，免费数据源无法获取）

### 指标口径（2026-11-30 统一）
所有展示指标由 `data/strategies/*.json` 的 `nav` 净值序列反算，图线与数字共用同一序列，见 `scripts/metrics_from_nav.py`：
`n = len(nav)-1` 个日收益；年化 `(1+总收益)^(252/n)-1`；夏普 `sqrt(252)·mean(r-rf)/std(r,ddof=1)`（rf=2%/252）；`trading_days = n`（收益样本数），`sample_days = len(nav)`（净值覆盖交易日数）。
`scripts/reconcile_metrics.py` 为幂等修复器，`scripts/audit_data.py --strict` 为一致性校验；日更脚本末尾会自动调用收口。
旧的 `nav/nav[0]` 归一化会丢掉首日收益，导致卡片与曲线终点不一致（曾差 0.08pp），已修正。

## 市场温度计组件（首页首屏）

- **文件**：`market-temperature.css` / `market-temperature.js`（独立 IIFE，零外部依赖，纯内联 SVG）、`data/market_temperature.json`（数据与方法口径）。首页仅增加 1 个 `link`、1 个容器 div、1 个 `script`，类名全部 `temp-` 前缀，与原有策略内容互不干扰。
- **展示**：A股 / 港股 / 美股三张卡片；温度计刻度 0/20/40/60/80/100、五段渐变玻璃管、球泡常满、液柱生长动画与数值滚动；点击卡片展开「十年温度走势」（50° 卖出线 / 30° 买入线），「计算口径」查看方法；桌面 3 列、移动端单列自适应，支持键盘操作与 `prefers-reduced-motion` 降级。
- **计算方法**：`T = (1/N) · Σ percentile_10y(PE_TTM_i) × 100`，分位数**等权**算术平均（非市值加权），须逐标的逐交易日单问（区间批量查询会系统性偏高 15~27 度）。A股为申万 31 个一级行业 + 6 个宽基（中证A500 `000510.SH` / 上证50 / 沪深300 / 中证500 / 创业板指 / 中证1000）共 37 个标的等权，每个交易日以当日为终点滚动取近 10 年 PE(TTM) 历史分位；港股 7 个（含港股通非银 `931024.CSI`，标的池由 2 只逐步扩至 7 只，两端不完全可比）、美股 12 个（按年采样），三者口径不同不宜直接横向比较。参考策略：30° 以下逐步买入（可提高仓位）、50° 以上逐步卖出（不可提高仓位），「开始买入」≠ 直接满仓、「开始卖出」≠ 立刻清仓。标的清单与硬规则依据本地技能 `wj-bogle-market-thermometer`（44 标的定版）。
- ⚠️ **数据说明**：历史观测点（2026-12-01 及之前）为截图逐项转录；「十年温度走势」折线仍是按原图轮廓重建的**示意形态**，`history.mean/ge50/lt30` 为原图十年统计标注、禁止按折线重算；历史转录点不回改、不重取。真实历史采样点另存于 `real_history`，观测点与差分自洽校验结论存于 `observations` / `verification`。美股 12 标的无对应公开数据源，维持转录值 41.58、变化记 0.00。不构成投资建议。
- **数据源与自动更新（2026-12-17 起）**：已移除对 Wind 连接器、本地脚本与人工推送的依赖。数据源为 `config/temperature_source.json` 声明的**公开 HTTP 行情接口**（腾讯财经行情，无需密钥、网站部署后可直接访问），标的池为 37 个 A股 + 7 个港股可公开查询的代理标的（6 宽基指数 + 31 行业/主题 ETF / 7 港股 ETF）。云端 `.github/workflows/daily_update.yml`（cron 交易日 15:30 CST + 手动触发）运行 `scripts/update_daily.py` 时调用 `scripts/sync_temperature.py`：取近十年周收盘序列 → 当日分位 → 等权平均 → 按既有口径**增量**写回 `data/market_temperature.json`（严格校验，取数不齐则保留上次数据），由 `github-actions[bot]` 自动提交，Pages 自动部署。前端 `market-temperature.js` 每 30 分钟自动轮询公开端点（主源 `raw.githubusercontent.com`，同源备源），标签页可见/网络恢复时自动刷新，并提供「刷新数据」按钮手动触发；仅在数据指纹变化时增量重渲染，页面自动同步最新数据。公开行情分位为估值位置的近似刻度，与原 Wind 指数 PE(TTM) 十年分位存在口径差异，已在 `method.source_note` 如实标注。
- **数据核对记录（2026-12-02）**：11/30 快照 A股 48.75 / 港股 23.36 / 美股 41.23 → 12/01 收盘 A股 47.83 / 港股 23.62 / 美股 41.58；十年统计均值 46.39→46.41、40.71→40.50、45.91→45.75，港股 `<30°` 期数 33→34。差分校验：A股 `48.75−0.92=47.83` ✓、港股 `23.36+0.26=23.62` ✓；美股 `41.23+0.02=41.25 ≠ 41.58`（差 0.33°），当日图标注「+0.02°」反推上日应为 41.56°，两者不自洽，已按最新截图转录并在 `verification` 标记待核。

## 价值成长轮动 · 比值信号图（首页）

- **文件**：`ratio-signal.css` / `ratio-signal.js`（独立 IIFE，零依赖，内联 SVG）、`data/value_growth_ratio.json`（1917 个交易日真实比值序列 + 5 次调仓点）。首页增加 1 个 `link`、1 个容器 div、1 个 `script`，类名全部 `rs-` 前缀。
- **展示**：`R = 创业板指(399006) / 中证红利(000922)` 收盘比值；0.62 上轨（红虚线，上穿切中证红利）、0.40 下轨（青绿虚线，下穿切创业板指）、迟滞带填充、5 次调仓标记与「切红利 / 切创业板」标签、当前比值标注；6 个统计块（当前 R、上下轨、距上轨/高于下轨、累计调仓、数据区间）；支持悬停十字线与 tooltip、「全部 / 近 3 年 / 近 1 年」切换、曲线绘制动画、响应式重绘。
- **数据源**：与 `data/strategies/value_growth_rotation_2.json` 同源，来自本地回测 `index_prices.csv`（2019-01-02 ~ 2026-11-27），比值按 6 位 `ROUND_HALF_UP` 量化后与阈值比较。当前 R=0.445676，处于 (0.40, 0.62) 带内保持，持仓创业板指（末次信号日 2026-11-26）。
- ⚠️ 阶段性回测快照，未纳入每日自动更新，非实时行情、非投资建议。

## 数据更新

- **频率**：日频（每个交易日收盘后15:30 CST自动更新）
- **方式**：GitHub Actions定时任务自动拉取行情、更新净值、提交到仓库
- **数据源**：腾讯行情API
- **闸门**：更新末尾内置 `audit_data.py --strict`，一致性不通过则不提交（避免脏数据上线）

## 自动化维护

日常检查、备份、清理、证书到期与告警由 `scripts/maintenance.py` + 两个工作流承担，配置集中在 `maintenance/config.json`。

| 任务 | 频率（北京时间） | 说明 |
|---|---|---|
| 站点维护巡检 | 每日 03:15 | 配置自检 + 健康检查（本地/线上/数据新鲜度/单策略陈旧度）+ 依赖安全 + 证书 |
| 数据备份 / 清理 | 每周一 02:45 | 带 MANIFEST 与 SHA256 的 tar.gz 备份、日志与临时文件清理 |
| 线上存活探测 | 每 6 小时 | 只读探测 17 个线上资源与 Pages 构建状态 |

```bash
python scripts/maintenance.py --task all            # 全量巡检
python scripts/maintenance.py --task health --offline   # 离线检查
python scripts/maintenance.py --task backup         # 备份
python scripts/maintenance.py --restore latest      # 恢复（失败自动回滚）
python scripts/maintenance.py --list-backups        # 列备份
```

Windows 也可双击 `maintenance.cmd`（支持 `health` / `backup` / `cleanup` / `restore` 等参数）。
运行日志在 `logs/`（不入库），状态与 20 次历史在 `data/maintenance/status.json`。
完整清单、频率配置、告警规则与回滚手册见 [`docs/MAINTENANCE.md`](docs/MAINTENANCE.md)。

## 项目结构

```
strategy-website/
├── index.html                  # 网站主页面
├── market-temperature.css      # 市场温度计组件样式
├── market-temperature.js       # 市场温度计组件逻辑（独立 IIFE，零依赖）
├── ratio-signal.css            # 价值成长比值信号图样式
├── ratio-signal.js             # 价值成长比值信号图逻辑（独立 IIFE，零依赖）
├── config/
│   └── temperature_source.json  # 温度计公开数据源 / 端点 / 自动同步参数 / 44 代理标的池
├── data/
│   ├── summary.json            # 策略汇总信息
│   ├── market_temperature.json # 三市场温度(云端公开接口自动同步) / 方法口径 / 十年示意走势 / 真实历史点 / 核对结论
│   ├── value_growth_ratio.json # 创业板指/中证红利比值序列 / 调仓点（回测快照）
│   ├── strategy_registry.json  # 策略状态注册表（在架/下架/原因/复牌条件）
│   ├── validation/
│   │   └── style_index_long_sample.json  # 成长100/价值100 长样本：周频 vs 季频
│   ├── strategies/
│   │   ├── momentum.json       # 动量轮动净值数据
│   │   ├── equal_weight.json   # 等权再平衡净值数据（季频调仓）
│   │   ├── dividend_nasdaq_equal.json  # 红利低波+纳指等权（半年再平衡）
│   │   └── relative_strength.json  # 相对强弱策略净值数据（已下架，数据保留）
│   └── benchmarks/
│       ├── csi_dividend.json   # 中证红利(000922)净值（原名 a500.json，误标已更正）
│       ├── sp500.json          # 标普500净值
│       └── csi500.json         # 中证500净值（历史遗留，当前页面未加载）
├── scripts/
│   ├── backtest.py             # 回测引擎
│   ├── update_daily.py         # 日频更新脚本（末尾调用温度计同步）
│   ├── sync_temperature.py     # 温度计公开数据源云端同步（增量写回 + 严格校验）
│   ├── dividend_nasdaq_equal.py  # 红利低波+纳指等权回测（纯标准库，独立数据源）
│   ├── dividend_nasdaq_daily.py  # 该策略的日更入口
│   ├── probe_sources.py        # 行情源可用性探测（定位 WAF/限流，不写数据）
│   ├── style_index_long_sample.py  # 风格指数长样本验证（周频 vs 季频，不写 strategies）
│   ├── metrics_from_nav.py     # 指标唯一口径
│   ├── reconcile_metrics.py    # 数据一致性收口（幂等）
│   ├── audit_data.py           # 一致性审计（--strict）
│   └── maintenance.py          # 维护入口（巡检/备份/清理/恢复，纯标准库）
├── maintenance/
│   └── config.json             # 维护配置（频率/阈值/保留/通知/已知问题）
├── .github/workflows/
│   ├── daily_update.yml        # 日更定时任务
│   ├── maintenance.yml         # 每日巡检 + 每周备份清理
│   └── healthcheck.yml         # 每 6 小时线上存活探测
├── requirements.txt            # 依赖基线（精确固定）
├── maintenance.cmd             # Windows 本地一键维护
└── README.md
```

## 部署到GitHub Pages

### 1. 创建仓库并推送代码

```bash
git init
git add .
git commit -m "志胜投资策略网站初始化"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

### 2. 启用GitHub Pages

1. 进入仓库 Settings → Pages
2. Source 选择 `Deploy from a branch`
3. Branch 选择 `main`，目录选 `/ (root)`
4. 保存后等待几分钟，网站将可通过 `https://<用户名>.github.io/<仓库名>/` 访问

### 3. 配置GitHub Actions权限

1. 进入仓库 Settings → Actions → General
2. Workflow permissions 选择 `Read and write permissions`
3. 勾选 `Allow GitHub Actions to create and approve pull requests`
4. 保存

### 4. 验证定时任务

- 进入仓库 Actions 页面
- 可手动触发 `日频数据更新` workflow 测试（该工作流同时驱动温度计公开数据源同步）
- 每个交易日15:30 CST将自动执行；前端每 30 分钟自动同步最新数据，也可用「刷新数据」按钮手动触发

## 添加新策略

1. 在 `scripts/backtest.py` 中实现新策略函数
2. 在 `STRATEGY_META`（index.html）中添加策略元信息
3. 运行 `python3 scripts/backtest.py` 生成JSON数据
4. 提交代码，GitHub Pages自动部署

## 技术栈

- **回测引擎**：Python + pandas + numpy
- **数据源**：腾讯行情API（`web.ifzq.gtimg.cn`）
- **前端**：原生HTML + ECharts 5 + CSS变量
- **部署**：GitHub Pages + GitHub Actions

## 风险提示

本站内容仅供个人研究参考，不构成投资建议。过往业绩不代表未来表现。投资有风险，入市需谨慎。
