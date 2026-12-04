#!/usr/bin/env python3
"""zcode-hub 远程验证码求解服务 —— 跑在算力足够的内网主机上（现网 = tebi）。

背景（2026-12-05）：hub 迁 `google-vps-next`（e2-micro 958MiB / 0.25 vCPU）后，
本机 Chromium 求解恒超 240s 被 SIGKILL（12-05 00:04–00:17 两次领取 × 2 次求解
全灭）——活动套餐投放看得见也领不了。求解卸载到本服务：hub 把「账号绑定的出口
代理 URL」原样发来，本机用**同一出口**跑 slidex_runner（token 出口 = 请求出口
铁律不变，见 app/egress.py），verifyParam 原样返回。

接口（仅内网 mesh，Bearer 鉴权；除 stdlib 外不依赖任何包，求解子进程走本 venv）：
    GET  /health
        → {"ok":true,"version":..,"busy":n,"max_concurrency":n,"mem_available_mb":n}
    POST /solve   body = {"scene","region","prefix","proxy","timeout_s"?}
        → 200 {"ok":true, "param","region","elapsed_ms"}
        → 200 {"ok":false,"fail_code","stderr_tail","elapsed_ms"}   求解未果（与本地 runner 同归因）
        → 503 {"ok":false,"fail_code":"REMOTE_BUSY"}   并发槽满（调用方短退避重试）
        → 503 {"ok":false,"fail_code":"MEM_GUARD"}     宿主可用内存低于闸值（不出 Chromium）
        → 401/403/422                                鉴权/来源/入参错误（不可重试）

环境变量：
    SOLVER_TOKEN            必填。Bearer 口令（hub 侧 ZCODE_CAPTCHA_REMOTE_TOKEN 同值）
    SOLVER_BIND             监听地址，缺省 127.0.0.1（现网 tebi 即回环：EasyTier no_tun
                            把 mesh 入站转发到 127.0.0.1:<同端口>，不暴露 pod IP）
    SOLVER_PORT             端口，缺省 9120
    SOLVER_MAX_CONCURRENCY  同时在跑的求解数，缺省 1（每个 = 一个真 Chromium）
    SOLVER_MIN_MEM_MB       开新求解前的 MemAvailable 闸值（MB），缺省 700；0 = 关闭
    SOLVER_ALLOW_CLIENTS    来源白名单（逗号分隔 IP/CIDR），空 = 不限
    SOLVER_PROXY_ALLOWLIST  代理 host:port 白名单（逗号分隔），空 = 不限
    SOLVER_PROXY_ALIASES    代理端点别名 "原host:port=本地host:port"（逗号分隔）：
                            求解机访问不到 hub 下发的网关地址时换成本地可达的同一
                            网关（现网 tebi：EasyTier no_tun，pod 内到不了自己的
                            虚拟 IP 10.144.144.32，网关实际在 127.0.0.1:9101）
    ZCODE_CHROMIUM_PATH     浏览器可执行路径，缺省 /usr/local/bin/chromium

日志只出 stdout（每请求一行 JSON）；verifyParam 与代理口令永不落日志。
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

SOLVER_VERSION = "1.0.0"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REGION_RE = re.compile(r"^[a-z]{2,4}$")
_MAX_BODY = 16 * 1024
_DEFAULT_TIMEOUT_S = 240
_MIN_TIMEOUT_S, _MAX_TIMEOUT_S = 30, 600
_HOSTPORT_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+:\d{1,5}$")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _csv_env(name: str) -> list[str]:
    return [item.strip() for item in (os.getenv(name) or "").split(",") if item.strip()]


def _parse_aliases(raw: str) -> dict[str, str]:
    """SOLVER_PROXY_ALIASES → {原 host:port: 别名 host:port}；坏条目跳过。"""
    aliases: dict[str, str] = {}
    for item in raw.split(","):
        src, sep, dst = item.strip().partition("=")
        if sep and _HOSTPORT_RE.match(src) and _HOSTPORT_RE.match(dst):
            aliases[src] = dst
    return aliases


def alias_proxy(proxy: str, aliases: dict[str, str]) -> str:
    """把代理端点（host:port）换成求解机本地可达的别名，凭证部分原样保留。

    出口对齐不受影响：别名指向的是**同一个** TP 网关进程的另一个可达地址，
    粘性绑定按 username 算，解出来的 token 仍挂在 hub 请求所走的那个出口上。
    """
    if not aliases:
        return proxy
    parts = urlsplit(proxy)
    target = aliases.get(f"{parts.hostname}:{parts.port}")
    if not target:
        return proxy
    cred = f"{parts.netloc.rsplit('@', 1)[0]}@" if "@" in parts.netloc else ""
    return urlunsplit((parts.scheme, cred + target, parts.path, parts.query, parts.fragment))


def _hostport(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.hostname}:{parts.port}" if parts.hostname and parts.port else ""


def mask_proxy(url: str | None) -> str:
    """日志用：只遮口令，保留 username（承载 TP 路由约束，排障要靠它）。"""
    if not url:
        return ""
    return re.sub(r"(//[^:/@]+):[^@/]*@", r"\1:***@", url)


# ── 配置 ─────────────────────────────────────────────────────────────────────
class Config:
    def __init__(self) -> None:
        self.token = (os.getenv("SOLVER_TOKEN") or "").strip()
        self.bind = (os.getenv("SOLVER_BIND") or "127.0.0.1").strip()
        self.port = _int_env("SOLVER_PORT", 9120)
        self.max_concurrency = max(1, _int_env("SOLVER_MAX_CONCURRENCY", 1))
        self.min_mem_mb = max(0, _int_env("SOLVER_MIN_MEM_MB", 700))
        self.allow_clients = _csv_env("SOLVER_ALLOW_CLIENTS")
        self.proxy_allowlist = _csv_env("SOLVER_PROXY_ALLOWLIST")
        self.proxy_aliases = _parse_aliases(os.getenv("SOLVER_PROXY_ALIASES") or "")
        self.chromium = os.getenv("ZCODE_CHROMIUM_PATH", "/usr/local/bin/chromium")
        self.runner = Path(os.getenv("SOLVER_RUNNER") or (Path(__file__).resolve().parent / "slidex_runner.py"))


# ── 入参校验 ─────────────────────────────────────────────────────────────────
def parse_solve_request(body: object, cfg: Config) -> tuple[dict | None, str | None]:
    """校验 /solve 入参。返回 (payload, None) 或 (None, 错误文案)。

    白名单字符集 + 长度上限：三个定位参数直接进 runner 命令行，不设防等于把
    内网求解机变成任意参数执行面。proxy 必须显式给出——缺省直连求解的 token
    出口（本机 IP）与 hub 请求出口对不上，上游必判 unusual activity。
    """
    if not isinstance(body, dict):
        return None, "body 必须是 JSON 对象"
    scene, region, prefix = body.get("scene"), body.get("region"), body.get("prefix")
    for name, value in (("scene", scene), ("prefix", prefix)):
        if not isinstance(value, str) or not _TOKEN_RE.match(value):
            return None, f"{name} 非法（仅 [A-Za-z0-9_-]，1–64 字符）"
    if not isinstance(region, str) or not _REGION_RE.match(region):
        return None, "region 非法（2–4 位小写字母）"
    proxy = body.get("proxy")
    if not isinstance(proxy, str) or not proxy:
        return None, "缺少 proxy：远程求解必须显式指定出口代理（直连 token 与请求出口无法对齐）"
    if len(proxy) > 600 or not re.match(r"^https?://", proxy):
        return None, "proxy 非法（须为 http(s):// URL）"
    # 白名单按 hub 下发的原始端点判；别名只在放行后做地址替换（同一网关的本地口）
    hostport = _hostport(proxy)
    if cfg.proxy_allowlist and hostport not in cfg.proxy_allowlist:
        return None, f"proxy 不在白名单（{hostport or '无法解析'}）"
    timeout = body.get("timeout_s", _DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, int) or isinstance(timeout, bool) \
            or not _MIN_TIMEOUT_S <= timeout <= _MAX_TIMEOUT_S:
        return None, f"timeout_s 非法（{_MIN_TIMEOUT_S}–{_MAX_TIMEOUT_S} 整数秒）"
    return {"scene": scene, "region": region, "prefix": prefix,
            "proxy": alias_proxy(proxy, cfg.proxy_aliases), "timeout_s": timeout}, None


def client_allowed(client_ip: str, allow: list[str]) -> bool:
    """来源白名单（空 = 不限）。条目可为单 IP 或 CIDR。"""
    if not allow:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for entry in allow:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def mem_available_mb() -> int | None:
    """宿主 MemAvailable（MB）；非 Linux 无 /proc/meminfo 时返回 None（闸值失效）。"""
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


# ── 求解子进程（契约与 app/captcha.py._run_solver_slidex 逐字一致）─────────────
# 在飞的求解子进程（各自 start_new_session 独立进程组）：停服时 supervisor 的
# stopasgroup/killasgroup 够不到它们，必须由本进程收尾前主动清场。
_ACTIVE_PROCS: set[subprocess.Popen] = set()
_STOPPING = threading.Event()  # 停服中：拒收新求解，防清场后仍有 runner 被拉起


def kill_active_runners() -> int:
    """停服收尾：SIGKILL 所有在飞求解的整个进程组（runner + 其 Chromium）。"""
    killed = 0
    for proc in list(_ACTIVE_PROCS):  # set 增删在 GIL 下原子，快照后逐个清
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            killed += 1
        except (ProcessLookupError, PermissionError):
            pass
    return killed


def _kill_orphan_chromium() -> int:
    """清扫孤儿 Chromium（PPID==1）。判据用 playwright 临时 profile 目录特征，不用裸
    `chromium` 子串——同机其它 Chromium/Chrome 服务不能被殃及。非 Linux 直接跳过。"""
    killed = 0
    try:
        entries = [e for e in os.listdir("/proc") if e.isdigit()]
    except OSError:
        return 0
    for entry in entries:
        try:
            with open(f"/proc/{entry}/stat", "rb") as f:
                raw = f.read().decode("utf-8", "ignore")
            ppid = int(raw.rsplit(")", 1)[1].split()[1])
            if ppid != 1:
                continue
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmdline = f.read().decode("utf-8", "ignore")
            if "playwright_chromiumdev_profile" not in cmdline:
                continue
            os.kill(int(entry), signal.SIGKILL)
            killed += 1
        except (OSError, ValueError, IndexError):
            continue
    return killed


def _cleanup_stale_profiles(max_age_seconds: int = 3600) -> int:
    """清掉被 SIGKILL 的浏览器留下的旧临时 profile 目录（>max_age 才删）。"""
    import glob

    removed = 0
    cutoff = time.time() - max_age_seconds
    for path in glob.glob(os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-*")):
        try:
            if os.path.getmtime(path) > cutoff:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def run_runner(scene: str, region: str, prefix: str, proxy: str,
               timeout_s: int, cfg: Config) -> tuple[str | None, str | None, list[str]]:
    """跑一次 slidex_runner。返回 (param | None, fail_code | None, stderr 尾部)。

    失败归因口径与 hub 本地路径完全一致——hub 侧 `_solve_one` 的 DEGRADED /
    超时型止损靠文案识别（"求解进程超时" / "slidex 求解未果（F0xx）"），
    这里自造文案会让止损链失效。
    """
    runner_env = {k: v for k, v in os.environ.items()
                  if k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")}
    runner_env["HTTP_PROXY"] = proxy
    runner_env["HTTPS_PROXY"] = proxy
    runner_env["ZCODE_CHROMIUM_PATH"] = cfg.chromium
    runner_env["ZCODE_SOLVE_DEADLINE_MS"] = str(max(30, timeout_s - 20) * 1000)
    proc = subprocess.Popen(
        [sys.executable, "-B", str(cfg.runner), scene, region, prefix],
        cwd=str(cfg.runner.parent),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=runner_env, start_new_session=True,
    )
    _ACTIVE_PROCS.add(proc)
    stderr_tail: list[str] = []
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return None, (
            f"求解进程超时（>{timeout_s}s 被 SIGKILL，SLIDEX_FAIL/stderr 全丢，归因不可得）"
        ), stderr_tail
    finally:
        _ACTIVE_PROCS.discard(proc)
        _cleanup_proc(proc)

    param = fail_code = None
    for line in (stdout or b"").decode("utf-8", "ignore").splitlines():
        if line.startswith("VERIFY_PARAM="):
            param = line[len("VERIFY_PARAM="):].strip()
        elif line.startswith("SLIDEX_FAIL="):
            fail_code = line[len("SLIDEX_FAIL="):].strip() or None
    if param is None and fail_code:
        fail_code = f"slidex 求解未果（{fail_code}）"
    if param is None:
        # stderr 尾部要回传 hub 落日志：代理口令（TP 网关共享口令）先打码
        secret = urlsplit(proxy).password or ""
        lines = [ln for ln in (stderr or b"").decode("utf-8", "ignore").splitlines() if ln.strip()]
        stderr_tail = [ln.replace(secret, "***") if secret else ln for ln in lines][-3:]
    return param, fail_code, stderr_tail


def _cleanup_proc(proc: subprocess.Popen) -> None:
    """求解进程无条件清场：整组 SIGKILL → 等退出 → 孤儿 Chromium 兜底 → 陈旧 profile。"""
    try:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001 - 含等待超时；下方孤儿清扫兜底
        pass
    if _kill_orphan_chromium():
        print(json.dumps({"lvl": "warn", "msg": "清理孤儿 Chromium 进程"}), flush=True)
    if _cleanup_stale_profiles():
        print(json.dumps({"lvl": "info", "msg": "清理陈旧浏览器 profile 目录"}), flush=True)


# ── 服务 ─────────────────────────────────────────────────────────────────────
class SolverService:
    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg or Config()
        self._slots = threading.BoundedSemaphore(self.cfg.max_concurrency)
        self._busy_lock = threading.Lock()
        self.busy = 0

    def _enter(self) -> bool:
        """占一个并发槽（非阻塞）；成功返回 True，槽满返回 False。"""
        if not self._slots.acquire(blocking=False):
            return False
        with self._busy_lock:
            self.busy += 1
        return True

    def _leave(self) -> None:
        with self._busy_lock:
            self.busy -= 1
        self._slots.release()

    def health(self) -> dict:
        return {"ok": True, "version": SOLVER_VERSION, "busy": self.busy,
                "max_concurrency": self.cfg.max_concurrency,
                "mem_available_mb": mem_available_mb()}

    def handle_solve(self, payload: dict, client_ip: str) -> tuple[int, dict]:
        """执行一次求解。调用方已完成鉴权与入参校验。"""
        if _STOPPING.is_set() or not self._enter():
            return 503, {"ok": False, "fail_code": "REMOTE_BUSY",
                         "busy": self.busy, "max_concurrency": self.cfg.max_concurrency}
        started = time.monotonic()
        try:
            mem = mem_available_mb()
            if self.cfg.min_mem_mb and mem is not None and mem < self.cfg.min_mem_mb:
                return 503, {"ok": False, "fail_code": "MEM_GUARD",
                             "mem_available_mb": mem, "min_mem_mb": self.cfg.min_mem_mb}
            try:
                param, fail_code, stderr_tail = run_runner(
                    payload["scene"], payload["region"], payload["prefix"],
                    payload["proxy"], payload["timeout_s"], self.cfg)
            except OSError as err:  # runner 起不来（解释器/文件缺失）
                return 200, {"ok": False, "fail_code": f"EXC:{type(err).__name__}: {err}"[:300],
                             "stderr_tail": [], "elapsed_ms": 0}
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if param:
                return 200, {"ok": True, "param": param, "region": payload["region"],
                             "elapsed_ms": elapsed_ms}
            return 200, {"ok": False, "fail_code": fail_code or "多次重试无结果",
                         "stderr_tail": stderr_tail, "elapsed_ms": elapsed_ms}
        finally:
            self._leave()

    def authorize(self, headers, client_ip: str) -> tuple[int, dict] | None:
        """鉴权 + 来源白名单。通过返回 None，否则返回 (status, body)。"""
        if not client_allowed(client_ip, self.cfg.allow_clients):
            return 403, {"ok": False, "fail_code": "REMOTE_FATAL: 来源不在白名单"}
        raw = headers.get("Authorization") or ""
        given = raw[7:].strip() if raw[:7].lower() == "bearer " else ""
        # encode 后比较：compare_digest 对含非 ASCII 的 str 抛 TypeError（=500 而非 401）
        if not self.cfg.token or not given or \
                not hmac.compare_digest(given.encode(), self.cfg.token.encode()):
            return 401, {"ok": False, "fail_code": "REMOTE_FATAL: Bearer 口令错误"}
        return None


class SolverHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        """连接级异常收口成一行日志：hub 侧先超时断开（BrokenPipe/Reset）属正常
        收尾，不该在 supervisor 日志里刷整页 traceback 把求解记录冲走。"""
        err = sys.exc_info()[1]
        if isinstance(err, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            print(json.dumps({"lvl": "info", "msg": "client disconnected",
                              "client": client_address[0] if client_address else "",
                              "err": type(err).__name__}), flush=True)
            return
        super().handle_error(request, client_address)


def _make_handler(service: SolverService):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 660  # 读/写空闲上限（> 最大求解 600s），防连接悬挂占线程

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                # 客户端先断（hub 重启 / 超时收尾）：结果已求解完，丢弃响应即可
                return

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else ""

        def log_message(self, fmt, *args) -> None:  # 默认访问日志走 stderr，改收口
            return

        def do_GET(self) -> None:
            if self.path != "/health":
                self._send(404, {"ok": False, "fail_code": "not found"})
                return
            self._send(200, service.health())

        def do_POST(self) -> None:
            ip = self._client_ip()
            if self.path != "/solve":
                self._send(404, {"ok": False, "fail_code": "not found"})
                return
            denied = service.authorize(self.headers, ip)
            if denied:
                self._send(*denied)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length <= 0 or length > _MAX_BODY:
                self._send(422, {"ok": False, "fail_code": "REMOTE_FATAL: Content-Length 非法"})
                return
            try:
                body = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeDecodeError):
                self._send(422, {"ok": False, "fail_code": "REMOTE_FATAL: body 非 JSON"})
                return
            payload, err = parse_solve_request(body, service.cfg)
            if err:
                self._send(422, {"ok": False, "fail_code": f"REMOTE_FATAL: {err}"})
                return
            status, out = service.handle_solve(payload, ip)
            # 访问日志：不出 verifyParam，代理口令打码
            print(json.dumps({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "client": ip, "status": status, "ok": out.get("ok"),
                "fail_code": out.get("fail_code"), "elapsed_ms": out.get("elapsed_ms"),
                "proxy": mask_proxy(payload["proxy"]),
            }, ensure_ascii=False), flush=True)
            self._send(status, out)

    return Handler


def main() -> int:
    cfg = Config()
    if not cfg.token:
        print("[solver] SOLVER_TOKEN 未配置，拒绝启动", file=sys.stderr, flush=True)
        return 2
    if not cfg.runner.exists():
        print(f"[solver] 未找到求解器 {cfg.runner}", file=sys.stderr, flush=True)
        return 2
    service = SolverService(cfg)
    server = SolverHTTPServer((cfg.bind, cfg.port), _make_handler(service))
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    # 开机清场：上次非正常退出（SIGKILL）留下的孤儿 Chromium / 陈旧 profile
    orphans = _kill_orphan_chromium()
    stale = _cleanup_stale_profiles()
    print(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "msg": "solver listening",
                      "bind": cfg.bind, "port": cfg.port, "version": SOLVER_VERSION,
                      "max_concurrency": cfg.max_concurrency, "min_mem_mb": cfg.min_mem_mb,
                      "proxy_aliases": cfg.proxy_aliases,
                      "startup_cleaned": {"orphan_chromium": orphans, "stale_profiles": stale}}),
          flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        _STOPPING.set()
        server.server_close()
        # supervisor 的 stopasgroup 够不到独立进程组里的求解子进程——停服前
        # 主动清场，不给 tebi 留孤儿 Chromium 占内存
        left = kill_active_runners()
        if left:
            print(json.dumps({"msg": "停服清理在飞求解进程", "count": left}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
