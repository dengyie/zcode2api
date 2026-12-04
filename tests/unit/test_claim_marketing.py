"""marketing/touch 活动套餐发现与解析单元测试（2026-11-03 官方逆向实证）。"""

from __future__ import annotations

import pytest

from app import claim, constants, quota, settings
from app.claim import extract_plans_from_marketing_deliveries
from app.fingerprint import DeviceProfile
from app.models import Account


def test_extract_plans_from_marketing_banner_zcode_plan():
    deliveries = [
        {
            "campaign_id": "2101141259813175296",
            "resource_position": "banner",
            "priority": 50,
            "banner": {
                "buttons": [
                    {"text": {"format": "", "content": ""}, "action": {"type": "close", "args": None}},
                    {"text": {"format": "", "content": ""}, "action": {"type": "claim_zcode_plan", "args": {"plan_id": "zcode-v3-start-plan-1103"}}},
                ],
                "args": {
                    "zcode_plan": {
                        "plan_id": "zcode-v3-start-plan-1103",
                        "name": "ZCODE GLOBAL BUILD",
                        "priority": 111,
                        "starts_at": 1793703600,
                        "ends_at": 1793754000,
                        "entitlements": [
                            {
                                "entitlement_id": "ent-1",
                                "show_name": "GLM-5.3-Flash",
                                "meter": "model_usage",
                                "unit_type": "token",
                                "grant_units": 300000000,
                                "period": "one_time",
                                "effective_at": 1793718000,
                                "priority": 101,
                            }
                        ],
                    }
                },
            },
        }
    ]
    plans = extract_plans_from_marketing_deliveries(deliveries)
    assert len(plans) == 1
    p = plans[0]
    assert p["plan_id"] == "zcode-v3-start-plan-1103"
    assert p["name"] == "ZCODE GLOBAL BUILD"
    assert p["priority"] == 111
    assert p["campaign_id"] == "2101141259813175296"
    assert len(p["grants"]) == 1
    assert p["grants"][0]["name"] == "GLM-5.3-Flash"
    assert p["grants"][0]["units"] == 300_000_000.0


def test_extract_plans_from_button_fallback():
    # 当 args 中未携带完整 zcode_plan 元数据时，仍能从 button.action 中发现 plan_id
    deliveries = [
        {
            "campaign_id": "c2",
            "banner": {
                "buttons": [
                    {"action": {"type": "claim_zcode_plan", "args": {"plan_id": "zcode-v3-start-plan-1104"}}}
                ]
            },
        }
    ]
    plans = extract_plans_from_marketing_deliveries(deliveries)
    assert len(plans) == 1
    assert plans[0]["plan_id"] == "zcode-v3-start-plan-1104"
    assert plans[0]["name"] == "zcode-v3-start-plan-1104"
    assert plans[0]["campaign_id"] == "c2"


def test_extract_plans_deduplicates_and_ignores_noise():
    deliveries = [
        {
            "campaign_id": "c1",
            "banner": {
                "buttons": [
                    {"action": {"type": "claim_zcode_plan", "args": {"plan_id": "p1"}}},
                    {"action": {"type": "other_action", "args": {"foo": "bar"}}},
                ],
                "args": {
                    "zcode_plan": {
                        "plan_id": "p1",
                        "name": "Plan 1",
                        "entitlements": [
                            {"show_name": "GLM-5.3", "meter": "model_usage", "unit_type": "token", "grant_units": 100}
                        ],
                    }
                },
            },
        },
        {
            "campaign_id": "c2",
            "popup": {
                "buttons": [
                    {"action": {"type": "claim_zcode_plan", "args": {"plan_id": "p1"}}},
                ]
            },
        },
    ]
    plans = extract_plans_from_marketing_deliveries(deliveries)
    assert len(plans) == 1
    assert plans[0]["plan_id"] == "p1"
    assert plans[0]["name"] == "Plan 1"
    assert plans[0]["grants"][0]["units"] == 100


def test_extract_plans_empty_or_malformed():
    assert extract_plans_from_marketing_deliveries([]) == []
    assert extract_plans_from_marketing_deliveries(None) == []  # type: ignore[arg-type]
    assert extract_plans_from_marketing_deliveries([{"noise": 123}]) == []


