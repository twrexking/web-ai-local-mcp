#!/usr/bin/env python3
"""git_file_history（fork_git.py＋read_guard 的單檔歷史形狀，2026-12-11）的回歸集。

咽喉層（子行程裡裝 read_guard、繞過工具層直接叫 git）：合法的形狀放行；每個參數各改壞一次都擋（筆數 0／51／非數字、
    多一個參數、-S 帶換行、檔名帶斜線、少了 --、前綴少一項、GIT_DIR、symlink、範圍外的檔）；部分開放的 repo 只在 git_partial
    時放行；alternates、commondir 一律擋。這一段只有咽喉層救得了。
服務（起真的服務、用 MCP 用戶端打）：整個開放的 repo 回得出日期與標題、只列碰過這個檔的提交、search 只列字串次數有變的；
    部分開放的 repo 開關關著拒絕並講明開關、開著只列碰過這個檔的提交並附注意；範圍外的檔、symlink、檔名是萬用字元的檔
    （只列那個檔自己的）、壞形狀的 repo（alternates／commondir／worktree／.git 是檔）都不查；筆數超出範圍報錯；
    活動紀錄有 ok 與 blocked；啟動畫面印開關狀態；可寫模式不註冊。
驗不到：使用者家目錄的 git 設定（測試把 HOME 指到暫存目錄）；git 自己讀 config include 這類（工具只回標題，見 FORK-NOTES）。

寫入：只在系統暫存目錄，跑完刪掉。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_local_only as lo  # noqa: E402  起服務（可帶額外環境變數）
import test_read_only as base  # noqa: E402

sys.path.insert(0, str(base.SRC))

check = base.check
PY = sys.executable
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_AUTHOR_DATE": "2026-01-02T03:04:05",
           "GIT_COMMITTER_DATE": "2026-01-02T03:04:05"}


def git(cwd: Path, *args: str, home: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | GIT_ENV | {"HOME": str(home)}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def commit(repo: Path, rel: str, text: str, subject: str, home: Path) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    git(repo, "add", "--", rel, home=home)
    git(repo, "commit", "-q", "-m", subject, home=home)


def build(tmp: Path) -> dict[str, Path]:
    home = tmp / "home"
    home.mkdir()
    ws = tmp / "ws"
    ws.mkdir()
    full = ws / "full"
    full.mkdir()
    git(full, "init", "-q", home=home)
    commit(full, "a.md", "alpha\n", "SUBJ-add-a", home)
    commit(full, "b.md", "other\n", "SUBJ-touch-other", home)
    commit(full, "a.md", "alpha\nbeta\n", "SUBJ-edit-a-beta", home)
    commit(full, "*.md", "star\n", "SUBJ-star-file", home)
    (full / "link.md").symlink_to(full / "a.md")
    outer = tmp / "outer"            # 只有 doc.md 是根（部分開放）
    outer.mkdir()
    git(outer, "init", "-q", home=home)
    commit(outer, "doc.md", "d\n", "OUTERSUBJ-doc", home)
    commit(outer, "secret.md", "s\n", "SECRETSUBJ-other", home)
    for name in ("alt", "cd", "wt"):
        r = ws / name
        r.mkdir()
        git(r, "init", "-q", home=home)
        commit(r, "f.md", "f\n", f"BADSUBJ-{name}", home)
    (ws / "alt" / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (ws / "alt" / ".git" / "objects" / "info" / "alternates").write_text(str(outer / ".git" / "objects") + "\n")
    (ws / "cd" / ".git" / "commondir").write_text(str(outer / ".git") + "\n")
    git(ws / "wt", "config", "core.worktree", str(outer), home=home)
    sub = ws / "sub"
    sub.mkdir()
    (sub / ".git").write_text(f"gitdir: {outer / '.git'}\n")
    (sub / "f.md").write_text("f\n")
    return {"home": home, "ws": ws, "full": full, "outer": outer, "sub": sub}


GUARD_PROG = r'''
import json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
import read_guard
allowed = [os.path.realpath(p) for p in json.loads(sys.argv[2])]
def is_allowed(p):
    p = os.path.realpath(p)
    return any(p == r or p.startswith(r + os.sep) for r in allowed)
read_guard.install(is_allowed, __import__("pathlib").Path(sys.argv[1]), git_partial=sys.argv[3] == "1")
out = {}
for label, argv, cwd, extra_env in json.loads(sys.argv[4]):
    # 預設帶 git_file_history 規定的環境（GIT_CEILING_DIRECTORIES、GIT_NO_LAZY_FETCH），擋下的理由才會是那一格要測的東西
    rd, _ = read_guard._repo_dir_for(os.path.realpath(cwd))
    must = {} if extra_env.pop("__no_ceiling__", None) else (read_guard.history_env(rd) if rd else {})
    env = dict(os.environ) | must | extra_env
    with read_guard.request_scope():
        try:
            r = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=20)
            out[label] = "ran:" + r.stdout
        except PermissionError as exc:
            out[label] = "denied:" + str(exc)
print(json.dumps(out))
'''


def guard(tmp: Path, p: dict[str, Path]) -> None:
    import read_guard as rg
    full, outer, ws = str(p["full"]), str(p["outer"]), str(p["ws"])
    ok = rg.git_history_argv(5, "", "a.md")
    k = len(rg.GIT_HISTORY_PREFIX)
    cases = [
        ("合法", ok, full, {}),
        ("合法 -S", rg.git_history_argv(5, "beta", "a.md"), full, {}),
        ("筆數 0", ok[:k + 1] + ["0"] + ok[k + 2:], full, {}),
        ("筆數 51", ok[:k + 1] + ["51"] + ok[k + 2:], full, {}),
        ("筆數 非數字", ok[:k + 1] + ["5x"] + ok[k + 2:], full, {}),
        ("多一個 --stat", ok[:-2] + ["--stat"] + ok[-2:], full, {}),
        ("-S 帶換行", rg.git_history_argv(5, "x", "a.md")[:k + 2] + ["-Sa\nb"] + ok[-2:], full, {}),
        ("-S 空值", ok[:k + 2] + ["-S"] + ok[-2:], full, {}),
        ("檔名帶斜線", ok[:-1] + ["full/a.md"], ws, {}),
        ("少了 --", ok[:-2] + ["a.md"], full, {}),
        ("前綴少 --literal-pathspecs", [x for x in ok if x != "--literal-pathspecs"], full, {}),
        ("前綴少 --no-textconv", [x for x in ok if x != "--no-textconv"], full, {}),
        ("GIT_DIR", ok, full, {"GIT_DIR": str(p["outer"] / ".git")}),
        ("少了 GIT_CEILING_DIRECTORIES", ok, full, {"__no_ceiling__": "1"}),
        ("部分開放的 repo 帶 -S", rg.git_history_argv(5, "d", "doc.md"), outer, {}),
        ("symlink 檔", ok[:-1] + ["link.md"], full, {}),
        ("範圍外的檔（部分開放的 repo 沒開放的那個）", ok[:-1] + ["secret.md"], outer, {}),
        ("部分開放的 repo 開放的檔", ok[:-1] + ["doc.md"], outer, {}),
        ("alternates", ok[:-1] + ["f.md"], str(p["ws"] / "alt"), {}),
        ("commondir", ok[:-1] + ["f.md"], str(p["ws"] / "cd"), {}),
        ("worktree 設定", ok[:-1] + ["f.md"], str(p["ws"] / "wt"), {}),
        (".git 是檔", ok[:-1] + ["f.md"], str(p["sub"]), {}),
    ]
    roots = json.dumps([ws, str(p["outer"] / "doc.md")])
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"HOME": str(p["home"])}
    got = {}
    for partial in ("0", "1"):
        r = subprocess.run([PY, "-c", GUARD_PROG, str(base.SRC), roots, partial, json.dumps(cases)],
                           capture_output=True, text=True, timeout=120, env=env)
        try:
            got[partial] = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            got[partial] = {}
            check(False, f"咽喉層：子行程跑得起來（git_partial={partial}）", r.stderr[-400:])
    off, on = got["0"], got["1"]
    check(off.get("合法", "").startswith("ran:") and "SUBJ-edit-a-beta" in off.get("合法", "") and "SUBJ-touch-other" not in off.get("合法", ""),
          "咽喉層：合法的形狀放行，只列碰過這個檔的", off.get("合法", "")[:200])
    check(off.get("合法 -S", "").startswith("ran:") and "SUBJ-edit-a-beta" in off.get("合法 -S", "") and "SUBJ-add-a" not in off.get("合法 -S", ""),
          "咽喉層：-S 放行、只列字串次數有變的", off.get("合法 -S", "")[:200])
    for label in ("筆數 0", "筆數 51", "筆數 非數字", "多一個 --stat", "-S 帶換行", "-S 空值", "檔名帶斜線", "少了 --",
                  "前綴少 --literal-pathspecs", "前綴少 --no-textconv", "GIT_DIR", "少了 GIT_CEILING_DIRECTORIES",
                  "部分開放的 repo 帶 -S", "symlink 檔",
                  "範圍外的檔（部分開放的 repo 沒開放的那個）", "alternates", "commondir", "worktree 設定", ".git 是檔"):
        for partial, res in (("關", off), ("開", on)):
            v = res.get(label, "")
            check(v.startswith("denied:") and "SUBJ" not in v, f"咽喉層：{label} → 擋（開關{partial}）", v[:160])
    check(off.get("部分開放的 repo 開放的檔", "").startswith("denied:"), "咽喉層：部分開放的 repo 開關關著 → 擋",
          off.get("部分開放的 repo 開放的檔", "")[:160])
    v = on.get("部分開放的 repo 開放的檔", "")
    check(v.startswith("ran:") and "OUTERSUBJ-doc" in v and "SECRETSUBJ" not in v, "咽喉層：部分開放的 repo 開關開著 → 只列那個檔的", v[:200])


ATTACK_PROG = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
cfg = json.loads(sys.argv[2])
import read_guard, fork_git
from safety import path_in_roots
roots = tuple(Path(os.path.realpath(r)) for r in cfg["roots"])
is_allowed = lambda p: path_in_roots(p, roots)
read_guard.install(is_allowed, Path(sys.argv[1]), git_partial=cfg["partial"])
out = []
for path, n, search in cfg["calls"]:
    with read_guard.request_scope():
        try:
            out.append(fork_git.history(Path(path), n, search, cfg["partial"], is_allowed))
        except Exception as exc:
            out.append(f"EXC {type(exc).__name__}: {exc}")
print(json.dumps(out))
"""


