# 08 — 当前系统架构与开发速览（v2.7.96 / 前端 v2.7.58）

> 本文为面向后续开发者与 AI Agent 的**现行基线入口**（基线提交 `9ca9ae6` + `v2.7.96` 周末套餐断领根修，更新于 `2026-12-05`）。建仓期设计文档（[01-architecture.md](01-architecture.md) ~ [07-roadmap.md](07-roadmap.md)）记录原始移植蓝图，其中涉及旧宿主 `tebi`/`pxed` 或早期并发/路径口径的部分，一律以本文与 [AGENTS.md](../../AGENTS.md) 为准。

## 1. 项目定位与对外协议

`zcode2api`（线上称 **zcode-hub** / **ZCodeHub**）是面向 ZCode（Z.AI Coding Plan）的多账号运营调度与多协议 API 反代网关，基于 Python 3.11+ / FastAPI 异步运行时与 SQLite WAL 持久化构建。

| 对外端点 | 协议 / 用途 | 核心路由实现 |
|---|---|---|
| `POST /v1/messages` | Anthropic Messages 原生代理（SSE 流式与非流式） | `app/routes/gateway.py` |
| `POST /v1/messages/count_tokens` | 本地 token 估算 | `app/routes/gateway.py` + `app/token_estimate.py` |
| `POST /v1/chat/completions` | OpenAI Chat Completions 双向兼容转换 | `app/routes/gateway.py` + `app/openai_compat.py` |
| `POST /v1/responses` | OpenAI Responses API 兼容层（含状态桥接） | `app/routes/gateway.py` + `app/responses_compat.py` |
| `GET /v1/models` | 当前可服务模型目录（含退役别名映射说明） | `app/routes/gateway.py` + `app/constants.py` |
| `GET /meta` | 进程健康探活，返回 `{"version":"<APP_VERSION>"}`（无 `/health`） | `app/routes/pages.py` |
| `/admin/*`, `/admin/api/*` | 前端管理台（静态资源分离于 `frontend/`）与管理接口 | `app/routes/pages.py` + `app/routes/admin_api.py` |

---

## 2. 仓库目录与全模块职责地图

```text
zcode2api/
├── app/                      # 后端 FastAPI 包（线上映射到 /data/zcode-hub/app/app）
├── frontend/                 # 独立前端管理台（frontend/version = 2.7.58）
├── captcha_node/             # 验证码求解器：slidex_runner.py（本地 runner）+ solver_server.py（远程求解服务，部署在 tebi）
├── ops/                      # 生产常驻运维守护与排障工具正本（同步至 /personal/tebi-zcode-hub/）；
│                             #   captcha-solver/ = tebi 求解服务模板（run.sh / supervisor 单元 / requirements / env.example）
├── scripts/                  # 发布与冒烟脚本（deploy-backend.sh / deploy-frontend.sh / deploy-captcha-solver.sh / claim_preview.py）
├── tests/                    # unit/ + integration/ + mock_upstream/
├── docs/                     # 建仓文档（01–07）+ 现行架构/开发日志（08–09）+ 测试文档
├── .codex-memory/            # Agent 跨会话连续性状态（project-state/session-log/decisions/todo/phases）
├── deploy_frontend.py        # Win/跨平台前端打包发布脚本
├── cli.py / mock_preview.py  # 本地 CLI 与预览工具
└── AGENTS.md                 # Agent 硬约束与已拍板不变量
```

### 2.1 `app/` 模块职责一览

