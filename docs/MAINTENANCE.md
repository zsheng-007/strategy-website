# 网站自动化维护机制

> 适用仓库：`zsheng-007/strategy-website`（GitHub Pages 静态站点，无自建服务器）
> 入口脚本：`scripts/maintenance.py`（纯标准库，Python 3.9+，不依赖任何第三方包）
> 统一配置：`maintenance/config.json`

---

## 1. 设计原则

| 原则 | 落地方式 |
|---|---|
| 配置与代码分离 | 所有频率、阈值、保留策略、监控目标都在 `maintenance/config.json`，改配置不用改代码 |
| 只读优先 | 检查类任务不写业务数据；清理任务默认 `--dry-run`，只删"已知模式 + 未被 git 跟踪"的文件 |
| 失败可回退 | 备份带 SHA256 与 JSON 完整性校验；恢复前自动快照；恢复后审计不通过**自动回滚** |
| 不干扰线上 | 维护任务不修改页面与 `data/strategies/*`，只提交一个 `data/maintenance/status.json`；`concurrency` 与日更互不抢占 |
| 告警不疲劳 | 同状态去重（默认 12 小时）；已知问题可登记并降级，到期自动恢复 |
| 零外部依赖 | 维护脚本只用标准库，CI 不必装 pandas 也能跑 |

---

## 2. 维护任务清单

| # | 任务 | 检查/动作 | 默认频率 | 失败后果 | 手动执行 |
|---|---|---|---|---|---|
| 1 | `config` 配置自检 | 必需文件齐备、**工作流 cron 与配置一致**（防漂移）、阈值合理性、通知通道是否配置 | 每日 | 阻断（说明维护机制自身失控） | `--task config` |
| 2 | `health` 健康检查 | ①6 个策略 JSON / 14 个数据 JSON 可解析 ②首页引用的本地资源全在 ③组件挂载点存在 ④前端 JS `node --check` ⑤**复用 `audit_data.py --strict` 一致性闸门** ⑥体积守卫 ⑦数据新鲜度（按交易日计，跳过休市日）⑧**单策略陈旧度**（防某个策略静默停更）⑨17 个线上资源 200 + 内容完整 ⑩线上与本地数据一致 ⑪Pages 构建状态 | 每日 + 每 6 小时 | 阻断 | `--task health` |
| 3 | `deps` 依赖与安全更新 | requirements 是否精确固定、依赖可导入、**OSV 漏洞库比对已装版本**、Python EOL 倒计时、前端 CDN（ECharts）版本比对与 SRI 缺失提示 | 每日 | 不阻断（告警） | `--task deps` |
| 4 | `security` 仓库安全 | 密钥泄露扫描（GitHub PAT/AWS/私钥/Slack/通用 key）、`http://` 混合内容、`.gitignore` 覆盖、工作流最小权限与 action 可变引用、凭据来源 | 每日 | 不阻断（告警） | `--task security` |
| 5 | `cert` 证书与域名 | TLS 剩余天数（21 天警告 / 7 天失败）、RDAP 注册到期（自有域名时启用） | 每日 | 阻断（≤7 天） | `--task cert` |
| 6 | `backup` 数据备份 | 打包 `data/` + 配置 + requirements，附 `MANIFEST.json`（逐文件 SHA256），**重开压缩包逐个解析 JSON 校验**，按保留份数轮转 | 每周一 | 阻断 | `--task backup`、`--list-backups` |
| 7 | `cleanup` 日志与临时清理 | 根目录 `_*.html/_*.png/...`、`__pycache__`、`.maintenance/tmp`、超 30 天日志、超 120 天备份；跳过被 git 跟踪的文件 | 每周一 | 不阻断 | `--task cleanup [--dry-run]` |

`--task all` = `config → health → deps → security → cert`（备份/清理按周单独跑）。

---

## 3. 执行频率（改频率要改两处）

时间统一用 UTC 写 cron，表格里给北京时间。

