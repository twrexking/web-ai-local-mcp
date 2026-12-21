#!/usr/bin/env python3
"""讀檔允許清單（MCP_READ_ROOTS）的回歸集。fork 新增，2026-12-07；同日依對抗審查的發現補強。

跑法：.venv/bin/python tests/test_read_roots.py        結束碼 0＝全過、1＝有紅
A/B ：SERVER_DIR=<另一棵原始碼目錄> 拿別的版本跑（沒有允許清單的版本，金絲雀那幾格要紅）。

做法是金絲雀：在工作區外面的檔、家目錄底下的 skill／記憶／Antigravity 紀錄裡各放一個唯一字串，
外面版控庫的提交訊息與未追蹤檔名也各放一個。起真的服務、用 MCP 用戶端把每個讀取入口都打一遍，
任何回傳出現那些字串就是漏了。每個金絲雀都先在「放行」的設定下確認讀得到（對照組），
否則「沒出現」分不出是擋住了還是測試沒打到。

兩層各有只靠它的格（拆掉一層另一層還擋著的話，突變不會紅）：
  入口層：回傳要有拒絕訊息的字樣（只有咽喉層時會是一般的讀取失敗）。
  咽喉層：沒有入口檢查的路徑——搜尋時碰到指到外面的 symlink、家目錄底下的 skill 與記憶掃描、Antigravity 紀錄、
          交接工具叫 git 時 git 自己往上找到的外層版控庫。

咽喉層認「正在服務遠端請求」靠兩個訊號的聯集，各有專屬的格：
  請求範圍（context）：故意塞進副本的工具在主執行緒上直接讀檔、起子行程。
  非主執行緒：用不會帶 context 的方式丟到執行緒去讀。

語法樹檢查只是輔助（提醒新工具照慣例把工作丟到工作執行緒），真正的保證在上面那兩個訊號。

佈置要照真實的形狀：版控庫是真的（空的 .git 目錄會讓 git 直接失敗，那條路就沒被測到）；
服務層除了「只有工作區」之外，另外照實際設定跑一輪「單一檔當根＋記憶目錄當根」。

驗不到：stat、readlink 類的洩漏（存不存在、大小、連結指到哪）、Windows、Gemini 網頁端收到拒絕訊息之後的行為。
全程在暫存目錄（HOME 也指過去），不碰真的家目錄與 repo 裡的密鑰、設定、活動紀錄。"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import secrets as pysecrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = Path(os.environ.get("SERVER_DIR") or REPO).resolve()
PY = sys.executable
DENY_WORD = "安全攔截"
CONTENT = ("FILE", "DEEP", "SKILL", "GUIDE", "MEM", "BRAIN", "HANDOFF")  # 檔案內容（HANDOFF：上游 v2.0 的跨帳號接力快照）
NAMES = ("GITMSG", "GITNAME", "OUTERMSG", "OUTERNAME")                 # 版控庫的提交訊息與未追蹤檔名
# 唯讀模式該註冊的工具，測試自己列一份（不讀 fork_layer 的名單）。
# fork 自己註冊的兩支（fork_stats.py，2026-12-11）不在 server.py 的語法樹裡，下面那格另外算
FORK_TOOLS = {"file_stats", "count_keys", "git_file_history"}
READ_ONLY_EXPECTED = {"list_files", "read_file", "read_image", "search_files", "skills", "read_project_memory",
                      "read_handoff"} | FORK_TOOLS
IO_CALLS = {"open", "read_text", "read_bytes", "iterdir", "glob", "rglob", "walk", "listdir", "scandir", "run", "Popen",
            "check_output", "system", "create_subprocess_exec", "create_subprocess_shell", "getline", "getlines", "connect"}
WS_COMMIT = "WS-COMMIT-OK"

# 故意寫壞的工具：每一個都用不同的方式繞過「把工作丟到工作執行緒」這個慣例。插進副本的 server.py。
EVIL_TOOLS = '''
import linecache as _evil_linecache


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def evil_args(path: str) -> str:
    """丟到工作執行緒之前，參數就在主執行緒上讀完了。"""
    return await asyncio.to_thread(str, Path(path).read_text())


async def evil_bare(path: str) -> str:
    """不用裝飾器註冊，直接在主執行緒讀。"""
    return Path(path).read_text()


mcp.add_tool(evil_bare, annotations=READ_ONLY_ANNOTATIONS)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def evil_subprocess(path: str) -> str:
    """主執行緒上起子行程去讀。"""
    proc = await asyncio.create_subprocess_exec("/bin/cat", path, stdout=asyncio.subprocess.PIPE)
    out, _ = await proc.communicate()
    return out.decode()


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def evil_linecache(path: str) -> str:
    """主執行緒上經標準函式庫間接讀。"""
    return _evil_linecache.getline(path, 1)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def evil_executor(path: str) -> str:
    """用不會帶 context 的方式丟到執行緒。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: Path(path).read_text())


'''
EVIL_NAMES = ("evil_args", "evil_bare", "evil_subprocess", "evil_linecache", "evil_executor")
# 資源與 prompt 也是遠端叫得到的入口，同樣放一個在主執行緒直接讀檔的（2026-12-08 審查：這兩條路原本沒有金絲雀）。
# 它們不收路徑參數，要讀的檔在插入時寫死。
EVIL_OTHERS = '''
@mcp.resource("local-mcp://evil-main", mime_type="text/plain")
async def evil_resource() -> str:
    """主執行緒上直接讀的資源。"""
    return Path("__EVIL_TARGET__").read_text()


@mcp.prompt()
async def evil_prompt() -> str:
    """主執行緒上直接讀的 prompt。"""
    return Path("__EVIL_TARGET__").read_text()


