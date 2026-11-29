"""指纹一致性 golden 测试（2026-11-29 review P1/P2 回归防线）。

锁定三件事：
1. golden header 快照——Plan 通道 build_request 的完整身份头形状（键集 +
   逐字段值来源），形状漂移 = 上游风控判定漂移，改形状必须显式改本文件。
2. 头/正文一致性——body environment 块与账号 X-Platform / X-Os-Version 头
   同源（win32 账号不得在正文声称 darwin，反向亦然）。
3. 版本头单一真相源——messages/billing 两族各自的 UA / X-ZCode-App-Version /
   查询串同锚一个访问器，不存在第三种快照。
"""

from __future__ import annotations

import base64
import json

from app import constants
from app.agent import build_request
from app.body_transform import transform_body
from app.fingerprint import DeviceProfile, egress_region_hint, profile_key, random_profile
from app.models import Account
from app.quota import _auth_headers


def _fake_jwt() -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "u-gold"}).encode()).rstrip(b"=").decode()
    return f"h.{payload}.sig"


def _win_account(monkeypatch, tmp_path) -> Account:
    """固定 win32 档案的账号（golden 断言不依赖随机抽样）。"""
    monkeypatch.setattr("app.quota._DEVICE_MID", "11111111-2222-4333-8444-555555555555")
    acc = Account(id="gold", name="gold", provider="zai", mode="jwt", jwt_token=_fake_jwt())
    acc.fingerprint = DeviceProfile(
        platform="win32", arch="x64", os_version="10.0.22631",
        language="en-US", timezone="America/New_York", screen="1920x1080",
        device_mid="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
    )
    return acc


class TestGoldenPlanHeaders:
    """Plan 通道完整身份头形状快照（键集 + 值来源）。"""

    def test_golden_header_shape(self, monkeypatch, tmp_path):
        acc = _win_account(monkeypatch, tmp_path)
        body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "hi"}]}
        headers = build_request(acc, body, None)[1]

        # 键集精确（多一个少一个都是形状漂移）
        assert set(headers) == {
            "content-type", "Authorization", "anthropic-version",
            # identity 12 件（HTTP-Referer / UA / X-ZCode-App-Version / X-Title /
            # X-ZCode-Agent / X-Platform / X-Release-Channel / X-Client-Language /
            # X-Client-Timezone / X-Os-Category / X-Os-Version / X-Device-Mid）
            "HTTP-Referer", "User-Agent", "X-ZCode-App-Version", "X-Title",
            "X-ZCode-Agent", "X-Platform", "X-Release-Channel",
            "X-Client-Language", "X-Client-Timezone", "X-Os-Category",
            "X-Os-Version", "X-Device-Mid",
            # trace 六件（query_id 存在时含 x-query-id）
            "x-request-id", "x-zcode-session-type", "x-zcode-trace-id",
            "x-zcode-query-source", "x-session-id", "x-query-id",
        }
        # 值与账号档案同源
        assert headers["X-Platform"] == "win32-x64"
        assert headers["X-Os-Version"] == "10.0.22631"
        assert headers["X-Os-Category"] == "windows"
        assert headers["X-Client-Language"] == "en-US"
        assert headers["X-Client-Timezone"] == "America/New_York"
        assert headers["X-Device-Mid"] == "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        # 版本与 UA 单一真相源
        assert headers["X-ZCode-App-Version"] == constants.client_app_version()
        assert headers["User-Agent"] == (
            f"ZCode/{constants.client_app_version()} {constants.ANTHROPIC_SDK_UA}"
        )
        assert headers["X-Release-Channel"] == "production"
        assert headers["X-Title"] == constants.BILLING_TITLE
        assert headers["HTTP-Referer"] == constants.HTTP_REFERER
        assert headers["X-ZCode-Agent"] == constants.X_ZCODE_AGENT

    def test_fallback_channel_uses_same_version_source(self, monkeypatch, tmp_path):
        """API Key 回退通道版本头与 Plan 通道同锚 client_app_version()。"""
        acc = _win_account(monkeypatch, tmp_path)
        acc.jwt_token = None
        acc.api_key = "sk-fallback"
        body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "hi"}]}
        headers = build_request(acc, body, None)[1]
        assert headers["X-ZCode-App-Version"] == constants.client_app_version()
        assert headers["User-Agent"] == f"ZCode/{constants.client_app_version()}"


