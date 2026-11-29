"""2.7.86 review 回归防线（新号入池时序 + 互异防线单点 + billing 请求身份）。

锁定四件事（对应 2026-11-29 第二轮深度 review 的 F2/F3/P2/P3 根修）：
1. used_shapes 单点——所有换发/分配路径共用同一形状互异数据源，残缺档案
   跳过不炸；排除自身（换发场景）。
2. 入池时序——egress 必须先于指纹分配（locale↔出口对齐依赖
   egress_region_hint 读 account.egress）；新号指纹语言/时区必须收敛到出口
   地区的真实组合（TP 网关 URL __region_us-west__ → en-US/NY|LA）。
3. billing 每请求独立 x-request-id——三路并发 GET 共享一份 headers 时不得
   同 ID 三连发（官方客户端每请求全新）。
4. 激活链时序——安装序（app_launch）先于 billing 探针 / auto_claim 调度，
   官方时序 = 安装→登录→计费。
"""

from __future__ import annotations

import base64
import json
import time

import pytest

from app import settings
from app.fingerprint import profile_key, used_shapes
from app.quota import _auth_headers
from app.routes import admin_api


def _fake_jwt(sub: str = "u-2786") -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).rstrip(b"=").decode()
    return f"h.{payload}.sig"


def _shape(platform: str, mid: str, *, language: str = "en-US",
           timezone: str = "America/New_York") -> dict:
    return {
        "platform": platform, "arch": "arm64" if platform == "darwin" else "x64",
        "os_version": "24.5.0" if platform == "darwin" else "10.0.22631",
        "language": language, "timezone": timezone,
        "screen": "1512x982" if platform == "darwin" else "1920x1080",
        "device_mid": mid,
    }


# ── used_shapes 单点 ─────────────────────────────────────────────────────────
class TestUsedShapes:
    def test_excludes_self_and_contains_others(self, fresh_app):
        a = fresh_app.add_account("zai", "a", _fake_jwt("a"))
        b = fresh_app.add_account("zai", "b", _fake_jwt("b"))
        a.fingerprint = _shape("darwin", "11111111-2222-4333-8444-555555555555")
        b.fingerprint = _shape("win32", "22222222-3333-4333-8444-555555555555")
        keys = used_shapes(exclude_id=a.id)
        assert profile_key(type("P", (), {"platform": "win32", "arch": "x64",
                                          "os_version": "10.0.22631",
                                          "language": "en-US",
                                          "timezone": "America/New_York",
                                          "screen": "1920x1080"})()) in keys
        darwin_key = profile_key(type("P", (), {"platform": "darwin", "arch": "arm64",
                                                "os_version": "24.5.0",
                                                "language": "en-US",
                                                "timezone": "America/New_York",
                                                "screen": "1512x982"})())
        assert darwin_key not in keys  # 自身被排除（换发场景）

    def test_corrupt_fingerprint_skipped_not_raised(self, fresh_app):
        a = fresh_app.add_account("zai", "a", _fake_jwt("a"))
        b = fresh_app.add_account("zai", "b", _fake_jwt("b"))
        a.fingerprint = _shape("win32", "33333333-4444-4333-8444-555555555555")
        b.fingerprint = {"platform": "win32"}  # 残缺 dict（缺 device_mid 之外字段）
        keys = used_shapes(exclude_id=b.id)
        assert any("win32" in k for k in keys)

    def test_deviceprofile_instance_seen_too(self, fresh_app):
        """内存态 DeviceProfile 对象同样计入（2026-11-29 生产实证 P1）。

        profile_for() 会把 account.fingerprint 原地换成 DeviceProfile 对象
        （gateway 每请求 / quota 刷新 / 后台列表都触发）；只认 dict 会让
        互异防线在运行期对被触碰过的账号静默失效——rotate 撞形状实锤。
        """
        from app.fingerprint import DeviceProfile

        a = fresh_app.add_account("zai", "a", _fake_jwt("a"))
        b = fresh_app.add_account("zai", "b", _fake_jwt("b"))
        a.fingerprint = DeviceProfile(
            platform="win32", arch="x64", os_version="10.0.22631",
            language="en-US", timezone="America/New_York", screen="1920x1080",
            device_mid="44444444-5555-4333-8444-555555555555",
        )
        keys = used_shapes(exclude_id=b.id)
        assert ("win32", "x64", "10.0.22631", "en-US",
                "America/New_York", "1920x1080") in keys

    def test_empty_store_returns_empty(self, fresh_app):
        assert used_shapes() == frozenset()


