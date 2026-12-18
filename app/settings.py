"""运行期配置：环境变量 + 默认值。

所有可调参数集中在此。账号与凭证不在此处，而是持久化到 data/ 目录（见 store.py）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from . import constants

load_dotenv()

# 项目根目录
ROOT_DIR = Path(__file__).resolve().parents[1]


def _resolve_path(env_name: str, default: str) -> Path:
    raw = (os.getenv(env_name, default) or default).strip()
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


def _int(env_name: str, default: int) -> int:
    try:
        return int(os.getenv(env_name, str(default)))
    except (TypeError, ValueError):
        return default


def _float(env_name: str, default: float) -> float:
    try:
        return float(os.getenv(env_name, str(default)))
    except (TypeError, ValueError):
        return default


def _bool(env_name: str, default: bool) -> bool:
    raw = (os.getenv(env_name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


# ── 目录 ─────────────────────────────────────────────────────────────────────
DATA_DIR = _resolve_path("ZCODE_DATA_DIR", "data")
# 账号与设置持久化到本地 SQLite（与 grok2api 的 local 后端一致）
DB_PATH = DATA_DIR / "accounts.db"
# 请求监控环形日志持久化（默认关 = 仅内存，行为同 2.7.x 及以前）：
# 开启后追加写 DATA_DIR/reqlog.jsonl，启动时回读尾部 ≤KEEP 条，重启不清零。
REQLOG_PERSIST = _bool("ZCODE_REQLOG_PERSIST", False)
REQLOG_PATH = DATA_DIR / "reqlog.jsonl"
# 运维事件日志落盘（2.7.64）：logs.py 全部事件行（ok/info/warn/err/req*）同步
# 追加写 DATA_DIR/opslog.jsonl，结构化字段（_ts 含年/level/tag/msg），日切 +
# .1 轮转保留一代。默认开——排障不再受 out.log 10MB 轮转截断与 ANSI 脏文本
# 干扰（2.7.58-61 领取失败潮跨日排查实战提炼）；关闭 = ZCODE_OPSLOG_PERSIST=0。
OPSLOG_PERSIST = _bool("ZCODE_OPSLOG_PERSIST", True)
OPSLOG_PATH = DATA_DIR / "opslog.jsonl"
# 请求日志 prompt 片段开关（2026-11-21 review P2 隐私面）：req() 缺省不在
# stdout/opslog 落用户对话内容（只落 <N chars> 占位）；本地排障显式置 1 才
# 保留 40 字符片段。
LOG_PROMPT_PREVIEW = _bool("ZCODE_LOG_PROMPT_PREVIEW", False)
# 前端目录（前后端分离）：默认仓库根 frontend/，可用 ZCODE_FRONTEND_DIR 指向
# 独立部署目录（线上 /data/zcode-hub/frontend）；包内 statics 仅作兜底
FRONTEND_DIR = _resolve_path(
    "ZCODE_FRONTEND_DIR",
    "frontend" if (ROOT_DIR / "frontend").is_dir() else str(Path(__file__).resolve().parent / "statics"),
)

# ── 服务 ─────────────────────────────────────────────────────────────────────
PORT = _int("ZCODE_PORT", 3000)
HOST = os.getenv("ZCODE_HOST", "0.0.0.0")

# ── 鉴权 ─────────────────────────────────────────────────────────────────────
# 管理面失败锁定是否采信 cf-connecting-ip/x-real-ip 代理头（2026-11-21 review
# P1 信任边界）：true 仅当部署处于可信反向代理之后（CF Tunnel / nginx，由代理
# 覆写真实客户端 IP）；缺省 false = 用 socket 对端地址，直连部署上客户端伪造头
# 无法绕过 admin/gateway key 的失败锁定。tebi canonical 部署（127.0.0.1 + CF
# Tunnel）须显式设 true 才能按真实公网客户端 IP 锁定。
TRUST_PROXY_HEADERS = _bool("ZCODE_TRUST_PROXY_HEADERS", False)

# 后台管理密码默认值，首次启动写入 data/accounts.db，之后以数据库（meta 表）为准。
# 强度闸（2026-11-21 review P1）：缺省 "zcode" 5 字符弱口令 + 失败锁定绕过面 =
# 暴露部署上可被秒猜（export 端点明文导出全部 JWT/apiKey = 整机接管）。env 显式
# 设置也过同款强度校验（与后台 PUT ≥12 字符口径一致）；不达标时生成随机 key
# 打印一次（jupyter token 风格），弱口令永不落库。
_DEFAULT_ADMIN_KEY = os.getenv("ZCODE_ADMIN_KEY", "zcode")


def _admin_key_ok(key: str) -> bool:
    return len(key.strip()) >= 12


if _admin_key_ok(_DEFAULT_ADMIN_KEY):
    DEFAULT_ADMIN_KEY = _DEFAULT_ADMIN_KEY.strip()
else:
    import secrets as _secrets

    DEFAULT_ADMIN_KEY = _secrets.token_urlsafe(18)
    if _DEFAULT_ADMIN_KEY.strip() and _DEFAULT_ADMIN_KEY.strip() != "zcode":
        # 用户显式给了 env 但不达标：说明原因并拒绝采用（静默换随机值会让
        # 运维拿着 env 里的弱 key 登录失败排查半天）
        print(f"[zcode-hub] ZCODE_ADMIN_KEY 强度不足（需 ≥12 字符），已生成随机初始密钥："
              f"{DEFAULT_ADMIN_KEY}", flush=True)
    else:
        print(f"[zcode-hub] 未设置 ZCODE_ADMIN_KEY，随机初始后台密钥（请尽快在后台修改）："
              f"{DEFAULT_ADMIN_KEY}", flush=True)

# ── 验证码 ───────────────────────────────────────────────────────────────────
# 预解 token 池。真浏览器求解重（单枚 10–40s、Chromium 数百 MB），池收敛为 1/2
#（TTL 95s → 稳态约 95s 解一枚，Chromium 占空比 ~10–40%）；回滚 legacy 可调大。
CAPTCHA_POOL_MIN = _int("CAPTCHA_POOL_MIN", 1)        # 目标库存（低于则补）
CAPTCHA_POOL_MAX = _int("CAPTCHA_POOL_MAX", 2)        # 池上限
CAPTCHA_TOKEN_TTL = _int("CAPTCHA_TOKEN_TTL", 95_000) # 单枚 token 最大可用时长（ms；上游实际 ~2min）
CAPTCHA_CONFIG_CACHE_TTL = _int("CAPTCHA_CONFIG_CACHE_TTL", 600_000)  # ms

# 验证码求解（真浏览器跑阿里云官方无痕 SDK，对齐 zcode-switch captcha.js。
# happy-dom 路线 2026-09 起被风控「unusual activity」全拒，solver.js 仅留作
# 回滚：ZCODE_CAPTCHA_SOLVER=legacy）
# slidex（2026-11-16 起，缺省）：playwright + slidex aliyun-captcha-js provider
# （z.ai 站点实测内化的求解内核）。根修 Chrome --proxy-server 不支持带凭证代理
# URL（ERR_NO_SUPPORTED_PROXIES）导致的求解盲区——playwright context 级 proxy
# 原生支持 user:pass@host:port，token 出口 = 请求出口铁律不变。
# pw = 旧 puppeteer 路线（ZCODE_CAPTCHA_SOLVER=pw 回滚用）。
NODE_PATH = os.getenv("ZCODE_NODE_PATH", "node")
CAPTCHA_SOLVER_DIR = ROOT_DIR / "captcha_node"
# remote（2026-12-05）：Chromium 求解卸载到算力足够的内网主机（现网 tebi，
# captcha_node/solver_server.py）。hub 把账号绑定的出口代理 URL 原样发给求解机，
# 求解机用同一出口解——token 出口 = 请求出口铁律不变。动机：google-vps-next
# （e2-micro 958MiB / 0.25 vCPU）本机求解恒超 240s 被 SIGKILL（12-05 00:04–00:17
# 两次领取 × 2 次求解全灭），活动套餐投放看得见也领不了。
CAPTCHA_SOLVER_MODE = (os.getenv("ZCODE_CAPTCHA_SOLVER", "slidex").strip().lower() or "slidex")
CAPTCHA_SOLVER_PY = CAPTCHA_SOLVER_DIR / "slidex_runner.py"
CAPTCHA_SOLVER_JS = CAPTCHA_SOLVER_DIR / (
    "solver.js" if CAPTCHA_SOLVER_MODE == "legacy" else "solver_pw.js"
)
# 远程求解服务地址与 Bearer 口令（mode=remote 必填；口令与求解机 SOLVER_TOKEN 同值）
CAPTCHA_REMOTE_URL = (os.getenv("ZCODE_CAPTCHA_REMOTE_URL", "").strip())
CAPTCHA_REMOTE_TOKEN = (os.getenv("ZCODE_CAPTCHA_REMOTE_TOKEN", "").strip())
# 远程调用 HTTP 超时 = 求解超时 + 本余量（求解机自己先在超时点 SIGKILL runner 并回
# 归因，hub 侧只需多留网络往返与收尾时间）
CAPTCHA_REMOTE_GRACE = _int("ZCODE_CAPTCHA_REMOTE_GRACE", 20)
# 求解机并发槽满 / 内存闸值拒绝（503 REMOTE_BUSY / MEM_GUARD）后的退避秒数：
# 不计入超时型止损（不是环境级失败，是排队信号）
CAPTCHA_REMOTE_BUSY_WAIT = _float("ZCODE_CAPTCHA_REMOTE_BUSY_WAIT", 5.0)
if CAPTCHA_SOLVER_MODE == "remote" and not (CAPTCHA_REMOTE_URL and CAPTCHA_REMOTE_TOKEN):
    print("[settings] 警告: ZCODE_CAPTCHA_SOLVER=remote 但未配置 "
          "ZCODE_CAPTCHA_REMOTE_URL / ZCODE_CAPTCHA_REMOTE_TOKEN，求解将响亮失败", flush=True)
# Chromium 可执行文件（solver_pw.js 用；env 可覆盖，缺省按常见路径探测）
CHROMIUM_PATH = os.getenv("ZCODE_CHROMIUM_PATH", "/usr/local/bin/chromium")
CAPTCHA_SOLVE_RETRIES = _int("ZCODE_CAPTCHA_RETRIES", 4)
# 领取链求解重试上限（2.7.68 预算解耦）：messages 池路径保持 CAPTCHA_SOLVE_RETRIES
# （求解是热路径可用性兜底，跑满预算值得）；claim 一小时一轮 × 11 号串行，单号
# 跑满 4×240s ≈ 16 分钟会把整晚窗口吃穿（11-16~11-18 三晚 0 成功的结构性放大器，
# opslog 实测轮内 19:11→20:25 逐号串行）。领取路径缺省 2 次，env 可覆盖。
CAPTCHA_CLAIM_SOLVE_RETRIES = max(_int("ZCODE_CAPTCHA_CLAIM_RETRIES", 2), 1)
# 连续 N 次超时型归因即止损（2.7.68）：DEGRADED 是环境级判定（单次即止），
# 但 DEADLINE / TRACELESS:TIMEOUT / EXC:TimeoutError / SETUP:TimeoutError /
# 求解进程超时这些链式超时形态此前不命中任何止损——每号照样跑满 4×240s
# （11-18 opslog：159 次求解 0 成功，主形态即链式超时）。连续 2 次（换过
# context/进程仍超时）= 环境级失败，第 3 次起不再白烧。1 = 首次超时即止。
CAPTCHA_TIMEOUT_GIVEUP_AFTER = max(_int("ZCODE_CAPTCHA_TIMEOUT_GIVEUP_AFTER", 2), 1)
# 每次求解超时（秒）：真浏览器含 launch（内存压力下可 30s+）+ SDK 加载 + 无痕验证，
# 且 solver 进程内自旋重试 3 次（约 40s×3），须容得下
CAPTCHA_SOLVE_TIMEOUT = _int("ZCODE_CAPTCHA_TIMEOUT", 240)
# 同时运行的求解器进程上限（含预热与热路径现解）。每次求解是一个真 Chromium
# （数百 MB + 单核），池空突发时若无上限会按并发请求数同时拉起 N 个浏览器，
# 在 1–2GB 小机上直接把内存打满（2.7.33）。超出的求解排队，而不是并行。
# mode=remote 时本闸只限「同时在飞的远程求解数」，应 ≤ 求解机 SOLVER_MAX_CONCURRENCY。
# env 键 = ZCODE_CAPTCHA_MAX_SOLVES。兼容别名 ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES：
# 2026-12-05 生产实证——运维按代码常量名往 env 写了该键，代码不读 → 「降到 1」的
# 缓解项静默空操作（并发仍是 2）。两键都设时以规范键为准。
CAPTCHA_MAX_CONCURRENT_SOLVES = max(1, _int(
    "ZCODE_CAPTCHA_MAX_SOLVES", _int("ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES", 2)))
# 预热哪个出口的 token 池：空 = 跟随 messages 上游的实际出口（推荐）。
# 可强制 "proxy" / "direct"；非预热出口按需现解（claim 一小时一轮，够用）。
CAPTCHA_POOL_EGRESS = (os.getenv("ZCODE_CAPTCHA_POOL_EGRESS", "").strip().lower() or "")

# ── 用量监控 ─────────────────────────────────────────────────────────────────
# 后台自动刷新账号额度的间隔（秒）。0 表示关闭后台轮询，仅按需刷新。
# 默认 1800（2.6.5 整改）：zcode-switch 参照系下额度查询是用户开界面才触发
# （人节奏，日均几十次）；60s 轮询 ≈ 每号每天 4300+ billing 请求，是风控
# 「unusual activity」的主信号源（vault「billing 连续查询易触发拦截」落地）。
QUOTA_REFRESH_INTERVAL = _int("ZCODE_QUOTA_REFRESH_INTERVAL", 1800)
# 成功对话后计费刷新的最小间隔（秒）：billing/* 连续查询易触发上游拦截，
# 每条消息都刷是流量放大器，与 monitor 轮询共享 last_checked_at 去抖。
BILLING_REFRESH_MIN_INTERVAL = _int("ZCODE_BILLING_REFRESH_MIN_INTERVAL", 60)
# ── 上游错误重试 / 冷却（参数可设定）─────────────────────────────────────────
# 429 频控：账号不冷却，原地等待后重试，耗尽后换下一个账号（账号保持可用）
RETRY_429_TIMES = _int("ZCODE_RETRY_429_TIMES", 5)       # 429 重试次数
RETRY_429_WAIT = _int("ZCODE_RETRY_429_WAIT", 60)        # 429 重试等待秒数（上游 Retry-After 优先）
RETRY_429_WAIT_MAX = _int("ZCODE_RETRY_429_WAIT_MAX", 120)  # Retry-After 采信上限（防吊死客户端）
# 429/code 3009「model concurrency limit exceeded」是并发争用而非频控：上游没有
# Retry-After，等 60s 纯属浪费（槽位早空了）。这类回短退避，配 jitter 打散重试。
RETRY_429_CONCURRENCY_WAIT = _int("ZCODE_RETRY_429_CONCURRENCY_WAIT", 3)
# 并发族重试指数退避：第 n 次重试等 base * 2^(n-1)，封顶此值（2026-11-15 生产
# 数据：935 次重试 1/5→5/5 线性分布说明恒定 3s 有一半在白等——前两次快路径
# 不变，后三次给槽位真正释放的时间，减少空转到耗尽换号）。
RETRY_429_CONCURRENCY_WAIT_MAX = _int("ZCODE_RETRY_429_CONCURRENCY_WAIT_MAX", 30)
# 并发族连败提前止损（2.7.54）：同号连续 N 次并发族 429（重试中途无自愈）=
# 上游排队队列已满，继续耗完 RETRY_429_TIMES 退避序列（3+6+12+24+30 ≈ 75s）
# 是让客户端干等——立即止损换号（store.select 零等待）或切 Key 回退。
# 2 = 第 3 次连败即止损（前两轮保留快路径：单次抖动自愈成本低于换号重连）。
# 0/负 = 关闭（回 2.7.53 旧行为）。
CONCURRENCY_GIVEUP_AFTER = _int("ZCODE_CONCURRENCY_GIVEUP_AFTER", 2)
# 429/code 1302/1303「真限流」（Z.ai 频控，magpie 同源实证）：与并发争用相反，
# 原地重试只会加重——账号休息该时长（秒），请求下沉下一渠道/换号
RATE_LIMIT_COOLDOWN = _int("ZCODE_RATE_LIMIT_COOLDOWN", 60)
# Key 通道 1113「无资源包」（永久态）后的选号冷却（秒）：不冷却的话每个请求
# 都会重选该号去撞一次必然失败的 1113（2026-11-11 线上实证：151 个请求 =
# 151 次白烧上游调用）。进程内记忆，重启后自动重探一次
KEY_NO_BALANCE_COOLDOWN = _int("ZCODE_KEY_NO_BALANCE_COOLDOWN", 3600)
# Plan 通道模型级额度耗尽（1005 exceed quota limit）后的选号冷却（秒）：
# 同号不同模型额度独立（旗舰 1005 时 Flash 可能仍有大量余量），不按模型记
# 的话点名单一模型的请求会把全池每号撞一遍 1005 才 503（2026-11-12 线上
# 实证）。TTL 到期或 billing 刷新确认有可用窗口时自动重探/清除
PLAN_MODEL_EXHAUST_COOLDOWN = _int("ZCODE_PLAN_MODEL_EXHAUST_COOLDOWN", 1800)
# 5xx 等一般错误：重试，耗尽后账号冷却 COOLING_SECONDS 并换下一个账号
RETRY_5XX_TIMES = _int("ZCODE_RETRY_5XX_TIMES", 3)       # 5xx 重试次数
RETRY_5XX_WAIT = _int("ZCODE_RETRY_5XX_WAIT", 5)         # 5xx 重试等待秒数
# 限流（cooling）冷却时长（秒）——仅 5xx 重试耗尽使用
COOLING_SECONDS = _int("ZCODE_COOLING_SECONDS", 300)
# 连接失败单独冷却（秒，2026-11-14 per-account 优化）：连接失败是**出口链路
# 瞬态**（mihomo↔家宽线抖动），不是账号故障——300s 的账号级冷却会让高峰期
# 白白少一个号（实测 20 并发下 30 分钟 5 次 → 任意时刻 1-2 个号在空冷却）。
# 60s 足够住宅线抖动恢复；5xx（上游过载）仍走 COOLING_SECONDS。
CONNECT_FAIL_COOLDOWN = _int("ZCODE_CONNECT_FAIL_COOLDOWN", 60)
# 风控（3012/405「unusual activity」）指数退避冷却：实测为频道级瞬时频控
#（同号同刻 billing 正常、数小时自愈），冷却自动恢复；累计 RISK_BAN_STRIKES
# 次才升级为禁用（人工恢复）。冷却期零上游流量（is_cooling 全通道门禁）。
RISK_COOLDOWN_BASE = _int("ZCODE_RISK_COOLDOWN_BASE", 900)    # 首次冷却秒数
RISK_COOLDOWN_MAX = _int("ZCODE_RISK_COOLDOWN_MAX", 86400)    # 冷却上限（24h）
RISK_BAN_STRIKES = _int("ZCODE_RISK_BAN_STRIKES", 4)          # 窗口内累计命中达到即禁用
RISK_STRIKE_DECAY_SECONDS = _int("ZCODE_RISK_STRIKE_DECAY_SECONDS", 7 * 86400)
# 距上次风控命中超过该窗口则 strikes 重新起算：跨月偶发命中不累积成禁用
RISK_AUTO_ROTATE = _bool("ZCODE_RISK_AUTO_ROTATE", True)
# 风控升级禁用时自动换发设备指纹（新 SKU + 新 device_mid）并后台补跑安装序
# ——「风控后换设备重生」语义自动化，账号重新启用时即全新身份
# 上游读空闲超时（秒）：httpx read 超时是「相邻 chunk 之间」的空闲上限。原为
# read=None——挂死的上游会无限占用账号并发槽 + 闸门槽 + 客户端连接（2026-11-14
# review）。600s 远大于长思考的实际间隙，足以兜底任何真实 stall。
UPSTREAM_READ_TIMEOUT = _int("ZCODE_UPSTREAM_READ_TIMEOUT", 600)

# ── 进程级上游闸门（只作用于 zcode-plan 渠道，见 app/gate.py）────────────────
# 默认关闭速率/在飞两项：多出口/多实例部署下全局速率应由外层网关决定；单出口
# 小池部署可按 magpie 实证打开（Start Plan 约 18 请求/分钟、在飞 ≤ 3~8 更稳）。
GATE_RATE_PER_MIN = _int("ZCODE_GATE_RATE_PER_MIN", 0)     # 每分钟请求预算，0=关闭
GATE_MAX_INFLIGHT = _int("ZCODE_GATE_MAX_INFLIGHT", 0)     # 全池在飞上限，0=关闭
# 边缘 405（IP 封禁）后全进程暂停 plan 渠道的秒数（magpie 实测封禁 1–2 小时，
# 3 分钟只是「先别再撞」；窗口过后请求会重新探测，封禁仍在则再次触发）
GATE_EDGE_HOLD_SECONDS = _int("ZCODE_GATE_EDGE_HOLD_SECONDS", 180)
# 忙碌断路器（busy-hold，Magpie BUSY_N/BUSY_WINDOW/BUSY_HOLD 同款，默认开）：
# 3008 在短退避重试后**仍然** 3008（真饱和；一次重试就过去的瞬态争用不计）
# 在 GATE_BUSY_WINDOW_SECONDS 窗口内累计 GATE_BUSY_THRESHOLD 次，全进程暂停
# plan 渠道 GATE_BUSY_HOLD_SECONDS 秒——封禁前先降速（magpie 实证：重试吸收
# ~90% 的 3008，上层无感不降速，3–7 分钟后地址被封 1–2 小时）
GATE_BUSY_THRESHOLD = _int("ZCODE_GATE_BUSY_THRESHOLD", 5)
GATE_BUSY_WINDOW_SECONDS = _int("ZCODE_GATE_BUSY_WINDOW_SECONDS", 60)
GATE_BUSY_HOLD_SECONDS = _int("ZCODE_GATE_BUSY_HOLD_SECONDS", 180)
# 套餐窗口闸门（pool-hold，2026-11-12）：全池账号都有「过期后实查确认枯竭」
# 证据且无未来窗口时，快速拒绝 messages（不白撞 5 轮账号×验证码）。hold 上限
# 防吊死客户端（无未来窗口时按上限兜底）；0 = 关闭闸门。判定/解除口径见
# models.Account.next_window_start 与 quota.fetch_quota 的恢复分支
GATE_POOL_HOLD_MAX_SECONDS = _int("ZCODE_GATE_POOL_HOLD_MAX", 3600)
# 证据链补查的进程级节流（2.7.31 review 整改）：真空期上游 balances 为空时
# （2026-11-12 线上实锤：22:49 refresh 跑了但 verified_at 没动——quota_map
# 空 → 证据点不打 → 账号永远 stale），若无节流每条请求都会对全池 stale 号
# spawn billing 实查，60s 去抖挡不住「每分钟一轮 × 整个真空期」的持续轰炸
# （fetch_quota 一次 = 3 条 GET，是 monitor 1800s 节奏的 60 倍，vault 明载
# billing 连续查询易触发拦截，403 还会把号标 INVALID）。首探立即、后续每
# 号最多按此间隔重探；balances 一旦列出窗口，一轮实查即闭合证据链
GATE_POOL_PROBE_MIN_SECONDS = _int("ZCODE_GATE_POOL_PROBE_MIN", 300)
# 证据链补查的后台刷新单轮并发上限（2026-12-01 生产实证：全池 324 号 stale 时
# 同秒各起一个 fetch_quota client，出口全死 → 20s 后 966 条 billing 连接齐超时；
# 每号 ~1.5MB 堆不随 close 归还，RSS 一分钟 121→601MB）。缺省对齐
# refresh_accounts 的 8（同一 billing 风控预算）。0/负 = 1
GATE_POOL_PROBE_CONCURRENCY = max(_int("ZCODE_GATE_POOL_PROBE_CONCURRENCY", 8), 1)

# 单账号并发上限。上游 ZCode 单账号并发写死 3（用户 2026-11-13 口径，此前的
# 「2」为当时实测保守值）——本地 cap 高于它只会常态化吃 3008 短退避，故取 3：
# 超限自动切下一账号。不读 ZCODE_ACCOUNT_CONCURRENCY，也不走后台 meta 覆盖
# （2→10→3 纠正：上游 ZCode 单账号并发写死 3，本地闸必须同值，放更宽只会吃 3008）
ACCOUNT_CONCURRENCY = 3

# 选号余额平局带（2.7.53）：相对容差——候选 j 比 k 富出超过此比例才算「显著
# 更富」（带外直接胜出），带内视为同档交还轮换偏移。精确整数比较下快照间
# 必有微小漂移（used 逐请求累加），轮换将永远被余额排序压过（tebi 实证：
# 9 号全在 2.83~2.96 亿档、差距 <5%，连选 8 次恒中同一号）。5% 的取值依据：
# 快照漂移远小于此（单请求用量 ~0.001%），真实档位差远大于此（档外号 94% vs
# 首富 100%）。env 可覆盖：档位分层过细（轮换面变小）时运维可放宽。
# 平局容差带（2026-11-21 review P3：此前裸 float() 是全模块唯一不做容错的数值
# env——脏值 import 期崩启动；负数还会让 store.select 的容差判定语义反转）
SELECT_TIE_TOLERANCE = max(0.0, _float("ZCODE_SELECT_TIE_TOLERANCE", 0.05))
# ── per-account 出口隔离（2.7.36，需求 = 每账号一个独立 IP 互相隔离）──────────
# 依据：①上游按出口 IP 风控（magpie 实证：同 IP 同时用 3 个账号即触发边缘
# 405 封地址，2 个不封——共享出口下 7 号远超红线）；②3008 风暴全池均匀爆发
# = 上游按 IP 维度限并发的实证。开关关闭时全链路走共享出口现状（行为零变化）。
# listener 池 = 逗号分隔的 mihomo listener URL（tebi 上 11031-11037 各钉一个
# pigeonw 节点）；账号入池/启动补分配时领取，随 data blob 持久化。
PER_ACCOUNT_EGRESS = _bool("ZCODE_PER_ACCOUNT_EGRESS", False)
EGRESS_LISTENERS = [u.strip() for u in os.getenv("ZCODE_EGRESS_LISTENERS", "").split(",") if u.strip()]
# 出口供给源（2.7.39 Mode B 灰度）：listeners = 本地 mihomo listener 池（现状）；
# tetherpool = 账号绑定 TetherPool 分配（每账号独立 IP，数据面走 :9101 网关，
# 云端池 1553 us-west 节点）。灰度名单 = 账号名逗号分隔，空 = 全量。
EGRESS_SUPPLY = (os.getenv("ZCODE_EGRESS_SUPPLY", "listeners").strip() or "listeners").lower()
if EGRESS_SUPPLY not in ("listeners", "tetherpool"):
    # 拼错静默回落 listeners = 灰度开关形同虚设（review 2026-11-15）——显式
    # 纠偏 + 告警留痕
    print(f"[settings] 警告: ZCODE_EGRESS_SUPPLY={EGRESS_SUPPLY!r} 非法，回落 listeners",
          file=sys.stderr)
    EGRESS_SUPPLY = "listeners"
TP_API = os.getenv("ZCODE_TP_API", "http://127.0.0.1:9100").strip()
TP_GATEWAY = os.getenv("ZCODE_TP_GATEWAY", "127.0.0.1:9101").strip()
TP_TOKEN_FILE = os.getenv("ZCODE_TP_TOKEN_FILE", "/personal/tebi-zcode-hub/tetherpool_token")
TP_SERVICE = os.getenv("ZCODE_TP_SERVICE", "zcode-hub").strip()
TP_REGION = os.getenv("ZCODE_TP_REGION", "us-west").strip()
TP_TYPE = os.getenv("ZCODE_TP_TYPE", "clash_proxy").strip()
TP_TIER = os.getenv("ZCODE_TP_TIER", "standard").strip()
TP_GRAY_ACCOUNTS = [g.strip() for g in os.getenv("ZCODE_TP_GRAY_ACCOUNTS", "").split(",") if g.strip()]
TP_REBALANCE_DEBOUNCE = _int("ZCODE_TP_REBALANCE_DEBOUNCE", 120)
# 失败终态恢复轮的短退避（2026-11-22 review P1）：rebalance 3+1 轮全败后 TP
# 绑定遗留在死候选上，下一健康轮（300s）前是确认服务空窗——首轮失败立即
# 退避该秒数后绕过去抖做一次恢复轮（就地自愈窗口），仍失败才交还健康循环。
# 短退避避免对 TP 分配器背靠背连打；0/负 = 无退避立即重试。
TP_REBALANCE_RETRY_DELAY = _int("ZCODE_TP_REBALANCE_RETRY_DELAY", 5)
# 网关级故障熔断（2.7.68）：一次 rebalance 内连续 N 个候选都「探针连接级失败
# （st=0）」= 本地网关（EasyTier→TP 9101）故障而非节点问题——继续 acquire/
# 探针只会全池 churn 并把 egress_node 改写到从未探通的候选（11-18 晚 EasyTier
# 崩溃重启期实测形态）。命中即中止本轮 rebalance 并显式告警。1 = 首个连接失败
# 即熔断（最保守）；0/负 = 关闭（旧行为）。
TP_GATEWAY_FAIL_ABORT = max(_int("ZCODE_TP_GATEWAY_FAIL_ABORT", 2), 0)
# 启动时 TP 孤儿分配对账（2.7.68）：allocs 里 zh-<id> 不在本库账号集合 → 逐个
# release。11-17 实查 27 个分配 16 个陈旧（历史删除账号），删除释放只堵新增
# 不清存量；对账从源头回收占位。默认开。
TP_ORPHAN_RECONCILE = _bool("ZCODE_TP_ORPHAN_RECONCILE", True)
# 周期巡检间隔（2026-11-21 迭代 review P2）：IP-Pool 数据面 auto_rehome / gateway
# persist 随时改写绑定，reconcile 不再是启动单次——共占/漂移存量按此间隔回收。
TP_RECONCILE_INTERVAL = max(_int("ZCODE_TP_RECONCILE_INTERVAL", 1800), 300)
TP_HEALTH_INTERVAL = max(_int("ZCODE_TP_HEALTH_INTERVAL", 300), 30)  # 下限防 0 自旋
# 健康探针连续失败多少轮才 rebalance（2026-11-15 生产数据：03:48/04:13 探针
# 链路秒级抖动各连坐 4/3 个账号齐换绑 = 无谓出口 IP churn）。单轮失败只
# 留痕，连续 N 轮（跨 ≥N 个间隔）仍失败才判定节点真死。
TP_HEALTH_FAIL_THRESHOLD = max(_int("ZCODE_TP_HEALTH_FAIL_THRESHOLD", 2), 1)
# 健康检查单轮并发上限（2026-11-30 生产实证：listeners 模式 ~320 账号同一秒
# 全量派发 → 到 relay 的 324 条连接同时在飞、Send-Q 堵 ~45s 后 253 账号同秒
# 齐判探针失败连环冷却；每只在飞探针 ~3MB 堆且不随 close 归还，RSS 平台
# 649~683MB）。信号量封顶同时在飞的探针数，其余排队。0/负 = 1。
TP_HEALTH_CONCURRENCY = max(_int("ZCODE_TP_HEALTH_CONCURRENCY", 16), 1)
# 阿里云验证码 CDN 路由验收（2026-11-18 1117 全灭复盘新增维度）：TP 验收/
# 健康探针此前只测 zcode.z.ai——teleapi 节点对 o.alicdn.com 路由劣化（实测
# 9.9~31.9s/资源，直连 0.15s）照样「JSON-APP 放行」，验证码 SDK 引导/
# traceless 后端签名全部超时 → len-76 无 securityToken 降级 stub（2.7.60
# 拒收）→ popup 兜底渲染不出 → claim 求解全灭。换绑候选与健康判定新增
# alicdn 维度：超阈值/失败 = 拒收该候选（不 ban——路由差≠信誉烂，ban 会
# 白白烧池子）。缺省 5.0s = 实测最慢可用档（3.5~5s）上界：再慢即判不合格。
EGRESS_ALICDN_MAX_SECONDS = _float("ZCODE_EGRESS_ALICDN_MAX", 5.0)
EGRESS_ALICDN_PROBE_TIMEOUT = _int("ZCODE_EGRESS_ALICDN_PROBE_TIMEOUT", 12)
# claim IP 信誉驱动重试（2026-11-17 深度迭代收编）：信誉型失败（403 风控文案/
# 3007/验证码求解失败）换绑重试上限与间隔。间隔给 TP ban/新 allocation 生效
# 留缓冲；求解单次可达分钟级，上限过大会让 claim 轮拖长（见 2.7.50 review）。
CLAIM_EGRESS_RETRIES = max(_int("ZCODE_CLAIM_EGRESS_RETRIES", 2), 0)
CLAIM_EGRESS_RETRY_DELAY = _float("ZCODE_CLAIM_EGRESS_RETRY_DELAY", 20.0)
# 领取轮级 wall-clock 预算（秒，2.7.68）：单号最坏 ≈90 分钟（求解长尾 × 换绑链），
# 11 号串行会把 19-23 点窗口吃穿、轮尾下一拍已出窗。预算到点后剩余账号本轮跳过
# （下拍自然续领），保证轮在窗口内收尾。0/负 = 不限（旧行为）。缺省 2700s（45min）
# = interval 3600s 内留出健康余量。
CLAIM_ROUND_BUDGET = _float("ZCODE_CLAIM_ROUND_BUDGET", 2700.0)
# 领取轮账号并发数（2.7.68）：轮内逐号串行是三天 0 成功的吞吐瓶颈；求解进程级
# 上限（CAPTCHA_MAX_CONCURRENT_SOLVES）与 TP rebalance 互斥（per-account lock）
# 都有自己的全局闸，这里的并发只是调度并行度，不会放大浏览器/上游压力。
# 2.7.83 起缺省 10：激活上报/billing preview/claim POST 都是纯 HTTP（每号独立
# 出口），多数号止步于「无投放套餐」根本不走验证码；验证码求解仍受
# CAPTCHA_MAX_CONCURRENT_SOLVES（缺省 2，tebi 2C/4G 无 swap）全局闸排队，
# 不会因此同时拉起 10 个 Chromium。手动 POST /admin/api/claim job 同口径。
CLAIM_ROUND_CONCURRENCY = max(_int("ZCODE_CLAIM_ROUND_CONCURRENCY", 10), 1)
# 手动 POST /admin/api/claim 的响应预算（秒，2.7.68）：预算内跑完多少号就返回
# 多少号的结果，剩余账号转后台 job 继续执行（GET /admin/api/claim/{job_id} 续查）。
# 缺省 90s——CF Tunnel 100s 硬超时之内，客户端永不 524。
CLAIM_API_BUDGET = _float("ZCODE_CLAIM_API_BUDGET", 90.0)
# 套餐自动领取轮间隔（秒）：周期对全部可打 billing 的 JWT 账号轮一遍
# preview + 领取（有可领套餐才补激活上报，见 claim.auto_claim_all_plans）。
# 默认 3600（2.6.5 整改）：zcode-switch 参照系下 preview/领取只在用户点界面
# 时触发；10 分钟轮次 + 每轮 app_launch 上报是标记不消退的帮凶。0 = 关闭轮次，
# 仅入池/手动触发。运行期可在后台设置改（meta 表即时生效）
CLAIM_ROUND_INTERVAL = _int("ZCODE_CLAIM_ROUND_INTERVAL", 3600)
# 领取窗口（北京时间小时，逗号分隔；空/"*" = 全天）。上游套餐按天投放，
# 用户侧实证每天 19:00 放量——窗口外轮询只会空转 preview。
CLAIM_ROUND_HOURS = os.getenv("ZCODE_CLAIM_ROUND_HOURS", "19")
# 放量窗口加密复查（2026-12-05，缺省关）：领取轮每小时整点只跑一遍，整点未放量
# （实证 11-27 19:00:06–19:03:03 全池「无投放」，19:10 起才见投放）或瞬态失败
# 都要等下一小时；而 WEEKEND BUILD 这类活动是 19:00 开领、先到先得，等不起。
# 开启后，加密小时整点后的 CLAIM_BURST_WINDOW 秒内按 CLAIM_BURST_INTERVAL 网格
# 加跑复查轮（preview + touch 各 1 次/号；激活上报有每日去重门不放大）。
# 每号复查节奏 = 一对请求 / INTERVAL，须不明显快于官方客户端 touch 轮询
# （本机 4.1.2 实测 3–11 分钟一次；1 秒内连发第 5 次触发 429）。
# INTERVAL 0 = 关闭（保持「领取轮 3600s」已拍板节奏，现网显式开 300）。
CLAIM_BURST_INTERVAL = max(_int("ZCODE_CLAIM_BURST_INTERVAL", 0), 0)
CLAIM_BURST_WINDOW = _int("ZCODE_CLAIM_BURST_WINDOW", 1800)
# 加密复查生效的小时（北京时间，逗号分隔）。放量只在 19 点，而窗口小时常含
# 跟补时段（现网 0,7,8,19-23）——逐窗口小时加密等于把 touch 轮询放大数倍。
# 空 = 跟随窗口小时；全天模式（无窗口）下空 = 仅 19 点。
CLAIM_BURST_HOURS = os.getenv("ZCODE_CLAIM_BURST_HOURS", "")
CLAIM_BURST_DEFAULT_HOUR = 19  # 用户侧实证每天 19:00 放量

# ── 上游端点 ─────────────────────────────────────────────────────────────────
# 上游端点：默认值统一收口在 constants.py，环境变量仅作覆盖
UPSTREAM = {
    "zai": os.getenv("ZAI_UPSTREAM_URL", constants.MESSAGES_URLS["zai"]),
    "zai_fallback": os.getenv("ZAI_FALLBACK_URL", constants.MESSAGES_URLS["zai_fallback"]),
    "bigmodel": os.getenv("BIGMODEL_UPSTREAM_URL", constants.MESSAGES_URLS["bigmodel"]),
}

# 跨 provider 降级顺序（Magpie 模式）：当前 provider 池无可用号时按此顺序下沉。
# 首个为默认路由 provider；裸模型名与 zai/ 前缀均落在 providers[0]。
PROVIDER_FALLBACK_ORDER = tuple(
    os.getenv("ZCODE_PROVIDER_FALLBACK_ORDER", "zai,bigmodel").replace(" ", "").split(",")
) if os.getenv("ZCODE_PROVIDER_FALLBACK_ORDER") else ("zai", "bigmodel")

# ZCode 计费 / 额度查询端点
ZCODE_BILLING_BASE = constants.BILLING_BASE
# 官方更新清单端点（测试时指向 Mock 上游）
ZCODE_MANIFEST_URL = os.getenv("ZCODE_MANIFEST_URL", constants.ELECTRON_MANIFEST_URL)
# 官方版本自动探测间隔（秒，默认 12 小时）
VERSION_CHECK_INTERVAL = _int("ZCODE_VERSION_CHECK_INTERVAL", 43200)
# 是否自动将客户端伪装对齐至官方最新版本
AUTO_SYNC_CLIENT_VERSION = _bool("ZCODE_AUTO_SYNC_CLIENT_VERSION", True)
# messages 通道强制直连（2026-11-04 线上实证：env 代理出口 GCP IP 被上游持续
# 标记——messages 走代理 17h+ 零成功（3012 unusual activity），而同账号
# billing/claim/telemetry 直连全部正常。切直连统一全链路出口，消除
# 「CN billing + US messages」双 IP 异常信号；captcha 签发出口由 gateway
# 的同一 egress tag 驱动自动对齐（app/egress.py「token 出口=请求出口」）。
MESSAGES_FORCE_DIRECT = _bool("ZCODE_MESSAGES_FORCE_DIRECT", False)
# 网关密钥未配置时是否放行（默认拒：未配置 = 公开代理，任何人可白嫖账号池）。
# 仅本地开发/测试可显式打开；生产请务必在后台设置 Gateway API Key（2.7.33）。
GATEWAY_ALLOW_NO_KEY = _bool("ZCODE_GATEWAY_ALLOW_NO_KEY", False)
# 前后端分离跨域白名单（2.7.34）：前端部署到独立源（GitHub Pages/CF Pages/独立
# nginx）时填该源，逗号分隔；默认空 = 仅同源（不输出 CORS 头）。鉴权是纯
# Bearer 头（无 cookie），跨域无 CSRF 面。
CORS_ORIGINS = os.getenv("ZCODE_CORS_ORIGINS", "")
# billing/claim 链路出口（2026-11-13 tebi 线上实证）："direct"（历史缺省，
# GCP 类大厂 ASN 直连可用）或 "proxy"（机房小 ASN 直连 IP 被 billing 风控
# 拒——preview 空投放/429、验证码 token 3007；走家宽代理 3/3 号立即可领）。
# 覆盖四处：_billing_request / report_activation（trust_env）、claim 验证码
# egress tag——三者必须同出口，token 与请求 IP 不一致会被判 unusual activity。
BILLING_EGRESS = (os.getenv("ZCODE_BILLING_EGRESS", "direct").strip().lower() or "direct")
if BILLING_EGRESS not in ("direct", "proxy"):
    BILLING_EGRESS = "direct"
# 营销触达 / 活动投放查询端点（测试时指向 Mock 上游）
ZCODE_MARKETING_TOUCH_URL = os.getenv("ZCODE_MARKETING_TOUCH_URL", constants.MARKETING_TOUCH_URL)
ZCODE_MARKETING_TOUCH_ACTION_URL = os.getenv(
    "ZCODE_MARKETING_TOUCH_ACTION_URL", constants.MARKETING_TOUCH_ACTION_URL,
)
# 激活事件上报（测试时指向 Mock 上游）
ZCODE_EVENT_REPORT_URL = os.getenv("ZCODE_EVENT_REPORT_URL", constants.EVENT_REPORT_URL)

# OAuth 与兑换链 origin（测试时指向 Mock 上游）
OAUTH_API_BASE = os.getenv("ZCODE_OAUTH_API_BASE", constants.ZCODE_ORIGIN + "/api/v1")
ZAI_EXCHANGE_ORIGIN = os.getenv("ZCODE_EXCHANGE_ORIGIN", constants.ZAI_API_ORIGIN)

USER_AGENT = os.getenv("UPSTREAM_USER_AGENT", constants.USER_AGENT)
APP_VERSION = "2.7.96"  # 2.7.96（2026-12-05 周末套餐断领根修四连：①验证码求解卸载——ZCODE_CAPTCHA_SOLVER=remote 走 captcha_node/solver_server.py（内网求解机，现网 tebi mesh 127.0.0.1:9120，EasyTier no_tun 转发；stdlib only，Bearer 鉴权 + 代理端点白名单 + 并发槽/内存闸值 + 代理端点别名 SOLVER_PROXY_ALIASES——pod 内到不了自身虚拟 IP，10.144.144.32:9101 换本地口的同一 TP 网关，12-05 实弹两侧出口同为 158.46.209.214、求解 24.5s/峰值 ~270MB），hub 把账号绑定的出口代理 URL 原样下发、同出口求解（token 出口 = 请求出口铁律不变），返回契约与本地路线逐字一致复用 _solve_one 止损链；REMOTE_FATAL（口令/白名单/入参/无出口代理）首次即止，求解机忙 503 在求解预算内排队不占重试次数。动机：google-vps-next e2-micro 本机 Chromium 求解恒超 240s 被 SIGKILL（12-05 00:04–00:17 两次领取 × 2 次求解全灭）。②CAPTCHA_MAX_CONCURRENT_SOLVES 兼容生产误配键名 ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES（此前静默空操作）+ 启动留痕求解器模式/并发上限。③领取轮整点对齐——连续窗口小时的下一轮落在下一个整点，不再按轮时长逐小时漂移（11-27 实测一轮 39 分钟，20 点轮晚到 :39）；放量窗口加密复查 ZCODE_CLAIM_BURST_INTERVAL/WINDOW/HOURS（缺省关，保持「领取轮 3600s」已拍板节奏；现网 300s×30min 仅 19 点），复用整轮逻辑不放大激活上报。④marketing/touch 与 touch/action 的 X-Client-Language 按官方 App 语言集映射（constants.marketing_locale，4.1.2 bundle resolveLocaleFromLanguageTag 逐字对齐），其余 billing 端点仍发系统语言，_LOCALES 不动。回归防线 +116 例：test_solver_server 43（新文件）/ test_captcha_remote 14（新文件）/ test_claim_window +19 / test_claim_marketing +38 / test_claim_egress_retry +2）  # 2.7.95（2026-12-05 全仓非验证码深度审计与高可用/前后端/运维全量修复：①claim ClaimRoundManager._holds_persisted 启动同源初始化/过期账号清盘/饥饿排序次序键/gather finally 持久化；②admin_api delete_accounts 实删审计、claim_preview 有界并发、claim_manual 加账号锁+透传 code/next_at+refresh 降级；③egress_pool TP header 小写归一、listeners 模式 rebalance 早退、轮次 4 清 probe streak、_check_listener 禁洗 EXHAUSTED；④version_tracker 失败不缓存 300s、瞬态放行后延迟复核持久化；⑤plan_guard clear_model 加锁 + clear_account 先载盘；⑥quota 传输层重试 1 次 + HTTP 200 非 dict JSON 防护 + one_time 赠送定向清 plan_guard；⑦install 去重 finally 收口 + 传 attempts=1 防 4×3 重试放大 + 传登录态 jwt_token；⑧oauth/egress/reqlog/responses_compat/gateway/store 边界与持久化加固；⑨frontend 2.7.58：bonusCoveredByBalance 优先级、settings 空 gateway_key 保存与并发显示 3、accounts refreshOne/job 轮询、monitoring HTML/sparkline/采样闪屏、StatusIndicator (ms)、header pretty URL 高亮；⑩deploy/ops 去明文 sudo + NOPASSWD sudoers + Jump -J + alert-loop/egress-swap/teleapi-trial/opslog-grep 加固与迁 host 对齐。）  # 2.7.94（2026-12-04 周末套餐断领深度排查与协议对齐：①version_tracker._billing_probe_ok 将 _billing_request 包装后的 ClaimError(egress_failure=True) / httpx.TransportError 及其原因链归类为瞬态网络故障，避免 TetherPool 断联时将 BILLING_APP_VERSION 误回滚至 3.18.2，且瞬态放行不固化 zcode_billing_active_version。②claim.fetch_marketing_touch_plans(..., raise_on_egress=not plans)：常规 /billing/preview 为空时不再吞掉 marketing/touch 的出口网络故障，确保进入 2.7.80 换绑重探。③telemetry/claim 对齐 ZCode 4.1.2：event/report 附带 4.1.2 全套来源头与登录态 Authorization 及 ui_mode="code"，extract_plans_from_marketing_deliveries 保留 campaign_id 并在自动领取成功后 best-effort 上报 POST /api/v1/marketing/touch/action confirm。④settings 新增 ZCODE_MARKETING_TOUCH_ACTION_URL。）  # 2.7.93（2026-12-04 全面深度 review 根修 + 内存/性能收口：①P2 billing 跟版回滚不持久根修——check_and_sync 无条件落库 zcode_latest_version 在 billing 决策之前，探针拒绝的坏版本重启后经 init_from_store 无探针复活，且下一轮轮询 has_new=False 永不重探，坏版本持久到人工介入；根修：新增 zcode_billing_active_version 仅在探针通过后落库，恢复链路只认验证版，未验证 latest 只留痕待轮询裁决——messages 链有正文锁兜底恢复，billing 链自此有等价持久防线。②P3 版本规范化收口 parse 层单点——manifest version 剥 v/V 前缀（原 messages 链 set_active_version 有防线、billing 直赋链路不对称，"v4.x" 穿透会让 UA 变 ZCode/v4.x 指纹漂移），恢复链路读 store 旧值二次防御。③write-only 死别名 X_ZCODE_APP_VERSION 删除（2.7.85 收口后零生产读者，grep 证实仅 set_active_version 写 + 2 测试断言）。④egress 探针 _PROBE_BODY model 字面量 GLM-5.3-Flash 锚 AVAILABLE_MODELS[0]（2.7.79 实证上游会改名；health_once 只认 JSON-APP 不看 status，过期 model 不破坏判定但锚定后改名只改 constants 一处）。⑤_billing_probe_ok 候选选择 sorted 全量 O(n log n) → min O(n)（探针候选只取最早创建一个）。回归防线：重启恢复不变量 3 例（验证版恢复/无验证记录不顶/回滚后坏版不落库）+ v 前缀规范化 2 例 + 存量恢复/探针测试断言同步。全量绿 + ruff 绿）  # 2.7.92（2026-12-03 fac0909 深度 review 收尾三连：①docs/05 §5 领取链版本口径根修——原段仍写 CLIENT_APP_VERSION="3.14.4"（2026-10-02 Windows 注册表实证）且指示「升版先改此常量」，2026-11-21 双链拆分后领取链实际走 BILLING_APP_VERSION 由 version_tracker 自动跟随，照旧文档操作会改错常量且不生效；重写为双链口径 + kill-switch + 探针验收语义，旧实证段作废留痕。②egress 探针 UA 锚版本真相源：原模块级 _PROBE_HEADERS 钉 ZCode/3.17.2 字面量打真实 Plan 端点（settings.UPSTREAM zai + 账号 JWT），全仓抬 4.1.2 后成为唯一旧版自报残留点（2.7.85 单一真相源纪律），改 _probe_headers() 动态取值，alicdn 探针 UA 同步锚定；+回归 test_egress_probe_headers 锁动态性（set_active_version 后探针头必须跟随，钉死字面量即翻红）。③body_transform 头注释 3.17.2→4.x 形态注记 + 提取源流沿革（Magpie 归档→本机 zcode.cjs 直提）。全量绿 + ruff 绿）  # 2.7.91（2026-12-03 ZCode 4.1.2 跟版：官方 electron manifest 最新 4.1.2（本机 ZCode.app 4.1.2 双证），PROMPT_ALIGNED_VERSION 4.0.0→4.1.2——4.1.2 全部分段文本经本机引擎 zcode.cjs 逐字提取比对 = 与 4.0.0 完全一致（identity/harness/dynamic/context/finishing/memory/desktop no-GenUI/environment/date/poweredBy 均未变），zcode_system.json 零改动直接抬版；billing 链仍由 version_tracker 自动跟随无需动。messages 链落后官方 2 版期间 3.17.2 曾实测 {"code":0,"msg":""} 空包形态，及时跟版消除该风险面。回归防线：test_prompt_aligned_version_is_single_source / test_client_version_single_source / test_client_configs 抬 4.1.2）  # 2.7.90（2026-11-30 tier 巡检真根因修复：8/8 次 401 的真因 = /v1/nodes 是 ip-pool admin 路径（2026-11-28 鉴权 review 固化：service token 按设计禁止踏上 admin 路径，2.7.89 留痕后立即可见 HTTP 401 {"detail":"Unauthorized"}）——巡检需要的只是本 service allocation 所占节点的 tier，不是全量节点清单。双端修复：①ip-pool 新增消费面端点 GET /v1/allocation/node-tiers?service=X（scope=本 service 当前 allocation 节点的 {node: tier}，service token 授权、admin 边界不松动；回归例含鉴权契约：自己 scope 200/别家 scope 401//v1/nodes 仍 401；全量 594 passed）②hub _tp_node_tiers 切到新端点（响应 list→dict 解析）+ 2.7.89 的 3×30s 重试与失败留痕保留。双端部署：ip-pool api/server.py 快照替换 + restart（启动加载 ~60s）→ 实测 33 节点全 standard 与 TP_TIER 契约一致；hub 发版后 tier 巡检将首次真实跑成）  # 2.7.89（2026-11-30 tier 泄漏巡检从未生效根修：3 天 8 次启动巡检全部「节点 tier 快照不可用」静默跳过——时间戳全部落在重启后 ~30-40s，启动一次性任务 + 启动期 TP API 突发压力（reconcile 快照/bans/allocs 大响应连发）撞窗口；+30s 后单次 /v1/nodes 拉取失败即放弃 = 防线从未跑成过。根修：①_fetch_tiers_with_retry 3 次 × 30s 间隔重试（首次成功零等待）；②_tp_node_tiers 失败原因逐类留痕（拉取异常/HTTP 非 200 带正文前 120 字/JSON 解析失败/形态异常）——此前静默返回 {} 根因不可考；③巡检入口改走带重试版本，穷尽才 fail-open。+3 回归例（重试至成功含间隔断言/穷尽返空/首试成功零等待），全量绿 + ruff 绿）  # 2.7.88（2026-11-30 夜间出口瞬态故障根因修复：安装序/激活事件对 httpx.TransportError 增加瞬态重试梯子 (5,15,30)s——根因取证：TP 网关 relay 正常但账号绑定可瞬态指向死节点，TP 服务端 failover 实证 ~78s 自愈（tarnumber02 01:17–01:18 同一出口从 ConnectError 4 连败到自动恢复），claim 链 (2,4,8,15)=29s 梯子同窗口实证不够；安装序是一次性身份链，失败 = 「未激活设备」矛盾形态，2.7.87 启动兜底需等下次重启，本版在失败当下直接覆盖 failover 窗口；进程级与按账号安装序统一走 _retry_transient，业务型异常不重试立即抛出；+3 回归例（瞬态后成功含梯子断言/穷尽后抛/业务错误不重试），全量 1261 passed + ruff 绿）  # 2.7.87（2026-11-30 夜间日志 review 生产缺口根修：安装序失败无自动重试路径——安装只在入池/换发/回填调度一次，出口瞬态故障（tarnumber02 01:17 ConnectError、pennyumber86 20:41 同型实锤，11 新号 1 中招）打挂后账号长期停留「未激活设备」形态（billing 流量有、app_launch/日活无）。启动 lifespan 新增 _schedule_pending_installs：installed_at=None 的存量账号统一补调度按账号安装序——run_install_sequence_for_account 幂等（已安装号零上游请求跳过）、schedule_install 调度期 _install_pending 去重防与回填换发双跑，失败再失败下轮启动继续兜；+2 回归例（只调度未安装号/全已安装零调度），全量绿 + ruff 绿）  # 2.7.86（2026-11-29 新号入池时序 + 互异防线单点收口：①store.add_account 出口先于指纹分配——locale↔出口对齐（2.7.85 P2）依赖 egress_region_hint 读 account.egress，先指纹后出口会让新号 locale 全域随机、ja-JP 档案配 us-west 出口的矛盾形态复发；②互异防线收口到 fingerprint.used_shapes() 单点——store._assign_fingerprint / admin rotate / gateway 风控自动换发三处内联收集形状键改为共用同一 helper，残缺档案跳过不炸、exclude_id 排除自身；②+生产实证 P1 补丁：used_shapes 只认 dict 指纹会让互异防线运行期失效——profile_for() 把 account.fingerprint 原地换成 DeviceProfile 对象（gateway 每请求/quota 刷新/后台列表都触发），pennyumber86 rotate 撞 wynn 形状实锤，补 DeviceProfile 分支；③激活链时序对齐官方——add_accounts 与 login_poll 里安装序调度先于 billing 探针（refresh_accounts）与 auto_claim，官方时序 = 安装（app_launch）→登录→计费，未经激活的全新 device_mid 直打计费端点属于矛盾形态；④quota 三路并发 billing GET 每请求全新 x-request-id（原共享一份 headers 同 ID 三连发，官方客户端每请求独立）；⑤启动回填 F2/F3/F4/F6——locale↔出口发散换发（清 installed_at 重跑安装序）、非法 device_mid 换发、回填走 _assign_fingerprint 保留互异+地区对齐路径；新增回归 9 例（used_shapes 单点含 DeviceProfile 对象/TP 出口驱动 locale 5 连发/每请求 request-id/login_poll 与 add_accounts 调度时序），全量绿 + ruff 绿）  # 2.7.85（2026-11-29 指纹真实性深度 review 全量根修：P1 正文 environment 跟随账号指纹（win32 账号不再在正文声称 darwin，头/正文同源）；P2 locale 与出口地区对齐（TP 网关 __region_XX__ → 同区语言/时区组合，存量号不重洗）+ 设备形状全字段互异防线（入池/换发/启动回填避开其他账号形状键）+ 清洗遗漏补齐（sec-ch-*/x-client-ip/x-originating-ip/x-remote-addr/x-requested-with/x-aliyun-*）；版本头三 builder 收敛到 client_app_version()/billing_app_version() 单一真相源（保留 messages/billing 有意分版）；05-upstream-protocols X-Release-Channel stable→production；新增 golden header 快照 + 头/正文一致性断言 18 例，全量 1247 passed + ruff 绿）  # 2.7.84（2026-11-29 账号停用如实呈现：3012「account has been suspended for misusing the Start Plan」是上游停用结论而非 unusual activity 频控——首次命中即禁用、last_error 写明上游停用、不再走 4 次退避也不换发设备指纹；后台禁用号额度置灰并剔出「总额度」统计）  # 2.7.83（2026-11-28 claim 并发：手动 POST /admin/api/claim 后台 job 由逐号串行改 Semaphore 并发，自动领取轮同口径；CLAIM_ROUND_CONCURRENCY 缺省 2→10（ZCODE_CLAIM_ROUND_CONCURRENCY 可调）；验证码求解仍受 CAPTCHA_MAX_CONCURRENT_SOLVES=2 全局闸——tebi 2C/4G 无 swap，不同时拉起 10 个 Chromium；回归防线 test_claim_job_concurrency：在飞数封顶=配置值、单号异常隔离、缺省 10）  # 2.7.82（2026-11-28 升级 ZCode 4.0.0 正文锁与提示词：zcode_system.json 对齐 ZCode 4.0.0 zcode.cjs，新增 finishingWork / memoryNotes，desktopContext / environment / poweredBy 移入 meta_user，PROMPT_ALIGNED_VERSION 抬至 4.0.0——修复 3.17.2 上游返回 {"code":0,"msg":""} 空包及 4.0.0 头配旧正文触发 405/3012 的问题）  # 2.7.81（2026-11-28 egress 换绑参数根修：tp_acquire 误传 type 参数，而 IP-Pool API 只认 egress_preference——FastAPI 静默忽略未知 query，实际退回默认 warp_ipv6，us-west warp 健康池仅 10 个且被占满 → 503 换绑恒 mutex_exhausted；改为传 egress_preference=clash_proxy，us-west clash_proxy 200+ 健康候选，回归测试锁参数名）  # 2.7.81（2026-11-28 gateway 空响应/断流防线：Plan 通道偶发 HTTP 200 + application/json + {"code":0,"msg":""}（无 type/content）不再误判为成功流（避免流式静默 [DONE] 与误洗账号）；SSE 转译路径无 message_delta 提前断流补发错误帧；直通流 0 字节空流记流中断）  # 2.7.80（2026-11-27 billing 出口网络故障自动换绑：ProxyError 503/超时穷尽重试后走换绑链——preview 阶段与 claim 阶段双覆盖；网络型失败用 billing 探针验收（不烧验证码）、不 ban 旧节点（瞬态故障非信誉问题）；手动全量领取 job 改走带换绑 wrapper）  # 2.7.79（2026-11-24 上游模型改名兼容：Z.AI 把旗舰窗口 GLM-5.3 改名 GLM-5.4。线上实证（19:38 同一批 quota 刷新）：37 号里 26 号窗口名已是 GLM-5.4、6 号残留 GLM-5.3（rem=0）、5 号只剩 Flash；5.3/5.4 **互斥**出现 = 同一窗口改名而非新增型号；Flash 未改名（37/37 号仍是 GLM-5.3-Flash）。客户端仍在发 GLM-5.3，不改写则：①上游只认新名；②store 模型感知排富按请求模型名精确对齐额度窗口，5.3 请求在 26 个 5.4 号眼里等于「额度未知 = 0」，可用池被凭空削掉七成。落地：新增常量 LIVE_FLAGSHIP_MODEL=GLM-5.4，退役名改写链并入 GLM-5.3（旧客户端配置零改动），MODEL_NAME_MAP 补 glm-5.4，AVAILABLE_MODELS → Flash/5.4，MODEL_CATALOG 加 5.4 并保留 5.3 旧条目（改名兼容期）；api-spec 同步。回归防线 3 件：GLM-5.3 四种写法（裸名/小写/zai//bigmodel/）必须改写为 5.4、Flash 各写法不得被顺手改写、目录同时含 5.3/5.4。客户端全量切到 5.4 后把 "GLM-5.3" 从两张别名表与目录删掉即回滚）  # 2.7.78（2026-11-22 review 迭代三收口：生产级 review 发现的修复失效与契约缺陷根修——①_sse_guard 传输层中断失败帧 AttributeError（fail_frames lambda 读 err.code，普通 Exception 无该属性，修复在最常见触发形态下自身崩溃；两处 lambda 归一 getattr(err,"code",None)）②egress start() rebase 遗留双份 reconcile 创建块（第二份条件恒 False = _log_loop_crash 回调永不挂载，2.7.76 P3 修复未生效，生产路径实证回调数 0；去重并回调并入创建）③alicdn 环境熔断 streak 无界累积封顶（防环境恢复后首轮偶发探针失败立即跨 threshold 触发 churn）④return 行注释排版归位；回归防线 6 件——claim 饥饿排序队首断言（方向写反防不住原预算测试）/rebalance 去抖预检 0 调用断言（预检被删即恢复轮架空去抖）/auth 回环豁免正例+直连负例/sse 传输中断双路径失败帧/captcha 预算契约锁定）  # 2.7.77（2026-11-22 review 迭代二收口：上轮修复失效面 3 处根修——①egress rebalance 恢复轮被 120s 去抖短路（P1 修复实际无效，改预检层拦截+真实跑过后才 pop 戳进恢复轮）②claim 饥饿分区排序方向反转（实际服务才清 _starved_at）③auth_admin 代理头豁免条件过宽（httpx ASGITransport client=127.0.0.1 可伪造头绕锁，加 HOST==127.0.0.1 双条件）；P2×4 quota 传输层失败逐次 warn+monitor 读返回值分级告警/install._install_pending 去重覆盖任务生命周期/gateway _sse_guard 传输层中断补失败帧/count_tokens CPU 卸载 to_thread；P3×8 plan_guard clear_account persist 挪回锁内/logs 立即冲刷集合补 req_err/claim _persist_holds 补差集清盘+CancelledError 落库/_refresh_inflight done-callback 条件清理/install 计数真新增/store.import_accounts 形状闸/admin_api import 审计 finally+claim job guarded 外壳+删除级联清 _inflight/oauth json() 解析失败带状态码；rebase 对齐 bd61464 None 判定防 0 哨兵回归）  # 2.7.76（2026-11-22 高可用 review 全量根修：P1×4 store 写路径自愈单点/lifespan 启动降级+停机收编/egress stop 超时收口/rebalance 失败恢复轮；P2×14 告警 flush/claim holds 持久化+轮转公平/探针 streak 守卫/快照 list 校验/alicdn 读超时封顶/sweep 锁内复核/alicdn 熔断/EXHAUSTED 恢复补链/captcha 预算闸等——其中探针 status 守卫经取证复核判定误修已回退：405+3012 JSON 是链路健康证据，账号级问题归 gateway/quota 管；P3×8 quota inflight 条件清理/COOLING 一次性告警/plan_guard 锁纪律/_spawn_bg 异常留痕/alicdn fetch 读循环 deadline/绑定对齐落库内吞等；另修正 store/logs/reqlog 的 NFS 误述注释——tebi /data 为 overlayfs 本地盘）  # 2.7.75（claim 链版本一致性迭代：captcha.fetch_config configs 拉取查询串/UA 锚 BILLING_APP_VERSION（原用 messages 钉版 query + httpx 默认 UA 自报身份，与 install 同端点路径双版本矛盾）+ telemetry event/report 补官方形态 UA + version_tracker manifest UA 锚 billing 版；全程不阻塞 claim 主链——configs 失败仍走兜底、轮次前置核验本就 try/except 包裹）  # 2.7.74（review 迭代二：affinity 指纹键并入网关凭证哈希（NAT 共享出口防碰撞/防伪造污染）+ add_accounts count 只计真新增 + refresh "all" 字符串判真 + Account._extra 降级保留未知字段（to_persist_dict 回写）+ COOLING+None 防御兜底）  # 2.7.73  # 2.7.73（2026-11-21 review 全量根修：P1×2 auth 信任边界+admin key 强度闸；P2×6 captcha/验证码头剔除+compat 别名还原/tool 合并/空块+审计留痕+store 长连接+opslog 批量 flush+停机收口；P3×10 边界契约生命周期）  # 2.7.72.3→2.7.72.2（claim 链高可用 + 固化守护层）之上：①激活上报瞬态重试 0→3 次（2s/4s 阶梯）②billing GET 瞬态重试 3→5 次、阶梯 2/4/8/15s（08:10-08:13 抖动分钟级 49 条失败实锤）③billing 跟版实弹探针（抬版本打真实 preview 全链，上游拒绝自动回滚）④tier 泄漏启动期巡检⑤updated 语义拆分 messages_updated⑥oauth 集成测试墙钟断言根修  # 2.7.71（高可用迭代）之上：①领取链 billing GET 瞬态重试 2→3 次（2s/4s 阶梯退避，19 点轮实证两连败要等下一窗口 3600s 才补上）②reqlog 逐小时聚合（reqs/成败/p95 t_total/峰值并发/在飞/模型 TOP3）挂 /admin/api/monitoring 的 hourly 字段 ③tebi 侧告警守护 zcode-hub-alert（supervisor 常驻：/meta 失联 2 轮 + opslog 关键模式【人工介入/风控升级禁用/listener 冷却/领取预算耗尽/全池耗尽】→ TG @mangoqwqbot，6h 键控去重，socks5h 10822→11030 双路），详见 vault 告警条目  # 2.7.69（出口供给双根修 + listeners 健康探针）之上：深度 review 根修——listener 探针冷却/复活加状态所有权守卫（INVALID/DISABLED/外部 COOLING 不得被探针洗状态：enabled=True 的风控禁用号会被健康循环纳入，原实现探针连败即覆写 DISABLED→COOLING、恢复即复活=绕过人工恢复不变量；对齐 gateway「不洗」纪律）

# 前后端分离（2.7.34）：frontend/version 文件仅作部署簿记（rsync 发版时人工 bump），
# 后端不再读取——版本展示走前端 /meta 拉取，静态资源缓存走 StaticFiles etag 协商。
