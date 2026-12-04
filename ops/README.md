# ops/ · 线上运维 agent（google-vps-next 常驻，supervisor 托管）

本目录是**部署在 `google-vps-next` `/personal/tebi-zcode-hub/` 的常驻运维脚本的版本化正本**
（沿用迁移自 tebi 的 `/personal/tebi-zcode-hub/` 路径；`tebi`/`pxed` 为冻结回滚件）。
**例外**：`captcha-solver/` 是新增的独立服务，部署在 **tebi**（见下节；不是在 tebi 部署 hub 本体）。改这里 → scp 同步到 `mesh-google`（`google-vps-next`）→ 对应
`gcp-zcode-*` supervisor 程序 restart。权威运维手册：Obsidian vault `Note/Infra/pxed zcode-hub 部署与运维`。

## zcode-egress-swap.py · 边缘封禁自动换出口

- **触发**：轮询 accounts.db（只读 ro）`recent_results` 的「边缘封禁」detail
  （epoch 水位防重放；JSON 3012「unusual activity」不触发——2.7.5 口径属请求形状不符）
- **动作**：TetherPool `POST /v1/feedback/ban`（隔离被封出口）→
  `acquire(force_rebalance, avoid_banned, avoid_same_isp, avoid_cidr)` →
  按编号一一对应钉 mihomo 组（`clash-(300+NN)-pigeonw-NN` ↔ `[自建] 🇺🇸PIGEONW-家宽-NN`）
  → 直连探针（零 strike）+ hub 端到端双验证 → 新出口仍封自动二轮
- **防抖**：冷却 600s / 每日（北京日）6 次；状态文件 `zcode-egress-swap-state.json`（NFS 持久）
- **降级**：TetherPool 不可达 / 池枯 → 保持现状 + ALERT（绝不本地降级直连机房 IP）
- **配置**：token 文件 `/personal/tebi-zcode-hub/tetherpool_token`（0600，凭据页
  `Note/Accounts/网络账号/TetherPool 控制面凭据`）；mihomo 控制器 `/personal/clash/.controller-secret`
- **`DRY_RUN=1`**：全写操作门禁（ban/acquire/PUT/状态落盘都只打印不执行）
- supervisor：`/etc/supervisor/conf.d/zcode-egress-swap.conf`；日志 `/personal/clash/zcode-egress-swap.log`

## zcode-teleapi-trial.py · teleapi(Bright Data) 出口 3 天风控实测（需求单 §11-2）

- **节奏**：30min/拍，trial-01/02 轮换（`exclude_node` 排 pigeonw + 另一 trial 节点 → 确定性钉住），
  经 `:9101` 网关独立绑定账号 `zcode-hub-trial` 走 teleapi 出口
- **双平面探针**：messages（JSON 3012=边缘放行形状预期值 / HTML-EDGE=封）+
  billing（保真指纹头，200=风控接受；429/3007/unusual=拒）
- **结果**：`/personal/tebi-zcode-hub/zcode-teleapi-trial-results.jsonl`（逐拍一行）；
  72h 后自动静默收尾，汇总供扩池决策
- supervisor：`/etc/supervisor/conf.d/zcode-teleapi-trial.conf`；日志 `/personal/clash/zcode-teleapi-trial.log`

## captcha-solver/ · 远程验证码求解服务（**部署在 tebi**，非 google-vps-next）

- **背景**：hub 迁 `google-vps-next`（e2-micro 958MiB / 0.25 vCPU）后本机 Chromium 求解恒超
  240s 被 SIGKILL，活动套餐看得见领不了（2026-12-05）。hub 侧 `ZCODE_CAPTCHA_SOLVER=remote`
  时求解卸载到求解机 `captcha_node/solver_server.py`：hub 把账号绑定的出口代理 URL 原样
  下发，求解机**同出口**解（token 出口 = 请求出口铁律不变）。
- **位置**（tebi，root）：`/personal/zcode-captcha-solver/`（NAS 持久卷）= `app/`（三件套）
  + `env`（0600，含 Bearer 口令，**不进仓库**）+ `run.sh`（本目录正本）+ `requirements.txt`
  + `wheels/slidex-0.13.3-py3-none-any.whl`（PyPI 同名包不是它）+ `logs/`；
  venv 在 `/data/zcode-captcha-solver/venv`（本地盘，NFS 上 import 慢；丢失时 run.sh 自举重建）。
  supervisor 单元 `zcode-captcha-solver`（独立于冻结的 `zcode-*` 单元，**不是部署 hub 本体**）。
