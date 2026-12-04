#!/usr/bin/env bash
# opslog 排障查询工具（2.7.64 → 2.7.95 加固）——一键过滤 zcode-hub 运维事件日志。
#
# 用法（在 google-vps-next 上执行；OPSLOG_FILE 缺省 = 线上数据目录）：
#   opslog-grep.sh                          # 尾部 50 行
#   opslog-grep.sh -t captcha               # 只看 captcha 模块
#   opslog-grep.sh -t claim -l warn         # claim 的全部告警
#   opslog-grep.sh -d 2026-11-18 -k DEGRADED  # 指定日期 + 关键词
#   opslog-grep.sh -n 200                   # 尾部 200 行
#   opslog-grep.sh -f                       # 跟随模式（tail -f）
#
# 输出为人类可读行（_ts [LEVEL] tag msg），亦可用 -r/--raw 输出原始 JSON。
set -euo pipefail

OPSLOG_FILE="${OPSLOG_FILE:-/data/zcode-hub/data/opslog.jsonl}"
TAG="" LEVEL="" KW="" DATE="" N=50 FOLLOW=0 RAW=0

while [ $# -gt 0 ]; do
  case "$1" in
    -t) [ $# -ge 2 ] || { echo "缺少 -t 参数" >&2; exit 2; }; TAG="$2"; shift 2 ;;
    -l) [ $# -ge 2 ] || { echo "缺少 -l 参数" >&2; exit 2; }; LEVEL="$2"; shift 2 ;;
    -k) [ $# -ge 2 ] || { echo "缺少 -k 参数" >&2; exit 2; }; KW="${KW:+$KW }$2"; shift 2 ;;
    -d) [ $# -ge 2 ] || { echo "缺少 -d 参数" >&2; exit 2; }; DATE="$2"; shift 2 ;;
    -n) [ $# -ge 2 ] || { echo "缺少 -n 参数" >&2; exit 2; }; N="$2"; shift 2 ;;
    -f) FOLLOW=1; shift ;;
    -r|--raw) RAW=1; shift ;;
    --) shift; break ;;
    -*) echo "未知选项: $1" >&2; exit 2 ;;
    *) break ;;
  esac
done
[ $# -gt 0 ] && KW="${KW:+$KW }$*"

[ -f "$OPSLOG_FILE" ] || { echo "opslog 不存在: $OPSLOG_FILE" >&2; exit 1; }

KW_LOW=$(printf '%s' "$KW" | tr '[:upper:]' '[:lower:]')
jq_filter='. as $e'
[ -n "$DATE" ]   && jq_filter="$jq_filter | select(\$e._ts | startswith(\$date))"
[ -n "$TAG" ]    && jq_filter="$jq_filter | select(\$e.tag == \$tag)"
[ -n "$LEVEL" ]  && jq_filter="$jq_filter | select(\$e.level == \$level)"
[ -n "$KW_LOW" ] && jq_filter="$jq_filter | select(\$e.msg | ascii_downcase | contains(\$kw))"

jq_args=(--arg date "$DATE" --arg tag "$TAG" --arg level "$LEVEL" --arg kw "$KW_LOW")

if [ "$RAW" = 1 ]; then
  if [ "$FOLLOW" = 1 ]; then
    tail -f "$OPSLOG_FILE" | jq -c "${jq_args[@]}" "$jq_filter"
  else
    jq -c "${jq_args[@]}" "$jq_filter" "$OPSLOG_FILE" | tail -n "$N"
  fi
else
  fmt='"\($e._ts) [\($e.level | ascii_upcase)] \($e.tag) \($e.msg)"'
  if [ "$FOLLOW" = 1 ]; then
    tail -f "$OPSLOG_FILE" | jq -r "${jq_args[@]}" "$jq_filter | $fmt"
  else
    jq -r "${jq_args[@]}" "$jq_filter | $fmt" "$OPSLOG_FILE" | tail -n "$N"
  fi
fi
