#!/bin/bash
# 远程验证码求解服务发版（2026-12-05）：同步 captcha_node 三件套到求解机并重启。
# 用法: scripts/deploy-captcha-solver.sh        （求解机缺省 tebi，可用 SOLVER_HOST 覆盖）
#
# 背景：hub 迁 google-vps-next（e2-micro 958MiB / 0.25 vCPU）后本机 Chromium 求解
# 恒超 240s 被 SIGKILL，活动套餐看得见领不了。hub 侧 ZCODE_CAPTCHA_SOLVER=remote 时
# 求解卸载到内网求解机（tebi mesh 10.144.144.32:9120，token 出口 = 请求出口铁律不变）。
#
# 首次部署须先按 ops/README.md「远程验证码求解服务」手工初始化目录 / env（含口令，
# 不进仓库）/ supervisor 单元；本脚本只管同步代码 + 重启 + 健康检查。
# 回滚：/personal/zcode-captcha-solver/app.bak-<ts>/ 换回 app + supervisorctl restart。
set -euo pipefail
HOST="${SOLVER_HOST:-tebi}"
UNIT=zcode-captcha-solver
BASE=/personal/zcode-captcha-solver
# 健康检查打求解机本机回环：tebi 是 EasyTier no_tun（用户态），pod 内到不了自己的
# 虚拟 IP 10.144.144.32；mesh 侧可达性另由 hub 主机复核。
HEALTH_URL="${SOLVER_HEALTH_URL:-http://127.0.0.1:9120/health}"
MESH_HEALTH_URL="${SOLVER_MESH_HEALTH_URL:-http://10.144.144.32:9120/health}"
HUB_HOST="${SOLVER_HUB_HOST:-google-vps-next}"
SRC="$(cd "$(dirname "$0")/.." && pwd)/captcha_node"
FILES="solver_server.py slidex_runner.py page.html"
TS=$(date +%Y%m%d_%H%M%S)

for f in $FILES; do
  [ -f "$SRC/$f" ] || { echo "✗ 缺 $SRC/$f"; exit 1; }
done

echo "→ 同步 captcha_node/{${FILES// /,}} → ${HOST}:${BASE}/app（备份 app.bak-${TS}/）"
# COPYFILE_DISABLE + --no-xattrs：不带 macOS 的 ._ AppleDouble 与 xattr 头
COPYFILE_DISABLE=1 tar --no-xattrs -czf - -C "$SRC" $FILES \
  | ssh "$HOST" "cat > /tmp/zcode-solver-$TS.tgz"

ssh "$HOST" "
  set -e
  [ -d $BASE/app ] || { echo '✗ $BASE/app 不存在：先按 ops/README.md 初始化'; exit 1; }
  [ -f $BASE/env ] || { echo '✗ $BASE/env 不存在：先按 ops/README.md 初始化'; exit 1; }
  cp -a $BASE/app $BASE/app.bak-$TS
  rm -rf $BASE/app.new && mkdir -p $BASE/app.new
  tar xzf /tmp/zcode-solver-$TS.tgz -C $BASE/app.new
  rm -f /tmp/zcode-solver-$TS.tgz
  chown -R root:root $BASE/app.new && chmod 755 $BASE/app.new && chmod 644 $BASE/app.new/*
  # 先挪走旧 app 再就位（app 已备份到 app.bak-<ts>）：对已存在目录 mv 会变成子目录
  mv $BASE/app $BASE/app.prev && mv $BASE/app.new $BASE/app && rm -rf $BASE/app.prev
  # 只留最近 3 份备份（NAS 持久卷，不积攒）
  ls -dt $BASE/app.bak-* 2>/dev/null | tail -n +4 | xargs -r rm -rf
  echo '→ 重启 ${UNIT}（停服会主动清场在飞求解进程）'
  if supervisorctl status $UNIT >/dev/null 2>&1; then
    supervisorctl restart $UNIT
  else
    supervisorctl update $UNIT   # 首次：autostart=true 直接拉起（只动本单元）
  fi
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    curl -sf --noproxy '*' --max-time 2 $HEALTH_URL >/dev/null && break
    sleep 1
  done
  supervisorctl status $UNIT
  curl -s --noproxy '*' --max-time 3 $HEALTH_URL || echo '✗ 求解机 /health 15s 内未就绪'
  echo
"

echo "→ 冒烟（hub 主机经 mesh 访问求解机）$MESH_HEALTH_URL"
ssh -o ConnectTimeout=8 "$HUB_HOST" "curl -s --max-time 6 --noproxy '*' $MESH_HEALTH_URL" \
  || echo "✗ hub 主机经 mesh 访问求解机失败（查 EasyTier / 端口）"
echo
echo "✓ solver → ${HOST}:${BASE}/app + 已重启（回滚: ${BASE}/app.bak-${TS}/ → app + supervisorctl restart ${UNIT}）"
