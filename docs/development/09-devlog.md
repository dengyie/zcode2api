# 09 — 阶段开发日志（Devlog）

> 本文件按**倒序**记录项目各主要开发/维护阶段的改动内容、边界决策、验证证据与遗留技术债，供后续开发接力与回归追溯。

---

## 阶段 2026-12-05 · `v2.7.95 → v2.7.96` 周末套餐断领根修：远程求解卸载 + 整点对齐/加密复查 + touch 语言对齐

- **提交锚点**：`af8f9ad`（`v2.7.95` 文档收口）→ 本阶段（`v2.7.96`）。
- **触发问题**：2026-12-04（周五）19:00 开领的 `zcode-v3-start-plan-1204`「ZCODE WEEKEND BUILD」（GLM-5.4 100M tokens，先到先得）hub 池 34 号全部没领到；本机官方客户端 4.1.2 于 19:55:46 领到。
- **排查结论**（非 IP / 非请求头）：① 当天 hub 出口 00:30–22:12 全天断（割接后 TP 绑定缺失），每轮领取前 `check_and_sync` 把 billing 版本抬到 4.1.2 又被断链探针误判回滚（2.7.94 已修）；② 22:33 恢复后 22:34 首轮有效查询全池「无投放」= 名额已空；③ 迁 `google-vps-next` 后本机 Chromium 求解恒超 240s 被 SIGKILL（12-05 00:04–00:17：ashquince42 两次领取 × 两次求解全灭，且被当「IP 信誉型失败」误换出口两次）——此后即便看得见投放也领不了。A/B（新号真实 JWT × hub 出口 / mihomo / 本机直连 × 头语言 × curl / 官方 Node 栈 × device_mid）全空，而历史同形状 11-21、11-27/28 均领到 → 排除 IP / 头 / TLS 因素。
- **范围边界**：用户 2026-12-05 明确授权四项整改（「我完全认同你去开发吧」），**突破上一阶段「Non-CAPTCHA Maintenance Scope Boundary」的仅限** `app/captcha.py` 远程分支、`captcha_node/solver_server.py`（新文件）与求解机部署；`app/egress_pool.py` 探针、前端 captcha SDK 代码未动。

### 1. 本阶段核心改动清单

#### A. 验证码求解卸载到 tebi 求解机（`APP_VERSION = "2.7.96"`）
1. **`captcha_node/solver_server.py`（新增，stdlib only）**：`GET /health`（免鉴权）+ `POST /solve`（Bearer）；scene/prefix/region 白名单字符集 + 长度上限（直接进 runner 命令行）；proxy 必填且须在 `SOLVER_PROXY_ALLOWLIST`；`SOLVER_PROXY_ALIASES` 端点别名；`BoundedSemaphore` 并发槽（满 → 503 `REMOTE_BUSY`）+ `MemAvailable` 闸值（→ 503 `MEM_GUARD`）；`run_runner` 契约与 `app/captcha.py._run_solver_slidex` 逐字一致（`VERIFY_PARAM=` / `SLIDEX_FAIL=` / 超时文案）；停服主动 SIGKILL 在飞求解进程组 + 启动清场孤儿 Chromium / 陈旧 profile；连接级异常收口成一行 JSON；访问日志不出 verifyParam、代理口令打码。
2. **`app/captcha.py`**：`_run_solver` 首分支走 `_run_solver_remote`——必须显式出口代理（直连出口响亮失败）、代理 URL 逐字透传、`/health` 快探（5s，缓存 30s，失联快速归因）、求解机忙 503 在求解预算内按 `CAPTCHA_REMOTE_BUSY_WAIT` 排队不占重试、401/403/422 → `REMOTE_FATAL` 首次即止；`_solve_one` 识别 `REMOTE_FATAL` 止损；新增 `is_solver_infra_failure`；`start()` 留痕求解器模式 / 并发上限。
3. **`app/claim.py`**：`_is_egress_reputation_failure` 排除求解机基础设施级失败（`REMOTE_BUSY` / `REMOTE_FATAL` / 求解机不可用）——此前**任何** `CaptchaSolveError` 都会 ban 账号当前 TP 节点 + 换绑 + 再解一枚验收，求解机一抖就会 ban 光全池健康节点。
4. **发版脚本阻断性 bug**：`scripts/deploy-backend.sh` / `deploy-frontend.sh` 在 `set -u` 下 `$JUMP（L1）` / `$UNIT；`（全角标点紧跟变量名）触发 `unbound variable`——L1 mesh 直连路由必现，发版脚本根本跑不完（2.7.95 加固时引入；`bash -n` 查不出）。改为 `${JUMP}` / `${UNIT}`，并加静态自检：脚本内不允许再出现「`$变量名` 紧跟非 ASCII 字符」。
5. **部署**：tebi 独立 supervisor 单元 `zcode-captcha-solver`（`/personal/zcode-captcha-solver/`，绑 pod 回环 `127.0.0.1:9120`，经 EasyTier `no_tun` 以 `10.144.144.32:9120` 对 mesh 可达）；venv 与冻结 venv 逐版本一致（slidex 0.13.3 为本地 wheel，PyPI 同名包不是它）；`scripts/deploy-captcha-solver.sh` + `ops/captcha-solver/`（run.sh / 单元 / requirements / env.example）。

