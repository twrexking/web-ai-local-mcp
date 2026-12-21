"""Everything this fork adds to server.py, kept in one module so that merging upstream stays cheap.

server.py carries exactly two lines of ours (search for `fork_layer`):

  A. right after the imports:      MCPServer = fork_layer.guarded(MCPServer)
  B. right before `def main()`:    fork_layer.install(globals())

Upstream's `mcp = MCPServer(...)`, every `@mcp.tool(...)` and every `@mcp.custom_route(...)` stay exactly as
upstream wrote them. What the two hooks do:

  A. `guarded()` returns a subclass of the SDK server that
       - registers, in read-only mode, only tools that are annotated read-only AND are on the reviewed list
         below (READ_ONLY_TOOLS). A tool upstream adds later is therefore absent until someone has read it
         and added its name here, whatever annotation upstream gave it;
       - replaces the instructions and description in read-only mode with our own text (upstream's text
         tells the model to save memory and start background commands);
       - marks every tool / resource / prompt call as "serving a remote request" for read_guard;
       - adds `mode` and `read_roots` to the /health response (start.sh shows them);
       - in read-only mode adds a status bar to the local /activity page and hides the panels that only make
         sense with write tools; adds the same data to /activity/events (tools/prep_review.py reads it);
       - prints the access mode and allowlist, runs the self-check and installs read_guard before serving.

  B. `install()` wraps the functions that take a path from the model, so a path outside the allowlist is
     refused before upstream's code runs (and recorded as blocked, not ok), and filters rule-file listings
     down to what may be read.

Fail closed: if a function named below is missing from server.py or lost the parameter we check, or if
hook A or hook B was dropped in a merge, read-only mode refuses to start (exit code 3) and names what is
wrong. See docs/FORK-NOTES.md.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import inspect
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from mcp.types import TextContent, ToolAnnotations
from starlette.responses import HTMLResponse, JSONResponse

import fork_draft
import fork_git
import fork_stats
import read_guard
import secrets_guard
from activity_monitor import is_local_only_request, record_activity
from safety import DEFAULT_WORKSPACE, READ_ROOTS, READ_ROOTS_IGNORED, _build_read_roots, is_within_read_roots

BASE_DIR = Path(__file__).resolve().parent


def _resolve_read_only(env: Mapping[str, str] | None = None) -> bool:
    """Read-only is the default access mode.

    Only an explicit off value (0 / false / no / off) enables the tools that write files, run commands or
    save memory. Unset, empty and unrecognised values all resolve to read-only (fail closed), so a typo in
    .env can never widen access. This is the single place that decides the mode: start.sh reads it back
    from /health instead of re-deriving it."""
    raw = (os.environ if env is None else env).get("MCP_READ_ONLY", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


READ_ONLY = _resolve_read_only()
# The read allowlist is a boundary only in read-only mode. With run_command available any list could be
# bypassed, so read-write mode does not pretend to enforce it (the startup banner says so).
READ_GUARD_ACTIVE = READ_ONLY and READ_ROOTS is not None
# git_file_history in a repository only partly inside the allowlist (2026-12-11, user decision "B"): off unless .env
# says MCP_GIT_PARTIAL_REPOS=1 (or true / yes / on). Commit subjects can mention things outside the allowlist.
GIT_PARTIAL_REPOS = os.environ.get("MCP_GIT_PARTIAL_REPOS", "").strip().lower() in {"1", "true", "yes", "on"}


def draft_for(env: Mapping[str, str], read_only: bool, within: Callable[[Path], bool] | None,
              whole_roots: tuple[Path, ...] = ()) -> fork_draft.DraftDir:
    """Where submit_draft may write under these settings, or why it is off. `within(path)` is the read allowlist
    in force (None = unrestricted); `whole_roots` are the workspace and the read roots themselves. One function
    for the running process and for plan_reload()'s preview."""
    found = fork_draft.resolve_dir(env, BASE_DIR)
    if not found.configured or found.path is None:
        return found
    if not read_only:
        return fork_draft.DraftDir(True, None, "只在唯讀模式提供（可寫模式本來就有寫檔工具）")
    if within is not None and not within(found.path):
        # Inside the allowlist: the model can read back what it handed in, and read_guard needs no second
        # notion of "allowed path" for this folder.
        return fork_draft.DraftDir(True, None, "它不在允許讀取的範圍內（要放在工作區或 MCP_READ_ROOTS 的某個根底下）")
    real = Path(os.path.realpath(found.path))
    if any(real == Path(os.path.realpath(r)) for r in whole_roots):
        # A folder for drafts, not the project itself (review 2026-12-21, F5): with the workspace root as the
        # draft folder, new files could appear beside the project's own.
        return fork_draft.DraftDir(True, None, "它就是工作區或某個讀取根本身；請指定底下一個專門收草稿的子目錄")
    return found


# submit_draft (fork_draft.py, 2026-12-21): the one tool in read-only mode that writes, and only one new text file
# at a time into this folder. Off (not registered) unless MCP_DRAFT_DIR names a folder that passes every check.
DRAFT = draft_for(os.environ, READ_ONLY, is_within_read_roots if READ_GUARD_ACTIVE else None,
                  (DEFAULT_WORKSPACE, *(READ_ROOTS or ())))
DRAFT_ANNOTATIONS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                    open_world_hint=False)
DRAFT_DESCRIPTION = "另可交一份文字草稿到使用者指定的目錄（不會自動套用）。"
DRAFT_INSTRUCTIONS = (
    " One exception to read-only: `submit_draft(name, content, based_on)` stores ONE new plain-text draft (a patch, "
    "a proposed file, a review, a list of test cases) in a folder the user chose. It never replaces a file and is "
    "never applied automatically: the user or a local agent decides what to do with it. Use it when the user asks "
    "you to hand something in; pass `based_on` with the sha256 values `read_file` showed for the files the draft "
    "relies on; then tell the user the stored file name. Handing in a draft is not changing the project."
)

# Tools that may exist in read-only mode. Each one was read before it was listed here: it only reads, its
# file work is covered by the entry checks below and by read_guard, and it starts no process other than the
# ones read_guard allows (sips, two fixed git commands).
READ_ONLY_TOOLS = frozenset(
    {
        "list_files",
        # upstream v2.0 (reviewed 2026-12-11) folded get_file_info / get_file_outline / batch_read_files into
        # read_file(mode=, files=): single reads go through _read_file_sync / _get_file_info_sync /
        # _get_file_outline_sync, a batch through _batch_read_files_sync (filtered as a list, see _wrap_batch_read)
        "read_file",
        "read_image",
        # v2.0 folded batch_search_files in (queries=) and added mode='files' / 'symbols': every path is checked,
        # see _wrap_batch_search and ENTRY_POINTS
        "search_files",
        # v2.0: list_skills + read_skill -> skills(name=); same two functions underneath
        "skills",
        # v2.0: list_project_memory folded in (no memory_id); same two functions underneath
        "read_project_memory",
        # v2.0: get_recent_handoff -> read_handoff(action='recent'). 'load' / 'list' read the saved snapshots
        # under ~/.gemini-local-mcp, which read_guard refuses unless that folder is a read root
        "read_handoff",
        # the fork's own (2026-12-11, fork_stats.py; registered in install(), read-only mode only): batch size /
        # character / line counts, and a key x group-of-paths cross table. Every path goes through read_denied()
        # and every file found inside a folder again; they start no process.
        "file_stats",
        "count_keys",
        # fork_git.py (2026-12-11): dates and subjects of the commits that touched one file. Runs git with the one
        # command line read_guard knows (git_history_argv); partly opened repositories only with MCP_GIT_PARTIAL_REPOS=1
        "git_file_history",
    }
)
# Annotated read-only upstream, read here, and left out on purpose. Listing a name here only silences the
# "new tool, not reviewed yet" line at startup; it never registers anything.
READ_ONLY_EXCLUDED = frozenset(
    {
        # nothing can start a background job in read-only mode, so there is never one to wait for
        # (v2.0 renamed get_background_job / list_background_jobs to this)
        "wait_background_job",
        # upstream v1.7.x: annotated read-only, but it creates a directory, deletes old screenshots, runs
        # `xcrun simctl` and writes a PNG (read_guard would refuse the xcrun call anyway)
        "capture_simulator",
        # upstream v2.0: renders a URL in headless Chrome started through node (read_guard refuses the spawn),
        # and fetching URLs on request is not reading local files
        "capture_web_page",
        # upstream v1.12 run_local_subagents, renamed in v1.15: sends prompts and files to another AI account
        # (AI Studio Web / a second Gemini account) and starts node / Chrome
        "ask_local_ai",
        # upstream v1.11: runs git rev-parse / status --short / log -n 3, which read_guard refuses, so its Git
        # section would always be empty; the rest is list_files + rule files + memory titles
        "inspect_project",
        # upstream v2.2 Delegate Mode (only registered with MCP_ENABLE_DELEGATE=1): annotated read-only, but claiming
        # moves the task from pending to running in task_bus, and the tasks come from the delegate control plane,
        # which read-only mode switches off (see _REFUSED_ROUTES). Its partner report_task_done is a write tool.
        "get_pending_task",
    }
)

# Tool descriptions are text for the model too. Upstream's read_image description advertises
# LOCAL_MCP_VISION_CMD, which read-only mode ignores.
READ_ONLY_TOOL_DESCRIPTIONS = {
    "read_image": "Read a local image (PNG/JPG/WebP/GIF) inside the allowed folders and return standard MCP "
    "ImageContent. Note: some web clients strip ImageContent blocks and only deliver the text part to the model.",
}

READ_ONLY_DESCRIPTION = "唯讀：讀取本機允許範圍內的檔案、skill 與專案記憶；不寫檔、不執行命令、不存記憶。"

# read_image hands the picture to LOCAL_MCP_VISION_CMD when it is set (upstream v1.7.0): an arbitrary local
# command, typically another cloud model's CLI. Read-only mode does not run it. Dropped from the environment
# here, before server.py reads it, so the instructions do not advertise it either.
VISION_CMD_DROPPED = False
if READ_ONLY and os.environ.get("LOCAL_MCP_VISION_CMD", "").strip():
    os.environ.pop("LOCAL_MCP_VISION_CMD", None)
    VISION_CMD_DROPPED = True