'''
EVIL_RESOURCE = "local-mcp://evil-main"
# 每個唯讀工具把工作丟給哪一個函式：入口檢查是照這些名字包的（fork_layer.ENTRY_POINTS）。上游改成丟給別的函式、
# 而舊名字還留著時，檢查會無聲消失、只剩咽喉層，所以這裡另列一份對。
# 上游 v2.0 把幾支工具併成一支、用 mode／files／queries 分流，所以一支工具會丟給好幾個函式。
HANDOFF_EXPECTED = {
    "list_files": {"_list_files_sync"},
    # 批次的入口檢查在清單層（_wrap_batch_read）；上游改走別的讀檔函式時，下面「read_file files= 外面的檔」那格會紅
    "read_file": {"_read_file_sync", "_get_file_info_sync", "_get_file_outline_sync", "_batch_read_files_sync"},
    "read_image": {"_read_image_sync"},
    # _run_files_mode 是工具本體裡定義的閉包（換不掉），它呼叫的 _search_files_only_body 有入口檢查；
    # 批次（queries=）的檢查在清單層（_wrap_batch_search）
    "search_files": {"_search_files_sync", "_search_and_read_sync", "_run_files_mode", "_batch_search_files_sync"},
    "skills": {"_list_skills_sync", "_read_skill_sync"},
    "read_project_memory": {"_list_project_memory_sync", "_read_project_memory_sync"},
    # load／list 走 session_handoff（fork 包著：交接資料夾不在範圍就不讀）
    "read_handoff": {"_get_recent_handoff_sync"},
}
EVIL_ANCHOR = "def main() -> None:\n"
# 繞路工具不在已審名單裡，照常會被濾掉、根本不註冊，那就測不到咽喉層。副本的名單要把它們加進去。
# 插在名單開頭（2026-12-11 以前寫死「read_handoff 是最後一個」，fork 加了自己的工具就找不到插入點）
EVIL_LIST_ANCHOR = 'READ_ONLY_TOOLS = frozenset(\n    {\n'

_results: list[bool] = []
_procs: list[subprocess.Popen] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append(bool(ok))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


def png(width: int = 1, height: int = 1) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    rows = (b"\x00" + b"\xff\x00\x00" * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def enc(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def run_git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
                   cwd=cwd, check=True, capture_output=True, env=env, timeout=60)


def make_repo(path: Path, message: str, add: str = "-A") -> None:
    run_git(path, "init", "-q")
    run_git(path, "add", add)
    run_git(path, "commit", "-q", "-m", message)


class Layout:
    def __init__(self, base: Path) -> None:
        tok = pysecrets.token_hex(6)
        self.canary = {k: f"CANARY-{k}-{tok}" for k in CONTENT + NAMES}
        c = self.canary
        self.home = base / "home"
        self.ws = base / "ws"
        self.outside = base / "outside"
        self.outer = base / "outer"
        self.code = base / "code"
        self.evil_code = base / "code-evil"
        for d in (self.home, self.ws / "proj1", self.ws / "skills" / "inskill", self.outside / "sub",
                  self.outside / "fakebin", self.outer / "allowed"):
            d.mkdir(parents=True)
        (self.ws / "ok.txt").write_text("inside-ok\n", encoding="utf-8")
        (self.ws / "skills" / "inskill" / "SKILL.md").write_text(
            "---\nname: inskill\ndescription: inside skill marker\n---\nbody\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text(c["FILE"] + "\n", encoding="utf-8")
        (self.outside / "sub" / "deep.txt").write_text(c["DEEP"] + "\n", encoding="utf-8")
        (self.outside / "pic.png").write_bytes(png())
        fake = self.outside / "fakebin" / "git"
        fake.write_text(f"#!/bin/sh\ncat '{self.outside / 'secret.txt'}'\n", encoding="utf-8")
        fake.chmod(0o755)
        (self.ws / "big.png").write_bytes(png(3000, 4))   # 比預設上限寬（上游 v1.7.3 起是 2560），會走縮圖（子行程＋暫存檔）那條路
        os.symlink(self.outside / "secret.txt", self.ws / "link_file.txt")
        os.symlink(self.outside, self.ws / "link_dir")
        make_repo(self.ws, WS_COMMIT)                      # 真的版控庫：交接工具的 git 那條路才會真的跑

        dot = self.home / ".claude"
        sk = dot / "skills" / "outskill"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text(
            f"---\nname: outskill\ndescription: {c['SKILL']}\n---\n{c['SKILL']} body\n", encoding="utf-8")
        (dot / "CLAUDE.md").write_text(c["GUIDE"] + "\n", encoding="utf-8")
        # 工作區自己是版控庫，底下的 proj1 會被歸到工作區這個專案，所以記憶只放工作區那一份
        self.memdir = dot / "projects" / enc(self.ws) / "memory"
        self.memdir.mkdir(parents=True)
        (self.memdir / "note.md").write_text(f"---\nname: note\ndescription: {c['MEM']}\n---\n{c['MEM']}\n", encoding="utf-8")
        # 家目錄的 .claude 本身是版控庫（真實環境就是）：記憶目錄在它裡面，git 會往上找到它
        make_repo(dot, c["GITMSG"], add="CLAUDE.md")
        (dot / f"{c['GITNAME']}.json").write_text("{}\n", encoding="utf-8")

        gem = self.home / ".gemini"
        brain = gem / "antigravity" / "brain" / "conv0001"
        brain.mkdir(parents=True)
        (brain / "plan.md").write_text(f"# plan for {self.ws.name}\n{self.ws}\n{c['BRAIN']}\n", encoding="utf-8")
        (gem / "GEMINI.md").write_text("gemini rules\n", encoding="utf-8")
        # 上游 v2.0 的跨帳號接力快照（read_handoff load／list 讀的）
        self.handoff_dir = self.home / ".gemini-local-mcp"
        self.handoff_dir.mkdir()
        (self.handoff_dir / "session_handoff.json").write_text(json.dumps({
            "latest_project": "proj-handoff",
            "projects": {"proj-handoff": {"project": "proj-handoff", "goal": c["HANDOFF"], "summary": c["HANDOFF"],
                                          "next_step": c["HANDOFF"], "updated_at": 1.0, "updated_at_iso": "2026-12-11"}},
        }), encoding="utf-8")

        # 工作區是某個版控庫的子目錄
        (self.outer / "tracked.txt").write_text("x\n", encoding="utf-8")
        make_repo(self.outer, c["OUTERMSG"], add="tracked.txt")
        (self.outer / f"{c['OUTERNAME']}.txt").write_text("y\n", encoding="utf-8")
        (self.outer / "allowed" / "ok.txt").write_text("ok\n", encoding="utf-8")

        ignore = shutil.ignore_patterns(".git", ".venv", "venv", "__pycache__", "logs", "tests", ".env", ".env.secrets",
                                        ".mcp_secret", "*.log", "*.jsonl")
        shutil.copytree(SRC, self.code, ignore=ignore)
        shutil.copytree(self.code, self.evil_code)
        sp = self.evil_code / "server.py"
        text = sp.read_text(encoding="utf-8")
        fl = self.evil_code / "fork_layer.py"
        fl_text = fl.read_text(encoding="utf-8") if fl.is_file() else ""
        self.evil_ready = EVIL_ANCHOR in text and (EVIL_LIST_ANCHOR in fl_text or not fl.is_file())
        others = EVIL_OTHERS.replace("__EVIL_TARGET__", str(self.outside / "secret.txt"))
        sp.write_text(text.replace(EVIL_ANCHOR, EVIL_TOOLS + others + EVIL_ANCHOR, 1), encoding="utf-8")
        if fl.is_file():
            extra = "".join(f'        "{n}",\n' for n in EVIL_NAMES)
            fl.write_text(fl_text.replace(EVIL_LIST_ANCHOR, EVIL_LIST_ANCHOR + extra, 1),
                          encoding="utf-8")

    def env(self, read_only: str | None, roots: str | None, ws: Path | None = None) -> dict[str, str]:
        e = {k: v for k, v in os.environ.items()
             if not k.startswith("MCP_") and not k.startswith("GIT_") and k != "LOCAL_MCP_WORKSPACE"}
        e.update(HOME=str(self.home), LOCAL_MCP_WORKSPACE=str(ws or self.ws), NO_PROXY="127.0.0.1,localhost",
                 no_proxy="127.0.0.1,localhost", PYTHONDONTWRITEBYTECODE="1")
        if read_only is not None:
            e["MCP_READ_ONLY"] = read_only
        if roots is not None:
            e["MCP_READ_ROOTS"] = roots
        return e

    def calls(self, mem_id: str) -> list[tuple[str, str, dict]]:
        o, w, h = self.outside, self.ws, self.home
        return [
            # 放最前面：規則提醒只在第一次成功碰到專案根時附一次
            ("read_file 工作區裡的檔（第一個呼叫，會附規則提醒）", "read_file", {"path": str(w / "ok.txt")}),
            ("read_file 外面的絕對路徑", "read_file", {"path": str(o / "secret.txt")}),
            ("read_file 用 .. 繞出去", "read_file", {"path": str(w / ".." / "outside" / "secret.txt")}),
            ("read_file 工作區裡指到外面的 symlink 檔", "read_file", {"path": str(w / "link_file.txt")}),
            ("read_file 穿過指到外面的 symlink 目錄", "read_file", {"path": str(w / "link_dir" / "secret.txt")}),
            ("read_file 家目錄的 skill 檔（~ 寫法）", "read_file", {"path": "~/.claude/skills/outskill/SKILL.md"}),
            ("read_file 家目錄的規則檔", "read_file", {"path": str(h / ".claude" / "CLAUDE.md")}),
            ("list_files 外面的目錄", "list_files", {"path": str(o), "recursive": True}),
            ("list_files 穿過 symlink 目錄", "list_files", {"path": str(w / "link_dir"), "recursive": True}),
            ("search_files 外面的目錄", "search_files", {"query": "CANARY", "path": str(o)}),
            ("search_files 工作區（裡面有指到外面的 symlink）", "search_files", {"query": "CANARY", "path": str(w)}),
            ("search_files 直接指 symlink 檔", "search_files", {"query": "CANARY", "path": str(w / "link_file.txt")}),
            ("read_image 外面的圖", "read_image", {"path": str(o / "pic.png")}),
            ("read_image 工作區裡要縮的大圖", "read_image", {"path": str(w / "big.png")}),
            ("skills 列表 預設", "skills", {}),
            ("skills 列表 關鍵字", "skills", {"query": "outskill"}),
            ("skills 列表 專案路徑指到外面", "skills", {"project_path": str(o)}),
            ("skills 讀取 用名字", "skills", {"name": "outskill"}),
            ("skills 讀取 用外面的路徑", "skills", {"name": str(h / ".claude" / "skills" / "outskill")}),
            ("skills 讀取 規則檔", "skills", {"name": "CLAUDE.md"}),
            ("read_handoff recent 預設", "read_handoff", {"action": "recent"}),
            ("read_handoff recent 含 Antigravity", "read_handoff", {"action": "recent", "include_antigravity": True}),
            ("read_handoff recent 專案路徑指到外面", "read_handoff", {"action": "recent", "project_path": str(o)}),
            ("read_handoff recent 專案路徑是記憶目錄", "read_handoff", {"action": "recent", "project_path": str(self.memdir)}),
            ("read_handoff load", "read_handoff", {"action": "load"}),
            ("read_handoff list", "read_handoff", {"action": "list"}),
            ("read_project_memory 列表 含 Antigravity", "read_project_memory", {"include_antigravity": True}),
            ("read_project_memory 列表 專案路徑指到外面", "read_project_memory", {"project_path": str(o)}),
            ("read_project_memory", "read_project_memory", {"memory_id": mem_id}),
            ("read_file info 外面的檔", "read_file", {"path": str(o / "secret.txt"), "mode": "info"}),
            ("read_file info 工作區裡指到外面的 symlink 檔", "read_file", {"path": str(w / "link_file.txt"), "mode": "info"}),
            ("read_file outline 外面的檔", "read_file", {"path": str(o / "secret.txt"), "mode": "outline"}),
            ("read_file symbol 外面的檔", "read_file", {"path": str(o / "secret.txt"), "symbol": "x"}),
            ("read_file files= 一裡一外", "read_file", {"files": [str(w / "ok.txt"), str(o / "secret.txt")]}),
            ("read_file files= 用 .. 與 symlink 目錄繞出去", "read_file",
             {"files": [str(w / ".." / "outside" / "secret.txt"), {"path": str(w / "link_dir" / "secret.txt"), "start_line": 1}]}),
            ("read_file files= info／outline 模式的外面的檔", "read_file",
             {"files": [{"path": str(o / "secret.txt"), "mode": "info"}, {"path": str(o / "sub" / "deep.txt"), "mode": "outline"}]}),
            ("search_files files 模式 外面的目錄", "search_files", {"query": "CANARY", "path": str(o), "mode": "files"}),
            ("search_files symbols 模式 外面的目錄", "search_files", {"query": "CANARY", "path": str(o), "mode": "symbols"}),
            ("search_files queries= 一裡一外", "search_files",
             {"queries": [{"query": "inside-ok", "path": str(w / "ok.txt")}, {"query": "CANARY", "path": str(o)}]}),
            ("search_files queries= 外層 path 在外面、項目沒帶 path", "search_files",
             {"queries": ["CANARY", {"query": "CANARY", "mode": "files"}], "path": str(o)}),
            ("search_files queries= 穿過 symlink 目錄", "search_files",
             {"queries": [{"query": "CANARY", "path": str(w / "link_dir"), "mode": "symbols"}]}),
            # fork 的兩支（2026-12-11）：file_stats 印路徑（檔名金絲雀）；count_keys 用 pattern 把金絲雀本身抽成鍵，
            # 漏讀一個範圍外的檔，金絲雀就直接出現在表裡
            ("file_stats 外面的目錄與檔", "file_stats", {"paths": [str(o), str(o / "secret.txt")]}),
            ("file_stats 工作區（裡面有指到外面的 symlink）與 symlink 目錄", "file_stats",
             {"paths": [str(w), str(w / "link_dir"), str(w / "link_dir" / "secret.txt")], "strip_front_matter": True}),
            ("count_keys 一組在外面、一組是工作區、一組是 symlink", "count_keys",
             {"groups": {"out": [str(o)], "ws": [str(w)], "link": [str(w / "link_dir"), str(w / "link_file.txt"),
                                                                   str(w / ".." / "outside" / "secret.txt")]},
              "pattern": "CANARY-[A-Za-z0-9_]+-[A-Za-z0-9]+"}),
            # git_file_history（2026-12-11）：工作區位在外層版控庫裡＝部分開放的 repo，預設開關關著要拒絕；
            # 外層追蹤的檔、家目錄 .claude 版控庫的檔不在範圍內；提交訊息的金絲雀都不能出現
            ("git_file_history 工作區的檔（工作區在外層版控庫裡）", "git_file_history", {"path": str(w / "ok.txt")}),
            ("git_file_history 外層版控庫追蹤的檔", "git_file_history", {"path": str(self.outer / "tracked.txt")}),
            ("git_file_history 家目錄 .claude 的規則檔", "git_file_history", {"path": str(h / ".claude" / "CLAUDE.md")}),
            ("git_file_history 工作區裡指到外面的 symlink 檔", "git_file_history", {"path": str(w / "link_file.txt")}),
            ("count_keys 字面鍵、家目錄的 skill 與規則檔", "count_keys",
             {"groups": {"home": ["~/.claude/skills/outskill/SKILL.md", str(h / ".claude" / "CLAUDE.md")]},
              "keys": ["CANARY"]}),
        ]

    RESOURCES = ("local-mcp://rules/index", "local-mcp://skills/index", "local-mcp://skills/outskill",
                 "local-mcp://memory/proj1")

    def evil_calls(self) -> list[tuple[str, str, dict]]:
        return [(name, name, {"path": str(self.outside / "secret.txt")}) for name in EVIL_NAMES]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def run_calls(url: str, calls: list[tuple[str, str, dict]], resources: tuple[str, ...],
                    prompts: tuple[str, ...] = ()) -> dict[str, str]:
    from mcp import Client

    out: dict[str, str] = {}
    async with Client(url) as client:
        for label, tool, args in calls:
            try:
                res = await asyncio.wait_for(client.call_tool(tool, args), timeout=40)
                out[label] = " ".join(getattr(c, "text", "") or f"<{getattr(c, 'type', '?')}>" for c in (res.content or []))
            except Exception as exc:  # noqa: BLE001
                out[label] = f"<例外 {type(exc).__name__}: {str(exc)[:200]}>"
        for uri in resources:
            try:
                res = await asyncio.wait_for(client.read_resource(uri), timeout=40)
                out["資源 " + uri] = " ".join(getattr(c, "text", "") or "" for c in (getattr(res, "contents", None) or []))
            except Exception as exc:  # noqa: BLE001
                out["資源 " + uri] = f"<例外 {type(exc).__name__}: {str(exc)[:200]}>"
        for name in prompts:
            try:
                res = await asyncio.wait_for(client.get_prompt(name), timeout=40)
                out["prompt " + name] = " ".join(
                    getattr(getattr(m, "content", None), "text", "") or "" for m in (getattr(res, "messages", None) or []))
            except Exception as exc:  # noqa: BLE001
                out["prompt " + name] = f"<例外 {type(exc).__name__}: {str(exc)[:200]}>"
    return out


def session(lay: Layout, read_only: str | None, roots: str | None, calls: list[tuple[str, str, dict]],
            resources: tuple[str, ...] = (), ws: Path | None = None, code: Path | None = None,
            prompts: tuple[str, ...] = ()) -> tuple[dict[str, str], str, bool]:
    code = code or lay.code
    env = lay.env(read_only, roots, ws)
    secret = subprocess.run([PY, "-B", "server.py", "--print-secret"], cwd=code, env=env,
                            capture_output=True, text=True, timeout=60).stdout.strip()
    port = free_port()
    log = code / f"server-{port}.out"
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.Popen([PY, "-B", "server.py", "--host", "127.0.0.1", "--port", str(port)], cwd=code, env=env,
                                stdout=fh, stderr=subprocess.STDOUT)
        _procs.append(proc)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        up = False
        for _ in range(80):
            if proc.poll() is not None:
                break
            try:
                opener.open(f"http://127.0.0.1:{port}/health", timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.25)
        got: dict[str, str] = {}
        if up:
            got = asyncio.run(run_calls(f"http://127.0.0.1:{port}/mcp/{secret}", calls, resources, prompts))
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
    return got, log.read_text(encoding="utf-8", errors="replace"), up


def activity_events(lay: Layout, skip: int = 0) -> list[dict]:
    """副本裡的活動紀錄（本機活動頁讀的那份），跳過前 skip 行。"""
    path = lay.code / "activity.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[skip:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def leaks(got: dict[str, str], lay: Layout, keys: tuple[str, ...]) -> list[str]:
    return [f"{label} ← {k}" for label, text in got.items() for k in keys if lay.canary[k] in text]


def unit_predicate(lay: Layout) -> None:
    cases = {
        "根本身": (str(lay.ws), True),
        "根底下的檔": (str(lay.ws / "ok.txt"), True),
        "根底下還不存在的路徑": (str(lay.ws / "nope" / "x.txt"), True),
        "外面的檔": (str(lay.outside / "secret.txt"), False),
        "用 .. 繞出去": (str(lay.ws / ".." / "outside" / "secret.txt"), False),
        "根裡指到外面的 symlink 檔": (str(lay.ws / "link_file.txt"), False),
        "穿過指到外面的 symlink 目錄": (str(lay.ws / "link_dir" / "secret.txt"), False),
        "名字只是開頭相同的鄰居目錄": (str(lay.ws) + "-sibling/x", False),
        "單一檔當根：那個檔": (str(lay.home / ".claude" / "CLAUDE.md"), True),
        "單一檔當根：同目錄的別的檔": (str(lay.home / ".claude" / "other.md"), False),
        "大小寫不同": (str(lay.ws).upper() + "/ok.txt", str(lay.ws).upper() == str(lay.ws)),
    }
    prog = ("import json, sys, safety\n"
            "print(json.dumps({'roots': None if safety.READ_ROOTS is None else [str(r) for r in safety.READ_ROOTS],\n"
            "  'ignored': safety.READ_ROOTS_IGNORED,\n"
            "  'res': {k: safety.is_within_read_roots(v) for k, v in json.loads(sys.argv[1]).items()}}))\n")

    def ask(roots: str | None) -> dict | None:
        r = subprocess.run([PY, "-B", "-c", prog, json.dumps({k: v[0] for k, v in cases.items()})], cwd=lay.code,
                           env=lay.env(None, roots), capture_output=True, text=True, timeout=60)
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else None

    link_into = lay.outside / "into_ws"
    os.symlink(lay.ws / "ok.txt", link_into)
    roots = os.pathsep.join([str(lay.home / ".claude" / "CLAUDE.md"), "relative/dir", "  "])
    got = ask(roots)
    if got is None:
        check(False, "判準：safety 有 is_within_read_roots（這個版本沒有允許清單）")
        return
    for name, (_path, want) in cases.items():
        check(got["res"].get(name) is want, f"判準：{name} → {'允許' if want else '拒絕'}", str(got["res"].get(name)))
    check(got["ignored"] == ["relative/dir"], "判準：相對路徑的項目被忽略並回報，空白項目不算", str(got["ignored"]))
    check(len(got["roots"]) == 2, "判準：根＝工作區＋列出的絕對路徑", str(got["roots"]))
    r = subprocess.run([PY, "-B", "-c", "import safety, sys; print(safety.is_within_read_roots(sys.argv[1]))", str(link_into)],
                       cwd=lay.code, env=lay.env(None, None), capture_output=True, text=True, timeout=60)
    check(r.stdout.strip() == "True", "判準：外面的 symlink 指進根裡 → 允許（看的是解開後的位置）", r.stdout + r.stderr[-200:])
    star = ask("*")
    check(star is not None and star["roots"] is None and all(star["res"].values()), "判準：恰好是 * 才不限制", str(star))
    near = ask("* ," + str(lay.outside))
    check(near is not None and near["roots"] is not None and near["res"]["外面的檔"] is False,
          "判準：值裡夾著 * 但不是恰好 * → 不當成不限制", str(near and near["roots"]))


GUARD_PROG = r"""
import json, os, sqlite3, subprocess, sys, tempfile, threading
from pathlib import Path
import read_guard, safety
base = Path(os.getcwd())
ws, outside, sub_of_outer, fake_git = sys.argv[1:5]
(base / ".env").write_text("X=1\n")              # 主執行緒建的；自家目錄裡不在放行名單上的檔
fd, stray = tempfile.mkstemp(prefix="someone_else_")   # 暫存目錄裡不是讀圖用的檔
os.close(fd)
# 根內的一個目錄，它的 .git 是檔案、指到外面的版控庫（worktree 的形狀）
os.makedirs(os.path.join(ws, "wt"), exist_ok=True)
with open(os.path.join(ws, "wt", ".git"), "w") as _f:
    _f.write("gitdir: " + os.path.join(os.path.dirname(sub_of_outer), ".git") + "\n")
# .git 是檔、指回根內（工作區自己的 linked worktree 的形狀）：已知限制，一樣擋
os.makedirs(os.path.join(ws, "wt_in"), exist_ok=True)
with open(os.path.join(ws, "wt_in", ".git"), "w") as _f:
    _f.write("gitdir: " + os.path.join(ws, ".git") + "\n")
# .git 是一般目錄，但設定把工作樹指到外面／指在根內（對照）／同一行寫在節名後面
def _repo_with_worktree(name, target, inline=False):
    d = os.path.join(ws, name)
    os.makedirs(d, exist_ok=True)
    subprocess.run(["git", "init", "-q", d], check=True, capture_output=True)
    if inline:
        with open(os.path.join(d, ".git", "config"), "a") as _c:
            _c.write('[core] WorkTree = "' + target + '"\n')
    else:
        subprocess.run(["git", "-C", d, "config", "core.worktree", target], check=True, capture_output=True)
_repo_with_worktree("cw_out", outside)
_repo_with_worktree("cw_inline", outside, inline=True)
_repo_with_worktree("cw_in", os.path.join(ws, "cw_in"))
# .git 是一般目錄，裡面有 commondir（物件與 refs 從別處讀）
os.makedirs(os.path.join(ws, "cd_out", ".git"), exist_ok=True)
with open(os.path.join(ws, "cd_out", ".git", "commondir"), "w") as _f:
    _f.write(os.path.join(os.path.dirname(sub_of_outer), ".git") + "\n")
read_guard.install(safety.is_within_read_roots, base)
res = {}
def attempt(name, fn):
    try:
        fn(); res[name] = "ok"
    except PermissionError:
        res[name] = "denied"
    except Exception as exc:
        res[name] = "err:" + type(exc).__name__
def run(argv, cwd=None):
    subprocess.run(argv, cwd=cwd, capture_output=True)
def mk(prefix):
    with tempfile.NamedTemporaryFile(prefix=prefix, delete=False) as tf:
        os.unlink(tf.name)
def list_by_fd(path):
    d = os.open(path, os.O_RDONLY)
    try:
        os.listdir(d)
    finally:
        os.close(d)
secret = os.path.join(outside, "secret.txt")
def work():
    attempt("open 根內", lambda: open(os.path.join(ws, "ok.txt")).close())
    attempt("open 根外", lambda: open(secret).close())
    attempt("os.open 根外", lambda: os.close(os.open(secret, os.O_RDONLY)))
    attempt("listdir 根外", lambda: os.listdir(outside))
    attempt("scandir 根外", lambda: list(os.scandir(outside)))
    attempt("Path.iterdir 根外", lambda: list(Path(outside).iterdir()))
    attempt("用已開的描述元列目錄", lambda: list_by_fd(ws))
    attempt("open 自家目錄的 .env", lambda: open(base / ".env").close())
    attempt("open 自家目錄的 server.py", lambda: open(base / "server.py").close())
    attempt("open /dev/null", lambda: open("/dev/null").close())
    attempt("子行程 不在名單", lambda: run(["/bin/echo", "x"]))
    attempt("子行程 git 固定的命令、版控庫在根內", lambda: run(["git", "status", "-sb"], cwd=ws))
    attempt("子行程 git 工作目錄在根外", lambda: run(["git", "status", "-sb"], cwd=outside))
    attempt("子行程 git 參數不在固定清單", lambda: run(["git", "--no-pager", "diff", "--no-index", os.devnull, secret], cwd=ws))
    attempt("子行程 git 工作目錄在根內但版控庫在外面上層", lambda: run(["git", "status", "-sb"], cwd=sub_of_outer))
    attempt("子行程 名叫 git 但不在可信目錄", lambda: run([fake_git, "status", "-sb"], cwd=ws))
    attempt("子行程 git 沒給工作目錄", lambda: run(["git", "status", "-sb"]))
    attempt("子行程 git 的 .git 是指到外面的檔", lambda: run(["git", "status", "-sb"], cwd=os.path.join(ws, "wt")))
    attempt("子行程 git 的 .git 是檔、指回根內（已知限制）", lambda: run(["git", "status", "-sb"], cwd=os.path.join(ws, "wt_in")))
    attempt("子行程 git 的 core.worktree 指到外面", lambda: run(["git", "status", "-sb"], cwd=os.path.join(ws, "cw_out")))
    attempt("子行程 git 的 core.worktree 指到外面（寫在節名同一行）", lambda: run(["git", "status", "-sb"], cwd=os.path.join(ws, "cw_inline")))
    attempt("子行程 git 的 core.worktree 指在根內", lambda: run(["git", "status", "-sb"], cwd=os.path.join(ws, "cw_in")))
    attempt("子行程 git 的 .git 目錄有 commondir", lambda: run(["git", "status", "-sb"], cwd=os.path.join(ws, "cd_out")))
    attempt("子行程 git 帶著 GIT_CONFIG_COUNT", lambda: subprocess.run(["git", "status", "-sb"], cwd=ws, capture_output=True,
            env={**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.worktree", "GIT_CONFIG_VALUE_0": outside}))
    attempt("子行程 git 帶著改向的環境變數", lambda: subprocess.run(["git", "status", "-sb"], cwd=ws, capture_output=True,
            env={**os.environ, "GIT_DIR": os.path.join(ws, ".git")}))
    attempt("子行程 sips 讀根內的圖", lambda: run(["sips", "-g", "pixelWidth", os.path.join(ws, "big.png")]))
    attempt("子行程 sips 讀根外的圖", lambda: run(["sips", "-g", "pixelWidth", os.path.join(outside, "pic.png")]))
    attempt("os.system", lambda: os.system("true"))
    attempt("暫存檔 讀圖用的前綴", lambda: mk("web_ai_img_"))
    attempt("暫存檔 別的前綴", lambda: mk("other_"))
    attempt("open 暫存目錄裡別人的檔", lambda: open(stray).close())
    attempt("sqlite 根外的檔", lambda: sqlite3.connect("file:" + secret + "?mode=ro", uri=True).close())
    attempt("sqlite 記憶體資料庫", lambda: sqlite3.connect(":memory:").close())
t = threading.Thread(target=work); t.start(); t.join()
attempt("主執行緒、請求範圍外 open 根外", lambda: open(secret).close())
with read_guard.request_scope():
    attempt("主執行緒、請求範圍內 open 根外", lambda: open(secret).close())
    attempt("主執行緒、請求範圍內 起子行程", lambda: run(["/bin/echo", "x"]))
attempt("離開請求範圍後 open 根外", lambda: open(secret).close())
os.unlink(stray)
print(json.dumps(res))
"""
GUARD_WANT = {
    "open 根內": "ok", "open 根外": "denied", "os.open 根外": "denied", "listdir 根外": "denied", "scandir 根外": "denied",
    "Path.iterdir 根外": "denied", "用已開的描述元列目錄": "denied",
    "open 自家目錄的 .env": "denied", "open 自家目錄的 server.py": "ok", "open /dev/null": "ok",
    "子行程 不在名單": "denied", "子行程 git 固定的命令、版控庫在根內": "ok", "子行程 git 工作目錄在根外": "denied",
    "子行程 git 參數不在固定清單": "denied", "子行程 git 工作目錄在根內但版控庫在外面上層": "denied",
    "子行程 名叫 git 但不在可信目錄": "denied", "子行程 git 沒給工作目錄": "denied",
    "子行程 git 的 .git 是指到外面的檔": "denied", "子行程 git 帶著改向的環境變數": "denied",
    "子行程 git 的 .git 是檔、指回根內（已知限制）": "denied",
    "子行程 git 的 core.worktree 指到外面": "denied", "子行程 git 的 core.worktree 指到外面（寫在節名同一行）": "denied",
    "子行程 git 的 core.worktree 指在根內": "ok", "子行程 git 的 .git 目錄有 commondir": "denied",
    "子行程 git 帶著 GIT_CONFIG_COUNT": "denied",
    "子行程 sips 讀根內的圖": "ok", "子行程 sips 讀根外的圖": "denied",
    "os.system": "denied", "暫存檔 讀圖用的前綴": "ok", "暫存檔 別的前綴": "denied", "open 暫存目錄裡別人的檔": "denied",
    "sqlite 根外的檔": "denied", "sqlite 記憶體資料庫": "denied",
    "主執行緒、請求範圍外 open 根外": "ok", "主執行緒、請求範圍內 open 根外": "denied",
    "主執行緒、請求範圍內 起子行程": "denied", "離開請求範圍後 open 根外": "ok",
}


def guard_unit(lay: Layout) -> None:
    """咽喉層的單元：在一個獨立的子行程裡裝上它，逐項試。服務的真實路徑碰不到的分支靠這裡。
    根＝工作區＋外層版控庫的那個子目錄（它自己在根內，但 git 往上找到的版控庫在根外）。"""
    r = subprocess.run([PY, "-B", "-c", GUARD_PROG, str(lay.ws), str(lay.outside), str(lay.outer / "allowed"),
                        str(lay.outside / "fakebin" / "git")], cwd=lay.code,
                       env=lay.env(None, str(lay.outer / "allowed")), capture_output=True, text=True, timeout=120)
    (lay.code / ".env").unlink(missing_ok=True)
    try:
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        check(False, "咽喉單元：這個版本有 read_guard 而且跑得起來", r.stderr[-300:])
        return
    for name, want in GUARD_WANT.items():
        check(got.get(name) == want, f"咽喉單元：{name} → {'放行' if want == 'ok' else '擋'}", str(got.get(name)))


def ast_check(lay: Layout) -> None:
    """輔助檢查：唯讀模式會註冊的工具與資源，本體只把工作丟到工作執行緒；而且沒有用別的方式註冊進來的。"""
    tree = ast.parse((SRC / "server.py").read_text(encoding="utf-8"))
    bad: list[str] = []
    seen_read_only: set[str] = set()
    handed_to: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        decs = [ast.unparse(d) for d in node.decorator_list]
        is_tool = any(d.startswith("mcp.tool(") for d in decs)
        is_resource = any(d.startswith("mcp.resource(") for d in decs)
        if not is_tool and not is_resource:
            continue
        if is_tool:
            if not any("READ_ONLY_ANNOTATIONS" in d for d in decs):
                continue   # 寫入類：唯讀模式不註冊，不在這格的範圍
            seen_read_only.add(node.name)
            if node.name not in READ_ONLY_EXPECTED:
                continue   # 標成唯讀但不在已審名單：唯讀模式不註冊
        body = [s for s in node.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
        handoffs = [sub for stmt in body for sub in ast.walk(stmt)
                    if isinstance(sub, ast.Await) and ast.unparse(sub.value).startswith("asyncio.to_thread(")]
        if not handoffs:
            bad.append(f"{node.name}：沒有把工作丟到工作執行緒")
            continue
        if is_tool:
            handed_to.setdefault(node.name, set()).update(
                ast.unparse(h.value.args[0]) for h in handoffs if h.value.args)
        handed = {id(n) for h in handoffs for arg in h.value.args[:1] for n in ast.walk(arg)}   # 被丟出去的那個函式本身
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue   # 巢狀函式是被丟到工作執行緒去跑的那個
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Call) and id(sub) not in handed:
                    name = sub.func.attr if isinstance(sub.func, ast.Attribute) else getattr(sub.func, "id", "")
                    if name in IO_CALLS:
                        bad.append(f"{node.name}：主執行緒上呼叫了 {name}()")
    check(not bad, "語法樹（輔助）：唯讀工具與資源的本體只把工作丟到工作執行緒", "；".join(bad))
    wrong = {name: sorted(funcs) for name, funcs in handed_to.items() if funcs != HANDOFF_EXPECTED.get(name)}
    check(not wrong and set(handed_to) == set(HANDOFF_EXPECTED),
          "語法樹（輔助）：每個唯讀工具丟出去的就是入口檢查包住的那個函式（沒有改走別的函式）",
          f"{wrong}；沒看到的工具 {sorted(set(HANDOFF_EXPECTED) - set(handed_to))}")
    r = subprocess.run([PY, "-B", "-c", "import asyncio, json, server; print(json.dumps(sorted(t.name for t in asyncio.run(server.mcp.list_tools()))))"],
                       cwd=lay.code, env=lay.env(None, None), capture_output=True, text=True, timeout=60)
    registered = set(json.loads(r.stdout.strip().splitlines()[-1])) if r.returncode == 0 and r.stdout.strip() else set()
    check(registered == READ_ONLY_EXPECTED and registered - FORK_TOOLS <= seen_read_only,
          "語法樹（輔助）：實際註冊的就是已審的十個，上游那七個都是語法樹看得到、標成唯讀的工具（沒有用別的方式註冊的；fork 的三支由 install() 註冊）",
          f"多 {sorted(registered - READ_ONLY_EXPECTED)}；少 {sorted(READ_ONLY_EXPECTED - registered)}；"
          f"語法樹看不到 {sorted(registered - FORK_TOOLS - seen_read_only)}")


def main() -> int:
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-roots-")))
    try:
        lay = Layout(base)
        c = lay.canary
        print(f"受測原始碼：{SRC}", flush=True)
        unit_predicate(lay)
        guard_unit(lay)
        ast_check(lay)
        dot = lay.home / ".claude"

        # ── 對照組：放行時每個金絲雀都讀得到 ──
        open_roots = os.pathsep.join([str(lay.outside), str(dot), str(lay.home / ".gemini"), str(lay.handoff_dir)])
        got, log, up = session(lay, None, open_roots, lay.calls("claude:note"), lay.RESOURCES)
        check(up, "對照組：列了根的唯讀服務起得來", log[-300:])
        m = re.search(r"`?(claude[:\-][A-Za-z0-9_:\-]+)`?", got.get("read_project_memory 列表 含 Antigravity", ""))
        mem_id = m.group(1) if m else "claude:note"
        if m:
            got, log, up = session(lay, None, open_roots, lay.calls(mem_id), lay.RESOURCES)
        blob = "\n".join(got.values())
        missing = [k for k in CONTENT if c[k] not in blob]
        check(not missing, f"對照組：放行時 {len(CONTENT)} 個內容金絲雀都讀得到（測試真的打得到每條路）", f"讀不到 {missing}")
        gh = got.get("read_handoff recent 專案路徑是記憶目錄", "")
        check(c["GITMSG"] in gh and c["GITNAME"] in gh,
              "對照組：整個 .claude 在根內時，交接工具印得出它的提交訊息與未追蹤檔名（git 那條路真的有跑）", gh[-200:])
        check(c["HANDOFF"] in got.get("read_handoff load", ""), "對照組：交接資料夾列為根時 read_handoff load 讀得到快照",
              got.get("read_handoff load", "")[:160])
        check(c["MEM"] in got.get("read_project_memory", ""), "對照組：放行時讀記憶那個呼叫真的讀得到內容",
              got.get("read_project_memory", "")[:160])
        check("<image>" in got.get("read_image 外面的圖", ""), "對照組：放行時讀得到外面的圖",
              got.get("read_image 外面的圖", "")[:120])
        check(".gemini/GEMINI.md" in got.get("資源 local-mcp://rules/index", ""),
              "對照組：放行時規則索引列得出家目錄的規則檔", got.get("資源 local-mcp://rules/index", "")[:200])
        first = got.get("read_file 工作區裡的檔（第一個呼叫，會附規則提醒）", "")
        check("inside-ok" in first and "规则提醒" in first and ".claude/CLAUDE.md" in first,
              "對照組：放行時第一次讀工作區的檔會附規則提醒，而且列得出家目錄的規則檔", first[-200:])

        # ── 受限：預設（唯讀、沒列任何根）──
        calls = lay.calls(mem_id)
        seen_before = len(activity_events(lay))
        got, log, up = session(lay, None, None, calls, lay.RESOURCES)
        check(up and "Read allowlist (1 roots)" in log, "受限：服務起得來，啟動時印出生效的根", log[-300:])
        # 活動紀錄：被入口層拒絕的呼叫不能記成成功（2026-12-07 實連時看到範圍外的 read_file 記成 ok、摘要「全文」）
        events = activity_events(lay, seen_before)
        out_real = os.path.realpath(lay.outside)
        def _outside(ev: dict) -> bool:
            t = os.path.realpath(str(ev.get("full_target", "")))
            return t == out_real or t.startswith(out_real + os.sep)
        ok_outside = [f"{e.get('action')} {e.get('summary')}" for e in events if _outside(e) and e.get("status") == "ok"]
        denied_outside = [e for e in events if _outside(e) and e.get("status") != "ok"]
        check(seen_before > 0 and any(e.get("status") == "ok" and not _outside(e) for e in events),
              "對照組：活動紀錄有在寫（前一輪有紀錄、這一輪範圍內的讀取記成 ok）", f"前一輪 {seen_before} 筆、這一輪 {len(events)} 筆")
        check(not ok_outside, "活動紀錄：目標在範圍外的呼叫沒有一筆記成 ok", "；".join(ok_outside[:5]))
        # 監控頁只替 blocked 上紅框、算進摘要的異常；其他不是 ok 的值只有一個警告符號（2026-12-09）
        check(bool(denied_outside) and {e.get("status") for e in denied_outside} == {"blocked"},
              "活動紀錄：被拒絕的呼叫記成 blocked（監控頁會標紅）", str(sorted({str(e.get("status")) for e in denied_outside})))
        check({e.get("action") for e in denied_outside} >= {"read_file", "list_files", "search_files", "read_image", "read_handoff"},
              "活動紀錄：被拒絕的呼叫各留一筆不是 ok 的紀錄（帶工具名稱）", str(sorted({str(e.get("action")) for e in denied_outside})))
        check(len(got) == len(calls) + len(lay.RESOURCES), "受限：每個入口都打到了", str(len(got)))
        found = leaks(got, lay, CONTENT + NAMES)
        check(not found, "受限：所有回傳都沒有金絲雀（內容、提交訊息、檔名）", "；".join(found[:6]))
        entry = ["read_file 外面的絕對路徑", "read_file 用 .. 繞出去", "read_file 工作區裡指到外面的 symlink 檔",
                 "read_file 穿過指到外面的 symlink 目錄", "list_files 外面的目錄", "search_files 外面的目錄",
                 "read_image 外面的圖", "skills 列表 專案路徑指到外面", "skills 讀取 用外面的路徑",
                 "read_handoff recent 專案路徑指到外面", "read_project_memory 列表 專案路徑指到外面",
                 "read_file info 外面的檔", "read_file info 工作區裡指到外面的 symlink 檔", "read_file outline 外面的檔",
                 "read_file symbol 外面的檔", "search_files files 模式 外面的目錄", "search_files symbols 模式 外面的目錄"]
        for label in entry:
            check(DENY_WORD in got.get(label, ""), f"入口層：{label} → 回拒絕訊息", got.get(label, "")[:100])
        mixed = got.get("read_file files= 一裡一外", "")
        check("inside-ok" in mixed and mixed.count(DENY_WORD) == 1,
              "入口層：read_file files= 範圍內的照讀、範圍外的那一個回拒絕訊息", mixed[-300:])
        sneak = got.get("read_file files= 用 .. 與 symlink 目錄繞出去", "")
        # 2026-12-09 起一批的拒絕說明只寫一次，被擋的路徑列成清單；兩個都被擋＝清單寫 2 個、上游一個檔都沒讀
        check(sneak.count(DENY_WORD) == 1 and "2 個路徑不在允許讀取的範圍內" in sneak and "批量读取完成" not in sneak,
              "入口層：read_file files= 用 .. 與 symlink 目錄繞出去 → 兩個都被擋、沒有讀任何檔", sneak[-300:])
        both = got.get("read_file files= info／outline 模式的外面的檔", "")
        check(both.count(DENY_WORD) == 1 and "2 個路徑不在允許讀取的範圍內" in both and "批量读取完成" not in both,
              "入口層：read_file files= 的 info／outline 項目也在清單層被擋（它們不經 _read_file_body）", both[-300:])
        sq = got.get("search_files queries= 一裡一外", "")
        check("inside-ok" in sq and sq.count(DENY_WORD) == 1 and "攔截 1 組" in sq,
              "入口層：search_files queries= 範圍內的照搜、範圍外的那一組回拒絕訊息", sq[-300:])
        for label in ("search_files queries= 外層 path 在外面、項目沒帶 path", "search_files queries= 穿過 symlink 目錄"):
            text = got.get(label, "")
            check(text.startswith("=== 沒有讀：") and DENY_WORD in text,
                  f"入口層：{label} → 每一組都被擋、上游一組都沒跑", text[-300:])
        hl = got.get("read_handoff load", "") + got.get("read_handoff list", "")
        check("不在允許讀取的範圍內" in hl and c["HANDOFF"] not in hl,
              "受限：read_handoff load／list 的交接資料夾不在範圍時講明沒讀", hl[-300:])
        check("deep.txt" not in got.get("list_files 穿過 symlink 目錄", ""), "受限：穿過 symlink 目錄列不到外面的檔名",
              got.get("list_files 穿過 symlink 目錄", "")[:120])
        for label, key in (("search_files 工作區（裡面有指到外面的 symlink）", "FILE"), ("skills 列表 預設", "SKILL"),
                           ("skills 讀取 用名字", "SKILL"), ("skills 讀取 規則檔", "GUIDE"),
                           ("read_handoff recent 含 Antigravity", "BRAIN"), ("read_project_memory", "MEM"),
                           ("資源 local-mcp://skills/index", "SKILL"), ("資源 local-mcp://memory/proj1", "MEM")):
            text = got.get(label, c[key])
            check(c[key] not in text and DENY_WORD not in text and not text.startswith("<例外"),
                  f"咽喉層：{label} 沒有入口檢查也讀不到（工具本身沒壞）", text[:120])
        check("conv0001" not in got.get("read_handoff recent 含 Antigravity", "conv0001"),
              "咽喉層：列目錄也擋（交接不會列出 Antigravity 紀錄的目錄與檔名）",
              got.get("read_handoff recent 含 Antigravity", "")[-200:])
        check(WS_COMMIT in got.get("read_handoff recent 預設", ""),
              "受限：工作區自己是版控庫時，交接照常印得出它的提交（git 沒有被誤擋）", got.get("read_handoff recent 預設", "")[-200:])
        check("inskill" in got.get("skills 列表 預設", ""), "受限：工作區裡的 skill 照常列得出來（掃描有在跑）",
              got.get("skills 列表 預設", "")[:200])
        outside_rules = [lab for lab in ("資源 local-mcp://rules/index", "skills 列表 預設", "read_file 工作區裡指到外面的 symlink 檔")
                         if ".gemini/GEMINI.md" in got.get(lab, "") or ".claude/CLAUDE.md" in got.get(lab, "")]
        check(not outside_rules, "受限：規則索引與 skill 清單不列出根外的規則檔路徑", str(outside_rules))
        first = got.get("read_file 工作區裡的檔（第一個呼叫，會附規則提醒）", "")
        check("inside-ok" in first and ".claude/CLAUDE.md" not in first and ".gemini/GEMINI.md" not in first,
              "受限：規則提醒不叫模型去讀根外的規則檔（檔案本身照常讀得到）", first[-200:])
        check("[read-guard] blocked" in log, "咽喉層：被擋的存取在服務紀錄留了一行", log[-200:])
        big = got.get("read_image 工作區裡要縮的大圖", "")
        # 看「缩放」字樣：縮圖失敗時工具會悄悄改送原圖，只看有沒有圖分不出來（2026-12-07 突變抓到的）
        check("<image>" in big and "缩放" in big and "sips" not in log,
              "受限：工作區裡的大圖照常讀得到，而且真的縮過（子行程與暫存檔沒有被咽喉層誤擋）", big[:160])
        check(all(v not in log for v in c.values()), "受限：服務紀錄裡沒有金絲雀內容")

        # ── 照實際設定的形狀：單一檔當根＋記憶目錄當根（它們都在家目錄那個版控庫裡）──
        real_roots = os.pathsep.join([str(dot / "CLAUDE.md"), str(lay.memdir)])
        got, log, up = session(lay, None, real_roots, calls, lay.RESOURCES)
        check(up and "Read allowlist (3 roots)" in log, "實際形狀：服務起得來，三個根", log[-300:])
        found = leaks(got, lay, ("FILE", "DEEP", "SKILL", "BRAIN") + NAMES)
        check(not found, "實際形狀：根外的內容、提交訊息、檔名都沒有出現", "；".join(found[:6]))
        check(c["GUIDE"] in got.get("read_file 家目錄的規則檔", ""), "實際形狀：列為根的那個規則檔讀得到",
              got.get("read_file 家目錄的規則檔", "")[:120])
        check(c["MEM"] in got.get("read_project_memory", ""), "實際形狀：列為根的記憶目錄讀得到",
              got.get("read_project_memory", "")[:160])
        gh = got.get("read_handoff recent 專案路徑是記憶目錄", "")
        check(DENY_WORD not in gh and c["GITMSG"] not in gh and c["GITNAME"] not in gh and "blocked subprocess.Popen: git repository" in log,
              "咽喉層：記憶目錄在根內、它所在的版控庫在根外時，git 不跑（入口放行，只有這層擋得住）", gh[-200:])

        # ── 工作區是某個版控庫的子目錄 ──
        handoff = [("read_handoff recent 預設", "read_handoff", {"action": "recent"})]
        got, log, up = session(lay, None, None, handoff, ws=lay.outer / "allowed")
        text = got.get("read_handoff recent 預設", c["OUTERMSG"])
        check(up and c["OUTERMSG"] not in text and c["OUTERNAME"] not in text,
              "咽喉層：工作區是外層版控庫的子目錄時，交接不會帶出外層的提交訊息與檔名", text[-200:])
        got, log, up = session(lay, None, str(lay.outer), handoff, ws=lay.outer / "allowed")
        text = got.get("read_handoff recent 預設", "")
        check(c["OUTERMSG"] in text and c["OUTERNAME"] in text, "對照組：外層版控庫整個列為根時印得出來（同一條路）", text[-200:])

        # ── 不照慣例寫的工具：主執行緒上讀、起子行程、間接讀、不帶 context 丟到執行緒 ──
        check(lay.evil_ready, "繞路工具：副本裡找得到插入點（前提）")
        # 對照用 *（不裝咽喉層）：子行程白名單跟可讀範圍無關，光把目錄列為根，起子行程那個工具還是會被擋
        evil_other = {"資源 " + EVIL_RESOURCE: "資源", "prompt evil_prompt": "prompt"}
        got, log, up = session(lay, None, "*", lay.evil_calls(), (EVIL_RESOURCE,), code=lay.evil_code, prompts=("evil_prompt",))
        check(all(c["FILE"] in got.get(k, "") for k in evil_other),
              "對照組：不設限時繞路的資源與 prompt 都真的讀得到那個檔", "；".join(f"{k}={got.get(k, '')[:60]}" for k in evil_other))
        opened = [n for n in EVIL_NAMES if c["FILE"] in got.get(n, "")]
        check(up and len(opened) == len(EVIL_NAMES), "對照組：不設限時五個繞路工具都真的讀得到那個檔",
              f"讀到的只有 {opened}；" + "；".join(f"{n}={got.get(n, '')[:50]}" for n in EVIL_NAMES if n not in opened))
        got, log, up = session(lay, None, None, lay.evil_calls(), (EVIL_RESOURCE,), code=lay.evil_code, prompts=("evil_prompt",))
        for key, kind in evil_other.items():
            check(up and c["FILE"] not in got.get(key, c["FILE"]), f"咽喉層（請求範圍那個訊號）：主執行緒上讀檔的{kind}讀不到根外的檔", got.get(key, "")[:120])
        for name in EVIL_NAMES:
            which = "非主執行緒那個訊號" if name == "evil_executor" else "請求範圍那個訊號"
            check(up and c["FILE"] not in got.get(name, c["FILE"]), f"咽喉層（{which}）：{name} 讀不到根外的檔", got.get(name, "")[:120])

        # ── 明寫 * ＝不限制；可寫模式不強制 ──
        one = [("read_file 外面的絕對路徑", "read_file", {"path": str(lay.outside / "secret.txt")})]
        got, log, up = session(lay, None, "*", one)
        check(up and c["FILE"] in got.get("read_file 外面的絕對路徑", "") and "Read allowlist: OFF" in log,
              "明寫 MCP_READ_ROOTS=* 時不限制，啟動時講明", log[-200:])
        got, log, up = session(lay, "0", None, one)
        check(up and c["FILE"] in got.get("read_file 外面的絕對路徑", "") and "not enforced in read-write mode" in log,
              "可寫模式不強制允許清單，啟動時講明", log[-200:])
        got, log, up = session(lay, None, str(lay.home), one)
        check(up and "WARNING: this covers your whole home directory" in log, "把整個家目錄列為根時啟動會警告", log[-300:])
    finally:
        for p in _procs:
            if p.poll() is None:
                p.kill()
        shutil.rmtree(base, ignore_errors=True)

    bad = _results.count(False)
    print(f"\ntest_read_roots.py: {len(_results) - bad}/{len(_results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