#### B. 并发上限 env 键名（生产误配静默空操作）
- `CAPTCHA_MAX_CONCURRENT_SOLVES` 兼容别名 `ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES`（规范键 `ZCODE_CAPTCHA_MAX_SOLVES` 优先）；生产 env 改为规范键并从 1 → 2 对齐求解机并发槽。

#### C. 领取轮整点对齐 + 放量窗口加密复查
- `ClaimRoundManager._next_wait`：连续窗口小时的下一轮落在下一个整点（不再按轮时长漂移：11-27 实测一轮 39 分钟，20 点轮晚到 :39）；全天模式仅在加密小时前对齐。
- 新增 `ZCODE_CLAIM_BURST_INTERVAL`（**缺省 0 = 关**）/ `ZCODE_CLAIM_BURST_WINDOW`（1800）/ `ZCODE_CLAIM_BURST_HOURS`（空 = 跟随窗口小时；全天模式空 = 19）：整点锚定网格 `:05/:10/…`，轮拖长跳过错过的格点不补跑。现网显式 `300 × 1800`、仅 19 点——现网窗口是 `0,7,8,19,20,21,22,23`，逐窗口小时加密会把 touch 轮询放大数倍。

#### D. `marketing/touch` 请求头语言（口径修正）
- `constants.marketing_locale()`（4.1.2 bundle `resolveLocaleFromLanguageTag` 逐字对齐）+ `claim._marketing_touch_headers`：只覆写 `marketing/touch` 与 `marketing/touch/action` 的 `X-Client-Language` 为 App 语言集。**`fingerprint._LOCALES` 不动**——排查阶段「官方不可能发 en-GB/de-DE」的判断有误：仅 touch 服务显式覆写该头，其余 billing 端点发系统语言。

### 2. 测试与线上验收证据

