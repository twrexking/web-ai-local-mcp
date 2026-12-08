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
the rest (alternates, config includes, fsmonitor) is out of scope.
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
_TMP_PREFIX = "web_ai_img_"
_TRUSTED_BIN_DIRS = {"/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"}
# The exact git command lines get_recent_handoff runs. Anything else (diff --no-index, -C, --git-dir, ...) is
# refused: git can be made to print arbitrary files, and its output goes straight back to the caller.
_GIT_ARGV = {("status", "-sb"), ("log", "-n", "5", "--oneline")}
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
_installed = False
_logged = 0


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
        try:
            with open(cfg, "rb") as fh:
                text = fh.read(1 << 20).decode("utf-8", "replace")
        except OSError:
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
            restart_allowed: Callable[[], bool] | None = None) -> None:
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
        if rest not in _GIT_ARGV:
            deny("subprocess.Popen", "git arguments not in the fixed list")
        env = args[3] if len(args) > 3 and args[3] is not None else os.environ
        redirected = sorted(k for k in _GIT_ENV_REDIRECTS if k in env)
        if redirected:
            deny("subprocess.Popen", f"git with {redirected[0]} set")
        cwd = args[2] if len(args) > 2 else None
        if cwd is None:
            deny("subprocess.Popen", "git without a working directory")
        real_cwd = os.path.realpath(os.fsdecode(cwd))  # type: ignore[arg-type]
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

    def hook(event: str, args: tuple) -> None:
        if event == "open":
            if not enforced():
                return
            ok, what = path_ok(args[0] if args else None, listing=False)
            if not ok:
                deny(event, what)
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
        elif event == "sqlite3.connect":
            if not enforced():
                return
            # sqlite opens the file in C without an `open` event.
            raw = args[0] if args else ""
            try:
                text = os.fsdecode(raw)
            except (TypeError, ValueError):
                deny(event, repr(raw))
                return
            if text.startswith("file:"):
                text = urlparse(text).path
            if text in ("", ":memory:"):
                return
            ok, what = path_ok(text, listing=False)
            if not ok:
                deny(event, what)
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
