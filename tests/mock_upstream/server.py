"""Mock 上游 —— zcode-hub 的核心测试资产（docs/testing/04 §2 故障注入矩阵）。

一个 FastAPI 应用，模拟 zcode.z.ai / api.z.ai 的全部被依赖端点：
  POST /api/v1/zcode-plan/anthropic/v1/messages   Plan 通道（JWT）
  POST /api/anthropic/v1/messages                 API Key 通道
  GET  /api/v1/zcode-plan/billing/current|balance|usage|preview
  POST /api/v1/zcode-plan/billing/claim           套餐领取（需验证码头）
  GET  /api/v1/client/configs                     验证码配置（公开）
  POST /api/v1/oauth/cli/init, GET poll/{id}      OAuth CLI 流程

控制协议（请求头，docs 04 §2）：
  x-mock-scenario: <name>        本请求的故障场景（默认 ok）
  x-mock-sequence: s1,s2,...     按该凭证的请求次数依序消费，耗尽后保持最后一个
  x-mock-bind: <凭证前缀>        与凭证绑定；网关不会带这个头，测试侧先注入到
                                 账号的上游头里即可实现「按账号注入」
  x-mock-sse-chunks / x-mock-sse-truncate-at: SSE 形态控制

观测协议（响应头）：
  x-mock-call-index: <n>         该凭证第 n 次被调用
记录：app.state.calls —— [(method, path, headers, body_bytes)]，测试直接断言。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import FastAPI, Request, Response

SSE_EVENT = (
    'event: content_block_delta\ndata: {{"type":"content_block_delta",'
    '"index":0,"delta":{{"type":"text_delta","text":"{text}"}}}}\n\n'
)
SSE_DONE = (
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}'
    ',"usage":{"output_tokens":5}}\n\n'
    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


_MESSAGES_PATHS = {
    "/api/v1/zcode-plan/anthropic/v1/messages",
    "/api/anthropic/v1/messages",
}


_DISCONNECT = object()  # 非 None 哨兵：见 _wrap_asgi docstring


def _wrap_asgi(app):
    """真断连实现（connect_fail_first）。

    断连语义只能发生在 FastAPI 之外：ServerErrorMiddleware 会把端点异常兜底成
    500 响应，内层无法表达"连接中断"。因此这里在最外层直接读 scope 头做判定
    （bind/sequence 解析与端点 _messages 重复，有意为之），命中"首次失败"时不调
    用 app，返回非 None 哨兵 —— uvicorn 的 run_asgi 对「未开始响应 + 返回值非
    None」的处理是 transport.close()（protocols/http/httptools_impl.py），连接上
    不写任何响应字节。客户端（真 TCP）拿到的是连接级错误（httpx 的
    RemoteProtocolError/ConnectError 族），与上游真实断连同形，网关的
    httpx.HTTPError 分支才能被正确触发。

    注意：命中时端点不执行，app.state.calls 不记录这次调用（计数仍 +1）。
    """

    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and scope.get("path") in _MESSAGES_PATHS:
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            bind = headers.get("x-mock-bind") or (headers.get("authorization", "")
                                                  .removeprefix("Bearer ") or
                                                  headers.get("x-api-key", ""))[:16] or "anonymous"
            scenario = headers.get("x-mock-scenario")
            state = app.state
            n = state.counters.get(bind, 0)
            if not scenario:
                seq = state.sequences.get(bind)
                if seq:
                    scenario = seq[min(n, len(seq) - 1)]
            if scenario == "connect_fail_first" and n == 0:
                state.counters[bind] = 1
                return _DISCONNECT
        await app(scope, receive, send)

    class _Wrapped:
        # 测试侧直接拿 `app.state` 断言（conftest fixture 返回的是包装对象），
        # 因此包装对象把属性访问转发给内层 FastAPI 实例。
        def __init__(self, inner, asgi):
            self._inner = inner
            self._asgi = asgi

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def __call__(self, scope, receive, send):
            # 必须 return：wrapped 的 _DISCONNECT 哨兵（非 None）正是 uvicorn
            # transport.close() 的触发条件，吞掉返回值会退化成 500 兜底。
            return await self._asgi(scope, receive, send)

    return _Wrapped(app, wrapped)


# scenario → (status, body-builder)。独立函数便于维护矩阵。
def _error_body(message: str, **extra: Any) -> dict:
    return {"error": {"message": message, "type": extra.pop("type", "upstream_error")}}


def build_app() -> FastAPI:
    app = FastAPI(title="mock-upstream")
    app.state.calls: list[tuple[str, str, dict, bytes]] = []
    app.state.counters: dict[str, int] = {}      # 凭证前缀 → 调用次数
    app.state.sequences: dict[str, list[str]] = {}  # bind → scenario 队列（测试侧写入）

    def _record(method: str, path: str, headers: dict, body: bytes) -> None:
        app.state.calls.append((method, path, headers, body))

    def _bind_key(headers: dict) -> str:
        auth = headers.get("authorization") or ""
        api_key = headers.get("x-api-key") or ""
        cred = auth.removeprefix("Bearer ") or api_key
        return cred[:16] or "anonymous"

    def _scenario_for(headers: dict, bind: str) -> str:
        explicit = headers.get("x-mock-scenario")
        if explicit:
            return explicit
        seq = app.state.sequences.get(bind)
        if seq:
            idx = min(app.state.counters.get(bind, 0), len(seq) - 1)
            return seq[idx]
        return "ok"

    async def _messages(request: Request, plan_channel: bool) -> Response:
        body = await request.body()
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("POST", request.url.path, headers, body)
        bind = headers.get("x-mock-bind") or _bind_key(headers)
        n = app.state.counters.get(bind, 0)
        scenario = _scenario_for(headers, bind)
        app.state.counters[bind] = n + 1
        # 测试协议：app.state.slow_all = True 时默认场景替换为 slow（并发重叠用）
        if scenario == "ok" and getattr(app.state, "slow_all", False):
            scenario = "slow"

        try:
            payload = json.loads(body) if body else {}
        except json.JSONDecodeError:
            payload = {}
        stream = bool(payload.get("stream"))

        # connect_fail_first 不在这里处理：判定在 _wrap_asgi 最外层
        #（FastAPI 的 ServerErrorMiddleware 会把异常兜底成 500，无法表达断连语义）

        # 并发仪表：按凭证分账统计同时刻在飞 messages 请求数（并发限制测试用）
        conc_in: dict[str, int] = getattr(app.state, "conc_in", None) or {}
        app.state.conc_in = conc_in
        conc_max: dict[str, int] = getattr(app.state, "conc_max", None) or {}
        app.state.conc_max = conc_max
        bind_gauge = headers.get("x-mock-bind") or _bind_key(headers)
        conc_in[bind_gauge] = conc_in.get(bind_gauge, 0) + 1
        conc_max[bind_gauge] = max(conc_max.get(bind_gauge, 0), conc_in[bind_gauge])
        try:
            if scenario == "slow_first_byte":
                await asyncio.sleep(30)
            if scenario == "slow":
                await asyncio.sleep(0.3)

            status, resp_body, extra_headers = _messages_result(scenario, payload)
        finally:
            left = conc_in[bind_gauge] - 1
            if left <= 0:
                conc_in.pop(bind_gauge, None)
            else:
                conc_in[bind_gauge] = left
        if status != 200:
            return Response(
                json.dumps(resp_body), status_code=status,
                media_type="application/json",
                headers={"x-mock-call-index": str(n), **extra_headers},
            )

        if scenario == "empty_code_zero_200":
            return Response(json.dumps(resp_body), status_code=200, media_type="application/json",
                            headers={"x-mock-call-index": str(n)})

        if stream:
            chunks = int(headers.get("x-mock-sse-chunks", 3))
            truncate_at = headers.get("x-mock-sse-truncate-at")
            content = _sse_stream(chunks)
            if scenario == "sse_truncate" and truncate_at is not None:
                cut = int(truncate_at)
                content = content[:cut]
            elif scenario == "sse_truncate":
                content = content[: len(content) // 2]
            return Response(
                content, status_code=200, media_type="text/event-stream",
                headers={"x-mock-call-index": str(n), "cache-control": "no-cache"},
            )

        media = "text/html" if scenario == "garbage_body" else "application/json"
        raw = resp_body if isinstance(resp_body, str) else json.dumps(resp_body)
        return Response(raw, status_code=200, media_type=media,
                        headers={"x-mock-call-index": str(n)})

    def _messages_result(scenario: str, payload: dict) -> tuple[int, Any, dict]:
        """返回 (status, body, extra_headers)。"""
        model = payload.get("model", "GLM-5.2")
        mid = payload.get("id") or "msg_mock_001"
        ok_body = {
            "id": mid,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "Hello from mock upstream"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        if scenario == "quota_exhausted":
            return 402, _error_body("insufficient balance"), {}
        if scenario == "quota_exhausted_400":
            return 400, {"code": 1002, "message": "额度已用完"}, {}
        if scenario == "rate_limited":
            return 429, _error_body("rate limited"), {"retry-after": "30"}
        if scenario == "concurrency_3008":
            # magpie 插件实证（ZCode 3.17.2）：并发上限族 429——3008 账号并发，
            # 与 3009 模型并发/3010 轮次并发同族同处置（瞬态争用，可原样重试）。
            # 带 20 位 logid：确认精确码解析不撞裸子串。
            return 429, {"code": 3008, "msg": "concurrency limit exceeded",
                         "logid": "2026110300030081234"}, {}
        if scenario == "concurrency_3010":
            return 429, {"code": 3010, "msg": "round concurrency limit exceeded"}, {}
        if scenario == "rate_limit_1302":
            # Z.ai 真限流：账号级，原地重试只会加重，应休息并下沉/换号。
            # logid 故意含 "1113" 子串：钉死裸子串判定不得撞车（3009 同款教训）
            return 429, {"code": 1302, "msg": "too many requests",
                         "logid": "2026111100011139999"}, {}
        if scenario == "no_balance_1113_402":
            # 同语义 402 承载（业务码映射 → exhausted 分支）：通道感知守卫的覆盖形态
            return 402, {"code": 1113, "msg": "insufficient balance",
                         "logid": "2026111100011139999"}, {}
        if scenario == "no_balance_1113":
            # 1113 无余额（永久态）。logid 同样含 "1113"：分类必须走业务码
            # 精确解析而非裸子串
            return 429, {"code": 1113, "msg": "insufficient balance",
                         "logid": "2026111100011139999"}, {}
        if scenario == "rate_limit_1302_200":
            # 同形 200 承载：业务码映射走 _status_for_business_code → 429 分支
            return 200, {"code": 1302, "msg": "too many requests"}, {}
        if scenario == "edge_block_405":
            # 2026-11 magpie 实证形态：同 IP 挂 3 个账号被边缘 405 封地址，
            # 页面不带 code 3012，文案指向 network address blocked（IP 级）
            return 405, {"msg": "Your network's address was blocked by the edge."}, {}
        if scenario == "rate_limited_quota_body":
            # 线上 2026-09-13 实测形态：api.z.ai 频控 429 但 body 带额度文案，
            # 不得被 _is_exhausted 关键词分支误判成「额度用完」。
            return 429, _error_body("quota exceeded for this key"), {"retry-after": "30"}
        if scenario == "auth_invalid":
            return 401, _error_body("invalid api key", type="authentication_error"), {}
        if scenario == "captcha_challenge":
            return 403, _error_body("captcha verify failed"), {"x-aliyun-captcha-verify-param": "need"}
        if scenario == "captcha_3007":
            return 400, {"code": 3007, "message": "captcha required"}, {}
        if scenario == "risk_control_3012":
            # 2026-09-05 实测形态：HTTP 405 承载 {"code":3012,"msg":"...unusual activity..."}
            return 405, {"code": 3012, "msg": "request has been blocked due to unusual activity."}, {}
        if scenario == "account_suspended_3012":
            # 2026-11-28 生产实测形态：同为 405 + 3012，但文案是账号停用结论
            return 405, {"code": 3012, "msg": "Your account has been suspended for misusing the Start Plan, such as proxying it to non-ZCode clients. Please contact support if you believe this is a mistake."}, {}
        if scenario == "quota_exhausted_200":
            # 2026-10-30 实测形态：Plan 通道对额度拒绝回 **HTTP 200** +
            # {"code":1005,"msg":"exceed quota limit"}（无 type/content，非 message 形状）
            return 200, {"code": 1005, "msg": "exceed quota limit"}, {}
        if scenario == "empty_code_zero_200":
            # 2026-11-28 实测形态：Plan 通道回 HTTP 200 + {"code":0,"msg":"","logid":...}
            return 200, {"code": 0, "msg": "", "logid": "20261127163425af1ce30230afbf06c676"}, {}
        if scenario == "quota_exhausted_1310":
            # 周/月使用上限：HTTP 200 + {"code":1310,"msg":"...将于 <未来> 23:59 重置"}
            # 日期动态生成：gateway 只认未来时间戳（_parse_exhaust_reset），
            # 写死日期随时间流逝必然失真（2026-11-17 实证：写死 11-15 已成过去）。
            import datetime as _dt

            _reset = (_dt.datetime.now() + _dt.timedelta(days=7)).strftime("%Y-%m-%d")
            return 200, {
                "code": 1310,
                "msg": f"您已达到每周使用上限，将于 {_reset} 23:59 重置",
            }, {}
        if scenario == "risk_control_3012_200":
            # 同形：风控拒绝也用 200 承载，最危险——当成功处理会洗掉 strikes
            return 200, {"code": 3012, "msg": "request has been blocked due to unusual activity."}, {}
        if scenario == "business_error_200_unknown":
            return 200, {"code": 3006, "msg": "model not allowed"}, {}
        if scenario == "server_error":
            return 500, {"error": "internal"}, {}
        if scenario == "not_found":
            return 404, _error_body("no such route", type="invalid_request_error"), {}
        if scenario == "garbage_body":
            return 200, "<html>not json</html>", {}
        if scenario == "tool_search_ok":
            # ToolSearch 别名回显：请求侧被改名后，上游响应里模型调用名也是
            # 别名——网关透传必须还原回客户端原名（Magpie searchNamed 同款）
            body = dict(ok_body)
            body["stop_reason"] = "tool_use"
            body["content"] = [
                {"type": "tool_use", "id": "tu_1", "name": "ToolSearchTool",
                 "input": {"query": "bash"}},
            ]
            return 200, body, {}
        return 200, ok_body, {}

    def _sse_stream(chunks: int) -> str:
        parts = [
            'event: message_start\ndata: {"type":"message_start","message":{"role":"assistant"}}\n\n'
        ]
        for i in range(chunks):
            parts.append(SSE_EVENT.format(text=f"chunk-{i}"))
        parts.append(SSE_DONE)
        return "".join(parts)

    async def _billing_current(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("GET", request.url.path, headers, b"")
        if headers.get("x-mock-scenario") == "waf_block":
            return Response("<html>waf</html>", status_code=403, media_type="text/html")
        if headers.get("authorization", "").endswith("bad-jwt"):
            return Response(json.dumps(_error_body("invalid token")), status_code=401)
        # billing_quota_200：Plan 通道真实形态——HTTP 200 + {"code":1005}
        scenario = _scenario_for(headers, _bind_key(headers))
        if scenario in ("billing_quota_200", "billing_all_quota_200"):
            return Response(json.dumps({"code": 1005, "msg": "exceed quota limit"}),
                            status_code=200, media_type="application/json")
        if scenario == "billing_empty":
            # 新号形态：200 成功但既没套餐也没窗口（体验额度不在 billing 里表达）
            return Response(json.dumps({"code": 0, "data": {"plans": []}}),
                            status_code=200, media_type="application/json")
        return Response(json.dumps({
            "data": {"plans": [{
                "plan_id": "start", "show_name": "Start Plan",
                "status": "active", "expires_at": "2099-01-01T00:00:00Z",
            }]},
        }), media_type="application/json")

    async def _billing_balance(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("GET", request.url.path, headers, b"")
        if headers.get("x-mock-scenario") == "waf_block":
            return Response("<html>waf</html>", status_code=403, media_type="text/html")
        if headers.get("authorization", "").endswith("bad-jwt"):
            return Response(json.dumps(_error_body("invalid token")), status_code=401)
        # balance_expired：本地仍有余额、但窗口早已过期（2026-10-31 线上真实形态，
        # 上游对这类请求一律 200+{"code":1005}）
        scenario = _scenario_for(headers, _bind_key(headers))
        if scenario == "billing_all_quota_200":
            return Response(json.dumps({"code": 1005, "msg": "exceed quota limit"}),
                            status_code=200, media_type="application/json")
        if scenario == "billing_empty":
            return Response(json.dumps({"code": 0, "data": {"balances": []}}),
                            status_code=200, media_type="application/json")
        if scenario == "balance_expired":
            expires_at = "2026-01-01T00:00:00Z"
        else:
            expires_at = "2099-01-01T00:00:00Z"
        return Response(json.dumps({
            "data": {"balances": [
                {"model": "GLM-5.3", "show_name": "GLM-5.3",
                 "total_units": 3000000, "used_units": 1000000, "remaining_units": 2000000,
                 "expires_at": expires_at},
                {"model": "GLM-5-Turbo", "show_name": "GLM-5-Turbo",
                 "total_units": 2000000, "used_units": 2000000, "remaining_units": 0,
                 "expires_at": expires_at},
            ]},
        }), media_type="application/json")

    async def _usage(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("GET", request.url.path, headers, b"")
        scenario = _scenario_for(headers, _bind_key(headers))
        if scenario == "billing_all_quota_200":
            return Response(json.dumps({"code": 1005, "msg": "exceed quota limit"}),
                            status_code=200, media_type="application/json")
        if scenario == "billing_empty":
            return Response(json.dumps({"code": 0, "data": {}}),
                            status_code=200, media_type="application/json")
        return Response(json.dumps({"data": {"requests": 42}}), media_type="application/json")

    async def _client_configs(request: Request) -> Response:
        _record("GET", request.url.path, {k.lower(): v for k, v in request.headers.items()}, b"")
        return Response(json.dumps({
            "data": {"configs": {"captcha": {
                "enabled": True, "prefix": "mockpre", "region": "sgp", "sceneId": "mock-scene",
            }}},
        }), media_type="application/json")

    async def _event_report(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        body = await request.body()
        _record("POST", request.url.path, headers, body)
        if getattr(app.state, "event_report_fail", None):
            return Response(json.dumps({"code": -1, "msg": app.state.event_report_fail}),
                            status_code=500, media_type="application/json")
        return Response(json.dumps({"code": 0}), media_type="application/json")

    # ── 套餐领取（claim）───────────────────────────────────────────────────
    _CLAIM_PLAN = {
        "plan_id": "mock-claim-plan",
        "name": "Mock Daily Plan",
        "description": "mock 每日赠送",
        "priority": 100,
        "entitlements": [
            {"entitlement_id": "e1", "show_name": "GLM-5.3", "meter": "model_usage",
             "unit_type": "token", "grant_units": 3000000, "period": "daily"},
            {"entitlement_id": "e2", "show_name": "噪音项", "meter": "other",
             "unit_type": "token", "grant_units": 1, "period": "daily"},
        ],
    }

    async def _billing_preview(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("GET", request.url.path, headers, b"")
        scenario = getattr(app.state, "claim_scenario", None) or headers.get("x-mock-scenario")
        if scenario == "claim_none":
            plans: list = []
        elif scenario == "claim_claimed":
            return Response(json.dumps({"code": 1003, "msg": "already claimed"}),
                            media_type="application/json")
        elif scenario == "claim_expired":
            return Response(json.dumps({"code": 1002, "msg": "expired"}),
                            media_type="application/json")
        elif scenario == "claim_auth":
            return Response(json.dumps({"error": {"message": "invalid token"}}),
                            status_code=401, media_type="application/json")
        else:
            plans = [dict(_CLAIM_PLAN)]
        return Response(json.dumps({"code": 0, "data": {"plans": plans}}),
                        media_type="application/json")

    async def _marketing_touch(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("GET", request.url.path, headers, b"")
        scenario = getattr(app.state, "marketing_scenario", None) or headers.get("x-mock-marketing-scenario")
        if scenario == "marketing_plan":
            return Response(json.dumps({
                "code": 0, "msg": "",
                "data": {
                    "server_time": 1787800000,
                    "deliveries": [{
                        "campaign_id": "mock-camp-1",
                        "banner": {
                            "buttons": [{
                                "action": {
                                    "type": "claim_zcode_plan",
                                    "args": {"plan_id": "mock-marketing-plan"}
                                }
                            }],
                            "args": {
                                "zcode_plan": {
                                    "plan_id": "mock-marketing-plan",
                                    "name": "Mock Marketing Plan",
                                    "priority": 120,
                                    "entitlements": [{
                                        "entitlement_id": "me1",
                                        "show_name": "GLM-5.3-Flash",
                                        "meter": "model_usage",
                                        "unit_type": "token",
                                        "grant_units": 300000000,
                                        "period": "one_time"
                                    }]
                                }
                            }
                        }
                    }]
                }
            }), media_type="application/json")
        return Response(json.dumps({"code": 0, "msg": "", "data": {"deliveries": []}}),
                        media_type="application/json")

    async def _releases_electron_manifest(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        _record("GET", request.url.path, headers, b"")
        scenario = getattr(app.state, "manifest_scenario", None) or headers.get("x-mock-manifest-scenario")
        if scenario == "fail_500":
            return Response("Internal Server Error", status_code=500)
        ver = getattr(app.state, "mock_manifest_version", "3.17.2")
        yaml_content = f"""version: {ver}
