# 本地 Python 版（核心零依赖，规律挖掘可选加速）

脚本：`marksix_local.py`

> 已合并旧版 Next.js 应用的数据、Marksix6 数据源和历史统计页面；当前仅保留 Python + SQLite 单套系统。

## 环境
- Python 3.10+
- SQLite 3.38+（需启用 JSON1，用于数据库级号码与候选池校验）
- 核心功能不需要 `pip install`
- 可选：`pip install -r requirements.txt` 安装 DuckDB + pandas，用于加速规律挖掘（全量回测约 4× 提速）。未安装时自动回退到纯 Python 实现，结果完全一致。

## 快速开始
在项目根目录执行：

```bash
# 1) 首次导入 Mark_Six.csv 并生成下一期预测
python3 marksix_local.py bootstrap --csv Mark_Six.csv

# 2) 查看当前摘要（最新开奖、待复盘预测、策略统计）
python3 marksix_local.py show

# 3) 当你更新 CSV 后，增量同步 + 复盘 + 生成新预测
python3 marksix_local.py sync --source csv --csv Mark_Six.csv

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
python3 marksix_local.py bootstrap --csv <文件>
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
python3 marksix_local.py backup --output ./backups/marksix.db
python3 marksix_local.py restore --input ./backups/marksix.db --force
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
- `auto`：数据库为空时用 `Mark_Six.csv` 初始化；已有历史后按官方 → 第三方 → Marksix6 回退
- `latest`：优先检查 Marksix6 与官方最新数据；若最新源存在断档，自动回退到 Lottery.hk 最近一年历史，再回退自定义第三方源，最后通过 GitHub 公开数据集兜底，适合持续更新
- 境内网络若无法直连 Marksix6 / 赛马会 / Lottery.hk（TLS 阻断），`latest` 会自动落到 GitHub 数据集；该数据集每日更新，开奖后最多延迟约 1 天入库
- 可用 `--github-dataset-url` 覆盖数据集地址，传空字符串 `--github-dataset-url ""` 可关闭该兜底源
- `watch`：固定使用 `latest` 模式定时轮询，默认每 300 秒检查一次；没有新期时不会重复生成预测
- 默认开启连续性检查：发现期号断档会直接失败并提示缺失期号样例（避免静默漏数据）
- 如你确认数据源不完整但仍想继续更新，可加 `--no-require-continuity`

预测策略引擎：
- `规律挖掘 (pattern_mined_v1)`：从历史数据搜索窗口与权重参数；每 50 期重建一次，缓存随最新开奖期号失效，实时预测与回测使用相同口径。安装 DuckDB 后，180 个候选配置的评分由 DuckDB 批量向量化计算（特征图按 `(期号, 窗口)` 只算一次），未安装时自动回退到纯 Python 循环，两者结果一致。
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
- CSV（字段与 `Mark_Six.csv` 同类格式）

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

**访问时自动同步（默认开启）**：浏览器打开预测/复盘/历史页面时，Web 服务会先尝试按 `latest` 模式拉取最新开奖、复盘并生成下一期预测，然后渲染页面；因此刷新页面即可看到最新数据，无需手动执行 `sync`。为避免频繁刷新反复打网络，同步默认有 300 秒冷却期，且有并发锁保证同时只进行一次同步。数据源暂时不可达时，同步失败只会写入服务日志，页面仍正常展示库中已有数据（降级只读）。首页会显示最近同步与最近检查时间。

如需关闭自动同步或调整冷却时间：

```bash
# 关闭访问时同步（恢复纯只读；数据更新靠 sync / watch）
python3 web_app.py --no-auto-sync

