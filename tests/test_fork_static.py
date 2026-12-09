#!/usr/bin/env python3
"""不起服務的兩組檢查。

1. fork_layer.py 從 server.py 拿的每個名字，tools/upstream_check.py 都有在看。
   為什麼：docs/FORK-NOTES.md 寫「找不到 _perform_hot_restart 時 upstream_check 會提醒」，而監看名單裡其實沒有它
   （2026-12-09 Gemini 審查指出，本機 grep 證實）。名單是手寫的，fork_layer 多包一個函式時沒有任何東西提醒要補。
   這裡從 fork_layer.py 的語法樹取「它向 server.py 的全域拿了哪些名字」，跟名單對。
2. start.sh 啟動畫面用的兩個小函式（從 /health 取數目、看 cloudflared 的 log 有沒有被限流）。
   start.sh 整支跑起來會起服務與隧道，所以把標記之間那一段抽出來單獨 source。

寫入：只在系統暫存目錄放抽出來的片段與假的 log，跑完刪掉。
"""
from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SRC / "tools"))
import upstream_check as uc  # noqa: E402

_results: list[bool] = []
# fork_layer 從 server.py 的全域拿、但不是上游函式或常數的：mcp 是伺服器物件（hook A 自己檢查），
# DEFAULT_WORKSPACE 是 server.py 從 safety 匯入的。
NOT_WATCHED_ON_PURPOSE = {"mcp", "DEFAULT_WORKSPACE"}


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append(bool(ok))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


def names_taken_from_server(source: str) -> set[str]:
    """fork_layer.py 裡 ns.get("X")、ns["X"]，加上 ENTRY_POINTS 每列的第一欄與 _wrap_batch_read 裡的 name = "…"。"""
    tree = ast.parse(source)
    found: set[str] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "ns"
                and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            found.add(node.args[0].value)
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "ns"
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)):
            found.add(node.slice.value)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "ENTRY_POINTS" for t in targets) and isinstance(node.value, ast.Tuple):
                for row in node.value.elts:
                    if isinstance(row, ast.Tuple) and row.elts and isinstance(row.elts[0], ast.Constant):
                        found.add(str(row.elts[0].value))
            if (any(isinstance(t, ast.Name) and t.id == "name" for t in targets)
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                    and node.value.value.startswith("_")):
                found.add(node.value.value)
    return found


def watch_list() -> None:
    taken = names_taken_from_server((SRC / "fork_layer.py").read_text(encoding="utf-8"))
    check({"_perform_hot_restart", "_read_file_sync", "_batch_read_files_sync", "_START_SCRIPT"} <= taken and len(taken) >= 20,
          "前提：從 fork_layer.py 取得到它向 server.py 拿的名字（含重啟函式、入口函式、批次讀取）", str(sorted(taken)))
    watched = {name for _file, name in uc.WATCHED} | {name for _file, name in uc.WATCHED_NAMES}
    missing = sorted(taken - watched - NOT_WATCHED_ON_PURPOSE)
    check(not missing, "fork_layer.py 向 server.py 拿的名字，upstream_check 的監看名單都有", "名單漏了：" + "、".join(missing))

    # 名單上的每一個，現在的原始碼裡都找得到（名字打錯的話，上游檢查會一直報「上游已經沒有」而沒人當真）
    cache: dict[str, tuple[str, ast.Module | None]] = {}

    def load(filename: str) -> tuple[str, ast.Module | None]:
        if filename not in cache:
            text = (SRC / filename).read_text(encoding="utf-8")
            cache[filename] = (text, uc.parse(text))
        return cache[filename]

    gone = [f"{f}:{n}" for f, n in uc.WATCHED if uc.function_source(*load(f), n) is None]
    gone += [f"{f}:{n}" for f, n in uc.WATCHED_NAMES if uc.assigned_source(*load(f), n) is None]
    check(not gone, "監看名單上的函式與名稱，現在的原始碼裡都找得到", "找不到：" + "、".join(gone))
    doc = (SRC / "docs" / "FORK-NOTES.md").read_text(encoding="utf-8")
    check("_perform_hot_restart" in doc and ("server.py", "_perform_hot_restart") in uc.WATCHED,
          "FORK-NOTES 說會提醒的 _perform_hot_restart 真的在監看名單裡")

    # 上游替監看的名稱加型別標註時（`_X: bool = False`）不能報成「上游已經沒有」（2026-12-09 Gemini 核對指出）
    sample = "_PLAIN = 1\n_TYPED: bool = False\n_BARE: int\ndef _FUNC():\n    _INNER = 2\n"
    tree = uc.parse(sample)
    got = {name: uc.assigned_source(sample, tree, name) for name in ("_PLAIN", "_TYPED", "_BARE", "_FUNC", "_INNER", "_NONE")}
    check(got["_PLAIN"] == "_PLAIN = 1" and got["_TYPED"] == "_TYPED: bool = False" and got["_BARE"] == "_BARE: int",
          "assigned_source：一般賦值、帶型別標註的賦值、只有標註，都找得到", str(got))
    check(got["_FUNC"] is None and got["_INNER"] is None and got["_NONE"] is None,
          "assigned_source：函式名、函式裡的區域變數、不存在的名字都不算", str(got))


