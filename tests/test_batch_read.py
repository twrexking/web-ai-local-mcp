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


def write_numbered(path: Path, lines: int) -> Path:
    """每行都認得出是第幾行、而且等長的檔：L0001-xxxx…（共 60 個字元）。用來驗「接著讀」有沒有漏行。"""
    path.write_text("".join(f"L{i:04d}-" + "x" * 54 + "\n" for i in range(1, lines + 1)), encoding="utf-8")
    return path


def shown_lines(block: str) -> tuple[list[int], int]:
    """一段回覆裡 (完整顯示的行號, 最後一個帶行號的行的行號)。完整＝內容跟 write_numbered 寫的一模一樣。"""
    import re
    full, last = [], 0
    for m in re.finditer(r"(?m)^ *(\d+) \| (.*)$", block):
        number = int(m.group(1))
        last = number
        if m.group(2) == f"L{number:04d}-" + "x" * 54:
            full.append(number)
    return full, last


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

        # ── 6. 一批裡有好幾個被拒：第一行講幾個讀了幾個被擋，說明只寫一次、路徑列成清單 ──
        secret2 = write_lines(outside / "secret2.txt", 3000)
        mixed = [name(secret), name(small[0]), name(secret2), name(small[1])]
        got = run(code, ws, "", {"files": mixed})
        text = got["text"]
        check(text.splitlines()[0].startswith("[本批 4 個：讀取 2 個、攔截 2 個"), "部分被拒：第一行寫明讀了幾個、擋了幾個", text[:120])
        check(text.count("安全攔截") == 1 and text.count("請不要換別的路徑") == 1, "部分被拒：說明只寫一次，不是每個檔貼一遍",
              f"安全攔截 {text.count('安全攔截')} 次")
        check(f"- {name(secret)}\n" in text and f"- {name(secret2)}\n" in text and "2 個路徑不在允許讀取的範圍內" in text,
              "部分被拒：兩個被擋的路徑都列出來", text[-400:])
        check("重启服务" in text, "部分被拒：提醒使用者剛改過設定要在監控頁重啟", text[-200:])
        check(sorted(got["order"]) == sorted([name(small[0]), name(small[1])]), "部分被拒：沒被擋的照樣讀到", str(got["order"]))
        ok_only = run(code, ws, "", {"files": [name(small[0]), name(small[1])]})
        check(not ok_only["text"].startswith("[本批") and "安全攔截" not in ok_only["text"],
              "對照：沒有被擋的時候不多那一行、也沒有拒絕說明", ok_only["text"][:80])
        allno = run(code, ws, "", {"files": [name(secret), name(secret2)]})
        check("批量读取完成" not in allno["text"] and allno["text"].count("安全攔截") == 1 and allno["order"] == []
              and f"- {name(secret2)}" in allno["text"],
              "全部被拒：不回上游那句「批量读取完成」，只回一次說明與清單", allno["text"][:200])

        # ── 7. 上游照位元組切掉的那一段：補上從哪一行接著讀，照做不會漏行 ──
        numbered = write_numbered(ws / "numbered.txt", 800)
        half_cut = 0
        for budget in (4096, 4127):          # 兩個預算差 31，不是一行長度的倍數：最多一個剛好切在行尾
            raw = run(code, ws, "0", {"files": [name(numbered)], "budget": budget, "raw": True})
            check("单文件预算截断" in raw["text"] and "start_line=" not in raw["text"],
                  f"對照組（預算 {budget}）：上游原版切掉之後沒有留下從哪一行接著讀", raw["text"][-160:])
            got = run(code, ws, "0", {"files": [name(numbered)], "budget": budget})
            import re as _re
            hint = _re.search(r"start_line=(\d+)", got["text"])
            full, last = shown_lines(got["text"])
            resume = int(hint.group(1)) if hint else -1
            check(bool(hint) and full == list(range(1, len(full) + 1)) and len(full) >= 20,
                  f"預算 {budget}：被切的那段有提示，前面顯示的行是連續的（前提）", f"hint={hint} full={full[:3]}…{full[-3:] if full else ''}")
            check(resume == last and resume <= len(full) + 1,
                  f"預算 {budget}：提示的行號就是最後顯示的那一行，照它接著讀不會漏", f"提示 {resume}、最後帶行號 {last}、完整顯示到 {len(full)}")
            nxt = run(code, ws, "0", {"files": [{"path": name(numbered), "start_line": resume, "end_line": resume + 2}]})
            check(f"L{resume:04d}-" + "x" * 54 in nxt["text"], f"預算 {budget}：照提示接著讀，第一行是完整的第 {resume} 行", nxt["text"][:200])
            half_cut += 1 if last == len(full) + 1 else 0
        check(half_cut >= 1, "樣本分得出差別：至少一個預算把最後一行切成一半（否則「接下一行」與「重讀這一行」沒有差）", f"{half_cut} 個")
        uncut = run(code, ws, "0", {"files": [name(small[0])]})
        check("這個檔沒讀完" not in uncut["text"], "對照：沒被切的不加提示", uncut["text"][-120:])
    finally:
        shutil.rmtree(base, ignore_errors=True)
    passed = sum(_results)
    print(f"\ntest_batch_read.py: {passed}/{len(_results)} 通過")
    return 0 if _results and all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
