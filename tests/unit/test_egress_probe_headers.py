"""egress 探针头版本锚定回归（2.7.92 review 收尾）。

探针经账号真实 JWT 打 settings.UPSTREAM["zai"]（Plan 通道），UA 必须锚
messages 链版本真相源 constants.client_app_version()——原模块级
_PROBE_HEADERS 钉 ZCode/3.17.2 字面量，全仓抬 4.1.2 后成为向 Plan 端点
自报旧版本的唯一残留点（2.7.85 版本头单一真相源纪律，2.7.92 删除该常量）。
本测试锁「动态性」：set_active_version 变更后探针头必须跟随，
防止再次有人钉死字面量。
"""

from __future__ import annotations

from app import constants
from app.egress_pool import _probe_headers


def test_probe_headers_follow_client_version():
    orig = constants.CLIENT_APP_VERSION
    try:
        constants.set_active_version("4.1.2")
        assert _probe_headers()["User-Agent"] == "ZCode/4.1.2"
        assert _probe_headers()["Content-Type"] == "application/json"
        # 动态性：版本头变更后探针头必须同步（钉死字面量即在此翻红）
        constants.set_active_version("4.0.9")
        assert _probe_headers()["User-Agent"] == "ZCode/4.0.9"
    finally:
        constants.set_active_version(orig)