def start_sh_functions(tmp: Path) -> None:
    text = (SRC / "start.sh").read_text(encoding="utf-8")
    begin, end = text.find("# [fork-fn-begin]"), text.find("# [fork-fn-end]")
    check(0 <= begin < end, "前提：start.sh 裡找得到兩個標記之間的那一段")
    if not 0 <= begin < end:
        return
    snippet = tmp / "fn.sh"
    snippet.write_text(text[begin:end], encoding="utf-8")
    env = dict(os.environ, PYTHON_BIN=sys.executable)

    def sh(script: str) -> tuple[int, str]:
        r = subprocess.run(["/bin/bash", "-c", f'source "{snippet}"\n{script}'], env=env, capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout.strip()

    cases = [
        ('{"unreviewed_tools": 2, "ignored_roots": 0}', "unreviewed_tools", "2"),
        ('{"unreviewed_tools": 2, "ignored_roots": 0}', "ignored_roots", "0"),
        ('{"mode": "read-only"}', "unreviewed_tools", "0"),               # 舊版服務沒有這個欄位
        ('{"unreviewed_tools": "3"}', "unreviewed_tools", "0"),           # 不是整數
        ('{"unreviewed_tools": true}', "unreviewed_tools", "0"),          # 布林不算數目
        ('{"unreviewed_tools": -1}', "unreviewed_tools", "0"),
        ("", "unreviewed_tools", "0"),                                    # /health 沒回東西
        ("not json", "unreviewed_tools", "0"),
    ]
    got = [(sh(f"fork_health_count '{blob}' {key}")[1], want) for blob, key, want in cases]
    check(all(g == w for g, w in got), "start.sh：從 /health 取數目，取不到或不是非負整數都當 0", str(got))

    def limited(body: str) -> bool:
        log = tmp / "cf.log"
        log.write_text(body, encoding="utf-8")
        return sh(f'fork_tunnel_rate_limited "{log}"')[0] == 0

    yes = ["ERR Tunnelstore request failed: status 429\n", 'failed to request quick Tunnel: 429 Too Many Requests\n',
           "error: too many requests\n", "429\n"]
    no = ["2026-12-09T09:39:12Z INF Registered tunnel connection connIndex=0\n", "INF port=54290\n", "took 1.429s\n",
          "at 10:42:429\n", ""]
    check(all(limited(x) for x in yes), "start.sh：log 裡有 429 或 too many requests 算被限流", str([limited(x) for x in yes]))
    check(not any(limited(x) for x in no), "start.sh：時間、埠號、秒數裡的 429 不算", str([limited(x) for x in no]))
    check(sh(f'fork_tunnel_rate_limited "{tmp / "沒有這個檔"}"')[0] != 0, "start.sh：log 不存在不算被限流")


def main() -> int:
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-static-")))
    try:
        watch_list()
        start_sh_functions(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(_results)
    print(f"\ntest_fork_static.py: {passed}/{len(_results)} 通過")
    return 0 if _results and all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
