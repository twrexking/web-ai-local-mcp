"""submit_draft (fork only, 2026-12-21): let the web AI leave ONE plain-text draft in ONE folder the user named.

Plan: docs/plan-log/2026-12-21-草稿收件工具.md. Everything here is a pure function of its arguments: no server
state, no environment reads except resolve_dir(), no subprocess. fork_layer registers the tool and does the
path checks that need the read allowlist.

What this module guarantees about a write:
  - it lands directly inside the draft folder (no subfolders), under a name the service builds;
  - it never replaces, truncates, renames or deletes a file that was already there (the final step is
    os.link(), which fails when the name exists, whatever kind of entry holds it);
  - the bytes on disk are exactly the UTF-8 encoding of what was sent;
  - sizes and counts stay under the limits below.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

ENV_KEY = "MCP_DRAFT_DIR"
TOOL_NAME = "submit_draft"
EXTENSIONS = (".md", ".txt", ".patch", ".diff", ".json")
MAX_BYTES = 1024 * 1024               # one draft
DIR_MAX_BYTES = 50 * 1024 * 1024      # everything in the folder, whoever put it there
DIR_MAX_FILES = 500
MAX_NAME = 100
MAX_BASED_ON = 50
MAX_PATH_CHARS = 1024              # one based_on path
HASH_MAX_BYTES = 64 * 1024 * 1024     # a based_on file larger than this is reported as not readable
META_SUFFIX = ".meta.json"
_TMP_PREFIX = ".draft-"
_TMP_SUFFIX = ".tmp"
_NAME_EXTRA = frozenset("_-.")
_HEX = re.compile(r"[0-9a-f]{16,64}")
# Characters a draft may not contain (review 2026-12-21, F8): whoever reads it will sooner or later `cat` it,
# and escape sequences drive the terminal, direction overrides make a diff read as something else. C0 controls
# except tab / LF / CR / form feed (source files carry ^L page breaks), DEL, C1 controls, and the bidirectional
# embedding / override / isolate controls.
_FORBIDDEN = re.compile("[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f" + chr(0x202A) + "-" + chr(0x202E)
                        + chr(0x2066) + "-" + chr(0x2069) + "]")
_lock = threading.Lock()


class DraftDir(NamedTuple):
    configured: bool          # MCP_DRAFT_DIR is set to something
    path: Path | None         # usable folder, or None
    problem: str              # why it is not usable ("" when it is, or when not configured)


def dir_problem(raw: str, base_dir: Path) -> str:
    """Why `raw` cannot be the draft folder, or "" when it can. Creates nothing."""
    if not raw or "\x00" in raw:
        return "路徑是空的或含 NUL"
    if not os.path.isabs(raw):
        return "要寫絕對路徑"
    norm = os.path.normpath(raw)
    try:
        real = os.path.realpath(norm)
        info = os.lstat(norm)
    except OSError:
        return "目錄不存在（服務不會替你建）"
    if stat.S_ISLNK(info.st_mode):
        return "它是符號連結"
    if not stat.S_ISDIR(info.st_mode):
        return "它不是目錄"
    if real != norm:
        # Some folder on the way is a symbolic link. Asking for the resolved spelling keeps one meaning for
        # "inside the draft folder" here, in fork_layer and in read_guard.
        return f"路徑裡有符號連結，請改寫成解開後的路徑：{real}"
    home = os.path.realpath(os.path.expanduser("~"))
    if real == os.sep or real == home or home.startswith(real.rstrip(os.sep) + os.sep):
        return "它是家目錄或家目錄的上層；請指定一個專門收草稿的子目錄"
    # Case-insensitive: on the default macOS volume ".GIT" names the same directory and realpath() keeps the
    # spelling it was given (measured 2026-12-21), so an exact ".git" match let "<repo>/.GIT/x" through.
    if any(part.lower() == ".git" for part in Path(real).parts):
        return "它在版控庫的 .git 裡面"
    base = os.path.realpath(base_dir)
    if real == base or real.startswith(base + os.sep) or base.startswith(real + os.sep):
        return "它是服務自己的目錄，或包住了服務的目錄"
    if not os.access(real, os.W_OK | os.X_OK):
        return "這個目錄目前不能寫入"
    return ""


def resolve_dir(env: Mapping[str, str], base_dir: Path) -> DraftDir:
    raw = (env.get(ENV_KEY) or "").strip()
    if not raw:
        return DraftDir(False, None, "")
    raw = os.path.expanduser(raw)
    problem = dir_problem(raw, base_dir)
    if problem:
        return DraftDir(True, None, problem)
    return DraftDir(True, Path(os.path.normpath(raw)), "")


def name_problem(name: object) -> str:
    """Why `name` is refused, or "". The service adds its own prefix; this is only the caller's part."""
    if not isinstance(name, str) or not name:
        return "name 要是非空字串"
    if len(name) > MAX_NAME:
        return f"name 最多 {MAX_NAME} 個字元"
    if not unicodedata.is_normalized("NFC", name):
        return "name 要是 NFC 正規化的字串"
    for ch in name:
        if not (ch.isalnum() or ch in _NAME_EXTRA):
            return "name 只能有字母、數字、底線、連字號與點（不能有斜線、空白或控制字元）"
    if name[0] == "." or name[-1] == "." or ".." in name:
        return "name 不能以點開頭或結尾，也不能有連續的點"
    if name.lower().endswith(META_SUFFIX):
        # The companion file is the service's own statement about a draft (review 2026-12-21, F2: a second call
        # named "<stored name>.meta.json" could plant a "checked, matches" record next to any earlier draft).
        return f"名稱不能以 {META_SUFFIX} 結尾（那是服務自己寫的核對附檔）"
    if not name.lower().endswith(EXTENSIONS):
        return "副檔名只收 " + "、".join(EXTENSIONS)
    return ""


