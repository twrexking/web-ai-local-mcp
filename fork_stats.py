"""fork_stats.py — two read-only tools the fork adds: file_stats and count_keys (plan-log 2026-12-11).

Pure functions; fork_layer registers the MCP tools and does the path checks. Every path that reaches this module
has already been through fork_layer.read_denied(); expand() asks again for each file it finds inside a folder
(a symlink in an allowed folder can point outside), and read_guard still refuses any open outside the roots.

Why these two: a review needs "which of these 290 ids appear in which group of files" (a cross table) and
"how long is this document, without its front matter" (characters, not bytes). search_files(mode="files")
gives per-file hit counts and read_file(mode="info") at most 6 files' byte sizes; the model then has to do the
set arithmetic itself, which is where a previous review got its numbers wrong.

Python's re has no timeout, so count_keys only accepts patterns whose backtracking stays polynomial and small:
quantifiers only on a single character / class, at most MAX_REPEATS of them, no back references, and lines longer
than MAX_LINE_CHARS are skipped (and counted).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

try:  # Python 3.11+
    from re import _parser as sre_parse  # type: ignore[attr-defined]
    from re import _constants as sre_c  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    import sre_constants as sre_c  # type: ignore[no-redef]
    import sre_parse  # type: ignore[no-redef]

MAX_FILES = 500
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_KEYS_IN = 500
MAX_ROWS_OUT = 1000
MAX_GROUPS = 12
MAX_PATTERN_LEN = 200
MAX_REPEATS = 4
MAX_LINE_CHARS = 4000
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules"}

Allow = Callable[[Path], bool]


@dataclass
class Expanded:
    files: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    truncated: bool = False


def _is_binary(path: Path) -> bool:
    with open(path, "rb") as fh:
        return b"\x00" in fh.read(8192)


def expand(paths: Iterable[Path], allow: Allow, limit: int = MAX_FILES) -> Expanded:
    """Files stay files; folders are walked in name order (no folder symlinks, SKIP_DIRS skipped, binary files left
    out). allow() is asked for every file found. Stops at `limit` files and says so."""
    out = Expanded()
    seen: set[Path] = set()

    def add(p: Path) -> bool:
        if len(out.files) >= limit:
            out.truncated = True
            return False
        if p in seen:
            return True
        seen.add(p)
        if not allow(p):
            out.notes.append(f"拒絕（不在允許讀取的範圍內）：{p}")
            return True
        try:
            if _is_binary(p):
                out.notes.append(f"略過（二進位檔）：{p}")
                return True
        except OSError as exc:
            out.notes.append(f"讀不了：{p}（{exc.__class__.__name__}）")
            return True
        out.files.append(p)
        return True

    def walk(d: Path) -> bool:
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError as exc:
            out.notes.append(f"列不了目錄：{d}（{exc.__class__.__name__}）")
            return True
        for e in entries:
            p = Path(e.path)
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name in SKIP_DIRS:
                        continue
                    if not walk(p):
                        return False
                elif e.is_file():
                    if not add(p):
                        return False
            except OSError as exc:
                out.notes.append(f"讀不了：{p}（{exc.__class__.__name__}）")
        return True

    for p in paths:
        if p.is_symlink() and p.is_dir():
            out.notes.append(f"略過（指向目錄的 symlink 不展開，請直接給它指到的目錄）：{p}")
        elif p.is_dir():
            if not walk(p):
                break
        elif p.is_file():
            if not add(p):
                break
        else:
            out.notes.append(f"不存在或不是檔案／目錄：{p}")
    if out.truncated:
        out.notes.append(f"已截斷：只取前 {limit} 個檔（上限），後面的沒有算")
    return out


def _read_text(path: Path, budget: list[int]) -> tuple[str | None, str | None]:
    """(text, note). Refuses files over MAX_FILE_BYTES and stops once the call's byte budget is spent."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, f"讀不了：{path}（{exc.__class__.__name__}）"
    if size > MAX_FILE_BYTES:
        return None, f"略過（超過 {MAX_FILE_BYTES // (1024 * 1024)} MB）：{path}"
    if size > budget[0]:
        return None, f"略過（這次呼叫的讀取量已達 {MAX_TOTAL_BYTES // (1024 * 1024)} MB 上限）：{path}"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"讀不了：{path}（{exc.__class__.__name__}）"
    budget[0] -= len(raw)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), f"不是 UTF-8（字元數照替換字元算）：{path}"


