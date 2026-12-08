#!/usr/bin/env python3
"""規則提醒的範圍：LOCAL_MCP_WORKSPACE 直接指到一個 repo 時，那個 repo 自己也算專案根。fork 新增，2026-12-07。

跑法：.venv/bin/python tests/test_rule_reminder.py        結束碼 0＝全過、1＝有紅
A/B ：SERVER_DIR=<另一棵原始碼目錄> 拿別的版本跑（上游版本「工作區就是 repo」那兩格會紅）。

為什麼有這支：上游把工作區自己排除在「專案根」之外，設計上工作區是放很多專案的母目錄。
把它直接指到單一 repo 時，讀檔永遠不會帶「請先讀 AGENTS.md／CLAUDE.md」與記憶的提醒，而且沒有任何訊號。
只驗「判成哪個專案根」與「提醒文字列了哪些檔」；網頁端的模型讀不讀那些檔驗不到。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = Path(os.environ.get("SERVER_DIR") or REPO).resolve()
PY = sys.executable
_results: list[bool] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append(bool(ok))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


def ask(workspace: Path, target: Path, home: Path) -> dict:
    """在子行程裡 import server，問 target 會被判成哪個專案根、提醒文字是什麼。HOME 指到空目錄，不讀真的全域規則與記憶。"""
    prog = (
        "import json, sys, server\n"
        "from pathlib import Path\n"
        "t = Path(sys.argv[1])\n"
        "root = server._find_project_root_for_rules(t)\n"
        "print(json.dumps({'root': str(root) if root else None, 'reminder': server._build_rule_reminder_if_needed(t)}))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
    env.update(LOCAL_MCP_WORKSPACE=str(workspace), HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([PY, "-B", "-c", prog, str(target)], cwd=SRC, env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-400:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="mcp-rules-") as tmp:
        base = Path(os.path.realpath(tmp))
        home = base / "home"
        home.mkdir()
        parent = base / "parent"
        repo = parent / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()
        (repo / "CLAUDE.md").write_text("# rules\n", encoding="utf-8")
        os.symlink("CLAUDE.md", repo / "AGENTS.md")
        (repo / "sub" / "a.txt").write_text("a\n", encoding="utf-8")
        plain = base / "plain"
        (plain / "sub").mkdir(parents=True)
        (plain / "sub" / "b.txt").write_text("b\n", encoding="utf-8")
        print(f"受測原始碼：{SRC}", flush=True)

        got = ask(repo, repo / "sub" / "a.txt", home)
        check(got["root"] == str(repo), "工作區就是 repo：底下的檔判成這個 repo", str(got["root"]))
        check("CLAUDE.md" in got["reminder"] or "AGENTS.md" in got["reminder"], "工作區就是 repo：讀檔帶規則提醒", got["reminder"][:200])
        n = got["reminder"].count(str(repo) + "/")
        check(n == 1, "規則檔是 symlink 指到同一份時只列一次", f"列了 {n} 次：{got['reminder'][:300]}")

        got = ask(parent, repo / "sub" / "a.txt", home)
        check(got["root"] == str(repo), "工作區是母目錄：照舊判成底下那個 repo（原本的行為不變）", str(got["root"]))
        # 這個情境下「找專案根」會沿路看每層有沒有規則檔；那一步若也被算進去重，真正列提醒時規則檔就全被當成列過了
        n = got["reminder"].count(str(repo) + "/")
        check(n == 1, "工作區是母目錄：提醒照樣列出那個 repo 的規則檔，而且只列一次", f"列了 {n} 次：{got['reminder'][:300]}")

        got = ask(plain, plain / "sub" / "b.txt", home)
        check(got["root"] is None and got["reminder"] == "", "工作區不是 repo 也沒有規則檔：不提醒（不把任何目錄都當專案）", str(got))

        got = ask(repo, plain / "sub" / "b.txt", home)
        check(got["root"] is None, "工作區以外的檔：不提醒", str(got["root"]))

    bad = _results.count(False)
    print(f"\ntest_rule_reminder.py: {len(_results) - bad}/{len(_results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
