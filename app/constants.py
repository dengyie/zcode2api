"""上游常量收口 —— 所有与 zcode/zai/bigmodel 上游相关的 URL、模型名、判定关键字集中在此。

约定（docs/development/06-dev-guide.md）：
- 模块代码禁止再硬编码上游 URL / 模型名 / 关键字，一律 import 本模块。
- 改动任何常量必须先在 tests/unit/test_constants.py 补断言，防止无意漂移。
- 值均来自源码实证，出处标注见 docs/development/05-upstream-protocols.md。
"""

from __future__ import annotations

import os
import re

# ── 上游 origin ──────────────────────────────────────────────────────────────
# Plan 通道（JWT + 验证码）：zcode.z.ai 的 coding-plan 代理端点
ZCODE_ORIGIN = "https://zcode.z.ai"
# API Key 通道（回退 / bigmodel 同形）：api.z.ai 的 anthropic 兼容端点
ZAI_API_ORIGIN = "https://api.z.ai"
# bigmodel（智谱开放平台）anthropic 兼容端点
BIGMODEL_ORIGIN = "https://open.bigmodel.cn"

# ── messages 端点（settings.UPSTREAM 的默认值来源）────────────────────────────
MESSAGES_PATHS = {
    # zai + jwt（Plan 通道，需 X-Aliyun-Captcha-Verify-Param）
    "zai": "/api/v1/zcode-plan/anthropic/v1/messages",
    # zai + apiKey 回退通道（免验证码）
    "zai_fallback": "/api/anthropic/v1/messages",
    "bigmodel": "/api/anthropic/v1/messages",
}
MESSAGES_URLS = {
    "zai": ZCODE_ORIGIN + MESSAGES_PATHS["zai"],
    "zai_fallback": ZAI_API_ORIGIN + MESSAGES_PATHS["zai_fallback"],
    "bigmodel": BIGMODEL_ORIGIN + MESSAGES_PATHS["bigmodel"],
}

# ── 计费 / 额度端点（quota.py / 未来 claim.py）────────────────────────────────
BILLING_BASE = f"{ZCODE_ORIGIN}/api/v1/zcode-plan"
BILLING_CURRENT_PATH = "/billing/current"
BILLING_BALANCE_PATH = "/billing/balance"
USAGE_PATH = "/usage"
# WAF 风险点：billing/* 连续查询易触发拦截，轮询必须错峰（docs 05 §风险控制）

# Coding 平面额度：api.z.ai 自有端点（与 billing 族是两套独立账本）。
# 鉴权用 `authorization: <api_key>`（裸值，无 Bearer，也不是 JWT）。
# 2026-11-02 实测：体验套餐号返回 {"code":500,"msg":"当前用户不存在coding plan"}。
CODING_LIMIT_URL = f"{ZAI_API_ORIGIN}/api/monitor/usage/quota/limit"

# ── OAuth ────────────────────────────────────────────────────────────────────
OAUTH_CLI_INIT_PATH = "/api/v1/oauth/cli/init"
OAUTH_CLI_POLL_PATH = "/api/v1/oauth/cli/poll"   # + /{flow_id}

# ── 客户端版本（单一真相源；3.17.2 对齐 Magpie packages/zcode/index.mjs 官方当前版）──
# 客户端 claim 头实测缺版本/平台头 → 上游 3007；client/configs 带 platform 参数 → 3001。
# 出处：Magpie packages/zcode/index.mjs APP_VERSION="3.17.2"（ZCode 3.17.2，
# zai-org/ZCode@a9fe401；prompt.mjs 同源）。前值 3.17.1（2026-11-03 跟进）、
# 3.16.3（2026-10-29）、3.14.4（2026-10-02）。
# zcode-switch 在 Windows 上经 `zcode_app_version()` 读注册表本机真实版去打
# billing；hub 跑 Linux 无注册表，静态基线钉此处，运行期由 version_tracker
# 轮询官方 manifest 接口自动更新活跃版本。
# ⚠️ 11-03 起 zcode.z.ai start-plan 对 body 提示词锁版本：版本头与 body 文本
# 必须同版（prompt.mjs 注释：新版本头 + 旧版本文本 → 405/3012 "unusual activity"）。
# 发现 preview 为空、1004（领取不落条件）或 405/3012 时优先核对此常量是否落后官方。

