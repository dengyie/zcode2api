"""领取窗口调度（2.7.10）：北京时间小时窗口 + store 解析。

上游套餐按天投放（用户侧实证：每天 19:00 放量）。窗口必须锚定**北京时钟**
（host 换成 UTC 也不漂），中国无夏令时，`gmtime(t + 8*3600)` 即精确。
"""

from __future__ import annotations

import calendar

import pytest

from app import settings
from app.claim import ClaimRoundManager
from app.store import Store


def _utc(*args) -> float:
    """UTC 元组 → epoch（窗口数学全部用显式 UTC 时刻锚定北京时间）。"""
    return calendar.timegm(args)


class TestWindowMath:
    # UTC 时刻 → 北京 = UTC+8：11:00 UTC = 北京 19:00，10:00 = 18:00，12:00 = 20:00，15:00 = 23:00
    BJ_19 = _utc(2026, 11, 3, 11, 0, 0)
    BJ_18 = _utc(2026, 11, 3, 10, 0, 0)
    BJ_20 = _utc(2026, 11, 3, 12, 0, 0)
    BJ_23 = _utc(2026, 11, 3, 15, 0, 0)

    def test_beijing_hour_frac_anchored_to_utc8(self):
        assert ClaimRoundManager._beijing_hour_frac(self.BJ_20) == 20.0
        assert ClaimRoundManager._beijing_hour_frac(self.BJ_19) == 19.0
        # 23:30 UTC → 北京次日 07:30（跨天不漂）
        assert ClaimRoundManager._beijing_hour_frac(_utc(2026, 11, 3, 23, 30, 0)) == pytest.approx(7.5)

    def test_in_window(self):
        assert ClaimRoundManager._in_window([19], self.BJ_19) is True
        assert ClaimRoundManager._in_window([], self.BJ_20) is True  # 空窗口 = 全天
        assert ClaimRoundManager._in_window([19], self.BJ_18) is False  # 北京 18:00
        assert ClaimRoundManager._in_window([19, 20, 21], self.BJ_20) is True

    def test_seconds_until_window(self):
        assert ClaimRoundManager._seconds_until_window([19], self.BJ_18) == pytest.approx(3600.0)  # 18→19 整 1h
        assert ClaimRoundManager._seconds_until_window([19], self.BJ_19) == 0.0  # 窗口内
        assert ClaimRoundManager._seconds_until_window([19], self.BJ_23) == pytest.approx(20 * 3600.0)  # 今天已过 → 明天 19:00
        # 多窗口取最近：北京 20:00、窗口 [21,19] → 距 21:00 整 1h
        assert ClaimRoundManager._seconds_until_window([21, 19], self.BJ_20) == pytest.approx(3600.0)

    def test_next_wait(self):
        assert ClaimRoundManager._next_wait(0, [19], self.BJ_20) == 30.0  # 关闭态回看
        assert ClaimRoundManager._next_wait(1800, [], self.BJ_20) == 1800.0  # 无窗口 = 纯节拍
        assert ClaimRoundManager._next_wait(1800, [19], self.BJ_19) == 1800.0  # 窗口内 = 节拍
        # 窗口远（北京 10:00 → 19:00 还有 9h）：封顶 30min 回看设置
        bj_10 = _utc(2026, 11, 3, 2, 0, 0)
        assert ClaimRoundManager._next_wait(1800, [19], bj_10) == 1800.0
        # 窗口近（北京 18:50）：准时醒来，不空转
        bj_1850 = _utc(2026, 11, 3, 10, 50, 0)
        assert ClaimRoundManager._next_wait(1800, [19], bj_1850) == pytest.approx(600.0)
        # 下限 30s（北京 18:59:50）：避免整点边界忙转
        bj_185950 = _utc(2026, 11, 3, 10, 59, 50)
        assert ClaimRoundManager._next_wait(1800, [19], bj_185950) == 30.0


PROD_HOURS = [0, 7, 8, 19, 20, 21, 22, 23]  # 现网窗口（12-05 实读 accounts.db meta）


def _bj(month, day, hour, minute=0, second=0) -> float:
    """北京时间时刻 → epoch（UTC = 北京 - 8h）。"""
    return _utc(2026, month, day, hour - 8, minute, second)