- **tebi 网络事实**（决定 env 取值）：tebi 是 K8s pod，EasyTier `no_tun` 用户态——mesh 入站被
  转发到 pod 的 `127.0.0.1:<同端口>`：① 只绑回环即可（`SOLVER_BIND=127.0.0.1`，不暴露 pod IP）；
  ② 来源 IP 恒为 `127.0.0.1` → `SOLVER_ALLOW_CLIENTS` 无意义，鉴权只靠 Bearer 口令；
  ③ pod 内到不了自己的虚拟 IP `10.144.144.32` → `SOLVER_PROXY_ALIASES=10.144.144.32:9101=127.0.0.1:9101`
  （同一个 TP 网关进程的本地口，按 username 粘性绑定不变；12-05 实弹两侧出口同为 158.46.209.214）；
  ④ 求解机本机健康检查打 `http://127.0.0.1:9120/health`，mesh 侧打 `http://10.144.144.32:9120/health`
  （hub 主机可达；pod 内访问虚拟 IP 会超时，TCP 却会「握手成功」——no_tun 先接后转，connect ok 不代表可达）。
- **接口**：`GET /health`（免鉴权）→ `{"ok","version","busy","max_concurrency","mem_available_mb"}`；
  `POST /solve` body `{"scene","region","prefix","proxy","timeout_s"?}`，`Authorization: Bearer <口令>` →
  200 `{"ok":true,"param",…}` / 200 `{"ok":false,"fail_code",…}`（文案与本地路线同形）/
  503 `REMOTE_BUSY`（并发槽满）/ 503 `MEM_GUARD`（可用内存 < `SOLVER_MIN_MEM_MB`）/ 401·403·422（不可重试）。
- **实测**（12-05）：单次求解 24.5s、峰值内存 ~270MB；`SOLVER_MAX_CONCURRENCY=2` + `SOLVER_MIN_MEM_MB=900`
  （tebi 可用 ~2.2GB、无 swap，同机还跑 TP 网关——求解把 tebi 打 OOM = 全池出口中断，闸值别乱抬）。
- **日志**：`/personal/zcode-captcha-solver/logs/out.log`，每请求一行 JSON（verifyParam 不出、代理口令打码）。
- **口令轮换**：求解机 `env` 与 hub `/data/zcode-hub-env` 的 `ZCODE_CAPTCHA_REMOTE_TOKEN` 同值，
  两端一起改 → `supervisorctl restart zcode-captcha-solver` + 重启 hub；不一致时 hub 日志出现
  `REMOTE_FATAL: 求解机拒绝 HTTP 401` 且首次即止（不空转重试）。

### 首次初始化（换机/重建才需要；日常只用发版脚本）

```bash
H=tebi; B=/personal/zcode-captcha-solver
ssh $H "mkdir -p $B/{app,logs,wheels}"
scp ops/captcha-solver/{run.sh,zcode-captcha-solver.conf} /tmp/          # 模板取自仓库
ssh $H "install -m 755 /tmp/run.sh $B/run.sh && install -m 644 /tmp/zcode-captcha-solver.conf /etc/supervisor/conf.d/"
# env：按 ops/captcha-solver/env.example 手写，SOLVER_TOKEN 用 `openssl rand -hex 24` 生成；0600
# requirements.txt + slidex wheel（来自旧 hub venv 的 /tmp/slidex-0.13.3-*.whl，或 pip download 不适用）
scripts/deploy-captcha-solver.sh    # 首次会 supervisorctl update（只动本单元）并冒烟
```

### 求解链冒烟（hub 主机，只解不提交）

```bash
# 经 hub 自己的代码路径解一枚验证码：/health 只证明求解机活着，这条才证明整条链通
sudo -n bash -c 'set -a; source /data/zcode-hub-env; set +a; cd /data/zcode-hub/app && \
  ZCODE_DATA_DIR=/data/zcode-hub/data PYTHONPATH=/data/zcode-hub/app \
  /data/zcode-hub/venv/bin/python /tmp/captcha_solve_smoke.py <账号名>'   # 脚本 = scripts/captcha_solve_smoke.py
```
失败文案即归因（`/health 探测失败` = 求解机/mesh 不通；`HTTP 401` = 两端口令不一致；`REMOTE_BUSY` = 槽/内存闸值顶满）。

### 发版 / 回滚

```bash
scripts/deploy-captcha-solver.sh    # 同步三件套 + restart + 本机/经 mesh 冒烟；备份 app.bak-<ts>（留 3 份）
# 回滚：ssh tebi "cp -a /personal/zcode-captcha-solver/app.bak-<ts>/. /personal/zcode-captcha-solver/app/ && supervisorctl restart zcode-captcha-solver"
```

## 同步 SOP

```bash
scp ops/zcode-egress-swap.py mesh-google:/tmp/
ssh mesh-google "install -m 644 /tmp/zcode-egress-swap.py /personal/tebi-zcode-hub/ && sudo -n supervisorctl restart gcp-zcode-egress-swap"
```
（若 mesh 直连不可用，可先经 `ssh -J mesh-tencent google-vps-next` 跳板；token 文件由 agent 每次调用现读，无需重启；hub 重启与两个 agent 互不影响）
