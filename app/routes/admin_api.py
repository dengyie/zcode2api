"""后台管理 API：/admin/api/*（账号池、设置、用量监控）。"""

from __future__ import annotations

import asyncio
import time
import uuid

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .. import egress, logs, reqlog, settings
from ..auth_admin import verify_admin_key
from ..captcha import CaptchaSolveError
from ..claim import (
    AUTH_EXPIRED_MESSAGE,
    ClaimError,
    account_claim_lock,
    auto_claim_all_plans,
    billing_block_reason,
    claim_with_captcha,
    claim_with_egress_retry,
    preview_plans,
    report_activation_events,
)
from ..models import PROVIDERS, Status
from ..oauth import ZaiAuthFlow
from ..quota import fetch_coding_limits, fetch_quota, refresh_accounts
from ..store import store

# 2.7.80：do_claim 从裸 claim 切到带出口换绑的 wrapper，但保留别名——
# 集成测试与运维脚本 monkeypatch admin_api.do_claim 做门控探针，改名会炸测试。
do_claim = claim_with_egress_retry

router = APIRouter(prefix="/admin/api", dependencies=[Depends(verify_admin_key)])


# ── 鉴权探针 ─────────────────────────────────────────────────────────────────
@router.get("/verify")
async def verify():
    return {"status": "ok"}


# ── 账号列表 + 概览统计 ──────────────────────────────────────────────────────
@router.get("/accounts")
async def list_accounts():
    from .gateway import key_no_balance_remaining

    now = time.time()
    accounts = [a.public_view() for a in store.list_accounts()]
    # Key 通道 1113 无余额冷却剩余秒数（>0 = 回退渠道对该号不可用；永久态按
    # KEY_NO_BALANCE_COOLDOWN 有界重探）。全池都在冷却时 Plan 硬故障即无兜底。
    no_balance = {a.id: key_no_balance_remaining(a.id, now) for a in store.list_accounts()}
    for a in accounts:
        a["key_no_balance_remaining_s"] = no_balance.get(a["id"], 0)
    stats = {"total": len(accounts), "active": 0, "exhausted": 0,
             "cooling": 0, "invalid": 0, "disabled": 0,
             "calls": 0, "fail": 0}
    for a in accounts:
        st = a["status"]
        if st in stats:
            stats[st] += 1
        stats["calls"] += a["use_count"]
        stats["fail"] += a["fail_count"]
    return {"accounts": accounts, "stats": stats, "providers": list(PROVIDERS), "ts": now}


@router.get("/status")
async def status_info():
    return {
        "providers": list(PROVIDERS),
        "gateway_key_set": bool(store.gateway_key()),
        "quota_pool": {
            p: sum(1 for a in store.list_accounts(p) if a.is_selectable())
            for p in PROVIDERS
        },
    }


# ── 新增账号 ─────────────────────────────────────────────────────────────────
@router.post("/accounts")
async def add_accounts(payload: dict = Body(...)):
    provider = payload.get("provider", "zai")
    if provider not in PROVIDERS:
        raise HTTPException(400, "不支持的 provider")
    tokens = payload.get("tokens") or []
    if isinstance(tokens, str):
        tokens = [t.strip() for t in tokens.splitlines() if t.strip()]
    tokens = [t.strip() for t in tokens if t and t.strip()]
    if not tokens:
        raise HTTPException(400, "请输入至少一个 Token / API Key")

    added = []
    existing = {a.id for a in store.list_accounts(provider)}  # 识别真新增（重复 token 跳过）
    for tok in dict.fromkeys(tokens):  # 去重保序
        name = payload.get("name") or f"{provider}-{len(store.list_accounts(provider)) + 1}"
        acc = store.add_account(provider, name, tok)
        added.append(acc.id)
    # 真新增（id 不在加号前的集合里；重复 token 返回旧账号自动跳过）
    new_accounts = [a for a in store.list_accounts(provider)
                    if a.id in added and a.id not in existing]
    for acc in new_accounts:
        _schedule_install(acc)  # 按账号安装序（含 apiKey 账号，幂等）
        if acc.mode == "jwt":
            _schedule_auto_claim(acc)  # 授权完成即激活+自动领取，入池即吃满活动
    # 立即刷新一次额度（仅 zai jwt）——必须晚于安装序调度（2.7.86 review P2）：
    # 上游对全新 device_mid 的首次可见流量应是 app_launch/app_daily_active
    # （官方时序 = 安装→登录→计费），billing 探针先于安装序 = 未经激活的
    # 设备直打计费端点的矛盾形态。refresh 与安装序后台并发，安装序秒级完成。
    fresh = [a for a in store.list_accounts(provider) if a.id in added and a.mode == "jwt"]
    if fresh:
        await refresh_accounts(fresh)
    # count 只计真新增（2026-11-21 review P3）：原 len(added) 把去重命中的旧
    # 账号也计入，响应高估新增数诱导误判；added/ids 仍回全量受理清单
    return {"count": len(new_accounts), "ids": added}


