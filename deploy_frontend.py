#!/usr/bin/env python3
"""zcode-hub 前端一键发版：bump version → 统一 ?v= 缓存参数 → tar/scp google-vps-next → 原子换目录。

用法：python deploy_frontend.py [--skip-push] [--host HOST]
版本参数 ?v= 自动同步 frontend/version，杜绝手动维护漂移；跨 Windows/POSIX 安全。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).parent
VER_FILE = ROOT / "frontend" / "version"
DST = "/data/zcode-hub/frontend"


def run(args: list[str], *, check: bool = True) -> str:
    print("+", " ".join(args))
    r = subprocess.run(args, cwd=str(ROOT), capture_output=True, text=True)
    if r.stdout.strip():
        print(r.stdout.strip())
    if r.returncode != 0 and check:
        sys.exit(f"FAILED: {' '.join(args)}\n{r.stderr}")
    return r.stdout.strip()


def pick_host(explicit: str | None) -> str:
    if explicit:
        return explicit
    for cand in ("mesh-google", "google-vps-next"):
        r = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", cand, "true"],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0:
            return cand
    sys.exit("FAILED: 无法直连 mesh-google 或 google-vps-next，请用 --host 指定或使用 scripts/deploy-frontend.sh")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="zcode-hub 前端一键发版")
    parser.add_argument("--skip-push", action="store_true", help="跳过 git push")
    parser.add_argument("--host", help="SSH 目标主机别名（默认自动探测 mesh-google / google-vps-next）")
    args = parser.parse_args(argv)

    old = VER_FILE.read_text(encoding="utf-8").strip()
    parts = old.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    new = ".".join(parts)
    VER_FILE.write_text(new + "\n", encoding="utf-8")
    print(f"version {old} -> {new}")

    # 统一本地引用缓存参数（css/vendor/js 三类本地资源）
    n = 0
    for rel in (ROOT / "frontend" / "admin").rglob("*.html"):
        t = rel.read_text(encoding="utf-8")
        t = re.sub(r'(href="css/app\.css)\?v=[\w.]+"', r"\1?v=" + new + '"', t)
        t = re.sub(r'(src="(?:vendor|js)/[A-Za-z0-9_]+\.js)\?v=[\w.]+"', r"\1?v=" + new + '"', t)
        t = re.sub(r'(href="css/app\.css)"', r"\1?v=" + new + '"', t)
        t = re.sub(r'(src="(?:vendor|js)/[A-Za-z0-9_]+\.js)"', r"\1?v=" + new + '"', t)
        if "?v=" + new in t:
            n += t.count("?v=" + new)
            rel.write_text(t, encoding="utf-8")
    print(f"cache-bust refs -> ?v={new}: {n}")

    run(["git", "add", "frontend/"], check=False)
    run(["git", "commit", "-m", f"chore(frontend): release {new}"], check=False)
    if not args.skip_push:
        run(["git", "push", "origin", "main"], check=False)

    host = pick_host(args.host)
    remote_tmp = f"/tmp/zcode-hub-fe-{time.strftime('%Y%m%d_%H%M%S')}.tgz"
    with tempfile.TemporaryDirectory() as td:
        local_tgz = Path(td) / "frontend.tgz"
        with tarfile.open(local_tgz, "w:gz") as tf:
            tf.add(
                ROOT / "frontend",
                arcname="frontend",
                filter=lambda ti: None if ti.name.endswith(".DS_Store") else ti,
            )
        run(["scp", "-q", str(local_tgz), f"{host}:{remote_tmp}"])

    remote_script = (
        "set -e; "
        f"rm -rf {DST}.new; mkdir -p {DST}.new; "
        f"tar xzf {remote_tmp} -C {DST}.new --strip-components=1; "
        f"rm -rf {DST}.old; mv {DST} {DST}.old; "
        f"mv {DST}.new {DST} || {{ mv {DST}.old {DST}; exit 1; }}; "
        f"rm -f {remote_tmp}; "
        f"echo 版本=$(cat {DST}/version); "
        "curl -sf --noproxy 127.0.0.1 -o /dev/null -w 'accounts.html HTTP %{http_code}\\n' http://127.0.0.1:8790/admin/accounts.html"
    )
    run(["ssh", host, remote_script])
    print("deployed")


if __name__ == "__main__":
    main()
