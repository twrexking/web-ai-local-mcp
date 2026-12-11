"""fork_git.py — git_file_history: commit dates and subjects for one file (plan-log 2026-12-11 單檔git歷史工具).

The command line comes from read_guard.git_history_argv(), the shape read_guard checks at the process level; this
module checks the same things first so the caller gets a readable refusal instead of a PermissionError, and so a
mistake in one layer is still caught by the other. fork_layer registers the tool and checks the path against the
allowlist (read_denied) before calling history().

Output is only short hash, date and subject. No diff, no --stat, no file contents: an older version of a file, or
the other files a commit touched, may be things the user did not open. In a repository that is only partly
inside the allowlist (allowed with MCP_GIT_PARTIAL_REPOS=1), the subjects themselves can still mention things
outside it; the reply says so.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable

import read_guard

TIMEOUT_SECONDS = 20
PARTIAL_NOTE = ("注意：這個 repo 只開放了部分檔案，提交標題可能提到沒開放的內容（別的檔名、代碼、單號）；"
                "引用時只當線索，要看內容請使用者開放那個路徑。")


def _env(repo_dir: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in read_guard._GIT_ENV_REDIRECTS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(read_guard.history_env(repo_dir))
    return env


_REPO_WHY = {
    ".git is not a plain directory": "這個 repo 的 .git 不是一般目錄（worktree、submodule 或 symlink），不查。",
    ".git is not a valid repository directory": "這裡的 .git 不是有效的版控庫（git 會跳過它、改用更外層的 repo），不查。",
    "the working directory is inside a bare repository or a .git directory": "這個檔在 bare repo 或 .git 目錄裡面，不查。",
    "not inside a repository": "這個檔不在任何 git repo 裡。",
    "the repository's parent path contains a ':'": "這個 repo 的上層路徑含有冒號，git 的搜尋邊界設不住，不查。",
}


def refusal(path: Path, partial_ok: bool, is_allowed: Callable[[str], bool], search: str = "") -> tuple[str | None, bool, str]:
    """(why not, or None; whether the repository is only partly inside the allowlist; repo_dir)."""
    if path.is_symlink():
        return "這是 symlink，不查它的歷史（請給它指到的那個檔）。", False, ""
    if not path.is_file():
        return "不是一般檔案（目錄或不存在）；這支工具只查單一檔案。", False, ""
    bad = read_guard.name_problem(path.name)
    if bad:
        return f"檔名不能用（{bad}）。", False, ""
    real_dir = os.path.realpath(path.parent)
    repo_dir, why = read_guard.history_repo(real_dir)
    if repo_dir is None:
        return _REPO_WHY.get(why, f"不查（{why}）。"), False, ""
    git_dir = os.path.realpath(os.path.join(repo_dir, ".git"))
    partial = not (is_allowed(repo_dir) and is_allowed(git_dir))
    if partial and not partial_ok:
        return ("這個 repo 只開放了部分檔案。只開放部分檔案的 repo 要使用者在 .env 設 MCP_GIT_PARTIAL_REPOS=1 才查得到"
                "（提交標題會帶出沒開放的內容，所以預設關）；請不要換別的工具重試，直接告訴使用者。"), partial, repo_dir
    if partial and search:
        return ("這個 repo 只開放了部分檔案，不支援 search：逐字追問「字串次數有沒有變」等於讀出沒開放的舊版內容。"
                "不帶 search 可以列這個檔的提交。"), partial, repo_dir
    for rel in read_guard._GIT_ALTERNATES:
        if os.path.lexists(os.path.join(git_dir, rel)):
            return "這個 repo 的物件來自別的版控庫（alternates），不查。", partial, repo_dir
    elsewhere = read_guard._git_reads_elsewhere(git_dir, is_allowed) or read_guard.history_config_problem(git_dir)
    if elsewhere:
        return f"這個 repo 的設定會讓 git 去讀別處或連網（{elsewhere}），不查。", partial, repo_dir
    return None, partial, repo_dir


def history(path: Path, max_count: int, search: str, partial_ok: bool, is_allowed: Callable[[str], bool]) -> str:
    try:
        n = int(max_count)
    except (TypeError, ValueError):
        return f"錯誤：max_count 要是 1–{read_guard.GIT_HISTORY_MAX} 的整數。"
    if not 1 <= n <= read_guard.GIT_HISTORY_MAX:
        return f"錯誤：max_count 要是 1–{read_guard.GIT_HISTORY_MAX} 的整數。"
    search = search or ""
    bad = read_guard.search_problem(search)
    if bad:
        return f"錯誤：search {bad}（最多 {read_guard.GIT_SEARCH_MAX} 字元、單行）。"
    why, partial, repo_dir = refusal(path, partial_ok, is_allowed, search)
    if why:
        return f"沒有查：{path}。{why}"
    argv = read_guard.git_history_argv(n, search, path.name)
    real_dir = os.path.realpath(path.parent)
    rel = os.path.relpath(os.path.join(real_dir, path.name), repo_dir)
    try:
        r = subprocess.run(argv, cwd=real_dir, env=_env(repo_dir), capture_output=True,
                           timeout=TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git 沒跑成：{exc.__class__.__name__}。"
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        return f"git 回報錯誤（結束碼 {r.returncode}）：{err[-1][:200] if err else '沒有訊息'}"
    # --name-only: each commit is "\0hash\tdate\tsubject" followed by the paths it changed under the pathspec. Keep
    # it only when one of them IS this file: the same name may have been a directory earlier, or (log.follow) the
    # file may have had another name; those commits are about things outside the allowlist. Names never returned.
    rows = []
    head: list[str] | None = None
    keep = False

    def flush() -> None:
        if head is not None and keep:
            rows.append(f"| {head[0]} | {head[1]} | {head[2].replace('|', chr(92) + '|')} |")

    for line in r.stdout.decode("utf-8", "replace").split("\n"):
        if line.startswith("\x00"):
            flush()
            parts = line[1:].split("\t", 2)
            head, keep = (parts if len(parts) == 3 else None), False
        elif line and line == rel:
            keep = True
    flush()
    what = f"含「{search}」次數有變的提交" if search else "提交"
    head = f"{path} 的{what}：{len(rows)} 筆（最多 {n} 筆，新的在前；只有日期與標題）"
    out = [head, ""]
    if rows:
        out += ["| 提交 | 日期 | 標題 |", "|---|---|---|", *rows]
    else:
        out.append("沒有符合的提交（檔案可能還沒提交過）。")
    if len(rows) == n:
        out.append(f"（已到上限 {n} 筆，更早的沒有列）")
    out.append("（只列「改到的就是這個檔」的一般提交；這個名字以前是目錄、檔案改名前、以及合併提交（merge）都不列）")
    if partial:
        out += ["", PARTIAL_NOTE]
    return "\n".join(out)