# 提示词对齐版本（正文锁）：zcode_system.json 的文本取自该版本客户端。
# 活跃版本永远不得越过此值——头比正文新就是 405/3012，比"落后一点"更致命。
# 自动同步 / 手动设置统一由 set_active_version 钳制；真正升级 ZCode 版本时，
# 先移植 Magpie prompt.mjs 文本进 zcode_system.json，再同步抬高此常量。
# 2026-12-03：4.0.0 → 4.1.2（官方 manifest + 本机 ZCode.app 4.1.2 双证）。
# 4.1.2 全部分段文本经本机引擎 zcode.cjs 逐字提取比对 = 与 4.0.0 完全一致
# （identity/harness/dynamic/context/finishing/memory/desktop(no-GenUI)/
# environment/date/poweredBy 均未变），zcode_system.json 无需改动、直接抬版。
# 前值 4.0.0（2026-11-28）、3.17.2（2026-11-03 跟进）、3.16.3（2026-10-29）。
PROMPT_ALIGNED_VERSION = "4.1.2"
DEFAULT_CLIENT_APP_VERSION = PROMPT_ALIGNED_VERSION
CLIENT_APP_VERSION = DEFAULT_CLIENT_APP_VERSION
CLIENT_PLATFORM = "darwin-arm64"  # asar TH() = process.platform-arch，服务端固定伪装
# bundle 实证：安装/遥测序仍走 /api/v1/client/configs?app_version=…；
# mitm 另见 /api/v1/agent/configs（运行时配置通道，无参数），两者并存勿混。
CLIENT_CONFIGS_URL = f"{ZCODE_ORIGIN}/api/v1/client/configs"
CLIENT_CONFIGS_QUERY = f"app_version={CLIENT_APP_VERSION}"
# ⚠️ captcha.fetch_config 走同一 client/configs 端点但归属 billing/claim 链：
# 查询串/UA 必须锚 BILLING_APP_VERSION（用内联 f-string 读当前值，禁止模块级
# 常量——version_tracker 运行期直接重赋 BILLING_APP_VERSION，模块级快照会静默
# 过期）。install._fetch_client_configs 同端点已用 billing 版，双版本矛盾即指纹面。
# 2026-11-21 claim 链一致性迭代。

# ── 官方更新清单端点（2026-11-03 官方桌面端逆向实证）────────────────────────────
# 官方客户端检查更新直连端点，返回 YAML 格式的最新版本、发布时间与原生 Markdown 更新日志
ELECTRON_MANIFEST_PATH = "/api/v1/releases/electron/manifest"
ELECTRON_MANIFEST_URL = f"{ZCODE_ORIGIN}{ELECTRON_MANIFEST_PATH}?platform=darwin-aarch64&channel=1"

# ── 营销触达 / 活动投放端点（2026-11-03 官方客户端逆向实证）───────────────────────
# 官方活动套餐（如 zcode-v3-start-plan-MMDD）经由此服务（marketing-touch）下发，
# 常规 billing/preview 端点保持为空。返回 deliveries[].banner/popup 中包含
# action.type="claim_zcode_plan" 及 args.zcode_plan。
MARKETING_TOUCH_PATH = "/api/v1/marketing/touch"
MARKETING_TOUCH_URL = f"{ZCODE_ORIGIN}{MARKETING_TOUCH_PATH}"
# 2026-12-04 ZCode 4.1.2 createMarketingTouchService 逆向实证：弹窗/横幅领取后确认回调
MARKETING_TOUCH_ACTION_PATH = "/api/v1/marketing/touch/action"
MARKETING_TOUCH_ACTION_URL = f"{ZCODE_ORIGIN}{MARKETING_TOUCH_ACTION_PATH}"
# marketing/touch 族的 X-Client-Language（2026-12-05 ZCode 4.1.2 app.asar 逆向实证）：
# createMarketingTouchService.context() 每请求**显式覆写**该头为 App 界面语言
# （zod enum 校验）；其余 billing 族端点走 NodeApiClient 缺省 = 系统语言
# （Intl.DateTimeFormat().resolvedOptions().locale——英区机器发 en-GB 是真实
# 形态，故 fingerprint._LOCALES 的 en-GB/de-DE/en-SG 在那些端点合法，勿删）。
# hub 全端点同发 profile.language，只有 touch 族在这里按 App 语言对齐。
MARKETING_APP_LOCALES = frozenset({
    "zh-CN", "en-US", "ja-JP", "ko-KR", "es-ES", "pt-BR", "ru-RU", "id-ID", "hi-IN", "tr-TR",
})
# 系统语言 → App 界面语言（bundle resolveLocaleFromLanguageTag 逐字对齐）：按主
# 语言子标签映射；pt 仅 pt / pt-BR 落 pt-BR，pt-xx 其余落 en-US；未收录主语言一律 en-US。
_MARKETING_LOCALE_BY_PRIMARY = {
    "zh": "zh-CN", "ja": "ja-JP", "ko": "ko-KR", "es": "es-ES",
    "ru": "ru-RU", "id": "id-ID", "in": "id-ID", "hi": "hi-IN", "tr": "tr-TR",
}