# ── 删除账号 ─────────────────────────────────────────────────────────────────
@router.delete("/accounts")
async def delete_accounts(ids: list[str] = Body(...)):
    from ..egress_pool import tp_release_account
    from .gateway import clear_key_no_balance

    deleted = 0
    deleted_ids: list[str] = []
    for aid in ids:
        acc = store.find_any(aid)
        if acc and store.remove_account(acc.provider, aid):
            clear_key_no_balance(aid)  # 删除即无残留（Key-1113 冷却记忆）
            # 网关在飞槽位残键清理（2026-11-22 迭代二 F3-1）：释放路径只减
            # 计数不摘键，删除账号的键以 0 值永驻（随账号 churn 线性增长）。
            # 在飞请求的 close 回调 pop 时 KeyError 面由 pop 默认值兜住。
            from .gateway import _inflight
            _inflight.pop(aid, None)
            # per-tag 运行态清理（2026-11-21 review P3）：gate 断路器/连接失败
            # 聚类/captcha 池按出口 tag 分键，删号不清理 = 死 tag 永久残留，
            # edge_hits 还会持续计进监控口径。仅 per-account 代理 tag 需要清
            # （proxy/direct 共享 tag 语义保留）。claim 互斥锁随任务结束自灭，
            # 在途领取由上面的后台任务收口兜底，无需在此清。
            acc_proxy = egress.account_proxy(acc)
            if acc_proxy:
                from ..captcha import captcha_manager
                from ..gate import gate

                gate.reset_tag(acc_proxy)
                egress.clear_conn_fails(acc_proxy)
                captcha_manager.invalidate(acc_proxy)
            # TP 分配随账号删除一并释放（2026-11-18 review P2 根修）：不释放
            # 会孤儿化占节点——2026-11-17 实查 27 个分配里 16 个陈旧即历史
            # 删除账号的残留，池压下把现役账号挤向软排除兜底（ban 节点/共享
            # 节点）。释放失败只留痕（TP 侧可手工清），不阻断删除。
            # TP 分配随账号删除一并释放（2026-11-18 review P2 根修）：不释放
            # 则孤儿分配永久占节点。gate 补灰度名单检查（review Suggestion）：
            # 灰度名单非空且该账号不在名单 = 从未持有 TP 分配，跳过释放。
            if (settings.EGRESS_SUPPLY == "tetherpool"
                    and settings.PER_ACCOUNT_EGRESS
                    and egress.tetherpool_enabled_for(acc)):
                try:
                    await tp_release_account(aid)
                except Exception as err:  # noqa: BLE001 - 释放失败不阻断删除
                    logs.warn("egress_pool", f"TP 分配释放异常 zh-{aid}: {err!r}")
            deleted += 1
            deleted_ids.append(aid)
    if deleted:
        # 审计留痕（2026-11-21 review P2）：删号是高危操作，只落实际删除数量与 id，
        # 不落任何凭证内容
        logs.warn("admin", f"删除账号 ×{deleted}: {', '.join(deleted_ids)}")
    return {"deleted": deleted}


# ── 编辑账号 ─────────────────────────────────────────────────────────────────
@router.put("/accounts/{account_id}")
async def edit_account(account_id: str, payload: dict = Body(...)):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    secret = payload.get("token") or payload.get("secret")
    if secret:
        secret = secret.strip()
        is_jwt = secret.count(".") == 2 and acc.provider == "zai"
        if is_jwt:
            # uid 级冲突闸（2026-11-15 生产事故根修的编辑路径补口）：
            # add_account 已按 user_id 去重，但本编辑路径直接写 jwt_token
            # 绕过检查——把 B 号重登 token 灌进 A 号会再造「同 uid 双行
            # 双 IP」风控暴露面。同 uid 命中其它账号 → 409 拒绝并指向
            # 正确操作（编辑那行即可，token 会原地更新）。
            # 闸必须在任何字段写入之前：409 不得留下半生效的 name 漂移
            # （review 2026-11-15 R5——异常逃逸后 name 变更会随后续
            # update_account 落库）。
            from ..models import jwt_upstream_uid

            uid = jwt_upstream_uid(secret)
            if uid:
                for other in store.list_accounts(acc.provider):
                    if other.id != acc.id and \
                            jwt_upstream_uid(other.secret) == uid:
                        raise HTTPException(
                            409, f"该 Token 属于上游账号 uid={uid[:8]}…，"
                                 f"与现有账号 {other.name}（{other.id}）同身份；"
                                 f"请直接编辑该账号换 token，而非写入本账号")
    if "name" in payload and payload["name"]:
        acc.name = payload["name"].strip()
    if secret:
        is_jwt = secret.count(".") == 2 and acc.provider == "zai"
        if is_jwt:
            acc.mode = "jwt"
            acc.jwt_token = secret
            # 换 JWT 不清已有 API Key：OAuth 兑换出的回退通道要保住
        else:
            acc.mode = "apiKey"
            acc.api_key = secret
            acc.jwt_token = None
        acc.status = Status.ACTIVE
        acc.last_error = None
        # 凭证变更 = 明确重试意图：清掉 Key 无资源包（1113）的选号冷却
        from .gateway import clear_key_no_balance

        clear_key_no_balance(account_id)
    store.update_account(acc)
    return {"ok": True}


# ── 启用 / 禁用 ──────────────────────────────────────────────────────────────
@router.post("/accounts/{account_id}/enabled")
async def set_enabled(account_id: str, payload: dict = Body(...)):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    enabled = bool(payload.get("enabled", True))
    store.set_enabled(acc.provider, account_id, enabled)
    if enabled:
        # 人工启用 = 明确要求立即重试：清掉 Key 无资源包（1113）与
        # 模型级额度耗尽（1005）的选号冷却
        from ..plan_guard import clear_account as _pg_clear_account
        from .gateway import clear_key_no_balance

        clear_key_no_balance(account_id)
        _pg_clear_account(account_id)
    return {"ok": True}


