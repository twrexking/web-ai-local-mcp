#!/usr/bin/env python3
"""tools/review_mask.py 與 prep_review.py mask：附件遮罩副本的判準、遮完的驗證、命令列。

驗得到：每條遮罩式的自測樣本（該中的中、不該中的不中）、樣本遮完值不見；手算的一段文字各條命中幾次；
        遮完的兩道驗證各自會抓到問題（漏遮、原值殘留），抓到時那個檔被刪掉、報告不印值；
        輸出路徑越界（絕對路徑、..、重複、蓋到來源）一個檔都不寫；命令列三種結束碼與清單檔格式。
驗不到：形狀以外的個資（姓名、地址、主機名）——這支本來就不認得，只能靠讀取範圍與人看。

寫入：只在系統暫存目錄，跑完刪掉。
"""
from __future__ import annotations

import collections
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
PY = os.environ.get("PYTHON_BIN") or sys.executable
TOOL = SRC / "tools" / "prep_review.py"
sys.path.insert(0, str(SRC / "tools"))
import review_mask  # noqa: E402

_results: list[bool] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append(bool(ok))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([PY, "-B", str(TOOL), *args], capture_output=True, text=True, timeout=60)


def judge_units() -> None:
    js = "addEventListener('scroll', f, {passive: true, once: false}); const o = {passive:false};"
    check(review_mask.mask_text(js)[0] == js, "事件選項的布林值保留")
    for key in ("password_hash", "passwd", "passiveToken", "passive", "dbpassive"):
        check("sample_val" not in review_mask.mask_text(key + ": sample_val}")[0], key + " 仍遮罩")
    check(review_mask.self_test() == [], "自測：每條遮罩式的樣本都對", str(review_mask.self_test()))
    names = [n for n, _, _ in review_mask.PATTERNS]
    check(set(review_mask.SELF_TEST) == set(names), "自測樣本跟遮罩式一一對應（新增一條沒給樣本會紅）")
    for name, (hit, miss) in review_mask.SELF_TEST.items():
        out, hits, _ = review_mask.mask_text(hit)
        check(hits[name] >= 1 and out != hit, f"樣本遮得掉：{name}", f"hits={dict(hits)}")
        if name in review_mask.VERIFY_ORIG:
            rx = dict((n, r) for n, r, _ in review_mask.PATTERNS)[name]
            value = rx.search(hit).group(0)
            check(value not in out, f"樣本遮完值不見：{name}")
        same, hits2, _ = review_mask.mask_text(miss)
        check(hits2[name] == 0, f"對照樣本不被這條吃到：{name}", f"hits={dict(hits2)}")

    # 拿掉一條的樣本、改壞一條的正規式：自測要報出來（自測本身是活的）
    saved = dict(review_mask.SELF_TEST)
    try:
        review_mask.SELF_TEST.pop("email")
        check(any("email" in b for b in review_mask.self_test()), "自測：少了某條的樣本會報")
    finally:
        review_mask.SELF_TEST.clear()
        review_mask.SELF_TEST.update(saved)
    saved_p = list(review_mask.PATTERNS)
    try:
        i = [n for n, _, _ in review_mask.PATTERNS].index("ipv4")
        import re
        review_mask.PATTERNS[i] = ("ipv4", re.compile(r"(?!x)x"), "<IP>")
        check(any("ipv4" in b for b in review_mask.self_test()), "自測：正規式被改壞（什麼都不中）會報")
    finally:
        review_mask.PATTERNS[:] = saved_p

    # 手算的已知答案：一段文字裡各條該命中幾次（跟工具不同的寫法：逐項列出來，不是拿工具自己的正規式數）
    text = ("主機 10.1.2.3 與 10.1.2.4，本機 127.0.0.1\n"
            "寄件人 a.b" + "@" + "example.org\n"
            "單號 1234567890 與 9876543210，版本 1.2.3\n"
            "password: " + "abcd" + "efg\n"
            "沒有東西的一行\n")
    out, hits, origs = review_mask.mask_text(text)
    want = {"ipv4": 2, "email": 1, "長數字": 2, "帳密鍵值": 1}
    check(dict(hits) == want, "手算答案：各條命中次數對得上", f"{dict(hits)} vs {want}")
    check(out.count("\n") == text.count("\n"), "遮完行數不變")
    check("127.0.0.1" in out and "1.2.3" in out, "不該遮的留著（本機位址、短版本號）")
    check(len(origs) == 5, "遮之前抓到的原值：2 個 IP、1 個 email、2 個長數字", str(len(origs)))