def marketing_locale(client_language: str | None) -> str:
    """billing 族 `X-Client-Language`（= 账号档案系统语言）→ marketing/touch 应发的
    App 界面语言。返回值恒属 MARKETING_APP_LOCALES。"""
    tag = str(client_language or "").strip().lower().replace("_", "-")
    parts = [p for p in tag.split("-") if p]
    primary = parts[0] if parts else ""
    if primary == "pt":
        region = next((p for p in parts[1:] if len(p) == 2 and p.isalpha()), None)
        return "pt-BR" if region in (None, "br") else "en-US"
    return _MARKETING_LOCALE_BY_PRIMARY.get(primary, "en-US")

# ── billing 族版本 / 激活上报（zcode-switch v1.5.4 实证，2026-09-06 移植）─────
# billing 族（preview/claim/balance/current/usage/configs/event）用官方桌面端
# 现行版（对齐 zcode-switch Windows 路径读到的本机真实版；hub 钉常量，见上）
# 2026-11-20：上游活动投放按版本分流——UA/X-ZCode-App-Version < 3.18.2
# （electron manifest 最新版）时 marketing/touch 投放为空（WEEKEND BUILD
# zcode-v3-start-plan-wk-1120 实测：3.17.2→0 条 / 3.18.2→1 条，二分实锤）。
# billing 族抬到 3.18.2；messages 通道（CLIENT_APP_VERSION）保持 3.17.2
# 提示词正文锁不动（头新于正文即 405/3012，雷区勿碰）。
# 2026-11-21：set_active_version 不再写 BILLING_APP_VERSION（版本双链拆分
# 定案：claim 有效性优先于 messages 对齐）。billing 版本由 version_tracker
# 独立自动跟随官方 manifest 发版（无正文锁），或用 ZCODE_BILLING_APP_VERSION
# env 钉死接管（kill-switch：官方新版 billing 链劣化时止血，设了即不跟随）。
# DEFAULT_BILLING_APP_VERSION 是测试夹具与 init 恢复的基线锚点。
DEFAULT_BILLING_APP_VERSION = "3.18.2"
BILLING_APP_VERSION = os.getenv("ZCODE_BILLING_APP_VERSION", "").strip().lstrip("vV").strip() or DEFAULT_BILLING_APP_VERSION
BILLING_TITLE = "Z Code@electron"        # bundle：sourceTitle 缺省即 electron（CLI surface 才覆盖 cli）
BILLING_RELEASE_CHANNEL = "production"   # bundle DF()：恒 production（ZCODE_ENV=test 才 test）；
                                         # 旧值 stable 系 3.11.2 时代 zcode-switch 静态对齐，已过时
# 官方客户端每日活跃事件：POST /api/v1/event/report（不在 zcode-plan 下、无
# Authorization）。zcode-switch claim_refresh 在 preview 前上报 app_launch +
# app_daily_active —— 疑似活动套餐投放的资格信号（官方客户端可见活动而纯
# billing 轮询号 preview 为空的差异点）。
EVENT_REPORT_URL = f"{ZCODE_ORIGIN}/api/v1/event/report"
ACTIVATION_ELEMENTS = ("app_launch", "app_daily_active")
ACTIVATION_SCREEN_RESOLUTION = "2560x1440"

