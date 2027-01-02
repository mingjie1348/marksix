# 本地 Python 版（Parquet 存储 + DuckDB 直读）

代码结构（分层）：

- `marksix/`：`constants`（常量）、`domain`（期号/日期/记录校验）、`queries`（存储读写与查询）、`sources`（在线源抓取与解析）、`strategies`（特征/策略/规律挖掘）、`diagnostics`（统计与诊断）、`services`（同步/预测/复盘/回测/事务边界）、`cli`（命令行入口）、`analysis`（验证脚本的公开 API）
- `marksix_local.py`：向后兼容门面，保留全部历史命令与符号（内部转发到 `marksix.*` 对应模块）
- `marksix_db.py`：Parquet 存储层（`DatabaseConnection` 协议、写锁 + 版本化快照发布、批量写入）
- `web_app.py`：Web 服务（`create_app()` 工厂、`AppConfig`/`AppState`、后台 `SyncWorker`）
- `analyze_*.py`：只读验证脚本，统一通过 `marksix.analysis` 与分层公开接口取数，不直接依赖旧单体或私有函数

> 全部 5 张表以 Parquet 文件存放在 `parquet_data/`，DuckDB 通过 `read_parquet` 直接读取；提交时把变更表原子回写为 Parquet。不再使用单文件 `.duckdb`、CSV 兜底/回滚、旧 SQLite 文件或静态 HTML 导出。

## 环境
- Python 3.10+
- `pip install -r requirements.txt` 安装 DuckDB（Parquet 查询与计算引擎）和 pandas（规律挖掘加速）
- 规则挖掘在 DuckDB 内向量化加速并按（期号, 窗口）/（期号, 候选配置）跨期缓存；约 3/4 的（期号, 候选配置）由 SQL 快路径直接产出命中，约束边界样本回退到精确 Python 选择；回测写入按事务批量提交（801 期全量回测本机实测约 16s）

## 快速开始
在项目根目录执行：

```bash
# 1) 首次从在线数据源导入历史并生成下一期预测
python3 marksix_local.py bootstrap

# 2) 查看当前摘要（最新开奖、待复盘预测、策略统计）
python3 marksix_local.py show

# 3) 增量同步 + 复盘 + 生成新预测
python3 marksix_local.py sync --source latest

# 4) 快捷更新官方数据
python3 marksix_local.py --update

# 5) 指定第三方数据源（官方失败时可切换）
python3 marksix_local.py --update --source third_party --third-party-url "https://example.com/marksix.json"

# 6) 多第三方回退（可重复传参）
python3 marksix_local.py --update --source auto \\
  --third-party-url "https://source-a.example/marksix.json" \\
  --third-party-url "https://source-b.example/marksix.csv"

# 7) Lottolyzer 分页抓取页数（默认 60 页）
python3 marksix_local.py --update --source auto --third-party-max-pages 60

# 8) 使用 Marksix6 最新一期数据
python3 marksix_local.py sync --source marksix6

# 9) 最新优先：Marksix6/官方取最新，连续性不足时自动回退历史源
python3 marksix_local.py sync --source latest

# 10) 每 5 分钟检查一次最新数据，发现新期后自动复盘、预测并补跑回测
python3 marksix_local.py watch --interval 300 --with-backtest
```

说明：预测结果为 `6+1`（6 个主号 + 1 个特别号），复盘会单独统计特别号命中率。
`show` 命令会输出“6+1推荐单”格式，便于直接复制。
`6/10/14/20` 档位的“主号命中率”统一为 `命中主号数 / 6`，不是候选池覆盖率；评估候选池时应同时参考随机基线 `k/49`。

## 命令说明
```bash
python3 marksix_local.py bootstrap
python3 marksix_local.py sync --source official
python3 marksix_local.py sync --source third_party --third-party-url "<第三方URL>"
python3 marksix_local.py sync --source marksix6
python3 marksix_local.py sync --source latest
python3 marksix_local.py sync --source csv --csv <文件>
python3 marksix_local.py sync --source auto --with-backtest
python3 marksix_local.py watch --interval 300 --with-backtest
python3 marksix_local.py watch --once
python3 marksix_local.py --updata --source auto --third-party-url "<第三方URL1>" --third-party-url "<第三方URL2>"
python3 marksix_local.py backtest --rebuild
python3 marksix_local.py backtest --rebuild --remine --progress-every 50
python3 marksix_local.py mine
python3 marksix_local.py predict [--issue 26/023]
python3 marksix_local.py review [--issue 26/022]
python3 marksix_local.py show
python3 marksix_local.py backup --output ./backups/marksix-parquet.zip
python3 marksix_local.py restore --input ./backups/marksix-parquet.zip --force
python3 marksix_local.py verify-predictions [--issue 27/001]
python3 marksix_local.py check
python3 marksix_local.py maintain [--vacuum]
```

官方源默认地址：
`https://bet.hkjc.com/contentserver/jcbw/cmc/last30draw.json`

Marksix6 源默认地址：
`https://api3.marksix6.net/lottery_api.php?type=hk`

Lottery.hk 历史源默认地址：
`https://lottery.hk/en/mark-six/results/`

GitHub 公开数据集默认地址（境内网络可用）：
`https://api.github.com/repos/marksixdata/marksix-draws-dataset/contents/data/hkjc.csv`

数据源规则：
- `auto`：空库 bootstrap 优先 GitHub 全量历史数据集（避免被"仅当年"来源限制覆盖范围），非空库按官方 → 第三方 → Marksix6 回退
- `github`：显式导入 GitHub 公开数据集全量历史（当前覆盖 2020-01-02 至 2026-12-27 共 821 期），适合补历史/重建库
- `latest`：优先检查 Marksix6 与官方最新数据；若最新源存在断档，自动回退到 Lottery.hk 最近一年历史，再回退自定义第三方源，最后通过 GitHub 公开数据集兜底，适合持续更新
- 境内网络若无法直连 Marksix6 / 赛马会 / Lottery.hk（TLS 阻断），`latest` 会自动落到 GitHub 数据集；该数据集每日更新，开奖后最多延迟约 1 天入库
- 数据源健康现状（2027-01-01 实测，可用 `python3 marksix_local.py audit-issues --probe-sources` 复查）：官方 JSON 与默认 Lottolyzer 分页 URL 均返回 404（仅保留解析器兼容，回退链自动跳过）；Marksix6 仅返回滞后的 `26/133` 一条（只可作交叉校验）；Lottery.hk 仅覆盖 2026 当年；**唯一多年度全量源是 GitHub 数据集**
- 可用 `--github-dataset-url` 覆盖数据集地址，传空字符串 `--github-dataset-url ""` 可关闭该兜底源
- GitHub API 匿名请求限流为 60 次/小时且 CI 共享出口 IP，容易返回 403；设置 `GITHUB_TOKEN`（或 `GH_TOKEN`）环境变量后会自动带 `Authorization` 请求头（Pages 工作流已内置该令牌），限流提高到 5000 次/小时
- `watch`：固定使用 `latest` 模式定时轮询，默认每 300 秒检查一次；没有新期时不会重复生成预测
- 默认开启连续性检查：发现期号断档会直接失败并提示缺失期号样例（避免静默漏数据）
- 如你确认数据源不完整但仍想继续更新，可加 `--no-require-continuity`