class TestHourAlignment:
    """整点对齐（2026-12-05）：连续窗口小时的下一轮落在下一个整点，不随轮时长漂移。"""

    def test_consecutive_window_hours_align_to_top(self):
        # 19:00 轮 3 分钟跑完 → 20:00 整点开下一轮（旧行为 20:03）
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 20, 3)) == pytest.approx(3420.0)
        # 11-27 实测一轮 39 分钟：旧行为 20 点轮晚到 :39
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 19, 39)) == pytest.approx(1260.0)

    def test_midnight_rollover_aligns(self):
        # 北京 23:05，下一小时 0 也在窗口 → 对齐 00:00
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 23, 5)) == pytest.approx(3300.0)

    def test_next_hour_outside_window_keeps_interval(self):
        # 下一小时不是窗口小时：保持 interval（醒来后由窗口外分支重新对准下一个窗口）
        assert ClaimRoundManager._next_wait(3600, [19, 20], _bj(11, 3, 20, 3)) == 3600.0
        assert ClaimRoundManager._next_wait(3600, [7, 19], _bj(11, 3, 7, 3)) == 3600.0

    def test_interval_above_one_hour_not_aligned(self):
        assert ClaimRoundManager._next_wait(7200, PROD_HOURS, _bj(11, 3, 20, 3)) == 7200.0

    def test_sub_hour_interval_still_divides_hour(self):
        # 1800s 节拍：20:33 轮结束 → 27 分钟后 21:00（而非 21:03），每小时仍是两轮
        assert ClaimRoundManager._next_wait(1800, PROD_HOURS, _bj(11, 3, 20, 33)) == pytest.approx(1620.0)

    def test_fraction_before_top_of_hour_never_spins(self):
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 20, 59, 59)) == pytest.approx(1.0)


class TestBurstParams:
    def test_normalization(self):
        params = ClaimRoundManager._burst_params
        assert params(0, 99999) == (0, 0)  # 0 = 关闭
        assert params(-5, 0) == (0, 0)
        assert params(300, 1800) == (300, 1800)
        assert params(5, 1800) == (60, 1800)  # 下限 60s：防误配成高频自旋（touch 429）
        assert params(300, 100) == (300, 300)  # 窗口 ≥ 间隔
        assert params(300, 99999) == (300, 3600)  # 窗口 ≤ 1h

    def test_defaults_from_settings(self, monkeypatch):
        monkeypatch.setattr(settings, "CLAIM_BURST_INTERVAL", 300)
        monkeypatch.setattr(settings, "CLAIM_BURST_WINDOW", 900)
        assert ClaimRoundManager._burst_params(None, None) == (300, 900)

    def test_grid(self):
        nxt = ClaimRoundManager._next_burst_wait
        assert nxt(0, 300, 1800) == 300  # 整点瞬间 → :05
        assert nxt(1, 300, 1800) == pytest.approx(299)
        assert nxt(299.5, 300, 1800) == pytest.approx(300.5)  # 网格点后 0.5s 内算「已在格上」
        assert nxt(300, 300, 1800) == 300
        assert nxt(1680, 300, 1800) == pytest.approx(120)  # :28 → :30
        assert nxt(1800, 300, 1800) is None  # 出窗
        assert nxt(1801, 300, 1800) is None
        assert nxt(100, 0, 1800) is None  # 关闭
        assert nxt(650, 300, 1000) == pytest.approx(250)  # 窗口 1000：:900 仍算窗内
        assert nxt(950, 300, 1000) is None  # 下一格 :1200 出窗 → 不排