# ── marketing/touch 请求头语言（2026-12-05，ZCode 4.1.2 app.asar 逆向实证）──────────
# 官方 createMarketingTouchService 对 touch 族端点逐请求把 X-Client-Language 覆写成
# App 界面语言（zod enum），其余 billing 族端点才发系统语言。hub 的 profile.language
# 是系统语言池，en-GB/de-DE 这类值带到 touch 上 = 官方客户端不会发出的形态。

GOOD_JWT = "h1.eyJzdWIiOiJhIn0.sig"


def _account(language: str) -> Account:
    acc = Account.create("zai", f"acc-{language}", GOOD_JWT)
    acc.fingerprint = DeviceProfile(
        platform="darwin", arch="arm64", os_version="24.1.0", language=language,
        timezone="Europe/Berlin", screen="1920x1080",
        device_mid="11111111-2222-3333-4444-555555555555",
    )
    return acc


class TestMarketingLocale:
    @pytest.mark.parametrize("tag", sorted(constants.MARKETING_APP_LOCALES))
    def test_app_locales_are_identity(self, tag):
        assert constants.marketing_locale(tag) == tag

    @pytest.mark.parametrize(("system", "expected"), [
        ("en-GB", "en-US"), ("de-DE", "en-US"), ("en-SG", "en-US"), ("fr_CA", "en-US"),
        ("zh-TW", "zh-CN"), ("ZH_cn", "zh-CN"),  # 大小写 / 下划线归一，zh 一律 zh-CN
        ("pt", "pt-BR"), ("pt-BR", "pt-BR"), ("pt-br", "pt-BR"), ("pt-PT", "en-US"),
        ("id-ID", "id-ID"), ("in-ID", "id-ID"),  # in ↔ id 同义（官方映射表并列）
        ("es-419", "es-ES"), ("ja-JP", "ja-JP"), ("ko-KR", "ko-KR"), ("ru-RU", "ru-RU"),
        ("hi-IN", "hi-IN"), ("tr-TR", "tr-TR"),
    ])
    def test_system_language_maps_to_app_language(self, system, expected):
        assert constants.marketing_locale(system) == expected

    @pytest.mark.parametrize("raw", [None, "", "  ", "xx-YY", "123", "-", "_"])
    def test_unknown_falls_back_to_en_us(self, raw):
        assert constants.marketing_locale(raw) == "en-US"

    def test_result_always_in_app_locale_set(self):
        pool = constants.MARKETING_APP_LOCALES | {"en-GB", "de-DE", "en-SG", "nl-NL", "pt-AO"}
        assert all(marketing in constants.MARKETING_APP_LOCALES for marketing in map(constants.marketing_locale, pool))


class TestTouchHeaders:
    def test_touch_overrides_language_only(self):
        acc = _account("de-DE")
        touch = claim._marketing_touch_headers(acc)
        billing = quota._auth_headers(acc)

        assert touch["X-Client-Language"] == "en-US"
        assert billing["X-Client-Language"] == "de-DE"  # 其余 billing 端点仍发系统语言
        assert touch["Authorization"] == f"Bearer {GOOD_JWT}"
        assert touch["x-request-id"] != billing["x-request-id"]  # 每请求全新，不共用
        def _without_request_id(headers):
            return {k: v for k, v in headers.items() if k != "x-request-id"}

        assert _without_request_id(touch) == {
            **_without_request_id(billing), "X-Client-Language": "en-US"}

    async def test_touch_and_action_endpoints_send_app_language(self, monkeypatch):
        seen: list = []

        async def _fake_request(account, method, path, **kwargs):
            seen.append((method, path, kwargs["headers"]["X-Client-Language"]))
            return {"code": 0, "data": {"deliveries": []}}

        monkeypatch.setattr(claim, "_billing_request", _fake_request)
        acc = _account("en-GB")

        await claim.fetch_marketing_touch_plans(acc)
        await claim.report_marketing_touch_action(acc, "camp-1")

        assert seen == [
            ("GET", settings.ZCODE_MARKETING_TOUCH_URL, "en-US"),
            ("POST", settings.ZCODE_MARKETING_TOUCH_ACTION_URL, "en-US"),
        ]