预测策略引擎：
- `规律挖掘 (pattern_mined_v1)`：从历史数据搜索窗口与权重参数；每 50 期重建一次，缓存随最新开奖期号失效，实时预测与回测使用相同口径；仅在样本外增益显著且跨折稳定时采纳，否则标注「默认配置，挖掘未采纳」，并从集成投票成员中按配置哈希去重，避免与 `balanced_v1` 双计。安装 DuckDB 后，180 个候选配置的评分由 DuckDB 批量向量化计算（特征图按 `(期号, 窗口)` 只算一次），未安装时自动回退到纯 Python 循环，两者结果一致。
- 特别号无独立预测模型，理论命中率 `1/49≈2.04%`；展示的特别号仅为按主号评分顺位的参考号，归一化分数不代表中奖概率。
- 自适应性能权重在复盘样本不足 30 期时未启用（仅一致性权重），此时策略标签显示为「性能权重未启用」，避免误称完整自适应。
- `集成投票 (ensemble_v2)`：融合热号/冷号/动量/组合/规律挖掘的排名投票
- `一致性自适应集成 (coherence_adaptive_v3)`：基于近 120 期样本外表现、指数衰减、经验贝叶斯收缩、策略排名一致性和权重下限，动态融合组合/热号/冷号/动量策略；只使用目标期之前的复盘数据
- `自适应元集成 (ensemble_v3)`：把一致性自适应集成作为第六个专家，与热号/冷号/动量/组合/规律挖掘一起进行排名投票；旧 `ensemble_v2` 保持原口径，便于历史比较
- 可手动重挖掘：`python3 marksix_local.py mine`
- 回测建议重建：`python3 marksix_local.py backtest --rebuild --remine`
- 长回测建议加进度输出：`python3 marksix_local.py backtest --rebuild --remine --progress-every 50`
- V3 覆盖池：每个策略同时输出 `6/10/14/20` 候选池并统计对应命中率
- 评估时同时参考随机基线：主号 6 码期望命中率为 `6/49`，候选池 `k` 码的覆盖率期望为 `k/49`；短期领先可能只是随机波动，六合彩独立开奖下任何算法都不能保证提高中奖概率

第三方源格式支持：
- JSON（常见字段：`issueNo/drawNo`、`date/drawDate`、`n1..n6`、`specialNumber`）
- CSV（字段为 `issue_no,date,1,2,3,4,5,6,special`，例如 GitHub 公开数据集的 `hkjc.csv`）

内置第三方与历史源：
- Lottery.hk（最近一年完整开奖，用于断档补齐）：`https://lottery.hk/en/mark-six/results/`
- Lottolyzer（旧版分页回退）：`https://lottolyzer.com/history/hong-kong/mark-six/page/1/per-page/50/summary-view`
- GitHub 公开数据集（境内兜底，每日更新）：`marksixdata/marksix-draws-dataset` 的 `data/hkjc.csv`，经 GitHub Contents API 读取并 base64 解码，7 位期号自动转为 `YY/NNN`

## 本地 Web 页面
```bash
python3 web_app.py --host 127.0.0.1 --port 8081
```
打开浏览器访问：
- `http://127.0.0.1:8081/`（预测看板，始终展示最新开奖期；URL 里携带的旧 `issue` 参数会被忽略，避免书签/旧链接把页面固定在过期期号）
- `http://127.0.0.1:8081/issue?issue=26/022`（预测看板查看指定历史期；首页"选择开奖期数"下拉框提交到此路由）
- `http://127.0.0.1:8081/review`（复盘总览）
- `http://127.0.0.1:8081/review?issue=26/022`（按期查看预测与准确率）
- `http://127.0.0.1:8081/history`（历史开奖分页与特别号统计）
- `http://127.0.0.1:8081/assessment`（外部特征可行性评估报告，位于导航"历史开奖"之后）
- `http://127.0.0.1:8081/api/freshness`（数据新鲜度 JSON：状态、判定理由、期号年龄与后台监控快照）

**访问时自动同步（默认开启）**：浏览器打开预测/复盘/历史页面时，Web 服务会先尝试按 `latest` 模式拉取最新开奖、复盘并生成下一期预测，然后渲染页面；因此刷新页面即可看到最新数据，无需手动执行 `sync`。为避免频繁刷新反复打网络，同步默认有 300 秒冷却期，且有并发锁保证同时只进行一次同步。数据源暂时不可达时，同步失败只会写入服务日志，页面仍正常展示库中已有数据（降级只读）。首页会显示最近同步与最近检查时间。

**同步失败处理**：每个写事务在 `commit()` 时执行不变量审计，审计失败或在线同步异常会回滚当前事务并保留库中已有数据，页面降级只读展示，不会因网络故障倒退期号。

**数据新鲜度检测（默认开启）**：`assess_freshness()` 是纯读判定，每次首页渲染与后台检测都会重算，不依赖缓存状态。两个独立信号——最新开奖已过日历化截止时间（`draw_overdue`：按最近一期星期推算下一常规开奖日（周二/周四/周五/周六/周日模态间隔）+ 2 天宽限；年末停开期（12-27 及之后）顺延至次年 1 月 2 日新赛季首期 + 2 天宽限（1 月 4 日截止）；判定不会早于旧的固定 4 天下限）、上次同步/检查距今超过 24 小时（`check_overdue` 或 `no_check_signal`）——任一命中即判 `stale`；无开奖数据为 `unknown`，否则 `fresh`。`/api/freshness` 返回 `expected_next_draw_date` 与 `overdue_due_date` 便于监控定位。首页「数据更新」行会显示状态徽标（数据新鲜 / 待更新 / 暂无数据）与判定理由、距最近开奖天数。

Web 服务另有一个后台守护线程，启动即检测一次、之后每 600 秒检测一次，**不依赖页面访问**：判定为 `stale` 时会触发一次受冷却期约束的在线同步（与访问触发共用同一并发锁），因此长时间无人访问也能保持数据新鲜。检测结果写入 `freshness_status/checked_at/reason/latest_issue` 状态，可通过 `/api/freshness` 只读端点（含监控线程 `checks`、`sync_triggered`、`running` 快照）或 `python3 marksix_local.py freshness --strict` 供外部监控使用；`--strict` 在 `stale`/`unknown` 时返回非零。