# ── 客户端指纹（每账号独立设备档案）──────────────────────────────────────────
@router.post("/accounts/{account_id}/fingerprint/rotate")
async def rotate_fingerprint(account_id: str):
    """换发账号客户端指纹（下一套设备模板 + 全新 device_mid）。

    场景：账号被风控后换设备重生；或怀疑指纹污染时手动更换。
    """
    from ..fingerprint import egress_region_hint, profile_for, rotate, used_shapes

    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    old = profile_for(acc)
    # 换机形状避开其他账号（一号一机互异防线），地区跟随当前出口
    profile = rotate(acc, egress_region=egress_region_hint(acc),
                     avoid=used_shapes(exclude_id=acc.id))
    acc.installed_at = None  # 换机后必须重跑安装序，旧 MID 的日活不能顶新设备
    store.update_account(acc)
    _schedule_install(acc)
    logs.info("fingerprint", f"账号 {acc.name} 指纹换发: "
                             f"{old.platform_full}/{old.device_mid[:8]} → "
                             f"{profile.platform_full}/{profile.device_mid[:8]}")
    return {"ok": True, "fingerprint": acc.fingerprint}


# ── 刷新额度（实时用量监控）─────────────────────────────────────────────────
@router.post("/accounts/refresh")
async def refresh(payload: dict = Body(default=None)):
    payload = payload or {}
    # 布尔归一（2026-11-21 review P3）：payload["all"] 可能是字符串 "false"——
    # 原 get("all") 直接判真，字符串 "false" 会误刷全池
    all_flag = payload.get("all")
    all_flag = all_flag is True or (
        isinstance(all_flag, str) and all_flag.strip().lower() in ("true", "1", "yes"))
    if all_flag:
        pool = [a for a in store.list_accounts("zai") if a.mode == "jwt"]
    else:
        ids = set(payload.get("ids") or [])
        pool = [a for a in store.list_accounts() if a.id in ids and a.mode == "jwt"]
    # 冷却 / 风控禁用 / 停用同样刷新（billing 链与对话链无关）；只有无 JWT / 废 JWT 不打
    targets = [a for a in pool if a.allows_billing()]
    cooling = sum(1 for a in targets if a.is_cooling())
    skipped_invalid = len(pool) - len(targets)
    summary = await refresh_accounts(targets)
    return {
        "summary": summary,
        "count": len(targets),
        "cooling": cooling,
        "skipped_invalid": skipped_invalid,
    }


@router.post("/accounts/{account_id}/refresh")
async def refresh_one(account_id: str):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if acc.mode != "jwt":
        return {"ok": False, "message": "仅 Coding Plan (JWT) 账号支持额度查询"}
    blocked = billing_block_reason(acc, action="上游刷新")
    if blocked:
        return {"ok": False, "message": blocked, "account": acc.public_view()}
    res = await fetch_quota(acc)
    return {"ok": "error" not in res, "result": res, "account": acc.public_view()}


@router.get("/accounts/{account_id}/coding_limits")
async def coding_limits(account_id: str):
    """Coding 平面额度（api.z.ai monitor 端点，按 API Key 鉴权）。

    与 billing 族是两套账本：Plan 通道额度看 `quota` 快照，API Key 直连
    api.z.ai 的额度只能从这里看。体验套餐号常返回「当前用户不存在 coding plan」。
    """
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    res = await fetch_coding_limits(acc)
    return {"ok": "error" not in res, **res}


# ── OAuth 登录（Z.AI）────────────────────────────────────────────────────────
# 授权链接有效期：上游 cli/init 发起的流程约 5 分钟过期（zcode.z.ai 行为）。
# 会话过期后 poll 返回 {"status": "expired"}（幂等，可安全重试）。
LOGIN_FLOW_TTL = 300.0
# 兑换 API Key（getCustomerInfo → api_keys → copy）总时长上限
LOGIN_EXCHANGE_TIMEOUT = 60.0

# flow_id -> {"flow": ZaiAuthFlow, "created": float, "label": str}
# 单进程内存态即可：登录会话不该跨进程存活，重启后用户重新生成链接。
_login_flows: dict[str, dict] = {}


def _login_gc() -> None:
    now = time.time()
    expired = [fid for fid, entry in _login_flows.items() if now - entry["created"] > LOGIN_FLOW_TTL]
    for fid in expired:
        _login_flows.pop(fid, None)


@router.post("/login/start")
async def login_start(payload: dict = Body(default=None)):
    """发起 Z.AI OAuth，返回授权链接供前端展示。

    payload 可选 {"label": "acct-1"} —— 作为账号名前缀入池，便于多号识别。
    """
    payload = payload or {}
    label = (payload.get("label") or "").strip()[:32]
    _login_gc()
    flow = ZaiAuthFlow()
    try:
        flow_id, authorize_url = await flow.init()
    except Exception as err:  # noqa: BLE001
        logs.warn("oauth", f"登录初始化失败: {type(err).__name__}: {err}")
        raise HTTPException(502, f"登录初始化失败: {err}") from err
    _login_flows[flow_id] = {"flow": flow, "created": time.time(), "label": label}
    logs.info("oauth", f"发起登录 flow_id={flow_id} label={label or '-'}")
    return {
        "flow_id": flow_id,
        "authorize_url": authorize_url,
        "expires_in": int(LOGIN_FLOW_TTL),
    }


