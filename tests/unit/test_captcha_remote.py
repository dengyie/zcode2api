"""远程求解模式（ZCODE_CAPTCHA_SOLVER=remote，2026-12-05）。

背景：hub 迁 google-vps-next（e2-micro 958MiB / 0.25 vCPU）后本机 Chromium 求解
恒超 240s 被 SIGKILL，活动套餐投放看得见也领不了。求解卸载到算力足够的内网
求解机（captcha_node/solver_server.py）：hub 把账号绑定的出口代理 URL 原样
发给求解机，同一出口解、verifyParam 原样回。本文件锁定：

  1. 出口对齐铁律在远程路线不变——代理 URL 逐字透传，直连出口无代理响亮失败；
  2. 返回契约与本地路线一致（fail_code 文案被 _solve_one 的止损链识别）；
  3. 永久性拒绝（REMOTE_FATAL）首次即止，求解机忙（503）在预算内排队不占重试；
  4. 并发上限 env 兼容别名（生产曾按代码常量名误配 ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES）。
"""

from __future__ import annotations

import asyncio
import importlib

import httpx
import pytest

from app import egress, settings
from app.captcha import CaptchaManager, CaptchaSolveError, is_solver_infra_failure

_TP_PROXY = "http://zh-acc-abc__type_clash_proxy__region_us-west:tp-secret@10.144.144.32:9101"
_REMOTE = "http://10.144.144.32:9120/solve"
_TOKEN = "unit-test-token"
_PARAM = "P" * 280  # 形态长度即可：_solve_one 不校验 param 内容（runner 侧已校）


class _Resp:
    def __init__(self, status: int, payload: dict, text: str | None = None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else str(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _install_client(monkeypatch, responses: list, capture: list | None = None,
                    error: Exception | None = None, on_request=None,
                    health: Exception | None = None, health_calls: list | None = None):
    """把 app.captcha 命名空间的 httpx.AsyncClient 换成按序回放的 mock。

    responses 按「每次 POST」顺序弹出；error 非 None 时 POST 抛传输层异常。
    GET /health（求解机快探）缺省回 200，health 非 None 时抛传输层异常；
    health_calls 记录每次快探的 client 构造参数。
    on_request(req_kwargs) 钩子在回放前触发（可改 sleep 做快进）。
    """
    queue = list(responses)

    class _Client:
        def __init__(self, **kw):
            self.kw = kw

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kw):
            if health_calls is not None:
                health_calls.append({"url": url, "timeout": self.kw.get("timeout"),
                                     "trust_env": self.kw.get("trust_env")})
            if health is not None:
                raise health
            return _Resp(200, {"ok": True})

        async def post(self, url, **kw):
            if capture is not None:
                capture.append({"url": url, "json": kw.get("json"),
                                "headers": dict(kw.get("headers") or {}),
                                "timeout": self.kw.get("timeout"),
                                "trust_env": self.kw.get("trust_env")})
            if on_request:
                on_request(kw)
            if error is not None:
                raise error
            status, payload = queue.pop(0) if queue else (200, {"ok": True, "param": _PARAM})
            return _Resp(status, payload)

    monkeypatch.setattr("app.captcha.httpx.AsyncClient", _Client)


@pytest.fixture
def remote_mode(monkeypatch):
    monkeypatch.setattr(settings, "CAPTCHA_SOLVER_MODE", "remote")
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_URL", _REMOTE)
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_TOKEN", _TOKEN)
    monkeypatch.setattr(settings, "CAPTCHA_SOLVE_TIMEOUT", 240)
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_GRACE", 20)
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_BUSY_WAIT", 5.0)
    monkeypatch.setattr(CaptchaManager, "_remote_health_ok_until", 0.0)  # 快探缓存不跨用例


async def test_remote_solver_health_down_fails_fast(remote_mode, monkeypatch):
    """求解机失联：/health 5s 快探即归因（不出 POST），不吊满求解预算。"""
    posts: list = []
    probes: list = []
    _install_client(monkeypatch, [], posts, health=httpx.ConnectTimeout("mesh 先接后转"),
                    health_calls=probes)

    param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)

    assert param is None and fail == "远程求解服务不可用（求解机 /health 探测失败）"
    assert posts == []
    assert probes[0]["url"] == "http://10.144.144.32:9120/health"
    assert probes[0]["timeout"] == 5 and probes[0]["trust_env"] is False
    assert is_solver_infra_failure(fail)  # 归基础设施失败：claim 链不换绑不 ban
    assert CaptchaManager._remote_health_ok_until == 0.0  # 失败不缓存，下次重探