# ── 验证码默认配置（client/configs 拉取失败时的兜底；region 实测线上为 cn）────
# skip_model_request 缺省 True（2026-11-04 线上实锤）：真实配置是
# skip_model_request=true（官方客户端模型请求不带码）；拉取失败时若误按
# 「带码」处理，会给 messages 挂上官方客户端不会带的验证码 token —— 上游直接
# 3012 unusual activity，且每号 4 次自动升级禁用。fail-safe 方向 = 官方形态
# （不带码）；上游若真挑战（3007/响应头/文案），gateway 已有补码重试兜底。
CAPTCHA_DEFAULTS = {
    "enabled": True,
    "prefix": "no8xfe",
    "region": "cn",
    "sceneId": "11xygtvd",
    "skip_model_request": True,
}

# ── 模型名 ───────────────────────────────────────────────────────────────────
# Z.AI 上游模型名大小写敏感；客户端传小写别名时映射到官方名（gateway.MODEL_NAME_MAP）
#
# 2026-10-30 实测：套餐只放行 GLM-5.3 系，GLM-5.2 / GLM-5-Turbo / GLM-5.1 / GLM-4.7
# 一律 400 code 3006「model not allowed」——它们是**已退役别名**，不是拼写别名。
# 老客户端（Claude Code 配置、第三方 SDK 默认 GLM-5.2）会固定带这些名字，若原样
# 透传，客户端拿到的是上游 3006 而网关没有任何可用模型，等于「用一个合规请求换一个
# 必然失败的响应」。因此退役名统一改写到当前主力型号（GLM-5.3），保留大小写别名。
#
# 2026-11-24 上游再改名：旗舰窗口 GLM-5.3 → GLM-5.4。线上实证（19:38 同一批
# quota 刷新）：26 个号窗口名已是 GLM-5.4、6 个号仍是 GLM-5.3（rem=0）、5 个号
# 只剩 Flash；5.3 与 5.4 **互斥**出现 = 同一窗口改名而非新增型号；Flash 未改名
# （37/37 号仍是 GLM-5.3-Flash）。客户端仍在发 GLM-5.3（线上历史 122 次），
# 原样透传有两重坏处：①上游只认新名；②账号选择按**请求模型名**精确对齐额度
# 窗口（store 模型感知排富），5.3 请求在 26 个 5.4 号眼里等于「额度未知 = 0」，
# 可用池被凭空削掉七成。故把 GLM-5.3 并入退役名改写链 → GLM-5.4（临时兼容，
# 旧客户端配置零改动）。客户端全量切到 5.4 后，把 "GLM-5.3" 从两张别名表与
# 目录里删掉即回滚本兼容。
LIVE_FLAGSHIP_MODEL = "GLM-5.4"
RETIRED_MODEL_ALIASES = {
    "GLM-5.3": LIVE_FLAGSHIP_MODEL,
    "GLM-5.2": LIVE_FLAGSHIP_MODEL,
    "GLM-5-Turbo": LIVE_FLAGSHIP_MODEL,
    "GLM-5.1": LIVE_FLAGSHIP_MODEL,
    "GLM-4.7": LIVE_FLAGSHIP_MODEL,
}
MODEL_NAME_MAP = {
    "glm-5.4": LIVE_FLAGSHIP_MODEL,
    "glm-5.3-flash": "GLM-5.3-Flash",
    "glm-5.3": LIVE_FLAGSHIP_MODEL,
    "glm-5.2": LIVE_FLAGSHIP_MODEL,
    "glm-5-turbo": LIVE_FLAGSHIP_MODEL,
    "glm-turbo": LIVE_FLAGSHIP_MODEL,
    "glm-5.1": LIVE_FLAGSHIP_MODEL,
    "glm-4.7": LIVE_FLAGSHIP_MODEL,
}
# /v1/models 对外公布（按账号套餐实际窗口：2026-11-24 实测旗舰窗口 = GLM-5.4）
AVAILABLE_MODELS = ["GLM-5.3-Flash", LIVE_FLAGSHIP_MODEL]
# provider 命名空间模型目录（Magpie 模式：`zai/GLM-5.4` 前缀供外部 Agent 选 provider；
# 裸名仍向后兼容，默认路由 zai）。`GLM-5.3` 条目**临时保留**：部分客户端拿目录核对
# 自己的模型名，删掉会把「配置里写 5.3」的客户端直接挡在门外（改名兼容期，见上）。
MODEL_CATALOG = [
    "zai/GLM-5.4",
    "zai/GLM-5.3",
    "zai/GLM-5.3-Flash",
    "bigmodel/GLM-5.4",
    "bigmodel/GLM-5.3",
    "bigmodel/GLM-5.3-Flash",
]