| 模块 | 职责说明 |
|---|---|
| `app/main.py` | FastAPI 应用工厂与 `lifespan`（启动初始化 `store`、版本检查、安装序补调度、`egress_pool` 对账/健康循环、后台刷新与领取循环） |
| `app/settings.py` | 运行期环境变量解析（`_int/_float/_bool`）、`APP_VERSION`（`2.7.96`）、路径（`DATA_DIR`/`FRONTEND_DIR`）与关键参数定值 |
| `app/constants.py` | 上游 URL、模型白名单/退役别名、`client_app_version()` 与头集合等常量**单一事实源**；`marketing_locale()`（billing 族系统语言 → marketing/touch 的 App 界面语言，对齐 4.1.2 bundle） |
| `app/models.py` | `Account`、`Status` 枚举（`active`/`exhausted`/`cooling`/`invalid`/`disabled`）及额度窗口判定逻辑 |
| `app/store.py` | SQLite WAL 存储（`accounts.db`）、账号增删改、重复 UID 合并去重持久化、加权/平局带选号与会话亲和映射 |
| `app/routes/gateway.py` | `/v1/messages`、`/v1/chat/completions`、`/v1/responses`、`/v1/models` 分发、故障转移、429/5xx/1113/3012 处理 |
| `app/routes/admin_api.py` | `/admin/api/*` 账号 CRUD、导出/导入、并发/锁保护下的 `claim_preview` / `claim_manual`、设置与监控接口 |
| `app/routes/pages.py` | 管理台页面分发与 `/meta` 健康探活响应 |
| `app/auth_admin.py` | 管理密钥（`ZCODE_ADMIN_KEY`）与网关密钥（`gateway_key`）常数时间校验及失败锁定边界 |
| `app/affinity.py` | 会话上下文提取与亲和性粘性路由（Prompt Cache 命中复用） |
| `app/agent.py` | 上游请求构建、中间件头剔除（`_DROP_HEADERS`）与 `httpx` 客户端构造 |
| `app/body_transform.py` | Anthropic 通道客户端正文形态对齐变换 |
| `app/business_error.py` | 上游 HTTP 200 载荷内业务错误码唯一分类入口（避开裸子串匹配 `logid` 陷阱） |
| `app/gate.py` | 进程级上游闸门（busy-hold / pool-hold 熔断与探查节流） |
| `app/plan_guard.py` | Plan 通道模型级额度耗尽冷却与持久化守卫 |
| `app/quota.py` | billing/quota 多端点查询、`httpx.TransportError` 单次退避重试、`one_time` bonus 解 guard 与账号状态判定 |
| `app/claim.py` | `billing/preview`、`billing/claim`、`marketing/touch` 与 `ClaimRoundManager`（hold 持久化、公平饥饿序与轮级预算）；`_next_wait` 整点对齐 + 放量窗口加密复查（`_burst_*`，缺省关） |
| `app/captcha.py` | 验证码求解调度与预解 token 池。`ZCODE_CAPTCHA_SOLVER=remote` 时 `_run_solver_remote` 把账号出口代理 URL 原样下发给求解机、同出口求解；返回契约与本地 slidex 路线一致（`_solve_one` 止损链复用），`REMOTE_FATAL` 首次即止、求解机忙 503 在预算内排队不占重试 |
| `app/egress.py` | 出口 URL 规范化与验证码/请求出口一致性约束 |
| `app/egress_pool.py` | TetherPool 出口供给、listener 探针健康循环、孤儿分配对账与安全换绑（禁止复活 `EXHAUSTED`） |
| `app/fingerprint.py` / `app/hostinfo.py` / `app/identity.py` | 桌面 SKU 成套设备指纹仿真、本地诊断采样与客户端身份头镜像 |
| `app/install.py` & `app/telemetry.py` | 官方首启初始化（`client/configs`）与激活事件上报（`app_launch` / `app_daily_active`） |
| `app/oauth.py` | Z.AI OAuth 登录与组织/项目凭据解析（含统一 `_json_dict` 防御校验） |
| `app/openai_compat.py` & `app/responses_compat.py` | Chat Completions 与 Responses API 请求/响应/SSE 双向兼容转换 |
| `app/version_tracker.py` | 官方版本自动感知、`zcode_billing_active_version` 实测持久化与瞬态隔离复核 |
| `app/logs.py` & `app/reqlog.py` | 彩色 stdout + `opslog.jsonl` 事件日志，以及内存/JSONL 环形请求监控 |
| `app/token_estimate.py` | `/v1/messages/count_tokens` 本地 token 估算 |

### 2.2 前端、`ops/` 与 `scripts/`

