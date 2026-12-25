"""env_scope.py — 只改 .env 裡決定「網頁 AI 讀得到哪裡」的兩行：LOCAL_MCP_WORKSPACE、MCP_READ_ROOTS。
寫入：build() 不寫任何檔；write() 只換掉 .env 一個檔（同目錄的暫存檔換名），對不上就還原。

為什麼有這支：這個檔放的是服務的設定，權限要是 600。每換一次評估對象就手改一次，兩階段寫完會變成 644，
比對內容看不出來；改錯行、漏掉收件目錄也只能靠人看。這裡只動那兩行，其他行逐位元組不變，寫完讀回來驗。

判準跟服務用同一份：.env 怎麼解析用 fork_layer，哪些路徑算在範圍內用 safety。命令列在 prep_review.py scope。
"""
from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

WORKSPACE, ROOTS, DRAFTS = "LOCAL_MCP_WORKSPACE", "MCP_READ_ROOTS", "MCP_DRAFT_DIR"
MODE = 0o600
# 家目錄底下放金鑰與憑證的目錄：範圍涵蓋到、或指到裡面都不收
KEY_DIRS = (".ssh", ".gnupg", ".aws", ".kube", ".docker", ".config/gh", "Library/Keychains")


class ScopeError(Exception):
    """設定檔本身不能處理、或參數互相矛盾（結束碼 2）。範圍不合適的不走這裡，放在 Plan.problems。"""


@dataclass
class Plan:
    old_raw: bytes
    new_raw: bytes
    old_workspace: str
    new_workspace: str
    old_roots: list[str]
    new_roots: list[str]
    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.old_raw != self.new_raw


def _real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


def _path_problem(raw: str) -> str:
    """這個字串能不能當成一個根寫進設定檔；回空字串＝可以。"""
    if not raw or raw != raw.strip() or re.search(r"[\x00-\x1f\x7f'\"]", raw):
        return f"路徑裡有引號、控制字元，或前後有空白：{raw!r}"
    if os.pathsep in raw:
        return f"路徑裡有冒號（那是清單的分隔）：{raw}"
    if not os.path.isabs(os.path.expanduser(raw)):
        return f"要給絕對路徑：{raw}"
    if not os.path.exists(os.path.expanduser(raw)):
        return f"不存在：{raw}"
    return ""


def _set_line(raw: bytes, key: str, value: str) -> bytes:
    """把 key 那一行換成 key=value；沒有這一行就加在檔尾。其他行的位元組不動。"""
    lines = raw.split(b"\n")
    hits = [i for i, line in enumerate(lines) if line.startswith(key.encode() + b"=")]
    if len(hits) > 1:
        raise ScopeError(f"{key} 在設定檔裡出現 {len(hits)} 次，不知道該改哪一行：先手動留一行")
    new = f"{key}={value}".encode()
    if hits:
        lines[hits[0]] = new + (b"\r" if lines[hits[0]].endswith(b"\r") else b"")
        return b"\n".join(lines)
    eol = b"\r\n" if lines[0].endswith(b"\r") else b"\n"
    return raw + (b"" if not raw or raw.endswith(b"\n") else eol) + new + eol


def read(env_path: Path) -> bytes:
    import fork_layer

    if env_path.is_symlink():
        raise ScopeError(f"{env_path} 是符號連結：寫的時候會換成實體檔，請直接指到本尊")
    problem = fork_layer.env_file_problem(env_path)
    if problem or not env_path.is_file():
        raise ScopeError(problem or f"找不到設定檔：{env_path}")
    return env_path.read_bytes()


def _split(env: dict[str, str]) -> list[str]:
    return [p.strip() for p in env.get(ROOTS, "").split(os.pathsep) if p.strip()]


