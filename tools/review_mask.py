#!/usr/bin/env python3
"""review_mask.py — 交給網頁 AI 審查的附件，送出前先做遮罩副本：判準、自測與遮完的驗證都在這一份。

用法：命令列走 `prep_review.py mask`（見那邊的 --help）；自己組內容的腳本直接 import：

    sys.path.insert(0, "<這個 repo>/tools")
    import review_mask
    report = review_mask.mask_and_write(out_dir, [("相對輸出路徑", 內容), ...])
    sys.exit(0 if report.clean else 1)

遮的是形狀，不認得具體的值：私鑰區塊、常見 token 前綴、bot token、Bearer／Basic、MCP 密鑰路徑、隧道網址、網址裡的帳密、
email、IPv4（127.0.0.1 與 0.0.0.0 除外）、證號與手機形狀、十位以上的純數字、32 位以上的十六進位、帳密鍵值的值、命令列帳密。
沒遮的：姓名、地址、主機名、內網網域、客戶代碼——這些沒有固定形狀，送出前要自己看過（或用 prep_review.py check 限制讀取範圍）。

遮完的驗證兩道，任一道不過該檔就不留：
  1. 輸出再遮一次，內容必須完全不變（還有命中＝漏遮，或某條的替換結果又被別條吃到）；
  2. 遮之前抓到的原值（VERIFY_ORIG 那幾條），在輸出裡出現 0 次。
報告只寫遮罩式名稱、檔名、行號、長度與形狀，不寫值。

來歷：2026-12-10 兩輪審查各寫了一支一次性腳本，第二支用 exec 借第一支的遮罩式。第二次用到就收進這裡。
"""
from __future__ import annotations

import collections
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

KEY = r"(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|apikey|authorization|密碼|口令)"

# (名稱, 正規式, 替換)。照順序套用；順序有意義：私鑰與 token 先遮，帳密鍵值最後才看剩下的。
# 自測（SELF_TEST）只驗單條正規式；條與條之間的順序靠 tests/test_review_mask.py 的「樣本整串遮完」那幾格。
PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "<私鑰>"),
    ("token-前綴", re.compile(r"\b(?:sk-ant-[\w-]{8,}|github_pat_\w{8,}|gh[pousr]_\w{20,}|xox[abp]-[\w-]{10,}|AKIA[A-Z0-9]{16}"
                            r"|eyJ[\w-]{10,}\.[\w-]{10,}(?:\.[\w-]+)?)"), "<token>"),
    ("bot-token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"), "<token>"),
    ("bearer", re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 <token>"),
    ("mcp-密鑰路徑", re.compile(r"/mcp/[\w-]{16,}"), "/mcp/<密鑰>"),
    ("隧道網址", re.compile(r"\b[a-z0-9-]+\.(trycloudflare\.com|ts\.net)\b"), r"<隧道>.\1"),
    ("url-內嵌帳密", re.compile(r"(://)[^\s/:@]+:[^\s/@]+@"), r"\1<帳密>@"),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"), "<email>"),
    ("ipv4", re.compile(r"(?<![0-9])(?!127\.0\.0\.1(?![0-9])|0\.0\.0\.0(?![0-9]))[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?![0-9])"), "<IP>"),
    ("證號", re.compile(r"(?<![A-Z0-9])[A-Z]{1,2}[0-9]{8,}"), "<證號>"),
    ("手機", re.compile(r"(?<![0-9])09[0-9]{2}[- ]?[0-9]{3}[- ]?[0-9]{3}(?![0-9])"), "<電話>"),
    # 長hex 要排在長數字前面：hex 裡常有連續十位數字，先被換成 <數字> 之後剩下的片段湊不到 32 位，hex 就只遮掉一截
    # （2026-12-11 收進來時自測樣本抓到；原本兩支腳本的順序相反）
    ("長hex", re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])"), "<hex>"),
    ("長數字", re.compile(r"(?<![0-9.])[0-9]{10,}(?![0-9])"), "<數字>"),
    # 僅略過物件屬性 passive 的布林常值，保留 password_hash、passiveToken 等鍵。
    ("帳密鍵值", re.compile(r"(?i)(?!(?<!\w)passive\s*:\s*(?:true|false)\s*[,}])(" + KEY + r"\w*[\"']?\s*[=:：]\s*[\"']?)(?!<)([^\s\"'<>,;)`|]{4,})"), r"\1<遮>"),
    ("命令列帳密", re.compile(r"(\s(?:-pw|-P|--password|--pass)[\s=]+)(?!<)([^\s\"'<>`|]{4,})"), r"\1<遮>"),
]

