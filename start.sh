#!/bin/bash

set -u
umask 077

# Resolve real script directory even when invoked via symlink (compatible with macOS Bash 3.2)
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in
    /*) ;;
    *) SOURCE="$DIR/$SOURCE" ;;
  esac
done
SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
ENV_FILE="$SCRIPT_DIR/.env"

# Safe KEY=VALUE loader for .env (avoids arbitrary shell execution via `source`)
if [ -f "$ENV_FILE" ]; then
  while IFS= read -r raw_line || [ -n "$raw_line" ]; do
    line="${raw_line%$'\r'}"
    case "$line" in
      ''|\#*) continue ;;
    esac
    if [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      val="${BASH_REMATCH[2]}"
      # Strip matching surrounding single or double quotes
      if [[ "$val" =~ ^\"(.*)\"$ ]]; then
        val="${BASH_REMATCH[1]}"
      elif [[ "$val" =~ ^\'(.*)\'$ ]]; then
        val="${BASH_REMATCH[1]}"
      fi
      export "$key=$val"
    fi
  done < "$ENV_FILE"
fi

WORKSPACE_DIR="${LOCAL_MCP_WORKSPACE:-${GEMINI_MCP_WORKSPACE:-$HOME}}"
PORT="${MCP_PORT:-8765}"
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
SERVER_SCRIPT="$SCRIPT_DIR/server.py"
MCP_LOG="$SCRIPT_DIR/mcp-server.log"
CF_LOG="$SCRIPT_DIR/cloudflared.log"
ACTIVITY_LOG="$SCRIPT_DIR/activity.log"

MCP_PID=""
CF_PID=""
TAIL_PID=""

kill_with_fallback() {
  local pid="$1"
  if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
    return
  fi
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! kill -0 "$pid" 2>/dev/null; then
      wait "$pid" 2>/dev/null || true
      return
    fi
    sleep 0.2
  done
  kill -9 "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}

CLEANED_UP=0
cleanup() {
  if [ "$CLEANED_UP" -eq 1 ]; then
    return
  fi
  CLEANED_UP=1
  if [ -n "$TAIL_PID" ] || [ -n "$CF_PID" ] || [ -n "$MCP_PID" ]; then
    echo ""
    echo "正在安全关闭本地连接..."
    kill_with_fallback "$TAIL_PID"
    kill_with_fallback "$CF_PID"
    kill_with_fallback "$MCP_PID"
    echo "已断开连接，可以安全关闭窗口。"
  fi
}

on_signal() {
  cleanup
  exit 0
}

trap cleanup EXIT
trap on_signal INT TERM HUP

clear 2>/dev/null || true
echo "=================================================="
echo "   web-ai-local-mcp — 网页 AI 本地开发桥梁"
echo "=================================================="
echo ""

# Validate PORT
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "❌ 无效端口号：${PORT}（请在 .env 中设置 1-65535 之间的整数）"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

# 1. 检查工作目录是否存在（支持外接硬盘挂载检测）
if [ ! -d "$WORKSPACE_DIR" ]; then
  echo "❌ 未检测到项目目录（如使用外接硬盘，请先插上硬盘后重试）："
  echo "   $WORKSPACE_DIR"
  echo ""
  echo "💡 可在 .env 中设置 LOCAL_MCP_WORKSPACE=/你的项目路径"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi
echo "✅ 已检测到工作目录：$WORKSPACE_DIR"

# 2. 自动创建虚拟环境并安装依赖（首次运行或依赖残缺时自动修复，校验 Python >= 3.10）
if [ ! -x "$PYTHON_BIN" ] || ! "$PYTHON_BIN" -c "import mcp" >/dev/null 2>&1; then
  if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
    echo "❌ 需要 Python 3.10 或更高版本，请先安装（例如：brew install python@3.12）"
    read -r -p "按回车键关闭此窗口..."
    exit 1
  fi
  echo "📦 正在准备 Python 虚拟环境并安装依赖..."
  if [ ! -x "$PYTHON_BIN" ]; then
    python3 -m venv "$SCRIPT_DIR/.venv" || {
      rm -rf "$SCRIPT_DIR/.venv"
      echo "❌ 创建虚拟环境失败，请确认 Python 3.10+ 环境正常"
      read -r -p "按回车键关闭此窗口..."
      exit 1
    }
  fi
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt" || {
    echo "❌ 安装依赖失败，请检查网络连接后重试"
    read -r -p "按回车键关闭此窗口..."
    exit 1
  }
fi

# 3. 检查 cloudflared
CLOUDFLARED_BIN="$(command -v cloudflared || true)"
if [ -z "$CLOUDFLARED_BIN" ]; then
  for candidate in /opt/homebrew/bin/cloudflared /usr/local/bin/cloudflared; do
    if [ -x "$candidate" ]; then
      CLOUDFLARED_BIN="$candidate"
      break
    fi
  done
fi

if [ -z "$CLOUDFLARED_BIN" ]; then
  echo "❌ 未找到 cloudflared，请先安装：brew install cloudflared"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

# 4. 清理同端口旧实例（等待端口彻底释放）
EXISTING_PIDS="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$EXISTING_PIDS" ]; then
  for pid in $EXISTING_PIDS; do
    CMD_LINE="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if echo "$CMD_LINE" | grep -Fq "$SERVER_SCRIPT"; then
      echo "ℹ️  检测到旧的本地 MCP 服务 (PID $pid)，正在重启..."
      kill_with_fallback "$pid"
    else
      echo "❌ 本地端口 $PORT 已被其他程序占用（PID: $pid - ${CMD_LINE}）。"
      read -r -p "按回车键关闭此窗口..."
      exit 1
    fi
  done
fi

# 5. 获取或生成 32 位随机密钥
SECRET="$(LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --print-secret)"
if [ -z "$SECRET" ]; then
  echo "❌ 生成或读取 32 位随机密钥失败。"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

# 6. 启动本地 MCP 服务（兼容 macOS 默认 Bash 3.2 空数组展开）
BIND_HOST="${LOCAL_MCP_HOST:-0.0.0.0}"
echo "🚀 正在启动本地 MCP 服务 ($BIND_HOST:$PORT)..."
: > "$MCP_LOG"
EXTRA_ARGS=()
if [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "1" ] || [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "true" ]; then
  EXTRA_ARGS+=("--require-change-summary")
fi
if [ "${MCP_ALLOW_GUI_SUDO:-0}" = "1" ] || [ "${MCP_ALLOW_GUI_SUDO:-0}" = "true" ]; then
  EXTRA_ARGS+=("--allow-gui-sudo")
fi
LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --host "$BIND_HOST" --port "$PORT" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} > "$MCP_LOG" 2>&1 &
MCP_PID=$!

SERVER_READY=0
for _ in $(seq 1 40); do
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    break
  fi
  if curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && kill -0 "$MCP_PID" 2>/dev/null; then
    SERVER_READY=1
    break
  fi
  sleep 0.3
done

if [ "$SERVER_READY" -ne 1 ]; then
  echo "❌ 本地 MCP 服务启动失败，日志如下："
  tail -n 20 "$MCP_LOG" 2>/dev/null || true
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi
echo "✅ 本地 MCP 服务已就绪"
# 存取模式由 server.py 判定（唯一判準），這裡只從 /health 讀回來顯示，不在 shell 另寫一份
HEALTH_JSON="$(curl --noproxy '*' -fsS "http://127.0.0.1:${PORT}/health" 2>/dev/null || true)"
ACCESS_MODE="$(printf '%s' "$HEALTH_JSON" | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("mode",""))' 2>/dev/null || true)"
READ_ROOTS_N="$(printf '%s' "$HEALTH_JSON" | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("read_roots",""))' 2>/dev/null || true)"
# [fork-fn-begin] 下面兩個函式由 tests/test_fork_static.py 抽出來單獨測，改的時候連這兩行標記一起留著
# /health 的某個數目欄位；讀不到、不是非負整數都當 0（只用來決定要不要多印一行提醒）
fork_health_count() {
  local n
  n="$(printf '%s' "$1" | "$PYTHON_BIN" -c 'import json,sys
v = json.load(sys.stdin).get(sys.argv[1], 0)
print(v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0)' "$2" 2>/dev/null || true)"
  case "$n" in ''|*[!0-9]*) echo 0 ;; *) echo "$n" ;; esac
}
# cloudflared 的 log 裡有沒有被限流的跡象（2026-12-07 掛著公司 VPN 建隧道回 429；原文沒留，判準從寬）
fork_tunnel_rate_limited() {
  [ -f "$1" ] && grep -qiE '(^|[^0-9.:])429([^0-9]|$)|too many requests' "$1" 2>/dev/null
}
# [fork-fn-end]
UNREVIEWED_N="$(fork_health_count "$HEALTH_JSON" unreviewed_tools)"
IGNORED_ROOTS_N="$(fork_health_count "$HEALTH_JSON" ignored_roots)"
# 草稿收件（submit_draft）：on＝開著、refused＝MCP_DRAFT_DIR 有設但目錄沒通過檢查、其餘＝沒設
DRAFT_STATE="$(printf '%s' "$HEALTH_JSON" | "$PYTHON_BIN" -c 'import json,sys
d = json.load(sys.stdin)
print("on" if d.get("draft_intake") is True else ("refused" if d.get("draft_refused") is True else "off"))' 2>/dev/null || true)"
# [fork] 這個 fork 的服務一定會回存取模式。讀不到＝跑起來的不是 fork 的版本（fork_layer 的兩個接點在合併時掉了），
# 那就是沒有唯讀保護的上游版，不把它開到外面。
if [ -z "${ACCESS_MODE}" ]; then
  echo "❌ 本地服务的 /health 没有返回存取模式（mode）：server.py 里 fork_layer 的两个接点可能在合并上游时丢了。"
  echo "   为避免把没有只读保护的服务暴露到公网，隧道不启动。请先跑 tests/test_read_only.py 并检查 server.py。"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

# 7. 启动 Cloudflare 临时安全隧道（默认强制 HTTP/2 并豁免回环代理，避免 502/530）
echo "🌐 正在连接 Cloudflare 临时安全隧道（HTTP/2 模式），请稍等几秒..."
: > "$CF_LOG"
NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}" \
no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}" \
"$CLOUDFLARED_BIN" tunnel --no-autoupdate --protocol http2 --url "http://127.0.0.1:$PORT" > "$CF_LOG" 2>&1 &
CF_PID=$!

TUNNEL_BASE=""
for _ in $(seq 1 60); do
  if ! kill -0 "$CF_PID" 2>/dev/null; then
    break
  fi
  TUNNEL_BASE="$(grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
  if [ -n "$TUNNEL_BASE" ]; then
    break
  fi
  sleep 0.5
done

if [ -z "$TUNNEL_BASE" ]; then
  echo "❌ 未能获取到 Cloudflare 隧道网址，请检查网络或代理后重试。日志如下："
  if fork_tunnel_rate_limited "$CF_LOG"; then
    echo "⚠️  [fork] log 裡有被限流的跡象（429）。掛著公司 VPN 的話：先斷 VPN、等隧道建好再連回去；不要馬上連續重試。"
  fi
  tail -n 20 "$CF_LOG" 2>/dev/null || true
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

FULL_MCP_URL="${TUNNEL_BASE}/mcp/${SECRET}"
printf '%s' "$FULL_MCP_URL" | pbcopy 2>/dev/null || true

echo ""
echo "======================================================================"
echo "🎉 连接已成功启动！请把下面这整行网址粘贴到网页 AI 的自定义 MCP："
echo ""
echo "  $FULL_MCP_URL"
echo ""
echo "🔒 存取模式：${ACCESS_MODE:-unknown}（read-only＝沒有寫檔、跑命令、寫記憶的工具；要開放請在 .env 設 MCP_READ_ONLY=0 後重啟）"
echo "📂 可讀範圍：${READ_ROOTS_N:-unknown} 個根（工作區加上 .env 的 MCP_READ_ROOTS；清單印在 mcp-server.log 開頭）"
if [ "$DRAFT_STATE" = "on" ]; then
  echo "📥 草稿收件：開（網頁 AI 可用 submit_draft 在 MCP_DRAFT_DIR 那個目錄新增文字檔，不覆蓋、不套用；目錄印在 mcp-server.log 開頭）"
elif [ "$DRAFT_STATE" = "refused" ]; then
  echo "⚠️  MCP_DRAFT_DIR 有設，但草稿收件沒開（原因：grep 'Draft intake' mcp-server.log）"
fi
if [ "$UNREVIEWED_N" != "0" ]; then
  echo "⚠️  上游有 ${UNREVIEWED_N} 個標成唯讀的新工具還沒審過，唯讀模式沒有開放（名單：grep 'NEW tool' mcp-server.log）"
fi
if [ "$IGNORED_ROOTS_N" != "0" ]; then
  echo "⚠️  MCP_READ_ROOTS 有 ${IGNORED_ROOTS_N} 項不是絕對路徑，被忽略了（哪幾項：grep 'entry ignored' mcp-server.log）"
fi
echo ""
echo "📋 （macOS 已自动复制到剪贴板，建议等待 5～10 秒 DNS 生效后再粘贴连接）"
echo ""
echo "👀 本机实时改动监控页（仅限本机浏览器打开，支持按项目筛选与红绿 Diff）："
echo "  http://127.0.0.1:${PORT}/activity"
echo ""
echo "💡 提示："
echo "  1. Gemini 网页版不支持直接修改已有 MCP 网址，重开隧道后需先删除旧连接再重新添加。"
echo "  2. 连上后建议将关联应用权限设为「始终允许」，避免每次操作反复弹窗。"
echo "  3. 用完按 Control + C 或直接关闭此窗口即可安全断开。"
echo "======================================================================"
echo ""
case "$(printf '%s' "${MCP_TERMINAL_LOG_ALL:-1}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" in
  0|false|no|off)
    echo "📡 实时操作播报（当前仅显示修改、写入、命令与报错；设 MCP_TERMINAL_LOG_ALL=1 可显示全部操作）："
    ;;
  *)
    echo "📡 实时操作播报（网页 AI 读写文件、搜索、查记忆或执行命令都会实时显示在下方）："
    ;;
esac
echo ""

touch "$ACTIVITY_LOG"
tail -n 0 -F "$ACTIVITY_LOG" &
TAIL_PID=$!

# 同时监控本地 MCP 服务与 Cloudflare 隧道，任一异常退出即提示并清理
while true; do
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    echo ""
    echo "⚠️  本地 MCP 服务已意外退出，日志最后 15 行："
    tail -n 15 "$MCP_LOG" 2>/dev/null || true
    break
  fi
  if ! kill -0 "$CF_PID" 2>/dev/null; then
    echo ""
    echo "⚠️  Cloudflare 隧道已退出。"
    break
  fi
  sleep 2
done
read -r -p "按回车键关闭此窗口..."
