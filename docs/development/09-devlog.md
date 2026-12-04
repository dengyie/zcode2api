# 09 — 阶段开发日志（Devlog）

> 本文件按**倒序**记录项目各主要开发/维护阶段的改动内容、边界决策、验证证据与遗留技术债，供后续开发接力与回归追溯。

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