@router.get("/login/poll/{flow_id}")
async def login_poll(flow_id: str):
    """轮询授权状态；JWT 入池后立即 ready，API Key 兑换/刷新在后台回填。

    返回 status ∈ pending / ready / failed / expired。
    failed 附带 message（上游拒绝原因）；expired 表示会话超时需重新发起；
    未知 flow_id 一律 expired（而非 404），前端据此提示重新生成链接。
    官方 poll HTTP 4xx 视为终态 failed；5xx/网络抖动保持 pending 并打日志。
    """
    _login_gc()
    entry = _login_flows.get(flow_id)
    if not entry:
        return {"status": "expired"}
    flow = entry["flow"]
    try:
        data = await flow.poll(flow_id)
    except httpx.HTTPStatusError as err:
        code = err.response.status_code
        logs.warn("oauth", f"poll {flow_id} 上游 HTTP {code}")
        if 400 <= code < 500:
            _login_flows.pop(flow_id, None)
            # 3004（官方 poll 4xx 承载的会话过期）：明确映射 expired 让前端提示
            # 重新生成链接，不再归为 failed（zcode-switch poll 3004 语义同形）
            try:
                body_code = (err.response.json() or {}).get("code")
            except ValueError:
                body_code = None
            if body_code == 3004:
                logs.info("oauth", f"授权会话过期 flow_id={flow_id}（上游 3004）")
                return {"status": "expired", "message": "授权会话已过期，请重新生成授权链接"}
            return {"status": "failed", "message": f"上游拒绝轮询（HTTP {code}）"}
        return {"status": "pending"}
    except Exception as err:  # noqa: BLE001 - 单次网络抖动按 pending 处理
        logs.warn("oauth", f"poll {flow_id} 抖动: {type(err).__name__}")
        return {"status": "pending"}

    state = data.get("status")
    if state == "failed":
        _login_flows.pop(flow_id, None)
        reason = (data.get("message") or data.get("reason") or "授权失败或被拒绝")
        logs.warn("oauth", f"授权失败 flow_id={flow_id}: {reason}")
        return {"status": "failed", "message": str(reason)}
    if state != "ready":
        return {"status": "pending"}

    # 会话先摘除再入池：并发/重复 poll 不会再进入兑换链。
    _login_flows.pop(flow_id, None)

    # JWT 先入池并立刻 ready；兑换 API Key / 额度刷新改后台，避免卡住前端下一轮 poll。
    zcode_jwt = data.get("token")
    access_token = (data.get("zai") or {}).get("access_token")
    label = entry.get("label") or "oauth-login"
    account = None
    if zcode_jwt:
        account = store.add_account("zai", label, zcode_jwt)
    elif access_token:
        try:
            api_key = await asyncio.wait_for(
                flow.exchange_api_key(access_token), timeout=LOGIN_EXCHANGE_TIMEOUT
            )
            account = store.add_account("zai", label, api_key)
        except Exception as err:  # noqa: BLE001
            logs.warn("oauth", f"无 JWT 时兑换 API Key 失败: {err}")

    if account is None:
        logs.warn("oauth", f"授权结果无凭证 flow_id={flow_id}")
        return {"status": "failed", "message": "未能从授权结果中获取凭证"}

    # 安装序先于 auto_claim 调度（2.7.86 review P2）：两条链都会发激活事件，
    # 官方时序 = 安装（app_launch）→ 登录 → 日活/领取；反序会让两条激活序
    # 并发竞速。安装序有 installed_at 幂等 + _install_pending 在途去重，
    # auto_claim 的日活上报由上游按 device_mid+日期去重，竞速无害但形态乱序。
    _schedule_install(account)  # 按账号安装序（幂等；apiKey 账号同样安装）
    if account.mode == "jwt":
        _schedule_auto_claim(account)  # 授权完成即激活+自动领取，入池即吃满活动
    _schedule_login_followup(account, flow, access_token if zcode_jwt else None)
    logs.info("oauth", f"授权成功入池 {account.name} ({account.id}) mode={account.mode}")
    return {"status": "ready", "account": account.public_view()}


# ── 额度领取 ─────────────────────────────────────────────────────────────────
_auto_claim_tasks: set[asyncio.Task] = set()  # 强引用防 GC
_login_followup_tasks: set[asyncio.Task] = set()


def _schedule_login_followup(account, flow, access_token: str | None) -> None:
    """ready 后后台兑换 API Key 并刷新额度；失败只打日志，不影响已入池的 JWT。

    同时把 OAuth access_token 落到 account.oauth_token（信息留存，供后台
    `has_oauth_token` 标记展示；不是对话凭证）。API Key 兑换与之互不依赖——
    兑换失败也保留 token 字符串，便于现场排查。
    """

    async def _job():
        live = store.find("zai", account.id)
        if live is None:
            return
        if access_token:
            # 先落 oauth_token（信息留存），再尝试兑换 API Key
            live.oauth_token = access_token
            store.update_account(live)
            try:
                api_key = await asyncio.wait_for(
                    flow.exchange_api_key(access_token), timeout=LOGIN_EXCHANGE_TIMEOUT
                )
                live = store.find("zai", account.id)
                if live is None:
                    return
                live.api_key = api_key
                store.update_account(live)
            except Exception as err:  # noqa: BLE001 - 兑换失败不影响 JWT 已入池
                logs.warn("oauth", f"账号 {account.name} 兑换 API Key 失败: {err}")
        live = store.find("zai", account.id)
        if live is None:
            return
        if live.mode == "jwt":
            try:
                await refresh_accounts([live])
            except Exception as err:  # noqa: BLE001
                logs.warn("oauth", f"账号 {account.name} 入池后额度刷新失败: {err}")

    task = asyncio.create_task(_job())
    _login_followup_tasks.add(task)
    task.add_done_callback(_login_followup_tasks.discard)