def attack(tmp: Path, home: Path, roots: list[Path], partial: bool, calls: list[tuple]) -> list[str]:
    """工具層＋咽喉層都走（子行程裡裝咽喉層、在 request_scope 裡呼叫 fork_git.history）；允許清單用服務那份 path_in_roots。"""
    cfg = {"roots": [str(r) for r in roots], "partial": partial, "calls": [[str(a), b, c] for a, b, c in calls]}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"HOME": str(home)}
    r = subprocess.run([PY, "-c", ATTACK_PROG, str(base.SRC), json.dumps(cfg)], capture_output=True, text=True,
                       timeout=180, env=env)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [f"子行程失敗：{r.stderr[-300:]}"] * len(calls)


def attacks(tmp: Path) -> None:
    """2026-12-11 對抗審查的 F1–F6，每條一個佈置（修補前都會紅）。"""
    home = tmp / "ahome"
    home.mkdir()
    # F1：部分開放的 repo，-S 可以一字一字問出舊版內容 → 部分開放時不收 search
    r1 = tmp / "f1"
    r1.mkdir()
    git(r1, "init", "-q", home=home)
    commit(r1, "cfg.md", "api_key=K9z\n", "F1-add", home)
    commit(r1, "cfg.md", "api_key=<redacted>\n", "F1-redact", home)
    commit(r1, "other.md", "x\n", "F1-other", home)
    got = attack(tmp, home, [r1 / "cfg.md"], True, [(r1 / "cfg.md", 20, "api_key=K9"), (r1 / "cfg.md", 20, "")])
    check("F1-" not in got[0] and ("search" in got[0] or "沒有查" in got[0]),
          "F1：部分開放的 repo 不收 search（不能當內容探針）", got[0][:200])
    check("F1-redact" in got[1] and "F1-other" not in got[1], "F1 對照：同一個檔不帶 search 照常列", got[1][:300])
    # F2：允許的檔名在歷史上曾是目錄 → 只列「改到的就是這個檔」的提交
    r2 = tmp / "f2"
    r2.mkdir()
    git(r2, "init", "-q", home=home)
    commit(r2, "notes/secret-a.md", "db_pw=Q7x\n", "F2-DIR-ERA-a", home)
    git(r2, "rm", "-q", "-r", "notes", home=home)
    git(r2, "commit", "-q", "-m", "F2-drop-dir", home=home)
    commit(r2, "notes", "now a file\n", "F2-FILE-notes", home)
    got = attack(tmp, home, [r2 / "notes"], True, [(r2 / "notes", 20, "")])
    check("F2-FILE-notes" in got[0] and "F2-DIR-ERA" not in got[0] and "F2-drop-dir" not in got[0],
          "F2：檔名曾是目錄時不列舊目錄底下的提交", got[0][:300])
    # F3：無效的 .git（空目錄）→ git 會往上找到外層 repo
    o3 = tmp / "f3"
    o3.mkdir()
    git(o3, "init", "-q", home=home)
    commit(o3, "inner/x.md", "x\n", "F3-OUTER-LEAK", home)
    (o3 / "inner" / ".git").mkdir()
    for partial in (False, True):
        got = attack(tmp, home, [o3 / "inner"], partial, [(o3 / "inner" / "x.md", 20, "")])
        # 「沒有查」＝由 repo 判定明確拒絕；只靠 GIT_CEILING_DIRECTORIES 擋的話回的是 git 的錯誤（另一道防線，也不外洩）
        check("F3-OUTER" not in got[0] and got[0].startswith("沒有查"),
              f"F3：無效的 .git 不讓 git 往上找到外層 repo，而且是明確拒絕（開關{'開' if partial else '關'}）", got[0][:200])
    # F4：工作目錄本身是 bare repo（--shared 帶 alternates 指到範圍外）
    x4 = tmp / "f4x"
    x4.mkdir()
    git(x4, "init", "-q", home=home)
    commit(x4, "description", "d\n", "F4-BARE-ALT-LEAK", home)
    w4 = tmp / "f4w"
    w4.mkdir()
    git(w4, "init", "-q", home=home)
    commit(w4, "keep.md", "k\n", "F4-w", home)
    git(w4, "clone", "-q", "--bare", "--shared", str(x4), str(w4 / "B.git"), home=home)
    got = attack(tmp, home, [w4], False, [(w4 / "B.git" / "description", 20, "")])
    # 「沒有查」＝由 bare 判定明確拒絕；只靠路徑過濾擋的話回的是「0 筆」（另一道防線，也不外洩）
    check("F4-BARE" not in got[0] and got[0].startswith("沒有查"), "F4：工作目錄是 bare repo 時明確拒絕", got[0][:200])
    # F5：部分 clone（promisor）→ log -S 會自動 fetch、起別的行程
    s5 = tmp / "f5src"
    s5.mkdir()
    git(s5, "init", "-q", home=home)
    git(s5, "config", "uploadpack.allowFilter", "true", home=home)
    commit(s5, "n.md", "needle\n", "F5-needle", home)
    c5 = tmp / "f5"
    git(tmp, "clone", "-q", "--filter=blob:none", f"file://{s5}", str(c5), home=home)
    got = attack(tmp, home, [c5], False, [(c5 / "n.md", 20, "needle")])
    check("F5-needle" not in got[0] and "沒有查" in got[0], "F5：部分 clone 的 repo 不查（不讓 git 去 fetch）", got[0][:200])
    # F6：家目錄設 log.follow=true → 列出改名前舊路徑（沒開放）的提交
    h6 = tmp / "f6home"
    h6.mkdir()
    (h6 / ".gitconfig").write_text("[log]\n\tfollow = true\n", encoding="utf-8")
    r6 = tmp / "f6"
    r6.mkdir()
    git(r6, "init", "-q", home=home)
    commit(r6, "secret/x.md", "x\n", "F6-SECRET-ONLY", home)
    git(r6, "mv", "secret/x.md", "pub-x.md", home=home)
    git(r6, "commit", "-q", "-m", "F6-move", home=home)
    got = attack(tmp, h6, [r6 / "pub-x.md"], True, [(r6 / "pub-x.md", 20, "")])
    check("F6-SECRET-ONLY" not in got[0], "F6：家目錄的 log.follow 不讓舊路徑的提交出現", got[0][:300])

    # ── 第二輪對抗審查（2026-12-11）R1–R8 ──
    # R1：上層路徑含冒號（GIT_CEILING_DIRECTORIES 用冒號分隔，會被切開）＋ HEAD 是空檔（git 判它無效、往上找）
    o7 = tmp / "r1" / "a:b" / "outer"
    o7.mkdir(parents=True)
    git(o7, "init", "-q", home=home)
    commit(o7, "inner/f.md", "K9x\n", "R1-OUTER-LEAK", home)
    for d in ("objects", "refs"):
        (o7 / "inner" / ".git" / d).mkdir(parents=True)
    (o7 / "inner" / ".git" / "HEAD").write_text("", encoding="utf-8")
    h7 = tmp / "r1home"
    h7.mkdir()
    (h7 / ".gitconfig").write_text("[diff]\n\trelative = true\n", encoding="utf-8")
    got = attack(tmp, h7, [o7 / "inner"], False, [(o7 / "inner" / "f.md", 20, ""), (o7 / "inner" / "f.md", 20, "K9")])
    check(all("R1-OUTER" not in g and g.startswith("沒有查") for g in got),
          "R1：上層路徑有冒號、HEAD 無效時明確拒絕（不跑到外層 repo）", " ／ ".join(g[:120] for g in got))
    # R1 拆開：兩個條件各自都要明確拒絕（合在一起時任一道檢查都擋得住，單拆一道測不出來）
    o8 = tmp / "r1b" / "outer"
    o8.mkdir(parents=True)
    git(o8, "init", "-q", home=home)
    commit(o8, "inner/f.md", "x\n", "R1B-OUTER", home)
    for d in ("objects", "refs"):
        (o8 / "inner" / ".git" / d).mkdir(parents=True)
    (o8 / "inner" / ".git" / "HEAD").write_text("", encoding="utf-8")
    got = attack(tmp, home, [o8 / "inner"], False, [(o8 / "inner" / "f.md", 20, "")])
    check("R1B-OUTER" not in got[0] and got[0].startswith("沒有查"), "R1：只有 HEAD 無效（路徑沒冒號）也明確拒絕", got[0][:200])
    c9 = tmp / "r1c" / "x:y" / "repo"
    c9.mkdir(parents=True)
    git(c9, "init", "-q", home=home)
    commit(c9, "f.md", "x\n", "R1C-colon", home)
    got = attack(tmp, home, [c9], False, [(c9 / "f.md", 20, "")])
    check(got[0].startswith("沒有查") and "冒號" in got[0], "R1：只有上層路徑含冒號（.git 有效）也明確拒絕", got[0][:200])
    # R2：.git/objects 是指到範圍外的 symlink → 不算「整個開放」，比照 alternates 拒絕
    st = tmp / "r2store"
    st.mkdir()
    git(st, "init", "-q", home=home)
    commit(st, "f.md", "db_pw=Q7x\n", "R2-old", home)
    commit(st, "f.md", "db_pw=<redacted>\n", "R2-redact", home)
    w8 = tmp / "r2ws" / "proj"
    (w8 / ".git").mkdir(parents=True)
    for name in ("HEAD", "config"):
        shutil.copy2(st / ".git" / name, w8 / ".git" / name)
    shutil.copytree(st / ".git" / "refs", w8 / ".git" / "refs")
    (w8 / ".git" / "objects").symlink_to(st / ".git" / "objects", target_is_directory=True)
    (w8 / "f.md").write_text("db_pw=<redacted>\n", encoding="utf-8")
    got = attack(tmp, home, [tmp / "r2ws"], False, [(w8 / "f.md", 20, "db_pw=Q7"), (w8 / "f.md", 20, "")])
    check(all("R2-" not in g and g.startswith("沒有查") for g in got), "R2：.git/objects 指到範圍外時明確拒絕", " ／ ".join(g[:120] for g in got))
    # R5：家目錄 diff.relative=true 時，子目錄裡的檔照樣查得到（不是 0 筆）
    r9 = tmp / "r5"
    r9.mkdir()
    git(r9, "init", "-q", home=home)
    commit(r9, "sub/f.md", "x\n", "R5-sub-f", home)
    got = attack(tmp, h7, [r9], False, [(r9 / "sub" / "f.md", 20, "")])
    check("R5-sub-f" in got[0], "R5：家目錄 diff.relative=true 時子目錄的檔照樣列得出來", got[0][:200])
    # R7：檔名含 tab 或 " → 明確拒絕（git 會加引號，比不到）
    for bad in ("ta\tb.md", 'q"x.md'):
        (r9 / bad).write_text("x\n", encoding="utf-8")
    got = attack(tmp, home, [r9], False, [(r9 / "ta\tb.md", 20, ""), (r9 / 'q"x.md', 20, "")])
    check(all(g.startswith("沒有查") and "檔名" in g for g in got), "R7：檔名含控制字元或引號時明確拒絕", " ／ ".join(g[:120] for g in got))
    # R8：config 裡只是「提到」promisor 這個字（remote 網址）不算部分 clone
    git(r9, "remote", "add", "origin", "https://example.invalid/promisor-tools.git", home=home)
    got = attack(tmp, home, [r9], False, [(r9 / "sub" / "f.md", 20, "")])
    check("R5-sub-f" in got[0], "R8：remote 網址裡有 promisor 這個字不擋", got[0][:200])
    # R4：咽喉層單獨要擋（繞過工具層、環境值由測試自己寫死，不借受測的函式算）
    ok = None
    import read_guard as rg
    ok = rg.git_history_argv(5, "", "f.md")
    good_env = {"GIT_CEILING_DIRECTORIES": str(tmp), "GIT_NO_LAZY_FETCH": "1", "__no_ceiling__": "1"}   # repo 根的上一層
    cases = [
        ("R4 合法（環境寫死）", ok, str(r9 / "sub"), good_env),
        ("R4 少了 GIT_NO_LAZY_FETCH", ok, str(r9 / "sub"), {"GIT_CEILING_DIRECTORIES": str(tmp), "__no_ceiling__": "1"}),
        ("R4 ceiling 是別的值", ok, str(r9 / "sub"), {"GIT_CEILING_DIRECTORIES": "/nonexistent", "GIT_NO_LAZY_FETCH": "1", "__no_ceiling__": "1"}),
        ("R4 F3 形狀", ok, str(o3 / "inner"), {"GIT_CEILING_DIRECTORIES": str(o3), "GIT_NO_LAZY_FETCH": "1", "__no_ceiling__": "1"}),
        ("R4 F4 形狀", rg.git_history_argv(5, "", "description"), str(w4 / "B.git"),
         {"GIT_CEILING_DIRECTORIES": str(tmp), "GIT_NO_LAZY_FETCH": "1", "__no_ceiling__": "1"}),
        ("R4 F5 形狀", rg.git_history_argv(5, "needle", "n.md"), str(c5),
         {"GIT_CEILING_DIRECTORIES": str(tmp), "GIT_NO_LAZY_FETCH": "1", "__no_ceiling__": "1"}),
        ("R4 R2 形狀", rg.git_history_argv(5, "db_pw=Q7", "f.md"), str(w8),
         {"GIT_CEILING_DIRECTORIES": str(tmp / "r2ws"), "GIT_NO_LAZY_FETCH": "1", "__no_ceiling__": "1"}),
    ]
    roots = json.dumps([str(r9), str(o3 / "inner"), str(w4), str(c5), str(tmp / "r2ws")])
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"HOME": str(home)}
    r = subprocess.run([PY, "-c", GUARD_PROG, str(base.SRC), roots, "0", json.dumps(cases)], capture_output=True, text=True,
                       timeout=180, env=env)
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        res = {}
    check(res.get("R4 合法（環境寫死）", "").startswith("ran:") and "R5-sub-f" in res.get("R4 合法（環境寫死）", ""),
          "R4：咽喉層放行環境寫死的合法呼叫（ceiling＝repo 根的上一層）", str(res.get("R4 合法（環境寫死）"))[:200] + r.stderr[-200:])
    for label in ("R4 少了 GIT_NO_LAZY_FETCH", "R4 ceiling 是別的值", "R4 F3 形狀", "R4 F4 形狀", "R4 F5 形狀", "R4 R2 形狀"):
        v = res.get(label, "")
        check(v.startswith("denied:"), f"{label} → 咽喉層單獨擋下", v[:200])