| 频率项 | 配置键 | cron (UTC) | 北京时间 | 所在工作流 |
|---|---|---|---|---|
| 每日巡检 | `schedule.daily_health` | `15 19 * * *` | 次日 03:15 | `maintenance.yml` |
| 每周备份+清理 | `schedule.weekly_backup` | `45 18 * * 0` | 周一 02:45 | `maintenance.yml` |
| 线上存活探测 | `schedule.uptime_probe` | `0 */6 * * *` | 08/14/20/02 点 | `healthcheck.yml` |
| 数据日更（原有） | `schedule.data_update` | `30 7 * * 1-5` | 交易日 15:30 | `daily_update.yml` |

**改频率的正确做法**：改 `maintenance/config.json` 的 `cron_utc` → 同步改对应工作流的 `cron:` → 跑 `python scripts/maintenance.py --task config`，两条必须一致，否则 `config` 任务会报 `CRON_DRIFT`（这是防止"配置写了每天、实际跑每周"的漂移闸门）。

选择 03:15 / 02:45 是为了避开 15:30 日更与 Pages 构建窗口，不与正常访问争抢。

---

## 4. 文件与配置

### 新增

| 文件 | 作用 |
|---|---|
| `maintenance/config.json` | 全部维护参数（频率、阈值、备份/清理策略、通知、证书目标、已知问题） |
| `scripts/maintenance.py` | 维护入口，8 个子任务 + 恢复/回滚 |
| `.github/workflows/maintenance.yml` | 每日巡检 + 每周备份清理 + 手动触发（`dry_run` 开关） |
| `.github/workflows/healthcheck.yml` | 每 6 小时线上存活探测（只读） |
| `requirements.txt` | 依赖基线（与本地回测验证版本一致） |
| `maintenance.cmd` | Windows 本地一键（可挂到任务计划程序） |
| `docs/MAINTENANCE.md` | 本文档 |
| `data/maintenance/status.json` | 最近状态 + 20 次运行历史 + 备份索引 + 告警指纹（**唯一入库的维护产物**） |

### 修改

| 文件 | 改动 |
|---|---|
| `.gitignore` | 新增 `backups/`、`logs/`、`.maintenance/`、`.pytest_cache/`，维护产物不入库 |
| `README.md` | 新增「自动化维护」章节 |

### status.json 结构

```jsonc
{
  "overall": "OK | WARN | FAIL",
  "updated_at": "2026-12-01 11:20:31+08:00",
  "last_run": { "source": "ci", "tasks": ["config","health",...], "duration_s": 6.2,
                "counts": {"OK":27,"WARN":7,"FAIL":0,"SKIP":2}, "python": "3.12.8" },
  "tasks": { "health": { "status": "WARN", "checks": 12, "failed": [], "warned": ["..."] } },
  "history": [ { "at": "...", "overall": "WARN", "source": "ci", "statuses": {...} } ],
  "backups": [ { "name": "data-20261201-111826.tar.gz", "bytes": 82536, "sha256": "...", "at": "..." } ],
  "last_alert": { "sig": "…", "at": "…", "severity": "FAIL" }
}
```

---

## 5. 运行日志

| 位置 | 内容 | 保留 |
|---|---|---|
| `logs/maintenance-YYYYMMDD.log` | 每次运行完整输出（已脱敏：PAT / Bearer / SHA 自动打码） | 30 天（`cleanup` 自动删） |
| Actions → 运行 → Artifacts → `maintenance-logs-N` | 同上，CI 侧留存 | 30 天 |
| Actions → 运行 → Summary | 通过/警告/失败统计表 + 需关注项 | 跟随运行记录 |
| `data/maintenance/status.json` → `history` | 最近 20 次状态轨迹，可直接看"什么时候开始坏的" | 永久（自动截断） |

本地随时看：

```bash
python scripts/maintenance.py --task all          # 全量巡检
python scripts/maintenance.py --task health --offline   # 不联网，只查本地
tail -n 50 logs/maintenance-$(date +%Y%m%d).log
```

---

## 6. 失败通知