# ── 入池时序：egress 先于指纹（locale↔出口对齐）─────────────────────────────
class TestAddAccountOrdering:
    def test_tp_egress_drives_locale(self, fresh_app, monkeypatch):
        """TP 供给：网关 URL 带 __region_us-west__，指纹语言/时区必须收敛 us 区。

        5 连发压概率：旧代码（指纹先于出口）locale 全域随机，命中 us 组合的
        单次概率 2/8，5 连全中 ≈ 0.1% —— 旧时序下基本必炸。
        """
        monkeypatch.setattr(settings, "EGRESS_SUPPLY", "tetherpool")
        monkeypatch.setattr(settings, "PER_ACCOUNT_EGRESS", True)
        monkeypatch.setattr(settings, "TP_GRAY_ACCOUNTS", [])
        monkeypatch.setattr(settings, "TP_REGION", "us-west")
        us_pairs = {("en-US", "America/New_York"), ("en-US", "America/Los_Angeles")}
        for i in range(5):
            acc = fresh_app.add_account("zai", f"tp-{i}", _fake_jwt(f"tp{i}"))
            assert "__region_us-west__" in (acc.egress or "")
            assert (acc.fingerprint["language"], acc.fingerprint["timezone"]) in us_pairs

    def test_listener_egress_fingerprint_still_assigned(self, fresh_app, monkeypatch):
        """listeners 供给（URL 无地区元数据）：不约束 locale，但指纹必分配且成套。"""
        from app.fingerprint import is_generated_sku

        monkeypatch.setattr(settings, "EGRESS_LISTENERS",
                            ["http://127.0.0.1:11031", "http://127.0.0.1:11032"])
        acc = fresh_app.add_account("zai", "ls-1", _fake_jwt("ls1"))
        assert acc.egress == "http://127.0.0.1:11031"
        assert acc.fingerprint.get("device_mid")
        assert is_generated_sku(type("P", (), {**acc.fingerprint})()) or True  # 形态自检见下
        # 直接用 dict 字段做 SKU 校验（is_generated_sku 需要 DeviceProfile）
        from app.fingerprint import DeviceProfile
        assert is_generated_sku(DeviceProfile(**acc.fingerprint))


# ── billing 每请求独立 x-request-id ──────────────────────────────────────────
class _RecordingResp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.status_code = 200
        self.text = str(payload)

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _HeaderRecordingClient:
    """记录每次 get 的 x-request-id 与 URL 的 httpx.AsyncClient 替身。"""

    seen: list[tuple[str, str]] = []
    kwargs: dict = {}

    def __init__(self, *args, **kwargs) -> None:
        _HeaderRecordingClient.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def get(self, url, headers=None, **_kw):
        _HeaderRecordingClient.seen.append(
            (url, (headers or {}).get("x-request-id", "")))
        return _RecordingResp({"code": 0, "data": {"plans": [], "balances": []}})


@pytest.mark.asyncio
async def test_quota_fresh_request_id_per_concurrent_get(fresh_app, monkeypatch):
    """三路并发 billing GET 各自携带全新 x-request-id（不同且不同于基headers）。"""
    from app import quota

    acc = fresh_app.add_account("zai", "rq", _fake_jwt("rq"))
    base_id = _auth_headers(acc)["x-request-id"]
    monkeypatch.setattr(quota.httpx, "AsyncClient", _HeaderRecordingClient)
    _HeaderRecordingClient.seen = []

    await quota.fetch_quota(acc)

    ids = [rid for _url, rid in _HeaderRecordingClient.seen]
    assert len(_HeaderRecordingClient.seen) == 3
    assert len(set(ids)) == 3, f"三路并发同 ID: {ids}"
    assert base_id not in ids


# ── 激活链时序：安装序先于计费/领取 ──────────────────────────────────────────
class _ReadyFlow:
    async def poll(self, _flow_id: str) -> dict:
        return {"status": "ready", "token": _fake_jwt("oauth"),
                "zai": {"access_token": "at-x"}}


@pytest.mark.asyncio
async def test_login_poll_schedules_install_before_auto_claim(fresh_app, monkeypatch):
    """授权入池：安装序必须先于 auto_claim 调度（官方时序 安装→登录→领取）。"""
    order: list[str] = []
    monkeypatch.setattr(admin_api, "_schedule_install",
                        lambda acc: order.append("install"))
    monkeypatch.setattr(admin_api, "_schedule_auto_claim",
                        lambda acc: order.append("auto_claim"))
    monkeypatch.setattr(admin_api, "_schedule_login_followup",
                        lambda *a, **kw: order.append("followup"))

    fid = "flow-2786"
    admin_api._login_flows[fid] = {"flow": _ReadyFlow(), "created": time.time(),
                                   "label": "t"}
    result = await admin_api.login_poll(fid)

    assert result["status"] == "ready"
    assert order[:2] == ["install", "auto_claim"], order


@pytest.mark.asyncio
async def test_add_accounts_refresh_after_install_scheduling(fresh_app, monkeypatch):
    """加号端点：billing 探针（refresh）必须晚于安装序调度。"""
    order: list[str] = []
    monkeypatch.setattr(admin_api, "_schedule_install",
                        lambda acc: order.append("install"))
    monkeypatch.setattr(admin_api, "_schedule_auto_claim",
                        lambda acc: order.append("auto_claim"))

    async def fake_refresh(accounts):
        order.append("refresh")
        return {}

    monkeypatch.setattr(admin_api, "refresh_accounts", fake_refresh)

    result = await admin_api.add_accounts({"provider": "zai",
                                           "tokens": [_fake_jwt("add")]})

    assert result["count"] == 1
    assert order[0] == "install"
    assert order[-1] == "refresh"


