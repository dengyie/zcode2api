"""ZCode 官方版本自动感知与同步管理器（Dynamic Version Tracker）。

数据源：官方原生 Electron 更新清单接口（GET /api/v1/releases/electron/manifest）。
实证（2026-11-03 官方桌面端逆向）：
- 官方桌面端检查更新直连此端点；
- 返回 YAML 格式，包含最新版本（version）、发布日期（releaseDate）、
  官方原生 Markdown 更新日志（releaseNotes，含中英文双语）；
- 免鉴权公开只读端点。

工作机制：
- 启动时恢复历史缓存的最新版本（若开启自动同步，立即对齐伪装指纹）；
- 异步向上游拉取最新 electron manifest；
- 若 upstream version > 当前本地 version，且开启 auto_sync：
  动态调用 constants.set_active_version 对齐指纹，落库并记录日志；
  但绝不越过 constants.PROMPT_ALIGNED_VERSION（system 正文所属版本）——
  头比正文新会触发上游 405/3012，新版本只记录并告警「需移植提示词」；
- 定时轮询（默认每 12 小时），并在管理后台提供手动触发检查与日志展示。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass

import httpx
import yaml

from . import constants, logs, settings
from .constants import is_newer_version


def _billing_pinned() -> bool:
    """billing 版本是否被 env 钉死（kill-switch：官方新版 billing 链劣化时
    设 ZCODE_BILLING_APP_VERSION 止血，设了即不自动跟随）。"""
    return bool(
        str(os.getenv("ZCODE_BILLING_APP_VERSION", "") or "").strip().lstrip("vV").strip()
    )


def _is_stable_version(ver: str) -> bool:
    """过滤预发布版（3.19.0-beta.1 等）。parse_semver 纯数字提取会让
    '3.19.0-beta.1' 解析成 (3,19,0,1) > (3,19,0)，billing 是唯一无正文锁
    链路，manifest 若某天推 beta 会直接穿透——只跟随 stable 形态。"""
    return "-" not in str(ver or "") and "+" not in str(ver or "")


_PROBE_STATE = {"transient": False}


def _is_transient_probe_error(err: BaseException) -> bool:
    """判定 billing 探针异常是否属于瞬态网络/出口故障而非上游拒绝。

    2026-12-04 根修：_billing_request 把 httpx.ConnectError 包装成
    ClaimError("上游网络错误: All connection attempts failed", egress_failure=True)，
    原实现只检查 `"ConnectError" in str(err)` 会漏判并把出口断联误当「上游拒绝」
    把 BILLING_APP_VERSION 回滚到 3.18.2。
    """
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if getattr(cur, "egress_failure", False) or isinstance(cur, httpx.TransportError):
            return True
        low = str(cur).lower()
        if any(marker in low for marker in (
            "connecterror",
            "timed out",
            "timeout",
            "readerror",
            "all connection attempts failed",
            "connection refused",
            "proxyerror",
        )):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def _billing_probe_ok() -> bool:
    """billing 跟版后的实弹验证（2026-11-21）：抬版本后打一次真实
    billing/preview 全链（激活上报 + preview + marketing/touch），不抛
    ClaimError 即通过——探针失败说明新版 billing 链劣化（1004/405/风控
    形态），调用方立即回滚基线并告警。

    网络瞬态（egress_failure/TransportError/连接超时）不算上游拒绝——
    只对「上游明确拒绝」回滚，避免出口抖动误杀跟版；且瞬态通过不落库
    验证版，待真实探针通过后再固化。探针号取 active 且 allows_billing 的
    第一个号；无号可探 = 视为通过（没有实弹面就不阻塞跟版）。
    """
    from .claim import preview_plans
    from .models import Status
    from .store import store

    _PROBE_STATE["transient"] = False
    candidate = None
    for items in store._accounts.values():
        # 只取本组最早创建的合格号：min O(n) 替代全量 sorted O(n log n)
        best = min(
            (a for a in items if a.status == Status.ACTIVE and a.allows_billing()),
            key=lambda x: x.created_at,
            default=None,
        )
        if best and (candidate is None or best.created_at < candidate.created_at):
            candidate = best
    if candidate is None:
        logs.info("version", "billing 跟版探针跳过：无 active 可用号（视为通过）")
        return True
    try:
        await preview_plans(candidate)
        return True
    except Exception as err:  # noqa: BLE001
        msg = str(err)
        transient = _is_transient_probe_error(err)
        _PROBE_STATE["transient"] = transient
        logs.warn("version",
                  f"billing 跟版探针 v{constants.BILLING_APP_VERSION} 失败"
                  f"（{'瞬态网络' if transient else '上游拒绝'}）: {msg[:120]}")
        return transient


@dataclass
class VersionInfo:
    version: str
    release_date: str = ""
    release_name: str = ""
    release_notes: str = ""
    checked_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> VersionInfo:
        return cls(
            version=str(data.get("version") or ""),
            release_date=str(data.get("release_date") or ""),
            release_name=str(data.get("release_name") or ""),
            release_notes=str(data.get("release_notes") or ""),
            checked_at=float(data.get("checked_at") or 0.0),
        )


def parse_manifest(text: str) -> VersionInfo | None:
    """解析官方 electron manifest (YAML) 内容。"""
    if not text or not text.strip():
        return None
    try:
        data = yaml.safe_load(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    ver_raw = data.get("version")
    ver = str(ver_raw or "").strip().lstrip("vV").strip()
    if not ver:
        return None
    # YAML 1.1 陷阱：`version: 3.10` 会被 safe_load 解析成 float 3.1，str() 后
    # 版本号被截断（3.10 → "3.1"，比较时 (3,1) < (3,17,1) 永远判旧）。解析结果
    # 非字符串时回退用正则从原始文本提取字面量（2026-11-04 review 实证）。
    if not isinstance(ver_raw, str):
        m = re.search(r"^version:\s*['\"]?([0-9A-Za-z.\-+]+)", text, re.MULTILINE)
        if m:
            ver = m.group(1).strip().lstrip("vV").strip()
    # 规范化单点收口（2.7.93 P3）：官方 X-ZCode-App-Version 为纯数字形态，
    # "v" 前缀若穿透到 billing 直赋链路会让 UA 变 "ZCode/v4.x"（指纹漂移，
    # messages 链 set_active_version 同款防线）。此处保证 VersionInfo.version
    # 恒为纯数字形态，恢复链路读 store 的旧值仍二次防御（见 init_from_store）。

    release_date = str(data.get("releaseDate") or "").strip()
    release_name = str(data.get("releaseName") or f"Release v{ver}").strip()

    # 优先抽取中文更新日志，其次 fallback 主 releaseNotes 或英文
    locales = data.get("releaseNotesByLocale") or {}
    notes = ""
    if isinstance(locales, dict):
        zh = locales.get("zh-CN") or {}
        if isinstance(zh, dict) and zh.get("markdown"):
            notes = str(zh["markdown"]).strip()
        elif isinstance(zh, str):
            notes = zh.strip()

    if not notes:
        rn = data.get("releaseNotes")
        if isinstance(rn, str) and rn.strip():
            notes = rn.strip()

    if not notes and isinstance(locales, dict):
        en = locales.get("en-US") or {}
        if isinstance(en, dict) and en.get("markdown"):
            notes = str(en["markdown"]).strip()

    return VersionInfo(
        version=ver,
        release_date=release_date,
        release_name=release_name,
        release_notes=notes,
        checked_at=time.time(),
    )


class VersionTracker:
    # 结果新鲜窗口（秒）：窗口内复用上次核验结果，避免领套餐前置核验、
    # 后台 12h 轮、管理后台手动核验三个触发源并发时重复打上游
    _FRESH_WINDOW = 300

    def __init__(self) -> None:
        self.latest_info: VersionInfo | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._last_result: dict | None = None
        self._last_checked: float = 0.0
        self._billing_unverified_prev: str | None = None

    def init_from_store(self) -> None:
        """启动阶段从 store 恢复之前探测到的最新版本。"""
        from .store import store

        stored_ver = str(store.get_setting("zcode_latest_version", "") or "").strip()
        raw_info = str(store.get_setting("zcode_latest_info", "") or "").strip()
        if raw_info:
            try:
                self.latest_info = VersionInfo.from_dict(json.loads(raw_info))
            except Exception:
                pass

        auto_sync = store.get_setting(
            "auto_sync_client_version", str(settings.AUTO_SYNC_CLIENT_VERSION).lower()
        ) == "true"
        aligned = constants.PROMPT_ALIGNED_VERSION

        # 恢复缓存同样受正文锁约束：缓存里比提示词新的版本不能直接顶上去
        if auto_sync and stored_ver and is_newer_version(stored_ver, constants.CLIENT_APP_VERSION):
            if is_newer_version(stored_ver, aligned):
                logs.warn(
                    "version",
                    f"缓存版本 v{stored_ver} 新于提示词对齐版本 v{aligned}，暂不恢复；"
                    "需先移植 prompt.mjs 文本并抬高 PROMPT_ALIGNED_VERSION",
                )
            else:
                constants.set_active_version(stored_ver)
                logs.info("version", f"恢复已同步的 ZCode 官方版本: v{stored_ver}")
        # billing/claim 链版本恢复只认「探针验证过」的版本（2.7.93 P2 根修）：
        # zcode_billing_active_version 仅在跟版探针通过后落库，重启恢复的是最后
        # 一个被上游实弹接受的版本；zcode_latest_version 只是官方发版事实记录，
        # 探针拒绝的坏版本若从这里恢复 = 无探针复活 + 永不重探（has_new 恒
        # False）。未验证的 latest 新于当前基线时只留痕，等轮询探针裁决。
        # ZCODE_BILLING_APP_VERSION env 钉值时接管（kill-switch，不恢复）。
        if not _billing_pinned():
            active_ver = str(
                store.get_setting("zcode_billing_active_version", "") or ""
            ).strip().lstrip("vV").strip()
            if (active_ver
                    and is_newer_version(active_ver, constants.BILLING_APP_VERSION)
                    and _is_stable_version(active_ver)):
                constants.BILLING_APP_VERSION = active_ver
                logs.info(
                    "version",
                    f"恢复 billing/claim 链验证版本: v{active_ver}（探针通过后落库）",
                )
            elif stored_ver and is_newer_version(stored_ver, constants.BILLING_APP_VERSION) \
                    and _is_stable_version(stored_ver):
                logs.info(
                    "version",
                    f"缓存官方最新版 v{stored_ver} 尚无探针验证记录，暂不顶 billing 版本"
                    f"（当前 v{constants.BILLING_APP_VERSION}，待轮询探针裁决）",
                )

    async def fetch_remote_manifest(self) -> VersionInfo | None:
        """向上游请求最新 manifest。

        trust_env=False 直连 + 官方同形 UA（2.7.16 review 修复）：自定义 UA
        （原 ZCode-Hub-Tracker）等于向上游 WAF 自报非官方代理身份；且 hub 进程
        env 代理（127.0.0.1:10822）2026-11-04 实测完全超时（15s HTTP 000），
        直连才是可用出口——与 claim/billing 链路同出口策略。
        """
        url = settings.ZCODE_MANIFEST_URL
        try:
            async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
                res = await client.request(
                    "GET",
                    url,
                    headers={
                        # UA 锚 billing 版本（2026-11-21 claim 链一致性迭代）：
                        # 官方客户端查更新上报的是「自己当前版本」，而跟随
                        # 逻辑让 BILLING_APP_VERSION 恒 = 官方最新版——比
                        # messages 钉版 3.17.2（落后 2 版仍在查更新）更贴近
                        # 真实桌面端形状。settings.USER_AGENT 挂 messages 链，
                        # 不改；此处直拼 constants 值。
                        "User-Agent": f"ZCode/{constants.BILLING_APP_VERSION}",
                        "Accept": "application/x-yaml,text/yaml,text/plain,*/*",
                    },
                )
                if res.status_code != 200:
                    logs.warn("version", f"查询官方版本 manifest 失败: HTTP {res.status_code}")
                    return None
                return parse_manifest(res.text)
        except Exception as err:
            logs.warn("version", f"查询官方版本 manifest 异常: {err}")
            return None

    def _fresh_result(self) -> dict | None:
        """新鲜窗口内的缓存结果；过期/从未核验返回 None。"""
        if self._last_result and time.time() - self._last_checked < self._FRESH_WINDOW:
            return self._last_result
        return None

    async def check_and_sync(self, *, force: bool = False) -> dict:
        """执行一次版本探测与同步。

        force=False 默认带新鲜度防抖（_FRESH_WINDOW 内直接复用上次结果）；
        force=True 跳过缓存强制拉取（管理后台「立即核验」语义）。并发调用
        由 asyncio.Lock 串行化，锁内二次校验新鲜度（double-checked）。
        """
        if not force:
            cached = self._fresh_result()
            if cached is not None:
                return cached
        async with self._lock:
            if not force:
                cached = self._fresh_result()
                if cached is not None:
                    return cached
            result = await self._check_once()
            if result.get("ok"):
                self._last_result = result
                self._last_checked = time.time()
            return result

    async def _check_once(self) -> dict:
        """真正的探测与同步（调用方须持锁）。"""
        from .store import store

        info = await self.fetch_remote_manifest()
        if not info:
            current_ver = constants.CLIENT_APP_VERSION
            latest_ver = self.latest_info.version if self.latest_info else current_ver
            return {
                "ok": False,
                "current_version": current_ver,
                "billing_version": constants.BILLING_APP_VERSION,
                "latest_version": latest_ver,
                "has_update": is_newer_version(latest_ver, current_ver),
                "updated": False,
                "billing_updated": False,
                "messages_updated": False,
                "prompt_aligned_version": constants.PROMPT_ALIGNED_VERSION,
                "prompt_port_required": is_newer_version(
                    latest_ver, constants.PROMPT_ALIGNED_VERSION
                ),
                "release_date": self.latest_info.release_date if self.latest_info else "",
                "release_name": self.latest_info.release_name if self.latest_info else "",
                "release_notes": self.latest_info.release_notes if self.latest_info else "",
                "checked_at": self.latest_info.checked_at if self.latest_info else 0.0,
            }

        self.latest_info = info
        store.set_setting("zcode_latest_version", info.version)
        store.set_setting("zcode_latest_info", json.dumps(info.to_dict(), ensure_ascii=False))

        current_ver = constants.CLIENT_APP_VERSION
        aligned = constants.PROMPT_ALIGNED_VERSION
        auto_sync = store.get_setting(
            "auto_sync_client_version", str(settings.AUTO_SYNC_CLIENT_VERSION).lower()
        ) == "true"
        has_new = is_newer_version(info.version, current_ver)
        # 正文锁：新版本头必须配新版本 system 文本，否则 405/3012。
        # 文本尚未移植 → 只记录，不自动对齐（宁可滞后，不可错版）。
        prompt_port_required = is_newer_version(info.version, aligned)
        # billing 版本独立跟随（2026-11-21 用户定案）：claim/preview/激活/touch
        # 全链无 system 正文锁，且上游按版本分流活动投放（<3.18.2 零投放，
        # WEEKEND BUILD wk-1120 二分实锤）——claim 有效性优先级高于 messages，
        # 官方一发版无条件跟进，不等 prompt.mjs 移植。env 钉值（kill-switch）
        # 或预发布版（beta/rc，防 parse_semver 纯数字提取穿透）不跟随。
        billing_updated = False
        billing_followable = not _billing_pinned() and _is_stable_version(info.version)
        messages_updated = False
        # updated = 任一链实际变更（messages 对齐或 billing 跟随探针通过）
        updated = False
        if billing_followable and is_newer_version(info.version, constants.BILLING_APP_VERSION):
            prev_billing = constants.BILLING_APP_VERSION
            constants.BILLING_APP_VERSION = info.version
            billing_updated = True
            logs.ok(
                "version",
                f"billing/claim 链版本自动跟随官方发版: v{prev_billing}"
                f" → v{info.version}（无正文锁，claim 有效性优先）",
            )
            # 实弹验证回路（2026-11-21）：跟版后立即探针，上游拒绝即回滚基线
            # ——kill-switch 的人工止血自动化，坏版本不会静默撑到领取全灭。
            _PROBE_STATE["transient"] = False
            if not await _billing_probe_ok():
                constants.BILLING_APP_VERSION = prev_billing
                billing_updated = False
                self._billing_unverified_prev = None
                logs.warn(
                    "version",
                    f"<!> billing 跟版探针拒绝 v{info.version}，已回滚基线 v{prev_billing}"
                    "（人工介入：核对上游 billing 链变化，或 env "
                    "ZCODE_BILLING_APP_VERSION 钉其他版本）",
                )
            elif not _PROBE_STATE["transient"]:
                # 探针实际通过（非网络瞬态跳过）才落库「验证版」（2.7.93 P2 根修）
                store.set_setting("zcode_billing_active_version", info.version)
                self._billing_unverified_prev = None
            else:
                # 瞬态放行未落库：记录回滚基线，下轮同版复核后再持久化或回滚
                self._billing_unverified_prev = prev_billing
            updated = billing_updated
        elif (billing_followable
              and info.version == constants.BILLING_APP_VERSION
              and self._billing_unverified_prev is not None):
            _PROBE_STATE["transient"] = False
            if not await _billing_probe_ok():
                rollback_ver = self._billing_unverified_prev
                constants.BILLING_APP_VERSION = rollback_ver
                self._billing_unverified_prev = None
                logs.warn(
                    "version",
                    f"<!> billing 跟版延迟探针拒绝 v{info.version}，已回滚基线 v{rollback_ver}"
                    "（人工介入：核对上游 billing 链变化，或 env "
                    "ZCODE_BILLING_APP_VERSION 钉其他版本）",
                )
            elif not _PROBE_STATE["transient"]:
                store.set_setting("zcode_billing_active_version", info.version)
                self._billing_unverified_prev = None
                logs.ok("version", f"billing/claim 链版本 v{info.version} 延迟实弹探针通过，已固化")
        if has_new:
            if prompt_port_required:
                logs.warn(
                    "version",
                    f"检测到 ZCode 官方发版 {info.version}（当前 {current_ver}），"
                    f"但新于提示词对齐版本 v{aligned}：版本头与 system 正文错版会触发 "
                    "405/3012，已拒绝自动对齐；升级前先移植 prompt.mjs 文本并抬高 "
                    "PROMPT_ALIGNED_VERSION",
                )
            elif auto_sync:
                constants.set_active_version(info.version)
                messages_updated = True
                updated = True
                logs.ok("version", f"检测到 ZCode 官方发版 {info.version}（当前 {current_ver}），已自动对齐伪装指纹")
            else:
                logs.info("version", f"检测到 ZCode 官方新版 {info.version}（当前 {current_ver}，未开启自动对齐）")
        else:
            logs.info("version", f"ZCode 官方版本核验: 当前 v{current_ver}，最新 v{info.version}（已是对齐状态）")

        return {
            "ok": True,
            "current_version": constants.CLIENT_APP_VERSION,
            "billing_version": constants.BILLING_APP_VERSION,
            "billing_updated": billing_updated,
            "billing_followable": billing_followable,
            "messages_updated": messages_updated,
            "latest_version": info.version,
            "has_update": has_new,
            "updated": updated,
            "prompt_aligned_version": aligned,
            "prompt_port_required": prompt_port_required,
            "release_date": info.release_date,
            "release_name": info.release_name,
            "release_notes": info.release_notes,
            "checked_at": info.checked_at,
        }

    async def _loop(self) -> None:
        # 启动后先等待 5 秒，避开其他模块初始启动流量
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=5)
            return
        except TimeoutError:
            pass

        while not self._stop.is_set():
            # 常驻任务必须自兜：单次探测异常（SQLite 抖动/持久化失败等）不得
            # 杀死轮询协程，否则自动感知静默失效直到重启（对齐 claim/quota 轮）
            try:
                await self.check_and_sync()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                logs.err("version", f"版本检测循环异常（下轮自动重试）: {err}")
            interval = max(60, settings.VERSION_CHECK_INTERVAL)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
                return
            except TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None


version_tracker = VersionTracker()
