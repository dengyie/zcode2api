"""上游身份头仿真 —— 对齐 zapi identity.ts 镜像的官方 ZCode 客户端 `pio` 头集合。

官方客户端对上游发的每个请求都携带这组 companion 头（指纹层），缺失或形状
不对都会提高 WAF 关注度。此处逐字段、按序复刻：

    HTTP-Referer, User-Agent, X-ZCode-App-Version, X-Title, X-ZCode-Agent,
    X-Platform, X-Release-Channel, X-Client-Language, X-Client-Timezone,
    X-Os-Category, X-Os-Version, X-Device-Mid

有账号时 X-Device-Mid / 平台 / 语言 / 时区取自该号 DeviceProfile（一号一台
生成的桌面设备）。无账号时回退全局伪装常量 + quota.device_mid()。

另含追踪头（attribution 六件，2026-10-29 对齐官方 3.16.3 构造器）：
x-request-id / x-zcode-session-type / x-zcode-trace-id / x-query-id /
x-zcode-query-source / x-session-id。生命周期分两档：request/trace 每请求
全新；session/query 会话与轮内稳定（官方 attribution 语义，由 agent 在
transform 前确定性派生，见 build_trace_headers docstring）。

平台/语言/时区/设备 ID 取自账号指纹（fingerprint.profile_for）：每账号独立
设备档案，消灭「多账号同一设备」的关联信号。account 为 None（CLI 自检等）
时回退全局伪装常量 + 本机 device_mid。
"""

from __future__ import annotations

import os
import re
import uuid

from . import constants, settings
from .quota import device_mid

# 打印可见 ASCII 门（ZCode bundle fio 助手）；任何头值不含此形态即丢弃该头
_ASCII_PRINTABLE = re.compile(r"^[\x20-\x7e]+$")


def _clean(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    return v if v and _ASCII_PRINTABLE.match(v) else None


def _os_category(sys_platform: str) -> str:
    # 兼容两种形态：platform.system() 产出 darwin/windows/linux，伪装平台用 win32
    if sys_platform in ("darwin", "macos"):
        return "macos"
    if sys_platform in ("win32", "windows"):
        return "windows"
    return "linux"


def build_identity_headers(account=None) -> dict[str, str]:
    """构建完整身份头（保持 pio 的字段顺序；条件性缺失语义同样镜像）。

    有 account 时按其指纹档案出值（每账号独立设备形态，见 fingerprint.py）；
    无 account 时回退全局伪装常量（constants.CLIENT_PLATFORM 等，与 zapi
    identity.ts 同策略：服务端部署在 Linux 时 platform.* 会暴露云服务器特征，
    与官方桌面端形状不符）。env 覆盖仅用于无 account 路径的指纹实验。
    """
    app_version = _clean(constants.client_app_version())
    if account is not None:
        from .fingerprint import profile_for

        profile = profile_for(account)
        plat, arch = profile.platform, profile.arch
        release = profile.os_version
        channel: str | None = constants.BILLING_RELEASE_CHANNEL
        language, timezone = profile.language, profile.timezone
        device_mid_val = profile.device_mid
    else:
        _plat_arch = constants.CLIENT_PLATFORM.split("-")  # "darwin-arm64"
        plat = _clean(os.getenv("ZCODE_IDENTITY_PLATFORM", _plat_arch[0])) or "darwin"
        arch = _clean(os.getenv("ZCODE_IDENTITY_ARCH", _plat_arch[1] if len(_plat_arch) > 1 else "arm64")) or "arm64"
        release = _clean(os.getenv("ZCODE_IDENTITY_RELEASE", constants.IDENTITY_OS_VERSION))
        channel = _clean(os.getenv("ZCODE_IDENTITY_RELEASE_CHANNEL", constants.IDENTITY_RELEASE_CHANNEL))
        language = _clean(os.getenv("ZCODE_IDENTITY_CLIENT_LANGUAGE", constants.IDENTITY_CLIENT_LANGUAGE))
        timezone = _clean(os.getenv("ZCODE_IDENTITY_CLIENT_TIMEZONE", constants.IDENTITY_CLIENT_TIMEZONE))
        device_mid_val = _clean(os.getenv("ZCODE_IDENTITY_DEVICE_MID", device_mid()))

    headers: dict[str, str] = {
        "HTTP-Referer": constants.HTTP_REFERER,
        # Start Plan messages UA 带官方 anthropic SDK 后缀（billing 族不带）；
        # build_identity_headers 仅 messages 通道调用，见 agent.build_request。
        "User-Agent": settings.USER_AGENT + " " + constants.ANTHROPIC_SDK_UA,
    }
    if app_version:
        headers["X-ZCode-App-Version"] = app_version
    headers["X-Title"] = (
        constants.BILLING_TITLE if account is not None else constants.IDENTITY_TITLE
    )
    headers["X-ZCode-Agent"] = constants.X_ZCODE_AGENT
    headers["X-Platform"] = f"{plat}-{arch}"
    if channel:
        headers["X-Release-Channel"] = channel
    if language:
        headers["X-Client-Language"] = language
    if timezone:
        headers["X-Client-Timezone"] = timezone
    if plat:
        headers["X-Os-Category"] = _os_category(plat)
    if release:
        headers["X-Os-Version"] = release
    if device_mid_val:
        headers["X-Device-Mid"] = device_mid_val
    return headers


def build_trace_headers(session_id: str | None = None,
                        query_id: str | None = None) -> dict[str, str]:
    """追踪头：request/trace 每请求全新，session/query 会话与轮内稳定。

    session_id 传入时复用为 x-session-id —— 官方同一会话内 x-session-id 与
    metadata.user_id blob 的 session_id 是同值，二者必须一致（不一致会构成
    指纹矛盾）。未传入则新生成。

    query_id 传入时作为 x-query-id（body_transform.conversation_query_id 的
    确定性派生，一次用户提问带出的全部请求同值——官方 3.17.2
    createModelRequestAttributionHeaders 语义，Magpie queryOf 同构）；官方对
    无可归因的请求**不发**该头，None 即不发。

    历史注记：旧实现按 zapi（3.10.2 时代）静态分析做 start-plan/coding-plan
    分级——start-plan 只发 request-id/session-type/trace-id 三件，理由是
    「误发 query-id/session-id 触发 3012」。该结论产生于 2026-09-05 事件，
    事后已被修正为高频测试触发的临时风控，分级假设从未单独验证过。

    2026-10-29 对 3.16.3 bundle 静态核对（createModelRequestAttributionHeaders）：
    六件头**无任何按套餐/通道的分级**，数据存在即发；同日 mitm 实抓真实
    请求头六件俱全（x-zcode-query-source=main_turn）。
    （x-opencode-session 仅对 opencode.ai 域名生效，与本服务无关。）
    """
    headers = {
        "x-request-id": str(uuid.uuid4()),
        "x-zcode-session-type": "main",
        "x-zcode-trace-id": str(uuid.uuid4()),
        "x-zcode-query-source": "main_turn",
        "x-session-id": session_id or str(uuid.uuid4()),
    }
    if query_id:
        headers["x-query-id"] = query_id
    return headers