# 自定义冷却时间（秒）
python3 web_app.py --sync-cooldown 60
```

页面本身不提供写操作，预测/复盘只在自动同步成功时由同步流程生成。静态导出（`--export`）不受此开关影响，始终为静态快照。

首页每个策略卡片会同时显示 `6/10/14/20` 四档小型命中率对比条，无需切换参数。
页面已适配窄屏：移动端导航纵向排列，表格可横向滚动，号码池和长文本自动换行。

## GitHub Pages 静态看板

仓库推送（CSV、Python 源码、测试或工作流变更）、每日定时（UTC 01:00 / 北京时间 09:00）或手动触发时，`.github/workflows/pages.yml` 会先编译校验并运行全部测试，再用 `Mark_Six.csv` 构建临时数据库，尝试同步最新开奖，**回测全部期数**，导出静态看板并校验产物（关键页面、`.nojekyll`、相对链接）后发布到 GitHub Pages；同步失败时使用仓库内 CSV 数据继续发布。构建数据库会按 CSV 与源码哈希缓存，命中缓存时只回测新增期号，日常更新明显更快。首次冷构建的全量回测约需十余分钟（DuckDB 加速），job 超时已放宽到 90 分钟。

站点地址：`https://mingjie1348.github.io/marksix/`

> 本地 git origin 与 Pages 发布仓库均为 `https://github.com/mingjie1348/marksix.git`；推送到 `main` 会触发 Pages 工作流更新站点。

本地也可以生成同样的静态站点：

```bash
python3 web_app.py --db ./marksix_local.db --export ./public
```

导出文件包含预测、复盘和历史页面，全部使用相对链接，并带有 `.nojekyll`，可直接部署到任意静态托管。GitHub Pages 首次发布时，工作流会尝试自动启用 Pages；如仓库策略禁止自动启用，请在仓库 `Settings > Pages` 中将来源设为 `GitHub Actions`。

## Docker 与 GitHub Actions 部署

本地容器运行：

```bash
docker build --tag marksix-local .
docker run --rm --name marksix-local \
  --publish 127.0.0.1:8081:8081 \
  --volume marksix-data:/app/data \
  marksix-local
```

首次启动会把 `Mark_Six.csv` 导入持久卷 `/app/data/marksix_local.db`，随后启动只读 Web 看板。
需要同时运行 Web 与每 5 分钟自动更新的 `watch` 时，使用 Compose：

```bash
MARKSIX_IMAGE=marksix-local docker compose up --build --detach
curl --fail http://127.0.0.1:8081/healthz
```

- 默认只绑定 `127.0.0.1:8081`；需要直接对外监听时设置 `MARKSIX_WEB_BIND=0.0.0.0`
- SQLite 保存在名为 `marksix-data` 的 Docker 卷中，镜像升级不会覆盖历史数据
- 容器以非 root 用户运行，启用只读根文件系统、丢弃 Linux capabilities 和 `no-new-privileges`
- `/healthz` 会检查数据库文件与连接，正常返回 `200 {"status":"ok"}`，异常返回 `503`

GitHub Actions 工作流：

- `.github/workflows/ci.yml`：推送或 PR 时执行 Python 编译、全量测试、临时数据库 bootstrap/check、静态导出校验、镜像构建（GitHub Actions 缓存）和容器健康检查；同分支的新推送会取消仍在运行的旧 CI
- `.github/workflows/pages.yml`：推送、每日定时或手动触发时，先跑测试门禁，再构建临时库（按 CSV/源码哈希缓存，首次全量回测、之后仅回测新增期号）、导出并校验静态产物后发布；发布过程不中途取消，避免半完成部署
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

本地数据库、WAL/SHM、缓存和环境变量文件已加入 `.gitignore`，不会随代码推送。

## 数据库
- 默认数据库文件：`marksix_local.db`（脚本所在目录）
- 默认 CSV：`Mark_Six.csv`（脚本所在目录）
- 可通过 `--db`、`--csv` 自定义路径
- Schema 版本：`v2`，首次打开旧库时会在单个事务中迁移并设置 `PRAGMA user_version`
- 旧库升级会保留已有预测记录；缺少新增指标、特别号或候选池的遗留记录不会阻断迁移，但会被 `check` 报告，可执行 `backtest --rebuild` 重建修复
- 数据库级约束会校验期号、日期、号码 JSON、号码范围、预测状态、命中率、候选池、排名唯一性和每个预测最多一个特别号
- `check` 会要求当前 schema 版本，并额外检查每期预测是否完整包含 6 个主号、1 个特别号以及 `6/10/14/20` 四档候选池