# 上游 max_tokens 合法范围（2026-09-06 实测：超限报 400 code 1210
# 「max_tokens参数非法：限制数值范围[1,131072]」，客户端（如 auto-compact 续传）
# 可能带更大的值，网关统一钳制）
MAX_TOKENS_LIMIT = 131072

# ── 请求头 ───────────────────────────────────────────────────────────────────
ANTHROPIC_VERSION = "2023-06-01"
USER_AGENT = f"ZCode/{CLIENT_APP_VERSION}"
# Start Plan messages 的 UA 后缀（官方 anthropic SDK 形状，billing 族不带）：
# Magpie packages/zcode/index.mjs startHeaders UA = "ZCode/{ver} ai-sdk/anthropic/3.0.81"
ANTHROPIC_SDK_UA = "ai-sdk/anthropic/3.0.81"
X_ZCODE_AGENT = "glm"


def parse_semver(v: str) -> tuple[int, ...]:
    """提取版本数字用于大小比较，如 '3.17.2' -> (3, 17, 2)。"""
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer_version(candidate: str, baseline: str) -> bool:
    """candidate 是否比 baseline 更新（纯数字分量比较）。"""
    c = parse_semver(candidate)
    b = parse_semver(baseline)
    max_len = max(len(c), len(b))
    c_pad = c + (0,) * (max_len - len(c))
    b_pad = b + (0,) * (max_len - len(b))
    return c_pad > b_pad


def client_app_version() -> str:
    """messages/Plan 通道版本唯一真相源（运行期 set_active_version 后读当前值）。

    2026-11-29 review P2：此前三个 builder 各读不同快照——identity 读
    CLIENT_APP_VERSION、agent 回退通道读 X_ZCODE_APP_VERSION 别名、quota
    读 BILLING_APP_VERSION。统一走本函数；X_ZCODE_APP_VERSION write-only
    别名已随 2.7.93 删除（无生产读者）。
    """
    return CLIENT_APP_VERSION


def billing_app_version() -> str:
    """billing/claim 通道版本唯一真相源（version_tracker 运行期可直接重赋）。"""
    return BILLING_APP_VERSION


def billing_source_headers(profile) -> dict[str, str]:
    """ZCode 客户端标准来源头（createTelemetryCore / billing 族共用，2026-12-04 对齐 4.1.2）。"""
    ver = billing_app_version()
    return {
        "Content-Type": "application/json",
        "User-Agent": f"ZCode/{ver}",
        "HTTP-Referer": BILLING_REFERER,
        "X-Title": BILLING_TITLE,
        "X-ZCode-App-Version": ver,
        "X-Platform": profile.platform_full,
        "X-Release-Channel": BILLING_RELEASE_CHANNEL,
        "X-Client-Language": profile.language,
        "X-Client-Timezone": profile.timezone,
        "X-Os-Category": profile.os_category,
        "X-Os-Version": profile.os_version,
        "X-Device-Mid": profile.device_mid,
    }


