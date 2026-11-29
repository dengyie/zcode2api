"""账号与设置的持久化存储（SQLite）。

数据保存在项目本目录下的 data/accounts.db，采用 WAL 模式，
与 grok2api 的本地 (local) 账号后端保持一致。

运行期账号对象常驻内存（保证轮询游标与状态实时性），
每次变更同步落库；进程启动时从 SQLite 读取快照。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import closing

from . import egress, logs, settings
from .models import PROVIDERS, Account, Status, jwt_upstream_uid, window_usable

_TBL = "accounts"
_META = "meta"


def _parse_hours(raw: str) -> list[int]:
    """解析领取窗口（北京时间小时，逗号分隔；空/* = 全天 → []）。升序去重，脏值跳过。"""
    raw = str(raw or "").strip()
    if raw in ("", "*"):
        return []
    hours: list[int] = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        try:
            hour = int(part)
        except ValueError:
            continue  # 脏值跳过，不让一个坏配置挂掉领取轮
        if 0 <= hour <= 23 and hour not in hours:
            hours.append(hour)
    return sorted(hours)


# 已告警过的坏配置值（解析发生在每次循环唤醒/设置读取，去重避免刷屏）
_HOURS_WARNED: set[str] = set()


class Store:
    """线程安全的账号 / 设置存储，含轮询游标。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._accounts: dict[str, list[Account]] = {p: [] for p in PROVIDERS}
        self._settings: dict = {}
        self._rotation: dict[str, int] = {p: 0 for p in PROVIDERS}
        self._conn: sqlite3.Connection | None = None  # 复用长连接（_rw）
        self._init_db()
        self._load()

    # ── SQLite 基础 ──────────────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _rw(self) -> sqlite3.Connection:
        """复用的读写长连接（2026-11-21 review P2）：每操作 sqlite3.connect 在
        本地盘部署上是每次写路径一个新文件句柄 + 两次 PRAGMA 往返；WAL 模式下
        读并发安全，写由 Store._lock（RLock，全部写路径已在锁内调用）串行化，
        busy_timeout 兜底跨进程竞争。（2026-11-22 df -T 取证：tebi /data/zcode-hub
        为 overlayfs 本地盘，非 NFS——原注释误述修正。）"""
        conn = self._conn
        if conn is None:
            conn = self._connect()
            self._conn = conn
        return conn

    def _write(self, sql: str, params: tuple) -> None:
        """写路径单点（execute + commit），连接级错误自愈重建一次（2026-11-22
        review P1 根修）。此前注释声称「连接损坏自动重建一次」但全文件无任何
        sqlite3 异常捕获、self._conn 永不复位——连接一旦进入粘性损坏态（磁盘
        I/O error / ProgrammingError），所有写路径持续抛同一异常直到人工重启，
        gateway 成功路径（上游已计费）也炸 500。现捕获 sqlite3.Error → 关旧
        句柄、置 _conn=None、重建重试一次；再失败异常上抛（内存态已更新，与
        官方语义一致），下一条写自动再试新连接。"""
        last_exc: sqlite3.Error | None = None
        for _attempt in (1, 2):
            conn = self._rw()
            try:
                conn.execute(sql, params)
                conn.commit()
                return
            except sqlite3.Error as exc:
                last_exc = exc
                self._conn = None
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        raise last_exc  # type: ignore[misc]

    def _init_db(self) -> None:
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS {_META} (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS {_TBL} (
                    id          TEXT PRIMARY KEY,
                    provider    TEXT NOT NULL,
                    name        TEXT,
                    mode        TEXT,
                    status      TEXT,
                    enabled     INTEGER NOT NULL DEFAULT 1,
                    created_at  REAL,
                    data        TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_acc_provider ON {_TBL} (provider);
                CREATE INDEX IF NOT EXISTS idx_acc_status   ON {_TBL} (status);
                """
            )
            conn.execute(
                f"INSERT OR IGNORE INTO {_META} (key, value) VALUES ('admin_key', ?)",
                (settings.DEFAULT_ADMIN_KEY,),
            )
            conn.execute(
                f"INSERT OR IGNORE INTO {_META} (key, value) VALUES ('gateway_key', '')"
            )
            conn.execute(
                f"INSERT OR IGNORE INTO {_META} (key, value) VALUES ('quota_refresh_interval', ?)",
                (str(settings.QUOTA_REFRESH_INTERVAL),),
            )
            conn.execute(
                f"INSERT OR IGNORE INTO {_META} (key, value) VALUES ('claim_round_interval', ?)",
                (str(settings.CLAIM_ROUND_INTERVAL),),
            )
            conn.commit()

    def _load(self) -> None:
        with closing(self._connect()) as conn:
            meta_rows = conn.execute(f"SELECT key, value FROM {_META}").fetchall()
            self._settings = {r["key"]: r["value"] for r in meta_rows}
            self._settings.setdefault("admin_key", settings.DEFAULT_ADMIN_KEY)
            self._settings.setdefault("gateway_key", "")
            self._settings.setdefault("quota_refresh_interval", str(settings.QUOTA_REFRESH_INTERVAL))
            self._settings.setdefault("claim_round_interval", str(settings.CLAIM_ROUND_INTERVAL))

            self._accounts = {p: [] for p in PROVIDERS}
            rows = conn.execute(
                f"SELECT data FROM {_TBL} ORDER BY created_at ASC"
            ).fetchall()
            for row in rows:
                try:
                    blob = json.loads(row["data"])
                    if not isinstance(blob, dict):
                        raise TypeError(f"账号行非 object: {type(blob).__name__}")
                    account = Account.from_dict(blob)
                except (json.JSONDecodeError, TypeError, AttributeError,
                        ValueError, KeyError) as exc:
                    # 静默跳过 = 启动期数据丢失无人知晓（2026-11-14 review）；
                    # 非 objecJSON/缺字段（from_dict 的 .items()/键访问）都不能
                    # 崩掉整个启动——单行损坏只跳过该行（2026-11-15 review）
                    logs.err("store", f"账号行损坏已跳过: {exc}")
                    continue
                if account.provider in self._accounts:
                    self._accounts[account.provider].append(account)
        self._merge_duplicate_identities()
        # 启动补分配 per-account 出口（2.7.36；listener 池未配置时为 no-op）
        self.ensure_egress_assignments()

    def _merge_duplicate_identities(self) -> None:
        """启动合并同 uid 重复行（2026-11-15 生产事故修复）：同一上游账号
        重登产生新 JWT 时曾各建一行 → 一号绑 2 节点、双 IP 并行（风控暴露面）。
        合并规则：保留**新签**（created_at 最新且 enabled）那行；旧行删除且
        其 TP 节点释放（不再占用互斥集合）。uid 取不到（apiKey/畸形 JWT）
        的行不参与合并。"""
        from . import logs

        for provider in PROVIDERS:
            items = self._accounts[provider]
            by_uid: dict[str, Account] = {}
            drop: list[Account] = []
            for a in items:
                uid = jwt_upstream_uid(a.secret)
                if not uid:
                    continue
                keep = by_uid.get(uid)
                if keep is None:
                    by_uid[uid] = a
                    continue
                # 新签且 enabled 优先；并列时取 created_at 新者
                swap = (a.enabled, a.created_at) > (keep.enabled, keep.created_at)
                victim, winner = (keep, a) if swap else (a, keep)
                if swap:
                    by_uid[uid] = a
                # 历史合并回旧 winner：把计数并集进保留行（轻量保真）
                winner.use_count += victim.use_count
                winner.fail_count += victim.fail_count
                drop.append(victim)
            if not drop:
                continue
            for v in drop:
                logs.warn("store",
                          f"合并同上游身份重复账号行：{v.name}（{v.id}，节点"
                          f" {v.egress_node or '无'}）→ 保留 {by_uid[jwt_upstream_uid(v.secret)].id}")
            self._accounts[provider] = [a for a in items if a not in drop]
            for v in drop:
                self._delete_account(v.id)

    def _persist_account(self, account: Account) -> None:
        self._write(
            f"""INSERT OR REPLACE INTO {_TBL}
                (id, provider, name, mode, status, enabled, created_at, data)
                VALUES (?,?,?,?,?,?,?,?)""",
            (
                account.id, account.provider, account.name, account.mode,
                account.status, 1 if account.enabled else 0, account.created_at,
                    json.dumps(account.to_persist_dict(), ensure_ascii=False),
            ),
        )

    def _delete_account(self, account_id: str) -> None:
        self._write(f"DELETE FROM {_TBL} WHERE id = ?", (account_id,))

    def _set_meta(self, key: str, value: str) -> None:
        self._write(
            f"INSERT OR REPLACE INTO {_META} (key, value) VALUES (?, ?)",
            (key, value),
        )

    def save(self) -> None:
        """全量落库（兜底接口）。"""
        with self._lock:
            for accounts in self._accounts.values():
                for account in accounts:
                    self._persist_account(account)

    # ── 设置 ─────────────────────────────────────────────────────────────────
    def get_setting(self, key: str, default=None):
        with self._lock:
            return self._settings.get(key, default)

    def all_settings(self) -> dict[str, str]:
        """全部 meta 快照（只读内存拷贝；启动期 claim_holds 回读等扫描用）。"""
        with self._lock:
            return dict(self._settings)

    def set_setting(self, key: str, value) -> None:
        with self._lock:
            self._settings[key] = str(value)
            self._set_meta(key, str(value))

    def admin_key(self) -> str:
        return str(self.get_setting("admin_key", settings.DEFAULT_ADMIN_KEY) or "")

    def gateway_key(self) -> str:
        return str(self.get_setting("gateway_key", "") or "")

    # 刷新/领取轮间隔下界（2026-11-22 review P2 根修）：两个轮都直打 billing
    # 端点（注释多处自证「billing 连续查询易触发拦截」），误设 1s = 每号每秒
    # 多条 billing GET = 风控放大器 + 403 可误标 INVALID。读取侧兜底下界，
    # admin 写入口校验同参数——0 = 关闭语义保留，非 0 最小 60s。
    MIN_CYCLE_INTERVAL = 60

    def quota_refresh_interval(self) -> int:
        try:
            val = max(0, int(self.get_setting("quota_refresh_interval", settings.QUOTA_REFRESH_INTERVAL)))
        except (TypeError, ValueError):
            return settings.QUOTA_REFRESH_INTERVAL
        return max(self.MIN_CYCLE_INTERVAL, val) if val > 0 else 0

    def account_concurrency(self) -> int:
        """单账号并发上限。写死 3（2→10→3 纠正：上游 ZCode 单账号并发即 3）：
        env 与后台 meta 覆盖一律作废（历史 meta 值如 account_concurrency=4 自动失效）。"""
        return settings.ACCOUNT_CONCURRENCY

    def claim_round_interval(self) -> int:
        """套餐自动领取轮间隔（0 = 关闭）。运行时可改（meta 表），改后即生效。"""
        try:
            val = max(0, int(self.get_setting("claim_round_interval", settings.CLAIM_ROUND_INTERVAL)))
        except (TypeError, ValueError):
            return settings.CLAIM_ROUND_INTERVAL
        return max(self.MIN_CYCLE_INTERVAL, val) if val > 0 else 0

    def claim_round_hours(self) -> list[int]:
        """自动领取窗口：北京时间小时升序列表；空 = 全天（不限时）。运行时可改。

        上游套餐按天投放（用户侧实证：每天 19:00 放量），窗口外轮询只会空转
        preview。窗口锚定**北京时钟**而非 host 时区（host 换成 UTC 也不漂）；
        中国无夏令时，固定 +8 即精确。
        """
        raw = str(self.get_setting("claim_round_hours", settings.CLAIM_ROUND_HOURS) or "").strip()
        hours = _parse_hours(raw)
        if not hours and raw not in ("", "*"):
            # 配置写了但一个有效小时都没有（env 笔误 / 手改 DB——管理端 PUT 有校验
            # 不会产生这种值）：**不允许坏配置静默升级成「全天轮询」**，回落默认并留痕。
            fallback = _parse_hours(settings.CLAIM_ROUND_HOURS)
            if raw not in _HOURS_WARNED:
                _HOURS_WARNED.add(raw)
                logs.warn("store", f"claim_round_hours={raw!r} 无有效小时，按默认处理 → {fallback or '全天'}")
            return fallback
        return hours

    # ── 账号读取 ─────────────────────────────────────────────────────────────
    def list_accounts(self, provider: str | None = None) -> list[Account]:
        with self._lock:
            if provider:
                return list(self._accounts.get(provider, []))
            return [a for p in PROVIDERS for a in self._accounts[p]]

    def find(self, provider: str, id_or_name: str) -> Account | None:
        with self._lock:
            return self._find_locked(provider, id_or_name)

    def find_any(self, id_or_name: str) -> Account | None:
        with self._lock:
            for p in PROVIDERS:
                for a in self._accounts[p]:
                    if a.id == id_or_name:
                        return a
        return None

    def _find_locked(self, provider: str, id_or_name: str) -> Account | None:
        for a in self._accounts.get(provider, []):
            if a.id == id_or_name or a.name == id_or_name:
                return a
        return None

    # ── 账号增删改 ───────────────────────────────────────────────────────────
    def add_account(self, provider: str, name: str, secret: str) -> Account:
        if provider not in PROVIDERS:
            raise ValueError(f"不支持的 provider: {provider}")
        account = Account.create(provider, name, secret)
        with self._lock:
            for a in self._accounts[provider]:
                if a.secret and a.secret == account.secret:
                    return a  # 跳过重复 token
            # uid 级去重（2026-11-15 生产教训：同号重登 JWT 变化绕过 token 相等
            # 去重 → 同一上游身份 2 行双节点并行，一号双 IP 风控暴露面）：
            # 同 uid 已存在 → 视为换签回写该行（保 id/绑定/指纹/计数），不建新行
            uid = jwt_upstream_uid(account.secret)
            for a in self._accounts[provider]:
                if a.mode == "jwt" and jwt_upstream_uid(a.secret) == uid and uid:
                    a.jwt_token = account.jwt_token
                    a.mode = "jwt"
                    # 保留 a.api_key：OAuth 兑换的回退通道跨重登仍有效（同号），
                    # 与 admin PUT 换 token 口径一致（review 2026-11-15 R3）
                    a.status = Status.ACTIVE
                    a.last_error = None
                    self._persist_account(a)
                    return a
            self._assign_fingerprint(account)  # 入池即分配独立设备指纹
            account.install_id = str(uuid.uuid4())  # 安装身份：稳定安装令牌
            if egress.tetherpool_enabled_for(account):
                # TP 供给：网关 URL 确定性构造（同步、无 HTTP；TP 绑定由
                # egress_pool 后台引导/网关首请求粘性建立）
                account.egress = egress.tetherpool_gateway_url(account)
            else:
                self._assign_egress(account)  # 入池即分配专属出口（每账号一个 IP）
            self._accounts[provider].append(account)
            self._persist_account(account)
        return account

    def _assign_egress(self, account: Account) -> None:
        """入池分配专属出口（per-account egress，2.7.36）：从 EGRESS_LISTENERS
        池取第一个未被占用的 listener URL 固化到账号。池未配置/已耗尽 →
        保持 None（回落共享出口，warn 留痕）。绑定跨重启稳定（验证码 token
        与出口 IP 绑定）。"""
        if account.egress or not settings.EGRESS_LISTENERS:
            return
        used = {a.egress for items in self._accounts.values() for a in items if a.egress}
        free = next((u for u in settings.EGRESS_LISTENERS if u not in used), None)
        if free is None:
            logs.warn("store", f"出口 listener 池已耗尽，账号 {account.name} 回落共享出口")
            return
        account.egress = free

    def ensure_egress_assignments(self) -> None:
        """启动/供给切换补分配（2.7.39 supply 感知）：

        - tetherpool：灰度命中账号 → 网关 URL（确定性构造）；非灰度账号若持
          网关 URL（模式回退残留）→ 清空回落 listener/共享。
        - listeners：网关 URL 形态的 egress 清空重领 listener（回滚通道）。
        """
        if settings.EGRESS_SUPPLY == "tetherpool":
            with self._lock:
                changed: list[Account] = []
                for items in self._accounts.values():
                    for account in sorted(items, key=lambda x: x.created_at):
                        old = account.egress
                        mutated = False
                        if egress.tetherpool_enabled_for(account):
                            want = egress.tetherpool_gateway_url(account)
                            if account.egress != want:
                                account.egress = want
                                mutated = True
                        elif egress.is_tp_gateway_url(old):
                            account.egress = None  # 模式回退残留清理
                            account.egress_node = None  # 语义对齐：无 TP 出口即无 TP 节点
                            mutated = True
                        if mutated and not account.egress:
                            # 灰度外账号：网关残留清空后同遍回落 listener
                            # （2.7.69：原先只清不填，空窗期以 None 走共享语义）
                            self._assign_egress(account)
                        if mutated:
                            changed.append(account)
                for account in changed:
                    self._persist_account(account)
            if changed:
                logs.ok("store", f"per-account 出口补分配（tetherpool 供给）{len(changed)} 个账号")
            return
        # listeners 供给：网关 URL 残留清空 + listener 池分配（2.7.36 行为）。
        # 清空与回填同遍完成（2.7.69 根修：原先 elif 短路——清完残留的账号
        # 要等下一次 ensure 才能领 listener，空窗期以 None 落回共享出口语义，
        # 违反一号一节点红线）。
        with self._lock:
            changed: list[Account] = []
            for items in self._accounts.values():
                for account in sorted(items, key=lambda x: x.created_at):
                    old = account.egress
                    mutated = False
                    if egress.is_tp_gateway_url(old):
                        account.egress = None
                        account.egress_node = None  # 语义对齐（回滚不留 TP 节点）
                        mutated = True
                    if not account.egress:
                        self._assign_egress(account)
                        mutated = mutated or bool(account.egress)
                    if mutated:
                        changed.append(account)
            for account in changed:
                self._persist_account(account)
        if changed:
            logs.ok("store", f"per-account 出口补分配（listeners 供给）{len(changed)} 个账号")

    def _assign_fingerprint(self, account: Account, avoid_shapes: bool = True) -> None:
        """给账号分配客户端指纹并固化为 dict（随 asdict 落库，取用时还原）。

        avoid_shapes=True（默认）：从其他账号已占用的「设备形状」里排除，
        一号一机不只 MID 互异，平台/内核/分辨率/语言时区也尽量互异。
        """
        from .fingerprint import (
            DeviceProfile,
            egress_region_hint,
            profile_for,
            profile_key,
            random_profile,
        )

        if getattr(account, "fingerprint", None) is None and avoid_shapes:
            used: set[tuple[str, ...]] = set()
            for items in store._accounts.values():
                for other in items:
                    if other.id == account.id:
                        continue
                    fp = other.fingerprint
                    if isinstance(fp, dict) and fp.get("device_mid"):
                        try:
                            used.add(profile_key(DeviceProfile(
                                platform=fp["platform"], arch=fp["arch"],
                                os_version=fp["os_version"], language=fp["language"],
                                timezone=fp["timezone"], screen=fp["screen"],
                                device_mid=fp["device_mid"],
                            )))
                        except (KeyError, TypeError, ValueError):
                            continue
            if used:
                account.fingerprint = random_profile(
                    egress_region=egress_region_hint(account),
                    avoid=frozenset(used),
                )
        profile = profile_for(account)
        account.fingerprint = {
            "platform": profile.platform, "arch": profile.arch,
            "os_version": profile.os_version, "language": profile.language,
            "timezone": profile.timezone, "screen": profile.screen,
            "device_mid": profile.device_mid,
        }

    def remove_account(self, provider: str, id_or_name: str) -> bool:
        with self._lock:
            items = self._accounts.get(provider, [])
            target = next((a for a in items if a.id == id_or_name or a.name == id_or_name), None)
            if not target:
                return False
            self._accounts[provider] = [a for a in items if a.id != target.id]
            self._delete_account(target.id)
            return True

    def update_account(self, account: Account) -> bool:
        """持久化某个账号的当前状态。

        账号已从内存池删除时拒绝写回，避免后台任务 INSERT OR REPLACE 把已删行救活。
        """
        with self._lock:
            if self._find_locked(account.provider, account.id) is None:
                return False
            self._persist_account(account)
            return True

    def set_enabled(self, provider: str, id_or_name: str, enabled: bool) -> bool:
        with self._lock:
            account = self._find_locked(provider, id_or_name)
            if not account:
                return False
            account.enabled = enabled
            if not enabled:
                account.status = Status.DISABLED
                # 禁用即清探针失败计数：健康循环不跑禁用账号，残留 streak
                # 会在重新启用后以旧账起算（review 2026-11-15 R2）
                from . import egress_pool

                egress_pool.egress_pool.clear_probe_streak(account.id)
            elif account.status in (Status.DISABLED, Status.COOLING):
                # 人工启用 = 确认恢复：禁用洗回 active；冷却中启用视为跳过等待
                #（风控退避本就是自动恢复语义，人工提前放行同样成立）
                account.status = Status.ACTIVE
                account.cooling_until = None
            self._persist_account(account)
            return True

    # ── 负载均衡与亲和选择 ───────────────────────────────────────────────────
    def select(
        self,
        provider: str,
        skip_ids: set[str] | None = None,
        inflight: dict[str, int] | None = None,
        pinned_id: str | None = None,
        max_inflight: int = settings.ACCOUNT_CONCURRENCY,
        model: str | None = None,
    ) -> Account | None:
        """选择下一个可用账号。

        策略：
        1. 亲和账号优先：若指定 pinned_id 且未满（inflight < max_inflight）且可用，直接选用。
        2. 负载均衡分配（新请求 或 亲和号满载/不可用时溢出）：
           - 过滤掉 is_selectable 为 False、在 skip_ids 中、或已达并发上限（inflight >= max_inflight）的账号；
           - 主排序：当前在飞数 inflight 升序（最小负载优先）；
           - 次排序：最大剩余额度降序（同负载下优先大余额号。凌晨全池 inflight=0
             全平局时，纯轮询会把「只剩 5M」与「剩 3.05 亿」同权重随机分——
             2026-11-17 线上实证 use_count 长期失衡 4034 vs 68）。口径与
             window_usable 对齐：只数「remaining>0 且未过期」的窗口——已过期
             大窗不排富（快照陈旧期不得把流量导向真实无量的号）；窗口缺
             remaining 时按 total-used 回填（上游有的窗口只给 total/used）。
             全部不可用时记 0：未知快照（新号）**劣于**已知正余额号（其流量
             保障来自 inflight 主排序与全池未知时的轮询退化），全池未知退化为
             纯轮询；
           - 模型感知（2.7.55）：指定 model 时只看**该模型**的窗口排富——
             「GLM-5.3 rem=0 但 Flash 有 2.9 亿」的号在 GLM-5.3 请求眼里记 0，
             不再凭无关窗口的富余额被优先选中（2026-11-17 线上实证：plan_guard
             冷却被夜间重启洗掉后，这种号被排富前排、每请求撞一次必然失败的
             1005）。快照不含该模型窗口 = 额度未知 = 记 0（不歧视新号，行为
             与全池未知退化轮询一致）；model=None 保持原 max 口径。
           - 末排序：距离当前轮询指针的偏移量（额度同档时均匀轮换）；
           - 更新轮询指针为选中账号的下一位。
        """
        skip_ids = skip_ids or set()
        inflight_map = inflight or {}
        now = time.time()
        with self._lock:
            accounts = self._accounts.get(provider, [])
            # 1. 亲和号尝试
            if pinned_id and pinned_id not in skip_ids:
                for a in accounts:
                    if a.id == pinned_id:
                        if a.is_selectable(now) and inflight_map.get(a.id, 0) < max_inflight:
                            return a
                        break

            # 2. 候选池过滤
            pool = [
                a for a in accounts
                if a.is_selectable(now)
                and a.id not in skip_ids
                and inflight_map.get(a.id, 0) < max_inflight
            ]
            if not pool:
                return None

            cur_rot = self._rotation.get(provider, 0)
            n = len(pool)

            def _max_remaining(a: Account) -> int:
                """该号额度快照中最大的有效余量（全部不可用 = 0）。

                只做「同负载平局打破」用，非精确配额——max 而非 sum 是因为
                多模型窗口不可互抵（Flash 池与 Coding 池各自独立账本）。
                口径与 window_usable 对齐（2.7.51）：
                  - 已过期窗口不计入：快照陈旧期不得让过期大窗排富，把流量
                    导向真实无量的号（各处额度判定同一哲学）；
                  - remaining 缺失按 total-used 回填（上游有的窗口只给
                    total/used，window_usable 的「未知但有量」同源）；
                  - 全部窗口不可用/快照未知 → 0（劣于已知正余额号）。
                模型感知（2.7.55）：model 指定时只数该模型窗口；快照不含该
                窗口 = 额度未知 = 记 0（等价于「无此模型余量」，冷却丢失时
                也不被无关窗口排富选中）。
                """
                windows = (a.quota or {}).values()
                if model:
                    # 窗口名精确匹配（billing 快照窗口名 = entitlement show_name，
                    # 与请求 model 串同一形态，如 "GLM-5.3" / "GLM-5.3-Flash"）
                    w = (a.quota or {}).get(model)
                    windows = [w] if isinstance(w, dict) else []
                vals: list[int] = []
                for w in windows:
                    if not isinstance(w, dict):
                        continue
                    if not window_usable(w, now):
                        continue
                    rem = w.get("remaining")
                    if rem is None:
                        rem = max(
                            0,
                            (w.get("total") or 0) - (w.get("used") or 0),
                        )
                    vals.append(rem or 0)
                return max(vals) if vals else 0

            # 负载优先（最小在飞），同负载下大余额优先，再按轮询偏移平局。
            # 余额平局带：额度只在相对容差内才算「同档」——精确整数比较下
            # 快照间必然有微小漂移（used 逐请求累加），轮换偏移将永远被第二级
            # 压过、形同虚设（2026-11-17 tebi 实证：9 号全在 2.83~2.96 亿档，
            # 差距 <5%，连选 8 次恒中同一号）。容差带内视为同档交还轮换偏移；
            # 带外（rj > rk*(1+tol)）大余额才优先。单一判定式避免双口径打架
            # （abs 差值 vs 比例式在边界互相矛盾——1.05亿 vs 1亿曾被判带内）。
            tol = settings.SELECT_TIE_TOLERANCE

            # 预计算各候选的有效余量（避免 O(n²) 窗口扫描）
            rems = [_max_remaining(a) for a in pool]

            best_idx = 0
            best_tuple = (
                inflight_map.get(pool[0].id, 0),
                -rems[0],
                (0 - cur_rot) % n,
            )
            for i in range(1, n):
                cur_inflight = inflight_map.get(pool[i].id, 0)
                if cur_inflight < best_tuple[0]:
                    # 主排序：负载更低者直接胜出（余额只在同负载时参与）
                    best_tuple = (cur_inflight, -rems[i], (i - cur_rot) % n)
                    best_idx = i
                elif cur_inflight > best_tuple[0]:
                    continue
                # 同负载：带外显著更富者胜；容差带内按轮换偏移
                elif rems[i] > rems[best_idx] * (1 + tol):
                    best_tuple = (cur_inflight, -rems[i], (i - cur_rot) % n)
                    best_idx = i
                elif not rems[best_idx] > rems[i] * (1 + tol):
                    # 带内（含相等）→ 轮换偏移决定
                    if (i - cur_rot) % n < best_tuple[2]:
                        best_tuple = (cur_inflight, -rems[i], (i - cur_rot) % n)
                        best_idx = i
                # else：best 显著更富（带外），保持 best

            account = pool[best_idx]
            self._rotation[provider] = (best_idx + 1) % n
            return account

    # ── 导入 / 导出 ─────────────────────────────────────────────────────────
    def export(self) -> dict:
        with self._lock:
            return {
                "version": 1,
                "exported_at": time.time(),
                "providers": {
                    p: [
                        {"name": a.name, "mode": a.mode, "secret": a.secret}
                        for a in self._accounts[p]
                    ]
                    for p in PROVIDERS
                },
            }

    def import_accounts(self, payload: dict) -> int:
        providers = payload.get("providers", {})
        # 形状闸（2026-11-22 迭代二 F2-3）：畸形 payload（providers 非 dict /
        # items 含非 dict 元素）此前 AttributeError 中途炸出——已逐条 commit 的
        # 部分导入无回滚且审计不落。现非法形状计数跳过，导入逐条继续。
        if not isinstance(providers, dict):
            return 0
        count = 0
        for provider, items in providers.items():
            if provider not in PROVIDERS or not isinstance(items, list):
                continue
            for it in items:
                if not isinstance(it, dict):
                    continue
                secret = it.get("secret") or it.get("token") or it.get("jwtToken") or it.get("apiKey")
                if not secret:
                    continue
                self.add_account(provider, it.get("name", provider), secret)
                count += 1
        return count


# 单例
store = Store()