例如：
```bash
python3 marksix_local.py --db ./data/local.db show
```

## 备份、恢复与维护
```bash
# 一致性在线备份（包含 WAL 中尚未 checkpoint 的数据）
python3 marksix_local.py backup --output ./backups/marksix-2026-11-30.db

# 校验完整性、外键、schema 版本和业务记录不变量
python3 marksix_local.py check

# 更新查询统计信息；可选压缩数据库文件
python3 marksix_local.py maintain
python3 marksix_local.py maintain --vacuum

# 恢复前必须先停止 web_app.py 和 watch，避免旧连接继续写入
python3 marksix_local.py restore --input ./backups/marksix-2026-11-30.db --force
```

- 备份和恢复都会先写临时文件并执行 `integrity_check` 与 `foreign_key_check`；当前 schema 还会校验 schema 对象和记录，成功后才替换目标
- 恢复 pre-v2 备份时会先在临时副本上迁移到当前 schema，再执行严格记录校验；若遗留预测不完整则拒绝恢复，避免把不合规数据写入正式库
- 默认拒绝覆盖已有备份或数据库；确认需要覆盖时才使用 `--force`
- `restore` 会拒绝恢复高于当前程序支持的 schema 版本
- 替换数据库文件前会清理目标遗留的 `-wal` / `-shm` 侧文件，避免旧 WAL 污染新数据库
- `maintain` 默认执行 `ANALYZE` 和 `PRAGMA optimize`；`--vacuum` 会额外重建数据库文件，执行期间需要足够磁盘空间和独占写入窗口

## 回测与数据安全
- `backtest --rebuild` 使用单事务原子重建；中断或失败会保留旧回测结果。
- 不带 `--rebuild` 的回测每 50 期提交一次，可从已完成进度继续。
- SQLite 默认启用外键与 WAL，预测号码不会成为孤儿记录。
- 写入连接使用 30 秒 busy timeout 与 `synchronous=NORMAL`，在 WAL 下平衡安全性和写入性能。
- `watch` 每轮失败后会回滚该轮未完成事务，避免半成品数据进入后续轮次。
- 对当前 schema 的数据库，`show` 和 Web 页面为只读操作，不会在查看时补写预测或特别号。
- 导入数据会校验期号、日期、六个主号唯一性、号码范围及特别号不重复。
- 期号跨年以实际开奖日期为准：当年最后一期在 12 月 28–31 日开奖时，下一期自动进入下一年 `001` 期；连续性检查允许上一年最后一期直接衔接下一年 `001`，不再按 366 期推算。
- 生成历史期预测时只使用该期之前的数据，避免未来数据泄漏。

## 算法评估（随机基准与 walk-forward 寻优）
- 6/49 随机选 6 个号的理论基准：主号命中率 6/49 = 12.24%（0.7347 个/期）、特别号 1/49 = 2.04%、N 号池 N/49。复盘看板与 `show` 会给出随机基准及每策略的 z 值/判定（8 策略多重比较需 |z| ≥ 2.73 才判显著）。
- 全量 2,603 期 × 8 策略回测：各策略 z 在 -0.30 ~ +1.48 之间，均无显著优于随机的证据；各号池命中率与特别号命中率也落在理论覆盖率上。
- `analyze_adaptive.py` 对 `ADAPTIVE_*` 四个超参做严格样本外网格寻优：权重只用目标期之前的复盘结果，融合用当期各专家预测号码，参数在 TRAIN 段选择、在独立的 OOS 段验证；并用当前参数复现 `coherence_adaptive_v3` 做近似误差校准。
```bash
python3 analyze_adaptive.py --json /tmp/adaptive_grid.json
```
- 结论（72 组参数）：TRAIN 最优组 OOS 平均命中 0.7954（z=+2.18），未达到预设的 z ≥ 2.73 阈值，且与现有自适应策略 OOS 0.7858 的差距小于评估器近似误差（±0.02）。**维持现有算法与超参，不做升级**；后续若有新证据再重新评估。

## 测试
```bash
python3 -m unittest discover -s tests -v
```
