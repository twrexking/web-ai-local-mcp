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
       - prints the access mode and allowlist, runs the self-check and installs read_guard before serving.

  B. `install()` wraps the functions that take a path from the model, so a path outside the allowlist is
     refused before upstream's code runs (and recorded as denied, not ok), and filters rule-file listings
     down to what may be read.

Fail closed: if a function named below is missing from server.py or lost the parameter we check, or if
hook A or hook B was dropped in a merge, read-only mode refuses to start (exit code 3) and names what is
wrong. See docs/FORK-NOTES.md.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from mcp.types import TextContent
from starlette.responses import JSONResponse

import read_guard
from activity_monitor import record_activity
from safety import DEFAULT_WORKSPACE, READ_ROOTS, READ_ROOTS_IGNORED, is_within_read_roots

BASE_DIR = Path(__file__).resolve().parent


def _resolve_read_only() -> bool:
    """Read-only is the default access mode.

    Only an explicit off value (0 / false / no / off) enables the tools that write files, run commands or
    save memory. Unset, empty and unrecognised values all resolve to read-only (fail closed), so a typo in
    .env can never widen access. This is the single place that decides the mode: start.sh reads it back
    from /health instead of re-deriving it."""
    raw = os.environ.get("MCP_READ_ONLY", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


READ_ONLY = _resolve_read_only()
# The read allowlist is a boundary only in read-only mode. With run_command available any list could be
# bypassed, so read-write mode does not pretend to enforce it (the startup banner says so).
READ_GUARD_ACTIVE = READ_ONLY and READ_ROOTS is not None

# Tools that may exist in read-only mode. Each one was read before it was listed here: it only reads, its
# file work is covered by the entry checks below and by read_guard, and it starts no process other than the
# ones read_guard allows (sips, two fixed git commands).
READ_ONLY_TOOLS = frozenset(
    {
        "list_files",
        "read_file",
        "read_image",
        "search_files",
        "list_skills",
        "read_skill",
        "get_recent_handoff",
        "list_project_memory",
        "read_project_memory",
    }
)
# Annotated read-only upstream, read here, and left out on purpose. Listing a name here only silences the
# "new tool, not reviewed yet" line at startup; it never registers anything.
READ_ONLY_EXCLUDED = frozenset(
    {
        # nothing can start a background job in read-only mode, so there is never one to query
        "get_background_job",
        "list_background_jobs",
        # upstream v1.7.x: annotated read-only, but it creates a directory, deletes old screenshots, runs
        # `xcrun simctl` and writes a PNG (read_guard would refuse the xcrun call anyway)
        "capture_simulator",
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

# Local-only HTTP routes of the /activity page that change things. They sit behind upstream's
# is_local_only_request(); in read-only mode they are switched off as well, so that check is not the only
# thing between the tunnel and a write.
#   /activity/rollback  writes a file back to an earlier content, or deletes it. Its snapshots only come from
#                       write_file / edit_file, which do not exist in read-only mode, so nothing is lost.
#   /activity/restart   re-executes the server from a timer thread. read_guard refuses a process launch from
#                       any non-main thread, so the button would answer "restarting" and nothing would happen.
#                       It would not re-read .env either (start.sh loads it). Say so instead.
def route_refusal(path: str) -> tuple[int, dict[str, Any]] | None:
    if path == "/activity/rollback" and READ_ONLY:
        return 403, {"ok": False, "error": "read_only", "message": "唯讀模式不支援撤銷改動（這個模式本來就沒有寫入工具）。"}
    if path == "/activity/restart" and READ_GUARD_ACTIVE:
        return 400, {
            "ok": False,
            "error": "read_only",
            "message": "唯讀模式（讀檔允許清單啟用中）不支援熱重啟：請在終端機按 Control + C 後重新執行 start.sh。"
            "改過 .env 也一樣要這樣做，熱重啟不會重讀 .env。",
        }
    return None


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
        "`list_skills(query=\"<keyword>\")` on demand for relevant skills, and call "
        "`list_project_memory(project_path, query=\"<keyword>\")` on demand to check accumulated "
        "cross-session/cross-agent pitfalls and decisions—never dump all skills or memories into context. "
        "Never state that you changed anything on the user's machine. Deliver plans, reviews and proposed "
        "edits as text, written so the user can hand them to a local agent to carry out. "
        "If a path is refused as outside the allowed range, do not retry with another path or another tool: "
        "tell the user which path you need and why."
    )


def read_visible(target: object) -> bool:
    """Whether a path may even be mentioned to the caller (rule-file indexes and reminders list paths)."""
    return not READ_GUARD_ACTIVE or is_within_read_roots(target)


def read_denied(target: object, action: str = "read") -> str | None:
    """Entry-point check for a path the model supplies. Returns a refusal message, or None when allowed.

    A refusal is written to the activity log with a non-ok status, so the local /activity page does not show
    a refused read as a successful one (seen on 2026-12-07: an outside read_file was listed as ok, "全文")."""
    if not READ_GUARD_ACTIVE or is_within_read_roots(target):
        return None
    try:
        record_activity(action, str(target), "已拒絕：不在允許讀取的範圍內", category="read", status="denied",
                        print_to_terminal=False)
    except Exception:
        pass
    return (
        f"安全攔截：這個路徑不在允許讀取的範圍內：{target}。"
        "允許的範圍由使用者在本機設定（LOCAL_MCP_WORKSPACE 與 MCP_READ_ROOTS）。"
        "請不要換別的路徑或別的工具重試，直接告訴使用者你需要讀哪個路徑、為什麼。"
    )


# ── Hook A ──────────────────────────────────────────────────────────────────────────────────────────────────
def _tool_refusal(name: str, annotations: object) -> str | None:
    """Why a tool must not exist in read-only mode, or None when it may."""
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
                kwargs["instructions"] = read_only_instructions()
                kwargs["description"] = READ_ONLY_DESCRIPTION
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
            if READ_ONLY:
                # The list is checked again at call time: the startup self-check runs once, and a tool put
                # into the tool manager after that would otherwise be callable (2026-12-08 review).
                name = args[0] if args else kwargs.get("name")
                if name not in READ_ONLY_TOOLS:
                    raise ValueError(f"Unknown tool: {name}")
            with read_guard.request_scope():
                return await super().call_tool(*args, **kwargs)

        async def read_resource(self, *args: Any, **kwargs: Any) -> Any:
            with read_guard.request_scope():
                return await super().read_resource(*args, **kwargs)

        async def get_prompt(self, *args: Any, **kwargs: Any) -> Any:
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
                    return JSONResponse(body, status_code=getattr(response, "status_code", 200))

                register(health)
                return func

            return decorator

        def run(self, *args: Any, **kwargs: Any) -> Any:
            before_serving(self)
            return super().run(*args, **kwargs)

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


def before_serving(server: Any) -> None:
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
        read_guard.install(is_within_read_roots, BASE_DIR)
    elif READ_ROOTS is None:
        _say("Read allowlist: OFF (MCP_READ_ROOTS=*), any readable path is served")
    else:
        _say("Read allowlist: not enforced in read-write mode (run_command could bypass it)")


# ── Hook B ──────────────────────────────────────────────────────────────────────────────────────────────────
# (function in server.py, activity name, parameter holding a path the model supplies, refusal is image content)
ENTRY_POINTS: tuple[tuple[str, str, str, bool], ...] = (
    ("_list_files_sync", "list_files", "path", False),
    ("_read_file_sync", "read_file", "path", False),
    ("_read_image_sync", "read_image", "path", True),
    ("_search_files_sync", "search_files", "path", False),
    ("_list_skills_sync", "list_skills", "project_path", False),
    ("_read_skill_sync", "read_skill", "project_path", False),
    ("_get_recent_handoff_sync", "get_recent_handoff", "project_path", False),
    ("_list_project_memory_sync", "list_project_memory", "project_path", False),
    ("_read_project_memory_sync", "read_project_memory", "project_path", False),
)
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
                    return [TextContent(type="text", text=denied)] if as_image else denied
        result = original(*args, **kwargs)
        if READ_ONLY and name == "_list_project_memory_sync":
            result = _without_save_hint(result)
        return result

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

    _installed = True
