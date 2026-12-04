"""version_tracker 模块单元测试。"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from app import constants
from app.constants import is_newer_version, parse_semver
from app.version_tracker import (
    VersionInfo,
    VersionTracker,
    parse_manifest,
)


def test_parse_semver():
    assert parse_semver("3.17.2") == (3, 17, 2)
    assert parse_semver("v3.18.0-beta.1") == (3, 18, 0, 1)
    assert parse_semver("") == (0,)
    assert parse_semver("invalid") == (0,)


def test_is_newer_version():
    assert is_newer_version("3.17.2", "3.17.1") is True
    assert is_newer_version("3.18.0", "3.17.9") is True
    assert is_newer_version("4.0.0", "3.99.99") is True
    assert is_newer_version("3.17.1", "3.17.1") is False
    assert is_newer_version("3.17.0", "3.17.1") is False
    assert is_newer_version("3.16.9", "3.17.0") is False


def test_parse_manifest_zh_locale():
    yaml_text = """version: 3.17.2
releaseDate: "2026-11-02T06:43:49.471Z"
releaseName: Release v3.17.2
releaseNotes: |-
    General Notes
releaseNotesByLocale:
    zh-CN:
        title: "中文更新"
        markdown: |-
            ## 新功能
            - 官方测试新功能
    en-US:
        markdown: |-
            ## New Features
            - English features
"""
    info = parse_manifest(yaml_text)
    assert info is not None
    assert info.version == "3.17.2"
    assert info.release_date == "2026-11-02T06:43:49.471Z"
    assert info.release_name == "Release v3.17.2"
    assert "官方测试新功能" in info.release_notes


def test_parse_manifest_fallback_notes():
    yaml_text = """version: 3.18.0
releaseDate: "2026-11-10T12:00:00.000Z"
releaseNotes: |-
    Fallback Markdown Notes