**期号完整性审计（`audit-issues`）**：`python3 marksix_local.py audit-issues [--sql-limit N] [--probe-sources]` 对整个 `draws` 表做期号级审计并输出 JSON：期号格式（`YY/NNN`）、年份前缀与开奖日期一致、期号严格递增、开奖日期非递减、年度连续性（`001..N` 无缺号）、重复期号、**重复开奖日期**、号码合法性（6 个不重复主号∈[1,49]、特别号合法且不重复）、主号升序规范化计数，外加严格 SQL 行不变量审计（`--probe-sources` 时附带全部远程源健康探测）。发现异常时命令以非零退出，可直接接入 CI/定时巡检；异常属"告警级"，不影响同步写事务（commit 的硬审计只拦截致命错误）。已知的 2 组源数据重复日期（21/050 与 21/051 同为 2021-06-27、21/073 与 21/074 同为 2021-08-28）会持续被报告，待权威源核实后修正。

如需关闭自动同步、调整冷却时间或调整检测周期：

```bash
# 关闭访问时同步（恢复纯只读；数据更新靠 sync / watch）
python3 web_app.py --no-auto-sync

# 自定义冷却时间（秒）
python3 web_app.py --sync-cooldown 60

# 关闭后台检测（首页状态徽标仍按每次渲染实时判定）
python3 web_app.py --no-freshness-monitor

# 自定义后台检测周期（秒）
python3 web_app.py --freshness-interval 300
```

```bash
# 兼容旧行为：在请求线程内联同步（默认已改为后台 SyncWorker 排队执行）
python3 web_app.py --sync-inline
```

`--no-auto-sync` 时后台线程仍做本地检测，但不会发起网络同步。页面触发的同步默认交给后台 `SyncWorker` 排队执行，不阻塞页面渲染，`/api/freshness` 会附带 `sync_worker` 快照；`docker-compose.yml` 中 `web` 服务显式关闭了 `--no-auto-sync --no-freshness-monitor`，由 `watch` 作为唯一后台写者。

页面本身不提供写操作，预测/复盘只在自动同步成功时由同步流程生成。

首页每个策略卡片会同时显示 `6/10/14/20` 四档小型命中率对比条，无需切换参数。
「本期回测结果」的策略卡片**按命中率动态排序**：服务端默认以 6 号池命中率降序输出（无命中率数据的待开奖卡片垫底），卡片标题前显示名次徽标；页面上的「排序依据」下拉可切换到 10/14/20 号池命中率，方向按钮可在「高 → 低 / 低 → 高」之间切换，重排后名次与状态提示同步更新。排序逻辑内联在页面脚本中，静态导出与 Web 模式一致，且尊重 `prefers-reduced-motion`。
页面已适配窄屏：移动端导航纵向排列，表格可横向滚动，号码池和长文本自动换行。

### 设计令牌与合规色

`design_tokens.css` 是样式的**令牌唯一真源**（三层：Primitive → Semantic → Component，含兼容别名、深色主题预备与 reduced-motion）。`web_app.py` 通过 `_load_design_tokens()` 读取并以内联**后加载覆盖**方式注入 `<style>`：24 个兼容别名接管 `_BASE_CSS` 的内联 `:root`，`render_assessment()` 以 `__DESIGN_TOKENS_CSS__` 占位符把同一份令牌层注入 `assessment.html`（8 个同名变量接管报告页 `:root`）。四个站点页面共用唯一真源；模板文件缺失时返回空串，各自旧 `:root` 自动兜底，页面仍完整可用。规范全文见 `DESIGN_SYSTEM.md`。

两批合规色替换已完成：首批修看板 KPI tone 数值色、`.badge-teal` / `.badge-amber`、命中号/命中池；第二批修深色报告页 `.tag-green`（原 2.84:1 不达标）、红/琥珀标签、10–11px 阈值标注、KPI 警示值，改用 `*-text` / `*-soft` 合规档。`.muted` 系列 12px 说明文字由 `--muted → --color-text-muted → --ink-500` 别名链自动修复。**设计约束**：原始状态色（如 `--teal`、`--amber`、`--red`、`--green`）仅作 `*-fill` 图形/填充角色，禁止用于文字；二者不可混用。报告页保留「深色 Hero + 浅色正文」混合结构，未套用 `data-theme="dark"`。

**第三批（组件层字面量收敛）已完成**：`_BASE_CSS` 与报告页组件规则中 `:root` 兜底块之外的全部 hex / rgba 字面量收敛为 Component 令牌，新增 80 个 Primitive 原子与 129 个 `--fx-*` 组合/单值令牌；原有 `--header-bg` / `--kpi-bg` / `--ball-*` / `--brand-gradient` 等组件令牌被实际启用。展开 `var()` 后看板 131 个、报告 122 个色值与改前逐项一致，合规链不变，属规范化收尾。设计系统现有 442 个自定义属性定义（`:root` 内 409）。

`show` / 看板复测数据与落地进度见 `DESIGN_SYSTEM.md` 第 9 节；后续可选事项为报告页布局尺寸令牌化与深色主题正式启用。

## 云端静态看板（Parquet + DuckDB 链路）

云端三个 workflow 已与本地统一为 Parquet 存储 + DuckDB 直读：
- `ci.yml`：编译 + 全量测试 + `actions/cache` 恢复 `parquet_data/`（缓存未命中时 `bootstrap --source auto`）+ `check` + 静态产物校验 + 镜像构建与健康检查。
- `pages.yml`：`actions/cache` 增量恢复 `parquet_data/`（`marksix-parquet-v1-*`），在线同步 + 增量回测 + `check`，以 `MAX(issue_no)` 与 `_db_revision` 判定是否有新数据，仅在新数据或代码推送时通过 `.github/scripts/export_pages.py` 生成展示用静态 HTML 并发布到 Pages。同步失败时保留缓存库、不回退到 CSV。
- `deploy.yml`：同样复用缓存库做测试门禁，SSH 部署容器通过持久卷 `/app/data/parquet_data` 与 `watch` 服务持续同步。
- cron-job.org `poll-draw` 仍触发 `repository_dispatch(poll-draw)` → `pages.yml`；链路已与新代码兼容。

`export_pages.py` 只读取 `parquet_data/` 并把 `web_app.py` 的页面渲染为相对链接静态文件，是纯展示产物，不引入 CSV 数据存储。

站点地址：`https://mingjie1348.github.io/marksix/`

## Docker 与 GitHub Actions 部署

本地容器运行：