- `frontend/`（`frontend/version = 2.7.58`）：静态多页管理台 `accounts.html`、`monitoring.html`、`settings.html`、`login.html`，配合 `js/{auth,config,header,toast}.js`、`css/app.css` 与 `vendor/{EmptyState,StatusIndicator,ThemeToggle,ToastStack,UiIcon}.js`。
- `ops/`：版本化正本——`zcode-hub-alert-loop.sh`（进程与 `opslog.jsonl` TG 告警守护）、`zcode-egress-swap.py`（TetherPool / listener 封禁探针与切换）、`zcode-teleapi-trial.py`（teleapi 出口风控探针）、`opslog-grep.sh`（结构化日志检索工具）及历史辅助脚本 `verify_per_account.py` / `zcode-account-listeners.py`；**`ops/captcha-solver/` 是例外——部署在 tebi 的独立求解服务模板**（不是部署 hub 本体）。
- `scripts/` 与根目录发布工具：`scripts/deploy-backend.sh`、`scripts/deploy-frontend.sh`、`scripts/deploy-captcha-solver.sh`（求解机发版）、`scripts/claim_preview.py`、`deploy_frontend.py`。

---

## 3. 已拍板的核心工程不变量（改动前必读）

1. **单账号并发硬限 `ACCOUNT_CONCURRENCY = 3`**：在 `app/settings.py` 中写死，环境变量与后台 `meta` 均不覆盖，超限即切下一可用账号。
2. **后台节奏口径**：额度刷新 `quota_refresh_interval = 1800s`，自动领取轮 `claim_round_interval = 3600s`（勿退回高频 `60s/600s`）。v2.7.96 起：连续窗口小时的下一轮对齐整点（不再按轮时长漂移）；放量窗口加密复查 `ZCODE_CLAIM_BURST_INTERVAL` **缺省关**，现网显式 `300s × 30min`、仅 `ZCODE_CLAIM_BURST_HOURS=19`（加密小时之外的窗口小时保持整点一轮）。
3. **错误分类单一入口**：所有业务错误码识别集中在 `app/business_error.py` 与 `app/constants.py`，禁止散落裸字符串子串匹配；策略遵循「429 原地退避、5xx 重试 3 次后冷却 300s、3012/405 风控退避」。
4. **身份与出口一致性**：客户端透传代理头经 `agent._DROP_HEADERS` 剔除；验证码 token 签发出口必须与真实请求出口一致（`app/egress.py`）。
5. **版本跟踪防误回滚**：`VersionTracker` 失败不写负缓存，且仅在实探确认通过后持久化 `zcode_billing_active_version`，瞬态网络抖动在下轮复核确认。
6. **远程求解不破出口对齐**：求解机只接受显式代理 URL（无代理响亮失败），hub 原样透传账号绑定的 TP 网关 URL；求解机侧的 `SOLVER_PROXY_ALIASES` 只是把端点换成**同一个** TP 网关进程的本地可达地址（粘性绑定按 username 算，出口不变）。求解机返回的 `fail_code` 文案必须与本地 runner 同形（`_solve_one` 的 DEGRADED / 超时型止损靠文案识别）。

---

## 4. 现行生产拓扑与部署约定（`google-vps-next`）

> `tebi` 与 `pxed` 均为历史冻结回滚件，现网生产统一部署在 `google-vps-next`（`mesh-google` 直连优先，跳板候选 `mesh-tencent` / `tebi`）。

- **公网与服务端口**：`https://zcode.mangoqwq.com`（CF Tunnel）→ 本机 `http://127.0.0.1:8790`（`gcp-zcode-hub`）。
- **Supervisor 运行单元（9 活跃 + 1 预期停止）**：
  - `RUNNING`：`gcp-zcode-hub`、`gcp-zcode-hub-alert`、`gcp-zcode-egress-swap`、`gcp-zcode-teleapi-trial`、`gcp-zcode-egress-guard`、`gcp-zcode-hub-ha-watch`、`gcp-zcode-db-backup`、`gcp-cloudflared`、`gcp-mihomo`。
  - `STOPPED`（预期）：`gcp-zcode-proxy`。