def count_lines(text: str) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def split_front_matter(text: str) -> tuple[str, str]:
    """(front matter including both --- lines, body). No front matter → ("", text)."""
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return "", text
    lines = text.splitlines(keepends=True)
    for i in range(1, min(len(lines), 200)):
        if lines[i].rstrip("\r\n") == "---":
            head = "".join(lines[: i + 1])
            return head, text[len(head):]
    return "", text


def _kb(n: int) -> str:
    return f"{n / 1024:.1f} KB" if n >= 1024 else f"{n} B"


def file_stats(files: list[Path], strip_front_matter: bool = False, notes: list[str] | None = None) -> str:
    notes = list(notes or [])
    budget = [MAX_TOTAL_BYTES]
    head = "| 檔案 | 位元組 | 字元 | 行數 |" + (" 本文字元 | 本文行數 |" if strip_front_matter else "")
    rows = [head, "|---|---:|---:|---:|" + ("---:|---:|" if strip_front_matter else "")]
    tb = tc = tl = bc = bl = 0
    counted = 0
    for p in files:
        text, note = _read_text(p, budget)
        if note:
            notes.append(note)
        if text is None:
            continue
        c, n = len(text), count_lines(text)
        b = p.stat().st_size  # bytes on disk (a non-UTF-8 file's text has replacement characters)
        row = f"| {p} | {b} | {c} | {n} |"
        tb, tc, tl = tb + b, tc + c, tl + n
        if strip_front_matter:
            _, body = split_front_matter(text)
            row += f" {len(body)} | {count_lines(body)} |"
            bc, bl = bc + len(body), bl + count_lines(body)
        rows.append(row)
        counted += 1
    total = f"| 合計（{counted} 個檔） | {tb} | {tc} | {tl} |" + (f" {bc} | {bl} |" if strip_front_matter else "")
    rows.append(total)
    out = [f"統計 {counted} 個檔，合計 {_kb(tb)}、{tc} 字元、{tl} 行。", "", *rows]
    if notes:
        out += ["", "注意：", *[f"- {x}" for x in notes]]
    return "\n".join(out)


# ── count_keys ──────────────────────────────────────────────────────────────────────────────────────────────
_SINGLE = {sre_c.LITERAL, sre_c.NOT_LITERAL, sre_c.ANY, sre_c.IN}
_REPEATS = {sre_c.MAX_REPEAT, sre_c.MIN_REPEAT} | ({sre_c.POSSESSIVE_REPEAT} if hasattr(sre_c, "POSSESSIVE_REPEAT") else set())
_GROUPREFS = {sre_c.GROUPREF} | ({sre_c.GROUPREF_EXISTS} if hasattr(sre_c, "GROUPREF_EXISTS") else set()) | (
    {sre_c.GROUPREF_IGNORE} if hasattr(sre_c, "GROUPREF_IGNORE") else set())


def pattern_problem(pattern: str) -> str | None:
    """Why this pattern is not accepted, or None. Quantifiers only on one character / class keep backtracking
    polynomial; at most MAX_REPEATS of them keeps the polynomial small on lines up to MAX_LINE_CHARS."""
    if not pattern:
        return "pattern 是空的"
    if len(pattern) > MAX_PATTERN_LEN:
        return f"pattern 超過 {MAX_PATTERN_LEN} 字元"
    try:
        parsed = sre_parse.parse(pattern)
        re.compile(pattern)
    except (re.error, OverflowError, RecursionError) as exc:
        return f"pattern 不是合法的正規式（{exc}）"
    repeats = 0

    def walk(items: Iterable) -> str | None:
        nonlocal repeats
        for op, av in items:
            if op in _GROUPREFS:
                return "不支援反向參照（\\1、(?P=name)、條件群組）"
            if op in _REPEATS:
                repeats += 1
                body = list(av[2])
                if len(body) != 1 or body[0][0] not in _SINGLE:
                    return "量詞（* + ? {m,n}）只能接在單一字元或字元類後面，不能接在群組或分支後面"
            elif op == sre_c.SUBPATTERN:
                bad = walk(av[-1])
                if bad:
                    return bad
            elif op == sre_c.BRANCH:
                for alt in av[1]:
                    bad = walk(alt)
                    if bad:
                        return bad
            elif op in (sre_c.ASSERT, sre_c.ASSERT_NOT):
                bad = walk(av[1])
                if bad:
                    return bad
            elif hasattr(sre_c, "ATOMIC_GROUP") and op == sre_c.ATOMIC_GROUP:
                bad = walk(av)
                if bad:
                    return bad
        return None

    bad = walk(parsed)
    if bad:
        return bad
    if repeats > MAX_REPEATS:
        return f"量詞最多 {MAX_REPEATS} 個（這個有 {repeats} 個）"
    return None


