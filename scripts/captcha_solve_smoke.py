"""远程验证码求解冒烟 —— 经 hub **自己的代码路径**解一枚验证码（只解不提交）。

背景（2026-12-05，v2.7.96）：验证码求解卸载到 tebi 求解机后，`/health` 只能证明
求解机进程活着；这条脚本走 `CaptchaManager.get_verify_param` → `_remote_solver_alive`
→ `_run_solver_remote` 全链路（生产 env + 真实账号的 TP 网关代理 URL），验证
「hub → mesh → 求解机 → 同出口求解」整条链。**只求解、不提交 claim**：解出的
verifyParam 直接丢弃，对上游只产生一次验证码挑战。

设计约束（刻意为之）：
  - 必须加载生产 env（`source /data/zcode-hub-env`）——`ZCODE_CAPTCHA_SOLVER`
    / `ZCODE_CAPTCHA_REMOTE_URL` / 并发上限都来自这里；缺了就是另一套配置；
  - 不打印任何凭证：账号代理 URL 由 `egress.account_proxy` 现算，只输出参数摘要
    与结果长度；
  - 独立进程跑（不进 hub 进程）：只读 store，不改库；退出码 0 = 解出，非 0 = 失败。

用法（google-vps-next，需 root：venv 与 accounts.db 都是 root 可读）::

    sudo -n bash -c 'set -a; source /data/zcode-hub-env; set +a; \
      cd /data/zcode-hub/app && ZCODE_DATA_DIR=/data/zcode-hub/data \
      PYTHONPATH=/data/zcode-hub/app \
      /data/zcode-hub/venv/bin/python /tmp/captcha_solve_smoke.py <账号名>'

失败归因看文案（与 `app/captcha.py` 口径一致）：
  - `远程求解服务不可用（求解机 /health 探测失败）` → 求解机没起 / mesh 不通
    （tebi 本机查 `supervisorctl status zcode-captcha-solver` + `curl 127.0.0.1:9120/health`）
  - `REMOTE_FATAL: 求解机拒绝 HTTP 401` → 两端口令不一致（求解机 `SOLVER_TOKEN`
    vs hub `ZCODE_CAPTCHA_REMOTE_TOKEN`）
  - `REMOTE_BUSY` → 求解机并发槽/内存闸值顶满（看求解机 `/health` 的 busy / mem）
  - `求解进程超时` / `slidex 求解未果（F0xx）` / `DEGRADED` → 求解机正常但这个
    出口/环境解不出（看求解机日志 `/personal/zcode-captcha-solver/logs/out.log`）
"""

from __future__ import annotations

import asyncio
import sys
import time

from app import egress, settings
from app.captcha import CaptchaManager
from app.store import store


async def main(name: str) -> int:
    print("mode:", settings.CAPTCHA_SOLVER_MODE, "| url:", settings.CAPTCHA_REMOTE_URL,
          "| max_concurrency:", settings.CAPTCHA_MAX_CONCURRENT_SOLVES)
    print("burst:", settings.CLAIM_BURST_INTERVAL, settings.CLAIM_BURST_HOURS,
          settings.CLAIM_BURST_WINDOW,
          "| claim:", store.claim_round_interval(), store.claim_round_hours())
    acc = next((a for a in store.list_accounts("zai") if a.name == name), None)
    if acc is None:
        print("account not found:", name)
        return 2
    proxy = egress.account_proxy(acc)
    print("account:", acc.name, "status:", acc.status, "proxy:", "bound" if proxy else "NONE（直连出口，远程模式会响亮失败）")
    started = time.monotonic()
    try:
        param, region = await CaptchaManager().get_verify_param(proxy, proxy=proxy, retries=1)
    except Exception as err:  # noqa: BLE001 - 冒烟脚本：归因文案原样输出
        print(f"remote solve FAILED: {type(err).__name__}: {err} wall={time.monotonic() - started:.1f}s")
        return 1
    print(f"remote solve ok: len={len(param)} region={region} wall={time.monotonic() - started:.1f}s")
    return 0


sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "")))