class TestBurstSchedule:
    """放量窗口加密复查：只对放量整点 19 点生效（现网窗口含 0/7/8/20-23 跟补时段）。"""
    BURST = {"burst_interval": 300, "burst_window": 1800, "burst_hours": [19]}

    def test_grid_rounds_in_burst_hour(self):
        # 19:00 轮 3 分钟跑完 → :05 复查，而不是等 20:00
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 19, 3), **self.BURST) == pytest.approx(120.0)
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 19, 12), **self.BURST) == pytest.approx(180.0)

    def test_long_round_skips_missed_grid_and_exits_window(self):
        # 轮拖到 19:31 才结束：已出加密窗口 → 对齐 20:00（不补跑错过的网格点）
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 19, 31), **self.BURST) == pytest.approx(1740.0)

    def test_other_window_hours_stay_hourly(self):
        # 20 点同为窗口小时但不在加密小时：只有整点对齐，无加密
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 20, 3), **self.BURST) == pytest.approx(3420.0)

    def test_burst_off_keeps_hourly_cadence(self):
        wait = ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 19, 3),
                                            burst_interval=0, burst_window=1800, burst_hours=[19])
        assert wait == pytest.approx(3420.0)

    def test_out_of_window_wait_unchanged(self):
        # 18:50 → 准点 19:00 醒（加密不改变窗口外行为）
        assert ClaimRoundManager._next_wait(3600, PROD_HOURS, _bj(11, 3, 18, 50), **self.BURST) == pytest.approx(600.0)

    def test_burst_hours_resolution(self, monkeypatch):
        hours = ClaimRoundManager._burst_hours
        assert hours([19], burst_interval=0) == set()  # 加密关闭 = 空集
        monkeypatch.setattr(settings, "CLAIM_BURST_HOURS", "")
        assert hours([0, 7, 19], burst_interval=300) == {0, 7, 19}  # 未配置：跟随窗口小时
        assert hours([], burst_interval=300) == {19}  # 全天模式：缺省 19 点
        monkeypatch.setattr(settings, "CLAIM_BURST_HOURS", "19，20,abc")  # 显式配置优先，脏值跳过
        assert hours([0, 7, 19], burst_interval=300) == {19, 20}
        assert hours([], burst_interval=300, burst_hours=[7]) == {7}


class TestAllDayMode:
    """全天模式（窗口为空）：未开加密时保持原节拍；开加密只在加密小时前对齐整点。"""

    def test_no_burst_keeps_plain_cadence(self):
        assert ClaimRoundManager._next_wait(3600, [], _bj(11, 3, 20, 3)) == 3600.0
        assert ClaimRoundManager._next_wait(3600, [], _bj(11, 3, 18, 10)) == 3600.0

    def test_burst_hour_gets_top_of_hour_alignment(self):
        # 18:10 轮结束 → 19:00 整点（而非 19:10，错过放量整点 10 分钟）
        assert ClaimRoundManager._next_wait(3600, [], _bj(11, 3, 18, 10), burst_interval=300) == pytest.approx(3000.0)
        # 非加密小时前不对齐
        assert ClaimRoundManager._next_wait(3600, [], _bj(11, 3, 20, 3), burst_interval=300) == 3600.0
        # 加密小时内按网格
        assert ClaimRoundManager._next_wait(3600, [], _bj(11, 3, 19, 3), burst_interval=300) == pytest.approx(120.0)


class TestBurstLoop:
    """_loop 级虚拟时钟推演：从 18:30 起跑，加密小时内按网格加跑，出窗后回整点节拍。"""

    async def _simulate(self, monkeypatch, *, burst_interval: int, round_seconds: int = 180) -> list[str]:
        import asyncio
        import time as time_mod
        import types

        import app.claim as claim_module
        from app.store import store

        clock = types.SimpleNamespace(t=float(_bj(11, 3, 18, 30)))
        rounds: list[str] = []
        end = _bj(11, 3, 20, 30)

        class _Time:
            def __getattr__(self, name):
                return getattr(time_mod, name)

            def time(self):
                return clock.t

        manager = ClaimRoundManager()

        class _Asyncio:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            async def wait_for(self, aw, timeout):
                aw.close()
                clock.t += timeout
                if clock.t >= end:
                    manager._stop.set()
                raise TimeoutError

        async def _fake_round():
            rounds.append(time_mod.strftime("%H:%M:%S", time_mod.gmtime(round(clock.t) + 8 * 3600)))
            clock.t += round_seconds

        monkeypatch.setattr(claim_module, "time", _Time())
        monkeypatch.setattr(claim_module, "asyncio", _Asyncio())
        monkeypatch.setattr(store, "claim_round_interval", lambda: 3600)
        monkeypatch.setattr(store, "claim_round_hours", lambda: PROD_HOURS)
        monkeypatch.setattr(settings, "CLAIM_BURST_INTERVAL", burst_interval)
        monkeypatch.setattr(settings, "CLAIM_BURST_WINDOW", 1800)
        monkeypatch.setattr(settings, "CLAIM_BURST_HOURS", "19")
        monkeypatch.setattr(manager, "_round", _fake_round)
        await manager._loop()
        return rounds

    async def test_with_burst(self, fresh_app, monkeypatch):
        rounds = await self._simulate(monkeypatch, burst_interval=300)
        assert rounds == ["19:00:00", "19:05:00", "19:10:00", "19:15:00",
                          "19:20:00", "19:25:00", "19:30:00", "20:00:00"]

    async def test_without_burst(self, fresh_app, monkeypatch):
        rounds = await self._simulate(monkeypatch, burst_interval=0)
        assert rounds == ["19:00:00", "20:00:00"]  # 缺省关：保持「领取轮 3600s」已拍板节奏


