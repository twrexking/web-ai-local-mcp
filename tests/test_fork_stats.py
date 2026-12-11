#!/usr/bin/env python3
"""fork_stats.py（file_stats、count_keys，2026-12-11）的回歸集。

單元：手算的已知答案（中文讓字元數 ≠ 位元組數、front matter、鍵 × 組的表）、目錄展開（跳過的目錄、二進位、不跟 symlink 目錄、
      上限印截斷、allow() 拒絕的有註明）、正規式限制（每一條各自會擋、兩個已知會回溯爆炸的寫法被擋、合法的放行）、
      超長行跳過並註明、列數上限印截斷。
服務：在暫存副本起唯讀與可寫兩種：唯讀有這兩支、可寫沒有；工作區裡的檔算得出來、範圍外的路徑與工作區裡指到外面的
      symlink 都不算進去且回傳不含外面的內容、被擋的記成 blocked、成功的記一筆 read。
驗不到：網頁端怎麼顯示這兩支的說明。範圍外內容的漏讀另由 test_read_roots.py 的金絲雀把兩支各打一遍。

寫入：只在系統暫存目錄，跑完刪掉。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_read_only as base  # noqa: E402  共用：做副本、乾淨的環境變數、找空埠、起服務

sys.path.insert(0, str(base.SRC))
import fork_stats as fs  # noqa: E402

check = base.check


def unit(tmp: Path) -> None:
    # ── 計數的已知答案（手算） ──
    check(fs.count_lines("") == 0 and fs.count_lines("a") == 1 and fs.count_lines("a\n") == 1 and fs.count_lines("a\nb") == 2,
          "行數：空檔 0、沒有結尾換行的最後一行也算")
    fm, body = fs.split_front_matter("---\ntitle: x\n---\n本文\n")
    check(fm == "---\ntitle: x\n---\n" and body == "本文\n", "front matter：切在第二個 --- 之後", repr((fm, body)))
    check(fs.split_front_matter("沒有\n---\n") == ("", "沒有\n---\n") and fs.split_front_matter("---\n沒收尾\n") == ("", "---\n沒收尾\n"),
          "front matter：不在開頭、沒收尾都不算")
    d = tmp / "u"
    d.mkdir()
    a = d / "a.md"
    a.write_text("---\nk: v\n---\n中文\nab\n", encoding="utf-8")   # 位元組 3+1+4+1+3+1 +(6+1)+(2+1)=... 下面手算
    want_bytes = len("---\nk: v\n---\n".encode()) + len("中文\n".encode()) + len("ab\n".encode())   # 13 + 7 + 3 = 23
    out = fs.file_stats([a], strip_front_matter=True)
    row = next((ln for ln in out.splitlines() if ln.startswith(f"| {a} |")), "")
    check(row == f"| {a} | {want_bytes} | {13 + 3 + 3} | 5 | 6 | 2 |", "file_stats：位元組、字元（中文一字一個）、行數、本文字元與行數", row)
    check(f"| 合計（1 個檔） | {want_bytes} | 19 | 5 | 6 | 2 |" in out, "file_stats：合計列", out[-200:])
    (d / "big5.txt").write_bytes("中".encode("big5") + b"\n")
    out = fs.file_stats([d / "big5.txt"])
    check("不是 UTF-8" in out, "file_stats：非 UTF-8 的檔有註明", out[-200:])

    # ── 目錄展開 ──
    t = tmp / "tree"
    for rel in ("b.txt", "a.txt", "sub/c.md", ".git/config", "__pycache__/x.pyc", "node_modules/m.js"):
        (t / rel).parent.mkdir(parents=True, exist_ok=True)
        (t / rel).write_text("x\n", encoding="utf-8")
    (t / "bin.dat").write_bytes(b"\x00\x01")
    outside = tmp / "outside"
    outside.mkdir()
    (outside / "o.txt").write_text("o\n", encoding="utf-8")
    (t / "link_dir").symlink_to(outside, target_is_directory=True)
    got = fs.expand([t], allow=lambda p: True)
    names = [str(p.relative_to(t)) for p in got.files]
    check(names == ["a.txt", "b.txt", "sub/c.md"], "展開：照名稱排序、跳過 .git／__pycache__／node_modules、不跟 symlink 目錄", str(names))
    check(any("二進位" in n for n in got.notes), "展開：二進位檔不算、有註明", str(got.notes))
    got = fs.expand([t], allow=lambda p: p.name != "b.txt")
    check([p.name for p in got.files] == ["a.txt", "c.md"] and any("拒絕" in n and "b.txt" in n for n in got.notes),
          "展開：allow() 拒絕的不算、有註明", str(got.notes))
    got = fs.expand([t], allow=lambda p: True, limit=2)
    check(len(got.files) == 2 and got.truncated and any("已截斷" in n for n in got.notes), "展開：碰到上限印已截斷", str(got.notes))
    got = fs.expand([t / "link_dir"], allow=lambda p: True)
    check(not got.files and any("symlink" in n for n in got.notes), "展開：直接給指向目錄的 symlink → 不展開、講明", str(got.notes))

    # ── 正規式限制 ──
    for pat in ("W-[0-9]+", "(W-[0-9]+)", "foo|bar", r"\bL-\d{1,4}\b", "(?:A|B)-[0-9]+"):
        check(fs.pattern_problem(pat) is None, f"正規式：放行 {pat}", str(fs.pattern_problem(pat)))
    for pat, why in (("(a+)+$", "量詞"), ("(a|aa)*b", "量詞"), ("(.*)*x", "量詞"), (r"(a)\1", "反向參照"),
                     ("x" * 201, "200"), ("a*b*c*d*e*", "最多"), ("(", "合法"), ("", "空")):
        bad = fs.pattern_problem(pat)
        check(bad is not None and why in bad, f"正規式：擋 {pat[:20]!r}（{why}）", str(bad))
    # 已知會回溯爆炸的寫法：在擋之前先確認它真的會爆（對照組），否則「擋下」證明不了什麼
    import re
    s0 = time.monotonic()
    re.match("(a+)+$", "a" * 22 + "!")
    slow = time.monotonic() - s0
    check(slow > 0.05, "對照：(a+)+$ 在 23 字元上就要明顯的時間（回溯爆炸是真的）", f"{slow:.3f}s")

    # ── count_keys：鍵 × 組 ──
    g1, g2 = tmp / "g1.md", tmp / "g2.md"
    g1.write_text("W-1 W-2\nW-2 L-9\n", encoding="utf-8")
    g2.write_text("W-2 W-10\n" + "W-99 " * 1000 + "\n", encoding="utf-8")   # 第二行 5000 字元 > 上限，不比對
    out = fs.count_keys({"規則": [g1], "案例": [g2]}, pattern="W-[0-9]+")
    rows = [ln for ln in out.splitlines() if ln.startswith("| W-")]
    check(rows == ["| W-1 | 1 | 0 |", "| W-2 | 2 | 1 |", "| W-10 | 0 | 1 |"],
          "count_keys：每個鍵在每組的次數、自然排序（W-2 在 W-10 前）、超長行不比對", str(rows))
    check("只出現在「規則」：1 個（W-1）" in out and "只出現在「案例」：1 個（W-10）" in out and "每組都有：1 個" in out,
          "count_keys：只出現在一組、每組都有的摘要", out)
    check("超過 4000 字元" in out, "count_keys：超長行有註明", out[-200:])
    out = fs.count_keys({"規則": [g1]}, pattern="(?:W|L)-([0-9]+)")
    check([ln for ln in out.splitlines() if ln.startswith("| 1 ")] == ["| 1 | 1 |"] and "| 9 | 1 |" in out,
          "count_keys：有一個捕捉群組時，群組就是鍵", out)
    out = fs.count_keys({"規則": [g1], "案例": [g2]}, keys=["w-2", "W-404"], case_sensitive=False)
    check("| w-2 | 2 | 1 |" in out and "哪組都沒出現：1 個（W-404）" in out, "count_keys：字面鍵、不分大小寫時用給的寫法、沒出現的列出來", out)
    saved = fs.MAX_ROWS_OUT
    fs.MAX_ROWS_OUT = 2
    try:
        out = fs.count_keys({"規則": [g1], "案例": [g2]}, pattern="W-[0-9]+")
    finally:
        fs.MAX_ROWS_OUT = saved
    check(len([ln for ln in out.splitlines() if ln.startswith("| W-")]) == 2 and "已截斷" in out and "共 3 個" in out,
          "count_keys：列數上限印已截斷，摘要仍算全部", out)


async def call_full(url: str, name: str, args: dict) -> tuple[list[str], bool, str]:
    from mcp import Client

    async with Client(url) as client:
        names = sorted(t.name for t in (await client.list_tools()).tools)
        if name not in names:
            return names, False, "（沒有這支工具）"
        res = await asyncio.wait_for(client.call_tool(name, args), timeout=30)
        is_err = bool(getattr(res, "is_error", getattr(res, "isError", False)))
        return names, not is_err, "\n".join(getattr(c, "text", "") for c in (getattr(res, "content", None) or []))


def service(tmp: Path) -> None:
    ws = tmp / "ws"
    ws.mkdir()
    out = tmp / "outside"
    out.mkdir()
    secret = "OUTSIDE-SECRET-4242"
    (out / "s.md").write_text(f"{secret}\nW-7\n", encoding="utf-8")
    (ws / "a.md").write_text("W-1 W-7\n", encoding="utf-8")
    (ws / "link.md").symlink_to(out / "s.md")
    (ws / "link_dir").symlink_to(out, target_is_directory=True)
    code = base.make_copy(tmp / "code")
    proc, port, sec, info = base.start_server(code, ws, None)
    try:
        url = f"http://127.0.0.1:{port}/mcp/{sec}"
        names, ok, text = asyncio.run(call_full(url, "file_stats", {"paths": [str(ws / "a.md")]}))
        check({"file_stats", "count_keys"} <= set(names), "服務（唯讀）：兩支都註冊了", str(names))
        check(ok and f"| {ws / 'a.md'} | 8 | 8 | 1 |" in text, "服務（唯讀）：工作區裡的檔算得出來", text[:300])
        _, ok, text = asyncio.run(call_full(url, "file_stats", {"paths": [str(out), str(ws / "link.md"), str(ws / "link_dir")]}))
        check("合計（0 個檔）" in text and "安全攔截" in text and str(out / "s.md") not in text,
              "服務（唯讀）：範圍外的目錄、指到外面的 symlink 檔與目錄都沒有算", text[-500:])
        _, ok, text = asyncio.run(call_full(url, "count_keys", {
            "groups": {"ws": [str(ws)], "out": [str(out)], "link": [str(ws / "link.md")]},
            "pattern": "[A-Z]+-[A-Z]+-[0-9]+|W-[0-9]+"}))
        check(ok and secret not in text and "| W-7 | 1 | 0 | 0 |" in text,
              "服務（唯讀）：count_keys 只算工作區裡的，外面與 symlink 的內容不出現在表裡", text[:600])
        # 展開工作區時碰到的 symlink 檔：要由展開後的逐檔檢查標成「拒絕」，不是等到開檔才被咽喉層擋成「讀不了」
        # （咽喉層是最後一層；只靠它的話，活動紀錄看不到 blocked、回覆也講不清楚為什麼沒算）
        check(f"拒絕（不在允許讀取的範圍內）：{ws / 'link.md'}" in text and "PermissionError" not in text,
              "服務（唯讀）：目錄裡指到外面的 symlink 檔由逐檔檢查擋下（不是靠咽喉層）", text[-400:])
        _, ok, text = asyncio.run(call_full(url, "count_keys", {"groups": {"ws": [str(ws)]}, "pattern": "(a+)+$"}))
        check("錯誤" in text and "量詞" in text, "服務（唯讀）：危險的 pattern 直接拒絕", text[:200])
        _, ok, text = asyncio.run(call_full(url, "count_keys", {"groups": {"ws": [str(ws)]}, "keys": ["W-1"], "pattern": "W"}))
        check("只給一個" in text, "服務（唯讀）：keys 與 pattern 同時給 → 拒絕", text[:200])
        time.sleep(0.5)
        rows = []
        for f in code.glob("activity*.jsonl"):
            rows += [json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()]
        acts = {(r.get("action"), r.get("status")) for r in rows}
        check(("file_stats", "ok") in acts and ("file_stats", "blocked") in acts and ("count_keys", "ok") in acts,
              "服務（唯讀）：活動紀錄有成功的 read 與被擋的 blocked", str(sorted(a for a in acts if a[0] in ("file_stats", "count_keys"))))
    finally:
        base.stop(proc)
    proc, port, sec, info = base.start_server(code, ws, "0")
    try:
        names, _, _ = asyncio.run(call_full(f"http://127.0.0.1:{port}/mcp/{sec}", "list_files", {"path": str(ws)}))
        check(bool(names) and "file_stats" not in names and "count_keys" not in names, "服務（可寫）：不註冊這兩支（跟上游一樣）", str(names))
    finally:
        base.stop(proc)


def main() -> int:
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="fork-stats-")))
    try:
        unit(tmp)
        (tmp / "svc").mkdir()
        service(tmp / "svc")
    finally:
        for p in base._procs:
            if p.poll() is None:
                p.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    bad = [r for r in base._results if not r[0]]
    print(f"\ntest_fork_stats.py: {len(base._results) - len(bad)}/{len(base._results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