```bash
docker build --tag marksix-local .
docker run --rm --name marksix-local \
  --publish 127.0.0.1:8081:8081 \
  --volume marksix-data:/app/data \
  marksix-local
```

首次启动会在持久卷中创建 `/app/data/parquet_data` 并从在线数据源导入历史，随后启动 Web 看板。
需要同时运行 Web 与每 5 分钟自动更新的 `watch` 时，使用 Compose：

```bash
MARKSIX_IMAGE=marksix-local docker compose up --build --detach
curl --fail http://127.0.0.1:8081/healthz
```

- 默认只绑定 `127.0.0.1:8081`；需要直接对外监听时设置 `MARKSIX_WEB_BIND=0.0.0.0`
- Parquet 目录保存在名为 `marksix-data` 的 Docker 卷中（`/app/data/parquet_data`），镜像升级不会覆盖历史数据；写入通过 `.write.lock` 文件锁与提交前修订号校验串行化，`web`/`watch` 并发也不会互相覆盖
- 容器以非 root 用户运行，启用只读根文件系统、丢弃 Linux capabilities 和 `no-new-privileges`
- `/healthz` 会检查 Parquet 目录与 DuckDB 连接，正常返回 `200 {"status":"ok"}`，异常返回 `503`；`/api/freshness` 返回当前新鲜度判定，即使 `stale` 也是 200（属状态信息而非健康故障）

GitHub Actions 工作流：

- `.github/workflows/ci.yml`：推送/PR 时执行 Python 编译、全量测试、缓存库 `check`、静态产物校验与容器健康检查；三个 workflow 共用 `marksix-parquet-v1-*` 缓存前缀
- `.github/workflows/deploy.yml`：`main` 推送或手动触发时构建镜像到 GHCR，并通过 SSH 更新服务器上的 Compose 服务；未配置 SSH Secrets 时会跳过远程部署而不是失败。默认只构建 `linux/amd64` 以加快发布，需要 arm64 时设置仓库变量 `MARKSIX_PLATFORMS`
- 生产部署使用 GitHub `production` Environment，建议开启 Required reviewers，避免未经审批自动上线

部署服务器需要 Docker Engine 与 Compose v2，并能访问 GHCR。请在仓库 Actions Secrets 中配置：

| Secret | 说明 |
| --- | --- |
| `SSH_HOST` | 部署服务器地址 |
| `SSH_PORT` | SSH 端口，默认 `22` |
| `SSH_USER` | SSH 用户，需要可执行 Docker |
| `SSH_PRIVATE_KEY` | 部署专用 SSH 私钥 |
| `SSH_KNOWN_HOSTS` | 服务器 SSH host key；非默认端口需使用 `[host]:port` 格式 |
| `DEPLOY_PATH` | 服务器上存放 `docker-compose.yml` 的目录 |
| `GHCR_USERNAME` | GHCR 用户名，拉取私有镜像时使用 |
| `GHCR_TOKEN` | 具有 `read:packages` 权限的 PAT，拉取私有镜像时使用 |

如果 GHCR 包设为公开，或服务器已预先登录 GHCR，可省略 `GHCR_USERNAME` / `GHCR_TOKEN`。

仓库 Variables（`Settings > Secrets and variables > Actions > Variables`）：

| Variable | 说明 |
| --- | --- |
| `MARKSIX_PLATFORMS` | Docker 构建平台，默认 `linux/amd64`；需要多架构时设为 `linux/amd64,linux/arm64`（会启用 QEMU，构建明显变慢） |

Parquet 数据目录（`parquet_data/`）、缓存和环境变量文件已加入 `.gitignore`，不会随代码推送。

## 数据库
- 唯一主存储：Parquet 目录 `parquet_data/`（脚本所在目录，可在 `--db` 中覆盖，已加入 `.gitignore`）；每张表对应一个 `<表名>.parquet`，另有 `manifest.json` 记录 schema 版本、修订号与各表行数/字节数
- DuckDB 直接读取 Parquet：`connect_db()` 以内存 DuckDB 建立连接，通过 `INSERT INTO <table> BY NAME SELECT * FROM read_parquet(...)` 载入 5 张表；`conn.read_parquet(table)` 可随时直接查询磁盘上的 Parquet 文件
- Schema 版本：`v2`（保存在 `model_state` 的 `_schema_version` 键与 `manifest.json`，可通过 `PRAGMA user_version` 读取）
- 表：`draws`、`prediction_runs`、`prediction_picks`、`prediction_pools`、`model_state`
- Python 写层：`from marksix_db import DuckDBDatabase, connect_db`；`DuckDBDatabase(db_path)` 兼容 `sqlite3.Connection` 的 `execute / executemany / executescript / commit / rollback / close`、上下文管理器与 `lastrowid / rowcount`，并保留 `PRAGMA user_version / journal_mode / foreign_keys / table_info / integrity_check / foreign_key_check` 等兼容语义（`journal_mode` 返回 `parquet`）
- 写事务先执行宽松不变量审计（期号/号码范围与唯一性、特别号不与主号重复、pick 不成为孤儿、每个 run 最多 6 主号 + 1 特别号、候选池长度与去重正确），通过后才 `COMMIT`，把变更表用 `COPY (...) TO <tmp>.parquet (FORMAT PARQUET, COMPRESSION ZSTD)` 原子替换回写，并刷新 `manifest.json`；失败则回滚并抛出 `DuckDBAuditError`

例如：
```bash
python3 marksix_local.py --db ./parquet_data show
```

## 缓存层
- 持久化分析缓存：`model_state` 中的 `mined_strategy_config_v2`（规律挖掘配置与 walk-forward 诊断），按最新开奖期号失效。
- 页面诊断缓存：`web_app.PAGE_DIAGNOSTICS_CACHE` 在进程内缓存 `/review` 的全部确定性诊断，以 `model_state._db_revision` 为唯一失效键；`DuckDBDatabase.commit()` 只在实际写入时递增该值，因此同步、复盘或仅改 `model_state` 都会原子失效缓存，且跨进程一致。
- 同步节流：`AutoSyncManager` 按数据库路径分别限流（默认 300s），失败同样节流；`FreshnessMonitor` 默认每 600s 检查，仅在新鲜度结论变化时写库。
- 不引入 Redis 或额外缓存层：Parquet 目录即唯一数据源，无需额外失效通道。

## 维护
```bash
# 校验数据库完整性、schema 版本和严格业务记录不变量
python3 marksix_local.py check

# 校验并提交（无改动时为空操作）；--vacuum 用 ZSTD 重写全部 Parquet 文件
python3 marksix_local.py maintain
python3 marksix_local.py maintain --vacuum
```