class TestStoreParsing:
    def test_default_from_settings(self, fresh_app):
        assert fresh_app.claim_round_hours() == [19]  # settings.CLAIM_ROUND_HOURS 默认 "19"

    def test_full_day_forms(self, fresh_app):
        for raw in ("", "*"):
            fresh_app.set_setting("claim_round_hours", raw)
            assert fresh_app.claim_round_hours() == []

    def test_parse_and_normalize(self, fresh_app):
        fresh_app.set_setting("claim_round_hours", "21, 19，23")  # 半/全角逗号 + 空格
        assert fresh_app.claim_round_hours() == [19, 21, 23]

    def test_dirty_and_out_of_range_skipped(self, fresh_app):
        fresh_app.set_setting("claim_round_hours", "19, abc, 25, -1, 7")
        assert fresh_app.claim_round_hours() == [7, 19]

    def test_env_override_for_fresh_store(self, fresh_app, monkeypatch):
        monkeypatch.setattr(settings, "CLAIM_ROUND_HOURS", "8,22")
        assert Store().claim_round_hours() == [8, 22]


class TestShouldRun:
    """_loop 门控的组合语义（review：门控表达式此前内联不可测）。"""

    def test_disabled_interval_never_runs(self):
        noon = _utc(2026, 11, 3, 11, 0, 0)  # 北京 19:00
        for hours in ([], [19], [1]):
            assert ClaimRoundManager._should_run(0, hours, noon) is False

    def test_runs_only_inside_window(self):
        assert ClaimRoundManager._should_run(1800, [19], TestWindowMath.BJ_19) is True
        assert ClaimRoundManager._should_run(1800, [19], TestWindowMath.BJ_18) is False
        assert ClaimRoundManager._should_run(1800, [19, 20, 21], TestWindowMath.BJ_20) is True

    def test_no_window_runs_always_when_enabled(self):
        assert ClaimRoundManager._should_run(1800, [], TestWindowMath.BJ_18) is True


class TestDirtyHoursFallback:
    """全脏值配置回落默认（review P3：坏配置不得静默升级成「全天轮询」）。"""

    def test_all_dirty_falls_back_to_default(self, fresh_app):
        fresh_app.set_setting("claim_round_hours", "abc")
        assert fresh_app.claim_round_hours() == [19]  # settings.CLAIM_ROUND_HOURS 默认 "19"

    def test_mixed_still_keeps_valid_tokens(self, fresh_app):
        fresh_app.set_setting("claim_round_hours", "19, abc, 25, -1, 7")
        assert fresh_app.claim_round_hours() == [7, 19]

    def test_explicit_empty_is_full_day_not_fallback(self, fresh_app):
        """显式空/* = 用户主动全天，不走回落。"""
        for raw in ("", "*"):
            fresh_app.set_setting("claim_round_hours", raw)
            assert fresh_app.claim_round_hours() == []

    def test_dirty_default_env_falls_to_full_day(self, fresh_app, monkeypatch):
        """默认值本身也坏（env 笔误）：回落解析结果 [] = 全天，且有日志可查。"""
        monkeypatch.setattr(settings, "CLAIM_ROUND_HOURS", "xyz")
        fresh_app.set_setting("claim_round_hours", "abc")
        assert fresh_app.claim_round_hours() == []
