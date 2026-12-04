#!/bin/bash
# zcode-hub 远程验证码求解服务启动脚本（supervisord 调用；配置在 ./env）——2026-12-05
# 源码/配置/依赖锁在本目录（/personal NAS 持久卷）；venv 放 /data 本地盘（NFS 上
# import 慢），pod 重建丢失时自举重建（pip 走 /etc/pip.conf 清华镜像 + 代理）。
set -euo pipefail
BASE=/personal/zcode-captcha-solver
VENV=/data/zcode-captcha-solver/venv
PY=/root/.local/bin/python3.11

set -a; source "$BASE/env"; set +a

if [ ! -x "$VENV/bin/python" ] || ! "$VENV/bin/python" -c "import playwright, slidex, cv2" >/dev/null 2>&1; then
  echo "[solver] venv 缺失/损坏，自举重建 → $VENV" >&2
  rm -rf "$VENV"
  mkdir -p "$(dirname "$VENV")"
  "$PY" -m venv "$VENV"
  "$VENV/bin/pip" install --disable-pip-version-check -q -r "$BASE/requirements.txt"
fi
cd "$BASE/app"
exec "$VENV/bin/python" -B solver_server.py