def verify_catches(tmp: Path) -> None:
    # 端到端：遮罩「第一次」被換成什麼都不做 → 寫出去的是原文；驗證那一關（真的 mask_text）要抓到並刪檔
    secret_ip = "10.9.8.7"
    real = review_mask.mask_text
    calls = collections.Counter()

    def broken_once(t: str):
        calls["n"] += 1
        if calls["n"] == 1:
            return t, collections.Counter(), {secret_ip}
        return real(t)

    out_dir = tmp / "verify"
    review_mask.mask_text = broken_once
    try:
        rep = review_mask.mask_and_write(out_dir, [("a.md", f"連到 {secret_ip} 的機器\n")])
    finally:
        review_mask.mask_text = real
    f = rep.files[0] if rep.files else None
    check(f is not None and not f.kept and not (out_dir / "a.md").exists() and not rep.clean,
          "驗證：沒遮到就寫出去的檔被抓到、刪掉、報告不通過", str(f))
    probs = " ".join(f.problems) if f else ""
    check("再遮一次會變" in probs and "原值還在" in probs, "驗證：漏遮與原值殘留兩道各自報", probs)
    text = "\n".join(rep.lines_out())
    check(secret_ip not in text, "報告不印原值（只有名稱、長度、形狀）")
    check("長度 8" in text and "形狀" in text, "報告寫長度與形狀代替值", text[-200:])

    # 只有原值殘留（再遮一次不變，但原值出現在別處，例如被替換成另一種寫法）——單元層直接打 _verify
    # 「v.1234567890」：長數字的左邊界不收「.」，再遮一次不會動它，但它就是遮之前抓到的原值
    probs2 = review_mask._verify("x\n", "版本 v.1234567890 還在\n", {"1234567890"})
    check(any("原值還在" in p for p in probs2) and not any("再遮一次" in p for p in probs2),
          "驗證：再遮一次不會變、但原值以另一種形狀殘留時照樣抓到", str(probs2))

    # 乾淨的路徑：寫出、讀回、通過
    out2 = tmp / "clean"
    rep2 = review_mask.mask_and_write(out2, [("sub/b.md", "寄給 x" + "@" + "example.org\n"), ("c.md", "沒事\n")])
    check(rep2.clean and (out2 / "sub" / "b.md").read_text(encoding="utf-8") == "寄給 <email>\n"
          and (out2 / "c.md").exists(), "乾淨的兩個檔：寫在子目錄也行、內容是遮過的", "\n".join(rep2.lines_out()))


def path_rules(tmp: Path) -> None:
    for i, (label, items) in enumerate((("絕對路徑", [("/etc/x.md", "a\n")]), ("..", [("../x.md", "a\n")]),
                                        ("重複", [("x.md", "a\n"), ("x.md", "b\n")]))):
        out = tmp / f"path-{i}"
        rep = review_mask.mask_and_write(out, [("ok.md", "a\n")] + items)
        check(rep.errors and not out.exists(), f"路徑：{label} → 報錯、一個檔都不寫（含同批合法的那個）", str(rep.errors))
    out = tmp / "self"
    out.mkdir()
    src = out / "same.md"
    src.write_text("原檔\n", encoding="utf-8")
    rep = review_mask.mask_and_write(out, [("same.md", "原檔\n")], {"same.md": src})
    check(rep.errors and src.read_text(encoding="utf-8") == "原檔\n", "路徑：輸出就是來源檔本身 → 報錯、來源沒被動", str(rep.errors))


def cli(tmp: Path) -> None:
    src_dir = tmp / "src"
    src_dir.mkdir()
    (src_dir / "a.md").write_text("主機 10.0.0.9\n", encoding="utf-8")
    (src_dir / "b.md").write_text("沒事\n", encoding="utf-8")
    (src_dir / "bin.dat").write_bytes(b"\xff\xfe\x00bad")
    out = tmp / "cli-out"
    r = run("mask", "--out", str(out), f"{src_dir / 'a.md'}=x/a.md", str(src_dir / "b.md"))
    check(r.returncode == 0 and (out / "x" / "a.md").read_text(encoding="utf-8") == "主機 <IP>\n" and (out / "b.md").exists(),
          "命令列：<來源>=<輸出> 與只給來源，exit 0", f"{r.returncode} {r.stdout[-200:]} {r.stderr[-200:]}")
    check("10.0.0.9" not in r.stdout + r.stderr, "命令列：輸出不印原值")
    listing = tmp / "list.tsv"
    listing.write_text(f"# 註解\n{src_dir / 'a.md'}\tl/a.md\n\n", encoding="utf-8")
    out2 = tmp / "cli-out2"
    r = run("mask", "--out", str(out2), "--from", str(listing))
    check(r.returncode == 0 and (out2 / "l" / "a.md").exists(), "命令列：--from 清單檔（TAB 分隔、# 與空行略過）", r.stderr[-200:])
    bad_list = tmp / "bad.tsv"
    bad_list.write_text(f"{src_dir / 'a.md'} 沒有tab\n", encoding="utf-8")
    r = run("mask", "--out", str(tmp / "o3"), "--from", str(bad_list))
    check(r.returncode == 2 and not (tmp / "o3").exists(), "命令列：清單檔格式不對 → exit 2、不寫", r.stderr[-200:])
    r = run("mask", "--out", str(tmp / "o4"), str(src_dir / "a.md"), str(src_dir / "bin.dat"))
    check(r.returncode == 2 and not (tmp / "o4").exists(), "命令列：有一個來源不是 UTF-8 → exit 2、合法的那個也不寫", r.stderr[-200:])
    r = run("mask", "--out", str(tmp / "o5"), str(src_dir / "nope.md"))
    check(r.returncode == 2 and not (tmp / "o5").exists(), "命令列：來源不存在 → exit 2", r.stderr[-200:])
    r = run("mask", "--out", str(tmp / "o6"), f"{src_dir / 'a.md'}=../escape.md")
    check(r.returncode == 2 and not (tmp / "escape.md").exists(), "命令列：輸出路徑越界 → exit 2、外面沒多出檔", r.stdout[-200:])
    r = run("mask", "--out", str(tmp / "o7"))
    check(r.returncode == 2, "命令列：沒給來源 → exit 2")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="test-review-mask-"))
    try:
        judge_units()
        verify_catches(tmp)
        path_rules(tmp)
        cli(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    bad = [r for r in _results if not r]
    print(f"\ntest_review_mask.py: {len(_results) - len(bad)}/{len(_results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