# 命中的整段就是要藏的值，遮完要確認它在輸出裡一次都沒出現。帳密鍵值、命令列帳密、bearer 的命中含鍵名，不列。
VERIFY_ORIG = frozenset({"長數字", "private-key", "token-前綴", "bot-token", "mcp-密鑰路徑", "email", "ipv4", "證號", "手機",
                         "長hex", "url-內嵌帳密"})

# 自測：每條一個該命中、一個不該命中。全是合成值；token 類用拼接造，原始碼裡不出現像真 token 的字串。
SELF_TEST: dict[str, tuple[str, str]] = {
    "private-key": ("-----BEGIN RSA PRIVATE " + "KEY-----\nAAAA\n-----END RSA PRIVATE " + "KEY-----", "-----BEGIN PUBLIC KEY-----"),
    "token-前綴": ("x " + "gh" + "p_" + "A" * 24, "ghp_short"),
    "bot-token": ("1234567" + "89:" + "A" * 32, "12345678:short"),
    "bearer": ("Authorization: Bearer " + "abcdefghijkl" + "mnop", "bearer of bad news"),
    "mcp-密鑰路徑": ("http://127.0.0.1:8765/mcp/" + "a" * 20, "/mcp/short"),
    "隧道網址": ("https://" + "some-words-here" + ".trycloudflare.com/x", "cloudflare.com"),
    "url-內嵌帳密": ("https://" + "user:" + "pw123@" + "example.org/", "https://example.org/a:b"),
    "email": ("寄給 " + "someone" + "@" + "example.org 了", "a@b"),
    "ipv4": ("連到 10.20." + "30.40 的主機", "連到 127.0.0.1 的服務"),
    "證號": ("證號 " + "AB" + "12345678", "版本 v12345678"),
    "手機": ("電話 0912" + "-345-678", "電話 02-2345-6789"),
    "長數字": ("單號 " + "1234567" + "890", "單號 123456789"),
    "長hex": ("sha " + "0123456789abcdef" * 2, "sha 0123456789abcdef"),
    "帳密鍵值": ("password = " + "hunter" + "22", "password = <遮>"),
    "命令列帳密": ("pscp -pw " + "s3cr" + "et host", "pscp -pw <遮> host"),
}

# 驗證失敗時印值的形狀（數字變 9、字母變 a），不印值本身。
def shape(text: str) -> str:
    return "".join("9" if c.isdigit() else "a" if c.isalpha() else c for c in text)


def self_test() -> list[str]:
    """回傳不通過的說明（空清單＝通過）。遮罩式少了自測樣本也算不通過。"""
    bad = []
    names = [n for n, _, _ in PATTERNS]
    for name, rx, _ in PATTERNS:
        if name not in SELF_TEST:
            bad.append(f"{name}：沒有自測樣本")
            continue
        hit, miss = SELF_TEST[name]
        if not rx.search(hit):
            bad.append(f"{name}：該命中的樣本沒命中")
        if rx.search(miss):
            bad.append(f"{name}：不該命中的樣本命中了")
    bad += [f"{n}：自測樣本對不到任何遮罩式" for n in SELF_TEST if n not in names]
    bad += [f"{n}：VERIFY_ORIG 裡的名稱對不到遮罩式" for n in VERIFY_ORIG if n not in names]
    return bad


def mask_text(text: str) -> tuple[str, collections.Counter[str], set[str]]:
    """遮一份文字：回 (遮完的文字, 每條命中次數, 遮之前抓到的原值)。行數不會變（替換不含換行；私鑰區塊整段換成一個字樣例外，見下）。"""
    hits: collections.Counter[str] = collections.Counter()
    origs: set[str] = set()
    out = text
    for name, rx, rep in PATTERNS:
        if name in VERIFY_ORIG:
            origs.update(m.group(0) for m in rx.finditer(out))
        out, k = rx.subn(rep, out)
        if k:
            hits[name] += k
    return out, hits, origs


@dataclass
class FileResult:
    rel: str
    size: int = 0
    lines: int = 0
    hits: collections.Counter[str] = field(default_factory=collections.Counter)
    problems: list[str] = field(default_factory=list)   # 不含值
    kept: bool = False