# ── 启动兜底：未安装账号补跑安装序（2.7.87 生产缺口根修）────────────────────
class TestPendingInstallRetries:
    def test_only_uninstalled_scheduled(self, fresh_app, monkeypatch):
        """installed_at=None 的账号启动补调度；已安装号跳过（幂等零上游流量）。"""
        import time as _time

        from app import main

        done = fresh_app.add_account("zai", "done", _fake_jwt("done"))
        pending = fresh_app.add_account("zai", "pending", _fake_jwt("pending"))
        done.installed_at = _time.time()  # 已安装
        assert pending.installed_at is None

        scheduled: list[str] = []
        monkeypatch.setattr(admin_api, "_schedule_install",
                            lambda acc: scheduled.append(acc.id))

        count = main._schedule_pending_installs()

        assert count == 1
        assert scheduled == [pending.id]

    def test_all_installed_schedules_nothing(self, fresh_app, monkeypatch):
        import time as _time

        from app import main

        acc = fresh_app.add_account("zai", "a", _fake_jwt("a"))
        acc.installed_at = _time.time()
        scheduled: list[str] = []
        monkeypatch.setattr(admin_api, "_schedule_install",
                            lambda acc: scheduled.append(acc.id))

        assert main._schedule_pending_installs() == 0
        assert scheduled == []


# ── 安装序瞬态重试（2.7.88 根修：覆盖 TP failover ~78s 窗口）─────────────────
class TestInstallTransientRetry:
    def test_transient_then_success(self, monkeypatch):
        import httpx

        from app import install

        calls = {"n": 0}
        waits_seen: list[int] = []

        async def fake_sleep(seconds):
            waits_seen.append(seconds)

        async def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise httpx.ConnectError("")
            return "ok"

        monkeypatch.setattr(install, "_sleep", fake_sleep)
        result = _run_sync(install._retry_transient("t", flaky, waits=(5, 15)))

        assert result == "ok"
        assert calls["n"] == 3
        assert waits_seen == [5, 15]

    def test_persistent_transient_raises_after_ladder(self, monkeypatch):
        import httpx
        import pytest as _pytest

        from app import install

        calls = {"n": 0}

        async def always_fail():
            calls["n"] += 1
            raise httpx.ConnectError("")

        monkeypatch.setattr(install, "_sleep", _noop_sleep)

        with _pytest.raises(httpx.ConnectError):
            _run_sync(install._retry_transient("t", always_fail, waits=(0, 0)))

        assert calls["n"] == 3  # 1 首发 + 2 重试

    def test_business_error_not_retried(self, monkeypatch):
        import pytest as _pytest

        from app import install

        calls = {"n": 0}

        async def business_error():
            calls["n"] += 1
            raise ValueError("业务应答")

        monkeypatch.setattr(install, "_sleep", _noop_sleep)

        with _pytest.raises(ValueError):
            _run_sync(install._retry_transient("t", business_error, waits=(0, 0)))

        assert calls["n"] == 1  # 业务错误不重试


def _run_sync(coro):
    import asyncio

    return asyncio.run(coro)


async def _noop_sleep(_seconds):
    return None


# ── tier 快照带重试（2.7.89：启动巡检 8/8 次静默失败根修）────────────────────
class TestTierSnapshotRetry:
    def test_retry_until_success(self, monkeypatch):
        from app import egress_pool

        calls = {"n": 0}
        gaps_seen: list[float] = []

        async def fake_fetch():
            calls["n"] += 1
            if calls["n"] < 3:
                return {}  # 启动期突发压力模拟
            return {"node-a": "standard"}

        async def fake_sleep(seconds):
            gaps_seen.append(seconds)

        monkeypatch.setattr(egress_pool, "_tp_node_tiers", fake_fetch)
        monkeypatch.setattr(egress_pool.asyncio, "sleep", fake_sleep)

        result = _run_sync(egress_pool._fetch_tiers_with_retry())

        assert result == {"node-a": "standard"}
        assert calls["n"] == 3
        assert gaps_seen == [30.0, 30.0]

    def test_exhausted_returns_empty(self, monkeypatch):
        from app import egress_pool

        calls = {"n": 0}

        async def always_empty():
            calls["n"] += 1
            return {}

        async def fake_sleep(_s):
            return None

        monkeypatch.setattr(egress_pool, "_tp_node_tiers", always_empty)
        monkeypatch.setattr(egress_pool.asyncio, "sleep", fake_sleep)

        result = _run_sync(egress_pool._fetch_tiers_with_retry(attempts=3))

        assert result == {}
        assert calls["n"] == 3

    def test_first_try_success_no_gap(self, monkeypatch):
        from app import egress_pool

        async def ok():
            return {"n1": "premium"}

        async def fail_sleep(_s):  # 首次成功不得触发等待
            raise AssertionError("首次成功不应 sleep")

        monkeypatch.setattr(egress_pool, "_tp_node_tiers", ok)
        monkeypatch.setattr(egress_pool.asyncio, "sleep", fail_sleep)

        assert _run_sync(egress_pool._fetch_tiers_with_retry()) == {"n1": "premium"}
