"""核心网关：/v1/messages（Anthropic 风格）与 /v1/chat/completions（OpenAI 风格）。

共用多账号轮询 + 额度用完自动换号 + 阿里无痕验证自动续期；OpenAI 端点由
openai_compat 做双向格式转换，调度与错误处理策略完全一致。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import random
import re
import secrets
import time

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.requests import ClientDisconnect

from .. import (
    body_transform,
    business_error,
    constants,
    egress,
    logs,
    plan_guard,
    reqlog,
    settings,
)
from ..affinity import affinity_manager, extract_context_key
from ..agent import build_request
from ..auth_admin import verify_gateway_key
from ..captcha import captcha_manager

# ⚠️ 单例实例 import（2026-11-16 根因修复）：`from .. import egress_pool` 拿到的是
# 模块，模块上没有 verify_then_rebalance/rebalance——连接失败触发器自 aa960eb
# (2.7.39) 起每执行必 AttributeError（_spawn_bg 后台吞掉无日志），换绑从未生效，
# 坏节点（trial-mvxmwyrg 070）因此一直换不掉。main.py:15 同款注释教训。
from ..egress_pool import egress_pool as _egress_pool_singleton
from ..gate import gate
from ..models import Account, Status
from ..openai_compat import (
    StreamConverter,
    UpstreamStreamError,
    anthropic_to_openai,
    error_sse,
    openai_to_anthropic,
)
from ..quota import fetch_quota
from ..responses_compat import ResponsesStreamConverter, chat_to_response, responses_to_chat
from ..store import store
from ..token_estimate import estimate_input_tokens_after_transform

_sleep = asyncio.sleep  # 模块级引用：测试可 patch 此名而免污染全局 asyncio

router = APIRouter()

MAX_CAPTCHA_RETRIES = 3
# 单请求全局求解预算（2026-11-22 review P2）：跨账号不重置。池空现解 10-40s/
# 枚，无全局上界时 5 账号 × 3 次 = 15 次求解可拖 5-20 分钟；取 6 = 每账号
# 3 次的 2 倍，正常单账号内可完成，跨号滥用被砍。
MAX_CAPTCHA_SOLVES_PER_REQUEST = 6
MAX_ACCOUNT_ATTEMPTS = 5

# 常量收口：模型表与被拒信号关键字统一在 app/constants.py
MODEL_NAME_MAP = constants.MODEL_NAME_MAP
AVAILABLE_MODELS = constants.AVAILABLE_MODELS
MODEL_CATALOG = constants.MODEL_CATALOG
_EXHAUST_KEYWORDS = constants.EXHAUST_KEYWORDS


def _messages_egress(account: Account | None = None) -> str:
    """messages 通道有效出口 tag（同时驱动 captcha 签发出口，见 app/egress.py）。

    逻辑单一真相源 = egress.messages_egress_tag（2026-11-16 收口：连接失败
    聚类 key 必须与 egress_pool 侧一致，两处独立实现曾漂移）。
    per-account 出口隔离（2.7.36）：账号绑定了专属代理时 tag = 该代理 URL
    （闸门断路器 / 验证码池 / config 缓存都按它分键，token 出口 = 请求出口）；
    否则维持全局 2 值 tag（proxy/direct）。
    ZCODE_MESSAGES_FORCE_DIRECT=true 强制直连：2026-11-04 线上实证 env 代理
    出口（GCP IP）被上游持续标记——messages 走代理 17h+ 零成功（3012
    unusual activity），而同账号 billing/claim/telemetry 直连全部正常。
    统一全链路出口，消除「CN billing + US messages」双 IP 异常信号；
    置 false 恢复历史行为（走 env 代理）。
    """
    if account is None:
        if settings.MESSAGES_FORCE_DIRECT:
            return egress.DIRECT
        return egress.egress_for(settings.UPSTREAM["zai"])
    return egress.messages_egress_tag(account)


def _detect_provider(body: dict, headers) -> str:
    """入站 provider 识别（Magpie 模式命名空间：`provider/Model` 前缀）。

    优先级：模型名前缀 > `x-provider` 请求头 > 默认 zai（裸名向后兼容）。
    """
    model = body.get("model") or ""
    prefix = model.split("/", 1)[0].strip().lower() if "/" in model else ""
    if prefix in ("bigmodel", "zai"):
        return prefix
    xp = (headers.get("x-provider") or "").strip().lower()
    if xp in ("bigmodel", "zai"):
        return xp
    return "zai"


def _normalize_body(body: dict) -> dict:
    model = body.get("model")
    if isinstance(model, str) and "/" in model:
        model = "/".join(model.split("/")[1:])
        # 2026-11-15 实证：剥离 provider 前缀后必须回写 body["model"]——此前仅在
        # 别名改写时回写，`zai/GLM-5.3-Flash` 这类「无别名命中」的请求把带前缀的
        # 原名透传给上游，换来必然的 400 code 3006（model not allowed）。
        body["model"] = model
    if isinstance(model, str):
        # 先按大小写别名改写，再兜底「已退役型号」→ 当前主力型号。上游对退役名
        # 一律 3006（model not allowed），原样透传只会让客户端拿必然失败的结果。
        mapped = MODEL_NAME_MAP.get(model.lower(), model)
        mapped = constants.RETIRED_MODEL_ALIASES.get(mapped, mapped)
        if mapped != model:
            logs.warn("gateway", f"模型 {model} → {mapped}（别名/退役型号改写）")
            body["model"] = mapped

    # 上游对 max_tokens 有硬校验（400 code 1210），钳制到合法区间并记录钳制动作
    raw = body.get("max_tokens")
    if raw is not None and not isinstance(raw, bool):
        try:
            mt = int(float(raw))
        except (TypeError, ValueError):
            mt = None
        if mt is not None:
            clamped = max(1, min(mt, constants.MAX_TOKENS_LIMIT))
            if clamped != mt:
                logs.warn("gateway", f"max_tokens {mt} 超出上游范围 [1,{constants.MAX_TOKENS_LIMIT}]，钳制为 {clamped}")
            body["max_tokens"] = clamped

    messages = body.get("messages")
    if isinstance(messages, list):
        bridged = []
        for msg in messages:
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                bridged.append({**msg, "content": [{"type": "text", "text": msg["content"]}]})
            else:
                bridged.append(msg)
        body["messages"] = bridged
    return body


def _is_captcha_error(text: str) -> bool:
    low = text.lower()
    return "captcha" in low or "verify token" in low or "verify failed" in low


def _detect_captcha_challenge(resp: httpx.Response, text: str | None = None) -> str | None:
    """验证码挑战双检测（对齐 zapi handler.ts）。

    三种形态：
      1. 响应头 x-aliyun-captcha-verify-param 存在（官方挑战信号）
      2. body 业务码 3007 —— **不限 HTTP 状态**：上游会用 HTTP 200 承载业务
         错误（status_code 之后被局部改写成本地 400/403），只看 resp 原始状态
         会漏掉「200 + {"code":3007}」这条真实路径（2.7.33 修复）
      3. HTTP 400/403 + 文案 captcha/verify（老检测，保留兼容）
    返回挑战标记（非 None 即挑战），否则 None。
    """
    # 1) challenge 响应头
    header_val = resp.headers.get(constants.CAPTCHA_HEADER)
    if header_val and header_val.strip():
        return "header"

    if text is None:
        return None
    low = text.lower()

    # 2) body 业务码 3007 —— 状态无关，business_code 精确解析（裸子串会被
    # 长码值前缀误撞，3009/1113 的 logid 陷阱同一纪律，2026-11-14 review）
    if business_error.business_code(_safe_json(text)) == constants.CAPTCHA_CHALLENGE_CODE:
        return "in-body-3007"

    # 3) 400/403 + 挑战文案（业务码已被上一步吃掉，剩下的只可能是真挑战）
    if resp.status_code in (400, 403) and _is_captcha_error(low):
        return "text"

    return None


def _is_exhausted(status_code: int, text: str) -> bool:
    # 429 是频控信号，优先于一切 body 关键词：429 body 带额度文案时
    # （api.z.ai 实测形态）必须走频控重试，不得判成额度耗尽踢号。
    if status_code == 429:
        return False
    # 5xx 是上游故障（网关错误页常带 "rate limit exceeded" 等文案）：必须走
    # 冷却+换号，绝不能判成额度耗尽把健康账号踢成 EXHAUSTED（2.7.33 修复）。
    if status_code >= 500:
        return False
    if status_code in constants.EXHAUST_HTTP_STATUSES:
        return True
    # 业务码优先：Plan 通道 1005/1113 实测形态 {"code":1005,"msg":"exceed quota limit"}
    data = _safe_json(text)
    if isinstance(data, dict) and data.get("code") in constants.EXHAUST_BUSINESS_CODES:
        return True
    low = text.lower()
    return any(k in low for k in _EXHAUST_KEYWORDS)


def _is_risk_control(status_code: int, text: str) -> bool:
    """风控信号判定（3012「unusual activity」/ messages 端点 405）。

    与验证码挑战互斥：调用点已先排除 challenge 形态。命中即账号级风控，
    需指数退避冷却，而非直接回传客户端错误（会导致下次立刻重打、加剧风控）。
    """
    if status_code in constants.RISK_CONTROL_HTTP_STATUSES:
        return True
    low = text.lower()
    return any(m.lower() in low for m in constants.RISK_CONTROL_MARKERS)


def _is_account_suspended(text: str) -> bool:
    """3012 是否为上游**明确停用账号**的结论（非 unusual activity 瞬时频控）。

    见 constants.ACCOUNT_SUSPENDED_MARKERS：这类处罚不会随冷却自愈，必须与
    指数退避那一档区分开，否则后台会把「已被停用」展示成「风控冷却中」。
    """
    low = text.lower()
    return any(m in low for m in constants.ACCOUNT_SUSPENDED_MARKERS)


def _is_concurrency_hit(text: str) -> bool:
    """429 body 是否为「并发已满」族业务码 3008/3009/3010（区别于真频控）。

    业务码必须解析后精确比较：logid 是 20 位随机数字，裸子串 "3009" 会撞车
    （constants.CONCURRENCY_BUSINESS_CODES 注记的同款教训）；非 JSON 形态退回
    文案匹配兜底。3008/3010（账号并发/轮次并发）与 3009 同族同处置——
    「这一轮没排到」的瞬态争用，不是账号故障（magpie 插件同源实证）。
    """
    code = business_error.business_code(_safe_json(text))
    return code in constants.CONCURRENCY_BUSINESS_CODES or "concurrency limit" in text.lower()


def _is_rate_limit_hit(text: str) -> bool:
    """429/业务码是否为 1302/1303「真限流」（Z.ai 频控，非并发争用）。

    与并发相反：继续原地重试只会加重，应账号休息并下沉下一渠道。同样只做
    业务码精确比较，不做裸子串（logid 撞车教训）。
    """
    return business_error.business_code(_safe_json(text)) in constants.RATE_LIMIT_429_CODES


def _is_edge_block(status_code: int, text: str) -> bool:
    """边缘防火墙按 IP 封禁的 405（区别于账号级 3012 风控）。

    magpie 实证：3012 的 405 文案是「request has been blocked due to unusual
    activity」，属于账号风控；边缘封禁页指向「this network's address was
    blocked」，不带 code 3012。前者账号退避即可，后者说明该出口 IP 已被整体
    拒绝——继续换账号只会把全池一起送进去，必须全进程暂停（app/gate.py）。

    页面判定对齐 magpie 的宽口径（EDGE_PAGE = errors.aliyun.com | <html）：
    WAF 页改版不换本质——405 承载的任何 HTML 页都是边缘页；裸 405 / JSON
    3012 才归账号风控（下方 _is_risk_control 分支）。
    """
    if status_code not in constants.RISK_CONTROL_HTTP_STATUSES:
        return False
    if business_error.business_code(_safe_json(text)) == constants.RISK_BUSINESS_CODE:
        return False
    low = (text or "").lower()
    if any(m.lower() in low for m in constants.RISK_CONTROL_MARKERS):
        return False
    if any(m in low for m in constants.EDGE_BLOCK_MARKERS):
        return True
    # 宽口径：405 + HTML 页（Aliyun 边缘错误页形态）即按 IP 封禁处置
    return "<html" in low or "errors.aliyun.com" in low


def _parse_retry_after(value: str | None) -> int | None:
    """解析 Retry-After（仅秒数形态；HTTP-date 形态少见，放弃即用默认重试等待）。

    非正数不采信；超长值封顶采信 —— 尊重上游意图的同时防止把客户端吊死。
    """
    if not value:
        return None
    try:
        secs = int(float(value.strip()))
    except (ValueError, AttributeError):
        return None
    return min(secs, settings.RETRY_429_WAIT_MAX) if secs > 0 else None


def _mark(account: Account, status_value: str, error: str | None = None,
          cooldown: float | None = None) -> None:
    account.status = status_value
    account.last_error = error
    if status_value == Status.COOLING:
        seconds = settings.COOLING_SECONDS if cooldown is None else cooldown
        account.cooling_until = time.time() + seconds
    store.update_account(account)


def _last_user_text(body: dict) -> str:
    for msg in reversed(body.get("messages") or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    return part.get("text", "")
    return ""


@router.get("/v1/models", dependencies=[Depends(verify_gateway_key)])
async def list_models():
    """列出可用模型（Anthropic /v1/models 风格，Magpie 命名空间前缀）。"""
    return {
        "object": "list",
        "data": [
            {"id": i, "type": "model", "display_name": i, "created_at": "2025-01-01T00:00:00Z"}
            for i in MODEL_CATALOG
        ],
    }


@router.post("/v1/messages", dependencies=[Depends(verify_gateway_key)])
async def messages(request: Request):
    try:
        body = await request.json()
    except (ClientDisconnect, json.JSONDecodeError, ValueError):
        return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request"}}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request_error"}},
            status_code=400,
        )

    incoming_headers = dict(request.headers)
    provider = _detect_provider(body, request.headers)
    body = _normalize_body(body)

    req_id = secrets.token_hex(8)
    logs.req(req_id, str(body.get("model") or "-"), bool(body.get("stream")), _last_user_text(body))
    reqlog.begin(req_id, "messages", str(body.get("model") or "-"),
                 bool(body.get("stream")), _last_user_text(body))
    # 客户端指纹（2026-11-04 排障加装）：周期短探测打线上时无法定位来源——
    # CF 隧道绕过 nginx 无访问日志、hub 也不记录调用方。真实客户端 IP 以
    # CF-Connecting-IP 为准（经 cloudflared），直连本机时回退 X-Forwarded-For /
    # 本地环回。UA 截断防日志爆炸。
    _client_ip = (incoming_headers.get("cf-connecting-ip")
                  or incoming_headers.get("x-forwarded-for") or "local")
    logs.info(req_id, f"client={_client_ip} ua={incoming_headers.get('user-agent', '?')[:72]}")

    try:
        result = await _dispatch(req_id, body, incoming_headers, provider)
    except asyncio.CancelledError:
        # 客户端在调度期间断开（429 重试/验证码等待可达数分钟）——CancelError
        # 是 BaseException，不兜底会让监控条目永久滞留「进行中」
        reqlog.finish_error(req_id, "客户端断开", status=499)
        raise
    except Exception as err:  # noqa: BLE001 - 调度层意外异常也要收口监控条目
        reqlog.finish_error(req_id, f"网关内部错误: {err}", status=500)
        return JSONResponse(
            {"error": {"message": "网关内部错误", "type": "internal_error"}},
            status_code=500,
        )
    if isinstance(result, _Upstream):
        # dispatch 返回与流式生成器启动之间的取消窗口：兜底关闭释放并发槽位
        try:
            return result.to_streaming(req_id)
        except asyncio.CancelledError:
            await result.close()
            raise
    return result


async def _run_compat_endpoint(request: Request, kind: str, translate,
                               stream_hook, finalize):
    """OpenAI 风格端点公共骨架（/v1/chat/completions 与 /v1/responses 共用）。

    流程：解析 JSON → translate(payload) 得 anthropic body → 归一 → 调度
    （多账号/重试/验证码与 /v1/messages 同一条路径）→ 按客户端要求走流式或
    非流式消费。三方差异全部参数化：
      translate(payload)  -> (anthropic_body | None, err | None)
      stream_hook(up, model, req_id) -> StreamingResponse
      finalize(data, model) -> dict   # 非流式：anthropic message → 客户端格式
    """
    try:
        payload = await request.json()
    except (ClientDisconnect, json.JSONDecodeError, ValueError):
        # ClientDisconnect：客户端在读请求体阶段断开——回包无人收，仅为不刷
        # starlette 完整堆栈（err.log 曾每次断开一条 Traceback）
        return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request_error"}}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request_error"}}, status_code=400)

    body, err = translate(payload)
    if err or body is None:
        return JSONResponse({"error": {"message": err or "请求体不合法", "type": "invalid_request_error"}}, status_code=400)

    incoming_headers = dict(request.headers)
    provider = _detect_provider(body, request.headers)
    body = _normalize_body(body)

    req_id = secrets.token_hex(8)
    logs.req(req_id, str(body.get("model") or "-"), bool(payload.get("stream")), _last_user_text(body))
    reqlog.begin(req_id, kind, str(body.get("model") or "-"),
                 bool(payload.get("stream")), _last_user_text(body))

    try:
        result = await _dispatch(req_id, body, incoming_headers, provider)
    except asyncio.CancelledError:
        reqlog.finish_error(req_id, "客户端断开", status=499)
        raise
    except Exception as err:  # noqa: BLE001 - 调度层意外异常也要收口监控条目
        reqlog.finish_error(req_id, f"网关内部错误: {err}", status=500)
        return JSONResponse(
            {"error": {"message": "网关内部错误", "type": "internal_error"}},
            status_code=500,
        )
    if not isinstance(result, _Upstream):
        return result

    model = str(body.get("model") or "")
    if payload.get("stream"):
        try:
            return stream_hook(result, model, req_id)
        except asyncio.CancelledError:
            await result.close()
            raise

    try:
        raw = await result.resp.aread()
        logs.req_ok(req_id)
    except asyncio.CancelledError:
        reqlog.finish_error(req_id, "客户端断开", status=499, t_first=result.t_first)
        raise
    except Exception as err:  # noqa: BLE001
        logs.req_err(req_id, f"读取上游响应失败: {err}")
        reqlog.finish_error(req_id, f"读取上游响应失败: {err}", status=502)
        _note_stream_abort(result, err, req_id)
        return JSONResponse({"error": {"message": f"读取上游响应失败: {err}", "type": "upstream_error"}}, status_code=502)
    finally:
        await result.close()
    data = _safe_json(raw.decode("utf-8", "ignore"))
    if not isinstance(data, dict) or data.get("type") != "message":
        reqlog.finish_error(req_id, "上游响应格式异常", status=502, t_first=result.t_first)
        return JSONResponse({"error": {"message": "上游响应格式异常", "type": "upstream_error"}}, status_code=502)
    usage = data.get("usage") or {}
    reqlog.finish_ok(req_id, t_first=result.t_first, status=result.resp.status_code,
                     input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
    return JSONResponse(finalize(data, model))


@router.post("/v1/chat/completions", dependencies=[Depends(verify_gateway_key)])
async def chat_completions(request: Request):
    """OpenAI Chat Completions 兼容端点（openai_compat 双向转换）。"""
    return await _run_compat_endpoint(
        request, "chat",
        translate=openai_to_anthropic,
        stream_hook=_openai_stream_response,
        finalize=anthropic_to_openai,
    )


def _translate_responses(payload: dict) -> tuple[dict | None, str | None]:
    """Responses → Chat Completions → Anthropic 两跳翻译。"""
    chat, err = responses_to_chat(payload)
    if err or chat is None:
        return None, err
    return openai_to_anthropic(chat)


@router.post("/v1/responses", dependencies=[Depends(verify_gateway_key)])
async def responses(request: Request):
    """OpenAI Responses API 兼容端点（入站 Responses → chat → anthropic，出站反向）。

    调度、重试、换号、验证码与 /v1/chat/completions 完全一致（公共骨架
    `_run_compat_endpoint`），只在两头做形状翻译。
    """
    return await _run_compat_endpoint(
        request, "responses",
        translate=_translate_responses,
        stream_hook=_responses_stream_response,
        finalize=lambda data, model: chat_to_response(anthropic_to_openai(data, model), model),
    )


@router.post("/v1/messages/count_tokens", dependencies=[Depends(verify_gateway_key)])
async def count_tokens(request: Request):
    """Anthropic count_tokens 端点：本地确定性估算。

    上游（Plan 通道与 api.z.ai）**没有**这个端点（2026-11-02 实测 404），但
    Anthropic SDK / Claude Code 会先调它做上下文预算，缺了会直接中断会话。
    这里只做估算：不占账号额度、不打上游、不需要可用账号（池空也能回）。

    估算对象是 **transform 之后**的形状（含官方 system 三块 + 日期轮，
    线上标定固定开销 ≈400 tok）——2026-11-03 实测：只算客户端原始 body 时
    6 tok 的请求实际计费 341，预算严重失真。
    """
    try:
        body = await request.json()
    except (ClientDisconnect, json.JSONDecodeError, ValueError):
        return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request"}}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request_error"}},
            status_code=400,
        )
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        return JSONResponse({"error": {"message": "必须提供 model 参数", "type": "invalid_request_error"}}, status_code=400)
    _normalize_body(body)
    # 2026-11-17 review：_normalize_body 会原地剥离 provider 前缀/改写别名，
    # 必须改写后再取——否则 poweredBy 注入的是带前缀旧值（差一个模型名的估算偏差）
    model = str(body.get("model") or model)
    # CPU 卸载（2026-11-22 迭代二 F2-4）：deepcopy + 全量 transform + 逐字符
    # 计数对晚期会话 1-5MB body 是 0.3-1.5s 纯 CPU——此前同步跑在事件循环里
    # 阻塞全部在飞 SSE 转发。Claude Code 每轮对话前都调本端点，高峰期并发
    # count_tokens 会串行放大卡顿。
    return {"input_tokens": await asyncio.to_thread(
        estimate_input_tokens_after_transform, body, model)}


def _note_stream_abort(up: _Upstream, err: Exception, req_id: str) -> None:
    """流中途中断的账号级记账与换绑触发（2026-11-16 盲区收口）。

    建连失败（1320 分支）有完整链路：record_result + note_conn_fail +
    verify_then_rebalance。而「已建连、读到一半断」（RemoteProtocolError /
    incomplete chunked read）此前只写 reqlog——既不进 recent_results（后台
    看不到失败），也不触发 egress_pool（坏节点永远换不掉）。此处补齐：
    与建连失败同语义（出口链路故障），共用同一聚类 key 与换绑触发器。"""
    account = getattr(up, "account", None)
    if account is None:
        return
    detail = f"流中断: {err}"[:120]
    account.record_result(False, detail)
    if settings.EGRESS_SUPPLY == "tetherpool" and settings.PER_ACCOUNT_EGRESS:
        egress.note_conn_fail(_messages_egress(account))
        _spawn_bg(_egress_pool_singleton.verify_then_rebalance(
            account, reason="node_unreachable"))


def _sse_guard(req_id: str, up: _Upstream, fail_frames=None):
    """SSE 流统一异常契约装饰器（2026-11-14 review：三份消费体各自复制同一段
    499/502/中断记账 + close 兜底，收敛后行为逐字节不变）。

    fail_frames：UpstreamStreamError（上游在流内下发 error 事件）时产出客户端
    可识别的失败帧——转译层各自形态；None = 无转译层的透传路径，该异常与普通
    异常同走「流传输中断」记账（与原 to_streaming 行为一致）。

    传输层中断也产出失败帧（2026-11-22 迭代二 P1 根修）：此前只有流内 error
    事件给帧，传输层异常（Server disconnected / ReadTimeout）走 else 分支吞掉
    后生成器正常结束 = 客户端看到「干净 EOF」，宽容解析的 SDK 把半截回答当
    完整成功——2026-11-16 事故（15 条 Server disconnected）正是此形态。现
    fail_frames 存在时（流已开帧且属转译层）传输中断同样产出错误帧；透传路径
    无协议错误帧可用，维持记账现状（reqlog 已记错误）。"""
    def decorate(gen_fn):
        async def guarded():
            try:
                async for item in gen_fn():
                    yield item
            except asyncio.CancelledError:
                reqlog.finish_error(req_id, "客户端断开", status=499, t_first=up.t_first)
                raise
            except Exception as err:  # noqa: BLE001
                if fail_frames is not None and isinstance(err, UpstreamStreamError):
                    # 上游在流内下发 error 事件：必须以客户端可识别的错误帧收尾，
                    # 不能让半截回答静默变成「成功」（2.7.33）
                    logs.req_err(req_id, f"上游流式错误: {err}")
                    reqlog.finish_error(req_id, f"上游流式错误: {err}", status=502,
                                        t_first=up.t_first)
                    for frame in fail_frames(err):
                        yield frame
                else:
                    logs.req_err(req_id, f"流传输中断: {err}")
                    reqlog.finish_error(req_id, f"流传输中断: {err}", t_first=up.t_first)
                    _note_stream_abort(up, err, req_id)
                    if fail_frames is not None:
                        # 传输层中断（非流内 error）：同样产出失败帧，防半截
                        # 回答以干净 EOF 呈现成功（2026-11-22 迭代二 P1）
                        for frame in fail_frames(err):
                            yield frame
            finally:
                await up.close()
        return guarded
    return decorate


def _openai_stream_response(up: _Upstream, model: str, req_id: str) -> StreamingResponse:
    """把上游 Anthropic SSE 事件流转换为 OpenAI chunk 流。"""
    conv = StreamConverter(model)

    @_sse_guard(req_id, up, fail_frames=lambda err: (
        error_sse(str(err), getattr(err, "code", None)), conv.done()))
    async def _iter():
        yield conv.start()
        async for line in up.resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str:
                continue
            evt = _safe_json(data_str)
            if isinstance(evt, dict):
                for out in conv.feed(evt):
                    yield out
        if conv.finish_reason is None:
            raise UpstreamStreamError("上游 SSE 流未正常结束（缺少 message_delta）",
                                      "upstream_stream_truncated")
        yield conv.done()
        logs.req_ok(req_id)
        reqlog.finish_ok(req_id, t_first=up.t_first, status=up.resp.status_code,
                         input_tokens=conv.usage.get("prompt_tokens"),
                         output_tokens=conv.usage.get("completion_tokens"))

    return StreamingResponse(_iter(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


def _responses_stream_response(up: _Upstream, model: str, req_id: str) -> StreamingResponse:
    """上游 Anthropic SSE → Responses 事件族（经 chat chunk 中转，复用两套转换器）。"""
    chat_conv = StreamConverter(model)
    resp_conv = ResponsesStreamConverter(model)

    @_sse_guard(req_id, up,
                fail_frames=lambda err: resp_conv.fail(
                    str(err), getattr(err, "code", None)))
    async def _iter():
        for out in resp_conv.start():
            yield out
        async for line in up.resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str:
                continue
            evt = _safe_json(data_str)
            if not isinstance(evt, dict):
                continue
            for chunk in chat_conv.feed_events(evt):
                for out in resp_conv.feed_chunk(chunk):
                    yield out
        if chat_conv.finish_reason is None:
            raise UpstreamStreamError("上游 SSE 流未正常结束（缺少 message_delta）",
                                      "upstream_stream_truncated")
        for out in resp_conv.done():
            yield out
        logs.req_ok(req_id)
        reqlog.finish_ok(req_id, t_first=up.t_first, status=up.resp.status_code,
                         input_tokens=chat_conv.usage.get("prompt_tokens"),
                         output_tokens=chat_conv.usage.get("completion_tokens"))

    return StreamingResponse(_iter(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


def _provider_chain(provider: str) -> list[str]:
    """跨 provider 降级链（Magpie 模式）。

    首选显式指定的 provider，其后按 `settings.PROVIDER_FALLBACK_ORDER` 里
    位于它之后的 provider 补齐（默认 zai → bigmodel）。裸模型名与 `zai/`
    前缀都落在 zai，zai 池没号时自动下沉 bigmodel；`bigmodel/` 前缀只在
    bigmodel 池内调度（order 里它已是最后一站）。
    """
    order = list(settings.PROVIDER_FALLBACK_ORDER)
    if provider in order:
        return order[order.index(provider):]
    return [provider]


async def _dispatch(req_id, body, incoming_headers, provider):
    """多账号负载均衡调度：_Upstream（成功）或 JSONResponse（错误）。

    调度准则：
    1. 同一上下文亲和性：多轮请求绑定同一账号，提高 Cache 命中与局部性；
    2. 新请求多账号负载均衡：分配到在飞负载最低的账号（同负载轮询平局）；
    3. 单账号并发限制：写死 3（2→10→3 纠正口径），满载或故障时无缝溢出至其他可用账号；
    4. 满载跳过不计入 MAX_ACCOUNT_ATTEMPTS；全满/无号 → 503；
    5. 跨 provider 降级：当前 provider 池无可用号时，按 PROVIDER_FALLBACK_ORDER
       下沉到下一 provider（Magpie 模式，zai 池空自动用 bigmodel）。
    """
    ctx_info = extract_context_key(body, incoming_headers, provider=provider)
    pinned_id = affinity_manager.get(ctx_info.key) if ctx_info.is_continuation else None
    if pinned_id:
        logs.info(req_id, f"会话亲和命中: key={ctx_info.key} -> account={pinned_id}")

    tried: set[str] = set()
    limit = _limit()
    inflight_full_seen = False
    providers = _provider_chain(provider)

    # 套餐窗口闸门（pool_hold）入口快速失败：全池确认枯竭且**没有任何可用的
    # Key 回退归宿**时直接 429，不再白走 5 轮账号×验证码检查（2026-11-12 线上
    # 实证：真空期每请求白撞 5 轮、247 次全失败）。「可用归宿」= JWT 号持有
    # Key **且** 该 Key 不在 1113 无资源包冷却中——只看「持有」会把 Key 也死透
    # 的混合池放行进循环，最终仍落到裸 503（无 Retry-After，review P2 #1）。
    # 有真归宿的号不在此拦：Key 花自己的余额，与套餐窗口无关，交给正常循环走
    # _try_account 的「gate 拒→切 Key」。
    if (
        "zai" in providers
        and gate.refusal_reason() == "pool_hold"
        and not any(
            a.has_apikey_fallback() and not _key_no_balance_cooling(a.id)
            for a in store.list_accounts("zai")
            if a.mode == "jwt"
        )
    ):
        wait = gate.retry_after()
        logs.req_err(req_id, f"套餐窗口闸门 pool_hold，入口快速失败（Retry-After {wait}s）")
        reqlog.finish_error(req_id, "gate_pool_hold", status=429)
        return JSONResponse(
            {"error": {"message": f"套餐窗口真空期（全池额度耗尽），请 {wait}s 后重试",
                       "type": "gate_pool_hold"}},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )

    for pi, active_provider in enumerate(providers):
        # 尝试预算是 **按 provider** 计的（2.7.33）：此前 attempts 跨 provider 共享，
        # zai 池烧满 5 次后 bigmodel 一次也轮不到（降级链名存实亡）。tried 仍跨
        # provider 保留，同一账号不会被重复尝试。
        attempts = 0
        while attempts < MAX_ACCOUNT_ATTEMPTS:
            account = store.select(
                active_provider,
                skip_ids=tried,
                inflight=_inflight if limit > 0 else None,
                pinned_id=pinned_id,
                max_inflight=limit if limit > 0 else 2,
                model=str(body.get("model") or "") or None,
            )
            if account is None:
                break  # 本 provider 池已无可选账号 → 下沉下一 provider
            tried.add(account.id)
            pinned_id = None

            # Key 无资源包（1113）冷却中的账号跳过：再选它只会重演一次必然
            # 失败的上游调用（同满载跳过，不计 attempts）。**仅限无可用 Plan
            # 通道的账号**——ACTIVE 双通道账号的 Plan 是健康的，跳过整号等于
            # 让 Key-1113 把 Plan 连坐 1 小时（冷却记忆仍保留：路由到 Key 时
            # 依旧有界重探）。
            if _key_no_balance_cooling(account.id) and not account.uses_plan_channel():
                logs.warn(req_id, f"账号 {account.name} Key 无资源包冷却中，跳过")
                continue

            # 模型级额度耗尽冷却跳号（2.7.29）：该号在本模型上已确认 1005/1113，
            # 再选它只会重演一次必然失败的 1005（同满载跳过，不计 attempts）。
            # 粒度是（账号，模型）——同号其它模型额度独立，不连坐；TTL 到期或
            # billing 刷新确认有可用窗口即恢复重探。
            if plan_guard.cooling(account.id, str(body.get("model") or "")):
                logs.warn(req_id, f"账号 {account.name} 模型 {body.get('model')} 额度耗尽冷却中，跳过")
                continue

            slot_box: list[str | None] = [None]
            if limit > 0:
                if _inflight.get(account.id, 0) >= limit:
                    inflight_full_seen = True
                    logs.warn(req_id, f"账号 {account.name} 并发已满（{_inflight.get(account.id, 0)}/{limit}），切换下一个")
                    continue
                # 在任何异步挂起点（await）前同步占槽，消除 Check-then-Act 竞态击穿上限
                _inflight[account.id] = _inflight.get(account.id, 0) + 1
                slot_box[0] = account.id

            attempts += 1
            # 结构上能否用到验证码（Plan 通道）；是否**真的带**由上游 captcha 配置决定：
            # 线上 skip_model_request=true ⇒ 官方客户端模型请求不带验证码头，hub 也必须不带
            # （带了就是「官方不会干的事」，3012 的结构性嫌疑）。上游若仍回 3007 要码，
            # _try_account 会补码重试。渠道梯内 zcode-plan(`zai`) 才用验证码。
            plan_channel = account.provider == "zai" and account.uses_plan_channel()
            try:
                needs_captcha = plan_channel and await captcha_manager.model_requests_need_captcha(
                    _messages_egress(account), egress.account_proxy(account)
                )
                result = await _try_account(
                    req_id, account, body, incoming_headers, plan_channel, needs_captcha,
                    slot_box,
                )
            except BaseException:
                if slot_box[0] is not None:
                    _release_slot(slot_box[0])
                    slot_box[0] = None
                raise
            if result is _NEXT_ACCOUNT:
                if slot_box[0] is not None:
                    _release_slot(slot_box[0])
                    slot_box[0] = None
                continue
            if isinstance(result, _Upstream):
                if ctx_info.key:
                    affinity_manager.bind(ctx_info.key, account.id)
                held = slot_box[0]
                slot_box[0] = None
                if held is not None:
                    result.on_close = _make_slot_releaser(held)
                return result
            if slot_box[0] is not None:
                _release_slot(slot_box[0])
                slot_box[0] = None
            # 仅在上游流成功建立（_Upstream）时才记录会话亲和；4xx 等错误不建立绑定
            return result

        if pi + 1 < len(providers):
            logs.info(
                req_id,
                f"provider {active_provider} 池无可选账号，跨 provider 降级 "
                f"{providers[pi + 1]}",
            )

    # 进程级闸门拒绝（套餐窗口/分钟预算）期间的兜底 + 「全部出口被 edge/busy
    # hold」的还原形态：必须带真实原因与 Retry-After，而不是误导性的
    # 「无可用账号」。rate_limit/busy_hold/pool_hold 是限流语义回 429（客户端按
    # 限流退避重试，magpie 同款；pool_hold 的 Retry-After 指向下一个套餐窗口），
    # edge_hold（IP 被封）回 503。per-account 出口隔离（2.7.36）下 edge/busy
    # 按账号 tag 分键、循环内逐账号跳号——只有**全部**活跃出口都被 hold 才走到
    # 这里（共享模式 = 旧全池行为，逐字节还原）。
    reason = gate.global_refusal_reason()
    hold_tag = "shared"
    if not reason:
        active_tags = sorted({
            _messages_egress(a) for a in store.list_accounts("zai")
            if a.enabled and a.status == Status.ACTIVE
        })
        held = [t for t in active_tags
                if gate.hold_reason(t) in ("edge_hold", "busy_hold")]
        if active_tags and len(held) == len(active_tags):
            hold_tag = held[0]
            reason = gate.hold_reason(hold_tag)
    if reason:
        wait = gate.retry_after(hold_tag)
        status = 429 if reason in ("rate_limit", "busy_hold", "pool_hold") else 503
        logs.req_err(req_id, f"闸门 {reason}，拒绝本请求（Retry-After {wait}s）")
        reqlog.finish_error(req_id, f"gate_{reason}", status=status)
        return JSONResponse(
            {"error": {"message": f"上游保护闸门触发（{reason}），请 {wait}s 后重试",
                       "type": f"gate_{reason}"}},
            status_code=status,
            headers={"Retry-After": str(wait)},
        )

    # 并发饱和 vs 真不可用（2026-11-14 review）：有账号纯粹因 inflight 满被滤掉
    # 时给客户端 Retry-After——槽位秒级释放，立刻重试就有位；真无账号才裸 503。
    pool_saturated = inflight_full_seen or _pool_inflight_saturated(limit)
    suffix = "（并发饱和，Retry-After 5s）" if pool_saturated else ""
    logs.req_err(req_id, f"无可用账号 / 额度均已耗尽 / 并发已满{suffix}")
    # 池里全是「已标 EXHAUSTED」的号时走不到上面 exhaust 分支（select 先滤掉），
    # 套餐窗口闸门在这里补触发——重启后真空期首请求也能进入快速失败闭环
    _note_pool_exhausted(trigger=None)
    reqlog.finish_error(req_id, "无可用账号 / 额度均已耗尽 / 并发已满", status=503)
    return JSONResponse(
        {"error": {"message": "所有账号均不可用、额度已用完或并发已满，请在后台检查账号状态", "type": "no_available_account"}},
        status_code=503,
        headers={"Retry-After": "5"} if pool_saturated else None,
    )


def _business_error_code(data: dict) -> int | None:
    """HTTP 200 承载的业务错误码（Plan 通道实测形态 `{"code":1005,"msg":...}`）。

    实现在 `app.business_error`（gateway / quota 共用一份判定，避免两处漂移）。
    """
    return business_error.business_code(data)


def _status_for_business_code(code: int) -> int:
    """业务码 → 等价 HTTP 状态（复用下方已有的错误分支，不另起一套处置）。

    这里**不写死映射表**：风控码与额度码都取自 constants，改常量即同步生效，
    不会出现「常量加了 1113、映射忘了」这类静默漂移（单测把两边对齐钉住）。
    """
    if code == constants.RISK_BUSINESS_CODE:
        return constants.RISK_CONTROL_HTTP_STATUSES[0]
    if code in constants.EXHAUST_BUSINESS_CODES:
        return constants.EXHAUST_HTTP_STATUSES[0]
    if code in constants.RATE_LIMIT_429_CODES:
        return 429
    return 400


def _buffered_response(resp: httpx.Response, raw: bytes) -> httpx.Response:
    """把已读净的正文包成内存响应，供下游按原语义消费。

    去掉 content-encoding/content-length/transfer-encoding：正文已是解码后的
    字节，保留这些头会让下游再解一次（httpx 对内存响应仍会解 content-encoding）。
    """
    drop = ("content-encoding", "content-length", "transfer-encoding")
    headers = [(k, v) for k, v in resp.headers.items() if k.lower() not in drop]
    return httpx.Response(resp.status_code, headers=headers, content=raw)


def _release_slot(account_id: str) -> None:
    n = _inflight.get(account_id, 0) - 1
    if n <= 0:
        _inflight.pop(account_id, None)
    else:
        _inflight[account_id] = n


def _park_slot(slot_box: list[str | None] | None) -> None:
    """等待（429/验证码/5xx）前释放并发槽，避免把账号冻住数分钟。"""
    if slot_box and slot_box[0] is not None:
        _release_slot(slot_box[0])
        slot_box[0] = None


def _reacquire_slot(account: Account, slot_box: list[str | None] | None) -> bool:
    """等待结束后重新占槽；占不到则让调用方换号。"""
    if slot_box is None:
        return True
    limit = _limit()
    if limit <= 0:
        return True
    if _inflight.get(account.id, 0) >= limit:
        return False
    _inflight[account.id] = _inflight.get(account.id, 0) + 1
    slot_box[0] = account.id
    return True


def _make_slot_releaser(account_id: str):
    def _release() -> None:
        _release_slot(account_id)
    return _release


_NEXT_ACCOUNT = object()


# fire-and-forget 后台任务强引用：事件循环对 task 只持弱引用，裸 create_task
# 会被 GC 中途静默丢弃（同 main.py 启动安装序已修过的缺陷，2026-09 review）。
_bg_tasks: set[asyncio.Task] = set()


def _spawn_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    # 异常留痕（2026-11-22 review P3 根修）：discard 回调不查异常，rebalance/
    # verify_then_rebalance 内层逃逸的异常（历史 AttributeError 事故同形态）
    # 会静默消失零归因。CancelledError 属正常停机不告警。
    def _done(t: asyncio.Task) -> None:
        _bg_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logs.err("gateway", f"后台任务异常退出: {exc!r}")
    task.add_done_callback(_done)


# 账号并发限制：account_id → 在飞请求数。asyncio 单线程事件循环下
# check+inc 原子；释放走 _Upstream.close / 失败路径，泄漏面在测试钉住。
_inflight: dict[str, int] = {}

# Key 通道 1113「无资源包」（永久态）的选号冷却记忆：account_id → 解禁 epoch。
# 不记的话每个请求都会重选该号去撞一次必然失败的 1113（2026-11-11 线上实证：
# 151 个请求 = 151 次白烧上游调用）。进程内记忆：重启即忘，重探一次代价可接受；
# 后台手动启用账号时清除（用户明确意图 = 立即重试）。
_key_no_balance: dict[str, float] = {}

# pool_hold 证据链补查的进程级节流记忆：account_id → 上次探查发起时刻
# （epoch）。真空期 balances 为空时证据点永不闭合，无此闸则每条请求都对
# 全池 stale 号 spawn billing（review P1 整改，2026-11-12）。重启即忘
_pool_probe_last: dict[str, float] = {}


def clear_key_no_balance(account_id: str) -> None:
    """后台启用/凭证变更时清除该号的 Key 无余额冷却，允许立即重探。"""
    _key_no_balance.pop(account_id, None)


def key_no_balance_remaining(account_id: str, now: float | None = None) -> int:
    """该号 Key 通道 1113 无余额冷却剩余秒数（<=0 = 不在冷却）。只读，供 admin 可见。"""
    return max(0, int(_key_no_balance.get(account_id, 0) - (now or time.time())))


def _key_no_balance_cooling(account_id: str, now: float | None = None) -> bool:
    until = _key_no_balance.get(account_id, 0)
    if not until:
        return False
    if (now or time.time()) >= until:
        _key_no_balance.pop(account_id, None)  # 到期自然重探
        return False
    return True


def _spawn_bg_refresh(accounts: list[Account]) -> None:
    """pool_hold 证据链补查的有界派发：同时在飞的 _safe_refresh 封顶
    GATE_POOL_PROBE_CONCURRENCY，其余排队（2026-12-01 生产实证：全池 324 号 stale
    时同秒各起一个 fetch_quota client，出口全死 → 20s 后 966 条 billing 连接
    齐超时；每号 ~1.5MB 堆不随 close 归还，RSS 一分钟 121→601MB）。"""
    sem = asyncio.Semaphore(settings.GATE_POOL_PROBE_CONCURRENCY)

    async def _one(account: Account) -> None:
        async with sem:
            await _safe_refresh(account)

    for account in accounts:
        _spawn_bg(_one(account))


def _note_pool_exhausted(trigger: Account | None = None) -> None:
    """账号 Plan 通道判额度耗尽后，评估是否触发套餐窗口闸门（pool_hold）。

    调用时机两处：① _try_account 的 exhaust 分支（本请求真实撞到 1113/额度
    耗尽，trigger=该账号）；② _dispatch 的「无可用账号」兜底（全池已被标
    EXHAUSTED、select 直接滤光，见下）。判定口径（保守优先，绝不误拦——
    2026-11-12 线上 247 次真空期白撞教训）：只有当**全部** JWT 账号都返回
    「确认枯竭」（每个号都有过期后实查证据 quota_verified_at > 最新
    expires_at，且无当前可用窗口）时才拦；任意一号是可用（0.0）或不可判定
    （None——快照空/陈旧/新号）都不拦，但会补 _safe_refresh 后台实查把证据
    链续上（见下方 stale 分支注释）。next_start 取全池最小未来
    effective_at；无未来窗口给 -1，由 gate 用上限兜底。

    额度恢复由 quota.fetch_quota 的可用窗口分支主动 clear_pool_hold，形成
    「拦截 → 后台刷新确认 → 恢复即解」闭环。
    """
    accounts = [a for a in store.list_accounts("zai") if a.mode == "jwt"]
    if not accounts:
        return
    verdicts = []
    stale: list[Account] = []
    for a in accounts:
        verdict = a.next_window_start()
        if verdict is None:
            stale.append(a)
            continue
        verdicts.append(verdict)
    if stale:
        # 证据链未闭合（快照空/陈旧）→ 不拦（保守优先），但**补后台实查**把
        # 证据链续上。没有这一步是死锁：EXHAUSTED 号被 select 滤掉后不会有任何
        # 请求真实撞到它们（exhaust 分支的刷新也就永不执行），quota_verified_at
        # 永远停在上一个日窗之前 → 全池 None → 闸门永不触发（2026-11-12 线上
        # 实证：真空期 34/34 请求全裸 503，0 次 pool_hold 拦截）。_safe_refresh
        # 自带 60s 去抖，一轮 billing 后 verified_at 越过 max_ends，下一请求
        # 即进入快速失败闭环——裸 503 时代从「整个真空期」缩到「一轮实查」。
        # 探查另有**进程级节流**（review P1 整改）：60s 去抖挡不住「balances
        # 为空 → 证据点不打 → 账号永远 stale → 每请求都 spawn」的持续形态
        # （线上实锤 22:49 刷新跑了但 verified_at 未动），首探立即、后续按
        # GATE_POOL_PROBE_MIN_SECONDS 每号限频，把 billing 轰炸压回 monitor 量级
        now = time.time()
        probes: list[Account] = []
        for a in stale:
            last_probe = _pool_probe_last.get(a.id, 0.0)
            if now - last_probe < settings.GATE_POOL_PROBE_MIN_SECONDS:
                continue
            _pool_probe_last[a.id] = now
            probes.append(a)
        _spawn_bg_refresh(probes)
        return  # 不可判定 → 放行，让真实请求去定生死
    if any(v == 0.0 for v in verdicts):
        return  # 任一号当前可用 → 不拦（-1.0 = 枯竭但无未来窗口，照拦）
    # EXHAUSTED 号的恢复探查补链（2026-11-22 review P2 根修）：EXHAUSTED 号有
    # 枯竭证据（verdict 非 None）不进上面的 stale 列表，恢复唯一来源 = quota
    # monitor 定时刷新。monitor 被后台关闭（quota_refresh_interval=0）时刷新
    # 链断 → EXHAUSTED 号被 select 滤掉永远等不到真实请求触发 exhaust 分支
    # → 恢复死锁。到达本行 = 全池确认枯竭，对 EXHAUSTED 号做同款节流 spawn
    # （与 stale 共用 _pool_probe_last 限频），任何配置下恢复链都有兜底来源。
    now = time.time()
    probes = []
    for a in accounts:
        if a.status == Status.EXHAUSTED and a.mode == "jwt" and a.allows_billing():
            last_probe = _pool_probe_last.get(a.id, 0.0)
            if now - last_probe < settings.GATE_POOL_PROBE_MIN_SECONDS:
                continue
            _pool_probe_last[a.id] = now
            probes.append(a)
    _spawn_bg_refresh(probes)
    future = [v for v in verdicts if v > 0]
    next_start = min(future) if future else -1.0
    now = time.time()
    if gate.pool_hold_remaining(now) > 0:
        return  # 已在 hold 中：刷新到更早的窗口点才有意义，否则不动
    gate.note_pool_exhausted(next_start, now=now)
    when = (
        time.strftime("%m-%d %H:%M", time.localtime(next_start))
        if next_start > 0
        else f"未知（{settings.GATE_POOL_HOLD_MAX_SECONDS}s 后重探）"
    )
    trigger_note = f"（{trigger.name} 判额度耗尽）" if trigger else ""
    logs.warn(
        "gate",
        f"套餐窗口闸门触发：全池 {len(accounts)} 号确认枯竭{trigger_note}，"
        f"暂停 plan 渠道至 {when}",
    )


def _note_exhausted(account: Account, model_name: str | None,
                    reset_ts: float | None = None) -> None:
    """额度耗尽记账三件套（2026-11-14 review 去重：1005 与 429-1113 分支曾各自
    复制同一段，且 1113 分支漏了 reset_ts 精化）。

    - 后台 billing 刷新（去抖共享 last_checked_at）
    - 池证据链（全池确认枯竭 → pool_hold）
    - 模型级冷却：Plan 通道确认耗尽的（账号，模型）组合记一笔，后续点名同模型
      的请求直接跳号（不撞必然的 1005/1113）；同号其它模型额度独立不连坐
      （2.7.29）。model_name 传 None（非 Plan 通道/无模型名）时跳过。
    reset_ts 有上游 reset 字段时用之，否则回退固定冷却窗。
    """
    _spawn_bg(_safe_refresh(account))
    _note_pool_exhausted(account)
    if model_name and model_name != "-":
        plan_guard.note(
            account.id, model_name,
            reset_ts or (time.time() + settings.PLAN_MODEL_EXHAUST_COOLDOWN),
        )


def _limit() -> int:
    """当前并发上限。写死 3（对齐上游 ZCode 单账号并发），env/meta 一律无效。"""
    return store.account_concurrency()


def _pool_inflight_saturated(limit: int) -> bool:
    """zai 池 ACTIVE 账号的 inflight 是否全部打满（并发饱和 ≠ 账号真不可用，
    槽位秒级释放——2026-11-14 review：此形态原来落裸 503 无 Retry-After）。"""
    if limit <= 0:
        return False
    pool = [a for a in store.list_accounts("zai")
            if a.enabled and a.status == Status.ACTIVE]
    return bool(pool) and all(_inflight.get(a.id, 0) >= limit for a in pool)


class _Upstream:
    """已建立的上游成功流：由调用方消费并负责关闭。"""

    __slots__ = ("resp", "cm", "client", "t_first", "account_name", "mode",
                 "on_close", "gate_release", "_closed", "account")

    def __init__(self, resp: httpx.Response, cm, client: httpx.AsyncClient | None,
                 t_first: float | None = None, account_name: str = "", mode: str = "",
                 on_close=None, gate_release=None, account=None) -> None:
        self.resp = resp
        self.cm = cm
        self.client = client
        self.t_first = t_first
        self.account_name = account_name
        self.mode = mode
        self.on_close = on_close
        self.gate_release = gate_release
        self._closed = False
        # 流中途中断（RemoteProtocolError / incomplete chunked read）的归因锚点：
        # 建连失败有 1320 分支接聚类+换绑，而「已建连、流读到一半断」走
        # _sse_guard / aread——没有 account 引用就永远够不到 egress_pool
        # （2026-11-16 trial-mvxmwyrg 事故：15 条 Server disconnected 全是
        # 此形态，坏节点被「探针通=瞬态」+「流中断不触发」双重盲区保住）
        self.account = account

    async def close(self) -> None:
        """幂等关闭：释放上游流、并发槽位与进程级闸门，重复调用安全。

        cm/client 可能为 None（200 业务错误的正文已读净并包成内存响应），
        只释放仍然存在的部分。
        """
        if self._closed:
            return
        self._closed = True
        if self.cm is not None:
            await self.cm.__aexit__(None, None, None)
        if self.client is not None:
            await self.client.aclose()
        for callback in (self.on_close, self.gate_release):
            if callback is None:
                continue
            try:
                callback()
            except Exception as exc:  # noqa: BLE001 - 释放失败不掩盖主流程，但必须留痕
                logs.warn("slot", f"槽位/闸门释放回调异常（可能泄漏）: {exc!r}")

    def to_streaming(self, req_id: str) -> StreamingResponse:
        """原样透传（/v1/messages 直通路径）。

        ToolSearch 别名反向还原（Magpie searchNamed 同款）：请求侧把客户端的
        ToolSearch 改名成了 ToolSearchTool（body_transform），模型对别名的
        调用在这里还原回原名，客户端看到的一直是自己的工具名。对不含别名的
        响应只有一次 memchr 级扫描，热路径开销可忽略；跨分块截断的 token 由
        尾部保留窗处理。/v1/messages 的流式与非流式都走这里，一处覆盖两态。
        """
        up = self

        @_sse_guard(req_id, up)
        async def _body_iter():
            alias = body_transform.TOOL_SEARCH_ALIAS.encode()
            name = body_transform.TOOL_SEARCH.encode()
            keep = len(alias) - 1  # 尾部保留窗：token 可能被分块边界截断
            tail = b""
            saw_bytes = False
            async for chunk in up.resp.aiter_bytes():
                if chunk:
                    saw_bytes = True
                buf = tail + chunk
                if alias not in buf:
                    # 快路径：本窗无别名（含截断形态）——但 buf 末尾 keep-1 字节
                    # 仍可能是被截断的别名前缀，必须留到下一窗拼接
                    if len(buf) > keep:
                        yield buf[:-keep]
                        tail = buf[-keep:]
                    else:
                        tail = buf
                    continue
                if len(buf) > keep:
                    head, tail = buf[:-keep], buf[-keep:]
                else:
                    head, tail = b"", buf
                if alias in head:
                    head = head.replace(alias, name)
                if head:
                    yield head
            if tail:
                yield tail.replace(alias, name)
            if not saw_bytes:
                raise RuntimeError("上游返回空响应流")
            logs.req_ok(req_id)
            reqlog.finish_ok(req_id, t_first=up.t_first, status=up.resp.status_code)

        return StreamingResponse(_body_iter(), status_code=up.resp.status_code,
                                 media_type=up.resp.headers.get("content-type", "application/json"),
                                 headers={"Cache-Control": "no-cache"})


def _channel_ladder(account: Account) -> list[str]:
    """账号渠道优先梯（Magpie 模式）。

    zai：zcode_plan（jwt @ zcode-plan 代理）→ apikey（api.z.ai）；
    bigmodel：bigmodel（api key）。仅当账号确持对应凭证才入梯。
    """
    if account.provider == "zai":
        ladder: list[str] = []
        if account.uses_plan_channel():
            ladder.append("zai")
        if bool((account.api_key or "").strip()):
            ladder.append("zai_fallback")
        return ladder
    if account.provider == "bigmodel":
        return ["bigmodel"] if bool((account.api_key or "").strip()) else []
    return []


def _parse_exhaust_reset(text: str) -> float | None:
    """从额度耗尽文案中尽力解析重置时间戳（仅未来时间）；解析不到返回 None。

    1310「已达周/月使用上限」可能带下一次重置时间（ISO/日期时间形态）。
    解析失败不阻塞主流程——额度恢复最终由 billing 刷新兜底。
    """
    m = re.search(
        r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})(?:日|[T\s]+)?"
        r"(?:(\d{1,2})[:时](\d{2})(?:[:分](\d{2}))?)?",
        text,
    )
    if not m:
        return None
    try:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4) or 0)
        mm = int(m.group(5) or 0)
        ss = int(m.group(6) or 0)
        ts = datetime.datetime(y, mo, d, hh, mm, ss).timestamp()
    except (ValueError, OSError):
        return None
    return ts if ts > time.time() else None


async def _try_account(req_id, account, body, incoming_headers, plan_channel,
                       needs_captcha, slot_box: list | None = None):
    """尝试用单个账号转发，含渠道优先梯、验证码续期与可配置重试。

    渠道梯（Magpie 模式，见 _channel_ladder）：
      zai：zcode_plan（jwt @ zcode-plan 代理）→ apikey（api.z.ai）
    错误处理策略（参数见 settings，均可用环境变量调整）：
      - 验证码挑战：清池换码重建请求，最多 MAX_CAPTCHA_RETRIES 次（仅 zcode_plan）
      - 429 按业务码分流：
        · 3008/3009/3010（并发族）→ 短退避重试，不算账号故障；同一请求连续
          两次被拒计一次真饱和信号，累计触发进程级 busy-hold（app/gate.py）
        · 1302/1303（真限流）→ 账号休息 RATE_LIMIT_COOLDOWN 秒并下沉下一渠道
        · 其它（频控）→ **不冷却账号**，按上游 Retry-After（封顶
          RETRY_429_WAIT_MAX）或 RETRY_429_WAIT 等待后原地重试，最多
          RETRY_429_TIMES 次；耗尽后下沉下一渠道（plan → apikey），再耗尽
          换号且账号保持可用
      - 5xx 等一般错误：重试最多 RETRY_5XX_TIMES 次；耗尽后账号冷却
        COOLING_SECONDS 并换下一个账号
      - 风控（3012/405「unusual activity」）：指数退避冷却（base 900s 起，封顶
        24h），累计 RISK_BAN_STRIKES 次升级禁用（UI 展示），人工确认恢复
      - 边缘 405（HTML 封 IP 页）：全进程暂停 plan 渠道 GATE_EDGE_HOLD_SECONDS，
        不冷却/禁用任何账号（被封的是出口 IP，不是账号）
      - 1310（周/月使用上限）：额度耗尽信号，标记 EXHAUSTED 并尽力解析重置
        时间写入 cooling_until（不是频控，不重试）
    """
    ladder = _channel_ladder(account)
    if not ladder:
        account.record_result(False, "无可用渠道凭证")
        _mark(account, Status.INVALID, "无可用渠道凭证")
        logs.warn(req_id, f"账号 {account.name} 无可用渠道凭证，切换下一个")
        return _NEXT_ACCOUNT

    channel_idx = 0
    channel = ladder[0]
    captcha_retries = 0
    # 单请求全局补码预算（2026-11-22 review P2 根修）：MAX_CAPTCHA_RETRIES 是
    # 每账号上限，换号后从 0 起算——5 账号 × 3 次 = 单请求最多 15 次求解，
    # 池空现解 10-40s/枚，极端形态（出口被持续要求验证码）单请求拖 5-20 分钟
    # 白烧求解预算。进程级计数换号不重置：吃满即拒（对齐 CaptchaSolveError
    # 的 500 兜底回执），请求侧止损优先。
    captcha_solves_total = 0
    retries_429 = 0
    retries_5xx = 0
    model_name = str(body.get("model") or "-")
    # 验证码必须与本次 zcode-plan 请求同出口（见 app/egress.py）；记下来供失败日志佐证
    captcha_egress = _messages_egress(account) if plan_channel else None
    gate_acquired = False

    def _drop_gate() -> None:
        """归还闸门槽位。等待后 continue 会重新申请——每次上游尝试都算一次预算；
        长等待期间不占用在飞名额（否则 GATE_MAX_INFLIGHT 很小会把整池冻住）。"""
        nonlocal gate_acquired
        if gate_acquired:
            gate.release()
            gate_acquired = False

    def _jump_to_channel(target: str | None = None) -> bool:
        """下沉到渠道梯下一站（target 指定目标渠道）；无可达下一站返回 False。"""
        nonlocal channel_idx, channel, captcha_retries, retries_429, retries_5xx
        if target is None:
            target_idx = channel_idx + 1
        else:
            if target not in ladder:
                return False
            target_idx = ladder.index(target)
            if target_idx <= channel_idx:
                return False  # 已在该渠道或其后，无可再降
        if target_idx >= len(ladder):
            return False
        channel_idx = target_idx
        channel = ladder[channel_idx]
        captcha_retries = 0
        retries_429 = 0
        retries_5xx = 0
        return True

    def _jump_to_fallback() -> bool:
        """风控/鉴权后跳过所有 plan 系渠道，直达 api-key 渠道（如持有）。

        Key 处于 1113 无余额冷却时直接跳过：1113 是永久态，尝试必然 429 1113
        （有界重探 = 冷却到期后第一次触发才会真正尝试，~1h 一探）。否则每次
        进程级停摆（如边缘 405）都会让全部账号刷一遍「429 1113 无余额」失败
        记录，把真实根因（405 边缘封禁）淹死在账号失败日志里。
        """
        fallback = "zai_fallback" if account.provider == "zai" else "bigmodel"
        if _key_no_balance_cooling(account.id):
            logs.warn(
                req_id,
                f"账号 {account.name} Key 无余额冷却中，跳过 Key 回退（保留根因记录）",
            )
            return False
        return _jump_to_channel(target=fallback)

    try:
        while True:
            attempt_t0 = time.time()
            reqlog.mark_account(req_id, account.name, account.mode)
            verify_param = verify_region = None
            # 仅 zcode-plan（`zai`）渠道用验证码；apikey 免码
            if channel == "zai" and needs_captcha:
                # 闸门会拒（边缘封禁/忙碌/分钟预算）时不要先花一枚真浏览器解出的
                # 验证码再被拒掉：池上限只有 2 枚/出口，解一枚 10–40s，空池会把
                # 每个请求都拖进求解。
                refuse = gate.refusal_reason(_messages_egress(account))
                if refuse:
                    if _jump_to_fallback():
                        logs.warn(req_id, f"账号 {account.name} 闸门 {refuse}，直接切 API Key 回退")
                        needs_captcha = False
                        continue
                    # pool_hold/分钟预算是全局 hold（换 plan 账号同样被拒）；edge/
                    # busy 已按账号 tag 分键（2.7.36）——只 hold 该账号出口，循环
                    # 内换下一个账号即可，不在此终止整个调度
                    return _NEXT_ACCOUNT
                _park_slot(slot_box)
                try:
                    # 全局求解预算闸（2026-11-22 review P2）：换号不重置，吃满
                    # 即止——单请求对求解链的消耗有进程级上界。
                    if captcha_solves_total >= MAX_CAPTCHA_SOLVES_PER_REQUEST:
                        logs.warn(req_id,
                                  f"单请求求解预算耗尽（{captcha_solves_total} 次），"
                                  f"不再白烧——返回验证码错误")
                        reqlog.finish_error(req_id, "人机校验求解预算耗尽", status=500)
                        return JSONResponse(
                            {"error": {"message": "无法完成人机校验（求解预算耗尽）",
                                       "type": "captcha_error"}},
                            status_code=500,
                        )
                    captcha_solves_total += 1
                    # 验证码必须与本次 Plan 请求同出口：token 由某出口签发后，
                    # 换出口使用会被上游判 unusual activity（3012）。per-account
                    # 模式下 = 账号绑定代理（token 出口 = 请求出口）。
                    verify_param, verify_region = await captcha_manager.get_verify_param(
                        egress_tag=_messages_egress(account),
                        proxy=egress.account_proxy(account),
                    )
                except Exception as err:  # noqa: BLE001
                    logs.req_err(req_id, f"人机校验失败: {err}")
                    reqlog.finish_error(req_id, f"人机校验失败: {err}", status=500)
                    return JSONResponse(
                        {"error": {"message": f"无法完成人机校验: {err}", "type": "captcha_error"}},
                        status_code=500,
                    )
                if not _reacquire_slot(account, slot_box):
                    logs.warn(req_id, f"账号 {account.name} 验证码等待后并发已满，切换下一个")
                    return _NEXT_ACCOUNT

            try:
                url, headers, payload = build_request(
                    account, body, verify_param, incoming_headers, verify_region,
                    upstream_key=channel,
                )
            except RuntimeError as err:
                # 本渠道凭证缺失/无效：先下沉下一渠道，梯底才判死账号
                account.record_result(False, f"渠道 {channel} 凭证无效: {err}")
                logs.warn(req_id, f"账号 {account.name} 渠道 {channel} 凭证无效: {err}，下沉下一渠道")
                if _jump_to_channel():
                    continue
                _mark(account, Status.INVALID, str(err))
                return _NEXT_ACCOUNT

            # 进程级闸门：只对 zcode-plan 渠道生效。被拒时优先下沉 API Key 渠道
            # （api.z.ai 与 IP 封禁的风险面不同）；无可下沉时换号，交给 dispatch
            # 兜底 503（带 gate 原因与 Retry-After）——不在这里终止整个调度，否则
            # 混合池里排在后面的有 Key 账号永远轮不到。
            gate_acquired = False
            if channel == "zai":
                # 闸门按账号出口 tag 分键（2.7.36 per-account 出口隔离）：edge/
                # busy 只 hold 该账号的出口，跳号换下一个账号即可
                ok, why = gate.acquire(_messages_egress(account))
                if not ok:
                    if _jump_to_fallback():
                        logs.warn(req_id, f"账号 {account.name} 闸门 {why}，切 API Key 回退")
                        needs_captcha = False
                        continue
                    return _NEXT_ACCOUNT
                gate_acquired = True

            account_proxy = egress.account_proxy(account)
            if account_proxy:
                # per-account 出口隔离：该账号所有上游请求走绑定 listener
                # （显式 proxy + trust_env=False，与 env 代理语义彻底解耦）
                client = httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=30.0, read=settings.UPSTREAM_READ_TIMEOUT,
                                          write=120.0, pool=30.0),
                    proxy=account_proxy, trust_env=False,
                )
            else:
                client = httpx.AsyncClient(
                    # read 空闲上限：原 None——挂死的上游无限占用并发槽/闸门/客户端
                    # 连接（2026-11-14 review）。相邻 chunk 间隙 >600s 判死，真实长思考远小于此
                    timeout=httpx.Timeout(connect=30.0, read=settings.UPSTREAM_READ_TIMEOUT,
                                          write=120.0, pool=30.0),
                    # ZCODE_MESSAGES_FORCE_DIRECT：直连出口须绕过 env/系统代理（与
                    # _messages_egress 的 DIRECT tag 一致，否则 captcha 出口错配 3012）
                    trust_env=not settings.MESSAGES_FORCE_DIRECT,
                )
            cm = client.stream("POST", url, headers=headers, content=payload)
            try:
                resp = await cm.__aenter__()
            except asyncio.CancelledError:
                # 客户端断开（取消是常态）也要释放连接池——GC 回收延迟会积 fd
                await client.aclose()
                _drop_gate()
                raise
            except httpx.HTTPError as err:
                await client.aclose()
                _drop_gate()
                # 异常链展开（httpx ConnectError str 不含 cause，仅记顶层 =
                # 「All connection attempts failed」无从归因）
                _cause = err.__cause__ or err.__context__
                _detail = f"连接失败: {err}" + (f" ({type(_cause).__name__}: {_cause})" if _cause else "")
                account.record_result(False, _detail)
                # per-account 出口隔离（2.7.39+）：TP 供给下连接失败先探针验证
                # 绑定节点——住宅链路瞬态抖动是常态，直接 force_rebalance 会
                # 无意义漂移；探针通 = 瞬态（只冷却），探针不通 = 节点死 →
                # rebalance（自带换节点验证）。探针盲区（半死节点能答小探针
                # 却断真实流式，2026-11-16 trial-mvxmwyrg 实证 18 连断被
                # 「探针通=瞬态」吞掉）由聚类兜底：verify_then_rebalance 内
                # 检查 conn_fail_clustered，达阈值无论探针结果强制换绑。
                if settings.EGRESS_SUPPLY == "tetherpool" and \
                        settings.PER_ACCOUNT_EGRESS:
                    egress.note_conn_fail(_messages_egress(account))
                    _spawn_bg(_egress_pool_singleton.verify_then_rebalance(
                        account, reason="node_unreachable"))
                else:
                    egress.note_conn_fail(_messages_egress(account))
                    if egress.conn_fail_clustered(_messages_egress(account)):
                        logs.warn(req_id, f"账号 {account.name} 出口连接失败聚类，人工复核")
                        egress.clear_conn_fails(_messages_egress(account))
                # 废 JWT / 风控禁用走 Key 回退失败时不得洗成 cooling，否则冷却结束会重开 Plan
                if account.status in (Status.INVALID, Status.DISABLED):
                    store.update_account(account)
                else:
                    # 连接失败 = 出口链路瞬态（非账号故障）：短冷却即可，
                    # 300s 全额冷却会让高峰期白白少一个号（2026-11-14 实测）
                    _mark(account, Status.COOLING, f"连接失败: {err}",
                          cooldown=settings.CONNECT_FAIL_COOLDOWN)
                logs.warn(req_id, f"账号 {account.name} 连接失败，切换下一个({_detail[:160]})")
                return _NEXT_ACCOUNT

            status_code = resp.status_code
            text: str | None = None

            # 200 承载业务错误：Plan 通道对额度/风控类拒绝直接回 HTTP 200 +
            # {"code":1005|3012,"msg":...}（2026-10-30 实测，content-type application/json）。
            # 不识别有两个后果：① 当成成功洗掉 risk_strikes / 冷却 / last_error，把仍在
            # 标记期的账号拉回 ACTIVE（「冷却期零上游流量」不变量被绕开）；② 错误体当正文
            # 透传，客户端拿到「200 但没有 message」。JSON 正文一次读净：合法响应改走内存
            # 流（下游消费逻辑不变），业务错误码映射成等价 HTTP 状态走下面统一分支。
            if status_code < 400 and resp.headers.get("content-type", "").startswith("application/json"):
                try:
                    raw = await resp.aread()
                finally:
                    # aread 异常（ReadTimeout/协议错）也不能漏 cm/client 关闭
                    await cm.__aexit__(None, None, None)
                    await client.aclose()
                cm = client = None  # 已关闭，_Upstream.close 容忍 None
                decoded = raw.decode("utf-8", "ignore")
                data = _safe_json(decoded)
                code = _business_error_code(data) if isinstance(data, dict) else None
                if code is not None:
                    text = decoded
                    status_code = _status_for_business_code(code)
                    logs.warn(
                        req_id,
                        f"账号 {account.name} HTTP 200 承载业务错误 code={code}"
                        f"（按 {status_code} 处置）：{' '.join(text.split())[:160]}",
                    )
                elif not isinstance(data, dict) or ("type" not in data and "content" not in data):
                    # 2026-11-28 线上实证：zcode-plan 返回 HTTP 200 + application/json +
                    # {"code":0,"msg":"","logid":"..."}（无 type/content，非 Anthropic message）。
                    # 若当正常响应放行，流式端点会跳过非 data: 行并立即发出 [DONE]，表现为
                    # 「200 空流断流」且误记 account.record_result(True)。按 502 上游异常处置。
                    text = decoded
                    status_code = 502
                    logs.warn(
                        req_id,
                        f"账号 {account.name} HTTP {resp.status_code} 返回非 Anthropic 响应体"
                        f"（按 502 处置）：{' '.join(text.split())[:160]}",
                    )
                else:
                    resp = _buffered_response(resp, raw)

            if status_code >= 400:
                _drop_gate()  # 本趟上游尝试已结束；continue 的下一趟会重新申请
                if text is None:
                    try:
                        text = (await resp.aread()).decode("utf-8", "ignore")
                    finally:
                        # 同上：aread 异常时也要保证响应体/客户端释放
                        await cm.__aexit__(None, None, None)
                        await client.aclose()

                # 验证码挑战：三形态任一命中即清池重试（不改账号状态）。zcode-plan
                # 渠道上即使这一趟没带码也要探测——若上游仍要求验证码，下一趟补码重试。
                challenge = _detect_captcha_challenge(resp, text) if channel == "zai" else None
                if challenge:
                    captcha_manager.invalidate(_messages_egress(account))
                    captcha_retries += 1
                    if captcha_retries >= MAX_CAPTCHA_RETRIES:
                        account.record_result(False, "验证码挑战连续失败")
                        logs.warn(req_id, f"账号 {account.name} 验证码连续失败，切换下一个")
                        return _NEXT_ACCOUNT
                    if not needs_captcha:
                        # 按配置本不该带码，但上游明确要码 → 下一趟补码
                        needs_captcha = True
                        logs.warn(req_id, f"账号 {account.name} 验证码挑战（{challenge}），补码重试")
                    else:
                        logs.warn(req_id, f"账号 {account.name} 验证码挑战（{challenge}），刷新重试")
                    continue  # 同账号重建请求重试

                # 边缘封禁（IP 级 405）：暂停**该账号出口**上的 plan 渠道，不惩罚
                # 账号。与下方账号级 3012 严格区分：换账号解决不了 IP 被封——
                # per-account 出口隔离（2.7.36）下只冻结该账号的 IP，其余账号
                # 各自的出口不受牵连（调度循环逐账号跳号）。
                if _is_edge_block(status_code, text):
                    edge_tag = _messages_egress(account)
                    gate.trip_edge(edge_tag)
                    wait = gate.retry_after(edge_tag)
                    snippet = " ".join(text.split())[:200]
                    account.record_result(False, f"边缘封禁 HTTP {status_code}（IP 级，非账号）")
                    store.update_account(account)
                    logs.err(
                        req_id,
                        f"上游边缘封禁（IP 级），暂停该账号出口 {wait}s"
                        f"（账号 {account.name} 本身不改状态）；上游body={snippet!r}",
                    )
                    # per-account 出口隔离（2.7.39）：TP 供给下自动 rebalance 换绑定
                    if settings.EGRESS_SUPPLY == "tetherpool" and \
                            settings.PER_ACCOUNT_EGRESS:
                        _spawn_bg(_egress_pool_singleton.rebalance(
                            account, reason="edge_405_html", ban=True))
                    if _jump_to_fallback():
                        logs.warn(req_id, f"账号 {account.name} 边缘封禁，切 API Key 回退")
                        needs_captcha = False
                        continue
                    # hold 已触发：其余 plan 账号会被 acquire 本地拒绝，交给 dispatch 兜底
                    return _NEXT_ACCOUNT

                # 风控（3012「unusual activity」/ 405）：指数退避冷却自动恢复，累计
                # RISK_BAN_STRIKES 次升级禁用（人工恢复）。不立即重试（避免对风控
                # 账号持续施压）；冷却期零上游流量（is_cooling 全通道门禁）。
                if _is_risk_control(status_code, text):
                    # 405 一律按风控计（RISK_CONTROL_HTTP_STATUSES），所以必须把上游
                    # body 留一段在日志里——否则分不清是 3012 标记、验证码挑战还是
                    # WAF/签名拒绝，strikes 花完了仍不知道上游在拒什么。
                    snippet = " ".join(text.split())[:200]
                    account.record_result(False, f"风控 HTTP {status_code}（3012/unusual activity）")
                    account.risk_penalty(
                        settings.RISK_COOLDOWN_BASE, settings.RISK_COOLDOWN_MAX,
                        settings.RISK_BAN_STRIKES, settings.RISK_STRIKE_DECAY_SECONDS,
                    )
                    if _is_account_suspended(text):
                        # 上游原话即处罚结论：直接禁用，不走 4 次退避。也不换发设备
                        # 指纹——停用落在账号本身，换设备既不能恢复也不该尝试规避。
                        account.status = Status.DISABLED
                        account.cooling_until = None
                        account.last_error = (
                            f"上游已停用账号 HTTP {status_code}（3012：判定滥用 Start Plan，"
                            f"如代理给非 ZCode 客户端）；冷却/换号无法恢复，需上游申诉解封"
                        )
                        penalty_note = "上游停用账号，已禁用"
                    elif account.status == Status.DISABLED:
                        account.last_error = (
                            f"风控封禁 (3012/unusual activity) HTTP {status_code}，"
                            f"确认恢复后请在后台手动启用（第 {account.risk_strikes} 次）"
                        )
                        penalty_note = f"已升级禁用（第 {account.risk_strikes} 次）"
                        if settings.RISK_AUTO_ROTATE:
                            # 「风控后换设备重生」自动化：升级禁用即换发全新设备
                            # （新 SKU + 新 device_mid），后台补跑安装序；账号重新
                            # 启用时已是全新身份（billing/claim 头同源跟随档案）
                            from ..fingerprint import profile_for, rotate, used_shapes
                            from ..install import schedule_install

                            old_mid = profile_for(account).device_mid[:8]
                            # 风控自动换发同样避开他号形状（与 admin rotate 同防线，
                            # 2.7.86 review F3）
                            rotate(account, avoid=used_shapes(exclude_id=account.id))
                            account.installed_at = None
                            schedule_install(account)
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 风控禁用，已自动换发设备指纹"
                                f"（旧 mid {old_mid}）",
                            )
                    else:
                        cool_until = time.strftime(
                            "%H:%M", time.localtime(account.cooling_until)
                        ) if account.cooling_until else "?"
                        account.last_error = (
                            f"命中风控 (3012/unusual activity) HTTP {status_code}，"
                            f"指数退避冷却至 {cool_until}（第 {account.risk_strikes} 次）"
                        )
                        penalty_note = f"冷却至 {cool_until}（第 {account.risk_strikes} 次）"
                    store.update_account(account)
                    if _jump_to_fallback():
                        logs.warn(
                            req_id,
                            f"账号 {account.name} 命中风控 HTTP {status_code}（出口={captcha_egress}），"
                            f"{penalty_note}，切 API Key 回退；上游body={snippet!r}",
                        )
                        needs_captcha = False
                        continue
                    logs.warn(
                        req_id,
                        f"账号 {account.name} 命中风控 HTTP {status_code}（出口={captcha_egress}），"
                        f"{penalty_note}，切换下一个；上游body={snippet!r}",
                    )
                    return _NEXT_ACCOUNT

                exhausted = _is_exhausted(status_code, text)
                if exhausted and channel != "zai" and                         business_error.business_code(_safe_json(text)) == constants.NO_BALANCE_BUSINESS_CODE:
                    # 1113 在 Key 通道 = 该 Key 无资源包（账号不标态，Plan 可能仍在）；
                    # 只有 Plan 通道的 1113 才是套餐额度信号（与 429 分支同口径）
                    account.record_result(False, "1113 无余额（Key 无资源包），跳过")
                    store.update_account(account)
                    _key_no_balance[account.id] = time.time() + settings.KEY_NO_BALANCE_COOLDOWN
                    logs.warn(
                        req_id,
                        f"账号 {account.name} 1113 无余额（Key），"
                        f"冷却 {settings.KEY_NO_BALANCE_COOLDOWN}s 并换号",
                    )
                    return _NEXT_ACCOUNT
                if exhausted:
                    account.record_result(False, f"额度用完 HTTP {status_code}")
                    if account.status in (Status.INVALID, Status.DISABLED):
                        store.update_account(account)
                    else:
                        reset_ts = _parse_exhaust_reset(text)
                        if reset_ts:
                            account.cooling_until = reset_ts
                            account.last_error = (
                                f"额度已用完（重置于 "
                                f"{time.strftime('%m-%d %H:%M', time.localtime(reset_ts))}）"
                            )
                            account.status = Status.EXHAUSTED
                            store.update_account(account)
                        else:
                            _mark(account, Status.EXHAUSTED, "额度已用完")
                        _note_exhausted(account, model_name if channel == "zai" else None,
                                        reset_ts)
                    logs.warn(req_id, f"账号 {account.name} 额度用完，切换下一个")
                    return _NEXT_ACCOUNT

                if status_code == 401:
                    account.record_result(False, "鉴权失败 HTTP 401")
                    _mark(account, Status.INVALID, "鉴权失败 HTTP 401")
                    if _jump_to_fallback():
                        logs.warn(req_id, f"账号 {account.name} 鉴权失败 401，切 API Key 回退")
                        needs_captcha = False
                        continue
                    logs.warn(req_id, f"账号 {account.name} 鉴权失败 401，切换下一个")
                    return _NEXT_ACCOUNT

                if status_code == 403:
                    # 403 已排除挑战形态（上方 challenge 分支），此处为真实鉴权拒绝
                    account.record_result(False, "鉴权失败 HTTP 403")
                    _mark(account, Status.INVALID, "鉴权失败 HTTP 403")
                    if _jump_to_fallback():
                        logs.warn(req_id, f"账号 {account.name} 鉴权失败 403，切 API Key 回退")
                        needs_captcha = False
                        continue
                    logs.warn(req_id, f"账号 {account.name} 鉴权失败 403，切换下一个")
                    return _NEXT_ACCOUNT

                if status_code == 429:
                    # 1113「无余额/无资源包」是永久态，判定用业务码精确解析 +
                    # 官方文案（裸子串 "1113" 会撞 20 位 logid，3009 同款教训）。
                    # 通道感知：Plan 通道 = 套餐额度耗尽 → 标 EXHAUSTED（不标的话
                    # 选号每个请求都重选重探，2026-11-11 线上实证 151 次白烧）；
                    # Key 通道 = 该 Key 无资源包（Key 冷却记忆，账号不标态——
                    # Plan 可能仍在）。原地等待毫无意义，只会吊死客户端。
                    body_code = business_error.business_code(_safe_json(text))
                    if body_code == constants.NO_BALANCE_BUSINESS_CODE or \
                            "insufficient balance" in text.lower():
                        account.record_result(False, "429 1113 无余额，跳过等待重试")
                        if channel == "zai":
                            _mark(account, Status.EXHAUSTED, "429 1113 无余额（套餐额度耗尽）")
                            _note_exhausted(account, model_name)
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 429 为 1113 无余额（Plan），标记额度耗尽并换号",
                            )
                        else:
                            _key_no_balance[account.id] = time.time() + settings.KEY_NO_BALANCE_COOLDOWN
                            store.update_account(account)
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 429 为 1113 无余额（Key），"
                                f"冷却 {settings.KEY_NO_BALANCE_COOLDOWN}s 并换号",
                            )
                        return _NEXT_ACCOUNT
                    # 1302/1303「真限流」（Z.ai 频控，magpie 同源实证）：与并发争用
                    # 相反，继续原地重试只会加重——账号休息 RATE_LIMIT_COOLDOWN 秒
                    #（与 3012 同语义：休息期间本请求下沉 Key 渠道完成；无 Key 则换号）
                    if _is_rate_limit_hit(text):
                        cooldown = settings.RATE_LIMIT_COOLDOWN
                        account.record_result(False, f"429 code 1302/1303 真限流，休息 {cooldown}s")
                        if account.status not in (Status.INVALID, Status.DISABLED) and not account.is_cooling():
                            account.status = Status.COOLING
                            account.cooling_until = time.time() + cooldown
                            account.last_error = f"429 真限流（1302/1303），休息 {cooldown}s"
                        store.update_account(account)
                        if _jump_to_fallback():
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 429 真限流（1302/1303），休息 {cooldown}s，"
                                f"切 API Key 回退",
                            )
                            needs_captcha = False
                            retries_429 = 0
                            continue
                        logs.warn(
                            req_id,
                            f"账号 {account.name} 429 真限流（1302/1303），休息 {cooldown}s，切换下一个",
                        )
                        return _NEXT_ACCOUNT
                    # 频控不是账号故障：不冷却，原地等一等再试，耗尽后换号且账号保持可用。
                    # Plan 系渠道耗尽 ≠ apikey 也耗尽：同账号切回退并归还该渠道的重试预算
                    #（与上方 3012/401/403 切回退同一语义）
                    # 并发族（3008/3009/3010）=「这一轮没排到」的瞬态争用，不是频控
                    concurrency_hit = _is_concurrency_hit(text)

                    if retries_429 < settings.RETRY_429_TIMES:
                        # 并发饱和连败提前止损（2.7.54）：同号已连败 N 次并发族
                        # （重试中途无自愈）= 槽位排队队列已满，继续按退避序列耗完
                        # RETRY_429_TIMES 轮（3+6+12+24+30 ≈ 75s）是让客户端干等
                        # ——换号走 store.select 零等待。预算未耗尽也放弃，账号
                        # 保持可用（retries_429 不重置仅在同一 _try_account 作用域，
                        # 下次请求各自从 0 计，无跨请求影响）。
                        if concurrency_hit and 0 < settings.CONCURRENCY_GIVEUP_AFTER <= retries_429:
                            if _jump_to_fallback():
                                account.record_result(False, "并发族连败提前止损，切 API Key 回退")
                                logs.warn(
                                    req_id,
                                    f"账号 {account.name} 并发已满连败 {retries_429} 次"
                                    f"（≥{settings.CONCURRENCY_GIVEUP_AFTER}），提前止损切 API Key 回退",
                                )
                                needs_captcha = False
                                continue
                            gate.note_busy(_messages_egress(account))
                            account.record_result(False, "并发族连败提前止损")
                            store.update_account(account)
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 并发已满连败 {retries_429} 次"
                                f"（≥{settings.CONCURRENCY_GIVEUP_AFTER}），提前止损切换下一个",
                            )
                            return _NEXT_ACCOUNT
                        retries_429 += 1
                        # 3008/3009/3010「并发已满」族 = 并发争用，不是频控：上游不给
                        # Retry-After，槽位通常几秒内释放。等默认 60s 会把客户端白白
                        # 吊死。短退避 + 抖动打散重试。
                        wait = _parse_retry_after(resp.headers.get("retry-after"))
                        if wait is None:
                            if concurrency_hit:
                                # 指数退避（review 2026-11-15 生产数据：恒定 3s
                                # 下 1/5→5/5 重试线性分布，约半数是白等——前两次
                                # 快路径不变，后三次给槽位真正释放的时间）
                                wait = min(
                                    settings.RETRY_429_CONCURRENCY_WAIT
                                    * (2 ** (retries_429 - 1)),
                                    settings.RETRY_429_CONCURRENCY_WAIT_MAX,
                                ) + random.randint(0, 2)
                            else:
                                wait = settings.RETRY_429_WAIT
                        if concurrency_hit:
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 模型并发已满（3008/3009/3010），{wait}s 后重试"
                                f"（{retries_429}/{settings.RETRY_429_TIMES}）",
                            )
                        else:
                            logs.warn(
                                req_id,
                                f"账号 {account.name} 被限流 429，{wait}s 后重试"
                                f"（{retries_429}/{settings.RETRY_429_TIMES}）",
                            )
                        _park_slot(slot_box)
                        _drop_gate()
                        await _sleep(wait)
                        if not _reacquire_slot(account, slot_box):
                            logs.warn(req_id, f"账号 {account.name} 429 等待后并发已满，切换下一个")
                            return _NEXT_ACCOUNT
                        continue
                    if _jump_to_fallback():
                        account.record_result(False, "Plan 通道 429 耗尽，切 API Key 回退")
                        logs.warn(
                            req_id,
                            f"账号 {account.name} Plan 通道 429 耗尽，切 API Key 回退",
                        )
                        needs_captcha = False
                        continue
                    if _is_concurrency_hit(text):
                        # 请求最终因「并发已满」放弃 Plan 渠道 = 真饱和信号（magpie
                        # busyCap 口径）；重试中途自愈的不计——突发抖动不该触发停摆。
                        # 按账号出口 tag 分键（2.7.36）：饱和只降速该账号的 IP
                        gate.note_busy(_messages_egress(account))
                    account.record_result(False, f"429 重试 {settings.RETRY_429_TIMES} 次耗尽")
                    store.update_account(account)
                    logs.warn(
                        req_id,
                        f"账号 {account.name} 429 重试 {settings.RETRY_429_TIMES} 次耗尽，"
                        f"切换下一个（账号保持可用）",
                    )
                    return _NEXT_ACCOUNT

                if status_code >= 500:
                    # 一般性上游错误：重试，耗尽才冷却账号并换号
                    if retries_5xx < settings.RETRY_5XX_TIMES:
                        retries_5xx += 1
                        logs.warn(
                            req_id,
                            f"账号 {account.name} 上游 HTTP {status_code}，"
                            f"{settings.RETRY_5XX_WAIT}s 后重试（{retries_5xx}/{settings.RETRY_5XX_TIMES}）",
                        )
                        _park_slot(slot_box)
                        _drop_gate()
                        await _sleep(settings.RETRY_5XX_WAIT)
                        if not _reacquire_slot(account, slot_box):
                            logs.warn(req_id, f"账号 {account.name} 5xx 等待后并发已满，切换下一个")
                            return _NEXT_ACCOUNT
                        continue
                    account.record_result(False, f"HTTP {status_code} 重试 {settings.RETRY_5XX_TIMES} 次耗尽，冷却")
                    if account.status in (Status.INVALID, Status.DISABLED) or account.is_cooling():
                        # Key 回退 5xx 不得覆盖废 JWT / 风控禁用，否则冷却结束会重开 Plan；
                        # 风控冷却同理（冷却期不覆盖，避免缩短风控退避）
                        store.update_account(account)
                        logs.warn(req_id, f"账号 {account.name} 上游 {status_code} 重试耗尽，Plan 已停用，切换下一个")
                    else:
                        cool = settings.COOLING_SECONDS
                        account.status = Status.COOLING
                        account.cooling_until = time.time() + cool
                        account.last_error = f"上游 HTTP {status_code} 重试 {settings.RETRY_5XX_TIMES} 次耗尽，冷却"
                        store.update_account(account)
                        logs.warn(req_id, f"账号 {account.name} 上游 {status_code} 重试耗尽，冷却 {cool}s，切换下一个")
                    return _NEXT_ACCOUNT

                # 其它 4xx：直接回传客户端；响应体全量落日志供排查
                # （错误 JSON 通常很小；防御性上限 4KB，超长按 HTML 类 WAF 页处理只留头部）
                account.fail_count += 1
                account.record_result(False, f"HTTP {status_code}: {text[:120]}".replace("\n", " "))
                store.update_account(account)
                logs.req_err(req_id, f"上游错误 HTTP {status_code}（账号 {account.name}）")
                body_log = text if len(text) <= 4000 else text[:4000] + f"...(共 {len(text)} 字节，疑似 WAF 页)"
                logs.warn(req_id, f"上游 {status_code} 完整响应体: {body_log}")
                reqlog.finish_error(req_id, f"HTTP {status_code}: {text[:120]}".replace("\n", " "),
                                    status=status_code, t_first=time.time() - attempt_t0)
                return JSONResponse(
                    _safe_json(text) or {"error": {"message": text[:500], "type": "upstream_error"}},
                    status_code=status_code,
                )

            # 成功：记录用量并把打开的上游流交给调用方
            account.use_count += 1
            account.last_used_at = time.time()
            account.record_result(True, f"HTTP 200 · {model_name} · {time.time() - attempt_t0:.1f}s")
            # API Key 回退成功不得把废 JWT / 风控禁用洗成 active，也不得清风控计数；
            # 风控冷却未到期同样不洗（上游风控标记为小时级粘性，回退通道成功不代表
            # Plan 通道已解除，洗掉会立刻重打 Plan 并累加计数）。冷却已过期后的
            # Plan 通道成功即证明恢复，全量清理（清风控计数）。
            if account.status not in (Status.INVALID, Status.DISABLED) and not account.is_cooling():
                account.risk_strikes = 0
                account.last_risk_at = None
                account.last_error = None
                account.cooling_until = None
                if account.status in (Status.COOLING, Status.EXHAUSTED):
                    account.status = Status.ACTIVE
            store.update_account(account)
            _spawn_bg(_safe_refresh(account))

            # 所有权先摘再随流转移：finally 只在「未转移」时归还，否则成功关闭时
            # 会二次 release，错减其它请求的闸门槽位
            gate_release = gate.release if gate_acquired else None
            gate_acquired = False
            return _Upstream(resp, cm, client, t_first=time.time() - attempt_t0,
                             account_name=account.name, mode=account.mode,
                             gate_release=gate_release, account=account)
    finally:
        # 所有权未转移（gate_acquired 仍 True）= 本趟尝试异常/提前退出，
        # 归还闸门槽位；成功路径已在 return 前摘除，不会二次归还
        _drop_gate()


def _safe_json(text: str):
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


async def _safe_refresh(account: Account) -> None:
    try:
        live = store.find(account.provider, account.id)
        if live is None:
            return
        if live.provider == "zai" and live.allows_billing():
            # 去抖：每条消息都刷 billing 是流量放大器（会加剧风控），与 monitor 共享
            # last_checked_at，最小间隔内的刷新直接跳过
            last = live.last_checked_at
            if last and time.time() - last < settings.BILLING_REFRESH_MIN_INTERVAL:
                return
            await fetch_quota(live)
    except Exception as exc:  # noqa: BLE001 - 后台刷新不放大请求失败，但必须留痕
        logs.warn(f"quota/{account.name}", f"后台额度刷新异常: {exc!r}")