def _schedule_auto_claim(account) -> None:
    """入池后调度后台自动领取（激活上报 + 全量可领套餐）。

    不阻塞入池响应（验证码求解可长达数十秒）；仅 JWT 账号。失败不影响入池。
    """
    if not (account.mode == "jwt" and account.jwt_token):
        return

    async def _job():
        live = store.find(account.provider, account.id)
        if live is None:
            return
        try:
            outcomes = await auto_claim_all_plans(live)
            live = store.find(account.provider, account.id)
            if live is None:
                return
            if outcomes:
                await refresh_accounts([live])  # 领到额度立即反映到 UI
        except Exception as err:  # noqa: BLE001 - 兜底：绝不冒泡
            logs.warn("claim", f"账号 {account.name} 自动领取任务异常: {err}")

    task = asyncio.create_task(_job())
    _auto_claim_tasks.add(task)
    task.add_done_callback(_auto_claim_tasks.discard)


def _jwt_accounts(account_ids: list[str] | None) -> list:
    accounts = store.list_accounts("zai")
    if account_ids:
        wanted = set(account_ids)
        accounts = [a for a in accounts if a.id in wanted]
    return [a for a in accounts if a.mode == "jwt" and a.jwt_token]


def _schedule_install(account) -> None:
    """入池后调度后台按账号安装序（configs + 激活事件，幂等）。

    不阻塞入池响应；任何账号模式都跑（apiKey 账号 user_id 退空串，同官方
    未登录安装形态）。失败不影响入池；重复调用安全（installed_at 幂等跳过）。
    实现收口在 install.schedule_install（风控禁用自动换设备等场景共用）。
    """
    from ..install import schedule_install

    schedule_install(account)


@router.get("/claim/preview")
async def claim_preview(account_id: str | None = None):
    """立即拉取可领取套餐（全部/单个 JWT 账号）。

    先上报激活事件（zcode-switch claim_refresh 同形，模拟官方客户端当日活跃；
    疑似活动投放资格信号），上报失败不阻断 preview。
    2026-12-05：全池查询改为有界并发（Semaphore(CLAIM_ROUND_CONCURRENCY)），避免
    多账号串行总耗时越过 Cloudflare Tunnel 100s 超时。
    """
    ids = [account_id] if account_id else None
    accounts = _jwt_accounts(ids)
    sem = asyncio.Semaphore(max(1, int(settings.CLAIM_ROUND_CONCURRENCY)))

    async def _preview_one(acc) -> dict:
        blocked = billing_block_reason(acc, action="上游查询")
        if blocked:
            return {
                "account_id": acc.id, "account_name": acc.name,
                "plans": [], "error": blocked,
                "activated": False, "activation_error": None,
            }
        async with sem:
            try:
                activation_error = await report_activation_events(acc)
            except Exception as err:  # noqa: BLE001 - 上报失败不阻断 preview
                activation_error = str(err)
            try:
                plans = await preview_plans(acc)
                return {
                    "account_id": acc.id, "account_name": acc.name,
                    "plans": plans, "error": None,
                    "activated": activation_error is None,
                    "activation_error": activation_error,
                }
            except ClaimError as err:
                return {
                    "account_id": acc.id, "account_name": acc.name,
                    "plans": [], "error": str(err),
                    "activated": activation_error is None,
                    "activation_error": activation_error,
                }

    out = list(await asyncio.gather(*[_preview_one(acc) for acc in accounts]))
    return {"preview": out}


@router.post("/claim")
async def claim(payload: dict = Body(default=None)):
    """领取套餐（body 可选 account_ids / plan_id）；缺省对全部 JWT 账号自动选最优套餐。

    2.7.68 混合 job 化：CLAIM_API_BUDGET（缺省 90s < CF 100s）内跑完的账号
    同步返回结果；未跑完的转后台 job 继续执行，响应带 job_id（
    GET /admin/api/claim/{job_id} 续查最终结果）。前端契约兼容——outcomes/
    summary 恒在，预算内未完成的账号在响应视图里以 pending=true 标注。

    返回 outcomes[]：{account_id, account_name, ok, plan_name?, grants?, message?}。
    """
    payload = payload or {}
    account_ids = payload.get("account_ids") or None
    plan_id = (payload.get("plan_id") or "").strip() or None
    candidates = _jwt_accounts(account_ids)
    if not candidates:
        return {"outcomes": [], "summary": {"ok": 0, "fail": 0}}

    # 废 JWT 不领取（billing/claim 打过去只会 401）；冷却 / 风控禁用 / 停用照领
    pre_blocked = [
        {"account_id": a.id, "account_name": a.name, "ok": False,
         "message": billing_block_reason(a) or AUTH_EXPIRED_MESSAGE}
        for a in candidates if not a.allows_billing()
    ]
    runnable = [a for a in candidates if a.allows_billing()]

    job_id = uuid.uuid4().hex[:12]
    rec: dict = {"outcomes": list(pre_blocked), "done": False, "created_at": time.time()}
    _claim_jobs[job_id] = rec
    while len(_claim_jobs) > _CLAIM_JOB_KEEP:  # 最老挤出，防无界增长
        _claim_jobs.pop(next(iter(_claim_jobs)))

    task = asyncio.create_task(_run_claim_job_guarded(runnable, plan_id, rec))
    _claim_job_tasks.add(task)
    task.add_done_callback(_claim_job_tasks.discard)

    # 预算内等待（await 让出事件循环，不影响其它请求）；到点即回，job 续跑
    deadline = time.monotonic() + max(5.0, float(settings.CLAIM_API_BUDGET))
    while not rec["done"] and time.monotonic() < deadline:
        await asyncio.sleep(0.2)

    responded = {o.get("account_id") for o in rec["outcomes"]}
    outcomes_view = list(rec["outcomes"])
    for a in runnable:
        if a.id not in responded:
            outcomes_view.append({
                "account_id": a.id, "account_name": a.name, "ok": False, "pending": True,
                "message": f"响应预算内未完成，已转后台继续"
                           f"（GET /admin/api/claim/{job_id} 查结果）",
            })
    return {"job_id": job_id, "outcomes": outcomes_view, "summary": _claim_summary(outcomes_view)}