def content_bytes(content: object) -> tuple[bytes | None, str]:
    """(exact bytes to store, "") or (None, why refused)."""
    if not isinstance(content, str):
        return None, "content 要是字串"
    if not content:
        return None, "content 是空的"
    if len(content) > MAX_BYTES:   # cheap bound before encoding: one character is at least one byte
        return None, f"content 超過上限 {MAX_BYTES} 位元組"
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        return None, "content 不是合法的 Unicode 文字（含不成對的代理字元）"
    if len(data) > MAX_BYTES:
        return None, f"content 超過上限 {MAX_BYTES} 位元組（這份是 {len(data)}）"
    if "\x00" in content:
        return None, "content 含 NUL 位元組，只收文字"
    if _FORBIDDEN.search(content):
        return None, "content 含控制字元（ESC 這類終端機控制碼，或文字方向覆寫字元）；只收一般文字、tab 與換行"
    return data, ""


def usage(folder: Path) -> tuple[int, int]:
    """(entries, bytes of regular files) directly inside the folder. Symbolic links count as entries, never followed."""
    count = 0
    total = 0
    with os.scandir(folder) as it:
        for entry in it:
            count += 1
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return count, total


def normalize_expected(raw: object) -> str:
    """Lower-case hex of a `sha256:<hex>` / bare hex value (16 to 64 digits), or "" when it is not one."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    return text if _HEX.fullmatch(text) else ""


def sha256_file(path: Path) -> str | None:
    """Full hex digest of a regular file's bytes, or None (missing, not a regular file, too large, unreadable)."""
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > HASH_MAX_BYTES:
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def check_based_on(items: object, resolve: Callable[[str], Path], readable: Callable[[Path], bool]) -> tuple[list[dict[str, str]], str]:
    """Compare what the draft says it was written against with the files as they are now.

    Returns ([{path, expected, status}], "") or ([], why the argument is refused). status is one of
    "match", "changed", "unreadable". A path outside the allowlist, a missing file and a file that cannot be
    hashed all give "unreadable": nothing about a file the caller may not read (not even whether it exists)
    is told apart. `readable(path)` is the allowlist check; it is asked before the file is touched."""
    if items is None:
        return [], ""
    if not isinstance(items, list):
        return [], "based_on 要是清單：[{\"path\": ..., \"sha256\": ...}]"
    if len(items) > MAX_BASED_ON:
        return [], f"based_on 最多 {MAX_BASED_ON} 項"
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item.get("path"):
            return [], "based_on 的每一項要有字串的 path"
        expected = normalize_expected(item.get("sha256"))
        if not expected:
            return [], "based_on 的每一項要有 sha256（16 到 64 位十六進位，可帶 sha256: 前綴；read_file 的回覆裡有）"
        shown = item["path"]
        if len(shown) > MAX_PATH_CHARS or _FORBIDDEN.search(shown) or any(ch in shown for ch in "\t\n\r\x0c"):
            # The path is written back into the reply and the companion file (second review, #8: it carried
            # megabytes and the characters content_bytes() refuses).
            return [], f"based_on 的 path 太長（上限 {MAX_PATH_CHARS} 字元）或含控制字元"
        status = "unreadable"
        try:
            target = resolve(shown)
        except Exception:  # noqa: BLE001
            target = None
        if target is not None and readable(target):
            actual = sha256_file(target)
            if actual is not None:
                status = "match" if actual.startswith(expected) else "changed"
        out.append({"path": shown, "expected": "sha256:" + expected, "status": status})
    return out, ""


