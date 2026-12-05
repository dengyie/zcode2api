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
#
# 2026-12-05 补 captcha_node/ 同步（发版盲区根修）：
#   事故：deploy-backend.sh 只同步 app/，captcha_node/ 从未进过发版包 → 线上
#   slidex_runner.py 冻结在 2026-11-16（8858B，sha 65c1741c），而 app/ 已到
#   2.7.95，**漂移 37 个版本**。线上 runner 缺外层 wait_for 硬截止 → 相位卡死时
#   被 app 侧 240s SIGKILL，SLIDEX_FAIL/stderr 全丢 → 日志只剩「归因不可得」，
#   claim 全线失败（2026-12-04 实弹）。根修：captcha_node/ 进发版范围。
#
#   同步口径（刻意**不**用换目录）：线上 captcha_node/ 有 node_modules/（89 个
#   包，npm i 一次要几分钟）与 dbg.js/dbg2.js/ipcheck.js（不在本仓），整目录 mv
#   会把它们连同 .old 一起丢掉。故只逐文件覆盖同步清单内的文件，每个文件
#   「写 .new 再 mv」原子替换；清单外文件与 node_modules/ 原样保留。
set -euo pipefail
HOST=google-vps-next
UNIT=gcp-zcode-hub
SRC="$(cd "$(dirname "$0")/.." && pwd)/app"
SRC_NODE="$(cd "$(dirname "$0")/.." && pwd)/captcha_node"
DST_APP=/data/zcode-hub/app
DST_NODE=/data/zcode-hub/captcha_node
TS=$(date +%Y%m%d_%H%M%S)

# captcha_node 同步清单：求解器与其运行时依赖。
#   slidex_runner.py —— 现役求解器（ZCODE_CAPTCHA_SOLVER=slidex，缺省）
#   page.html        —— runner 的 arm 页模板
#   solver_pw.js     —— puppeteer 回滚路线（ZCODE_CAPTCHA_SOLVER=pw）
#   solver.js        —— happy-dom 路线（ZCODE_CAPTCHA_SOLVER=legacy，已被风控全拒）
#   package.json / package-lock.json —— node 侧依赖锁
# 不含 node_modules/（线上 npm i 产物，重装代价大且与源码无关）与 dbg*.js
# （线上调试脚本，不在本仓）。
NODE_FILES="slidex_runner.py page.html solver_pw.js solver.js package.json package-lock.json"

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
    echo "→ 路由: mesh 直连 ${JUMP}（L1）"
    R() { ssh "$JUMP" "$@"; }
    ;;
esac

echo "→ 打包同步 app/ → $HOST:$DST_APP/app（备份=/data/zcode-hub/backups/$TS/）"
# COPYFILE_DISABLE + --no-xattrs：不带 macOS 的 ._ AppleDouble 与 xattr 头
# （口径对齐 deploy-captcha-solver.sh）。macOS tar 默认把扩展属性写进 pax
# 头并在解包时落成 ._<name> 旁路文件——app/ 与 captcha_node/ 会被污染出
# 一批线上不存在的垃圾文件，sha256 漂移守卫也会因多出来的成员误报。
COPYFILE_DISABLE=1 tar --no-xattrs -czf - --exclude='__pycache__' --exclude='data' --exclude='statics' -C "$(dirname "$SRC")" app \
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

echo "→ 同步 captcha_node/ → $HOST:$DST_NODE（逐文件原子替换；node_modules/ 与 dbg*.js 原样保留）"
# 打包：只收清单内文件。用 -T 文件列表而非命令行展开——tar 的 -C 只对第一个
# 成员生效，后续成员会相对当前目录解析，命令行展开会找不到文件。
NODE_LIST="$(mktemp)"
trap 'rm -f "$NODE_LIST"' EXIT
for f in $NODE_FILES; do
  [ -f "$SRC_NODE/$f" ] || { echo "✗ captcha_node 缺文件 $f" >&2; exit 1; }
  printf 'captcha_node/%s\n' "$f" >> "$NODE_LIST"
done
COPYFILE_DISABLE=1 tar --no-xattrs -czf - -C "$(dirname "$SRC_NODE")" -T "$NODE_LIST" | R "cat > /tmp/zcode-hub-node-$TS.tgz"

# 远端：先备份旧文件（回滚用），再逐个「写 .new → mv」原子替换。
R "
  set -e
  mkdir -p $DST_NODE
  mkdir -p /data/zcode-hub/backups/$TS/captcha_node
  rm -rf /tmp/zcode-hub-node-x-$TS
  mkdir -p /tmp/zcode-hub-node-x-$TS
  tar xzf /tmp/zcode-hub-node-$TS.tgz -C /tmp/zcode-hub-node-x-$TS --strip-components=1
  for f in $NODE_FILES; do
    [ -f /tmp/zcode-hub-node-x-$TS/\$f ] || { echo \"✗ 包内缺 \$f\" >&2; exit 1; }
    if [ -f $DST_NODE/\$f ]; then
      cp -a $DST_NODE/\$f /data/zcode-hub/backups/$TS/captcha_node/\$f
    fi
    cp /tmp/zcode-hub-node-x-$TS/\$f $DST_NODE/\$f.new
    chmod 644 $DST_NODE/\$f.new
    mv $DST_NODE/\$f.new $DST_NODE/\$f
  done
  rm -rf /tmp/zcode-hub-node-x-$TS
  rm -f /tmp/zcode-hub-node-$TS.tgz
"

# 漂移守卫：本地 sha256 与线上逐文件比对，任一不一致即**发版失败**。
# 事故原委（2026-12-04）：captcha_node/ 不在发版范围，线上 runner 冻结在
# 11-16 而 app/ 已 2.7.95，漂移 37 版且无人察觉——直到 claim 全线失败。
DRIFT=0
for f in $NODE_FILES; do
  LOCAL_SHA=$(shasum -a 256 "$SRC_NODE/$f" | cut -d' ' -f1)
  REMOTE_SHA=$(R "sha256sum $DST_NODE/$f" | awk '{print $1}')
  if [ "$LOCAL_SHA" != "$REMOTE_SHA" ]; then
    echo "✗ captcha_node 漂移: $f 本地=$LOCAL_SHA 线上=$REMOTE_SHA" >&2
    DRIFT=1
  fi
done
[ "$DRIFT" -eq 0 ] || { echo "✗ captcha_node 与本地不一致，发版中止（备份见 /data/zcode-hub/backups/$TS/）" >&2; exit 1; }
echo "  ✓ captcha_node sha256 一致（$(echo $NODE_FILES | wc -w | tr -d ' ') 个文件）"

echo "→ 重启 ${UNIT}（优雅停机，在途流最长等 300s）"
R "sudo -n supervisorctl restart $UNIT"
sleep 3
echo "→ 冒烟 /meta"
R "curl -s --noproxy 127.0.0.1 http://127.0.0.1:8790/meta"
echo
echo "✓ backend → $HOST:$DST_APP/app + $DST_NODE + 已重启（回滚: $DST_APP/app.old → app + sudo supervisorctl restart ${UNIT}；备份 /data/zcode-hub/backups/$TS/）"