@router.get("/claim/captcha-config")
async def claim_captcha_config():
    """手动领取用：阿里验证码 SDK 初始化参数（前端浏览器内完成人机验证）。"""
    from .. import settings as app_settings
    from ..captcha import captcha_manager

    # 出口必须跟随 claim 全链路（BILLING_EGRESS）：验证码 token 由某出口签发后，
    # 换出口使用会被上游判 unusual activity（3012）。此前写死 DIRECT，在
    # BILLING_EGRESS=proxy 部署下会让手动领取拿到直连出口的验证码配置（2.7.33）。
    config = await captcha_manager.fetch_config(app_settings.BILLING_EGRESS)
    return {
        "enabled": bool(config.get("enabled", True)),
        "scene_id": config.get("sceneId") or "",
        "region": config.get("region") or "",
        "prefix": config.get("prefix") or "",
    }


@router.get("/claim/{job_id}")
async def claim_job_result(job_id: str):
    """手动领取 job 结果续查（2.7.68）：POST /claim 超预算返回 job_id 后，
    用本端点拿最终全量 outcomes（job 在后台不受响应预算约束，跑完为止）。"""
    rec = _claim_jobs.get(job_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="job 不存在或已过期")
    return {
        "job_id": job_id,
        "status": "done" if rec["done"] else "running",
        "outcomes": rec["outcomes"],
        "summary": _claim_summary(rec["outcomes"]),
    }


# 手动领取 job 登记（2.7.68 混合 job 化）：响应预算内未完成的账号转后台续跑，
# 结果经 GET /admin/api/claim/{job_id} 续查。保留上限防无界增长；任务强引用防 GC。
_claim_jobs: dict[str, dict] = {}
_claim_job_tasks: set[asyncio.Task] = set()
_CLAIM_JOB_KEEP = 50


def _claim_summary(outcomes: list[dict]) -> dict:
    ok = sum(1 for o in outcomes if o.get("ok"))
    return {"ok": ok, "fail": len(outcomes) - ok}


async def _run_claim_job(runnable: list, plan_id: str | None, rec: dict) -> None:
    """后台并发领取（无响应预算约束；同号经 account_claim_lock 与领取轮互斥）。

    2.7.83：逐号串行 → Semaphore(CLAIM_ROUND_CONCURRENCY) 并发（缺省 10），与
    自动领取轮同口径。验证码求解另有进程级上限，浏览器压力不随之放大。
    """
    sem = asyncio.Semaphore(max(1, int(settings.CLAIM_ROUND_CONCURRENCY)))

    async def _one(acc) -> None:
        async with sem:
            await _claim_job_one(acc, plan_id, rec)

    await asyncio.gather(*[_one(acc) for acc in runnable])
    rec["done"] = True


async def _claim_job_one(acc, plan_id: str | None, rec: dict) -> None:
    """单号领取并把 outcome 追加到 rec（各分支自兜异常，不向 gather 抛出）。"""
    try:
        # 2.7.80：手动全量领取此前走裸 claim（无换绑链）——11-27 晚 14 个
        # 503 号重试全灭且零换绑动作。改走带出口换绑的 wrapper，与自动轮
        # 同口径；非出口失败（无投放/参数错）行为不变，原样上抛。
        async with account_claim_lock(acc.id):
            result = await do_claim(acc, plan_id)
        rec["outcomes"].append(
            {"account_id": acc.id, "account_name": acc.name, "ok": True, **result})
        # refresh 移出主 try（2026-11-21 review P2）：它在成功 outcome 之后，
        # 原本与 append 同 try——refresh 抛异常会落兜底 except 再 append 一条
        # ok:False，同号双 outcome 自相矛盾，摘要把已领成功的号计成 fail。
        # 刷新失败只降级留痕，不影响领取结果。
        try:
            await refresh_accounts([acc])
        except Exception as refresh_err:  # noqa: BLE001 - 额度刷新失败不掩盖领取成功
            logs.warn("claim", f"账号 {acc.name} 领取成功但额度刷新失败: {refresh_err!r}")
    except ClaimError as err:
        logs.warn("claim", f"账号 {acc.name} 领取失败: {err}")
        outcome = {"account_id": acc.id, "account_name": acc.name,
                   "ok": False, "message": str(err)}
        if err.code != -1:
            outcome["code"] = err.code
        if err.next_at:
            outcome["next_at"] = err.next_at
        rec["outcomes"].append(outcome)
    except CaptchaSolveError as err:
        # 验证码求解失败（get_verify_param）：明确业务回执而非裸 500
        logs.err("claim", f"账号 {acc.name} 领取失败: {err}")
        rec["outcomes"].append({"account_id": acc.id, "account_name": acc.name,
                                "ok": False, "message": str(err)})
    except RuntimeError as err:
        # 兜底：captcha 层历史语义的运行时故障，防回归裸 500
        logs.err("claim", f"账号 {acc.name} 领取失败: {err}")
        rec["outcomes"].append({"account_id": acc.id, "account_name": acc.name,
                                "ok": False, "message": str(err)})
    except Exception as err:  # noqa: BLE001 - 后台任务无人接收，必须自兜
        logs.err("claim", f"账号 {acc.name} 领取任务异常: {type(err).__name__}: {err}")
        rec["outcomes"].append({"account_id": acc.id, "account_name": acc.name,
                                "ok": False, "message": str(err)})