class Stored(NamedTuple):
    name: str = ""            # file name inside the draft folder
    size: int = 0
    sha256: str = ""
    meta_name: str = ""       # companion file with the based_on result, "" when none was written
    problem: str = ""         # set when nothing was stored


def _put(folder: Path, final: str, data: bytes) -> None:
    """Create `final` inside `folder` with exactly `data`. Raises FileExistsError if the name is taken."""
    tmp = folder / f"{_TMP_PREFIX}{secrets.token_hex(8)}{_TMP_SUFFIX}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        # link(), not rename(): rename would replace whatever holds the name, link refuses.
        os.link(tmp, folder / final)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def store(folder: Path, name: str, data: bytes, based_on: list[dict[str, str]] | None = None,
          now: float | None = None) -> Stored:
    """Write one draft (and its .meta.json when based_on is given). `name` and `data` are already checked."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if now is None else now))
    digest = hashlib.sha256(data).hexdigest()
    meta: bytes | None = None
    if based_on:
        meta = (json.dumps({"draft_bytes": len(data), "draft_sha256": digest, "based_on": based_on},
                           ensure_ascii=True, indent=2) + "\n").encode("ascii")
    with _lock:
        try:
            count, total = usage(folder)
        except OSError as exc:
            return Stored(problem=f"收件目錄讀不到（{exc.__class__.__name__}）")
        wanted_files = 2 if meta is not None else 1
        wanted_bytes = len(data) + (len(meta) if meta is not None else 0)
        if count + wanted_files > DIR_MAX_FILES:
            return Stored(problem=f"收件目錄已有 {count} 個項目，上限 {DIR_MAX_FILES}；請使用者清理後再交")
        if total + wanted_bytes > DIR_MAX_BYTES:
            return Stored(problem=f"收件目錄已用 {total} 位元組，上限 {DIR_MAX_BYTES}；請使用者清理後再交")
        for serial in range(1, 10000):
            final = f"{stamp}-{serial:04d}-{name}"
            if os.path.lexists(folder / final) or os.path.lexists(folder / (final + META_SUFFIX)):
                continue
            try:
                _put(folder, final, data)
            except FileExistsError:
                continue
            except OSError as exc:
                return Stored(problem=f"寫入失敗（{exc.__class__.__name__}）")
            meta_name = ""
            if meta is not None:
                try:
                    _put(folder, final + META_SUFFIX, meta)
                    meta_name = final + META_SUFFIX
                except OSError:
                    meta_name = ""   # the draft itself is stored; the caller is told the companion is missing
            return Stored(final, len(data), digest, meta_name)
        return Stored(problem="同一秒內的同名草稿太多，稍後再交")
