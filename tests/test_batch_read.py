#!/usr/bin/env python3
"""batch_read_files 的 fork 包裝（fork_layer._wrap_batch_read）：先取上游會讀的前 N 個、拒絕範圍外的、再由小到大排。

為什麼要排：上游把預算照「剩下的 ÷ 剩下的檔數」從前往後分，大檔排前面會被切、後面的小檔把預算剩下來
（2026-12-09 實測）。這支在副本裡直接呼叫 server._batch_read_files_sync（就是工具交給工作執行緒的那個函式），
不起服務；對照組用 functools.wraps 留下的 __wrapped__（沒包的上游原版）跑同一組輸入，證明這組樣本分得出差別。

寫入：只在系統暫存目錄建副本與假檔案，跑完刪掉；不碰這裡的 .env 與活動紀錄。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
PY = os.environ.get("PYTHON_BIN") or str(SRC / ".venv" / "bin" / "python")
_results: list[bool] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append(bool(ok))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


# 子行程裡跑的程式：照 argv 的 JSON 呼叫包過的與沒包的兩個版本，回每個區塊的路徑順序、有沒有被切、整段文字。
PROG = r'''
import json, re, sys
import server
spec = json.loads(sys.argv[1])
fn = server._batch_read_files_sync
if spec.get("raw"):
    fn = fn.__wrapped__
out = fn(spec["files"], spec.get("budget", 65536), "", "")
order, cut = [], []
for block in re.split(r"\n=== \[\d+/\d+\] ", out)[1:]:
    path = block.split(" ===", 1)[0]
    order.append(path)
    if "单文件预算截断" in block or "继续读取请传" in block[-400:]:
        cut.append(path)
print(json.dumps({"order": order, "cut": cut, "text": out}))
'''


def write_lines(path: Path, n_bytes: int) -> Path:
    """約 n_bytes 的純文字檔（每行 64 個字元，內容帶檔名方便認）。"""
    line = (path.stem + "-" + "x" * 64)[:63] + "\n"
    path.write_text(line * max(1, n_bytes // len(line)), encoding="utf-8")
    return path


def run(code: Path, ws: Path, read_only: str, spec: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_") and k != "LOCAL_MCP_WORKSPACE"}
    env.update(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ONLY=read_only, PYTHONDONTWRITEBYTECODE="1", HOME=str(ws.parent / "home"))
    r = subprocess.run([PY, "-B", "-c", PROG, json.dumps(spec)], cwd=code, env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return {"order": [], "cut": [], "text": f"<子行程失敗 rc={r.returncode}> {r.stderr[-400:]}"}
    return json.loads(r.stdout.strip().splitlines()[-1])


def main() -> int:
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-batch-")))
    try:
        code = base / "code"
        shutil.copytree(SRC, code, ignore=shutil.ignore_patterns(
            ".git", ".venv", "venv", "__pycache__", "logs", "tests", ".env", ".env.secrets", ".mcp_secret", "*.log", "*.jsonl"))
        ws = base / "ws"
        ws.mkdir()
        (base / "home").mkdir()
        outside = base / "outside"
        outside.mkdir()
        small = [write_lines(ws / f"s{i}.txt", 5000) for i in range(1, 6)]
        big = write_lines(ws / "big.txt", 18000)
        huge = write_lines(ws / "huge.txt", 100000)
        secret = write_lines(outside / "secret.txt", 3000)
        name = lambda p: str(p)  # noqa: E731

        # ── 1. 由大到小給：包過的不切、順序變成由小到大；對照組（上游原版）同一組輸入會切 ──
        files = [name(big)] + [name(p) for p in small]
        raw = run(code, ws, "0", {"files": files, "raw": True})
        check(raw["cut"] == [name(big)], "對照組：上游原版吃同一組（大檔排第一）會把大檔切掉（樣本分得出差別）", str(raw["cut"]))
        got = run(code, ws, "0", {"files": files})
        check(got["cut"] == [] and len(got["order"]) == 6, "可寫模式：包過之後六個都沒被切", f"cut={got['cut']} n={len(got['order'])}")
        check(got["order"][-1] == name(big) and got["order"][:5] == [name(p) for p in small],
              "可寫模式：輸出順序由小到大（大檔排到最後，同大小的照原順序）", str(got["order"]))
        ro = run(code, ws, "", {"files": files})
        check(ro["cut"] == [] and ro["order"][-1] == name(big), "唯讀模式：一樣排序、一樣不切", f"cut={ro['cut']} order={ro['order']}")

        # ── 2. 超過上限：只讀原清單的前 6 個，第 7、8 個不讀，並且講明 ──
        # 第 7 個放一個小檔：排序若在截前 6 個之前做，它會擠掉 big 被讀到（big 不見、s2 出現兩次）
        eight = [name(p) for p in small] + [name(big), name(small[1]), name(huge)]
        got = run(code, ws, "0", {"files": eight})
        check(len(got["order"]) == 6 and name(huge) not in got["order"] and sorted(got["order"]) == sorted(eight[:6]),
              "超過上限：讀的就是原清單的前 6 個（排序不改變讀哪幾個）", str(got["order"]))
        check("其餘 2 個沒讀" in got["text"], "超過上限：回覆講明其餘 2 個沒讀", got["text"][-200:])

        # ── 3. 唯讀模式：範圍外的排第一，被拒；不會因此把第 7 個補進來 ──
        seven = [name(secret)] + [name(p) for p in small] + [name(big)]
        got = run(code, ws, "", {"files": seven})
        check(got["text"].count("安全攔截") == 1 and name(secret) not in got["order"],
              "唯讀：範圍外的那一個回拒絕訊息、沒有被讀", got["text"][-300:])
        check(len(got["order"]) == 5 and name(big) not in got["order"],
              "唯讀：前 6 個裡拒掉 1 個，只讀剩下 5 個，第 7 個（big）沒有補進來", str(got["order"]))
        check("其餘 1 個沒讀" in got["text"], "唯讀：第 7 個沒讀，回覆講明", got["text"][-200:])

        # ── 4. 指定行範圍的大檔照估的量排序：只讀 20 行的 huge 排到 5 KB 的小檔前面 ──
        mixed = [name(p) for p in small[:3]] + [{"path": name(huge), "start_line": 1, "end_line": 20}]
        got = run(code, ws, "0", {"files": mixed})
        check(got["order"] and got["order"][0] == name(huge) and got["cut"] == [],
              "行範圍：100 KB 的檔只讀 20 行，照估的量排第一、沒被切", f"order={got['order']} cut={got['cut']}")
        whole = [name(huge)] + [name(p) for p in small[:3]]
        got = run(code, ws, "0", {"files": whole})
        check(got["order"] and got["order"][-1] == name(huge), "對照：同一個檔整份讀時排到最後", str(got["order"]))

        # ── 5. 沒有任何有效路徑：照上游自己的錯誤訊息回 ──
        got = run(code, ws, "0", {"files": ["", {"path": "  "}]})
        check("错误" in got["text"] and got["order"] == [], "沒有有效路徑：回上游自己的錯誤訊息", got["text"][:160])
    finally:
        shutil.rmtree(base, ignore_errors=True)
    passed = sum(_results)
    print(f"\ntest_batch_read.py: {passed}/{len(_results)} 通過")
    return 0 if _results and all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