releaseDate: "2026-11-02T06:43:49.471Z"
releaseName: Release v{ver}
releaseNotes: |-
    ## 新功能
    - 官方发布新版
releaseNotesByLocale:
    zh-CN:
        title: ""
        markdown: |-
            ## 新功能
            - 官方测试新功能
    en-US:
        title: ""
        markdown: |-
            ## New Features
            - Official test features
"""
        return Response(yaml_content, media_type="application/x-yaml")

    async def _billing_claim(request: Request) -> Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        body = await request.body()
        _record("POST", request.url.path, headers, body)
        if not headers.get("x-aliyun-captcha-verify-param"):
            return Response(json.dumps({"code": 3007, "msg": "captcha required"}),
                            media_type="application/json")
        try:
            payload = json.loads(body) if body else {}
        except json.JSONDecodeError:
            payload = {}
        if not payload.get("plan_id"):
            return Response(json.dumps({"code": 3001, "msg": "bad plan"}),
                            media_type="application/json")
        scenario = getattr(app.state, "claim_scenario", None) or headers.get("x-mock-scenario")
        if scenario == "claim_auth":
            return Response(json.dumps({"error": {"message": "invalid token"}}),
                            status_code=401, media_type="application/json")
        if scenario == "claim_captcha_fail":
            return Response(json.dumps({"code": 3007, "msg": "captcha invalid"}),
                            media_type="application/json")
        if scenario == "claim_claimed":
            return Response(json.dumps({"code": 1003, "msg": "already claimed"}),
                            media_type="application/json")
        if scenario == "claim_quota_full":
            # 1005 名额用完：data.plan.ends_at（秒）→ next_at 语义
            return Response(json.dumps({
                "code": 1005, "msg": "quota full",
                "data": {"plan": {"plan_id": payload["plan_id"], "ends_at": 1787900000}},
            }), media_type="application/json")
        if scenario == "claim_with_server_time":
            # 3.11.2 领取语义：成功载荷携带 server_time + plan 窗口（秒）
            return Response(json.dumps({
                "code": 0,
                "data": {"plan_id": payload["plan_id"], "server_time": 1787800000,
                         "plan": {"starts_at": 1787918400, "ends_at": 1788138000}},
            }), media_type="application/json")
        return Response(json.dumps({"code": 0, "data": {"plan_id": payload["plan_id"]}}),
                        media_type="application/json")

    @app.post("/api/v1/oauth/cli/init")
    async def oauth_init(request: Request) -> Response:
        body = await request.body()
        _record("POST", request.url.path, {k.lower(): v for k, v in request.headers.items()}, body)
        n = app.state.oauth_init_count = getattr(app.state, "oauth_init_count", 0) + 1
        data = {"flow_id": f"mock-flow-{n}", "authorize_url": "https://mock.example/authorize"}
        # 测试协议：app.state.oauth_server_poll_token 设置时模拟官方新协议
        # （init 响应下发 poll_token，后续 poll 必须采用该值；缺省走旧协议）
        server_token = getattr(app.state, "oauth_server_poll_token", None)
        if server_token:
            data["poll_token"] = server_token
        return Response(json.dumps({"code": 0, "data": data}), media_type="application/json")

    @app.get("/api/v1/oauth/cli/poll/{flow_id}")
    async def oauth_poll(flow_id: str, request: Request) -> Response:
        _record("GET", request.url.path, {k.lower(): v for k, v in request.headers.items()}, b"")
        # 测试协议：app.state.oauth_state = "ready" | "failed" | "pending"
        #（默认 pending；ready 时附带可兑换的 mock 凭证组）
        # app.state.oauth_poll_status：非 200 时模拟官方 poll HTTP 错误（默认 200）
        # app.state.oauth_poll_body_code：poll HTTP 4xx 时响应体承载的业务码（3004 = 会话过期）
        poll_http = int(getattr(app.state, "oauth_poll_status", 200) or 200)
        if poll_http != 200:
            body_code = getattr(app.state, "oauth_poll_body_code", None)
            if body_code is not None:
                return Response(json.dumps({"code": int(body_code), "msg": "poll denied"}),
                                status_code=poll_http, media_type="application/json")
            return Response(
                json.dumps({"error": {"message": "poll denied"}}),
                status_code=poll_http,
                media_type="application/json",
            )
        state = getattr(app.state, "oauth_state", "pending")
        data: dict = {"status": state}
        if state == "failed":
            data["message"] = getattr(app.state, "oauth_fail_message", "user denied")
        if state == "ready":
            data.update({
                "status": "ready",
                "token": "mock-gateway-jwt-header.eyJzdWIiOiJtb2NrIn0.sig",
                "zai": {"access_token": "mock-access-token"},
            })
        return Response(json.dumps({"data": data}), media_type="application/json")

    @app.post("/api/auth/z/login")
    async def z_login(request: Request) -> Response:
        body = await request.body()
        _record("POST", request.url.path, {k.lower(): v for k, v in request.headers.items()}, body)
        delay = float(getattr(app.state, "oauth_exchange_delay", 0) or 0)
        if delay > 0:
            await asyncio.sleep(delay)
        if getattr(app.state, "oauth_login_fail", False):
            return Response(
                json.dumps({"error": {"message": "exchange denied"}}),
                status_code=500,
                media_type="application/json",
            )
        return Response(json.dumps({
            "data": {"access_token": "mock-biz-token"}
        }), media_type="application/json")

    @app.get("/api/biz/customer/getCustomerInfo")
    async def customer_info(request: Request) -> Response:
        _record("GET", request.url.path, {k.lower(): v for k, v in request.headers.items()}, b"")
        return Response(json.dumps({
            "data": {"organizations": [{
                "organizationId": "mock-org-1", "organizationName": "默认机构",
                "projects": [{"projectId": "mock-proj-1", "projectName": "默认项目"}],
            }]},
        }), media_type="application/json")

    @app.get("/api/biz/v1/organization/{org_id}/projects/{proj_id}/api_keys")
    async def list_api_keys(org_id: str, proj_id: str, request: Request) -> Response:
        _record("GET", request.url.path, {k.lower(): v for k, v in request.headers.items()}, b"")
        return Response(json.dumps({"data": []}), media_type="application/json")

    @app.post("/api/biz/v1/organization/{org_id}/projects/{proj_id}/api_keys")
    async def create_api_key(org_id: str, proj_id: str, request: Request) -> Response:
        body = await request.body()
        _record("POST", request.url.path, {k.lower(): v for k, v in request.headers.items()}, body)
        return Response(json.dumps({
            "data": {"apiKey": "mock-api-key-id"}
        }), media_type="application/json")

    @app.get("/api/biz/v1/organization/{org_id}/projects/{proj_id}/api_keys/copy/{api_key}")
    async def copy_api_key(org_id: str, proj_id: str, api_key: str, request: Request) -> Response:
        _record("GET", request.url.path, {k.lower(): v for k, v in request.headers.items()}, b"")
        return Response(json.dumps({
            "data": {"secretKey": "mock-secret-key"}
        }), media_type="application/json")

    async def _messages_plan(request: Request) -> Response:
        return await _messages(request, plan_channel=True)

    async def _messages_api(request: Request) -> Response:
        return await _messages(request, plan_channel=False)

    app.post("/api/v1/zcode-plan/anthropic/v1/messages")(_messages_plan)
    app.post("/api/anthropic/v1/messages")(_messages_api)
    app.get("/api/v1/zcode-plan/billing/current")(_billing_current)
    app.get("/api/v1/zcode-plan/billing/balance")(_billing_balance)
    app.get("/api/v1/zcode-plan/billing/preview")(_billing_preview)
    app.get("/api/v1/marketing/touch")(_marketing_touch)
    app.get("/api/v1/releases/electron/manifest")(_releases_electron_manifest)
    app.post("/api/v1/zcode-plan/billing/claim")(_billing_claim)
    app.get("/api/v1/zcode-plan/usage")(_usage)
    app.get("/api/v1/client/configs")(_client_configs)
    app.post("/api/v1/event/report")(_event_report)

    return app


_fastapi_app = build_app()
app = _wrap_asgi(_fastapi_app)


if __name__ == "__main__":  # pragma: no cover
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=5201, log_level="warning")