async def _run_claim_job_guarded(runnable: list, plan_id: str | None, rec: dict) -> None:
    """_run_claim_job 外壳（2026-11-22 迭代二 F3-2）：CancelledError（停机收割）
    是 BaseException 不被内层 except Exception 捕获，原实现 rec["done"] 永不
    置位 = GET /claim/{job_id} 永远 running。finally 收口防僵尸状态。"""
    try:
        await _run_claim_job(runnable, plan_id, rec)
    finally:
        rec["done"] = True

@router.post("/claim/manual")
async def claim_manual(payload: dict = Body(...)):
    """手动领取：body {account_id, captcha_verify_param, captcha_region?, plan_id?}。

    verify_param 必须来自用户浏览器内阿里 SDK 滑块成功回调（无头环境无法求解）。
    """
    account_id = (payload.get("account_id") or "").strip()
    verify_param = (payload.get("captcha_verify_param") or "").strip()
    region = (payload.get("captcha_region") or "").strip() or None
    plan_id = (payload.get("plan_id") or "").strip() or None
    if not account_id:
        raise HTTPException(400, "缺少 account_id")

    acc = store.find("zai", account_id)
    if not acc or acc.mode != "jwt" or not acc.jwt_token:
        raise HTTPException(404, "JWT 账号不存在")
    blocked = billing_block_reason(acc)
    if blocked:
        return {"outcomes": [{"account_id": acc.id, "account_name": acc.name,
                              "ok": False, "message": blocked}],
                "summary": {"ok": 0, "fail": 1}}

    try:
        async with account_claim_lock(acc.id):
            result = await claim_with_captcha(acc, verify_param, region, plan_id)
    except ClaimError as err:
        outcome = {"account_id": acc.id, "account_name": acc.name,
                   "ok": False, "message": str(err)}
        if err.code != -1:
            outcome["code"] = err.code
        if err.next_at:
            outcome["next_at"] = err.next_at
        return {"outcomes": [outcome],
                "summary": {"ok": 0, "fail": 1}}
    try:
        await refresh_accounts([acc])
    except Exception as refresh_err:  # noqa: BLE001 - 额度刷新失败不掩盖领取成功
        logs.warn("claim", f"账号 {acc.name} 手动领取成功但额度刷新失败: {refresh_err!r}")
    return {"outcomes": [{"account_id": acc.id, "account_name": acc.name,
                          "ok": True, **result}],
            "summary": {"ok": 1, "fail": 0}}


# ── 设置 ─────────────────────────────────────────────────────────────────────
def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return f"{value[:4]}…{value[-4:]}"


@router.get("/settings")
async def get_settings():
    from .. import constants
    from .. import settings as app_settings
    from ..version_tracker import is_newer_version, version_tracker

    admin_key = store.admin_key()
    gateway_key = store.gateway_key()
    auto_sync = (
        store.get_setting(
            "auto_sync_client_version", str(app_settings.AUTO_SYNC_CLIENT_VERSION).lower()
        )
        == "true"
    )
    latest = version_tracker.latest_info
    latest_ver = latest.version if latest else constants.CLIENT_APP_VERSION
    has_update = bool(latest and is_newer_version(latest.version, constants.CLIENT_APP_VERSION))

    return {
        "admin_key_set": bool(admin_key),
        "admin_key_masked": _mask_secret(admin_key),
        "admin_key_is_default": bool(admin_key) and admin_key == app_settings.DEFAULT_ADMIN_KEY,
        "gateway_key_set": bool(gateway_key),
        "gateway_key_masked": _mask_secret(gateway_key),
        "quota_refresh_interval": store.quota_refresh_interval(),
        "account_concurrency": store.account_concurrency(),
        "claim_round_interval": store.claim_round_interval(),
        "claim_round_hours": ",".join(map(str, store.claim_round_hours())),
        "auto_sync_client_version": auto_sync,
        "zcode_client_version": constants.CLIENT_APP_VERSION,
        "zcode_billing_version": constants.BILLING_APP_VERSION,
        "zcode_latest_version": latest_ver,
        "zcode_version_has_update": has_update,
        "zcode_prompt_aligned_version": constants.PROMPT_ALIGNED_VERSION,
        "zcode_prompt_port_required": bool(
            latest and is_newer_version(latest.version, constants.PROMPT_ALIGNED_VERSION)
        ),
        "zcode_release_date": latest.release_date if latest else "",
        "zcode_release_name": latest.release_name if latest else "",
        "zcode_release_notes": latest.release_notes if latest else "",
        "zcode_version_checked_at": latest.checked_at if latest else 0.0,
    }