def set_active_version(new_version: str) -> str:
    """动态更新客户端伪装版本号（当自动探测发现新版本时）。

    规范化：剥离首尾空白与前导 v/V——官方 CFBundleShortVersionString 与
    X-ZCode-App-Version 头均为纯数字形态，"v3.17.2" 会使 UA 变成
    "ZCode/v3.17.2" 产生指纹漂移。

    正文锁：活跃版本永不越过 PROMPT_ALIGNED_VERSION（zcode_system.json 文本
    所属版本）。上游按「版本头 + system 正文」同版校验，头新于正文即
    405/3012，故越过时钳制到锁版本，返回实际生效版本。升级客户端必须先移植
    prompt.mjs 文本并抬高 PROMPT_ALIGNED_VERSION，本函数不提供绕过。

    2026-11-20：BILLING_APP_VERSION 拆出本函数（模块常量钉 3.18.2）——
    billing 族无正文锁、且上游按版本分流活动投放（<3.18.2 零投放），
    跟随 messages 钳制会把 billing 版本打回 3.17.2 丢投放。
    """
    global CLIENT_APP_VERSION, USER_AGENT, CLIENT_CONFIGS_QUERY
    v = str(new_version or "").strip().lstrip("vV").strip()
    if not v:
        return CLIENT_APP_VERSION
    if is_newer_version(v, PROMPT_ALIGNED_VERSION):
        v = PROMPT_ALIGNED_VERSION
    CLIENT_APP_VERSION = v
    USER_AGENT = f"ZCode/{v}"
    CLIENT_CONFIGS_QUERY = f"app_version={v}"
    try:
        from . import settings

        if not os.getenv("UPSTREAM_USER_AGENT"):
            settings.USER_AGENT = USER_AGENT
    except (ImportError, AttributeError):
        pass
    return CLIENT_APP_VERSION

# 无尾斜杠：与 zcode-switch（billing 实证形态）及本服务 billing 头统一，
# 消除 messages/billing 通道间 Referer 形状抖动
HTTP_REFERER = "https://zcode.z.ai"
# quota billing 头 Referer 同值别名（历史引用，勿改出双形状）
BILLING_REFERER = HTTP_REFERER
CAPTCHA_HEADER = "X-Aliyun-Captcha-Verify-Param"
# region 头（zapi captcha.ts REGION_HEADER；与 PARAM 成对下发，缺失易 3007）
CAPTCHA_REGION_HEADER = "X-Aliyun-Captcha-Verify-Region"

# ── 身份头仿真（对齐 zapi identity.ts 的 pio；顺序、取值逐字段镜像官方客户端）──
# 官方客户端 companion 头集合，让代理在指纹层与官方 ZCode 桌面端不可区分。
# darwin-arm64 桌面身份。X-Device-Mid 走 quota.device_mid() 持久化复用。
IDENTITY_TITLE = "Z Code@electron"      # X-Title = "Z Code@{sourceTitle}"；桌面端账号走 electron
IDENTITY_RELEASE_CHANNEL = "production"  # 同 BILLING_RELEASE_CHANNEL（bundle DF() 实证）
IDENTITY_CLIENT_LANGUAGE = "zh-CN"
IDENTITY_CLIENT_TIMEZONE = "Asia/Shanghai"
# X-Os-Category：darwin→macos / win32→windows / 其它→linux
IDENTITY_OS_CATEGORY = "macos"
# X-Os-Version：os.release() 语义；darwin 25.x 对应 macOS 26（本机实测 25.6.0）。
# 固定伪装值。
IDENTITY_OS_VERSION = "25.6.0"

# ── 上游被拒信号 → 账号动作（gateway / quota 判定共用）────────────────────────
EXHAUST_HTTP_STATUSES = (402,)
# 「无余额/无资源包」业务码：Plan 通道 = 套餐额度耗尽（EXHAUSTED）；Key 通道 =
# 该 Key 无资源包（Key 冷却记忆，账号不标态——Plan 可能仍在）。判定必须用
# 业务码精确解析，裸子串 "1113" 会撞 20 位 logid（3009 同款教训）。
NO_BALANCE_BUSINESS_CODE = 1113
# 额度耗尽信号。2026-10-31 复盘：原实现是**裸子串**匹配 "quota"，任何含该词的
# 文案（含风控/验证码页）都会被判成「额度用完」而把号踢成 EXHAUSTED——比漏判更糟。
# 改为 ① 业务码（Plan 通道 {"code":1005,"msg":"exceed quota limit"} 实测形态）
#      ② 定量短语（完整词 + 明确的无额度语义），不再用裸词。
EXHAUST_BUSINESS_CODES = (1005, 1113, 1310)   # 1005 exceed quota limit / 1113 无余额 / 1310 周/月使用上限
EXHAUST_KEYWORDS = (
    "exceed quota", "quota limit", "quota exceeded", "quota exhausted",
    "insufficient balance", "insufficient quota", "no balance",
    "额度已用完", "额度用完", "额度不足", "余额不足", "余额已用完", "无余额",
    "使用上限", "weekly limit", "monthly limit", "rate limit exceeded",
)
# 验证码挑战：HTTP 403 + 文案，或 HTTP 400 + body {"code":3007}（docs 05 §被拒信号表）
# 注意：403 不再无条件判 invalid —— 需先排除验证码挑战（captcha/verify 文案或
# challenge 头），否则一次人机校验续期就把账号错杀成 INVALID（对齐 zapi
# classifyAccountFailure：403 + captcha 文案 → 非账号失败）。
# 3007 判定用 business_code 精确解析（2026-11-14 review）：裸子串 '"code":3007'
# 会被 '"code":300701…' 类长码值前缀误撞——与 3009/1113 的 logid 陷阱同一纪律。
CAPTCHA_CHALLENGE_CODE = 3007

