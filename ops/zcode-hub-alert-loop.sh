#!/bin/bash
# zcode-hub 告警守护（2.7.71 → 2.7.95 加固）：进程失联 + opslog 关键故障模式 → TG @mangoqwqbot
# 模式沿用 zcode-egress-guard-loop.sh / inspect-daemon 门控（每键 6h 去重）
set -uo pipefail
DIR="${ZCODE_ALERT_DIR:-/root/.zcode-hub-alert}"
ENVF="$DIR/.env.tg"
STATE="$DIR/alert-state.json"
HUB="${ZCODE_HUB_URL:-http://127.0.0.1:8790}"
OPSLOG="${ZCODE_OPSLOG_PATH:-/data/zcode-hub/data/opslog.jsonl}"
HOST_LABEL="${ZCODE_HOST_LABEL:-$(hostname -s 2>/dev/null || echo google-vps-next)}"
TG_PROXIES="${ZCODE_TG_PROXIES:-10822 11030}"
COOLDOWN=21600   # 每键 6h 去重
INTERVAL=300
TG_TOKEN=$(grep '^INSPECT_TG_TOKEN=' "$ENVF" | cut -d= -f2-)
TG_CHAT=$(grep '^INSPECT_TG_CHAT_ID=' "$ENVF" | cut -d= -f2-)

tg_send() {  # $1=text
  local text="$1" P R
  for P in $TG_PROXIES; do
    R=$(curl -sm 20 -x "socks5h://127.0.0.1:$P" -o /tmp/zha_tg.json -w '%{http_code}' \
      "https://api.telegram.org/bot$TG_TOKEN/sendMessage" \
      --data-urlencode "chat_id=$TG_CHAT" --data-urlencode "text=$text" 2>/dev/null)
    [ "$R" = "200" ] && return 0
    sleep 2
  done
  # 兜底直连（海外机如 google-vps-next 本身可直达 Telegram API）
  R=$(curl -sm 20 --noproxy '*' -o /tmp/zha_tg.json -w '%{http_code}' \
    "https://api.telegram.org/bot$TG_TOKEN/sendMessage" \
    --data-urlencode "chat_id=$TG_CHAT" --data-urlencode "text=$text" 2>/dev/null)
  [ "$R" = "200" ] && return 0
  echo "$(date '+%F %T') TG send failed (HTTP=${R:-000})" >> "$DIR/alert-err.log"
  return 1
}

cooldown_ok() {  # $1=key —— 只读检查是否在 6h 去重窗口外
  [ -f "$STATE" ] || echo '{}' > "$STATE"
  local now
  now=$(date +%s)
  python3 - "$STATE" "$1" "$now" "$COOLDOWN" <<'PY'
import json, sys
p, k, now, cd = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
try:
    with open(p, "r", encoding="utf-8") as f:
        d = json.load(f)
except Exception:
    d = {}
last = int(d.get(k, 0) or 0)
sys.exit(0 if (now - last) >= cd else 1)
PY
}

cooldown_mark() {  # $1=key —— 仅在 tg_send 成功后原子落盘时间戳
  local now
  now=$(date +%s)
  python3 - "$STATE" "$1" "$now" <<'PY'
import json, os, sys
p, k, now = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    with open(p, "r", encoding="utf-8") as f:
        d = json.load(f)
except Exception:
    d = {}
d[k] = now
tmp = f"{p}.tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(d, f)
os.replace(tmp, p)
PY
}

alert() {  # $1=key $2=text
  if cooldown_ok "$1"; then
    if tg_send "$2"; then
      cooldown_mark "$1"
      echo "$(date '+%F %T') ALERT sent: $1" >> "$DIR/alert-sent.log"
    fi
  fi
}

DOWN=0
echo "$(date '+%F %T') zcode-hub alert loop started (interval ${INTERVAL}s, host=${HOST_LABEL}, hub=${HUB})"
while true; do
  # ① 进程存活探测：连续 2 轮失败才告警；恢复报平安
  M=$(curl -fsSm 8 --noproxy 127.0.0.1 "$HUB/meta" 2>/dev/null)
  if [ -z "$M" ]; then
    DOWN=$((DOWN + 1))
    [ $DOWN -ge 2 ] && alert "hub_down" "🔴 zcode-hub 进程失联（连续 $DOWN 轮 /meta 无响应，${HOST_LABEL} $(date '+%T')）"
  else
    [ $DOWN -ge 2 ] && tg_send "🟢 zcode-hub 进程恢复（${HOST_LABEL}: $M）" >/dev/null
    DOWN=0
  fi

  # ② opslog 关键故障模式（自上次处理点起，单次最多扫 3000 行防重复劳动）
  if [ -f "$OPSLOG" ]; then
    CUR_LAST=$(cat "$DIR/.last_ts" 2>/dev/null || echo "")
    if [ -n "$CUR_LAST" ]; then
      tail -c 2000000 "$OPSLOG" | python3 - "$CUR_LAST" <<'PY' > "$DIR/.alerts.out"
import json, sys

last = sys.argv[1]
mx = ""
matched = []
rows = []
for line in sys.stdin:
    try:
        x = json.loads(line)
    except Exception:
        continue
    if str(x.get("_ts", "")) > last:
        rows.append(x)

for x in rows[-3000:]:
    ts = str(x.get("_ts", ""))
    mx = max(mx, ts)
    m = " ".join(str(x.get("msg", "")).split())[:150]
    key = None
    if "人工介入" in m:
        key = "rebalance_manual"
    elif "升级禁用（第" in m:
        key = "risk_ban"
    elif "listener 探针连续" in m and "冷却" in m:
        key = "listener_dead"
    elif "本轮预算耗尽" in m or ("轮级预算" in m and "耗尽" in m):
        key = "claim_budget"
    elif m.startswith("<!>") and "无可用账号" in m:
        key = "pool_exhausted"
    if key:
        matched.append(f"{key}\x01{ts} {m}")

for item in matched:
    print(item)
if mx:
    print(f"LASTTS\x01{mx}")
PY
      NEW_LAST=""
      while IFS= read -r line; do
        key=${line%%$'\x01'*}
        body=${line#*$'\x01'}
        if [ "$key" = "LASTTS" ]; then NEW_LAST="$body"; continue; fi
        [ -z "$body" ] && continue
        alert "hub_$key" "🚨 zcode-hub [$key] (${HOST_LABEL})
$body"
      done < "$DIR/.alerts.out"
      [ -n "$NEW_LAST" ] && echo -n "$NEW_LAST" > "$DIR/.last_ts"
    else
      # 首轮只记录水位，不回扫历史
      T=$(tail -c 2000000 "$OPSLOG" | python3 - <<'PY'
import json, sys
mx = ""
for line in sys.stdin:
    try:
        x = json.loads(line)
    except Exception:
        continue
    mx = max(mx, str(x.get("_ts", "")))
print(mx)
PY
)
      echo -n "$T" > "$DIR/.last_ts"
    fi
  fi
  sleep "$INTERVAL"
done