async def test_remote_health_probe_cached(remote_mode, monkeypatch):
    """快探通过后缓存 30s：连续两次求解只探一次 /health。"""
    posts: list = []
    probes: list = []
    _install_client(monkeypatch, [], posts, health_calls=probes)

    for _ in range(2):
        param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)
        assert param == _PARAM and fail is None

    assert len(posts) == 2 and len(probes) == 1


async def test_remote_success_passes_proxy_verbatim(remote_mode, monkeypatch):
    """代理 URL 逐字透传 + Bearer 口令 + 求解超时随请求下发；HTTP 超时 = 求解超时 + 余量。"""
    captured: list = []
    _install_client(monkeypatch, [(200, {"ok": True, "param": _PARAM, "region": "cn"})], captured)

    param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)

    assert param == _PARAM and fail is None
    req = captured[0]
    assert req["url"] == _REMOTE
    assert req["json"] == {"scene": "s", "region": "cn", "prefix": "p",
                           "proxy": _TP_PROXY, "timeout_s": 240}
    assert req["headers"]["Authorization"] == f"Bearer {_TOKEN}"
    assert req["timeout"] == 260  # 240 + 20：求解机先在超时点 SIGKILL，hub 只留余量
    assert req["trust_env"] is False  # 内网直连，不受 env 代理干扰


async def test_remote_direct_without_proxy_fails_loud(remote_mode, monkeypatch):
    """直连出口无代理：求解机直连 IP ≠ hub 出口 → 响亮失败，绝不发请求。"""
    captured: list = []
    _install_client(monkeypatch, [], captured)

    param, fail = await CaptchaManager()._run_solver("s", "cn", "p", egress.DIRECT)

    assert param is None and "REMOTE_FATAL" in fail and "出口代理" in fail
    assert captured == []


async def test_remote_env_proxy_used_when_tag_is_proxy(remote_mode, monkeypatch):
    """tag=proxy 且未显式传代理：取 env 代理（legacy 共享模式口径与本地路线一致）。"""
    captured: list = []
    _install_client(monkeypatch, [], captured)
    monkeypatch.setattr("app.egress.proxy_url", lambda url=None: _TP_PROXY)

    await CaptchaManager()._run_solver("s", "cn", "p", egress.PROXY)

    assert captured[0]["json"]["proxy"] == _TP_PROXY


async def test_remote_unconfigured_raises(remote_mode, monkeypatch):
    """mode=remote 但 URL/口令缺失：点名 env 键，且首次即止（不空转重试）。"""
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_TOKEN", "")
    with pytest.raises(RuntimeError, match="ZCODE_CAPTCHA_REMOTE"):
        await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)

    _stub_config(monkeypatch)
    calls: list = []
    _install_client(monkeypatch, [], calls)
    with pytest.raises(CaptchaSolveError, match="REMOTE_FATAL"):
        await CaptchaManager().get_verify_param(_TP_PROXY, proxy=_TP_PROXY, retries=4)
    assert calls == []


async def test_remote_fail_code_passthrough_keeps_attribution(remote_mode, monkeypatch):
    """求解未果：fail_code 原样回传（_solve_one 的 DEGRADED/超时型止损靠文案识别）。"""
    _install_client(monkeypatch, [(200, {"ok": False, "fail_code": "slidex 求解未果（F001）",
                                         "stderr_tail": ["x"], "elapsed_ms": 45000})])
    param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)
    assert param is None and fail == "slidex 求解未果（F001）"

    _install_client(monkeypatch, [(200, {"ok": False, "fail_code": "DEGRADED"})])
    _param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)
    assert fail == "DEGRADED"

    # 求解机 SIGKILL 超时的文案必须命中超时型归因（链式超时止损依赖它）
    _install_client(monkeypatch, [(200, {"ok": False, "fail_code": "求解进程超时（>240s 被 SIGKILL，"
                                                               "SLIDEX_FAIL/stderr 全丢，归因不可得）"})])
    _param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)
    from app.captcha import _timeout_attribution
    assert _timeout_attribution(fail) is True


def _stub_config(monkeypatch) -> None:
    """get_verify_param 先拉 captcha 配置（上游 HTTP）：单测固定配置，不出网。"""
    async def _fetch(self, egress_tag=None, proxy=None) -> dict:
        return {"sceneId": "s", "region": "cn", "prefix": "p"}
    monkeypatch.setattr(CaptchaManager, "fetch_config", _fetch)


async def test_remote_fatal_rejection_stops_after_first_attempt(remote_mode, monkeypatch):
    """401/422 = 永久性拒绝：不占 4 连重试（首次即止）。"""
    _stub_config(monkeypatch)
    calls: list = []
    _install_client(monkeypatch, [(401, {"ok": False, "fail_code": "REMOTE_FATAL: Bearer 口令错误"})],
                    calls)

    with pytest.raises(CaptchaSolveError, match="REMOTE_FATAL"):
        await CaptchaManager().get_verify_param(
            _TP_PROXY, proxy=_TP_PROXY, retries=4)

    assert len(calls) == 1