# /activity/rollback (local /activity page, upstream v1.7.7) writes a file back to an earlier content, or deletes
# it. It sits behind upstream's is_local_only_request(); in read-only mode it is switched off as well, so that
# check is not the only thing between the tunnel and a write. Its snapshots only come from write_file /
# edit_file, which do not exist in read-only mode, so nothing is lost.
#
# Upstream v2.0 routes switched off in read-only mode as well (reviewed 2026-12-11):
#   - /activity/checkpoints/rollback writes files back, like /activity/rollback;
#   - /activity/watcher/* start / log in / trigger a headless Chrome that runs with the user's Google cookies
#     (register / trigger also accept requests whose Origin is https://gemini.google.com);
#   - /m/{token} and /activity/mobile-access(/rotate) open a read-only view of /activity through the tunnel to
#     whoever holds the phone token, without the MCP secret. The activity log carries paths and snippets of what
#     was read, so in read-only mode it stays on this Mac. Without /m/ no viewer cookie is ever issued, which also
#     keeps /activity/artifact-preview and /activity/events local.
# Upstream v2.1 / v2.2 routes switched off in read-only mode (reviewed 2026-12-11):
#   - /activity/workspace switches the default workspace live: safety.set_default_workspace() rewrites
#     os.environ["LOCAL_MCP_WORKSPACE"], which the hot restart here reads to tell where the workspace came from
#     (_workspace_origin), and the workspace is part of the read allowlist. Change it in .env and hot-restart instead,
#     so the change is previewed and confirmed;
#   - /activity/delegate/tasks(/{task_id}(/cancel)) is the Delegate Mode control plane: creating a task starts the
#     headless worker (node + Chrome with the user's Google cookies), like /activity/watcher/*.
# Left on: /activity/checkpoints/diff, /activity/steering-note, /activity/sandbox/toggle, /activity/artifact-preview,
# /activity/doctor (v2.1: shutil.which, disk usage and file modes only, no process started)
# (local only, nothing written that a remote caller can use).
_ROLLBACK_REFUSAL = "唯讀模式不支援撤銷改動（這個模式本來就沒有寫入工具）。"
_REFUSED_ROUTES: dict[str, str] = {
    "/activity/rollback": _ROLLBACK_REFUSAL,
    "/activity/checkpoints/rollback": _ROLLBACK_REFUSAL,
    "/activity/watcher/toggle": "唯讀模式不啟用背景自動續跑（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
    "/activity/watcher/login": "唯讀模式不啟用背景自動續跑（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
    "/activity/watcher/register": "唯讀模式不啟用背景自動續跑（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
    "/activity/watcher/trigger": "唯讀模式不啟用背景自動續跑（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
    "/m/{token}": "唯讀模式不開放手機遠端檢視（監控頁只在本機看得到）。",
    "/activity/mobile-access": "唯讀模式不開放手機遠端檢視（監控頁只在本機看得到）。",
    "/activity/mobile-access/rotate": "唯讀模式不開放手機遠端檢視（監控頁只在本機看得到）。",
    "/activity/workspace": "唯讀模式不在監控頁切換工作區（工作區是讀取範圍的一部分）；請改 .env 的 LOCAL_MCP_WORKSPACE 再熱重啟。",
    "/activity/delegate/tasks": "唯讀模式不啟用委派模式（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
    "/activity/delegate/tasks/{task_id}": "唯讀模式不啟用委派模式（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
    "/activity/delegate/tasks/{task_id}/cancel": "唯讀模式不啟用委派模式（它會用你的 Chrome 登入狀態起無頭瀏覽器）。",
}


def route_refusal(path: str) -> tuple[int, dict[str, Any]] | None:
    message = _REFUSED_ROUTES.get(path) if READ_ONLY else None
    if message is None:
        return None
    return 403, {"ok": False, "error": "read_only", "message": message}


# ── Hot restart that re-reads .env ──────────────────────────────────────────────────────────────────────────
# Upstream's hot restart (/activity/restart) re-executes the server in place and keeps the tunnel, but .env is
# loaded by start.sh into environment variables and the re-executed process simply inherits the old ones. Here
# the restart applies the current .env: the new environment is worked out, shown for confirmation when it
# changes anything, and swapped in at the last moment before exec (see install(): _perform_hot_restart).
ENV_FILE = BASE_DIR / ".env"
SECRET_FILE = BASE_DIR / ".mcp_secret"
HOT_RESTART_MARK = "WEB_AI_LOCAL_MCP_HOT_RESTARTED"
_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
RESTART_FULL = "請在終端機按 Control + C 後重新執行 start.sh。"


def parse_env_file(path: Path) -> dict[str, str]:
    """Read a .env file the way start.sh's loader does (tests/test_hot_reload.py runs both on the same file):
    one KEY=VALUE per line starting at column one, blank lines and lines starting with # skipped, a trailing CR
    dropped, one pair of matching single or double quotes around the value removed, later lines win."""
    return _parse_env_bytes(_env_bytes(path) or b"")


ENV_FILE_MAX_BYTES = 1024 * 1024


def _env_bytes(path: Path) -> bytes | None:
    """The file's content, read once. b"" when there is no regular file there (start.sh loads .env only
    `if [ -f ... ]`; a FIFO in its place must not be opened, reading it would block the whole server).
    None when it is there but cannot be used: unreadable, or far too big to be a settings file."""
    target = Path(path)
    try:
        if not target.is_file():
            return b""
        if target.stat().st_size > ENV_FILE_MAX_BYTES:
            return None
        with open(target, "rb") as fh:
            raw = fh.read(ENV_FILE_MAX_BYTES + 1)
    except OSError:
        return None
    return None if len(raw) > ENV_FILE_MAX_BYTES else raw


def _parse_env_bytes(raw: bytes) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in raw.decode("utf-8", "replace").split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if not match:
            continue
        key, value = match.group(1), match.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        found[key] = value
    return found


def env_file_problem(path: Path) -> str | None:
    """Why this .env cannot be applied by a hot restart, or None. bash (start.sh's loader) and Python do not
    agree on a NUL byte (bash cuts the value there) or on bytes that are not UTF-8, and a NUL cannot be put in
    an environment variable at all, so such a file is not interpreted here: the answer is a full restart."""
    return _env_bytes_problem(_env_bytes(path))


def _env_bytes_problem(raw: bytes | None) -> str | None:
    if raw is None:
        return ".env 讀不到，或大得不像設定檔（超過 1 MiB）。"
    if b"\0" in raw:
        return ".env 裡有 NUL 位元組（請先修掉）。"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return ".env 不是 UTF-8 編碼（請先改存成 UTF-8）。"
    return None