# ── 风控信号（2026-09-05 3012 事件实证）────────────────────────────────────────
# 3012「unusual activity」= 上游风控（HTTP 405 承载），不在官方公开错误码表；
# 高频请求触发，官方政策定性为临时限制（限流/冻结，3 次以上违规才封号）。
# 处置：账号指数退避冷却 + 暂停验证码池预热（池预热本身即上游流量，会加剧风控）。
RISK_CONTROL_HTTP_STATUSES = (405,)
RISK_BUSINESS_CODE = 3012
# 429 承载的「并发已满」业务码全集（2026-11 magpie 插件 / ZCode 3.17.2 实证）：
# 3009 模型并发（2026-11-02 实测 {"code":3009,"msg":"model concurrency limit
# exceeded"}）；3008 账号并发、3010 轮次并发同族。三者同为「这一轮没排到」的
# 瞬态争用：短退避重试，不等 Retry-After，也不算账号故障。
# ⚠️ 判定必须解析业务码，不能用裸子串——响应体里的 logid 是 20 位随机数字，
# 裸子串 "3009" 会撞车（与 EXHAUST 裸子串教训同款，见上方 EXHAUST_KEYWORDS 注）。
CONCURRENCY_BUSINESS_CODES = frozenset({3008, 3009, 3010})
# 429 承载的「真限流」业务码（Z.ai 频控，magpie 同源实证）：与并发争用相反，
# 继续原地重试只会加重——账号休息 RATE_LIMIT_COOLDOWN，请求下沉下一渠道/换号。
RATE_LIMIT_429_CODES = frozenset({1302, 1303})
RISK_CONTROL_MARKERS = (
    '"code":3012', '"code": 3012',
    "unusual activity",
)

# 3012 的另一形态：上游**明确停用账号**（2026-11-27/28 生产 80 次实测）：
#   {"code":3012,"msg":"Your account has been suspended for misusing the Start Plan,
#    such as proxying it to non-ZCode clients. Please contact support ..."}
# 与「unusual activity」瞬时频控不同，它是账号级处罚结论——冷却/换号/换设备都不会
# 让它自愈，继续累计 4 次 strikes 只会让同一请求在每个号上都再撞一次。命中即直接
# 禁用，last_error 写明上游原话，后台不再误导为「风控冷却、确认后手动启用」。
ACCOUNT_SUSPENDED_MARKERS = (
    "account has been suspended",
)

# ── 边缘封禁（IP 级，与账号级 3012 区分）──────────────────────────────────────
# 2026-11 magpie zcode 插件实证：同一出口 IP 同时使用 3 个 ZCode 账号即被
# 405 封地址（2 个不封）；Start Plan ~18 请求/分钟、最多 10 在飞 → 3008 连发
# → 3–7 分钟后 405 封 IP 1–2 小时。该页面不带 code 3012，文案指向「地址被封」
# 而非账号风控。处置：全进程暂停 zcode-plan 写入一段窗口（app/gate.py），
# 而不是只冷却单账号——换账号解决不了 IP 被封，只会把全池送进同一封禁窗口。
EDGE_BLOCK_MARKERS = (
    "address was blocked",
    "network's address",
    "blocked by the edge",
)