def build(env_path: Path, always_deny: tuple[str, ...], workspace: str | None = None, roots: list[str] | None = None,
          add: list[str] | None = None, remove: list[str] | None = None) -> Plan:
    """算出改完的內容與每一項檢查的結果，不寫檔。"""
    import fork_layer
    import safety

    if roots and (add or remove):
        raise ScopeError("--root（整組換掉）不能跟 --add／--remove 一起給")
    raw = read(env_path)
    env = fork_layer._parse_env_bytes(raw)
    old_ws, old_roots = env.get(WORKSPACE, ""), _split(env)
    plan = Plan(raw, raw, old_ws, old_ws if workspace is None else workspace, old_roots, list(old_roots))
    given = [p for p in ([workspace] if workspace is not None else []) + (roots or []) + (add or [])]
    plan.problems += [why for why in map(_path_problem, given) if why]
    if roots:
        plan.new_roots = []
    for path in (roots or []) + (add or []):
        if _real(path) in map(_real, plan.new_roots):
            plan.notes.append(f"清單裡已經有，不重複加：{path}")
        else:
            plan.new_roots.append(path.rstrip("/") or "/")
    for path in remove or []:
        keep = [p for p in plan.new_roots if _real(p) != _real(path)]
        if len(keep) == len(plan.new_roots):
            plan.problems.append(f"要拿掉的不在讀取根清單裡：{path}")
        plan.new_roots = keep
    if plan.problems:
        return plan

    new = raw
    if workspace is not None and workspace != old_ws:
        new = _set_line(new, WORKSPACE, workspace)
    if plan.new_roots != old_roots:
        new = _set_line(new, ROOTS, os.pathsep.join(plan.new_roots))
    plan.new_raw = new

    # 從改完的內容重新解析一次再判，不拿上面算的清單當答案
    after = fork_layer._parse_env_bytes(new)
    ws = after.get(WORKSPACE, "").strip()
    if not ws:
        plan.problems.append(f"{WORKSPACE} 沒有設：服務會拿家目錄當工作區，請用 --workspace 指定")
        return plan
    ws_real = Path(os.path.expanduser(ws)).resolve()
    if not ws_real.is_dir():
        plan.problems.append(f"工作區不是目錄：{ws}")
    allowed, ignored = safety._build_read_roots(after, ws_real)
    if allowed is None:
        plan.problems.append(f"{ROOTS}=*：沒有讀取範圍，任何讀得到的檔都會送出去")
        return plan
    plan.problems += [f"讀取根不是絕對路徑，服務會忽略：{p}" for p in ignored]
    plan.problems += [f"讀取根不存在：{p}" for p in allowed if not p.exists()]
    home = Path(os.path.realpath(Path.home()))
    plan.problems += [f"範圍涵蓋整個家目錄或更大：{p}" for p in allowed if p == home or p in home.parents]
    for name in KEY_DIRS:
        keys = Path(os.path.realpath(home / name))
        plan.problems += [f"範圍指到放金鑰的目錄（~/{name}）：{p}" for p in allowed if p == keys or keys in p.parents]
    leaked = [n for n in always_deny if safety.path_in_roots(env_path.resolve().parent / n, allowed)]
    if leaked:
        plan.problems.append("範圍會讓網頁 AI 讀得到服務自己的檔：" + "、".join(leaked))
    drafts = after.get(DRAFTS, "").strip()
    if drafts and not safety.path_in_roots(os.path.expanduser(drafts), allowed):
        plan.problems.append(f"收件目錄（{DRAFTS}）會掉到範圍外，草稿就交不進來：{drafts}")
    return plan


def write(env_path: Path, plan: Plan) -> int:
    """把 plan 寫進設定檔，回原本的權限。寫完讀回來跟預期的內容、權限對，不符就還原並丟 ScopeError。"""
    if plan.problems:
        raise ScopeError("檢查沒過，不寫")
    if read(env_path) != plan.old_raw:
        raise ScopeError("設定檔在看過之後又被改了，沒有寫：重跑一次")
    old_mode = stat.S_IMODE(env_path.stat().st_mode)
    _replace(env_path, plan.new_raw)
    if env_path.read_bytes() != plan.new_raw or stat.S_IMODE(env_path.stat().st_mode) != MODE:
        _replace(env_path, plan.old_raw)
        raise ScopeError("寫完讀回來跟預期不同，已經還原成原本的內容")
    return old_mode


def _replace(path: Path, raw: bytes) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, MODE)
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), MODE)
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