async def test_remote_busy_retries_within_budget_then_succeeds(remote_mode, monkeypatch):
    """求解机并发槽满（503）：退避后重试，不占 _solve_one 的重试次数。"""
    calls: list = []
    sleeps: list = []
    real_sleep = asyncio.sleep

    async def _fast_sleep(sec):
        sleeps.append(sec)
        await real_sleep(0)  # 不真等，但保持事件循环让出语义

    monkeypatch.setattr("app.captcha.asyncio.sleep", _fast_sleep)
    _install_client(monkeypatch, [
        (503, {"ok": False, "fail_code": "REMOTE_BUSY"}),
        (503, {"ok": False, "fail_code": "MEM_GUARD"}),
        (200, {"ok": True, "param": _PARAM}),
    ], calls)

    token, err = await CaptchaManager()._solve_one(
        {"sceneId": "s", "region": "cn", "prefix": "p"}, _TP_PROXY, proxy=_TP_PROXY,
        max_retries=1)  # 重试预算 1：忙若占重试次数，这里必然失败

    assert token is not None and token.param == _PARAM and err is None
    assert len(calls) == 3 and sleeps == [5.0, 5.0]


async def test_remote_busy_beyond_budget_returns_busy(remote_mode, monkeypatch):
    """一直忙到求解预算耗尽：回 REMOTE_BUSY（不计入超时型止损）。

    预算压到 1s、退避 0.05s 真等——不伪造 monotonic（全局打桩会连带 asyncio 定时器）。
    """
    monkeypatch.setattr(settings, "CAPTCHA_SOLVE_TIMEOUT", 1)
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_BUSY_WAIT", 0.05)
    calls: list = []
    _install_client(monkeypatch, [(503, {"ok": False, "fail_code": "REMOTE_BUSY"})] * 200, calls)

    param, fail = await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)

    assert param is None and fail.startswith("REMOTE_BUSY")
    assert 3 <= len(calls) < 200  # 确实排了队，且在预算内收手
    from app.captcha import _timeout_attribution
    assert _timeout_attribution(fail) is False


async def test_remote_transport_error_raises_unavailable(remote_mode, monkeypatch):
    """求解机失联：异常点名「远程求解服务不可用」（_solve_one 走异常归因路径）。"""
    _install_client(monkeypatch, [], error=httpx.ConnectError("All connection attempts failed"))

    with pytest.raises(RuntimeError, match="远程求解服务不可用"):
        await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)


async def test_remote_server_5xx_raises(remote_mode, monkeypatch):
    _install_client(monkeypatch, [(500, {"ok": False, "fail_code": "boom"})])
    with pytest.raises(RuntimeError, match="HTTP 500"):
        await CaptchaManager()._run_solver("s", "cn", "p", _TP_PROXY, proxy=_TP_PROXY)


def test_local_modes_untouched_by_remote_settings(monkeypatch):
    """slidex/pw 路线不受 remote 配置影响（未配 URL 也照走本地 runner）。"""
    monkeypatch.setattr(settings, "CAPTCHA_SOLVER_MODE", "slidex")
    monkeypatch.setattr(settings, "CAPTCHA_REMOTE_URL", "")
    assert settings.CAPTCHA_SOLVER_PY.name == "slidex_runner.py"


def test_concurrency_env_alias(monkeypatch):
    """兼容别名：只设 ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES 也生效；两键都设以规范键为准。"""
    monkeypatch.delenv("ZCODE_CAPTCHA_MAX_SOLVES", raising=False)
    monkeypatch.delenv("ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES", raising=False)
    mod = importlib.reload(settings)
    assert mod.CAPTCHA_MAX_CONCURRENT_SOLVES == 2  # 缺省

    monkeypatch.setenv("ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES", "1")
    mod = importlib.reload(settings)
    assert mod.CAPTCHA_MAX_CONCURRENT_SOLVES == 1

    monkeypatch.setenv("ZCODE_CAPTCHA_MAX_SOLVES", "3")
    mod = importlib.reload(settings)
    assert mod.CAPTCHA_MAX_CONCURRENT_SOLVES == 3

    monkeypatch.delenv("ZCODE_CAPTCHA_MAX_SOLVES", raising=False)
    monkeypatch.delenv("ZCODE_CAPTCHA_MAX_CONCURRENT_SOLVES", raising=False)
    importlib.reload(settings)