1. **仓库 Secrets 设置**（Settings → Secrets and variables → Actions）：
   - `NOTIFY_WEBHOOK`：企业微信 / 钉钉 / 飞书机器人地址（与日更通知共用，已配可跳过）
   - `NOTIFY_SECRET`：钉钉加签密钥（企业微信/飞书不用）
2. **通知规则**（`config.notify`）：
   - `FAIL` 必发；`WARN` 默认不发（避免噪音，可在 `notify_on` 里加 `"WARN"` 开启）
   - 从 WARN/FAIL 回到 OK 发一次 `RECOVERED`
   - 同状态 + 同失败集合在 `dedupe_minutes`（默认 720 分钟）内不重复
   - 手动 `--weekly` 或周一备份任务发周报
3. **未配置 webhook 时**：退化为 Actions 注解（`::error::`/`::warning::`）+ 日志 + 工作流失败邮件，功能不缺失，只是没人被 @。
4. 工作流失败本身也会触发 GitHub 默认的失败通知邮件。

---

## 7. 安全回滚手册

### 场景 A：数据坏了（JSON 被写坏、指标错乱）

```bash
python scripts/maintenance.py --list-backups          # 看有哪些备份
python scripts/maintenance.py --restore latest        # 恢复最近一份
python scripts/maintenance.py --restore data-20261201 # 按名称前缀恢复
```

执行过程：**生成 pre-restore 快照 → 按快照真还原（多出来的文件一并删除）→ 跑 `audit_data.py --strict` → 不通过则用快照自动回滚**。退出码 0=成功，2=已回滚。

### 场景 B：日更把坏数据提交上线了

维护机制不改日更逻辑，日更是"审计不通过就不提交"（`update_daily.py` 内置闸门）。若仍有坏提交上线：

```bash
git log --oneline -10                       # 找到日更提交（📊 日频数据更新 …）
git revert <commit>                         # 反向提交，保留历史
git push origin main
```

然后本地 `--restore` 到上一个好备份，确认 `python scripts/audit_data.py --strict` 输出 `问题 0` 再提交。

### 场景 C：维护机制自身改坏了

维护相关文件全部由 git 管理：

```bash
git revert <维护提交>        # 回退脚本/工作流/配置
```

`backups/`、`logs/` 不入库，回退不会影响已有备份。

### 应急：暂停维护任务

GitHub Actions 页面 → 对应工作流 → `···` → Disable workflow；或注释掉 `cron:` 后推送。不影响网站访问（静态托管，无守护进程）。

---

## 8. 已知问题抑制（避免告警疲劳）

```jsonc
"known_issues": [
  { "match": "health/STRATEGY_STALE", "reason": "…待修原因…",
    "until": "2026-12-15", "level": "WARN" }
]
```

- 命中即把该检查降到 `level`，消息尾部标注「已知问题，抑制至 …」
- `until` 到期后**自动恢复原级别**，不需要人工记得删
- 只降级、不隐藏：状态文件与日志里一直可见

---

## 9. 本次验证结果（2026-12-01 实测）

| 验证项 | 命令 | 结果 |
|---|---|---|
| 配置自检 | `--task config` | 6 通过 / 1 警告（仅"未配置 NOTIFY_WEBHOOK"） |
| cron 一致性 | 同上 | 3 个维护工作流 cron 与配置完全一致 |
| 健康检查（离线） | `--task health --offline` | 9 通过 / 2 警告 / 0 失败 |
| 健康检查（含线上） | `--task health` | 17 个线上资源全部 200；Pages built；线上/本地数据末日一致 |
| 一致性闸门 | 内嵌 `audit_data.py --strict` | 通过项 30 ｜ 警告 0 ｜ 问题 0 |
| 依赖检查 | `--task deps` | 3 个依赖已固定；OSV 无已知漏洞；Python 3.13 距 EOL 1065 天 |
| 安全自查 | `--task security` | 扫描 40 个文件，无硬编码凭据；无混合内容；`http://` 0 处 |
| 证书 | `--task cert` | `zsheng-007.github.io` TLS 到期 2026-12-29（剩余 28 天，Let's Encrypt） |
| 备份 | `--task backup` | 18 文件 / 源 515.8KB → 包 80.6KB，JSON 完整性校验通过 |
| 恢复 | `--restore latest`（先故意写坏 summary.json） | 还原 16 文件 → 审计通过 → 数据修复 |
| **自动回滚** | `--restore` 一个含无效策略的坏备份 | 审计不通过 → 自动回滚 → 多余文件被清除 → 审计恢复 30/0/0 |
| 清理 | `--task cleanup --dry-run` / 实跑 | 正确识别并清理 4 项 / 207KB；被 git 跟踪的文件被跳过 |
| 全量 | `--task all` | 27 通过 / 7 警告 / 0 失败 / 2 跳过，总状态 WARN |