"""
    info = parse_manifest(yaml_text)
    assert info is not None
    assert info.version == "3.18.0"
    assert info.release_notes == "Fallback Markdown Notes"


def test_parse_manifest_malformed():
    assert parse_manifest("") is None
    assert parse_manifest("   ") is None
    assert parse_manifest("key: [unclosed") is None
    assert parse_manifest("some_other_key: 123") is None


def test_parse_manifest_version_float_not_truncated():
    """YAML 1.1 陷阱：`version: 3.10` 被 safe_load 解析成 float 3.1，str() 后
    版本号截断为 "3.1"，语义比较 (3,1) < (3,17,1) 恒判旧——必须回退原始字面量。"""
    info = parse_manifest('version: 3.10\nreleaseDate: "2026-11-10"\n')
    assert info is not None
    assert info.version == "3.10"

    # 带引号字面量不受影响（str 路径）
    info2 = parse_manifest('version: "3.10"\n')
    assert info2 is not None
    assert info2.version == "3.10"


@pytest.mark.asyncio
async def test_tracker_freshness_cache(fresh_app, monkeypatch):
    """新鲜窗口内复用上次结果（不再打上游）；force=True 绕过缓存强制核验。"""
    tracker = VersionTracker()
    mock_info = VersionInfo(
        version="3.17.1", release_date="", release_name="", release_notes="", checked_at=0.0
    )
    fetch = AsyncMock(return_value=mock_info)
    monkeypatch.setattr(tracker, "fetch_remote_manifest", fetch)

    res1 = await tracker.check_and_sync()
    res2 = await tracker.check_and_sync()
    assert fetch.await_count == 1
    assert res2 is res1

    res3 = await tracker.check_and_sync(force=True)
    assert fetch.await_count == 2
    assert res3 is not res1


@pytest.mark.asyncio
async def test_tracker_concurrent_checks_dedup(fresh_app, monkeypatch):
    """并发触发（领取轮前置核验 + 后台轮 + 手动核验重叠）只打一次上游。"""
    import asyncio

    tracker = VersionTracker()
    mock_info = VersionInfo(
        version="3.17.1", release_date="", release_name="", release_notes="", checked_at=0.0
    )
    fetch = AsyncMock(return_value=mock_info)
    monkeypatch.setattr(tracker, "fetch_remote_manifest", fetch)

    r1, r2 = await asyncio.gather(tracker.check_and_sync(), tracker.check_and_sync())
    assert fetch.await_count == 1
    assert r1["ok"] is True
    assert r2 is r1


@pytest.mark.asyncio
async def test_tracker_check_and_sync_auto_sync(fresh_app, monkeypatch):
    tracker = VersionTracker()
    orig = constants.CLIENT_APP_VERSION
    try:
        # 模拟「提示词已移植到 4.2.0」：正文锁同步抬高后自动对齐才被允许
        monkeypatch.setattr(constants, "PROMPT_ALIGNED_VERSION", "4.2.0")
        mock_info = VersionInfo(
            version="4.2.0",
            release_date="2026-11-28",
            release_name="Release v4.2.0",
            release_notes="Notes 4.2.0",
            checked_at=123456.0,
        )
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        fresh_app.set_setting("auto_sync_client_version", "true")

        res = await tracker.check_and_sync()
        assert res["ok"] is True
        assert res["has_update"] is True
        assert res["updated"] is True
        assert res["messages_updated"] is True
        assert res["prompt_port_required"] is False
        assert res["latest_version"] == "4.2.0"
        assert constants.CLIENT_APP_VERSION == "4.2.0"
        assert fresh_app.get_setting("zcode_latest_version") == "4.2.0"
    finally:
        constants.set_active_version(orig)


@pytest.mark.asyncio
async def test_auto_sync_refuses_unported_newer_version(fresh_app, monkeypatch):
    """正文锁：官方新版高于提示词对齐版本时只记录、不顶 messages 版本头。

    头新于 system 正文 = 405/3012，宁可滞后也不自动错版；后台用
    prompt_port_required 标记「需移植 prompt.mjs」。
    billing 链无正文锁（2026-11-21 定案：claim 有效性优先），仍独立跟随。
    """
    tracker = VersionTracker()
    orig = constants.CLIENT_APP_VERSION
    billing_orig = constants.BILLING_APP_VERSION
    try:
        mock_info = VersionInfo(
            version="4.2.0", release_date="2026-11-28", release_name="v4.2.0"
        )
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        fresh_app.set_setting("auto_sync_client_version", "true")

        res = await tracker.check_and_sync()
        assert res["has_update"] is True
        # updated=True 来自 billing 跟随；messages 头未被顶（正文锁拒绝）
        assert res["billing_updated"] is True
        assert res["messages_updated"] is False
        assert res["prompt_port_required"] is True
        assert res["prompt_aligned_version"] == constants.PROMPT_ALIGNED_VERSION
        assert constants.CLIENT_APP_VERSION == orig
        # billing 版本被顶上去（无正文锁，claim 有效性优先）
        assert constants.BILLING_APP_VERSION == "4.2.0"
        # 新版本仍落库（后台展示更新日志用）
        assert fresh_app.get_setting("zcode_latest_version") == "4.2.0"
    finally:
        constants.set_active_version(orig)
        constants.BILLING_APP_VERSION = billing_orig


@pytest.mark.asyncio
async def test_tracker_check_and_sync_manual_only(fresh_app, monkeypatch):
    tracker = VersionTracker()
    orig = constants.CLIENT_APP_VERSION
    try:
        mock_info = VersionInfo(
            version="4.2.0",
            release_date="2026-11-28",
            release_name="Release v4.2.0",
            release_notes="Notes",
            checked_at=123456.0,
        )
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        fresh_app.set_setting("auto_sync_client_version", "false")

        res = await tracker.check_and_sync()
        assert res["ok"] is True
        assert res["has_update"] is True
        # auto_sync=false 只挡 messages 链；billing 链无条件跟随（2026-11-21 定案）
        assert res["updated"] is True
        assert res["billing_updated"] is True
        assert res["latest_version"] == "4.2.0"
        # messages 伪装版本未被自动修改，billing 已跟随
        assert constants.CLIENT_APP_VERSION == orig
        assert constants.BILLING_APP_VERSION == "4.2.0"
        # 探针通过（无号视为通过）→ 验证版落库（2.7.93 P2 根修）
        assert fresh_app.get_setting("zcode_billing_active_version") == "4.2.0"
    finally:
        constants.set_active_version(orig)


def test_tracker_init_from_store_respects_prompt_lock(fresh_app):
    """缓存里比提示词新的版本不能直接顶上来（正文锁同样约束启动恢复）。

    billing 链恢复只认「探针验证过」的版本（2.7.93 P2 根修）：缓存 latest
    无验证记录时不顶版本，防止探针拒绝的坏版本在重启后无探针复活。
    """
    tracker = VersionTracker()
    orig = constants.CLIENT_APP_VERSION
    billing_orig = constants.BILLING_APP_VERSION
    try:
        fresh_app.set_setting("auto_sync_client_version", "true")
        fresh_app.set_setting("zcode_latest_version", "3.19.0")
        fresh_app.set_setting(
            "zcode_latest_info",
            json.dumps({"version": "3.19.0", "release_name": "v3.19.0"}),
        )
        tracker.init_from_store()
        assert constants.CLIENT_APP_VERSION == orig
        # latest 无验证记录 → billing 保持基线，待轮询探针裁决
        assert constants.BILLING_APP_VERSION == billing_orig
        # 最新版本信息仍恢复（后台展示更新日志）
        assert tracker.latest_info is not None
        assert tracker.latest_info.version == "3.19.0"
    finally:
        constants.set_active_version(orig)
        constants.BILLING_APP_VERSION = billing_orig


def test_tracker_init_from_store_restores_probe_verified_billing(fresh_app):
    """重启恢复不变量（2.7.93 P2 根修回归）：探针拒绝回滚后，坏版本不得
    经缓存复活；最后验证通过的版本必须恢复。

    场景：latest=4.3.0（官方最新，探针拒绝未落库），验证版=4.2.0 →
    恢复 4.2.0 而非 4.3.0；反之无验证记录时保持基线。
    """
    tracker = VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        fresh_app.set_setting("zcode_latest_version", "4.3.0")
        fresh_app.set_setting("zcode_billing_active_version", "4.2.0")
        tracker.init_from_store()
        assert constants.BILLING_APP_VERSION == "4.2.0"

        # 坏版本场景：探针拒绝 → active 落库停在 4.2.0，latest 已写 4.3.0。
        # 模拟「重启 + 人工把基线回拨」后的恢复：active(4.2.0) 不新于基线
        # 时不顶版本（恢复只做跟随，不做降级——降级走 env kill-switch）。
        constants.BILLING_APP_VERSION = "4.2.0"
        tracker.init_from_store()
        assert constants.BILLING_APP_VERSION == "4.2.0"
    finally:
        constants.BILLING_APP_VERSION = billing_orig


def test_tracker_init_from_store_billing_normalizes_v_prefix(fresh_app):
    """恢复链路对 store 旧值做 v/V 前缀防御（2.7.93 P3 规范化收口）。"""
    tracker = VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        fresh_app.set_setting("zcode_billing_active_version", " v4.2.0 ")
        tracker.init_from_store()
        assert constants.BILLING_APP_VERSION == "4.2.0"
    finally:
        constants.BILLING_APP_VERSION = billing_orig


def test_parse_manifest_strips_v_prefix():
    """parse 层规范化单点（2.7.93 P3）：manifest version 带 v 前缀不得穿透
    到 billing 直赋链路（UA "ZCode/v4.x" = 指纹漂移）。"""
    info = parse_manifest("version: v4.3.0\nreleaseName: Release v4.3.0\n")
    assert info is not None
    assert info.version == "4.3.0"


def test_tracker_init_from_store_applies_aligned_version(fresh_app):
    """缓存版本在正文锁以内时正常恢复。"""
    tracker = VersionTracker()
    orig = constants.CLIENT_APP_VERSION
    try:
        constants.set_active_version("3.16.0")
        fresh_app.set_setting("auto_sync_client_version", "true")
        fresh_app.set_setting("zcode_latest_version", "3.17.1")
        tracker.init_from_store()
        assert constants.CLIENT_APP_VERSION == "3.17.1"
    finally:
        constants.set_active_version(orig)


@pytest.mark.asyncio
async def test_billing_follow_skipped_when_pinned_by_env(fresh_app, monkeypatch):
    """kill-switch：ZCODE_BILLING_APP_VERSION env 钉值时 billing 不自动跟随。"""
    tracker = VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        monkeypatch.setattr(constants, "PROMPT_ALIGNED_VERSION", "4.2.0")
        monkeypatch.setenv("ZCODE_BILLING_APP_VERSION", "3.18.2")
        mock_info = VersionInfo(version="4.2.0", release_name="v4.2.0")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        fresh_app.set_setting("auto_sync_client_version", "true")

        res = await tracker.check_and_sync()
        assert res["billing_followable"] is False
        assert res["billing_updated"] is False
        assert res["updated"] is True  # messages 已移植，正常对齐
        assert constants.BILLING_APP_VERSION == "3.18.2"
    finally:
        constants.BILLING_APP_VERSION = billing_orig


@pytest.mark.asyncio
async def test_billing_follow_skips_prerelease(fresh_app, monkeypatch):
    """预发布版（beta/rc）不得穿透：parse_semver 纯数字提取会把
    '3.19.0-beta.1' 解析成 (3,19,0,1) > (3,19,0)，billing 是唯一无正文锁
    链路，manifest 推 beta 时必须挡住。"""
    tracker = VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        mock_info = VersionInfo(version="3.19.0-beta.1", release_name="v3.19.0-beta.1")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        fresh_app.set_setting("auto_sync_client_version", "false")

        res = await tracker.check_and_sync()
        assert res["billing_followable"] is False
        assert res["billing_updated"] is False
        assert res["updated"] is False
        assert constants.BILLING_APP_VERSION == billing_orig
    finally:
        constants.BILLING_APP_VERSION = billing_orig


# ── billing 跟版实弹探针（2026-11-21 P1）─────────────────────────────────────


def _add_billing_account(fresh_app, name: str, status=None):
    """造一个可打 billing 的 JWT 号入池（active）。

    token 必须是 JWT 形态（header.payload.sig）——Account.create 按 secret
    形态分流 mode，裸字符串会归成 apiKey（allows_billing=False）。"""

    acc = fresh_app.add_account("zai", name, "mock-header.mock-payload.sig")
    if status is not None and acc.status != status:
        acc.status = status
        fresh_app.update_account(acc)
    return acc


@pytest.mark.asyncio
async def test_probe_passes_when_preview_ok(fresh_app, monkeypatch):
    """preview 全链成功 → 探针通过 → billing 版本保持抬升、不回滚。"""
    from app import version_tracker as vt

    fresh_app.set_setting("auto_sync_client_version", "false")
    _add_billing_account(fresh_app, "probe-ok")
    monkeypatch.setattr(
        vt, "_billing_probe_ok", AsyncMock(return_value=True)
    )
    tracker = vt.VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        mock_info = VersionInfo(version="3.19.0", release_name="v3.19.0")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        res = await tracker.check_and_sync()
        assert res["billing_updated"] is True
        assert constants.BILLING_APP_VERSION == "3.19.0"
        # 探针通过 → 验证版落库（2.7.93 P2：重启恢复的数据源）
        assert fresh_app.get_setting("zcode_billing_active_version") == "3.19.0"
    finally:
        constants.BILLING_APP_VERSION = billing_orig


@pytest.mark.asyncio
async def test_probe_rollback_on_upstream_reject(fresh_app, monkeypatch):
    """探针上游拒绝（ClaimError 非瞬态）→ 回滚基线 + billing_updated 归零。

    kill-switch 的人工止血自动化：坏版本不会静默撑到领取全灭。"""
    from app import version_tracker as vt

    fresh_app.set_setting("auto_sync_client_version", "false")
    _add_billing_account(fresh_app, "probe-reject")
    monkeypatch.setattr(
        vt, "_billing_probe_ok", AsyncMock(return_value=False)
    )
    tracker = vt.VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        mock_info = VersionInfo(version="3.19.0", release_name="v3.19.0")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        res = await tracker.check_and_sync()
        assert res["billing_updated"] is False
        assert constants.BILLING_APP_VERSION == billing_orig
        # 探针拒绝版不得落库验证版（2.7.93 P2：防重启后无探针复活坏版本）
        assert fresh_app.get_setting("zcode_billing_active_version") is None
    finally:
        constants.BILLING_APP_VERSION = billing_orig


@pytest.mark.asyncio
async def test_probe_transient_network_error_does_not_rollback(fresh_app, monkeypatch):
    """探针网络瞬态（ConnectError/超时）不算上游拒绝——不回滚，避免出口
    抖动误杀跟版。"""
    from app import version_tracker as vt
    from app.claim import ClaimError

    fresh_app.set_setting("auto_sync_client_version", "false")
    _add_billing_account(fresh_app, "probe-transient")
    tracker = vt.VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        mock_info = VersionInfo(version="3.19.0", release_name="v3.19.0")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        monkeypatch.setattr("app.claim.preview_plans",
                            AsyncMock(side_effect=ClaimError("ConnectError 32")))
        res = await tracker.check_and_sync()
        assert res["billing_updated"] is True
        assert constants.BILLING_APP_VERSION == "3.19.0"
    finally:
        constants.BILLING_APP_VERSION = billing_orig

    # 瞬态语义本身：ConnectError 文案 → True（不回滚）；上游拒绝文案 → False
    acc = fresh_app.find("zai", "probe-transient")
    assert acc is not None
    monkeypatch.setattr("app.claim.preview_plans",
                        AsyncMock(side_effect=ClaimError("HTTP 405 unusual activity")))
    assert await vt._billing_probe_ok() is False


@pytest.mark.asyncio
async def test_probe_egress_failure_not_misclassified_as_reject(fresh_app, monkeypatch):
    """2026-12-04 根修：_billing_request 包装 ConnectError 后文案为
    "上游网络错误: All connection attempts failed"（不含 ConnectError 字样），
    必须凭 egress_failure=True / 原因链归类为瞬态网络，不回滚且不提前落库验证版。
    """
    import httpx

    from app import version_tracker as vt
    from app.claim import ClaimError

    fresh_app.set_setting("auto_sync_client_version", "false")
    _add_billing_account(fresh_app, "probe-egress-down")
    tracker = vt.VersionTracker()
    billing_orig = constants.BILLING_APP_VERSION
    try:
        mock_info = VersionInfo(version="4.1.2", release_name="v4.1.2")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))
        wrapped = ClaimError("上游网络错误: All connection attempts failed", egress_failure=True)
        wrapped.__cause__ = httpx.ConnectError("All connection attempts failed")
        monkeypatch.setattr("app.claim.preview_plans", AsyncMock(side_effect=wrapped))

        res = await tracker.check_and_sync()
        assert res["billing_updated"] is True
        assert constants.BILLING_APP_VERSION == "4.1.2"
        # 瞬态失败虽不回滚，但未实际打通前不固化 zcode_billing_active_version
        assert fresh_app.get_setting("zcode_billing_active_version") is None

        # 对照：真实上游业务拒绝（如 1004/403 非瞬态）仍触发回滚
        monkeypatch.setattr("app.claim.preview_plans",
                            AsyncMock(side_effect=ClaimError("不符合领取条件", code=1004)))
        assert await vt._billing_probe_ok() is False
    finally:
        constants.BILLING_APP_VERSION = billing_orig


@pytest.mark.asyncio
async def test_probe_skipped_when_no_candidate(fresh_app):
    """无 active 可探号 → 视为通过（没有实弹面就不阻塞跟版）。"""
    from app import version_tracker as vt

    assert await vt._billing_probe_ok() is True


@pytest.mark.asyncio
async def test_failed_manifest_fetch_not_cached_for_fresh_window(fresh_app, monkeypatch):
    """2026-12-05：manifest 拉取失败（ok=False）不得写入 300s 新鲜缓存，避免后续非 force 核验跳过重试。"""
    tracker = VersionTracker()
    calls = 0

    async def _flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return VersionInfo(version=constants.CLIENT_APP_VERSION, release_name="ok")

    monkeypatch.setattr(tracker, "fetch_remote_manifest", _flaky)
    r1 = await tracker.check_and_sync()
    assert r1["ok"] is False
    assert tracker._last_result is None
    r2 = await tracker.check_and_sync()
    assert r2["ok"] is True
    assert calls == 2


@pytest.mark.asyncio
async def test_delayed_probe_persists_or_rolls_back_after_transient(fresh_app, monkeypatch):
    """2026-12-05：瞬态放行未固化 zcode_billing_active_version 时，下轮同版复核成功则落库，拒绝则回滚基线。"""
    from app import version_tracker as vt
    from app.claim import ClaimError

    fresh_app.set_setting("auto_sync_client_version", "false")
    _add_billing_account(fresh_app, "delayed-probe")
    billing_orig = constants.BILLING_APP_VERSION
    try:
        tracker = vt.VersionTracker()
        mock_info = VersionInfo(version="4.1.9", release_name="v4.1.9")
        monkeypatch.setattr(tracker, "fetch_remote_manifest", AsyncMock(return_value=mock_info))

        monkeypatch.setattr("app.claim.preview_plans", AsyncMock(side_effect=ClaimError("ConnectError")))
        await tracker.check_and_sync(force=True)
        assert constants.BILLING_APP_VERSION == "4.1.9"
        assert fresh_app.get_setting("zcode_billing_active_version") is None

        # 下轮同版复核成功（非瞬态）→ 持久化 active version
        monkeypatch.setattr("app.claim.preview_plans", AsyncMock(return_value=[]))
        await tracker.check_and_sync(force=True)
        assert fresh_app.get_setting("zcode_billing_active_version") == "4.1.9"

        # 对照：瞬态后下轮复核遭遇上游明确拒绝 → 回滚至原基线
        constants.BILLING_APP_VERSION = billing_orig
        tracker2 = vt.VersionTracker()
        mock_info2 = VersionInfo(version="4.2.0", release_name="v4.2.0")
        monkeypatch.setattr(tracker2, "fetch_remote_manifest", AsyncMock(return_value=mock_info2))
        monkeypatch.setattr("app.claim.preview_plans", AsyncMock(side_effect=ClaimError("ConnectError")))
        await tracker2.check_and_sync(force=True)
        assert constants.BILLING_APP_VERSION == "4.2.0"

        monkeypatch.setattr("app.claim.preview_plans", AsyncMock(side_effect=ClaimError("rejected", code=1004)))
        await tracker2.check_and_sync(force=True)
        assert constants.BILLING_APP_VERSION == billing_orig
    finally:
        constants.BILLING_APP_VERSION = billing_orig