def _file_fingerprint(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _workspace_of(env: Mapping[str, str]) -> Path:
    """Where the workspace would be with this environment. Mirrors safety._resolve_default_workspace (upstream);
    tests compare the preview against what the restarted server reports."""
    raw = env.get("LOCAL_MCP_WORKSPACE", "").strip() or env.get("GEMINI_MCP_WORKSPACE", "").strip()
    return Path(os.path.expanduser(raw)).resolve() if raw else Path.cwd().resolve()


# Keys the running process got from .env. A key that was there and is no longer in the file has to be removed
# from the environment on restart, otherwise deleting a line (say MCP_READ_ROOTS) would leave the old, wider
# value in force.
_env_at_start: dict[str, str] = parse_env_file(ENV_FILE)
_env_keys_loaded: set[str] = set(_env_at_start)
_secret_at_start: str | None = None
_pending_env: dict[str, str] | None = None
_reload_ready = False
_restart_argv: tuple[str, ...] | None = None

_WS, _WS_OLD = "LOCAL_MCP_WORKSPACE", "GEMINI_MCP_WORKSPACE"


def _workspace_origin() -> str:
    """Where this process's LOCAL_MCP_WORKSPACE came from. start.sh always passes one, worked out as
    `${LOCAL_MCP_WORKSPACE:-${GEMINI_MCP_WORKSPACE:-$HOME}}` after loading .env, so the variable alone does
    not say whether .env set it. Told apart by value; needed to redo that line for a changed .env."""
    now = os.environ.get(_WS, "")
    if not now:
        return "unset"  # not started by start.sh
    if _env_at_start.get(_WS, "") == now:
        return "env_file"
    if now == os.environ.get(_WS_OLD, ""):
        return "fallback"
    if now == os.environ.get("HOME", ""):
        return "fallback"
    return "shell"  # exported in the shell that ran start.sh; .env did not set it


_workspace_origin_at_start = _workspace_origin()

# Settings start.sh turns into command-line flags. A hot restart re-executes with the same command line and
# server.py looks at the flag first, so a flag that is there cannot be switched off this way.
_FLAG_SETTINGS = (("MCP_REQUIRE_CHANGE_SUMMARY", "--require-change-summary"), ("MCP_ALLOW_GUI_SUDO", "--allow-gui-sudo"))
_ON_VALUES = {"1", "true", "yes", "on"}  # what server.py accepts from the environment


def _setting_on(env: Mapping[str, str], key: str) -> bool:
    return env.get(key, "0").strip().lower() in _ON_VALUES


# A confirmation is for one plan: the fingerprint of the last plan answered with 409, and when. The page only
# sends back {"force": true}, so which plan was confirmed has to be remembered here.
CONFIRM_TTL_SECONDS = 600
_confirmation: tuple[str, float] | None = None


def _confirm_gate(fingerprint: str, force: bool, now: float) -> bool:
    """True = go ahead. False = answer 409 with this plan (it is now the one waiting for confirmation)."""
    global _confirmation
    seen = _confirmation
    if force and seen is not None and seen[0] == fingerprint and 0 <= now - seen[1] <= CONFIRM_TTL_SECONDS:
        _confirmation = None  # one confirmation, one restart
        return True
    _confirmation = (fingerprint, now)
    return False


# Open only while the hot-restart function is calling upstream's, and only for that thread (see install()).
_exec_window = threading.local()


def _restart_exec_allowed() -> bool:
    return getattr(_exec_window, "open", False) is True


class ReloadPlan(NamedTuple):
    new_env: dict[str, str]
    changed: bool
    blockers: list[str]
    summary: str
    fingerprint: str = ""


def _describe_roots(read_only: bool, roots: tuple[Path, ...] | None) -> str:
    if not read_only:
        return "不限制（可寫模式不套用讀取範圍）"
    if roots is None:
        return "不限制（MCP_READ_ROOTS=*）"
    return f"{len(roots)} 個根"


def plan_reload() -> ReloadPlan:
    """What a hot restart would run with, given .env as it is on disk right now. Reads only; changes nothing."""
    current = dict(os.environ)
    current.pop(HOT_RESTART_MARK, None)
    raw = _env_bytes(ENV_FILE)  # read once: what is checked is what is parsed
    unreadable = _env_bytes_problem(raw)
    if unreadable:
        return ReloadPlan(current, False, [unreadable], "")
    from_file = _parse_env_bytes(raw or b"")
    new_env = dict(current)
    removed = _env_keys_loaded - set(from_file)
    for key in removed:
        new_env.pop(key, None)
    new_env.update(from_file)
    # The workspace start.sh would pass for this .env (its WORKSPACE_DIR line; an empty value counts as unset).
    # tests/test_hot_reload.py runs that line of start.sh on the same files and compares.
    if from_file.get(_WS, ""):
        pass
    elif _workspace_origin_at_start == "shell":
        new_env[_WS] = current.get(_WS, "")
    elif _workspace_origin_at_start != "unset":
        new_env[_WS] = new_env.get(_WS_OLD, "") or new_env.get("HOME", "") or str(Path.home())
    new_read_only = _resolve_read_only(new_env)
    if new_read_only:
        new_env.pop("LOCAL_MCP_VISION_CMD", None)  # the restarted process would drop it anyway
    changed_keys = sorted(k for k in set(current) | set(new_env) if current.get(k) != new_env.get(k))

    blockers: list[str] = []
    if current.get("HOME", "") != new_env.get("HOME", ""):
        # `~` in the settings and "does this cover the home directory" would be worked out with the old HOME
        # here and the new one after the restart.
        blockers.append("HOME 被 .env 改了：路徑裡的 ~ 會指到別的地方，這裡預覽不準。")
    for key, flag in _FLAG_SETTINGS:
        if flag in sys.argv[1:] and _setting_on(current, key) and not _setting_on(new_env, key):
            blockers.append(f"{key} 關掉了，但服務啟動時的命令列帶著 {flag}，熱重啟會沿用它、關不掉。")
    if current.get("MCP_PORT", "") != new_env.get("MCP_PORT", ""):
        blockers.append("MCP_PORT 改了：隧道還接在原本的埠上。")
    if current.get("MCP_SECRET", "") != new_env.get("MCP_SECRET", "") or _file_fingerprint(SECRET_FILE) != _secret_at_start:
        blockers.append("密鑰換了（MCP_SECRET 或 .mcp_secret）：終端機上那個網址會失效。")
    workspace = _workspace_of(new_env)
    if not workspace.is_dir():
        blockers.append(f"新的工作區不是存在的目錄：{workspace}")

    roots, _ignored = _build_read_roots(new_env, workspace)
    old_roots = READ_ROOTS if READ_ONLY else None
    wider: list[str] = []
    if READ_ONLY and not new_read_only:
        wider.append("存取模式從唯讀變成可寫：會多出寫檔、執行命令、存記憶的工具，讀取範圍也不再限制")
    elif new_read_only:
        if roots is None and old_roots is not None:
            wider.append("讀取範圍從有限制變成不限制（MCP_READ_ROOTS=*）")
        elif roots is not None and old_roots is not None:
            added = [r for r in roots if not any(r == o or o in r.parents for o in old_roots)]
            if added:
                shown = "、".join(str(r) for r in added[:5]) + (f" 等 {len(added)} 個" if len(added) > 5 else "")
                wider.append(f"讀得到的範圍多了：{shown}")
        home = Path(os.path.realpath(Path.home()))
        if roots is not None and any(r == home or r in home.parents for r in roots):
            wider.append("範圍涵蓋整個家目錄或更大")

    def _within_new(path: Path) -> bool:
        return roots is None or any(path == r or r in path.parents for r in roots)

    new_draft = draft_for(new_env, new_read_only, None if (roots is None or not new_read_only) else _within_new,
                          (workspace, *(roots or ())))
    if new_draft.path is not None and new_draft.path != DRAFT.path:
        wider.append(f"會多出一支能寫檔的工具 submit_draft：只在 {new_draft.path} 新增文字檔，不覆蓋、不套用"
                     + (f"（原本的收件目錄是 {DRAFT.path}）" if DRAFT.path else ""))
    kept_secret = current.get("LOCAL_MCP_SECRETS_FILE", "").strip()
    if kept_secret and new_env.get("LOCAL_MCP_SECRETS_FILE", "").strip() != kept_secret:
        wider.append("LOCAL_MCP_SECRETS_FILE 拿掉或換了：原本那個密鑰檔不再擋讀取，裡面的值出現在回覆時也不再遮罩")
    if not new_read_only and not READ_ONLY:
        summary_flag = "--require-change-summary" in sys.argv[1:]
        if _setting_on(current, "MCP_REQUIRE_CHANGE_SUMMARY") and not summary_flag and not _setting_on(new_env, "MCP_REQUIRE_CHANGE_SUMMARY"):
            wider.append("寫檔不再要求附變更摘要（MCP_REQUIRE_CHANGE_SUMMARY 關掉了）")
    if not new_read_only:
        sudo_now = not READ_ONLY and ("--allow-gui-sudo" in sys.argv[1:] or _setting_on(current, "MCP_ALLOW_GUI_SUDO"))
        if not sudo_now and ("--allow-gui-sudo" in sys.argv[1:] or _setting_on(new_env, "MCP_ALLOW_GUI_SUDO")):
            wider.append("會多出以管理員權限執行命令的工具（MCP_ALLOW_GUI_SUDO）")
        vision = new_env.get("LOCAL_MCP_VISION_CMD", "").strip()
        if vision and vision != current.get("LOCAL_MCP_VISION_CMD", "").strip():
            wider.append("read_image 會把圖片交給一個外部命令（LOCAL_MCP_VISION_CMD）")

    # What is in force, not only what .env says: a symlink in the read roots or the workspace may point
    # somewhere else now, with .env untouched.
    in_force_now = (READ_ONLY, DEFAULT_WORKSPACE, READ_ROOTS if READ_ONLY else ())
    in_force_new = (new_read_only, workspace, roots if new_read_only else ())
    moved = in_force_now != in_force_new

    lines = [
        "重新讀取 .env 之後會變成：",
        f"・存取模式：{'唯讀' if new_read_only else '可寫'}" + ("" if new_read_only == READ_ONLY else f"（原本是{'唯讀' if READ_ONLY else '可寫'}）"),
        f"・工作區：{workspace}" + ("" if workspace == DEFAULT_WORKSPACE else f"（原本是 {DEFAULT_WORKSPACE}）"),
        f"・可讀範圍：{_describe_roots(new_read_only, roots)}"
        + ("" if _describe_roots(new_read_only, roots) == _describe_roots(READ_ONLY, old_roots) else f"（原本是 {_describe_roots(READ_ONLY, old_roots)}）"),
    ]
    if new_draft.path is not None or new_draft.configured or DRAFT.configured:
        lines.append("・草稿收件：" + (f"開，目錄 {new_draft.path}" if new_draft.path is not None else
                                    (f"沒開（{new_draft.problem}）" if new_draft.configured else "關")))
    others = [k for k in changed_keys if k not in ("MCP_READ_ONLY", "MCP_READ_ROOTS", "LOCAL_MCP_WORKSPACE", fork_draft.ENV_KEY)]
    if others:
        lines.append("・其他有變的設定：" + "、".join(others))
    if moved and not changed_keys:
        lines.append("・.env 的內容沒變，但裡面的路徑現在指到別的位置（符號連結換了目標，或目錄搬了）")
    for item in wider:
        lines.append(f"⚠ 變寬了：{item}")
    if not READ_ONLY or not new_read_only:
        lines.append("（正在執行的背景工作會被終止。）")
    summary = "\n".join(lines)
    digest = hashlib.sha256(
        json.dumps([sorted(new_env.items()), summary, [str(x) for x in (roots or ())], roots is None], ensure_ascii=False).encode("utf-8", "surrogateescape")
    ).hexdigest()
    return ReloadPlan(new_env, bool(changed_keys) or moved, blockers, summary, digest)


# Upstream's syntax check before a hot restart (server.py, activity_restart_server) lists its own modules. A typo in
# one of ours would pass it, and the re-executed process would die at import with the tunnel still pointing at it.
FORK_MODULES = ("fork_layer.py", "read_guard.py", "fork_stats.py", "fork_git.py", "fork_draft.py")


def fork_syntax_problem() -> str | None:
    """Which of our own modules would not import after a restart, or None. Compiles in memory; writes nothing."""
    for name in FORK_MODULES:
        path = BASE_DIR / name
        try:
            compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", None)
            return name + (f" 第 {line} 行" if line else "") + f"：{getattr(exc, 'msg', None) or exc}"
        except OSError as exc:
            return f"{name} 讀不到（{type(exc).__name__}）"
    return None


def _restart_route(upstream: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap upstream's /activity/restart handler."""

    @functools.wraps(upstream)
    async def restart(request: Any) -> Any:
        global _pending_env
        # This runs before upstream's own check, so do the same check first: a request that is not a direct
        # local one must not learn anything about the settings below.
        if not is_local_only_request(request, require_same_origin_post=True):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not _reload_ready:
            return JSONResponse(
                {"ok": False, "error": "unavailable", "message": "這個版本的熱重啟接不上（server.py 裡找不到重啟函式）。" + RESTART_FULL},
                status_code=400,
            )
        try:
            payload = await request.json()
        except Exception:
            payload = None
        force = isinstance(payload, dict) and payload.get("force") is True
        broken = fork_syntax_problem()
        if broken:
            return JSONResponse(
                {"ok": False, "error": "syntax_error", "message": f"重啟前語法檢查沒過，目前的服務照常運作：{broken}"},
                status_code=400,
            )
        plan = plan_reload()
        if plan.blockers:
            return JSONResponse(
                {"ok": False, "error": "needs_full_restart", "message": "這次的變更不能用熱重啟套用：" + " ".join(plan.blockers) + RESTART_FULL},
                status_code=400,
            )
        if plan.changed and not _confirm_gate(plan.fingerprint, force, time.monotonic()):
            # Same shape upstream uses for "background jobs are still running": the page shows `message` in a
            # confirm box and repeats the request with force=true when the user accepts. force=true only
            # counts for the plan shown last: if .env changed again meanwhile, or nothing was shown at all,
            # this is answered again (the page then shows the new text).
            return JSONResponse(
                {"ok": False, "has_running_jobs": True, "running_count": 0, "settings_changed": True, "message": plan.summary},
                status_code=409,
            )
        _pending_env = dict(plan.new_env)
        _pending_env[HOT_RESTART_MARK] = "1"
        # Not cleared when upstream declines (running jobs, syntax error): nothing uses it until a later
        # request, which sets its own; and clearing here could drop the environment of a restart that an
        # earlier request already confirmed and whose timer has not fired yet.
        return await upstream(request)

    return restart


SKIPPED_TOOLS: list[tuple[str, str]] = []
INSTALL_PROBLEMS: list[str] = []
_installed = False
_guarded_classes: list[type] = []


def read_only_instructions() -> str:
    return (
        "You are connected to the user's local Mac through a READ-ONLY MCP bridge. It can read files, skills "
        "and project memory inside the folders the user has allowed; it has no tools to write files, run "
        "commands or save memory. "
        f"The default workspace is {DEFAULT_WORKSPACE}. "
        "Before starting a task, check project guides (AGENTS.md / CLAUDE.md / GEMINI.md), call "
        "`skills(query=\"<keyword>\")` on demand for relevant skills, and call "
        "`read_project_memory(project_path=..., query=\"<keyword>\")` on demand to check accumulated "
        "cross-session/cross-agent pitfalls and decisions—never dump all skills or memories into context. "
        "To read several files you already know, use `read_file(files=[...])` (up to 6 files or line ranges in "
        "one call) instead of one `read_file` per turn; for a large code file, call `read_file(path, "
        "mode=\"outline\")` first and read only the line ranges you need. For several searches use "
        "`search_files(queries=[...])`. "
        "To measure files (bytes, characters, lines, optionally without front matter; many files or whole "
        "folders, with a total) use `file_stats`; to count which keys (ids, terms) occur in which group of "
        "paths, as one cross table, use `count_keys` instead of tallying search results yourself. "
        "To see when and why one file changed, use `git_file_history(path)` (commit dates and subjects only; "
        "`search=` lists the commits that changed how often a string occurs). "
        "Never state that you changed anything on the user's machine. Deliver plans, reviews and proposed "
        "edits as text, written so the user can hand them to a local agent to carry out. "
        "If a path is refused as outside the allowed range, do not retry with another path or another tool: "
        "tell the user which path you need and why."
    )


_DENIED_WHY = "允許的範圍由使用者在本機設定（LOCAL_MCP_WORKSPACE 與 MCP_READ_ROOTS）。"
# The usual reason a whole first batch is refused: .env was edited and the running service was not restarted yet.
_DENIED_RELOAD = "（使用者若剛改過這份設定，要在本機監控頁按「重启服务」才會生效。）"


def read_visible(target: object) -> bool:
    """Whether a path may even be mentioned to the caller (rule-file indexes and reminders list paths)."""
    return not READ_GUARD_ACTIVE or is_within_read_roots(target)


def read_denied(target: object, action: str = "read") -> str | None:
    """Entry-point check for a path the model supplies. Returns a refusal message, or None when allowed.

    A refusal is written to the activity log as "blocked", so the local /activity page does not show a refused
    read as a successful one (seen on 2026-12-07: an outside read_file was listed as ok, "全文"). "blocked" is
    the status upstream's page draws in red and counts in its live summary; any other non-ok value gets a plain
    warning sign (2026-12-09)."""
    if not READ_GUARD_ACTIVE or is_within_read_roots(target):
        return None
    try:
        record_activity(action, str(target), "已拒絕：不在允許讀取的範圍內", category="read", status="blocked",
                        print_to_terminal=False)
    except Exception:
        pass
    return (
        f"安全攔截：這個路徑不在允許讀取的範圍內：{target}。"
        + _DENIED_WHY
        + "請不要換別的路徑或別的工具重試，直接告訴使用者你需要讀哪個路徑、為什麼。"
        + _DENIED_RELOAD
    )


# ── The local /activity page in read-only mode ──────────────────────────────────────────────────────────────
# Upstream's page is built for the read-write bridge: a permission switch that says "全权限", panels for file
# changes, artifacts and the swarm board, a queue of commands waiting for approval. None of that exists in
# read-only mode, and the page says nothing about what is in force (mode, workspace, read roots, tools). Both
# are fixed here, on the way out: server.py and activity_monitor.py are not touched. Only a 200 answer is ever
# changed, so a request upstream refused (not a direct local one) learns nothing.
_registered_tools: list[str] = []   # filled in before_serving(): what actually ended up registered

_UI_STYLE = """<style id="fork-ro-style">
    .menu-section-block:has(.perm-group), #btnMutations, #btnStats, #statsPanel, #btnArtifacts, #artifactsPanel,
    #btnSwarm, #swarmPanel, #approvalBar, .rollback-btn,
    #btnCheckpoints, #checkpointsPanel, #btnWorkspaceToggle, #btnSettings { display: none !important; }
    /* two panel buttons are left of upstream's six: share the row instead of leaving a third cell empty */
    .page-shell > header .panel-toggles { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }
    .fork-ro-bar { display: flex; flex-wrap: wrap; gap: 6px 16px; align-items: baseline; margin: 0 0 12px; padding: 10px 14px;
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px; box-shadow: var(--shadow-sm);
      font-size: 13px; color: var(--text-secondary); }
    .fork-ro-line { display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: baseline; flex-basis: 100%; }
    .fork-ro-pill { padding: 2px 9px; border-radius: 999px; background: var(--green-bg); color: var(--green); font-weight: 600; }
    .fork-ro-pill.fork-ro-warn { background: var(--amber-bg); color: var(--amber); }
    .fork-ro-pill.fork-ro-bad { background: var(--red-bg); color: var(--red); }
    .fork-ro-item code, .fork-ro-more li { font-family: ui-monospace, Menlo, monospace; font-size: 12px; word-break: break-all; }
    .fork-ro-item code { color: var(--text); }
    .fork-ro-more summary { cursor: pointer; color: var(--text); }
    .fork-ro-more[open] { flex-basis: 100%; }
    .fork-ro-more ul { margin: 6px 0 2px; padding-left: 18px; }
    .fork-ro-more li.fork-ro-wide { color: var(--red); }
  </style>"""

_UI_SCRIPT = """<script id="fork-ro-script">
    (function () {
      var holder = document.getElementById('fork-meta');
      var main = document.querySelector('main');
      if (!holder || !main) return;
      var meta;
      try { meta = JSON.parse(holder.textContent); } catch (e) { return; }
      var perm = document.querySelector('.perm-group');
      var block = perm && perm.closest('.menu-section-block');
      if (block) block.style.display = 'none';
      function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
      }
      function more(title, items, marked) {
        var box = el('details', 'fork-ro-more');
        box.appendChild(el('summary', null, title));
        var ul = el('ul');
        items.forEach(function (item) {
          ul.appendChild(el('li', marked && marked.indexOf(item) >= 0 ? 'fork-ro-wide' : null, item));
        });
        box.appendChild(ul);
        return box;
      }
      var roots = meta.read_roots || [], wide = meta.wide_roots || [], tools = meta.tools || [];
      var unreviewed = meta.unreviewed_tools || [], ignored = meta.ignored_roots || [];
      var bar = el('section', 'fork-ro-bar');
      bar.id = 'forkReadonlyBar';
      var line = el('div', 'fork-ro-line');
      line.appendChild(el('span', 'fork-ro-pill', '唯讀模式'));
      var where = el('span', 'fork-ro-item', '工作區 ');
      where.appendChild(el('code', null, meta.workspace || ''));
      line.appendChild(where);
      if (meta.read_roots_unrestricted) line.appendChild(el('span', 'fork-ro-pill fork-ro-bad', '讀取範圍不限制（MCP_READ_ROOTS=*）'));
      if (wide.length) line.appendChild(el('span', 'fork-ro-pill fork-ro-bad', '範圍涵蓋家目錄'));
      if (unreviewed.length) line.appendChild(el('span', 'fork-ro-pill fork-ro-warn', unreviewed.length + ' 個上游新工具還沒審過'));
      if (ignored.length) line.appendChild(el('span', 'fork-ro-pill fork-ro-warn', ignored.length + ' 項讀取範圍被忽略'));
      if (meta.draft_dir) line.appendChild(el('span', 'fork-ro-pill fork-ro-warn', '草稿收件：開（可寫入一個目錄）'));
      if (meta.draft_problem) line.appendChild(el('span', 'fork-ro-pill fork-ro-bad', '草稿收件沒開：' + meta.draft_problem));
      bar.appendChild(line);
      if (!meta.read_roots_unrestricted) bar.appendChild(more('可讀範圍 ' + roots.length + ' 個根', roots, wide));
      bar.appendChild(more('開放 ' + tools.length + ' 個工具', tools));
      if (unreviewed.length) bar.appendChild(more('還沒審過的新工具（沒有開放）', unreviewed));
      if (ignored.length) bar.appendChild(more('被忽略的讀取範圍（不是絕對路徑）', ignored));
      if (meta.draft_dir) bar.appendChild(more('草稿收件目錄（submit_draft 只會在這裡新增檔案）', [meta.draft_dir]));
      // Upstream v2.1 lays the page out in two columns from 1180px up, with <main> as `display: contents`: a
      // bar that is a direct child of <main> becomes a grid item with no place and lands under both columns
      // (seen 2026-12-21). Inside the overview column it is at the top of the left column, and at the top of
      // the page when the layout is a single column.
      var host = document.querySelector('.main-overview-col') || main;
      host.insertBefore(bar, host.firstChild);
    })();
  </script>"""


def _fork_ui_meta() -> dict[str, Any]:
    """What is in force in this process. Paths included: only ever sent in answer to a direct local request."""
    home = Path(os.path.realpath(Path.home()))
    roots = list(READ_ROOTS or ()) if READ_GUARD_ACTIVE else []
    return {
        "mode": "read-only" if READ_ONLY else "read-write",
        "workspace": str(DEFAULT_WORKSPACE),
        "read_roots_unrestricted": not READ_GUARD_ACTIVE,
        "read_roots": [str(root) for root in roots],
        "wide_roots": [str(root) for root in roots if root == home or root in home.parents],
        "ignored_roots": list(READ_ROOTS_IGNORED),
        "tools": list(_registered_tools) if READ_ONLY else [],
        "unreviewed_tools": unreviewed_tools() if READ_ONLY else [],
        "draft_dir": str(DRAFT.path) if DRAFT.path else "",
        "draft_problem": DRAFT.problem if DRAFT.configured and DRAFT.path is None else "",
    }


def inject_readonly_ui(html: str, meta: Mapping[str, Any]) -> str | None:
    """Upstream's page with our style, data and script added, or None when the page no longer has the three
    places we rely on (then the caller sends upstream's page as it is). Every `<` in the data is written as a
    JSON escape, so a path containing `</script>` cannot end the data block."""
    if html.count("</head>") != 1 or html.count("</body>") != 1 or "<main>" not in html:
        return None
    data = json.dumps(dict(meta), ensure_ascii=False).replace("<", "\\" + "u003c")
    tail = f'<script id="fork-meta" type="application/json">{data}</script>\n  {_UI_SCRIPT}\n'
    return html.replace("</head>", f"  {_UI_STYLE}\n</head>").replace("</body>", f"  {tail}</body>")


def _json_body(response: Any) -> dict[str, Any] | None:
    try:
        body = json.loads(bytes(response.body).decode("utf-8"))
    except Exception:
        return None
    return body if isinstance(body, dict) else None


# ── Hook A ──────────────────────────────────────────────────────────────────────────────────────────────────
def _tool_refusal(name: str, annotations: object) -> str | None:
    """Why a tool must not exist in read-only mode, or None when it may."""
    if name == fork_draft.TOOL_NAME:
        # The only tool here that is not read-only. Two conditions, both checked at registration, in the start-up
        # self-check and again on every call: the draft folder passed its checks, and the tool is declared
        # honestly as one that writes.
        if DRAFT.path is None:
            return "draft intake is off (MCP_DRAFT_DIR is not set, or the folder did not pass the checks)"
        if getattr(annotations, "read_only_hint", None) is not False:
            return "must be annotated as a writing tool (read_only_hint=False)"
        return None
    if getattr(annotations, "read_only_hint", None) is not True:
        return "not annotated read-only"
    if name not in READ_ONLY_TOOLS:
        return "not on the reviewed read-only list (fork_layer.READ_ONLY_TOOLS)"
    return None


def guarded(base: type) -> type:
    """Return the server class server.py should instantiate instead of the SDK's MCPServer."""
    add_tool_sig = inspect.signature(base.add_tool)

    class GuardedServer(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if READ_ONLY:
                kwargs["instructions"] = read_only_instructions() + (DRAFT_INSTRUCTIONS if DRAFT.path else "")
                kwargs["description"] = READ_ONLY_DESCRIPTION + (DRAFT_DESCRIPTION if DRAFT.path else "")
            super().__init__(*args, **kwargs)

        # `tool()` calls add_tool, and so does anything that registers a function directly: one choke point.
        def add_tool(self, *args: Any, **kwargs: Any) -> None:
            if READ_ONLY:
                bound = add_tool_sig.bind(self, *args, **kwargs)
                fn = bound.arguments.get("fn")
                name = bound.arguments.get("name") or getattr(fn, "__name__", "?")
                reason = _tool_refusal(str(name), bound.arguments.get("annotations"))
                if reason:
                    SKIPPED_TOOLS.append((str(name), reason))
                    return None
                if str(name) in READ_ONLY_TOOL_DESCRIPTIONS:
                    bound.arguments["description"] = READ_ONLY_TOOL_DESCRIPTIONS[str(name)]
                    return super().add_tool(*bound.args[1:], **bound.kwargs)
            return super().add_tool(*args, **kwargs)

        # Every tool, resource and prompt call passes through these three methods (the SDK's request handlers
        # call them by name), so this is the one place that marks "serving a remote request" for read_guard.
        # It covers file work a tool does on the main thread as well as on worker threads.
        async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
            _refuse_if_not_checked()
            if READ_ONLY:
                # The list is checked again at call time: the startup self-check runs once, and a tool put
                # into the tool manager after that would otherwise be callable (2026-12-08 review).
                name = args[0] if args else kwargs.get("name")
                if name not in READ_ONLY_TOOLS and not (name == fork_draft.TOOL_NAME and DRAFT.path is not None):
                    raise ValueError(f"Unknown tool: {name}")
            with read_guard.request_scope():
                return await super().call_tool(*args, **kwargs)

        async def read_resource(self, *args: Any, **kwargs: Any) -> Any:
            _refuse_if_not_checked()
            with read_guard.request_scope():
                return await super().read_resource(*args, **kwargs)

        async def get_prompt(self, *args: Any, **kwargs: Any) -> Any:
            _refuse_if_not_checked()
            with read_guard.request_scope():
                return await super().get_prompt(*args, **kwargs)

        def custom_route(self, path: str, *args: Any, **kwargs: Any) -> Callable[[Any], Any]:
            register = super().custom_route(path, *args, **kwargs)
            refusal = route_refusal(path)
            if refusal is not None:
                status_code, body = refusal

                def refuse(func: Callable[..., Any]) -> Callable[..., Any]:
                    @functools.wraps(func)
                    async def refused(_request: Any) -> Any:
                        return JSONResponse(body, status_code=status_code)

                    register(refused)
                    return func

                return refuse
            if path == "/activity/restart":
                def wrap_restart(func: Callable[..., Any]) -> Callable[..., Any]:
                    register(_restart_route(func))
                    return func

                return wrap_restart
            if path == "/activity":
                def wrap_page(func: Callable[..., Any]) -> Callable[..., Any]:
                    @functools.wraps(func)
                    async def page(request: Any) -> Any:
                        response = await func(request)
                        if not READ_ONLY or getattr(response, "status_code", 200) != 200:
                            return response
                        try:
                            html = bytes(response.body).decode("utf-8")
                        except Exception:
                            return response
                        injected = inject_readonly_ui(html, _fork_ui_meta())
                        return response if injected is None else HTMLResponse(injected)

                    register(page)
                    return func

                return wrap_page
            if path == "/activity/events":
                def wrap_events(func: Callable[..., Any]) -> Callable[..., Any]:
                    @functools.wraps(func)
                    async def events(request: Any) -> Any:
                        response = await func(request)
                        if getattr(response, "status_code", 200) != 200:
                            return response
                        body = _json_body(response)
                        if body is None:
                            return response
                        body["fork"] = _fork_ui_meta()
                        return JSONResponse(body)

                    register(events)
                    return func

                return wrap_events
            if path != "/health":
                return register

            def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
                @functools.wraps(func)
                async def health(request: Any) -> Any:
                    response = await func(request)
                    try:
                        body = json.loads(bytes(response.body).decode("utf-8"))
                    except Exception:
                        body = {}
                    if not isinstance(body, dict):
                        body = {}
                    body["mode"] = "read-only" if READ_ONLY else "read-write"
                    # Count only: /health is reachable through the tunnel without the secret, so no paths here.
                    body["read_roots"] = (
                        len(READ_ROOTS) if READ_GUARD_ACTIVE and READ_ROOTS is not None else "unrestricted"
                    )
                    # Two more counts for start.sh's banner: both are only printed to mcp-server.log otherwise.
                    body["unreviewed_tools"] = len(unreviewed_tools()) if READ_ONLY else 0
                    body["ignored_roots"] = len(READ_ROOTS_IGNORED)
                    # Yes / no only (no path): is submit_draft on, and was MCP_DRAFT_DIR set but refused.
                    body["draft_intake"] = DRAFT.path is not None
                    body["draft_refused"] = DRAFT.configured and DRAFT.path is None
                    return JSONResponse(body, status_code=getattr(response, "status_code", 200))

                register(health)
                return func

            return decorator

        # before_serving() must run before anything is served, whichever way server.py starts. Upstream up to
        # v1.17 called mcp.run(); v2.0 builds mcp.streamable_http_app() and hands it to uvicorn itself, and the
        # merge kept serving with no throat guard and no self-check until this was hooked here too (2026-12-11).
        # run() reaches streamable_http_app()/sse_app() as well; _ensure_before_serving() runs it once.
        def run(self, *args: Any, **kwargs: Any) -> Any:
            _ensure_before_serving(self)
            return super().run(*args, **kwargs)

        def streamable_http_app(self, *args: Any, **kwargs: Any) -> Any:
            _ensure_before_serving(self)
            return super().streamable_http_app(*args, **kwargs)

        def sse_app(self, *args: Any, **kwargs: Any) -> Any:
            _ensure_before_serving(self)
            return super().sse_app(*args, **kwargs)

    GuardedServer.__name__ = base.__name__
    GuardedServer.__qualname__ = base.__qualname__
    _guarded_classes.append(GuardedServer)
    return GuardedServer


def startup_problems(server: Any) -> list[str]:
    """What makes it unsafe to serve in read-only mode. Empty when everything is in place.

    Independent of add_tool above: it looks at what actually ended up registered, so a tool put into the
    tool manager by some other route is caught here."""
    problems = list(INSTALL_PROBLEMS)
    if not _installed:
        problems.append("fork_layer.install(globals()) was never called from server.py (hook B is missing)")
    for tool in asyncio.run(server.list_tools()):
        reason = _tool_refusal(tool.name, getattr(tool, "annotations", None))
        if reason:
            problems.append(f"tool {tool.name} is registered but {reason}")
    return problems


def unreviewed_tools() -> list[str]:
    """Tools annotated read-only that nobody has decided about yet (neither listed nor excluded)."""
    return sorted(
        {
            name
            for name, reason in SKIPPED_TOOLS
            if reason.startswith("not on the reviewed") and name not in READ_ONLY_EXCLUDED
        }
    )


def _say(text: str) -> None:
    print(f"[web-ai-local-mcp] {text}", flush=True)


_before_serving_started = False
_before_serving_done = False   # set at the very end of before_serving(): checks passed, read_guard installed


def _ensure_before_serving(server: Any) -> None:
    global _before_serving_started
    if _before_serving_started:
        return
    _before_serving_started = True
    before_serving(server)


def _refuse_if_not_checked() -> None:
    """Second layer for the start-up hook: in read-only mode nothing is served until before_serving() has run to
    the end. If upstream starts the server some new way that none of the hooks above sees, every call is refused
    (and the tests' "read_file works" check goes red) instead of being served without read_guard."""
    if READ_ONLY and not _before_serving_done:
        raise ValueError(
            "Read-only mode: the start-up checks did not run (fork_layer.before_serving), so nothing is served. "
            "server.py starts the server in a way fork_layer.guarded() does not hook; see docs/FORK-NOTES.md."
        )


def _lock_files() -> tuple[str, ...]:
    """Lock files a read-only tool opens read-write (read_guard lets exactly these through for writing)."""
    lock = getattr(sys.modules.get("interactive_handoff"), "HANDOFF_LOCK_FILE", None)
    return (str(lock),) if isinstance(lock, Path) else ()


def _state_dirs() -> tuple[str, ...]:
    """Folders a read-only tool creates and chmods before it reads (upstream's handoff snapshots)."""
    state = getattr(sys.modules.get("interactive_handoff"), "STATE_DIR", None)
    return (str(state),) if isinstance(state, Path) else ()


def before_serving(server: Any) -> None:
    global _secret_at_start, _registered_tools, _before_serving_done
    _secret_at_start = _file_fingerprint(SECRET_FILE)  # main() has created it by now
    try:
        _registered_tools = sorted(tool.name for tool in asyncio.run(server.list_tools()))
    except Exception:
        _registered_tools = []
    if READ_ONLY:
        problems = startup_problems(server)
        if problems:
            print(
                "[web-ai-local-mcp] Refusing to start in read-only mode:\n  - " + "\n  - ".join(problems) + "\n"
                "Fix fork_layer.py / the two fork_layer lines in server.py, or set MCP_READ_ONLY=0 to run "
                "read-write on purpose.",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(3)
    else:
        for problem in INSTALL_PROBLEMS:
            _say(f"fork_layer: {problem} (not enforced in read-write mode)")

    _say(f"Access mode: {'read-only' if READ_ONLY else 'read-write'} (MCP_READ_ONLY; unset or unrecognised = read-only)")
    if READ_ONLY:
        skipped = ", ".join(sorted({name for name, _reason in SKIPPED_TOOLS})) or "none"
        _say(f"Read-only mode: tools not registered: {skipped}")
        unreviewed = unreviewed_tools()
        if unreviewed:
            _say(
                "Read-only mode: NEW tool(s) annotated read-only but not reviewed yet, left out: "
                + ", ".join(unreviewed)
                + "  (read the tool, then add its name to READ_ONLY_TOOLS or READ_ONLY_EXCLUDED in fork_layer.py)"
            )
    if DRAFT.path is not None:
        _say(f"Draft intake: ON. submit_draft may add new text files to {DRAFT.path} (nowhere else; nothing is "
             "replaced or applied)")
    elif DRAFT.configured:
        _say(f"Draft intake: OFF. MCP_DRAFT_DIR is set but not used: {DRAFT.problem}")
    elif READ_ONLY:
        _say("Draft intake: off (MCP_DRAFT_DIR is not set)")
    if VISION_CMD_DROPPED:
        _say("LOCAL_MCP_VISION_CMD is set but ignored in read-only mode (read_image will not run it)")
    for bad in READ_ROOTS_IGNORED:
        _say(f"MCP_READ_ROOTS entry ignored (not an absolute path): {bad}")
    if READ_GUARD_ACTIVE and READ_ROOTS is not None:
        _say(f"Read allowlist ({len(READ_ROOTS)} roots):")
        home = Path(os.path.realpath(Path.home()))
        for root in READ_ROOTS:
            wide = root == home or root in home.parents
            _say(f"  {root}" + ("   <-- WARNING: this covers your whole home directory or more" if wide else ""))
        _say("Git file history: " + ("whole repositories, and partly opened ones (MCP_GIT_PARTIAL_REPOS=1; commit "
                                     "subjects may mention unopened content)" if GIT_PARTIAL_REPOS else
                                     "repositories wholly inside the allowlist only (MCP_GIT_PARTIAL_REPOS is off)"))
        read_guard.install(is_within_read_roots, BASE_DIR, restart_argv=_restart_argv if _reload_ready else None,
                           restart_allowed=_restart_exec_allowed, git_partial=GIT_PARTIAL_REPOS,
                           draft_dir=DRAFT.path, write_exact=_lock_files(),
                           draft_tmp=(fork_draft._TMP_PREFIX, fork_draft._TMP_SUFFIX), state_dirs=_state_dirs())
    elif READ_ROOTS is None:
        _say("Read allowlist: OFF (MCP_READ_ROOTS=*), any readable path is served")
    else:
        _say("Read allowlist: not enforced in read-write mode (run_command could bypass it)")
    if os.environ.pop(HOT_RESTART_MARK, None):
        # Shown in the terminal (start.sh tails the activity log): its own banner is from the first start.
        try:
            record_activity(
                "hot_restart",
                "server.py",
                f"已重新讀取 .env：存取模式 {'唯讀' if READ_ONLY else '可寫'}、工作區 {DEFAULT_WORKSPACE}、"
                f"可讀範圍 {_describe_roots(READ_ONLY, READ_ROOTS if READ_ONLY else None)}",
                category="mutation",
            )
        except Exception:
            pass
    _before_serving_done = True


# ── Hook B ──────────────────────────────────────────────────────────────────────────────────────────────────
# (function in server.py, activity name, parameter holding a path the model supplies, refusal is image content)
ENTRY_POINTS: tuple[tuple[str, str, str, bool], ...] = (
    ("_list_files_sync", "list_files", "path", False),
    ("_read_file_sync", "read_file", "path", False),
    ("_read_image_sync", "read_image", "path", True),
    ("_search_files_sync", "search_files", "path", False),
    # the activity name is the tool the model called (upstream v2.0 merged several tools into one)
    ("_list_skills_sync", "skills", "project_path", False),
    ("_read_skill_sync", "skills", "project_path", False),
    ("_get_recent_handoff_sync", "read_handoff", "project_path", False),
    ("_list_project_memory_sync", "read_project_memory", "project_path", False),
    ("_read_project_memory_sync", "read_project_memory", "project_path", False),
    ("_get_file_info_sync", "read_file", "path", False),        # read_file(mode='info')
    ("_get_file_outline_sync", "read_file", "path", False),     # read_file(mode='outline')
    # A batch (read_file(files=)) reads each 'content' entry through _read_file_body; checking there gives every
    # refused file its own refusal inside the batch. 'info' / 'outline' entries go through *_body functions that
    # take an already resolved path; those are covered by the list filter in _wrap_batch_read. read_file also
    # passes through here, after its own check (a no-op second check).
    ("_read_file_body", "read_file", "target", False),
    # search_files(mode='symbols'); also called per query from a batch
    ("_search_and_read_sync", "search_files", "path", False),
    # search_files(mode='files'): the tool calls this from a closure defined inside it, which cannot be replaced.
    # A refusal here also drops the "ok" row that closure records right after (_SKIP_NEXT_ACTIVITY).
    ("_search_files_only_body", "search_files", "target", False),
)
# Entry points whose caller records its own activity row right after them: on a refusal that row is skipped, the
# refusal already left a "blocked" one.
_SKIP_NEXT_ACTIVITY = {"_search_files_only_body"}
_skip_next_activity: contextvars.ContextVar[bool] = contextvars.ContextVar("fork_skip_next_activity", default=False)
# read_skill also accepts a path in place of a skill name.
_SKILL_KEY_PARAM = "skill_name_or_path"
# While a rule reminder is being built: real paths already listed. None = not building one (no filtering).
_reminder_seen: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar("fork_reminder_seen", default=None)


def _skill_key_as_path(key: str) -> Path | None:
    """The path upstream's _read_skill_sync would open when the skill key looks like a path, else None."""
    key = key.strip()
    if not ("/" in key or "\\" in key or key.startswith("~")):
        return None
    candidate = Path(os.path.expanduser(key))
    return candidate if candidate.is_absolute() else DEFAULT_WORKSPACE / candidate


def _without_save_hint(result: Any) -> Any:
    """When a project has no memory at all, upstream's three-line reply ends with "use save_project_memory to
    record the first one". That tool does not exist in read-only mode. Only that short reply is touched, so a
    memory entry that happens to mention the tool name is never hidden."""
    if not isinstance(result, str) or "save_project_memory" not in result:
        return result
    lines = result.splitlines()
    if len(lines) > 3:
        return result
    return "\n".join(line for line in lines if "save_project_memory" not in line)


def _wrap_entry(ns: dict[str, Any], name: str, action: str, param: str, as_image: bool) -> None:
    original = ns.get(name)
    if not callable(original):
        INSTALL_PROBLEMS.append(f"server.py no longer defines {name}() (entry check for {action})")
        return
    signature = inspect.signature(original)
    needed = [param] + ([_SKILL_KEY_PARAM] if name == "_read_skill_sync" else [])
    missing = [p for p in needed if p not in signature.parameters]
    if missing:
        INSTALL_PROBLEMS.append(f"{name}() has no parameter {', '.join(missing)} (entry check for {action})")
        return

    @functools.wraps(original)
    def checked(*args: Any, **kwargs: Any) -> Any:
        if READ_GUARD_ACTIVE:
            try:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                targets: list[object] = []
                if name == "_read_skill_sync":
                    as_path = _skill_key_as_path(str(bound.arguments.get(_SKILL_KEY_PARAM) or ""))
                    if as_path is not None:
                        targets.append(as_path)
                targets.append(ns["_resolve_path"](str(bound.arguments.get(param) or "")))
            except TypeError:
                targets = []  # wrong arguments: let the original raise its own error
            for target in targets:
                denied = read_denied(target, action)
                if denied:
                    if name in _SKIP_NEXT_ACTIVITY:
                        _skip_next_activity.set(True)
                    return [TextContent(type="text", text=denied)] if as_image else denied
        result = original(*args, **kwargs)
        if READ_ONLY and name == "_list_project_memory_sync":
            result = _without_save_hint(result)
        return result

    ns[name] = checked


def _batch_item_path(item: Any) -> str:
    """The path one batch_read_files entry names, the way upstream reads it ("" = upstream skips the entry)."""
    raw = item if isinstance(item, str) else (item.get("path") if isinstance(item, dict) else None)
    return str(raw or "").strip()


_BLOCK_HEAD = re.compile(r"(?m)^=== \[\d+/\d+\] .* ===$")   # upstream's per-file header inside a batch reply
_BUDGET_CUT = "... (单文件预算截断)"                        # upstream's marker after it cuts a block at a byte count
_NUMBERED = re.compile(r"(?m)^ *(\d+) \| ")               # a content line: upstream prefixes the line number


def _with_resume_hints(result: str) -> str:
    """Upstream cuts an over-budget block at a byte count, and that also cuts off the "continue at start_line=N"
    line _read_file_body had put at its end. Put one back, worked out from the last line number still shown. That
    line may itself be cut in half, so the hint names it and not the one after it."""
    heads = list(_BLOCK_HEAD.finditer(result))
    if not heads or _BUDGET_CUT not in result:
        return result
    pieces = [result[: heads[0].start()]]
    for index, head in enumerate(heads):
        end = heads[index + 1].start() if index + 1 < len(heads) else len(result)
        block = result[head.start(): end]
        stripped = block.rstrip("\n")
        if stripped.endswith(_BUDGET_CUT):
            numbers = _NUMBERED.findall(stripped)
            if numbers:
                hint = (f"[這個檔沒讀完：用 read_file 從 start_line={numbers[-1]} 接著讀"
                        f"（第 {numbers[-1]} 行可能只顯示了一半）]")
            else:
                hint = "[這個檔沒讀完，連第一行都沒顯示：用 read_file 單獨讀它]"
            block = f"{stripped}\n{hint}{block[len(stripped):]}"
        pieces.append(block)
    return "".join(pieces)


def _denied_note(paths: list[str]) -> str:
    """One explanation for all the refused entries of a batch (it used to be repeated in full for each)."""
    listed = "\n".join(f"- {path}" for path in paths)
    return (
        f"=== 沒有讀：{len(paths)} 個路徑不在允許讀取的範圍內 ===\n{listed}\n"
        "安全攔截：以上路徑不在允許讀取的範圍內。" + _DENIED_WHY
        + "請不要換別的路徑或別的工具重試，直接告訴使用者你需要讀哪些路徑、為什麼。" + _DENIED_RELOAD
    )


def _wrap_batch_read(ns: dict[str, Any]) -> None:
    """read_file(files=[...]) (batch_read_files before upstream v2.0), before upstream sees the list:
    1. keep the entries upstream would read (the first _MAX_BATCH_READ_FILES with a path) and nothing else, so
       refusing one below never lets a later entry in;
    2. refuse the ones outside the allowlist (read-only mode) and say so in the first line and once at the end
       (_denied_note). Upstream logs one activity row per batch, with the
       first file as its target and always as ok, so a batch whose first file is outside would show on /activity
       as an ok read of an outside path. The per-file check on _read_file_body (ENTRY_POINTS) stays as a second
       layer;
    3. where upstream still cut a block at its byte budget, say which line to continue from (_with_resume_hints).

    Until 2026-12-11 the rest was also sorted smallest first: upstream gave each file "remaining budget / files
    left" in list order, so a big file early was cut. Upstream v1.16 sizes the slots from estimates first
    (water-filling) and no longer cuts that sample (tests/test_batch_read.py keeps it as a check), so the sort was
    dropped and the reply keeps the caller's order.
    """
    name = "_batch_read_files_sync"
    original = ns.get(name)
    if not callable(original):
        INSTALL_PROBLEMS.append(f"server.py no longer defines {name}() (entry check for batch_read_files)")
        return
    signature = inspect.signature(original)
    if "files" not in signature.parameters:
        INSTALL_PROBLEMS.append(f"{name}() has no parameter files (entry check for batch_read_files)")
        return
    if not isinstance(ns.get("_MAX_BATCH_READ_FILES"), int):
        INSTALL_PROBLEMS.append("server.py no longer defines _MAX_BATCH_READ_FILES (batch_read_files limit)")

    @functools.wraps(original)
    def checked(*args: Any, **kwargs: Any) -> Any:
        try:
            bound = signature.bind(*args, **kwargs)
        except TypeError:
            return original(*args, **kwargs)
        files = bound.arguments.get("files")
        if not isinstance(files, list):
            return original(*args, **kwargs)
        limit = ns.get("_MAX_BATCH_READ_FILES")
        limit = limit if isinstance(limit, int) and limit > 0 else 6
        named = [item for item in files if _batch_item_path(item)]
        if not named:
            return original(*args, **kwargs)   # upstream's own "no valid path" reply
        head, skipped = named[:limit], len(named) - limit
        kept: list[Any] = []
        refused: list[str] = []
        for item in head:
            if READ_GUARD_ACTIVE:
                # still one activity row per refused file; only the text sent back is said once
                if read_denied(ns["_resolve_path"](_batch_item_path(item)), "batch_read_files"):
                    refused.append(_batch_item_path(item))
                    continue
            kept.append(item)
        notes: list[str] = [_denied_note(refused)] if refused else []
        if skipped > 0:
            notes.append(f"[提示：一次最多 {limit} 個，只讀了清單上的前 {limit} 個，其餘 {skipped} 個沒讀，請再呼叫一次。]")
        if not kept:
            return "\n\n".join(notes)
        bound.arguments["files"] = kept
        result = _with_resume_hints(original(*bound.args, **bound.kwargs))
        if refused:
            # upstream's first line counts only what it was given ("共 1 个文件"), which reads as "all done"
            result = f"[本批 {len(head)} 個：讀取 {len(kept)} 個、攔截 {len(refused)} 個（清單在最後）]\n{result}"
        return f"{result}\n\n" + "\n\n".join(notes) if notes else result

    ns[name] = checked


def _wrap_batch_search(ns: dict[str, Any]) -> None:
    """search_files(queries=[...]) (upstream v2.0; was batch_search_files, left out of read-only mode until then).

    Each query searches its own `path`, or the call's `path` when it has none, and upstream runs them in threads
    straight into the search bodies, past the entry checks. Before upstream sees the list: keep the entries
    upstream would run (the first _MAX_BATCH_SEARCH_QUERIES with a query) and refuse the ones whose folder is
    outside the allowlist, saying so once at the end (_denied_note), as _wrap_batch_read does. read_guard stays
    the layer underneath: it would only turn an outside folder into "no matches", which reads like an answer."""
    name = "_batch_search_files_sync"
    original = ns.get(name)
    if not callable(original):
        INSTALL_PROBLEMS.append(f"server.py no longer defines {name}() (entry check for search_files queries=)")
        return
    signature = inspect.signature(original)
    missing = [p for p in ("queries", "path") if p not in signature.parameters]
    if missing:
        INSTALL_PROBLEMS.append(f"{name}() has no parameter {', '.join(missing)} (entry check for search_files)")
        return
    if not isinstance(ns.get("_MAX_BATCH_SEARCH_QUERIES"), int):
        INSTALL_PROBLEMS.append("server.py no longer defines _MAX_BATCH_SEARCH_QUERIES (search_files queries= limit)")

    def query_of(item: Any) -> str:
        raw = item if isinstance(item, str) else (item.get("query") if isinstance(item, dict) else None)
        return str(raw or "").strip()

    def folder_of(item: Any, default: str) -> str:
        # the way upstream picks it: the entry's own path when it has one (even ""), else the call's
        if isinstance(item, dict) and item.get("path") is not None:
            return str(item.get("path"))
        return default

    @functools.wraps(original)
    def checked(*args: Any, **kwargs: Any) -> Any:
        if not READ_GUARD_ACTIVE:
            return original(*args, **kwargs)
        try:
            bound = signature.bind(*args, **kwargs)
        except TypeError:
            return original(*args, **kwargs)
        queries = bound.arguments.get("queries")
        if not isinstance(queries, list):
            return original(*args, **kwargs)
        limit = ns.get("_MAX_BATCH_SEARCH_QUERIES")
        limit = limit if isinstance(limit, int) and limit > 0 else 8
        named = [item for item in queries if query_of(item)]
        if not named:
            return original(*args, **kwargs)   # upstream's own "no valid query" reply
        default = str(bound.arguments.get("path") or "")
        kept: list[Any] = []
        refused: list[str] = []
        for item in named[:limit]:
            target = ns["_resolve_path"](folder_of(item, default))
            if read_denied(target, "search_files"):
                refused.append(str(target))
                continue
            kept.append(item)
        if not refused:
            return original(*args, **kwargs)
        note = _denied_note(sorted(set(refused)))
        if not kept:
            return note
        bound.arguments["queries"] = kept
        result = original(*bound.args, **bound.kwargs)
        head = f"[本批 {len(kept) + len(refused)} 組：搜尋 {len(kept)} 組、攔截 {len(refused)} 組（清單在最後）]"
        return f"{head}\n{result}\n\n{note}"

    ns[name] = checked


def _listed_once(items: list[Any], path_of: Callable[[Any], object]) -> list[Any]:
    """Inside a rule reminder: drop files that may not be read, and list a file reachable under two names
    once (AGENTS.md is often a symlink to CLAUDE.md). Anywhere else: unchanged."""
    seen = _reminder_seen.get()
    if seen is None:
        return items
    kept = []
    for item in items:
        path = path_of(item)
        if not read_visible(path):
            continue
        real = os.path.realpath(os.fspath(path))  # type: ignore[arg-type]
        if real in seen:
            continue
        seen.add(real)
        kept.append(item)
    return kept


MAX_STATS_PATHS = 50


def _install_stats_tools(ns: dict[str, Any]) -> None:
    """Register file_stats and count_keys (fork_stats.py) in read-only mode. Read-write mode stays as upstream."""
    if not READ_ONLY:
        return
    server, annotations, resolve = ns.get("mcp"), ns.get("READ_ONLY_ANNOTATIONS"), ns.get("_resolve_path")
    if server is None or annotations is None or not callable(resolve):
        INSTALL_PROBLEMS.append("server.py no longer has mcp / READ_ONLY_ANNOTATIONS / _resolve_path (file_stats, count_keys)")
        return

    def checked_paths(raw: Any, action: str, what: str) -> tuple[list[Path], list[str], list[str]]:
        """(allowed paths, notes, refused paths). Each path the caller gave goes through read_denied()."""
        items = raw if isinstance(raw, list) else [raw]
        ok: list[Path] = []
        notes: list[str] = []
        refused: list[str] = []
        if len(items) > MAX_STATS_PATHS:
            notes.append(f"{what}最多 {MAX_STATS_PATHS} 個路徑，後面的 {len(items) - MAX_STATS_PATHS} 個沒有算")
            items = items[:MAX_STATS_PATHS]
        for item in items:
            try:
                path = resolve(str(item))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"路徑不對：{item}（{exc.__class__.__name__}）")
                continue
            if read_denied(path, action):
                refused.append(str(path))
            else:
                ok.append(path)
        return ok, notes, refused

    def allow(action: str) -> Callable[[Path], bool]:
        return lambda p: read_denied(p, action) is None

    def finish(text: str, refused: list[str]) -> str:
        return text + ("\n\n" + _denied_note(refused) if refused else "")

    def record(tool: str, target: str, summary: str) -> None:
        try:
            ns["record_activity"](tool, target, summary, category="read")
        except Exception:  # noqa: BLE001
            pass

    def file_stats_sync(paths: list[str], strip_front_matter: bool) -> str:
        ok, notes, refused = checked_paths(paths, "file_stats", "")
        found = fork_stats.expand(ok, allow("file_stats"))
        text = fork_stats.file_stats(found.files, strip_front_matter, notes + found.notes)
        record("file_stats", str(ok[0]) if ok else "", f"統計 {len(found.files)} 個檔")
        return finish(text, refused)

    def count_keys_sync(groups: dict[str, Any], keys: list[str] | None, pattern: str, case_sensitive: bool) -> str:
        if not isinstance(groups, dict) or not groups:
            return "錯誤：groups 要是 {組名: [路徑, ...]}，至少一組。"
        if len(groups) > fork_stats.MAX_GROUPS:
            return f"錯誤：groups 最多 {fork_stats.MAX_GROUPS} 組。"
        if bool(keys) == bool(pattern):
            return "錯誤：keys（字面字串清單）與 pattern（從文字抽出鍵的正規式）要給其中一個，而且只給一個。"
        if keys:
            keys = [str(k) for k in keys if str(k)]
            if len(keys) > fork_stats.MAX_KEYS_IN:
                return f"錯誤：keys 最多 {fork_stats.MAX_KEYS_IN} 個。"
        else:
            bad = fork_stats.pattern_problem(pattern)
            if bad:
                return f"錯誤：{bad}。這支工具不跑任意正規式（沒有逾時保護）；改用字面的 keys，或把 pattern 簡化。"
        files: dict[str, list[Path]] = {}
        notes: list[str] = []
        refused: list[str] = []
        total = 0
        for name, raw in groups.items():
            ok, n, r = checked_paths(raw, "count_keys", f"「{name}」")
            found = fork_stats.expand(ok, allow("count_keys"), limit=max(0, fork_stats.MAX_FILES - total))
            total += len(found.files)
            files[str(name)] = found.files
            notes += n + [f"「{name}」{x}" for x in found.notes]
            refused += r
        text = fork_stats.count_keys(files, keys=keys, pattern=pattern, case_sensitive=case_sensitive, notes=notes)
        record("count_keys", ", ".join(files), f"{len(files)} 組、{total} 個檔")
        return finish(text, refused)

    async def file_stats(paths: list[str], strip_front_matter: bool = False) -> str:
        """Measure local text files inside the allowed folders: bytes, characters (not bytes) and lines per file,
        plus a total row. `paths` may list files and folders (folders are walked; .git / __pycache__ / .venv /
        node_modules and binary files are skipped; up to 500 files). `strip_front_matter=True` also gives the
        characters and lines of the body after a leading `---` front matter block."""
        return await asyncio.to_thread(file_stats_sync, paths, strip_front_matter)

    async def count_keys(groups: dict[str, list[str]], keys: list[str] | None = None, pattern: str = "",
                         case_sensitive: bool = True) -> str:
        """Cross table of keys x groups of paths: how many times each key occurs in each group, how many keys
        each group has, which keys occur in only one group (and, with `keys`, which occur nowhere). `groups` maps a
        group name to files and folders, e.g. {"rules": ["/repo/rules"], "cases": ["/repo/docs/learnings.md"]}.
        Give either `keys` (literal strings, up to 500) or `pattern` (a regular expression that extracts the keys,
        e.g. "W-[0-9]+"; with one capture group the group is the key). Patterns are limited so they cannot hang:
        quantifiers only on a single character or class, at most 4 of them, no back references."""
        return await asyncio.to_thread(count_keys_sync, groups, keys, pattern, case_sensitive)

    def git_history_sync(path: str, max_count: int, search: str) -> str:
        try:
            target = resolve(str(path))
        except Exception as exc:  # noqa: BLE001
            return f"路徑不對：{path}（{exc.__class__.__name__}）"
        denied = read_denied(target, "git_file_history")
        if denied:
            return denied
        text = fork_git.history(target, max_count, search, GIT_PARTIAL_REPOS, read_visible)
        record("git_file_history", str(target), text.splitlines()[0][:120] if text else "")
        return text

    async def git_file_history(path: str, max_count: int = 20, search: str = "") -> str:
        """Dates and subjects of the commits that touched ONE file inside the allowed folders (newest first, up to 50).
        `search` (optional, up to 100 characters, literal) keeps only the commits that changed how many times that
        string occurs in the file (git log -S). No diffs, no other files, no file contents. Repositories that are only
        partly opened need the user to enable MCP_GIT_PARTIAL_REPOS; if refused, tell the user instead of retrying."""
        return await asyncio.to_thread(git_history_sync, path, max_count, search)

    server.tool(annotations=annotations)(file_stats)
    server.tool(annotations=annotations)(count_keys)
    server.tool(annotations=annotations)(git_file_history)


def _install_draft_tool(ns: dict[str, Any]) -> None:
    """Register submit_draft (fork_draft.py) when read-only mode has a usable draft folder. Otherwise nothing."""
    folder = DRAFT.path
    if not READ_ONLY or folder is None:
        return
    server, resolve = ns.get("mcp"), ns.get("_resolve_path")
    if server is None or not callable(resolve):
        INSTALL_PROBLEMS.append("server.py no longer has mcp / _resolve_path (submit_draft)")
        return

    def record(target: str, summary: str, status: str = "ok") -> None:
        try:
            ns["record_activity"](fork_draft.TOOL_NAME, target, summary, category="mutation", status=status)
        except Exception:  # noqa: BLE001
            pass

    def refuse(shown: str, why: str) -> str:
        record(shown, f"已拒絕：{why}"[:200], status="blocked")
        return f"沒有收下：{why}。"

    def readable(path: Path) -> bool:
        # Not read_denied(): that writes a "blocked" row per path, and based_on is a claim to check, not a read.
        # Same two conditions read_file applies (review 2026-12-21, F1: with only the allowlist, a guessed digest
        # for a protected secret file came back "match" / "changed", an oracle for its content).
        if secrets_guard.is_protected_secret_file(path):
            return False
        return not READ_GUARD_ACTIVE or is_within_read_roots(path)

    def submit_sync(name: Any, content: Any, based_on: Any) -> str:
        shown = name if isinstance(name, str) else "?"
        shown = "".join(ch if ch.isprintable() else "?" for ch in shown)[:120]
        why = fork_draft.name_problem(name)
        if why:
            return refuse(shown, why)
        data, why = fork_draft.content_bytes(content)
        if data is None:
            return refuse(shown, why)
        checked, why = fork_draft.check_based_on(based_on, lambda raw: resolve(str(raw)), readable)
        if why:
            return refuse(shown, why)
        stored = fork_draft.store(folder, name, data, checked or None)
        if stored.problem:
            return refuse(shown, stored.problem)
        record(stored.name, f"收下草稿 {stored.size} 位元組")
        lines = [
            f"已收下草稿：{stored.name}（{stored.size} 位元組，sha256:{stored.sha256[:16]}）。",
            "它放在使用者指定的收件目錄，不會自動套用；請在回覆裡告訴使用者這個檔名。",
        ]
        if checked:
            words = {"match": "一致", "changed": "已變（現在的內容跟你讀到的不同）", "unreadable": "讀不到（不存在或不在允許範圍內）"}
            lines.append("based_on 核對：")
            lines += [f"- {item['path']}：{words[item['status']]}" for item in checked]
            lines.append(f"核對結果另存 {stored.meta_name}。" if stored.meta_name else "（核對結果的附檔沒寫成，草稿本身已收下。）")
        return "\n".join(lines)

    async def submit_draft(name: str, content: str, based_on: list[dict[str, str]] | None = None) -> str:
        """Hand in ONE new plain-text draft to the folder the user chose for drafts. Nothing is replaced, nothing is
        applied: the user or a local agent reads it later. `name`: a file name only (letters, digits, `_`, `-`, `.`;
        extension .md, .txt, .patch, .diff or .json; up to 100 characters); the service adds a time prefix, so the
        same name twice gives two files. `content`: the text, up to 1 MiB, stored byte for byte. `based_on`
        (optional): [{"path": "/abs/file", "sha256": "sha256:<16 to 64 hex digits, as read_file shows>"}] for the files the draft was
        written against; each is reported as matching, changed or unreadable. For a patch, use unified diff with
        paths relative to the repository root."""
        return await asyncio.to_thread(submit_sync, name, content, based_on)

    server.tool(annotations=DRAFT_ANNOTATIONS)(submit_draft)


def install(ns: dict[str, Any]) -> None:
    """Hook B. `ns` is server.py's globals(); called once, after all of its functions are defined."""
    global _installed

    if not any(isinstance(ns.get("mcp"), cls) for cls in _guarded_classes):
        INSTALL_PROBLEMS.append(
            "server.py's `mcp` is not a fork_layer.guarded() server (hook A is missing: "
            "`MCPServer = fork_layer.guarded(MCPServer)` must come before `mcp = MCPServer(`)"
        )
        if READ_ONLY:
            # Without hook A nothing below would ever be reported (run() is not ours), and every write tool
            # is registered. Stop at import time.
            print(
                "[web-ai-local-mcp] Refusing to start in read-only mode: " + INSTALL_PROBLEMS[-1],
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(3)

    if not callable(ns.get("_resolve_path")):
        INSTALL_PROBLEMS.append("server.py no longer defines _resolve_path() (needed by every entry check)")
    else:
        for name, action, param, as_image in ENTRY_POINTS:
            _wrap_entry(ns, name, action, param, as_image)
        _wrap_batch_read(ns)
        _wrap_batch_search(ns)

    # read_handoff(action='load'/'list') reads the saved snapshots in interactive_handoff.STATE_DIR (~/.gemini-local-mcp).
    # Before reading it takes a lock: mkdir of that folder, then open of a lock file. read_guard refuses the open but
    # has no audit event for mkdir, so a remote call would create the folder and then fail with an exception. When
    # the folder is not a read root, say so and touch nothing.
    handoff = ns.get("session_handoff")
    state_dir = getattr(sys.modules.get("interactive_handoff"), "STATE_DIR", None)
    if callable(handoff) and isinstance(state_dir, Path):
        @functools.wraps(handoff)
        async def handoff_in_roots(*args: Any, **kwargs: Any) -> Any:
            action = str(kwargs.get("action", args[0] if args else "load") or "load").strip().lower()
            if READ_GUARD_ACTIVE and action in {"load", "list"} and not is_within_read_roots(state_dir):
                return (f"這台的跨帳號接力快照放在 {state_dir}，不在允許讀取的範圍內，所以沒有讀。" + _DENIED_WHY
                        + "需要的話請使用者把這個資料夾加進 MCP_READ_ROOTS。")
            return await handoff(*args, **kwargs)

        ns["session_handoff"] = handoff_in_roots
    else:
        INSTALL_PROBLEMS.append(
            "server.py no longer has session_handoff() or interactive_handoff.STATE_DIR (read_handoff load/list check)")

    # After an entry check in _SKIP_NEXT_ACTIVITY refused, the caller's own "ok" row is not written.
    record = ns.get("record_activity")
    if callable(record):
        @functools.wraps(record)
        def record_unless_refused(*args: Any, **kwargs: Any) -> Any:
            if _skip_next_activity.get():
                _skip_next_activity.set(False)
                return None
            return record(*args, **kwargs)

        ns["record_activity"] = record_unless_refused
    else:
        INSTALL_PROBLEMS.append("server.py no longer imports record_activity (activity rows for refusals)")

    # Rule files and guides: never list a path the caller cannot read.
    discover_all = ns.get("discover_all")
    if callable(discover_all):
        @functools.wraps(discover_all)
        def visible_discover_all(*args: Any, **kwargs: Any) -> Any:
            skills, guides = discover_all(*args, **kwargs)
            return skills, [g for g in guides if read_visible(g.file_path)]

        ns["discover_all"] = visible_discover_all
    else:
        INSTALL_PROBLEMS.append("server.py no longer imports discover_all (rule index filter)")

    global_rules = ns.get("discover_global_rule_files")
    project_rules = ns.get("find_project_rule_files")
    find_root = ns.get("_find_project_root_for_rules")
    build_reminder = ns.get("_build_rule_reminder_if_needed")
    if not all(callable(f) for f in (global_rules, project_rules, find_root, build_reminder)):
        INSTALL_PROBLEMS.append(
            "server.py no longer has discover_global_rule_files / find_project_rule_files / "
            "_find_project_root_for_rules / _build_rule_reminder_if_needed (rule reminder filter)"
        )
    else:
        @functools.wraps(global_rules)
        def listed_global_rules(*args: Any, **kwargs: Any) -> Any:
            return _listed_once(list(global_rules(*args, **kwargs)), lambda g: g.file_path)

        @functools.wraps(project_rules)
        def listed_project_rules(*args: Any, **kwargs: Any) -> Any:
            return _listed_once(list(project_rules(*args, **kwargs)), lambda p: p)

        @functools.wraps(find_root)
        def find_root_including_workspace(target: Path) -> Path | None:
            # Deciding where the project root is must see every rule file, readable or not.
            token = _reminder_seen.set(None)
            try:
                found = find_root(target)
                if found is not None:
                    return found
                # When LOCAL_MCP_WORKSPACE points straight at a repo, the workspace itself is the project
                # root. Upstream excludes it, so the rule/memory reminder never fires in that layout.
                try:
                    resolved = target.resolve()
                except OSError:
                    resolved = target
                workspace = ns.get("DEFAULT_WORKSPACE", DEFAULT_WORKSPACE)
                if resolved.is_relative_to(workspace) and (
                    project_rules(workspace) or (workspace / ".git").exists()
                ):
                    return workspace
                return None
            finally:
                _reminder_seen.reset(token)

        @functools.wraps(build_reminder)
        def filtered_reminder(target: Path) -> str:
            token = _reminder_seen.set(set())
            try:
                return build_reminder(target)
            finally:
                _reminder_seen.reset(token)

        ns["discover_global_rule_files"] = listed_global_rules
        ns["find_project_rule_files"] = listed_project_rules
        ns["_find_project_root_for_rules"] = find_root_including_workspace
        ns["_build_rule_reminder_if_needed"] = filtered_reminder

    # Hot restart: swap in the new environment at the last moment, on the thread that is about to exec.
    global _reload_ready, _restart_argv
    hot_restart = ns.get("_perform_hot_restart")
    start_script = ns.get("_START_SCRIPT")
    if callable(hot_restart) and isinstance(start_script, str):
        @functools.wraps(hot_restart)
        def restart_with_current_env() -> None:
            global _pending_env
            new_env, _pending_env = _pending_env, None
            saved = dict(os.environ)

            def set_environ(target: dict[str, str]) -> None:
                # Add first, drop after: other threads never see an empty environment (MCP_SECRET and
                # LOCAL_MCP_SECRETS_FILE are read at call time by the redaction code).
                os.environ.update(target)
                for key in [k for k in os.environ if k not in target]:
                    del os.environ[key]

            _exec_window.open = True  # the throat guard lets this thread re-execute the server, nothing else
            try:
                if new_env is not None:
                    set_environ(new_env)
                hot_restart()  # does not return when the exec succeeds
            except Exception as exc:
                # e.g. a value the OS refuses as an environment variable. The server keeps running as it was.
                print(f"[web-ai-local-mcp] hot restart did not happen ({type(exc).__name__}); settings unchanged",
                      file=sys.stderr, flush=True)
            finally:
                # Only reached when the process was not replaced.
                _exec_window.open = False
                if new_env is not None:
                    set_environ(saved)
                lock = ns.get("_RESTART_LOCK")
                if lock is not None:
                    with lock:
                        ns["_RESTART_PENDING"] = False  # otherwise every later click answers "already restarting"
                else:
                    ns["_RESTART_PENDING"] = False

        ns["_perform_hot_restart"] = restart_with_current_env
        # exactly what upstream passes to os.execv
        _restart_argv = (sys.executable, start_script, *sys.argv[1:])
        _reload_ready = True

    _install_stats_tools(ns)
    _install_draft_tool(ns)
    _installed = True