---

## 10. 巡检发现、待处理项

| 级别 | 问题 | 建议 |
|---|---|---|
| 高 | `multi_asset`（多元配置）净值停在 **2026-10-19**，已 30 个交易日未更新；日更日志显示"仅拿到 4 只 ETF（需≥5）" | 排查跨境 ETF 数据源（大概率某个代码停牌/退市/接口变更），修复前页面该策略应标注"数据陈旧" |
| 中 | 首页 ECharts 走 jsdelivr CDN 且**未加 SRI**，CDN 被篡改无法拦截 | 加 `integrity="sha384-..." crossorigin="anonymous"`；或下载到仓库本地托管（可彻底去掉外部依赖） |
| 中 | ECharts 引用 5.5.0，npm 最新 6.1.0 | 6.x 有破坏性变更，升级需回归验证图表；不急于跟 |
| 低 | 未配置 `NOTIFY_WEBHOOK` | 配企业微信机器人，失败才能第一时间收到 |
| 低 | CI 仍 `pip install pandas numpy requests`（未用 requirements.txt） | 令牌具备 `Workflows: write` 后改为 `pip install -r requirements.txt`，依赖才真正锁死 |

---

## 11. 合规与边界

- 维护机制只做"检查 / 备份 / 清理 / 报警"，**不改策略逻辑、不改净值数据、不生成任何投资建议**
- 站点全部内容仍为研究教育用途，不构成投资建议；回测不等于实盘
- 备份与日志含公开数据，不含用户隐私；凭据只从环境变量或本机凭据文件读取，脚本内无硬编码

---

## 12. 上线状态与当前阻塞

| 项 | 状态 | 说明 |
|---|---|---|
| `scripts/maintenance.py`、`maintenance/config.json`、`requirements.txt`、`docs/`、`README.md`、`maintenance.cmd`、`.gitignore`、`data/maintenance/status.json` | ✅ 已上线 | 远端 `main` 已包含上述全部维护文件（自 `948e041` 起），Pages 已构建，站点内容未变动 |
| `.github/workflows/maintenance.yml`、`healthcheck.yml` | ⚠️ 待推送 | 提交 `aa3d0e2` 已在本地，**push 被 GitHub 403 拒绝：token 缺 `Workflows: Read and write`** |
| 本地定时巡检 | ✅ 已生效 | WorkBuddy 定时任务「站点维护巡检（每日 09:00）」，不依赖 GitHub 权限 |

### 解除阻塞（二选一）

1. **补权限（推荐）**：GitHub → Settings → Developer settings → Fine-grained tokens → 当前 token →
   `Repository permissions` 里把 **Workflows** 改为 `Read and write` → 保存；
   然后双击工作区根目录的 `push_to_github.cmd`（或让我来推），两个工作流即生效。
2. **不补权限**：保持现状，靠本地定时任务巡检；`config` 任务会持续提示"该频率尚未生效"。

> 说明：GitHub 对 `.github/workflows/**` 的写入单独鉴权，仅有 `Contents: write` 也会被拒（实测 `POST /git/trees` 返回 403 `Resource not accessible by personal access token`）。这不是网络问题，直连 `github.com` / `api.github.com` 均 200。