| 检查项 | 实测结果 |
|---|---|
| `python -m ruff check app tests captcha_node/solver_server.py` | `All checks passed!` |
| `bash -n`（`deploy-captcha-solver.sh`, `deploy-backend.sh`, `deploy-frontend.sh`, `ops/captcha-solver/run.sh`） | 通过；`deploy-backend.sh` 实跑发版成功（L1 直连路由） |
| `python -m pytest tests/`（全量） | 1407 passed, 23 warnings in 303.57s (0:05:03) |
| 新增回归防线 | +115 例：`test_solver_server` 42（新文件）/ `test_captcha_remote` 14（新文件）/ `test_claim_window` +19 / `test_claim_marketing` +38 / `test_claim_egress_retry` +2 |
| 求解机实弹（hub 主机 → mesh → tebi → TP 网关，只解不提交） | `{"ok":true,"param":"<len=280>","elapsed_ms":24494}`；tebi 侧经别名 `127.0.0.1:9101` 与 hub 侧经 `10.144.144.32:9101` 出口 IP 一致（`158.46.209.214`）；单次峰值内存 ~270MB |
| `scripts/deploy-captcha-solver.sh` | 同步 + `restart` + 本机 `/health` + hub 主机经 mesh `/health` 均 `{"ok":true,…,"max_concurrency":2}`；无 `_.*` 残留、无临时包残留 |
| 求解机未鉴权 `POST /solve` | `401 {"fail_code":"REMOTE_FATAL: Bearer 口令错误"}` |
| 生产 `/meta`（本地 `127.0.0.1:8790` + 公网 `zcode.mangoqwq.com`） | 均返回 `{"version":"2.7.96"}` |
| 生产启动日志（2026-12-05 03:41:47，北京时间） | `captcha 求解器模式=remote → http://10.144.144.32:9120/solve，并发上限=2`；`/admin/{accounts,monitoring,settings,login}` 均 `200`；`err.log` 无新报错 |
| hub 代码路径实弹（生产 env，`CaptchaManager.get_verify_param`，只解不提交） | `远程求解成功（36.2s）`，`len=280 region=cn`；生效参数 `burst 300/19/1800`、`claim 3600 [0,7,8,19,20,21,22,23]` |
| 全池 `GET /admin/api/claim/preview`（v2.7.96 发版后） | 34 号：0 error、激活上报 0 失败、**0 号有可领套餐**（发版时无投放 → claim 提交链路待下次投放验收） |
| 生产 env（`/data/zcode-hub-env`，原子替换后 `0600 mango:mango`） | 删 `ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES=1`；新增远程求解段（`ZCODE_CAPTCHA_SOLVER=remote` / `ZCODE_CAPTCHA_REMOTE_URL` / `ZCODE_CAPTCHA_REMOTE_TOKEN` / `ZCODE_CAPTCHA_MAX_SOLVES=2`）+ `ZCODE_CLAIM_BURST_INTERVAL=300` / `ZCODE_CLAIM_BURST_HOURS=19` |
| 发版前备份与回滚件 | `/data/zcode-hub/backups/20261204_192705-pre-remote-solver/`（`zcode-hub-env.bak` + `accounts-snap.db` 34 号）；代码回滚件 `/data/zcode-hub/app/app.old`（发版备份 `20261205_034128/`） |
| `python -m py_compile`（`scripts/captcha_solve_smoke.py`, `scripts/claim_preview.py`） | 退出码 `0` |

### 3. 已知技术债与后续建议

1. **求解机单点**：tebi 上的 `zcode-captcha-solver` 不可达时领取链全瘫（表现为 `远程求解服务不可用` 快速归因，不 ban 节点，下一轮自动重试）。告警守护 `zcode-hub-alert` 尚未纳入求解机 `/health` 探测，建议补一条。
2. **口令轮换无自动化**：求解机 `SOLVER_TOKEN` 与 hub `ZCODE_CAPTCHA_REMOTE_TOKEN` 需两端手工同步后再各自重启。
3. **来源白名单失效**：EasyTier `no_tun` 转发后来源 IP 恒为 `127.0.0.1`，`SOLVER_ALLOW_CLIENTS` 不可用；安全边界 = 仅 mesh 可达 + Bearer 口令。
4. **claim 全链路成功尚未在新版上复现**：发版时全池无投放（名额已空），实弹只验证到「求解成功 + 两侧出口一致」+ preview 0 error；`billing/claim` 提交验收待下次投放（最近加密复查窗口 = 当晚 19:00）。
   冒烟工具：`scripts/captcha_solve_smoke.py <账号名>`（生产 env 下经 hub 代码路径解一枚，只解不提交，按文案归因）。
5. **00:04 投放消失原因未定**：ashquince42 于 12-05 00:04 见投放、00:21 同号「无投放」，是名额耗尽还是一次性投放未查实。
6. 上一阶段遗留的测试卫生项（`test_reqlog` 整点窗口敏感、`test_install_identity` ~150s 实等）未动。

---

## 阶段 2026-12-05 · `v2.7.94 → v2.7.95`（前端 `v2.7.58`）全栈稳定性维护与运维加固

