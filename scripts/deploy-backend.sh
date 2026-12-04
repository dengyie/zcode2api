#!/bin/bash
# 后端发版：同步 app/ 代码到生产主机并重启服务（supervisor 优雅停机，stopwaitsecs=300）
# 用法: scripts/deploy-backend.sh
#
# ⚠️ 生产主机沿革：pxed（冻结）→ tebi（2026-11-13）→ google-vps-next（2026-12-04，
# tebi OOM 恶化割接；tebi 8 个 zcode-* 单元已 stop+autostart=false 保留可回滚）。
# 2026-11-25 去 pxed 跳板单点（pxed 容器半死事故）：L1 mesh 直连优先（Mac 本身
# 在 mesh .100），不通再按候选列表降级跳板（mesh-tencent → tebi）。
# 同步走 tar 管道（repo app/ → /data/zcode-hub/app/app，嵌套映射），
# 部署前自动备份到 /data/zcode-hub/backups/<ts>/，.old 目录保留上一版可回滚。
# 新 VM supervisor socket 为 root 0700，supervisorctl 走 sudo（mango sudo 密码）。
set -euo pipefail
HOST=google-vps-next
UNIT=gcp-zcode-hub
SRC="$(cd "$(dirname "$0")/.." && pwd)/app"
DST_APP=/data/zcode-hub/app
TS=$(date +%Y%m%d_%H%M%S)

# 选路：L1 直连优先（mesh-google 或 google-vps-next），失败按候选跳板逐个试（去单 VM 依赖）
pick_route() {
  for h in mesh-google "$HOST"; do
    if ssh -o ConnectTimeout=8 -o BatchMode=yes "$h" true 2>/dev/null; then
      echo "$h"; return
    fi
  done
  for j in mesh-tencent tebi; do
    if ssh -o ConnectTimeout=8 -o BatchMode=yes "$j" true 2>/dev/null; then
      echo "jump:$j"; return
    fi
  done
  echo "" # 全挂，由调用方报错
}

[ -d "$SRC" ] || { echo "✗ 找不到 $SRC"; exit 1; }

JUMP="$(pick_route)"
[ -n "$JUMP" ] || { echo "✗ google-vps-next 与全部跳板候选(mesh-tencent/tebi)均不可达"; exit 1; }
case "$JUMP" in
  jump:*)
    JH="${JUMP#jump:}"
    echo "→ 路由: 经跳板 $JH → ${HOST}（L1 直连不可用，已降级）"
    R() { ssh -J "$JH" "$HOST" "$@"; }
    ;;
  *)
    echo "→ 路由: mesh 直连 $JUMP（L1）"
    R() { ssh "$JUMP" "$@"; }
    ;;
esac

echo "→ 打包同步 app/ → $HOST:$DST_APP/app（备份=/data/zcode-hub/backups/$TS/）"
tar czf - --exclude='__pycache__' --exclude='data' --exclude='statics' -C "$(dirname "$SRC")" app \
  | R "cat > /tmp/zcode-hub-app-$TS.tgz"

R "
  set -e
  mkdir -p /data/zcode-hub/backups/$TS
  cp -a $DST_APP/app/. /data/zcode-hub/backups/$TS/
  rm -rf $DST_APP/app.new
  mkdir -p $DST_APP/app.new
  tar xzf /tmp/zcode-hub-app-$TS.tgz -C $DST_APP/app.new --strip-components=1
  rm -rf $DST_APP/app.old
  mv $DST_APP/app $DST_APP/app.old
  mv $DST_APP/app.new $DST_APP/app
  rm -f /tmp/zcode-hub-app-$TS.tgz
"

echo "→ 重启 ${UNIT}（优雅停机，在途流最长等 300s）"
R "sudo -n supervisorctl restart $UNIT"
sleep 3
echo "→ 冒烟 /meta"
R "curl -s --noproxy 127.0.0.1 http://127.0.0.1:8790/meta"
echo
echo "✓ backend → $HOST:$DST_APP/app + 已重启（回滚: $DST_APP/app.old → app + sudo supervisorctl restart $UNIT；备份 /data/zcode-hub/backups/$TS/）"