class TestHeaderBodyConsistency:
    """正文 environment 必须跟随账号指纹（P1 头/正文矛盾回归防线）。"""

    def _date_turn_text(self, body: dict) -> str:
        first = body["messages"][0]
        content = first["content"]
        if isinstance(content, list):
            return content[0]["text"]
        return content

    def test_body_environment_matches_account_headers(self, monkeypatch, tmp_path):
        acc = _win_account(monkeypatch, tmp_path)
        body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "hi"}]}
        headers = build_request(acc, body, None)[1]
        text = self._date_turn_text(body)
        # 正文声称的平台/os 必须与头一致（win32 账号正文不得出现 darwin）
        assert "Platform: win32" in text
        assert "OS Version: win32 10.0.22631 x64" in text
        assert "darwin" not in text
        assert headers["X-Platform"] == "win32-x64"

    def test_darwin_account_body_matches_headers(self, monkeypatch, tmp_path):
        acc = _win_account(monkeypatch, tmp_path)
        acc.fingerprint = DeviceProfile(
            platform="darwin", arch="arm64", os_version="24.5.0",
            language="zh-CN", timezone="Asia/Shanghai", screen="1512x982",
            device_mid="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        )
        body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "hi"}]}
        headers = build_request(acc, body, None)[1]
        text = self._date_turn_text(body)
        assert "Platform: darwin" in text
        assert "OS Version: darwin 24.5.0 arm64" in text
        assert "win32" not in text
        assert headers["X-Platform"] == "darwin-arm64"

    def test_transform_body_without_profile_falls_back_to_global(self):
        """token_estimate 等无账号调用路径：回退全局伪装常量，不抛错。"""
        body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "hi"}]}
        transform_body(body, "uid")
        plat, arch = constants.CLIENT_PLATFORM.split("-", 1)
        text = body["messages"][0]["content"][0]["text"]
        assert f"Platform: {plat}" in text


class TestVersionSingleSource:
    """billing 族版本/Referer 单一真相源（与 messages 分版是有意设计，勿合）。"""

    def test_billing_headers_anchored_to_accessor(self, monkeypatch, tmp_path):
        acc = _win_account(monkeypatch, tmp_path)
        h = _auth_headers(acc)
        assert h["X-ZCode-App-Version"] == constants.billing_app_version()
        assert h["User-Agent"] == f"ZCode/{constants.billing_app_version()}"
        # Referer 与 messages 同值（无尾斜杠统一，消除通道间形状抖动）
        assert h["HTTP-Referer"] == constants.HTTP_REFERER
        assert h["X-Release-Channel"] == "production"

    def test_accessor_tracks_runtime_mutation(self):
        """运行期重赋值后访问器读当前值（防模块级快照静默过期）。"""
        old = constants.CLIENT_APP_VERSION
        try:
            constants.set_active_version("3.9.9")
            assert constants.client_app_version() == "3.9.9"
        finally:
            constants.set_active_version(old)

    def test_billing_accessor_tracks_runtime_mutation(self, monkeypatch):
        old = constants.BILLING_APP_VERSION
        try:
            monkeypatch.setattr(constants, "BILLING_APP_VERSION", "3.99.0")
            assert constants.billing_app_version() == "3.99.0"
        finally:
            monkeypatch.setattr(constants, "BILLING_APP_VERSION", old)