`check` 会报告 `storage: "parquet"` 与存储目录信息（路径、字节数、各表行数）；`maintain --vacuum` 重写全部 Parquet 文件并刷新 `manifest.json`。

## 回测与数据安全
- `backtest --rebuild` 使用单事务原子重建；中断或失败会保留旧回测结果。
- 不带 `--rebuild` 的回测每 50 期提交一次，可从已完成进度继续。
- 每次提交在 DuckDB 事务中完成并审计，通过后把变更表以临时文件 + `os.replace` 原子回写为 Parquet；审计失败或进程中断都会回滚内存事务，不会留下半成品数据。
- 提交审计拒绝孤儿 picks/pools（无对应预测记录）、非法号码、重复选号、指标不一致等数据。
- `watch` 每轮失败后会回滚该轮未完成事务，避免半成品数据进入后续轮次。
- `show` 和 Web 页面为只读操作，不会在查看时补写预测或特别号。
- 导入数据会校验期号、日期、六个主号唯一性、号码范围及特别号不重复。
- 期号跨年以实际开奖日期为准：当年最后一期在 12 月 27–31 日开奖时，下一期自动进入下一年 `001` 期（如 `26/137` / 2026-12-27 → `27/001` / 2027-01-02）；具体休市安排以马会公告为准，导入新开奖后自动纠偏。重新生成预测会清理已被跨年替代的过期 PENDING 期，`generate_predictions()` 与 `verify-predictions` 均按该期号执行；连续性检查允许上一年最后一期直接衔接下一年 `001`，不再按 366 期推算。
- 生成历史期预测时只使用该期之前的数据，避免未来数据泄漏。

## 算法评估（随机基准与 walk-forward 寻优）
- 6/49 随机选 6 个号的理论基准：主号命中率 6/49 = 12.24%（0.7347 个/期）、特别号 1/49 = 2.04%、N 号池 N/49。复盘看板与 `show` 会给出随机基准及每策略的 z 值/判定（8 策略多重比较需 |z| ≥ 2.73 才判显著）。
- 历史 2,603 期 × 8 策略回测（旧 2,6xx 期口径，已废弃，仅作历史留档）：各策略 z 在 -0.30 ~ +1.48 之间，均无显著优于随机的证据；各号池命中率与特别号命中率也落在理论覆盖率上。当前真实库为 821 期，以 `show` / `/review` 的实时输出为准。
- `analyze_adaptive.py` 对 `ADAPTIVE_*` 四个超参做严格样本外网格寻优：权重只用目标期之前的复盘 `hit_rate`（与生产 `_adaptive_performance_history` 同口径），融合用当期各专家全 49 号 percentile rank map（无前视），参数在 TRAIN 段选择、在独立的 OOS 段验证；并用当前参数复现 `coherence_adaptive_v3` 做配对 TOST 校准（每段 ≥30 配对期、±0.02 命中/期、97.5% Student-t CI、生产 30 期冷启动门槛）。TRAIN 与 OOS 均使用保守的 72 组检验族门槛 z ≥ 3.39，OOS 仅确认、不参与选参。
```bash
python3 analyze_adaptive.py --json /tmp/adaptive_grid.json
```
- **当前 821 期口径的校准前置条件**：真实库仅 8 条 PENDING（27/001）、0 条 REVIEWED，无法直接校准；默认分段 `[200,572)` / `[572,821)` 会输出 `calibration unavailable / grid not identifiable` 与 `VERDICT: SKIPPED`。需先对副本执行 `backtest --rebuild` 生成完整复盘：
```bash
cp -r parquet_data /tmp/marksix_cal
python3 marksix_local.py --db /tmp/marksix_cal backtest --rebuild
python3 analyze_adaptive.py --db /tmp/marksix_cal --warmup 200 --train 550 --json /tmp/adaptive_grid.json
```
- 801 期完整回测副本（6,408 条 REVIEWED，TRAIN `[200,550)` / OOS `[550,821)`）实测：配对校准通过（TRAIN 差 -0.0029，97.5% CI [-0.0093,+0.0036]、TOST90 [-0.0076,+0.0019]；OOS 差 0.0000）；TRAIN 最优组 `window=60, decay=0.98, prior=50, beta=0.0` 的 OOS 配对增益 -0.0031（z=-0.87）；真实自适应策略 OOS 0.8450（z=+2.39，精确超几何方差）。**维持现有算法与超参，不做升级**。历史「TRAIN 最优组 OOS 0.7954（z=+2.18）vs 现有 0.7858」对应旧稀疏 picks 评估器与 2,6xx 期库，已不可复现，仅作历史留档。

### 精确零假设的蒙特卡洛诊断
旧版 `strategy_significance()` 曾将每期命中近似为 6 次独立 Bernoulli(6/49)，方差 0.6447；真实零假设是超几何分布 `Hypergeometric(N=49, K=6, n=6)`，方差 `n*(K/N)*(1-K/N)*(N-n)/(N-1) = 0.5776`，旧近似的 z 值系统性偏低约 5.6%（修正系数 `sqrt(48/43) = 1.0565`）。现已统一为精确超几何方差 `NULL_HIT_VARIANCE`，生产与全部 `analyze_*.py` 共享同一口径。

```bash
python3 marksix_local.py mc --runs 10000 --seed 42
# 或随 show 一起输出：python3 marksix_local.py show --mc --mc-runs 10000
```

`mc_null_diagnostics()` 用 numpy 对精确超几何零假设抽样（每个策略每 replicate 独立模拟一个等长期数的随机赛季），输出精确 z、单/双侧经验 p 值、Max-T 族错误率（FWER）校正 p 值与 95% 经验门槛、Holm-Bonferroni 校正 p 值；无 numpy 时自动回退解析正态尾 + Bonferroni 门槛。只读、不改 schema、固定 seed 可复现（默认 10,000 次约 14 秒，最小 100 次）。

真实库实测（2613 期 × 8 策略，10,000 次抽样）：Max-T 门槛 |z| ≥ 2.72，与既有 Bonferroni 2.73 一致；最强的冷号回补 z 从 +1.52 修正为 +1.60，单侧 p=0.0569、FWER p=0.6017、Holm p=0.4552，8 个策略仍全部「与随机无异」。

### 候选池与单注资金方差 MC 诊断
`mc` 命令默认一次输出三块诊断，也可用 `--only {all,null,pools,bankroll}` 单独运行：

```bash
python3 marksix_local.py mc --runs 10000 --seed 42
python3 marksix_local.py mc --only bankroll --season-draws 260 --jackpot 8000000 --strategy cold_rebound_v1
```