async def call_full(url: str, name: str, args: dict) -> tuple[list[str], str]:
    from mcp import Client

    async with Client(url) as client:
        names = sorted(t.name for t in (await client.list_tools()).tools)
        if name not in names:
            return names, "（沒有這支工具）"
        res = await asyncio.wait_for(client.call_tool(name, args), timeout=30)
        return names, "\n".join(getattr(c, "text", "") for c in (getattr(res, "content", None) or []))


def service(tmp: Path, p: dict[str, Path]) -> None:
    code = base.make_copy(tmp / "code")
    extra = {"MCP_READ_ROOTS": str(p["outer"] / "doc.md"), "HOME": str(p["home"])}
    for partial in ("0", "1"):
        env_extra = extra | ({"MCP_GIT_PARTIAL_REPOS": "1"} if partial == "1" else {})
        proc, port, sec = lo.start(code, p["ws"], None, env_extra)
        url = f"http://127.0.0.1:{port}/mcp/{sec}"
        tag = "開關開" if partial == "1" else "開關關"
        try:
            names, text = asyncio.run(call_full(url, "git_file_history", {"path": str(p["full"] / "a.md")}))
            if partial == "0":
                check("git_file_history" in names, "服務（唯讀）：git_file_history 註冊了", str(names))
                check("| 2026-01-02 | SUBJ-edit-a-beta |" in text and "SUBJ-add-a" in text and "SUBJ-touch-other" not in text
                      and "SUBJ-star-file" not in text, "服務：整個開放的 repo 回日期與標題，只列碰過這個檔的", text)
                _, text = asyncio.run(call_full(url, "git_file_history", {"path": str(p["full"] / "a.md"), "search": "beta"}))
                check("SUBJ-edit-a-beta" in text and "SUBJ-add-a" not in text, "服務：search 只列字串次數有變的", text)
                _, text = asyncio.run(call_full(url, "git_file_history", {"path": str(p["full"] / "*.md")}))
                check("SUBJ-star-file" in text and "SUBJ-add-a" not in text and "SUBJ-edit" not in text,
                      "服務：檔名是 *.md 時只列那個檔自己的（不當萬用字元）", text)
                for label, path in (("symlink", p["full"] / "link.md"), ("alternates", p["ws"] / "alt" / "f.md"),
                                    ("commondir", p["ws"] / "cd" / "f.md"), ("worktree", p["ws"] / "wt" / "f.md"),
                                    (".git 是檔", p["sub"] / "f.md")):
                    _, text = asyncio.run(call_full(url, "git_file_history", {"path": str(path)}))
                    check(text.startswith("沒有查") and "SUBJ" not in text, f"服務：{label} → 不查", text[:200])
                for bad in (0, 51):
                    _, text = asyncio.run(call_full(url, "git_file_history", {"path": str(p["full"] / "a.md"), "max_count": bad}))
                    check(text.startswith("錯誤"), f"服務：max_count={bad} → 報錯", text[:120])
            _, text = asyncio.run(call_full(url, "git_file_history", {"path": str(p["outer"] / "secret.md")}))
            check("安全攔截" in text and "SECRETSUBJ" not in text, f"服務（{tag}）：沒開放的檔 → 安全攔截", text[:200])
            _, text = asyncio.run(call_full(url, "git_file_history", {"path": str(p["outer"] / "doc.md")}))
            if partial == "0":
                check("MCP_GIT_PARTIAL_REPOS" in text and "OUTERSUBJ" not in text, "服務（開關關）：部分開放的 repo 拒絕並講明開關", text[:300])
            else:
                check("OUTERSUBJ-doc" in text and "SECRETSUBJ" not in text and "只開放了部分檔案" in text,
                      "服務（開關開）：部分開放的 repo 只列那個檔的、附注意", text)
        finally:
            log = lo.stop(proc, code, port)
        want = "partly opened ones" if partial == "1" else "MCP_GIT_PARTIAL_REPOS is off"
        check("Git file history:" in log and want in log, f"服務（{tag}）：啟動畫面印開關狀態", log[-600:])
    time.sleep(0.3)
    rows = []
    for f in code.glob("activity*.jsonl"):
        rows += [json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()]
    acts = {(r.get("action"), r.get("status")) for r in rows if r.get("action") == "git_file_history"}
    check(("git_file_history", "ok") in acts and ("git_file_history", "blocked") in acts, "服務：活動紀錄有 ok 與 blocked", str(acts))
    proc, port, sec = lo.start(code, p["ws"], "0", extra)
    try:
        names, _ = asyncio.run(call_full(f"http://127.0.0.1:{port}/mcp/{sec}", "list_files", {"path": str(p["ws"])}))
        check(bool(names) and "git_file_history" not in names, "服務（可寫）：不註冊", str(names))
    finally:
        lo.stop(proc, code, port)


def main() -> int:
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="fork-git-")))
    try:
        p = build(tmp)
        guard(tmp, p)
        attacks(tmp)
        service(tmp, p)
    finally:
        for proc in base._procs:
            if proc.poll() is None:
                proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    bad = [r for r in base._results if not r[0]]
    print(f"\ntest_fork_git.py: {len(base._results) - len(bad)}/{len(base._results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
