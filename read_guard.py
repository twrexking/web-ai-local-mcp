"""Fork addition (2026-12-07): process-level choke point for the read allowlist.

Why this exists: the tools that can send file or directory contents to the web AI are not just the four file
tools. Skills, project memory, hand-off and the MCP resources each scan fixed places under the home directory,
and the read calls are spread over ~30 call sites in three modules. Adding a check at every site would miss
some, and a tool merged from upstream later would add new sites silently.

So this installs a Python audit hook and checks every `open`, directory listing, sqlite connection and
child-process launch that happens WHILE SERVING A REMOTE REQUEST. "Serving a request" is the union of two
signals, so that neither alone is a single point of failure:

  * the request scope: server.py subclasses MCPServer and wraps call_tool / read_resource / get_prompt (the
    one path every tool and resource call takes) in `request_scope()`, which sets a context variable. It is
    inherited by `asyncio.to_thread` workers, and it also covers work a tool does on the main thread;
  * any non-main thread: covers work handed to a thread in a way that does not copy the context
    (`loop.run_in_executor`, a bare `threading.Thread`).

Outside both (the event loop's own start-up, logging, the local /activity page) nothing is checked: the server
has to read its own modules and certificates.

A denied access raises PermissionError, which is an OSError: the existing code already treats that as "this
file cannot be read" and skips it.

Child processes cannot be observed from here, so they are limited to the exact command lines the read-only
tools use today (see _GIT_ARGV; `sips` for image resizing with every path argument checked), and git is only
allowed when the repository it would find by walking up from the working directory lies inside the allowlist.
Changing how the tools call git therefore fails closed and shows up in mcp-server.log.

Not covered (documented in docs/FORK-NOTES.md): `os.stat`, `os.readlink` and `Path.resolve()` have no audit
events, so the existence, size and link target of a path can still be observed. A repository whose own .git
directory points elsewhere needs local write access to set up; the two cheap cases are refused anyway
(`commondir`, and `core.worktree` written in .git/config or .git/config.worktree, see _git_reads_elsewhere),
the rest (alternates, config includes, fsmonitor) is out of scope for those two fixed commands.

Since 2026-12-11 there is one more git shape: the single-file history fork_git.py runs for git_file_history
(git_history_argv() builds it, _history_name() checks it argument by argument). It is the only git command allowed
in a repository that is only partly inside the allowlist, and only when install() was given git_partial=True
(.env MCP_GIT_PARTIAL_REPOS=1). For it the file named after `--` must be a regular file inside the allowlist, and
the repository must not take objects from elsewhere (alternates, http-alternates, commondir) or have a worktree
set elsewhere. Plan: docs/plan-log/2026-12-11-單檔git歷史工具.md.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import re
import sys
import sysconfig
import tempfile
import threading
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlparse

_DEVICES = {"/dev/null", "/dev/urandom", "/dev/random"}
# Files in the bridge's own directory that request handling legitimately touches: the activity log written on
# every tool call, and the two secret files that secrets_guard reads to redact tool output. Tool-level access
# to the secret files stays blocked by is_protected_secret_file() at the tool entry points.
_OWN_FILES = {
    "activity.log",
    "activity.log.tmp",
    "activity.jsonl",
    "activity.jsonl.tmp",
    "group_names.json",
    "session_names.json",
    ".mcp_secret",
    ".env.secrets",
}
_OWN_DIRS = {"logs", "__pycache__"}
# In _OWN_FILES because redaction reads them; nothing serving a request writes them.
_OWN_READ_ONLY = {".mcp_secret", ".env.secrets"}
_OWN_WRITE_DIRS = {"logs"}   # of _OWN_DIRS, the one that is written while serving (activity archive)
_FOLLOWS = {"os.truncate", "os.chmod", "os.chown", "os.utime", "os.chflags"}
# Audit events that change the file system without an `open`: (positions of path arguments, positions of dir_fd).
_MUTATIONS = {
    "os.rename": ((0, 1), (2, 3)),
    "os.link": ((0, 1), (2, 3)),
    "os.symlink": ((1,), (2,)),
    "os.remove": ((0,), (1,)),
    "os.rmdir": ((0,), (1,)),
    "os.mkdir": ((0,), (2,)),
    "os.truncate": ((0,), ()),
    "os.chmod": ((0,), (2,)),
    "os.chown": ((0,), (3,)),
    "os.utime": ((0,), (3,)),
    "os.chflags": ((0,), ()),
}
# Not here because Python raises no audit event for them (measured on 3.13, 2026-12-21): os.mkfifo, os.mknod.
_TMP_PREFIX = "web_ai_img_"
_TRUSTED_BIN_DIRS = {"/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"}
# The exact git command lines get_recent_handoff runs. Anything else (diff --no-index, -C, --git-dir, ...) is
# refused: git can be made to print arbitrary files, and its output goes straight back to the caller.
_GIT_ARGV = {("status", "-sb"), ("log", "-n", "5", "--oneline")}
# git_file_history (fork_git.py): one shape, built by git_history_argv() and checked by _history_name().
# --literal-pathspecs: `*` or `:(glob)` in the file name stay literal. The two -c: a user or repository config
# cannot make `log` start gpg or an fsmonitor hook. --no-textconv / --no-ext-diff: -S compares raw blobs and
# never runs a configured converter.
# log.follow=false: a user's `[log] follow = true` would list commits under earlier names (outside the allowlist).
# core.quotePath=false + --name-only: fork_git keeps a commit only when one of the paths it changed IS the file
# (a pathspec also matches a directory of the same name in older history); the names are never returned.
# diff.relative=false: a user's `[diff] relative = true` would print names relative to the cwd, so the filter never
# matches in a subfolder (and, worse, matches a same-named path of another repository). (Review 2026-12-11 F2, F6, R5.)
GIT_HISTORY_PREFIX = ("--no-pager", "--literal-pathspecs", "-c", "log.showSignature=false", "-c", "core.fsmonitor=false",
                      "-c", "log.follow=false", "-c", "core.quotePath=false", "-c", "diff.relative=false",
                      "log", "--no-textconv", "--no-ext-diff", "--no-color", "--name-only",
                      "--format=%x00%h%x09%ad%x09%s", "--date=short", "-n")
GIT_HISTORY_MAX = 50
GIT_SEARCH_MAX = 100
_GIT_ALTERNATES = (os.path.join("objects", "info", "alternates"), os.path.join("objects", "info", "http-alternates"))
_GIT_ENV_REDIRECTS = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
}
# Any `worktree =` in the repository's own config, wherever it sits on the line (`[core] worktree = x` is legal).
# `worktreeConfig = true` does not match.
_GIT_WORKTREE_KEY = re.compile(r"\bworktree[ \t]*=[ \t]*(.*)$", re.IGNORECASE)
_SPAWN_EVENTS = {"os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile", "pty.spawn"}
_MAX_LOGGED = 200

_IN_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar("web_ai_local_mcp_in_request", default=False)
# The one path _read_git_config() is opening right now (it reads a repository's own config to decide whether git
# would read somewhere else). In a repository only partly inside the allowlist that file is outside it, and the
# hook would refuse the check itself. Set for exactly that open, on this context only.
_CONFIG_READ: contextvars.ContextVar[str | None] = contextvars.ContextVar("web_ai_local_mcp_config_read", default=None)
_installed = False
_logged = 0


def looks_like_git_dir(d: str) -> bool:
    """Roughly what git requires of a repository directory (HEAD, objects, refs). Used two ways, both conservative:
    a directory on the way up that looks like one is refused (it might be used as a bare repository), and a `.git`
    must look like one AND have a valid HEAD (valid_head) or it is refused (git would skip it and walk up)."""
    return (os.path.isfile(os.path.join(d, "HEAD")) and os.path.isdir(os.path.join(d, "objects"))
            and os.path.isdir(os.path.join(d, "refs")))


_HEAD_OK = re.compile(r"(ref: refs/[^\s]+|[0-9a-f]{40}|[0-9a-f]{64})\s*")


def valid_head(git_dir: str) -> bool:
    """HEAD is a regular file whose content git accepts (review 2026-12-11 R1: an empty HEAD made git skip the .git)."""
    head = os.path.join(git_dir, "HEAD")
    if os.path.islink(head):
        return False
    text = _read_git_file(head, ("HEAD",))
    return text is not None and bool(_HEAD_OK.fullmatch(text))


# What must physically live inside the .git directory. A symlink here (objects pointing at another repository's
# store, refs elsewhere) means the history comes from outside even when .git itself is inside the allowlist
# (review 2026-12-11 R2). Treated like alternates.
_GIT_OWN_PARTS = ("HEAD", "config", "objects", "refs", "packed-refs", "info", "commondir", "shallow")


def history_store_problem(git_dir: str) -> str | None:
    real_git = os.path.realpath(git_dir)
    for name in _GIT_OWN_PARTS:
        part = os.path.join(git_dir, name)
        if os.path.lexists(part) and os.path.realpath(part) != os.path.join(real_git, name):
            return f"has {name} pointing elsewhere"
    return None


def history_repo(real_cwd: str) -> tuple[str | None, str]:
    """The repository git_file_history may run in: (repo_dir, "") or (None, why). Walks up from real_cwd the way git
    does, but refuses where git's answer would differ from a plain `<dir>/.git`: a directory on the way that is itself
    a git directory (bare repository, or the cwd is inside a .git), and a `.git` that is not a valid plain directory
    (git would skip it and use a repository further up). Review 2026-12-11 F3, F4."""
    cur = real_cwd
    while True:
        marker = os.path.join(cur, ".git")
        if os.path.lexists(marker):
            if os.path.islink(marker) or not os.path.isdir(marker):
                return None, ".git is not a plain directory"
            if not looks_like_git_dir(marker) or not valid_head(marker):
                return None, ".git is not a valid repository directory"
            if os.pathsep in os.path.dirname(cur):
                # GIT_CEILING_DIRECTORIES is a list split on this character; a path containing it cannot be the
                # ceiling, and git would be free to walk up (review 2026-12-11 R1)
                return None, "the repository's parent path contains a ':'"
            return cur, ""
        if looks_like_git_dir(cur):
            return None, "the working directory is inside a bare repository or a .git directory"
        parent = os.path.dirname(cur)
        if parent == cur:
            return None, "not inside a repository"
        cur = parent


def history_env(repo_dir: str) -> dict[str, str]:
    """Environment entries git_file_history must run with: git may not look above repo_dir (an unexpected answer
    fails instead of finding an outer repository), and never fetches missing objects (partial clones)."""
    return {"GIT_CEILING_DIRECTORIES": os.path.dirname(repo_dir), "GIT_NO_LAZY_FETCH": "1"}


def history_config_problem(git_dir: str) -> str | None:
    """Repository settings git_file_history refuses: a partial clone (would fetch from a remote on -S)."""
    text = _read_git_config(os.path.join(git_dir, "config"))
    if text is None:
        return None if not os.path.lexists(os.path.join(git_dir, "config")) else "config cannot be read"
    # Only the keys, not every mention (a remote URL may contain the word; review R8). A promisor set through an
    # include is not seen here: GIT_NO_LAZY_FETCH=1 (history_env, required by the guard) is what stops the fetch.
    if re.search(r"^\s*(partialclone|promisor)\s*=", text, re.IGNORECASE | re.MULTILINE):
        return "is a partial clone (git would fetch missing objects from a remote)"
    return history_store_problem(git_dir)


def git_history_argv(max_count: int, search: str, name: str) -> list[str]:
    """The one command line git_file_history may run (argv[0] is "git"; cwd is the file's directory)."""
    return ["git", *GIT_HISTORY_PREFIX, str(max_count), *([f"-S{search}"] if search else []), "--", name]


def search_problem(search: str) -> str | None:
    if len(search) > GIT_SEARCH_MAX:
        return f"longer than {GIT_SEARCH_MAX} characters"
    if any(c in search for c in "\n\r\x00"):
        return "contains a line break or NUL"
    return None


def name_problem(name: str) -> str | None:
    if not name or name in (".", "..") or "/" in name or os.sep in name or "\x00" in name:
        return "not a plain file name in the working directory"
    # git quotes these even with core.quotePath=false, so --name-only would never print the name as is (review R7)
    if any(ord(c) < 32 or c in '"\\\x7f' for c in name):
        return "contains a control character, a double quote or a backslash"
    return None


def _history_name(rest: tuple[str, ...]) -> tuple[str | None, str]:
    """(file name, "") when `rest` (argv without "git") is exactly the git_file_history shape, else (None, why)."""
    k = len(GIT_HISTORY_PREFIX)
    if len(rest) not in (k + 3, k + 4) or rest[:k] != GIT_HISTORY_PREFIX:
        return None, "git arguments not in the fixed list"
    count = rest[k]
    if not re.fullmatch(r"[1-9][0-9]?", count) or int(count) > GIT_HISTORY_MAX:
        return None, "git log count out of range"
    if len(rest) == k + 4:
        search = rest[k + 1]
        if not search.startswith("-S") or len(search) < 3 or search_problem(search[2:]):
            return None, "git log -S value not accepted"
    if rest[-2] != "--":
        return None, "git log without -- before the file name"
    bad = name_problem(rest[-1])
    if bad:
        return None, f"git log file name {bad}"
    return rest[-1], ""


@contextlib.contextmanager
def request_scope() -> Iterator[None]:
    """Mark the current context as serving a remote request. A no-op unless install() has been called."""
    token = _IN_REQUEST.set(True)
    try:
        yield
    finally:
        _IN_REQUEST.reset(token)


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _repo_dir_for(cwd: str) -> tuple[str | None, bool]:
    """Walk up from cwd the way git does. Returns (directory holding .git, whether .git is a real directory)."""
    cur = cwd
    while True:
        marker = os.path.join(cur, ".git")
        if os.path.lexists(marker):
            return cur, os.path.isdir(marker) and not os.path.islink(marker)
        parent = os.path.dirname(cur)
        if parent == cur:
            return None, False
        cur = parent


def _read_git_config(cfg: str) -> str | None:
    """A repository's own config file, read past the hook (only this exact path, only during this call)."""
    return _read_git_file(cfg, ("config", "config.worktree"))


def _read_git_file(path: str, names: tuple[str, ...]) -> str | None:
    """A small file inside a .git directory (config, HEAD), read past the hook: only this exact path, only during
    this call, and only when it really is <something>/.git/<name>. The content is only used to decide, never returned."""
    real = os.path.realpath(path)
    if os.path.basename(real) not in names or os.path.basename(os.path.dirname(real)) != ".git":
        return None   # a symlink pointing anywhere else is not read past the hook
    token = _CONFIG_READ.set(real)
    try:
        with open(real, "rb") as fh:
            return fh.read(1 << 20).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        _CONFIG_READ.reset(token)


def _git_reads_elsewhere(git_dir: str, is_allowed: Callable[[str], bool]) -> str | None:
    """For a .git that is a real directory: does it send git to read somewhere outside the allowlist?

    Returns a short reason, or None. Found in the second review round: a plain .git directory with `commondir`
    (objects and refs come from another repository) or `core.worktree` (status lists another directory) passed
    the "is .git inside the allowlist" check and printed the other place's commit subjects / file names.
    Anything that cannot be read is treated as "yes" (fail closed).
    """
    if os.path.lexists(os.path.join(git_dir, "commondir")):
        return "has a commondir"
    for name in ("config", "config.worktree"):
        cfg = os.path.join(git_dir, name)
        if not os.path.lexists(cfg):
            continue
        text = _read_git_config(cfg)
        if text is None:
            return f"{name} cannot be read"
        for line in text.splitlines():
            found = _GIT_WORKTREE_KEY.search(line)
            if found:
                value = found.group(1).strip().strip('"')
                target = os.path.realpath(os.path.join(git_dir, os.path.expanduser(value)))
                if not is_allowed(target):
                    return "core.worktree points outside the allowlist"
    return None


def install(is_allowed: Callable[[str], bool], base_dir: Path, restart_argv: tuple[str, ...] | None = None,
            restart_allowed: Callable[[], bool] | None = None, git_partial: bool = False,
            draft_dir: Path | None = None, write_exact: tuple[str, ...] = (),
            draft_tmp: tuple[str, str] = ("", ""), state_dirs: tuple[str, ...] = ()) -> None:
    """Install the audit hook. `is_allowed(real_path)` is the allowlist predicate (safety.is_within_read_roots).

    `restart_argv` is the exact command line the server was started with (executable first) and
    `restart_allowed()` says whether the calling thread is, right now, inside the hot-restart function
    (fork_layer opens that window only around upstream's _perform_hot_restart, on that one thread). An
    `os.exec*` is let through only when all of these hold: the window is open for this thread, it is not in a
    request scope, and the command line is exactly `restart_argv`. Everything else stays refused, including
    the same command line from a thread some request started (a new thread does not inherit the request
    scope, which is why the window is needed). Without `restart_allowed` no exec is let through at all.

    Must be called from the main thread. Audit hooks cannot be removed, so this is done once, only when the
    server is about to serve in read-only mode with a restricted allowlist.
    """
    global _installed
    if _installed:
        return
    main_ident = threading.main_thread().ident
    wanted_restart = tuple(restart_argv) if restart_argv else None
    base = Path(os.path.realpath(base_dir))
    tmp_root = Path(os.path.realpath(tempfile.gettempdir()))
    runtime: list[Path] = []
    candidates = [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
    candidates += [sysconfig.get_paths().get(k, "") for k in ("stdlib", "platstdlib", "purelib", "platlib")]
    for raw in candidates:
        if raw:
            real = Path(os.path.realpath(raw))
            if real not in runtime:
                runtime.append(real)

    def enforced() -> bool:
        return _IN_REQUEST.get() or threading.get_ident() != main_ident

    def path_ok(raw: object, listing: bool) -> tuple[bool, str]:
        if isinstance(raw, int):
            # An already-open descriptor: the open that produced it was checked. Listing through a descriptor
            # is refused, otherwise opening a directory that is allowed for another reason (the temp dir, see
            # below) would let its entries be enumerated.
            return (not listing), f"fd {raw}"
        if raw is None:
            raw = "."
        try:
            text = os.fsdecode(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False, repr(raw)
        real_str = os.path.realpath(text)
        if real_str in _DEVICES:
            return True, real_str
        if not listing and real_str == _CONFIG_READ.get():
            return True, real_str
        if is_allowed(real_str):
            return True, real_str
        real = Path(real_str)
        if any(_under(real, r) for r in runtime):
            return True, real_str
        # Only the temp file read_image creates for a resized copy (NamedTemporaryFile(prefix="web_ai_img_")).
        # The whole temp directory used to be allowed; it holds other programs' scratch data, and a test that
        # put its fake home there showed the guard blocking nothing.
        if not listing and real.parent == tmp_root and real.name.startswith(_TMP_PREFIX):
            return True, real_str
        # tempfile.NamedTemporaryFile calls io.open(<temp dir>, opener=...): the first audit event carries the
        # directory itself, and the opener's os.open of the real file name is a second event checked above.
        # Without this the resize silently fell back to sending the original image.
        if not listing and real == tmp_root:
            return True, real_str
        if _under(real, base):
            if listing:
                return True, real_str
            rel = real.relative_to(base)
            if rel.parts and rel.parts[0] in _OWN_DIRS:
                return True, real_str
            if len(rel.parts) == 1 and (rel.suffix == ".py" or rel.name in _OWN_FILES):
                return True, real_str
        return False, real_str

    draft_real = Path(os.path.realpath(draft_dir)) if draft_dir is not None else None
    write_bits = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    # Exact paths a read tool opens read-write without storing anything: upstream takes a lock file before it
    # reads the saved handoff snapshots. Still subject to path_ok() first, so it only matters when the user made
    # that folder a read root.
    exact_real = {os.path.realpath(p) for p in write_exact}
    # Folders a read tool creates (and chmods) itself before reading from them; only mkdir / chmod of exactly these.
    state_real = {os.path.realpath(p) for p in state_dirs}

    def opens_for_write(args: tuple) -> bool:
        """The `open` audit event carries (path, mode, flags). Anything that cannot be read as read-only counts
        as a write."""
        flags = args[2] if len(args) > 2 else None
        if isinstance(flags, int) and not isinstance(flags, bool):
            return bool(flags & write_bits)
        mode = args[1] if len(args) > 1 else None
        if isinstance(mode, str):
            return any(ch in mode for ch in "wax+")
        return True

    def write_ok(args: tuple) -> bool:
        """Where a request may open a file for writing (2026-12-21, with submit_draft; narrowed the same day after
        review). Until then the hook did not look at the open mode at all: nothing registered could write, so the
        allowlist was the whole rule. Being inside the read allowlist is NOT enough to be written. Allowed:
          - the bridge's own bookkeeping (activity log, name maps, files under logs/), not its secrets and
            not any byte-code cache;
          - the one temp-file shape read_image uses;
          - lock files named exactly by the caller of install();
          - inside the draft folder: only a NEW file with the service's temp name, opened create-exclusive.
            The final name is made with link() (see mutation_ok), so no existing entry in the draft folder is
            ever opened over. What the hook cannot promise: which final name a writer links to, or that it
            stops writing through a descriptor it kept (fork_draft.py does neither)."""
        raw = args[0] if args else None
        if isinstance(raw, int):
            return True   # wrapping a descriptor: the os.open that produced it was an event of its own
        try:
            text = os.fsdecode(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        if not os.path.isabs(text):
            # The event does not carry dir_fd: a relative name may be resolved against any directory the
            # request holds open, not the working directory realpath() would assume (review F4).
            return False
        real = Path(os.path.realpath(text))
        if str(real) in _DEVICES:
            return True
        if draft_real is not None and _under(real, draft_real):
            flags = args[2] if len(args) > 2 else None
            return (real.parent == draft_real and is_draft_tmp(real.name) and isinstance(flags, int)
                    and bool(flags & os.O_CREAT) and bool(flags & os.O_EXCL))
        if str(real) in exact_real:
            return True
        return own_place(real, True)

    def is_draft_tmp(name: str) -> bool:
        return bool(draft_tmp[0]) and name.startswith(draft_tmp[0]) and name.endswith(draft_tmp[1])

    def own_place(real: Path, for_open: bool) -> bool:
        """Bookkeeping locations shared by write_ok() and mutation_ok(). Never inside the draft folder.
        No byte-code cache anywhere (second review, #6: a planted .pyc is code at the next start; the import
        system simply goes without a cache when it cannot write one)."""
        if real.parent == tmp_root and real.name.startswith(_TMP_PREFIX):
            return True
        if for_open and real == tmp_root:
            # NamedTemporaryFile's first open event names the directory. Only that: as a mutation target the
            # whole temp directory could be renamed into logs/ and read from there (second review, #4).
            return True
        if _under(real, base):
            rel = real.relative_to(base)
            if len(rel.parts) > 1 and rel.parts[0] in _OWN_WRITE_DIRS:
                return True
            if not for_open and len(rel.parts) == 1 and rel.parts[0] in _OWN_WRITE_DIRS:
                return True   # creating / chmod-ing logs/ itself
            if len(rel.parts) == 1 and rel.name in _OWN_FILES and rel.name not in _OWN_READ_ONLY:
                return True
        return False

    def mutation_ok(event: str, args: tuple) -> bool:
        """rename / remove / mkdir / rmdir / truncate / chmod / chown / utime / chflags / link / symlink (review F3: only `open` was looked at, so anything that could reach these changed files without
        opening one). This is a net under tools that were reviewed, not a sandbox: code that loads native
        libraries, or keeps a descriptor and writes through it later, is outside what an audit hook can see."""
        path_at, dirfd_at = _MUTATIONS[event]
        for i in dirfd_at:
            if len(args) > i and args[i] not in (-1, None):
                return False   # a directory descriptor moves the path somewhere this check cannot see
        reals: list[Path] = []
        for i in path_at:
            raw = args[i] if len(args) > i else None
            if isinstance(raw, int):
                return False   # on a descriptor: it may have been opened read-only (second review, #3)
            try:
                text = os.fsdecode(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return False
            if not os.path.isabs(text):
                return False
            name = os.path.basename(text)
            if name in ("", ".", ".."):
                return False   # "logs/.." is the service directory, not something inside logs/ (second review, #5)
            # The entry itself: realpath of the parent, then the name.
            reals.append(Path(os.path.realpath(os.path.dirname(text))) / name)
            if event in _FOLLOWS:
                # These act on what a link points to unless told otherwise, and the event does not say which:
                # both the entry and its target have to be allowed.
                reals.append(Path(os.path.realpath(text)))
        in_draft = [draft_real is not None and _under(r, draft_real) for r in reals]
        if any(in_draft):
            if not all(in_draft) or any(r.parent != draft_real for r in reals):
                return False
            if event == "os.link":      # temp name -> final name; link() fails if the final name exists
                return is_draft_tmp(reals[0].name)
            if event == "os.remove":    # the temp name, after the link
                return is_draft_tmp(reals[0].name)
            return False
        if event in ("os.mkdir", "os.chmod") and all(str(r) in state_real for r in reals):
            return True
        if event in ("os.link", "os.symlink", "os.chflags"):
            return False
        return all(own_place(r, False) for r in reals)

    def deny(event: str, what: str) -> None:
        global _logged
        if _logged < _MAX_LOGGED:
            _logged += 1
            # stderr only (goes to mcp-server.log on this machine); never opens a file from inside the hook.
            print(f"[read-guard] blocked {event}: {what}", file=sys.stderr, flush=True)
        raise PermissionError(13, "outside the read allowlist (MCP_READ_ROOTS)", what)

    def check_child(args: tuple) -> None:
        executable = os.fsdecode(args[0]) if args and args[0] else ""
        name = os.path.basename(executable)
        if name not in ("git", "sips"):
            deny("subprocess.Popen", f"executable {name or '?'}")
        if executable != name and os.path.dirname(executable) not in _TRUSTED_BIN_DIRS:
            deny("subprocess.Popen", f"{name} from an untrusted directory")
        argv = args[1] if len(args) > 1 else None
        if not isinstance(argv, (list, tuple)):
            deny("subprocess.Popen", f"{name} with a shell command line")
        rest = tuple(os.fsdecode(a) for a in argv[1:])  # type: ignore[index]
        if name == "sips":
            for arg in rest:
                if os.sep in arg:
                    ok, what = path_ok(arg, listing=False)
                    if not ok:
                        deny("subprocess.Popen", f"sips path {what}")
            return
        history: str | None = None
        if rest not in _GIT_ARGV:
            history, why = _history_name(rest)
            if history is None:
                deny("subprocess.Popen", why)
        env = args[3] if len(args) > 3 and args[3] is not None else os.environ
        redirected = sorted(k for k in _GIT_ENV_REDIRECTS if k in env)
        if redirected:
            deny("subprocess.Popen", f"git with {redirected[0]} set")
        cwd = args[2] if len(args) > 2 else None
        if cwd is None:
            deny("subprocess.Popen", "git without a working directory")
        real_cwd = os.path.realpath(os.fsdecode(cwd))  # type: ignore[arg-type]
        if history is not None:
            _check_history(real_cwd, history, env, len(rest) == len(GIT_HISTORY_PREFIX) + 4)
            return
        if not is_allowed(real_cwd):
            deny("subprocess.Popen", f"git cwd {real_cwd}")
        repo_dir, plain = _repo_dir_for(real_cwd)
        if repo_dir is not None:
            # git walks up to the first .git it finds; that repository's untracked names and commit subjects
            # would be printed, so it has to be inside the allowlist as well. A .git that is a file (worktree,
            # submodule) or a symlink points at a repository somewhere else and is refused outright.
            git_dir = os.path.realpath(os.path.join(repo_dir, ".git"))
            if not plain or not is_allowed(repo_dir) or not is_allowed(git_dir):
                deny("subprocess.Popen", f"git repository {repo_dir} is not inside the allowlist")
            elsewhere = _git_reads_elsewhere(git_dir, is_allowed)
            if elsewhere:
                deny("subprocess.Popen", f"git repository {repo_dir} {elsewhere}")

    def _check_history(real_cwd: str, name: str, env: object, has_search: bool) -> None:
        """git_file_history: the named file must be a regular file inside the allowlist (not a symlink), and the
        repository either wholly inside the allowlist, or (git_partial) a plain .git that reads nothing elsewhere."""
        target = os.path.join(real_cwd, name)
        if os.path.islink(target) or not os.path.isfile(target) or not is_allowed(os.path.realpath(target)):
            deny("subprocess.Popen", f"git log file {target} is not a regular file inside the allowlist")
        repo_dir, why = history_repo(real_cwd)
        if repo_dir is None:
            deny("subprocess.Popen", f"git log for {target}: {why}")
        for key, want in history_env(repo_dir).items():  # type: ignore[arg-type]
            if env.get(key) != want:  # type: ignore[attr-defined]
                deny("subprocess.Popen", f"git log without {key}={want}")
        git_dir = os.path.realpath(os.path.join(repo_dir, ".git"))  # type: ignore[arg-type]
        whole = is_allowed(repo_dir) and is_allowed(git_dir)
        if not whole and not git_partial:
            deny("subprocess.Popen", f"git repository {repo_dir} is only partly inside the allowlist (MCP_GIT_PARTIAL_REPOS is off)")
        if not whole and has_search:
            # -S answers "did this string's count change" per commit: asked character by character it reads old
            # versions, which in a partly opened repository are not opened (review 2026-12-11 F1).
            deny("subprocess.Popen", f"git log -S in {repo_dir}, which is only partly inside the allowlist")
        bad_config = history_config_problem(git_dir)
        if bad_config:
            deny("subprocess.Popen", f"git repository {repo_dir} {bad_config}")
        for rel in _GIT_ALTERNATES:
            if os.path.lexists(os.path.join(git_dir, rel)):
                deny("subprocess.Popen", f"git repository {repo_dir} takes objects from elsewhere ({rel})")
        elsewhere = _git_reads_elsewhere(git_dir, is_allowed)
        if elsewhere:
            deny("subprocess.Popen", f"git repository {repo_dir} {elsewhere}")

    def hook(event: str, args: tuple) -> None:
        if event == "open":
            if not enforced():
                return
            ok, what = path_ok(args[0] if args else None, listing=False)
            if not ok:
                deny(event, what)
            if opens_for_write(args) and not write_ok(args):
                deny("open for writing", what)
        elif event in _MUTATIONS:
            if not enforced():
                return
            if not mutation_ok(event, args):
                deny(event, " -> ".join(str(a)[:200] for a in args[:2]))
        elif event in ("os.listdir", "os.scandir"):
            if not enforced():
                return
            ok, what = path_ok(args[0] if args else None, listing=True)
            if not ok:
                deny(event, what)
        elif event == "subprocess.Popen":
            if not enforced():
                return
            check_child(args)
        elif event == "socket.bind":
            # A path address creates a socket file (second review, #2). Nothing serving a request listens.
            if enforced() and len(args) > 1 and isinstance(args[1], (str, bytes)):
                deny(event, str(args[1])[:200])
        elif event == "sqlite3.connect":
            if not enforced():
                return
            # No database connections at all while serving (second review, #1): ATTACH and VACUUM INTO write
            # files without any audit event, also from an in-memory or read-only connection. Nothing in the
            # bridge uses sqlite. The checks below stay for the day one is allowed again.
            deny(event, "database connections are not available while serving a request")
            # sqlite opens the file in C without an `open` event.
            raw = args[0] if args else ""
            try:
                text = os.fsdecode(raw)
            except (TypeError, ValueError):
                deny(event, repr(raw))
                return
            read_only_uri = False
            if text.startswith("file:"):
                parsed = urlparse(text)
                read_only_uri = "mode=ro" in parsed.query.split("&")
                text = parsed.path
            if text in ("", ":memory:"):
                return
            ok, what = path_ok(text, listing=False)
            if not ok:
                deny(event, what)
            # A plain connect creates the file and can write it (review F3).
            if not read_only_uri and not write_ok((text, None, os.O_RDWR | os.O_CREAT)):
                deny("sqlite3.connect for writing", what)
        elif event in _SPAWN_EVENTS:
            if not enforced():
                return
            if (event == "os.exec" and wanted_restart is not None and restart_allowed is not None
                    and not _IN_REQUEST.get() and restart_allowed() is True):
                try:
                    launched = (os.fsdecode(args[0]),) + tuple(os.fsdecode(a) for a in args[1])
                except (IndexError, TypeError, ValueError):
                    launched = ()
                # args[0] is the path that gets executed, args[1] the argv it is given: both must match.
                if launched == (wanted_restart[0],) + wanted_restart:
                    return
            deny(event, "process launch")

    sys.addaudithook(hook)
    _installed = True