- **候选池覆盖**（`mc_pool_diagnostics()`）：固定 k 码池覆盖的开奖主号数严格服从 `Hypergeometric(49, k, 6)`，期望 `6k/49`。对比 6/10/14/20 四档的实测均值、P(≥1/2/3) 与精确分布/逐期 MC 抽样，并单列特别号 1/49 检验。真实库 20,904 条复盘实测：四档 z = +1.71 / +0.85 / +0.39 / +0.53，特别号 z=-1.40，全部与随机无异。
- **单注资金方差**（`mc_bankroll_diagnostics()`）：按 HK$10 单式 6+1 建模，四至七奖采用中国香港赛马会固定派彩 9,600 / 640 / 320 / 40 港元（15:2:8 比例），头奖/二奖/三奖为彩池制，头奖以可调参考值 `--jackpot`（默认 HK$8,000,000，不含多宝累积）代入，仅用于分布与方差结构对比，**不代表真实期望收益**。
- 为避免头奖 1/13,983,816 的极端厚尾让少量抽样均值剧烈抖动，采用**分层估计**：常规奖级（2–7 奖）用多元超几何精确联合抽样（主号命中、特别号是否落在主号中）做 MC，头奖贡献用精确解析给出。输出单注精确期望/方差、头奖方差占比、季节 ROI 分位数与亏损概率，并可回放固定参照票或 `--strategy` 指定策略的实际 6+1 投注与零假设对比。
- 真实库实测（每季 260 期、10,000 次抽样）：单注精确期望派彩 HK$2.5999、标准差 HK$2,142.56，头奖占单注方差 **99.70%**；常规奖级理论 ROI -79.72%、季节标准差 72.94%，MC 为 -80.60% / 67.62%，亏损概率 99.14%；固定参照票 2,633 期实际 ROI -71.44%（z=+0.36，p=0.1004），冷号回补 2,613 期 ROI -83.47%（z=-0.16，p=0.3413）。

### 贝叶斯诊断
`bayes` 命令提供三块闭式贝叶斯分析（只用 `math.lgamma` 与正态共轭，零新依赖、只读、不改 `SCHEMA_VERSION=2`）：

```bash
python3 marksix_local.py bayes
python3 marksix_local.py bayes --only shrinkage --prior-sd 0.02
python3 marksix_local.py show --bayes
```

- **均匀性模型比较**（`bayes_uniformity_diagnostics()`）：`M_biased: p ~ Dirichlet(α,…,α)` 对 `M_uniform: p_i = 1/49` 的 Dirichlet-Multinomial 边际似然比（按球独立近似，等先验）。真实库 2,633 期：主号 log BF = -116.90（均匀优势 5.87e+50:1，后验 P(M_biased|D)=1.7e-51）、特别号 log BF = -77.09（3.01e+33:1）；后验最高/最低号码概率 2.246% / 1.805%（均匀 2.041%），与 χ² 均匀性检验（主号 p=0.342、特别号 p=0.540）一致。
- **策略超额命中收缩**（`bayes_strategy_shrinkage()`）：怀疑先验 `d ~ N(0, prior_sd²)`（默认 0.02 个/期）+ 精确超几何似然，给出后验均值、95% 可信区间、P(超额>0) 与 Savage-Dickey `BF01`。真实库最强的冷号回补观测超额 +0.0238 收缩为 +0.0153，95% CrI [-0.0080, +0.0387] 含 0、BF01=0.73；8 个策略全部「后验与零超额相容」，最强 P(超额>0)=0.9008 的 Bonferroni 族上界仍为 0.7939。
- **决策论效用**（`bayes_decision_diagnostics()`）：CARA `U(w) = -exp(-γw)` 下每注确定性等价 `CE = μ - γσ²/2`，`μ` 与 `σ²` 取 `_exact_prize_moments()` 的精确矩。参考头奖 HK$800 万下 μ = -7.4001 HKD/注、σ = 2,142.56，γ=0 时 CE=-7.4001、γ=1e-5 时 CE=-30.3528，风险中性盈亏平衡头奖约 HK$1.11 亿；对任意 γ≥0 最优投注数均为 **0**。头奖口径与 `mc_bankroll_diagnostics()` 一致（6 主号触发参考头奖，不含多宝累积）。

### 复盘页面的 MC 与贝叶斯诊断
`/review`（复盘看板）在「随机基准与显著性检验」之后展示三张诊断卡片：精确零假设与多重比较 MC（精确 z、旧 z、单侧/FWER/Holm p、Max-T 经验门槛）、贝叶斯模型比较与策略收缩（均匀性 log BF、后验均值、95% CrI、P(超额>0)、BF01 与族上界）、候选池覆盖与资金方差/决策论（四档池与特别号、净期望、头奖方差占比、常规奖级亏损概率、确定性等价与盈亏平衡头奖）。

`web_app._review_diagnostics()` 统一缓存 `/review` 的全部确定性诊断（MC/贝叶斯、策略显著性、规律挖掘、组合/元集成、结构/冷热/动量/热度/投票，其中页面级 MC 为 1,000 次抽样）。缓存键为 `_db_revision`：每次 `DuckDBDatabase.commit()` 在提交事务内递增 `model_state._db_revision`，因此任何已提交写入（包括只改 `model_state`）都会原子失效缓存，跨进程一致，无需扫描多表或依赖快照清单。计算在锁外进行（双检锁），冷启动不阻塞并发读。真实库（2,635 期）实测 `/review` 冷渲染约 7.2s、热渲染约 0.09s（改造前热渲染约 4.0s）。需要 10,000 次全精度结果时仍使用 `python3 marksix_local.py mc` / `bayes`。

### 规律挖掘的严谨化改造
`mine_pattern_config_from_rows()` 本质是超参网格搜索（180 组窗口/权重组合，在最近 500 期按主号命中挑 argmax），不是发现新规律。诊断（TRAIN [1300,1800) 选参、OOS [1800,2300) 验证）显示：TRAIN 最优配置在 OOS 仅 16.7 百分位、TRAIN 与 OOS 分数相关 -0.482、默认配置反而位于 OOS 90.6 百分位，且每 50 期 refit 的最优窗口在 120→120→80→40→160 间漂移 —— 原选参机制在放大噪声。

据此改造（**目标是抑制过拟合，不是提高命中率**）：
- 默认配置纳入候选集，使"什么都不做"可被选择；`special_bonus` 归零（特别号 1/49 不可预测，原先 0.10 的奖励等于奖励运气）。
- 候选打分改为多折矩阵；`_select_mined_config()` 做 3 折 walk-forward 验证：每个验证折只用之前的折选参，在该折上测相对默认配置的增益，**需平均增益 > 0 且 z ≥ 2.73** 才允许采用挖掘配置，否则回退默认配置。
- 缓存键升为 `mined_strategy_config_v2` 并持久化诊断；`show` 与复盘看板新增"规律挖掘诊断"（折数、候选数、评估期数、选中/默认命中率、样本外增益、z 值、判定）。

