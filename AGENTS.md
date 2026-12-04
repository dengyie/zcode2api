# AGENTS.md · zcode2api（zcode-hub）Agent 工作约定

面向在本仓工作的 AI agent / 贡献者。**新会话优先阅读**：
- 现行系统架构与全模块地图：[docs/development/08-current-architecture-guide.md](docs/development/08-current-architecture-guide.md)
- 阶段开发日志与技术债：[docs/development/09-devlog.md](docs/development/09-devlog.md)
- 跨会话连续性状态：[.codex-memory/project-state.md](.codex-memory/project-state.md)（含 `session-log.md`、`decisions.md`、`todo.md`）
- 早期建仓开发约定见 `docs/development/06-dev-guide.md`。

## 项目一句话

ZCode（Z.AI Coding Plan）账号运营 + Anthropic/OpenAI 协议反代一体机。
线上 = `google-vps-next` 主机（supervisord `gcp-zcode-hub`，`127.0.0.1:8790`，公网经 CF Tunnel `zcode.mangoqwq.com`）。
**`tebi`（2026-12-04 割接保留）与 `pxed` 均为冻结回滚件，勿部署**（例外：tebi 上的独立单元 `zcode-captcha-solver`
是 2026-12-05 新增的远程验证码求解服务——hub 生产依赖，**不是部署 hub 本体**，正本在 `ops/captcha-solver/`）。
权威运维手册：Obsidian vault `Note/Infra/pxed zcode-hub 部署与运维`。

## 测试 / Lint

```bash
python -m pytest tests/ -q          # 全量（约 930+ 用例，必须全绿）
python -m pytest tests/unit -q      # 快速档
python -m ruff check app tests captcha_node/solver_server.py   # line-length 110，E501 忽略
```

- 上游常量只放 `app/constants.py`；配置旋钮走 `app/settings.py` 的 `_int/_bool` env 模式
- 错误分类唯一入口：`app/business_error.py` + `app/constants.py` 的业务码集合
  （裸子串匹配业务码是历史事故源——20 位 logid 陷阱，3009/1113/3007 三连教训）
- 注释里保留带日期的实证依据是本仓惯例，别删

## 发版 SOP

1. bump `app/settings.py` 的 `APP_VERSION`
2. 全量 pytest + ruff 绿
3. commit（格式 `feat|fix|test|docs|refactor|chore(scope): ...`）→ push GitHub `dengyie/zcode2api`
4. `scripts/deploy-backend.sh`（google-vps-next，tar 管道 + 自动备份 + 原子换目录 + /meta 冒烟）
   或 `scripts/deploy-frontend.sh`（零重启）；改了 `captcha_node/solver_server.py` / `slidex_runner.py` 另跑
   `scripts/deploy-captcha-solver.sh`（tebi 求解机，先于 hub 发版——求解机接口向后兼容）
5. 线上冒烟：`/meta` 版本号 + 一次真实 `/v1/messages`（回滚 = google-vps-next `/data/zcode-hub/app/app.old` 换回 + `sudo supervisorctl restart gcp-zcode-hub`）

## 已拍板语义（勿"顺手"改）

- `ACCOUNT_CONCURRENCY = 3`：对齐上游单账号并发硬限（2→10→3 纠正史见 settings.py 注释），
  env/meta 一律无效
- 领取/刷新节奏：quota 1800s、claim 轮 3600s（勿回 60s/600s）；放量窗口加密复查 `ZCODE_CLAIM_BURST_INTERVAL` **缺省关**
  （现网显式 300s×30min、仅 `ZCODE_CLAIM_BURST_HOURS=19`），勿改成逐窗口小时或更密
- 3012/405 风控冷却、429 原地重试不冷却账号等错误策略见 `settings.py` 注释（2.6.8 口径）
- 验证码/身份头由本服务仿真，客户端透传不得覆盖（`agent._DROP_HEADERS`）
- 验证码 token 出口 = 请求出口（`app/egress.py`）：远程求解（`ZCODE_CAPTCHA_SOLVER=remote`）只原样透传账号绑定的
  代理 URL，求解机无代理必须响亮失败；求解机 `fail_code` 文案须与本地 runner 同形（`_solve_one` 止损链靠文案识别）

## ops/

`ops/` 下是部署在 `google-vps-next` `/personal/tebi-zcode-hub/` 常驻运维 agent 的版本化正本（TetherPool 封禁换出口 / teleapi 实测探针），
同步方式见 `ops/README.md`。**例外**：`ops/captcha-solver/` 是部署在 tebi 的远程验证码求解服务模板（run.sh / supervisor 单元 /
requirements / env.example），网络事实与初始化见 `ops/README.md`「captcha-solver」节。