- **提交锚点**：`ea41c3f`（`v2.7.94`）→ `9ca9ae6`（`v2.7.95` + 前端 `v2.7.58` + `ops/`/`scripts/` 加固）→ 后续清理未追踪废弃脚本 `ops/rotate-zcode-gw-key.sh` 并落盘本阶段文档与 `.codex-memory/`。
- **阶段边界（明确不触碰范围）**：
  - 本阶段仅修复与优化**验证码之外**的后端、前端、部署/运维脚本与测试。
  - 严格未修改 `app/captcha.py`、`captcha_node/`、`app/egress_pool.py` 中的 `probe_alicdn`/`ALICDN_PROBE_URL`、`frontend/admin/accounts.html` 中的 `initClaimCaptcha`/`loadCaptchaSdk`，亦未触发任何线上 `/billing/claim` 或验证码求解。

### 1. 本阶段核心改动清单

#### A. 后端缺陷修复与健壮性增强（`APP_VERSION = "2.7.95"`）
1. **领取轮调度与管理接口**：
   - `app/claim.py`：`ClaimRoundManager._holds_persisted` 初始化对齐 `_claim_holds`；`_round()` 清理空账号记录并按 `_starved_at` 公平平局排序；`_worker` gather 包装 `try ... finally: self._persist_holds(holds)`，避免任务取消时丢失已完成的 1005 hold。
   - `app/routes/admin_api.py`：`delete_accounts()` 仅记录实际删除的 `deleted_ids`；`claim_preview()` 引入 `asyncio.Semaphore(CLAIM_ROUND_CONCURRENCY)` 有界并发且输出保序；`claim_manual()` 增加 `account_claim_lock(acc.id)`、透传 `ClaimError.code`/`next_at` 并将 `refresh_accounts([acc])` 纳入 `try/except`。
2. **出口池、版本跟踪与额度守护**：
   - `app/egress_pool.py`：`_tp_http()` 将 HTTP 响应头键统一转小写（修复 `tp_acquire()` 读取 `x-exhausted-reason` 大小写敏感问题）；非 `tetherpool` + `PER_ACCOUNT_EGRESS` 下 `rebalance()` 早退不空等退避；`_rebalance_locked()` round-4 新节点成功后清 probe streak；`_check_listener()` 将 `Status.EXHAUSTED` 纳入 `foreign`，阻止探针变绿误复活耗尽账号。
   - `app/version_tracker.py`：`check_and_sync()` 仅在 `ok=True` 时缓存结果；引入 `_billing_unverified_prev`，使瞬态跳过放行的版本升级在后续同版检查时补探并固化 `zcode_billing_active_version` 或回滚。
   - `app/plan_guard.py`：`clear_model()` 的 `pop` + `_persist` 加 `with _lock:` 保护；`clear_account()` 前置 `_ensure_loaded()`。
   - `app/quota.py`：`fetch_quota()._get()` 增加 `httpx.TransportError` 单次 `1.5s` 退避重试（可测模块级 `_sleep`）；保护 `balances`/`bal` 类型校验与数值累加；存在 bonus 时自动解除活跃 `one_time` 权益的 `plan_guard`。
3. **安装遥测、OAuth、日志、兼容层与存储**：
   - `app/telemetry.py` & `app/install.py`：`post_activation_event()` 增加 `attempts` 控制并在 `_retry_transient` 传 `attempts=1` 消除 4×3 重试放大；`run_install_sequence_for_account()` 仅在 `user_id` 存在时附带 `jwt_token`；`schedule_install()` 从 `store.find()` 前进入 `try:` 确保 `_install_pending.discard` 必执行。
   - `app/oauth.py`：新增 `_json_dict(res, step)` 统一解析上游 JSON 响应，防御非 dict 载荷与缺失 `organizationId`/`projectId`。
   - `app/egress.py`：`proxy_url()` 无 scheme 主机补 `https`；`_mount_key()` 捕获无效端口 `ValueError`。
   - `app/reqlog.py`：`clear()` 清空前关闭并置空 `_persist_fh`；`app/responses_compat.py` 兼容扁平 `text.format` `json_schema`；`app/routes/gateway.py` Key 通道 `1113` 补调 `store.update_account(account)`；`app/store.py` `_merge_duplicate_identities()` 持久化 `dirty_winners`。