真实库实测（2631 期、3 折、181 候选）：样本外平均增益 **+0.0090、z=+0.60**，判定"无样本外证据，回退默认配置"，即不采用挖掘配置。若未来出现稳定信号，同一门槛会自动允许采用。

### 组合策略集成增益诊断
`ensemble_v2`/`ensemble_v3` 用等权重 Borda 投票融合 5 个专家，`coherence_adaptive_v3` 用 performance+coherence 加权。诊断发现：成员间存在高度相关（hot~balanced r=+0.717、hot~coherence r=+0.676、balanced~coherence r=+0.670），等权重投票对高相关专家重复计票、稀释多样性——全量 2611 期里 ensemble_v2 命中 0.7419，反而低于成员专家均值 0.7433。

`analyze_ensemble.py` 做严格 walk-forward：用当期 5 个专家 score_map 的相关性算去相关权重（无前视），同一期配对比较去相关加权与等权重的命中数，温度在 TRAIN 选、OOS 验证。
```bash
python3 analyze_ensemble.py --json /tmp/ensemble.json
```
结论：TRAIN 最优方案（softmax T=0.1，gain +0.0060）在 OOS 反转为 **gain −0.0027、配对 z=−0.45**，6 种方案在样本外全部为负或零增益。**无样本外证据，维持等权重投票，不改融合算法**。

`show` 与复盘看板新增"组合策略集成增益诊断"：逐期配对比较各组合策略与成员均值的命中数（配对消除每期难度差异，需 |z| ≥ 2.73 才判显著）。真实库实测三个组合策略相对成员均值 z = +0.04 / +0.32 / +1.04，均"与成员均值无异"。这是一套可复现的门槛机制，未来若出现显著集成增益会被检测出来。

### 自适应元集成的第 6 专家增益验证
`ensemble_v3`（自适应元集成）= 5 专家集成 `ensemble_v2` 之上把 `coherence_adaptive_v3` 作为第 6 个投票者；核心假设是"多一个自适应专家能提升命中"。`analyze_meta.py` 用 2611 期真实复盘数据（两者在生成时同步评分，无前视）做两项逐期配对检验（消除每期难度，配对 z ≥ 2.73 才判显著）：

- **第 6 专家增益为零**：v3 vs v2，TRAIN 配对 z=+0.93、OOS 配对 z=**+0.15**（gain +0.0002）；OOS 绝对命中 v2=0.7715 / v3=0.7725，几乎重合。
- **自适应专家本身无优势**：`coherence_adaptive_v3` vs 其 4 个基础专家均值，TRAIN z=+0.10、OOS z=+1.42，未达门槛。

结论：**第 6 个自适应专家未带来样本外增益，维持当前元集成结构**。`show` 与复盘看板新增"自适应元集成诊断"（逐期配对比较 v3/v2 与自适应专家/基础均值）；完整 TRAIN/OOS 检验由 `analyze_meta.py` 复现。

```bash
python3 analyze_meta.py --json /tmp/meta.json
```

### 一致性自适应集成的结构验证
`coherence_adaptive_v3` 的权重 = performance + coherence，融合公式 `score = mean − 0.15×variance + 0.05×consensus`。`analyze_coherence.py` 用当期各专家全 49 号 percentile rank map 重建一致性（无前视，不再使用旧版稀疏 picks 近似），与生产 `generate_adaptive_strategy` 同口径；同样受配对 TOST 校准与 30 期冷启动门槛约束，并复用性能权重缓存。TRAIN / OOS 分段默认按 60% 自动取值，显式参数保持历史行为。

**当前 821 期口径**（真实库 0 REVIEWED → `VERDICT: SKIPPED`；在完整回测副本上执行 `python3 analyze_coherence.py --db /tmp/marksix_cal --warmup 200 --train 550`）：
- **校准**：评估器 TRAIN 0.7857 vs 真实 0.7886（配对差 -0.0029，97.5% CI [-0.0093,+0.0036]），OOS 0.8450 vs 真实 0.8450（差 0.0000），`calibration_ok=True`。
- **coherence 方向**：当前"从众"OOS 0.8450（z=+2.39）；`diverse` 与 `uniform` 的 OOS 均为 0.8413（配对 z=-0.20 / -0.24），未通过门槛。
- **融合系数**：`mean_only(+0.00v,+0.00c)` 与 `reversed(-0.15v,-0.05c)` 的 OOS 0.8598 高于当前 0.8450（配对 z=+1.16 / +0.69，未达门槛），即**「当前在 7 个变体里 OOS 最高」的历史结论已反转**；因不显著，维持现状的结论不变。

历史 2,631 期稀疏 picks 评估器结论（已废弃，仅作留档）：从众方向 OOS 0.8002（z=+2.35）、反转成多样性 0.7750（配对 z=−2.00）；当前 `−0.15v+0.05c` 在 7 个变体里 OOS 最高；评估器 OOS z=+2.35、真实 +2.01，约 +0.34 乐观偏差。按精确超几何方差折算后历史 z 约 +2.48 / +2.12，仍不显著。

结论：**无样本外证据支持改动结构，维持现状**。`show` 与复盘看板新增"一致性自适应结构诊断"（当期 picks 重建、无前视），展示 coherence 实际奖励哪些专家；样本外方向/系数检验由 `analyze_coherence.py` 复现。

```bash
python3 analyze_coherence.py --json /tmp/coherence.json
```

### 冷号回补的核心假设验证
`cold_rebound_v1` = `_apply_weight_config(window=80, w_freq=0, w_omit=0.7, w_mom=0.3)`，核心假设是"遗漏越久越可能回补"。`analyze_cold.py` 直接检验这个根基（无前视）：每期用之前 80 期算遗漏，把中奖号按冷度排名（0=最冷、48=最热），随机期望排名 24。

- **核心假设被证伪**：中奖号平均遗漏排名 TRAIN 23.75（z=−0.73）、OOS 24.22（**z=+0.45，反而略偏热**），与随机无异。"冷号回补"是赌徒谬误。
- **配置网格 TRAIN/OOS 反转**：当前 `w80_o0.7_m0.3` TRAIN z=+1.45 → OOS z=+0.52；OOS 最高的 `w80_o0.3_m0.7`（偏动量）TRAIN 反而最差 z=−0.89、配对 z 仅 +0.91；所有变体配对 z 最大 +1.04，远低于 2.73 门槛。全是噪声漂移。

结论：**问题不在参数，而在"冷号回补"信号本身不存在，维持当前算法**。`show` 与复盘看板新增"冷号回补假设诊断"（中奖号遗漏排名 vs 随机期望，无前视）；完整网格检验由 `analyze_cold.py` 复现。

