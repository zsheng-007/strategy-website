# 志胜投资策略网站

个人投资策略研究展示平台，聚焦A股ETF量化策略。

## 当前策略（7 个）

| 策略 | 逻辑 | 调仓频率 | 回测起点 | 数据是否日更 |
|---|---|---|---|---|
| 动量轮动 | 过去4周动量最强的ETF满仓持有 | 周频（每周五） | 2025-08-28 | 是 |
| 等权再平衡 | 50/50等权配置，定期再平衡 | 周频（每周五） | 2025-08-28 | 是 |
| 相对强弱动态配比 | 按动量强弱动态分配权重(20%-80%) | 周频（每周五） | 2025-08-28 | 是 |
| 价值成长轮动策略2 | 创业板指/中证红利比值：上穿0.62持红利、下穿0.40持创业板，带内保持 | 日频信号 / T+1 生效 | 2019-01-02 | 否（静态快照） |
| 行业轮动3.0（三象限分域） | 轮动速度 × 集中度三象限分域，月频持有6只等权，高集中象限叠加拥挤度筛选 | 月频（月末信号、次月首日成交） | 2021-06-01 | 是 |
| 无行业ETF轮动（小白兔） | 28只跨资产ETF，25日回归斜率×R² 打分 + 五层风控 | 信号触发 | 2024-10-15 | 是（近期曾停更） |
| 多元配置（风险平价） | 全球ETF+商品+债券，风险平价权重 | 月频再平衡 | 2025-11-13 | 是（近期曾停更） |

> 各策略回测起点不同（受标的成立时间与信号预热期限制），页面已标注；净值对比图中不同起点的曲线不可直接比较绝对水平。

### 行业轮动3.0 的实现说明（重要）

`scripts/industry_rotation_v2.py` 依据中金公司《行业轮动系列（6）：轮动速度×集中度三象限分域的行业轮动3.0模型》（报告 2026-11-09）的框架重写：

- **照搬研报**：三象限分域口径、轮动速度（相邻两月月频排名变动→12月滚动均值→5年滚动均值阈值）、集中度（成交额前三占比+收益平移非负后前三占比→各取5年滚动分位→等权→3月MA→过去60月80%分位）、6只等权、月频调仓、月末信号次月首日成交、单边千分之一、拥挤度≥0.95剔除。
- **公开数据降级**：标的池改为 12 只行业/宽基 ETF（研报为 30 个中信一级行业）；因子改为量价代理（研报为 146 个月频个股因子）；5年/60月窗口以「扩展窗口、最短24个月」近似；高频拥挤度/真实换手率数据不可得，交易结构大类降级为单指标。
- **不引用研报业绩**：脚本与页面均不展示研报的年化超额/IR，页面只展示本站自身回测结果，并显式标注「近似实现，非研报原模型」。
- **纯标准库实现**：不依赖 pandas/numpy/requests，本地与 GitHub Actions 均可直接运行。

### 对比基准
- **中证红利指数(000922)** — A股高股息风格基准。注：本站早期把 000922 误标为「中证A500」，实际 **000922 是中证红利**，中证A500 代码为 **000510** 且 2024 年才发布，不可能有 2016 年至今的数据。已保留真实数据并更正名称/文件名（`csi_dividend.json`）。
- **标普500(us.INX)** — 海外基准（偏股混合基金指数885001为Wind独家编制，免费数据源无法获取）

### 指标口径（2026-11-30 统一）
所有展示指标由 `data/strategies/*.json` 的 `nav` 净值序列反算，图线与数字共用同一序列，见 `scripts/metrics_from_nav.py`：
`n = len(nav)-1` 个日收益；年化 `(1+总收益)^(252/n)-1`；夏普 `sqrt(252)·mean(r-rf)/std(r,ddof=1)`（rf=2%/252）；`trading_days = n`（收益样本数），`sample_days = len(nav)`（净值覆盖交易日数）。
`scripts/reconcile_metrics.py` 为幂等修复器，`scripts/audit_data.py --strict` 为一致性校验；日更脚本末尾会自动调用收口。
旧的 `nav/nav[0]` 归一化会丢掉首日收益，导致卡片与曲线终点不一致（行业轮动3.0 曾差 0.08pp），已修正。

## 数据更新

- **频率**：日频（每个交易日收盘后15:30 CST自动更新）
- **方式**：GitHub Actions定时任务自动拉取行情、更新净值、提交到仓库
- **数据源**：腾讯行情API

## 项目结构

```
strategy-website/
├── index.html                  # 网站主页面
├── data/
│   ├── summary.json            # 策略汇总信息
│   ├── strategies/
│   │   ├── momentum.json       # 动量轮动净值数据
│   │   ├── equal_weight.json   # 等权再平衡净值数据
│   │   └── relative_strength.json  # 相对强弱策略净值数据
│   └── benchmarks/
│       ├── csi_dividend.json   # 中证红利(000922)净值（原名 a500.json，误标已更正）
│       ├── sp500.json          # 标普500净值
│       └── csi500.json         # 中证500净值（历史遗留，当前页面未加载）
├── scripts/
│   ├── backtest.py             # 回测引擎
│   ├── update_daily.py         # 日频更新脚本
│   ├── metrics_from_nav.py     # 指标唯一口径
│   ├── reconcile_metrics.py    # 数据一致性收口（幂等）
│   └── audit_data.py           # 一致性审计（--strict）
├── .github/workflows/
│   └── daily_update.yml        # GitHub Actions定时任务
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
- 可手动触发 `日频数据更新` workflow 测试
- 每个交易日15:30 CST将自动执行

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
