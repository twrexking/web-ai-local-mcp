#!/bin/bash
# 一次跑完 fork 的十二支回歸；任一支有紅就結束碼 1。
# 用法：tests/run-all.sh            （用 repo 自己的 .venv）
#       PYTHON_BIN=/path/to/python tests/run-all.sh   （在沒有 .venv 的 worktree 裡跑）
# 寫入：只在系統暫存目錄建副本與假的家目錄，跑完刪掉；不碰這裡的 .env、密鑰與活動紀錄。
cd "$(dirname "$0")/.." || exit 2
PY="${PYTHON_BIN:-.venv/bin/python}"
if ! "$PY" -c 'import mcp' 2>/dev/null; then
  echo "找不到可用的 Python（${PY}）或裡面沒有 mcp 套件；用 PYTHON_BIN 指定。" >&2
  exit 2
fi
rc=0
for t in test_fork_static test_read_only test_rule_reminder test_read_roots test_local_only test_hot_reload test_batch_read test_prep_review test_review_mask test_fork_stats test_fork_git test_draft; do
  "$PY" "tests/${t}.py" || rc=1
done
exit "$rc"