```bash
python3 analyze_cold.py --json /tmp/cold.json
```

### 近期动量的核心假设验证
`momentum_v1` = `_apply_weight_config(window=80, w_freq=0.1, w_omit=0, w_mom=0.9)`，核心假设是"近期开出的号码更可能再开出"（热手效应）。`analyze_momentum.py` 用与冷号回补镜像的框架直接检验这个根基（无前视）：每期用之前 80 期算动量（近期加权 `1/(1+i)`），把中奖号按热度排名（0=最热、48=最冷），随机期望排名 24；若动量信号存在，中奖号应显著偏热（负 z）。

- **核心假设不成立**：中奖号平均动量排名 TRAIN 24.25（z=+0.72）、OOS 23.77（**z=−0.49**），与随机无异，远未达 |z| ≥ 2.73 门槛。
- **配置网格全为噪声**：当前 `w80_f0.1_m0.9` TRAIN z=−1.07 → OOS z=+1.95；所有变体 OOS 配对增益最大仅 +0.0095、配对 z 最大 +0.48，远低于 2.73 门槛。纯动量 `w_mom=1.0` 反而更差（OOS 配对 z=−1.54）。

结论：**近期动量信号不存在，问题不在参数，维持当前算法**。`show` 与复盘看板新增"近期动量假设诊断"（中奖号动量排名 vs 随机期望，无前视）；完整网格检验由 `analyze_momentum.py` 复现。

```bash
python3 analyze_momentum.py --json /tmp/momentum.json
```

### 热号的核心假设验证
`hot_v1` = `_apply_weight_config(window=80, w_freq=0.8, w_omit=0, w_mom=0.2)`，核心假设是"窗口内出现越频繁的号码越易再开出"。`analyze_hot.py` 用与动量/冷号镜像的框架检验（无前视）：每期用之前 80 期算窗口内**等权频率**（区别于动量的时间衰减加权 `1/(1+i)`），把中奖号按频率排名（0=最热、48=最冷），随机期望排名 24；若热号信号存在，中奖号应显著偏热（负 z）。

- **核心假设不成立**：中奖号平均频率排名 TRAIN 24.02（z=+0.06）、OOS 23.73（**z=−0.55**），与随机无异，远未达 |z| ≥ 2.73 门槛。
- **配置网格全为负增益**：所有候选配置的 OOS 配对增益均为负——纯频率 `w_freq=1.0` 配对 z=−0.34、偏动量 `w_mom=0.8` 配对 z=−0.85、加长窗口 `w120` 配对 z=−2.84（显著更差）。当前 `w80_f0.8_m0.2` 已是网格中最优。

结论：**热号信号不存在，问题不在参数，当前配置已是最优，维持当前算法**。`show` 与复盘看板新增"热号假设诊断"（中奖号频率排名 vs 随机期望，无前视）；完整网格检验由 `analyze_hot.py` 复现。

```bash
python3 analyze_hot.py --json /tmp/hot.json
```

### 集成投票聚合规则的验证
`ensemble_v2`/`ensemble_v3` 的融合分两步：成员**等权重**（`analyze_ensemble.py` 已验证去相关加权在样本外无增益）、再把各成员排序用 **Borda 全排名**（`49-rank`，含尾部陪跑票）聚合成投票。本轮验证的是第二步——**聚合规则本身**：Top-K 截断、排名倒数、分数均值是否优于当前 Borda？`analyze_vote.py` 用同一套成员分数图（无前视），TRAIN 选方案、OOS 配对检验。

- **TRAIN 选出的替代在 OOS 反转**：TRAIN 最佳 reciprocal（gain +0.0010，z=+0.23）在 OOS 变成 gain **−0.0002、z=−0.07**；Top15 的 OOS 增益虽达 +0.0057，但配对 z=+1.98 未达 2.73 门槛，且这是 OOS 事后观察、非 TRAIN 选定。
- **全部规则无显著增益**：所有候选 TRAIN 配对 z ≤ 0.23，OOS 最高 z=+1.98，远低于门槛；各规则命中率差异在 ±0.006 量级，属噪声。

结论：**投票聚合规则已是局部最优，无样本外证据支持改动，维持 Borda 全排名等权重投票**。`show` 与复盘看板新增"集成投票聚合诊断"（逐期配对比较各规则 vs 当前，需 |z| ≥ 2.73）；完整 TRAIN/OOS 检验由 `analyze_vote.py` 复现。

```bash
python3 analyze_vote.py --json /tmp/vote.json
```

### 引入外部特征的可行性评估
前面 8 轮优化全部回退到随机基准，因此本轮不再调参，而是评估"是否存在可被外部特征利用的真实信号"。`analyze_features.py`（只读）用 2631 期真实开奖做卡方检验，并做 Bonferroni 校正：

- **7 类外部/日历特征全部不显著**：主号/特别号边际均匀性 p=0.33/0.52；星期×号码 p=0.18、月份×号码 p=0.88、期号尾数×号码 p=0.79、开奖间隔×号码结构 p=0.16/0.86。唯一"显著"的 `position × number`（p<0.00001）是排序产生的算术恒真伪信号，不可用于预测。
- **物理偏倚假说被证伪**：前后半段号码频率相关 r=−0.076（持久偏倚应 >0）；三个开奖机时代各自均匀、代际同质 p=0.97；观测最大单号偏离仅 10.2%。
- **功效分析**：当前样本对单号 10% 偏倚的检测功效仅 0.07、30% 才达 0.76——数据既未显示偏倚，也几乎没有 detection 中等偏倚的能力；可靠检测 10% 偏倚需数十万期。
- **调研**：六合彩四套球轮换+盲抽+X光检查+全程直播；历史上机械作弊均需物理接触球/机器，无六合彩经查实的机械操纵先例；投注额/奖池只影响期望值与分奖人数，不预测号码。

结论：**不存在可被外部特征利用的信号，这是 I(X;Z)=0 的信息论必然，不是数据或模型问题**。可行的方向只有期望值择时与避免分奖（需外部数据、且不提高中奖率），以及把项目定位为开奖公平性审计工具。

完整可视化报告见 `assessment.html`（项目根目录的静态模板，导航"历史开奖"之后新增"评估报告"入口）。在线 Web 服务访问 `/assessment`，静态导出会生成 `assessment.html`；四个页面导航互通。报告模板中的导航链接为占位符，由 `render_assessment()` 按静态/Web 模式替换，改动报告内容只需编辑 `assessment.html`。

```bash
python3 analyze_features.py --json /tmp/features.json
```

## 测试
```bash
python3 -m unittest discover -s tests -v
```