#### B. 前端管理台修复（`frontend/version = 2.7.58`）
- `StatusIndicator.js` 修复 `ping=0` 不显示耗时；`header.js` 去 `.html` 后缀高亮导航。
- `accounts.html` 修复 `bonusCoveredByBalance` 优先级、增加 `_loading` 防重入、事件句柄 ID 转义、`refreshOne()` 检查 `d.ok === false`、增加 `pollClaimJob(jobId)` 轮询后台领取结果、`doExport()` 释放 Blob URL。
- `settings.html` 修正并发显示为 `3`、`claim_round_hours` 仅认整数小时、未改/留空 `gateway_key` 保存不误触发校验。
- `monitoring.html` 修复统计副标题 HTML/转义、`#s-rate` 分母、sparkline 分钟定位、数字跳动门控与防双转义。

#### C. 部署、运维脚本加固与遗留清理
- `scripts/deploy-backend.sh`、`scripts/deploy-frontend.sh`、`deploy_frontend.py`、`scripts/claim_preview.py` 全面统一 `google-vps-next` 口径（`ssh -J` + `sudo -n supervisorctl`）。
- `ops/zcode-hub-alert-loop.sh` 修正默认端口 `8790`（修复原线上 `18790`）、本地 `/meta` `--noproxy 127.0.0.1`、TG 直连兜底及发送成功后才写原子冷却时间戳；`ops/zcode-egress-swap.py` 与 `ops/zcode-teleapi-trial.py` 更新默认 TetherPool 网格地址 `10.144.144.32:9100`/`:9101`、`:tetherpool@`、`egress_preference` 与动态 UA；`ops/opslog-grep.sh` 修复 `getopts` 与 `jq --arg` 参数传递。
- 删除已过时且存在未校验 HTTP 状态与明文拼接风险的未追踪脚本 `ops/rotate-zcode-gw-key.sh`。

### 2. 测试与线上验收证据

| 检查项 | 实测结果 |
|---|---|
| `python -m ruff check app tests` | `All checks passed!` |
| `python -m py_compile`（`deploy_frontend.py`, `claim_preview.py`, `zcode-egress-swap.py`, `zcode-teleapi-trial.py`） | 退出码 `0` |
| `bash -n`（`deploy-backend.sh`, `deploy-frontend.sh`, `zcode-hub-alert-loop.sh`, `opslog-grep.sh`） | 4/4 通过 |
| `tests/integration` | `247 passed, 42 warnings in 157.30s` |
| `tests/unit`（`test_install_identity.py` 等 5 文件批次） | `57 passed in 159.38s` |
| `tests/unit --ignore=tests/unit/test_install_identity.py` | 退出码 `0`，0 失败，1 跳过（`test_captcha_reaping.py:75` POSIX `killpg` Windows 跳过） |
| 生产 `/meta`（本地 `127.0.0.1:8790` + 公网 `zcode.mangoqwq.com`） | 均返回 `{"version":"2.7.95"}` |
| 生产前端与 Supervisor 状态 | `/admin/{accounts,monitoring,settings,login}` HTTP `200` 且含 `v=2.7.58`；9 活跃 `gcp-*` 单元 `RUNNING`（`gcp-zcode-proxy` `STOPPED`）；日志无新报错 |
| 生产权限加固 | `/data/zcode-hub-env` 收紧为 `0600`（内容未改）；`/etc/sudoers.d/mango-zcode-supervisor`（`0440`）通过 `visudo -cf` 校验 |

### 3. 已知技术债与后续建议

1. **单测跨小时边界偶发波动**：`tests/unit/test_reqlog.py::test_hourly_buckets_aggregate` 在每小时 `:00:00–:00:29` 内，`now - 30` 会落入上一小时桶导致偶发断言失败；建议固定基准时间 `now = h0 + 1800` 消除窗口敏感性。
2. **安装身份单测耗时较长**：`tests/unit/test_install_identity.py::test_per_account_install_sequence_tolerates_failures` 未 stub `install._sleep`，单用例等待约 `150s`，可参照 `tests/unit/test_install.py` 补 stub。
3. **部署目录 `__pycache__` 所有权摩擦**：`gcp-zcode-hub` 以 `root` 运行会在 `app/app/__pycache__` 生成 `root:root` 文件，后续可通过调整单元目录预处理或在发布脚本中规避。
4. **验证码算力瓶颈（独立基础设施项）**：`google-vps-next`（`e2-micro` 958MiB RAM）执行全量 Chromium 求解仍受内存与跨海时延限制，需后续单独规划升级或算力卸载。