class TestLocaleEgressAlignment:
    """locale 与出口地区对齐（P2）+ 全字段互异防线（P2）。"""

    def test_region_hint_from_tp_gateway_url(self):
        acc = Account(id="r1", name="r1", provider="zai", mode="jwt", jwt_token=_fake_jwt())
        acc.egress = ("http://zh-r1__type_clash_proxy__region_us-west__tier_standard"
                      "__service_zcode-hub:pw@127.0.0.1:9101")
        assert egress_region_hint(acc) == "us"

    def test_region_hint_unknown_region_returns_none(self):
        acc = Account(id="r2", name="r2", provider="zai", mode="jwt", jwt_token=_fake_jwt())
        acc.egress = "http://zh-r2__region_in-mars__service_zcode-hub:pw@127.0.0.1:9101"
        assert egress_region_hint(acc) is None

    def test_region_hint_listener_url_returns_none(self):
        acc = Account(id="r3", name="r3", provider="zai", mode="jwt", jwt_token=_fake_jwt())
        acc.egress = "http://127.0.0.1:11031"
        assert egress_region_hint(acc) is None

    def test_region_hit_selects_matching_locale(self):
        for _ in range(30):
            p = random_profile(egress_region="jp")
            assert (p.language, p.timezone) == ("ja-JP", "Asia/Tokyo")

    def test_region_none_still_valid_pair(self):
        for _ in range(30):
            p = random_profile()
            assert any(p.language == lang and p.timezone == tz
                       for lang, tz, _ in __import__("app.fingerprint", fromlist=["_LOCALES"])._LOCALES)

    def test_avoid_prevents_shape_collision(self):
        used = set()
        profiles = []
        for _ in range(20):
            p = random_profile(avoid=frozenset(used))
            key = profile_key(p)
            assert key not in used  # 形状互异
            used.add(key)
            profiles.append(p)
        mids = {p.device_mid for p in profiles}
        assert len(mids) == 20

    def test_avoid_saturated_pool_still_returns_profile(self):
        """池饱和（理论 200 套全占用）时放行重复形状而非死循环/None。"""
        saturated = frozenset(
            profile_key(DeviceProfile(
                platform=plat, arch=arch, os_version=osv, language=lang,
                timezone=tz, screen=scr,
            ))
            for (plat, arch, osv, scr) in __import__("app.fingerprint", fromlist=["sku_combos"]).sku_combos()
            for (lang, tz, _) in __import__("app.fingerprint", fromlist=["_LOCALES"])._LOCALES
        )
        p = random_profile(avoid=saturated)
        assert p.device_mid  # MID 仍全新互异


class TestSanitizationGaps:
    """2026-11-29 review P2 清洗遗漏回归。"""

    def _build(self, incoming: dict) -> dict:
        acc = Account(id="s", name="s", provider="zai", mode="jwt", jwt_token=_fake_jwt())
        body = {"model": "GLM-5.4", "messages": [{"role": "user", "content": "hi"}]}
        return build_request(acc, body, None, incoming)[1]

    def test_browser_client_hints_dropped(self):
        headers = self._build({
            "sec-ch-ua": '"Chromium";v="130"',
            "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua-mobile": "?0",
        })
        for name in ("sec-ch-ua", "sec-ch-ua-platform", "sec-ch-ua-mobile"):
            assert name not in headers, name

    def test_ip_spoofing_and_source_headers_dropped(self):
        headers = self._build({
            "X-Client-IP": "203.0.113.5",
            "X-Originating-IP": "203.0.113.5",
            "X-Remote-Addr": "203.0.113.5",
            "X-Requested-With": "XMLHttpRequest",
        })
        for name in ("X-Client-IP", "X-Originating-IP", "X-Remote-Addr", "X-Requested-With"):
            assert name not in headers, name

    def test_aliyun_family_dropped_by_prefix(self):
        headers = self._build({
            "x-aliyun-captcha-verify-param": "spoofed",
            "x-aliyun-captcha-verify-region": "cn",
            "x-aliyun-other": "junk",
        })
        for name in ("x-aliyun-captcha-verify-param",
                     "x-aliyun-captcha-verify-region", "x-aliyun-other"):
            assert name not in headers, name