- **线上关键路径与权限事实**：
  - 后端代码：`/data/zcode-hub/app/app`（注意**嵌套包映射**，回滚件在 `/data/zcode-hub/app/app.old`，备份在 `/data/zcode-hub/backups/`）。
  - 前端静态目录：`/data/zcode-hub/frontend`（回滚件 `/data/zcode-hub/frontend.old`）。
  - 环境文件：`/data/zcode-hub-env`（权限已收紧为 `0600`，`/personal/tebi-zcode-hub/env` 为其软链接）。
  - Sudoers 最小放行：`/etc/sudoers.d/mango-zcode-supervisor`（`0440 root:root`），允许 `mango` 无密码执行 `supervisorctl status` 及重启 `gcp-zcode-hub` / `gcp-cloudflared`。
  - TetherPool 默认网格地址：`TP_API=http://10.144.144.32:9100`、`TP_GATEWAY=10.144.144.32:9101`。
  - **远程验证码求解（v2.7.96）**：hub env `ZCODE_CAPTCHA_SOLVER=remote` + `ZCODE_CAPTCHA_REMOTE_URL=http://10.144.144.32:9120/solve` + `ZCODE_CAPTCHA_REMOTE_TOKEN` + `ZCODE_CAPTCHA_MAX_SOLVES=2`（规范键；旧键名 `ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES` 代码此前不读，2.7.96 起兼容）。求解机是 **tebi** 上的独立 supervisor 单元 `zcode-captcha-solver`（`/personal/zcode-captcha-solver/`，绑 pod 回环 `127.0.0.1:9120`，经 EasyTier `no_tun` 以 `10.144.144.32:9120` 对 mesh 可达）。tebi 网络事实：no_tun 入站转发到 pod `127.0.0.1:<同端口>`（来源 IP 恒 `127.0.0.1` → 鉴权只靠 Bearer）；pod 内到不了自己的虚拟 IP（故求解机用 `SOLVER_PROXY_ALIASES=10.144.144.32:9101=127.0.0.1:9101`；本机健康检查须打 `127.0.0.1`）。hub 回滚 = env 里删掉远程求解段 + `ZCODE_CAPTCHA_SOLVER=slidex`（或删键）后重启。
  - **操作陷阱提醒**：`gcp-zcode-hub` 进程当前以 `root` 运行，会在 `/data/zcode-hub/app/app/__pycache__` 写入 `root:root` 文件（目录替换前需处理所有权）；且 `/data/zcode-hub/venv/bin/python3.11` 软链指向 `/root/.local/bin/python3.11`，`mango` 用户做本地脚本语法校验时应使用系统 `python3`。

---

## 5. 本地校验与发版速查

```bash
# 代码风格与全量测试
python -m ruff check app tests captcha_node/solver_server.py
python -m pytest tests/unit -q
python -m pytest tests/integration -q

# 脚本语法核验
python -m py_compile deploy_frontend.py scripts/claim_preview.py scripts/captcha_solve_smoke.py ops/zcode-egress-swap.py ops/zcode-teleapi-trial.py
# 发版脚本内不允许「$变量名 紧跟非 ASCII 字符」——set -u 下是 unbound variable，bash -n 查不出（2026-12-05 实踩）
python3 -c "import re,pathlib,sys; [sys.exit(f'bad var in {f}') for f in ('scripts/deploy-backend.sh','scripts/deploy-frontend.sh','scripts/deploy-captcha-solver.sh') if re.search(r'\$[A-Za-z_]+(?=[^\x00-\x7f])', pathlib.Path(f).read_text())]"

# 发版与冒烟（参见 scripts/ 与 deploy_frontend.py）
bash scripts/deploy-backend.sh
bash scripts/deploy-captcha-solver.sh     # 求解机（tebi）：仅改了 captcha_node/solver_server.py 或 slidex_runner.py 时需要
bash scripts/deploy-frontend.sh
curl -fsS --noproxy 127.0.0.1 http://127.0.0.1:8790/meta
```

- **Windows 本地测试已知现象**：
  - `tests/unit/test_captcha_reaping.py` 第 75 行 `killpg` 用例在 Windows 上会按设计 `SKIPPED`。
  - `tests/unit/test_install_identity.py::test_per_account_install_sequence_tolerates_failures` 会实际等待约 `150s` 重试阶梯。
  - `tests/unit/test_reqlog.py::test_hourly_buckets_aggregate` 在整点前 `30s`（`:00:00–:00:29`）内存在跨小时桶边界时间窗口。