def _natural(key: str) -> list:
    return [(0, int(t)) if t.isdigit() else (1, t) for t in re.split(r"(\d+)", key) if t]


def count_keys(groups: dict[str, list[Path]], keys: list[str] | None = None, pattern: str = "",
               case_sensitive: bool = True, notes: list[str] | None = None) -> str:
    """Cross table: each key × each group → occurrences. Exactly one of keys / pattern."""
    notes = list(notes or [])
    flags = 0 if case_sensitive else re.IGNORECASE
    if keys:
        rx = re.compile("|".join(re.escape(k) for k in sorted(set(keys), key=len, reverse=True)), flags)
        canon = {k.lower(): k for k in keys} if not case_sensitive else None
    else:
        rx = re.compile(pattern, flags)
        canon = None
    use_group = rx.groups >= 1 and not keys
    table: dict[str, dict[str, int]] = {}
    files_per_group: dict[str, int] = {}
    budget = [MAX_TOTAL_BYTES]
    long_lines = 0
    for gname, files in groups.items():
        files_per_group[gname] = 0
        for p in files:
            text, note = _read_text(p, budget)
            if note:
                notes.append(note)
            if text is None:
                continue
            files_per_group[gname] += 1
            for line in text.splitlines():
                if len(line) > MAX_LINE_CHARS:
                    long_lines += 1
                    continue
                for m in rx.finditer(line):
                    k = m.group(1) if use_group else m.group(0)
                    if k is None or k == "":
                        continue
                    if canon is not None:
                        k = canon.get(k.lower(), k)
                    table.setdefault(k, {}).setdefault(gname, 0)
                    table[k][gname] += 1
    names = list(groups)
    found = sorted(table, key=_natural)
    out = [f"鍵 {len(found)} 個（{'字面清單' if keys else 'pattern ' + repr(pattern)}，{'分' if case_sensitive else '不分'}大小寫）；"
           + "、".join(f"{g}：{files_per_group[g]} 個檔、{sum(1 for k in found if table[k].get(g))} 個鍵" for g in names), ""]
    out.append("| 鍵 | " + " | ".join(names) + " |")
    out.append("|---|" + "---:|" * len(names))
    for k in found[:MAX_ROWS_OUT]:
        out.append(f"| {k} | " + " | ".join(str(table[k].get(g, 0)) for g in names) + " |")
    if len(found) > MAX_ROWS_OUT:
        out.append(f"（已截斷：只列前 {MAX_ROWS_OUT} 個鍵，共 {len(found)} 個；下面的摘要仍算全部）")
    out.append("")
    for g in names:
        only = [k for k in found if set(table[k]) == {g}]
        out.append(f"只出現在「{g}」：{len(only)} 個" + (f"（{'、'.join(only[:50])}{'…' if len(only) > 50 else ''}）" if only else ""))
    every = [k for k in found if len(table[k]) == len(names)]
    out.append(f"每組都有：{len(every)} 個")
    if keys:
        missing = [k for k in dict.fromkeys(keys) if k not in table]
        out.append(f"哪組都沒出現：{len(missing)} 個" + (f"（{'、'.join(missing[:50])}{'…' if len(missing) > 50 else ''}）" if missing else ""))
    if long_lines:
        notes.append(f"有 {long_lines} 行超過 {MAX_LINE_CHARS} 字元，沒有比對（這些行裡的鍵不在表裡）")
    if notes:
        out += ["", "注意：", *[f"- {x}" for x in notes]]
    return "\n".join(out)