@router.put("/settings")
async def update_settings(payload: dict = Body(...)):
    def _check_key(value: object, label: str) -> str:
        key = str(value or "").strip()
        if not key:
            raise HTTPException(400, f"{label}不能为空")
        if len(key) < 12:
            # 弱密钥（短口令/默认词）在公网代理上等于没有鉴权：统一要求 ≥12 字符。
            raise HTTPException(400, f"{label}至少 12 个字符（建议随机串）")
        return key

    if "admin_key" in payload:
        key = str(payload["admin_key"] or "").strip()
        if "…" in key or key == "••••":
            pass  # 前端回填的掩码，不改密
        else:
            store.set_setting("admin_key", _check_key(key, "后台密钥"))
            # 审计留痕：key 被换掉的时机必须可取证（key 被盗后攻击者轮换 key
            # 的动作不可见 = 安全事件盲区）。掩码尾 4 位，不落明文。
            logs.warn("admin", f"后台密钥已变更 …{key[-4:]}")
    if "gateway_key" in payload:
        key = str(payload["gateway_key"] or "").strip()
        if "…" in key or key == "••••":
            pass
        else:
            store.set_setting("gateway_key", _check_key(key, "网关密钥"))
            logs.warn("admin", f"网关密钥已变更 …{key[-4:]}")
    if "quota_refresh_interval" in payload:
        try:
            interval = max(0, int(payload["quota_refresh_interval"]))
        except (TypeError, ValueError):
            raise HTTPException(400, "刷新间隔必须是非负整数") from None
        store.set_setting("quota_refresh_interval", str(interval))
    # account_concurrency 已写死（2026-11-04 起；现值 3，见 settings.py），
    # 不再接受后台修改；PUT 中携带该键直接忽略（不报错，兼容旧前端 payload）
    if "claim_round_interval" in payload:
        try:
            interval = max(0, int(payload["claim_round_interval"]))
        except (TypeError, ValueError):
            raise HTTPException(400, "自动领取轮间隔必须是非负整数（0 = 关闭）") from None
        store.set_setting("claim_round_interval", str(interval))
    if "claim_round_hours" in payload:
        # 领取窗口（北京时间小时，逗号分隔；空 / * = 全天）。归一成升序去重后落库。
        raw = str(payload["claim_round_hours"] or "").strip()
        hours: list[int] = []
        if raw not in ("", "*"):
            for part in raw.replace("，", ",").split(","):
                part = part.strip()
                if not part:
                    continue
                try:
                    hour = int(part)
                except ValueError:
                    raise HTTPException(400, "领取窗口小时必须是 0-23 的整数，逗号分隔（空 = 全天）") from None
                if not 0 <= hour <= 23:
                    raise HTTPException(400, "领取窗口小时必须在 0-23 之间")
                if hour not in hours:
                    hours.append(hour)
        store.set_setting("claim_round_hours", ",".join(map(str, sorted(hours))))
    if "auto_sync_client_version" in payload:
        enabled = bool(payload["auto_sync_client_version"])
        store.set_setting("auto_sync_client_version", "true" if enabled else "false")
    return {"ok": True}


# ── ZCode 官方版本与更新日志 ────────────────────────────────────────────────
# 版本状态（当前/最新/更新日志）由 GET /settings 统一返回（前端 settings.html
# 直接消费）；此处只保留手动核验动作接口。版本伪装值完全由 version_tracker
# 自动对齐官方 manifest，不提供手工改写入口（避免脱离单一真相源）。
@router.post("/version/zcode/check")
async def check_zcode_version_now():
    from ..version_tracker import version_tracker

    # force=True：管理后台「立即核验」语义，跳过新鲜度缓存强制拉取
    res = await version_tracker.check_and_sync(force=True)
    return res


# ── 导入 / 导出 ─────────────────────────────────────────────────────────────
# 导出包内含 JWT / API Key 明文：只允许 POST（GET 会被浏览器预取、进历史与
# Referer），并显式禁止缓存（2.7.33）。
@router.post("/export")
async def export_accounts():
    data = store.export()
    # 审计留痕：明文凭证导出是最高危动作，何时导了、导了多少必须可查
    n = sum(len(v) for v in (data.get("providers") or {}).values() if isinstance(v, list))
    logs.warn("admin", f"导出账号池（含明文凭证）: {n} 个账号")
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.post("/import")
async def import_accounts(payload: dict = Body(...)):
    existing = {a.id for a in store.list_accounts()}
    count = -1  # -1 = 形状闸前炸出（审计可辨识）
    try:
        count = store.import_accounts(payload)
    finally:
        # 审计先于回执/异常（2026-11-22 迭代二）：导入是高危动作（凭证批量
        # 落库），中途炸出也必须留痕——对齐导出留痕纪律
        logs.warn("admin", f"导入账号池: {count} 条（含凭证）")
    # 导入的新账号：安装序（幂等）+ JWT 账号激活+自动领取（幂等：重复 token 不新增）
    imported = [a for a in store.list_accounts("zai") if a.id not in existing]
    for acc in imported:
        _schedule_install(acc)
        if acc.mode == "jwt":
            _schedule_auto_claim(acc)
    return {"count": count}


# ── 请求监控 ─────────────────────────────────────────────────────────────────
@router.get("/monitoring")
async def monitoring():
    """网关请求环形日志（内存态；2.7.38 起可选持久化，重启恢复）。前端自行聚合统计。"""
    return {"entries": reqlog.snapshot(), "keep": reqlog.KEEP, "stats": reqlog.stats(),
            "hourly": reqlog.hourly()}


@router.post("/monitoring/clear")
async def monitoring_clear():
    reqlog.clear()
    return {"ok": True}
