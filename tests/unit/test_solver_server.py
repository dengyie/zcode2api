"""远程求解服务（captcha_node/solver_server.py，2026-12-05）单元测试。

求解机跑在算力足够的内网主机上（现网 tebi），不依赖 app 包（stdlib only）。
本文件锁定：鉴权与来源白名单、入参白名单字符集、代理 URL 逐字进 runner 环境、
输出契约与 hub 本地路线同文案（_solve_one 止损链依赖）、并发槽/内存闸值 503、
超时路径必清场。
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import subprocess
import threading
from pathlib import Path

import pytest

from app import settings

_SPEC = importlib.util.spec_from_file_location(
    "solver_server", settings.CAPTCHA_SOLVER_DIR / "solver_server.py")
solver = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(solver)

_PROXY = "http://zh-acc-abc__type_clash_proxy:tp-secret@10.144.144.32:9101"


def _cfg(**kw) -> solver.Config:
    cfg = solver.Config()
    cfg.token = "unit-token"
    for key, val in kw.items():
        setattr(cfg, key, val)
    return cfg


def _body(**over):
    return {"scene": "11xygtvd", "region": "cn", "prefix": "no8xfe",
            "proxy": _PROXY, "timeout_s": 240, **over}


class TestRequestParsing:
    def test_valid_payload(self):
        payload, err = solver.parse_solve_request(_body(), _cfg())
        assert err is None and payload["proxy"] == _PROXY and payload["timeout_s"] == 240

    def test_proxy_is_mandatory(self):
        """无代理 = 求解机直连出口，与 hub 请求出口对不上——必须拒绝而不是缺省直连。"""
        _payload, err = solver.parse_solve_request(_body(proxy=""), _cfg())
        assert err and "proxy" in err

    @pytest.mark.parametrize("bad", ["s;rm -rf /", "a b", "x|y", "", "A" * 65, 1, None])
    def test_scene_charset_is_whitelisted(self, bad):
        """scene/prefix 直接进 runner 命令行：白名单字符集 + 长度上限。"""
        _payload, err = solver.parse_solve_request(_body(scene=bad), _cfg())
        assert err and "scene" in err

    def test_region_and_timeout_bounds(self):
        assert solver.parse_solve_request(_body(region="CN!"), _cfg())[1]
        assert solver.parse_solve_request(_body(timeout_s=10), _cfg())[1]
        assert solver.parse_solve_request(_body(timeout_s=601), _cfg())[1]
        assert solver.parse_solve_request(_body(timeout_s=True), _cfg())[1]  # bool 不是 int 入参
        assert solver.parse_solve_request(_body(timeout_s=60), _cfg())[1] is None

    def test_non_object_body(self):
        assert solver.parse_solve_request([1, 2], _cfg())[1]

    def test_proxy_allowlist(self):
        cfg = _cfg(proxy_allowlist=["10.144.144.32:9101"])
        assert solver.parse_solve_request(_body(), cfg)[1] is None
        other = _body(proxy="http://u:p@10.9.9.9:9101")
        assert solver.parse_solve_request(other, cfg)[1] and "白名单" in \
            solver.parse_solve_request(other, cfg)[1]


class TestProxyAlias:
    """求解机访问不到 hub 下发的网关地址时换成本地可达的同一网关（tebi EasyTier no_tun）。"""
    ALIAS = {"10.144.144.32:9101": "127.0.0.1:9101"}

    def test_alias_keeps_credentials_verbatim(self):
        aliased = solver.alias_proxy(_PROXY, self.ALIAS)
        assert aliased == "http://zh-acc-abc__type_clash_proxy:tp-secret@127.0.0.1:9101"

    def test_unlisted_endpoint_untouched(self):
        other = "http://u:p@10.9.9.9:9101"
        assert solver.alias_proxy(other, self.ALIAS) == other
        assert solver.alias_proxy(_PROXY, {}) == _PROXY

    def test_parse_policies_original_endpoint_then_aliases(self):
        """白名单按 hub 下发的原始端点判，放行后才换地址；未配别名时原样透传。"""
        cfg = _cfg(proxy_allowlist=["10.144.144.32:9101"], proxy_aliases=self.ALIAS)
        payload, err = solver.parse_solve_request(_body(), cfg)
        assert err is None and payload["proxy"].endswith("@127.0.0.1:9101")
        # 冒充本地口绕白名单：原始端点不在白名单 → 拒
        spoof = _body(proxy="http://u:p@127.0.0.1:9101")
        assert "白名单" in solver.parse_solve_request(spoof, cfg)[1]
        # 无白名单 + 无别名 = 原样
        assert solver.parse_solve_request(_body(), _cfg())[0]["proxy"] == _PROXY

    def test_alias_parsing_skips_malformed(self):
        raw = "10.144.144.32:9101=127.0.0.1:9101, broken, a=b, =x:1, 1.2.3.4:9=nope"
        assert solver._parse_aliases(raw) == self.ALIAS
        assert solver._parse_aliases("") == {}

    def test_aliased_proxy_reaches_runner_env(self, monkeypatch):
        cfg = _cfg(proxy_aliases=self.ALIAS)
        payload, _err = solver.parse_solve_request(_body(), cfg)
        seen = _patch_popen(monkeypatch, _Proc(b"VERIFY_PARAM=abc\n"))
        param, fail, _tail = solver.run_runner(
            payload["scene"], payload["region"], payload["prefix"],
            payload["proxy"], payload["timeout_s"], cfg)
        assert param == "abc" and fail is None
        assert seen["kw"]["env"]["HTTPS_PROXY"].endswith("@127.0.0.1:9101")
        assert "tp-secret@" in seen["kw"]["env"]["HTTPS_PROXY"]  # 凭证原样


class TestAuth:
    def test_bearer_token_required(self):
        svc = solver.SolverService(_cfg())
        assert svc.authorize({}, "10.0.0.1")[0] == 401
        assert svc.authorize({"Authorization": "Bearer wrong"}, "10.0.0.1")[0] == 401
        assert svc.authorize({"Authorization": "Basic abc"}, "10.0.0.1")[0] == 401
        assert svc.authorize({"Authorization": "Bearer unit-token"}, "10.0.0.1") is None

    def test_non_ascii_token_is_401_not_crash(self):
        """compare_digest 对含非 ASCII 的 str 抛 TypeError——必须先 encode，回 401 而非 500。"""
        svc = solver.SolverService(_cfg())
        assert svc.authorize({"Authorization": "Bearer 口令"}, "10.0.0.1")[0] == 401

    def test_client_allowlist(self):
        assert solver.client_allowed("10.144.144.4", []) is True
        assert solver.client_allowed("10.144.144.4", ["10.144.144.4/32"]) is True
        assert solver.client_allowed("10.144.144.5", ["10.144.144.4/32"]) is False
        assert solver.client_allowed("not-an-ip", ["10.0.0.0/8"]) is False
        svc = solver.SolverService(_cfg(allow_clients=["10.144.144.4/32"]))
        assert svc.authorize({"Authorization": "Bearer unit-token"}, "10.144.144.9")[0] == 403
        assert svc.authorize({"Authorization": "Bearer unit-token"}, "10.144.144.4") is None

    def test_mask_proxy_keeps_username_hides_password(self):
        masked = solver.mask_proxy(_PROXY)
        assert "tp-secret" not in masked and "***" in masked
        assert "zh-acc-abc__type_clash_proxy" in masked  # TP 路由约束在 username，排障要靠它


class _Proc:
    """假求解子进程：按脚本吐 stdout/stderr，或抛 TimeoutExpired。"""

    pid = 999999

    def __init__(self, stdout: bytes, stderr: bytes = b"", raise_timeout: bool = False):
        self.stdout = stdout
        self.stderr = stderr
        self.raise_timeout = raise_timeout
        self.killed = False

    def communicate(self, timeout=None):
        if self.raise_timeout:
            raise subprocess.TimeoutExpired(cmd="runner", timeout=timeout)
        return self.stdout, self.stderr

    def poll(self):
        return None if self.raise_timeout and not self.killed else 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def _patch_popen(monkeypatch, proc: _Proc) -> dict:
    """换掉 Popen 并收口清场函数；返回 seen（argv/kw/killed）。os.killpg 绝不真杀。"""
    seen: dict = {}
    killed: list = []

    def _fake_popen(argv, **kw):
        seen["argv"] = argv
        seen["kw"] = kw
        return proc

    monkeypatch.setattr(solver.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(solver.os, "killpg", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(solver, "_kill_orphan_chromium", lambda: 0)
    monkeypatch.setattr(solver, "_cleanup_stale_profiles", lambda max_age_seconds=3600: 0)
    seen["killed"] = killed
    return seen


class TestRunRunner:
    def test_proxy_flows_to_runner_env_verbatim(self, monkeypatch):
        seen = _patch_popen(monkeypatch, _Proc(b"VERIFY_PARAM=abc\n"))
        monkeypatch.setenv("HTTPS_PROXY", "http://env-should-not-leak:1")
        monkeypatch.setenv("ALL_PROXY", "http://env-all:1")

        param, fail, _tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())

        assert param == "abc" and fail is None
        env = seen["kw"]["env"]
        assert env["HTTP_PROXY"] == _PROXY and env["HTTPS_PROXY"] == _PROXY
        assert "ALL_PROXY" not in env and "NO_PROXY" not in env
        assert env["ZCODE_SOLVE_DEADLINE_MS"] == "220000"  # (240-20)s：runner 先于 SIGKILL 自了断
        # argv 位置契约与 app/captcha.py._run_solver_slidex 一致
        assert seen["argv"][1] == "-B" and seen["argv"][2].endswith("slidex_runner.py")
        assert seen["argv"][3:] == ["s", "cn", "p"]

    def test_fail_code_contract_matches_local_runner(self, monkeypatch):
        """SLIDEX_FAIL 文案必须与本地路线同形——hub 侧 DEGRADED/超时止损靠文案识别。"""
        _patch_popen(monkeypatch, _Proc(b"SLIDEX_FAIL=F001\n"))
        _param, fail, _tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())
        assert fail == "slidex 求解未果（F001）"

        _patch_popen(monkeypatch, _Proc(b"SLIDEX_FAIL=DEGRADED\n"))
        _param, fail, _tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())
        assert fail == "slidex 求解未果（DEGRADED）"

    def test_timeout_kills_process_group_and_reports(self, monkeypatch):
        proc = _Proc(b"", raise_timeout=True)
        seen = _patch_popen(monkeypatch, proc)

        param, fail, _tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())

        assert param is None and fail.startswith("求解进程超时（>240s 被 SIGKILL")
        assert seen["killed"] == [proc.pid]  # 超时路径必清场，不留逃逸 Chromium

    def test_stderr_tail_on_failure(self, monkeypatch):
        """求解未果时带 stderr 尾部（非空行最后 3 行）——hub 侧 warn 出来，排障全靠它。"""
        _patch_popen(monkeypatch, _Proc(
            b"SLIDEX_FAIL=DEADLINE\n", stderr=b"noise\n\nfatal: captcha root gone\nlast line\n"))
        _param, fail, tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())
        assert fail == "slidex 求解未果（DEADLINE）"
        assert tail == ["noise", "fatal: captcha root gone", "last line"]

    def test_stderr_tail_masks_proxy_password(self, monkeypatch):
        """stderr 尾部回传 hub 落日志：代理口令先打码（「口令永不落日志」对 stderr 同样成立）。"""
        _patch_popen(monkeypatch, _Proc(
            b"SLIDEX_FAIL=DEADLINE\n", stderr=b"proxy http://u:tp-secret@127.0.0.1:9101 failed\n"))
        _param, _fail, tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())
        assert tail == ["proxy http://u:***@127.0.0.1:9101 failed"]

    def test_param_wins_over_fail_line(self, monkeypatch):
        """param 与 FAIL 行并存（runner 现网不会这样发，防御性）：解析口径与本地
        路线逐字一致（param 优先，fail 保持裸码不包「求解未果」），服务层回成功。"""
        _patch_popen(monkeypatch, _Proc(b"SLIDEX_FAIL=F001\nVERIFY_PARAM=abc\n"))
        assert solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg()) == ("abc", "F001", [])
        status, out = solver.SolverService(_cfg()).handle_solve(_body(), "10.0.0.1")
        assert status == 200 and out["ok"] is True and out["param"] == "abc"
        assert "fail_code" not in out

    def test_no_output_no_code(self, monkeypatch):
        """runner 静默退出（无 param 无 FAIL）：归因文案非空，hub 侧不至于拿到 None。"""
        _patch_popen(monkeypatch, _Proc(b""))
        param, fail, _tail = solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())
        assert param is None and fail is None  # 由 handle_solve 兜底成「多次重试无结果」

        status, out = solver.SolverService(_cfg()).handle_solve(_body(), "10.0.0.1")
        assert out["ok"] is False and out["fail_code"] == "多次重试无结果"

    def test_runner_tracked_only_while_in_flight(self, monkeypatch):
        """在飞登记：communicate 期间在册、收尾即除名（停服清场只打在飞的）。"""
        snapshots: list = []

        class _Peek(_Proc):
            def communicate(self, timeout=None):
                snapshots.append(set(solver._ACTIVE_PROCS))
                return b"VERIFY_PARAM=abc\n", b""

        proc = _Peek(b"")
        _patch_popen(monkeypatch, proc)
        assert solver.run_runner("s", "cn", "p", _PROXY, 240, _cfg())[0] == "abc"
        assert snapshots == [{proc}] and solver._ACTIVE_PROCS == set()

    def test_shutdown_kills_in_flight_process_groups(self, monkeypatch):
        """停服清场：对每个在飞求解的进程组 SIGKILL；已除名的不重复计。"""
        killed: list = []
        monkeypatch.setattr(solver.os, "killpg", lambda pid, sig: killed.append(pid))
        proc = _Proc(b"")
        solver._ACTIVE_PROCS.add(proc)
        try:
            assert solver.kill_active_runners() == 1 and killed == [proc.pid]
        finally:
            solver._ACTIVE_PROCS.discard(proc)
        assert solver.kill_active_runners() == 0

    def test_stopping_rejects_new_solves(self, monkeypatch):
        called: list = []
        monkeypatch.setattr(solver, "run_runner", lambda *a, **k: called.append(1) or ("p", None, []))
        solver._STOPPING.set()
        try:
            status, out = solver.SolverService(_cfg()).handle_solve(_body(), "10.0.0.1")
        finally:
            solver._STOPPING.clear()
        assert status == 503 and out["fail_code"] == "REMOTE_BUSY" and called == []


class TestService:
    def test_success_and_failure_results(self, monkeypatch):
        svc = solver.SolverService(_cfg())
        monkeypatch.setattr(solver, "run_runner",
                            lambda *a, **k: ("param-xyz", None, []))
        status, out = svc.handle_solve(_body(), "10.0.0.1")
        assert status == 200 and out["ok"] is True and out["param"] == "param-xyz"
        assert out["region"] == "cn" and svc.busy == 0

        monkeypatch.setattr(solver, "run_runner",
                            lambda *a, **k: (None, "slidex 求解未果（F001）", ["fatal: x"]))
        status, out = svc.handle_solve(_body(), "10.0.0.1")
        assert status == 200 and out["ok"] is False
        assert out["fail_code"] == "slidex 求解未果（F001）" and out["stderr_tail"] == ["fatal: x"]
        assert svc.busy == 0  # 无论成败槽位都要归还

    def test_runner_spawn_error_is_reported_not_raised(self, monkeypatch):
        def _boom(*a, **k):
            raise OSError("no such file")
        monkeypatch.setattr(solver, "run_runner", _boom)
        svc = solver.SolverService(_cfg())
        status, out = svc.handle_solve(_body(), "10.0.0.1")
        assert status == 200 and out["ok"] is False and out["fail_code"].startswith("EXC:OSError")
        assert svc.busy == 0  # 异常路径也要归还槽位

    def test_concurrency_slot_full_returns_busy(self, monkeypatch):
        """并发槽满：503 REMOTE_BUSY 立即回（不排队占线程），hub 侧自行退避重试。"""
        svc = solver.SolverService(_cfg(max_concurrency=1))
        entered, release = threading.Event(), threading.Event()

        def _slow(*a, **k):
            entered.set()
            release.wait(5)
            return ("param-xyz", None, [])

        monkeypatch.setattr(solver, "run_runner", _slow)
        results: list = []
        t = threading.Thread(target=lambda: results.append(svc.handle_solve(_body(), "10.0.0.1")))
        t.start()
        assert entered.wait(5)
        try:
            status, out = svc.handle_solve(_body(), "10.0.0.2")
            assert status == 503 and out["fail_code"] == "REMOTE_BUSY"
        finally:
            release.set()
            t.join(5)
        assert results[0][1]["ok"] is True and svc.busy == 0

    def test_memory_guard(self, monkeypatch):
        called: list = []
        monkeypatch.setattr(solver, "run_runner", lambda *a, **k: called.append(1) or ("p", None, []))
        monkeypatch.setattr(solver, "mem_available_mb", lambda: 300)

        status, out = solver.SolverService(_cfg(min_mem_mb=700)).handle_solve(_body(), "10.0.0.1")
        assert status == 503 and out["fail_code"] == "MEM_GUARD" and called == []

        # 闸值 0 = 关闭；非 Linux（读不到 MemAvailable）也自动失效
        status, out = solver.SolverService(_cfg(min_mem_mb=0)).handle_solve(_body(), "10.0.0.1")
        assert status == 200 and out["ok"] is True
        monkeypatch.setattr(solver, "mem_available_mb", lambda: None)
        status, out = solver.SolverService(_cfg(min_mem_mb=700)).handle_solve(_body(), "10.0.0.1")
        assert status == 200


class TestHttp:
    """真实 HTTP 往返：handler 接线（鉴权 → 校验 → 求解）端到端。"""

    @pytest.fixture
    def server(self, monkeypatch):
        monkeypatch.setattr(solver, "run_runner", lambda *a, **k: ("http-param", None, []))
        svc = solver.SolverService(_cfg())
        httpd = solver.SolverHTTPServer(("127.0.0.1", 0), solver._make_handler(svc))
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        yield httpd
        httpd.shutdown()
        httpd.server_close()

    def _call(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, data, headers or {})
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, json.loads(raw)

    def test_health_is_public_and_minimal(self, server):
        status, body = self._call(server.server_address[1], "GET", "/health")
        assert status == 200 and body["ok"] is True and body["busy"] == 0
        assert set(body) == {"ok", "version", "busy", "max_concurrency", "mem_available_mb"}

    def test_solve_requires_token_then_succeeds(self, server):
        port = server.server_address[1]
        status, body = self._call(port, "POST", "/solve", _body())
        assert status == 401 and "REMOTE_FATAL" in body["fail_code"]

        status, body = self._call(port, "POST", "/solve", _body(),
                                  {"Authorization": "Bearer unit-token",
                                   "Content-Type": "application/json"})
        assert status == 200 and body["ok"] is True and body["param"] == "http-param"

    def test_solve_rejects_bad_payload_with_422(self, server):
        status, body = self._call(server.server_address[1], "POST", "/solve", _body(proxy=""),
                                  {"Authorization": "Bearer unit-token"})
        assert status == 422 and "REMOTE_FATAL" in body["fail_code"]

    def test_oversized_body_is_422(self, server):
        """Content-Length 超上限：不读 body 直接拒（防内网误发把内存打满）。"""
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("POST", "/solve", b"x" * 100, {"Authorization": "Bearer unit-token",
                                                    "Content-Length": str(64 * 1024)})
        res = conn.getresponse()
        assert res.status == 422 and "Content-Length" in json.loads(res.read())["fail_code"]
        conn.close()

    def test_unknown_path_404(self, server):
        assert self._call(server.server_address[1], "GET", "/nope")[0] == 404

    def test_access_log_masks_proxy_password(self, server, capsys):
        self._call(server.server_address[1], "POST", "/solve", _body(),
                   {"Authorization": "Bearer unit-token"})
        out = capsys.readouterr().out
        line = json.loads(out.strip().splitlines()[-1])
        assert line["status"] == 200 and line["ok"] is True
        assert "tp-secret" not in out and "http-param" not in out
        assert line["proxy"].endswith(":***@10.144.144.32:9101")


def test_client_disconnect_is_one_line_not_traceback(capsys):
    """hub 先超时断开属正常收尾：handle_error 收口成一行 JSON，不刷 traceback。"""
    class _Srv(solver.SolverHTTPServer):
        def __init__(self):  # 不开端口，只测 handle_error
            pass

    srv = _Srv()
    for exc in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError(54, "reset")):
        try:
            raise exc
        except OSError:
            srv.handle_error(None, ("10.144.144.4", 5555))
    out = capsys.readouterr().out.strip().splitlines()
    assert [json.loads(ln)["err"] for ln in out] == ["BrokenPipeError", "ConnectionResetError"]
    assert all(json.loads(ln)["client"] == "10.144.144.4" for ln in out)


def test_runner_path_defaults_next_to_server():
    """求解器入口缺省与 server 同目录（部署只需拷 captcha_node 两件套）。"""
    cfg = solver.Config()
    assert cfg.runner == Path(solver.__file__).resolve().parent / "slidex_runner.py"
    assert cfg.max_concurrency >= 1