@dataclass
class Report:
    out_dir: Path
    files: list[FileResult]
    errors: list[str]

    @property
    def clean(self) -> bool:
        return not self.errors and all(f.kept for f in self.files)

    @property
    def hits(self) -> collections.Counter[str]:
        total: collections.Counter[str] = collections.Counter()
        for f in self.files:
            total.update(f.hits)
        return total

    def lines_out(self) -> list[str]:
        out = []
        for e in self.errors:
            out.append(f"錯誤：{e}")
        kept = [f for f in self.files if f.kept]
        out.append(f"寫出 {len(kept)} 檔（共 {len(self.files)} 檔），合計 {sum(f.size for f in kept) / 1024:.1f} KB → {self.out_dir}")
        for f in self.files:
            mark = "  " if f.kept else "✗ "
            out.append(f"{mark}{f.rel}（{f.size / 1024:.1f} KB、{f.lines} 行）" + (f" 命中 {dict(f.hits)}" if f.hits else ""))
            out += [f"     {p}" for p in f.problems]
        out.append(f"各條命中：{dict(sorted(self.hits.items())) or '沒有'}")
        out.append("驗證：通過（再遮一次不變、原值 0 次）" if self.clean else "驗證：不通過，上面打 ✗ 的檔已刪掉、沒有留在輸出目錄")
        return out


def _safe_dest(out_dir: Path, rel: str) -> Path | None:
    p = Path(rel)
    if not rel or p.is_absolute() or ".." in p.parts:
        return None
    dest = (out_dir / p).resolve()
    try:
        dest.relative_to(out_dir.resolve())
    except ValueError:
        return None
    return dest


def _verify(original_text: str, written: str, origs: set[str]) -> list[str]:
    problems = []
    again, hits2, _ = mask_text(written)
    if again != written:
        a, b = written.split("\n"), again.split("\n")
        rows = [str(i + 1) for i, (x, y) in enumerate(zip(a, b)) if x != y][:10]
        problems.append(f"再遮一次會變（漏遮）：{dict(hits2)}，行 {', '.join(rows) or '?'}")
    for v in sorted(origs, key=len):
        n = written.count(v)
        if n:
            i = written.index(v)
            kind = [name for name, rx, _ in PATTERNS if rx.fullmatch(v)]
            line = written.count("\n", 0, i) + 1
            problems.append(f"原值還在：{kind} 長度 {len(v)}、{n} 次，第一次在行 {line}，前後形狀 "
                            f"{shape(written[max(0, i - 3):i])!r}…{shape(written[i + len(v):i + len(v) + 3])!r}")
    if original_text.count("\n") != written.count("\n") and "-----BEGIN" not in original_text:
        problems.append("行數跟來源不同（替換不該吃掉換行）")
    return problems


def mask_and_write(out_dir: str | os.PathLike[str], items: list[tuple[str, str]],
                   sources: dict[str, Path] | None = None) -> Report:
    """遮罩 items（(相對輸出路徑, 內容)）寫到 out_dir 底下，寫完讀回來驗證；不通過的檔刪掉。

    先全部在記憶體遮好、檢查路徑，有任何錯就一個檔都不寫。sources 給了的話，輸出路徑不能就是來源檔本身。"""
    out = Path(out_dir)
    errors = [f"遮罩式自測不通過：{b}" for b in self_test()]
    seen: set[str] = set()
    plan = []
    for rel, text in items:
        dest = _safe_dest(out, rel)
        if dest is None:
            errors.append(f"輸出路徑要是輸出目錄底下的相對路徑：{rel!r}")
            continue
        if rel in seen:
            errors.append(f"同一個輸出路徑給了兩次：{rel}")
            continue
        seen.add(rel)
        src = (sources or {}).get(rel)
        if src is not None and Path(src).resolve() == dest:
            errors.append(f"輸出會蓋掉來源檔本身：{rel}")
            continue
        masked, hits, origs = mask_text(text)
        plan.append((rel, dest, text, masked, hits, origs))
    if errors:
        return Report(out, [], errors)
    results = []
    for rel, dest, text, masked, hits, origs in plan:
        r = FileResult(rel, hits=hits)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(masked, encoding="utf-8")
        back = dest.read_text(encoding="utf-8")
        r.size, r.lines = len(back.encode("utf-8")), back.count("\n") + (0 if back.endswith("\n") or not back else 1)
        r.problems = _verify(text, back, origs)
        if r.problems:
            dest.unlink()
        else:
            r.kept = True
        results.append(r)
    return Report(out, results, [])
