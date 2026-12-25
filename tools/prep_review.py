#!/usr/bin/env python3
"""prep_review.py — 把提示檔交給網頁 AI 之前，先確認它要讀的都讀得到、不該讀的讀不到、執行中的服務用的是同一份設定。
寫入：check／batch 不寫任何檔、不改 .env、不重啟服務；只讀 .env、提示檔、被點名的檔，與本機服務的 /health、/activity/events。
      mask 只寫 --out 指定的目錄底下（遮罩副本），不動來源檔。scope 預設也不寫，帶 --apply 才改 .env 的兩行。

用法（在這個 repo 用自己的 .venv 跑）：
    .venv/bin/python tools/prep_review.py check <提示檔> [--deny <路徑>]…      送出前的檢查
    .venv/bin/python tools/prep_review.py batch <檔或目錄>… [--from <清單檔>]   產生分批好的讀檔清單
    .venv/bin/python tools/prep_review.py mask --out <目錄> <來源>[=<輸出>]…   附件的遮罩副本（判準在 tools/review_mask.py）
    .venv/bin/python tools/prep_review.py scope [--workspace <目錄>] [--add <路徑>]… [--remove <路徑>]… [--apply]
                                                                               看／改網頁 AI 讀得到的範圍（tools/env_scope.py）

為什麼有這支：2026-12-09 一輪審查的第一回合，提示檔點名的檔全部被擋——.env 已經改好，但執行中的服務還沒重啟。
改 .env、寫提示檔、按重啟是三件分開做的事，這支在送出前把三件對一次。

判準跟服務用的是同一份：.env 怎麼解析（fork_layer.parse_env_file）、哪些路徑算在範圍內（safety.path_in_roots）、
哪些是隔離的密鑰檔（secrets_guard）、哪些副檔名看得到大綱（code_outline）。細節：<子命令> --help。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(REPO))

PROG = "prep_review.py"
# 服務自己的目錄裡一定不能被讀到的檔（設定、密鑰、活動紀錄、log）。以 .env 所在的目錄為準。
ALWAYS_DENY = (".env", ".env.secrets", ".mcp_secret", "activity.jsonl", "activity.log", "mcp-server.log", "cloudflared.log")
# 路徑到這些字元為止（提示檔是中文寫的，路徑後面常緊接全形標點）。
_PATH_STOP = "\\s、，。；：（）「」【】《》〈〉'\"`()<>|"
_PATH = re.compile(rf"(?<![^{_PATH_STOP}])(~?/[^{_PATH_STOP}]+)")
_NO_READ_HEAD = re.compile(r"【[^】]*不要讀[^】]*】")
_SECTION_HEAD = re.compile(r"^\s*【")
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules"}

# 分批的數字跟 gemini-review 的提示模板同一套（2026-12-09 實測一輪零截斷）：
BATCH_MAX_FILES = 6            # read_file(files=[...]) 一次最多幾個（上游 v2.0 前叫 batch_read_files）
BATCH_MAX_BYTES = 50 * 1024    # 一批回傳的估計位元組數上限（工具預設總預算 64 KB，留餘量）
LARGE_FILE_BYTES = 20 * 1024   # 超過就單獨讀，不進批次
ONE_CALL_BYTES = 64 * 1024     # 超過就一次讀不完，要分段
LINE_OVERHEAD = 8              # 工具在每一行前面加的行號（「    1 | 」）
BLOCK_OVERHEAD = 180           # 每個檔的標頭


def _err(text: str) -> None:
    print(f"{PROG}：{text}", file=sys.stderr, flush=True)


class Report:
    """邊檢查邊印，最後回報有幾項不通過。"""

    def __init__(self) -> None:
        self.failed = 0
        self.warned = 0

    def ok(self, text: str) -> None:
        print(f"    ✓ {text}")

    def bad(self, text: str) -> None:
        self.failed += 1
        print(f"    ✗ {text}")

    def warn(self, text: str) -> None:
        self.warned += 1
        print(f"    ⚠ {text}")


def paths_in_prompt(text: str) -> tuple[list[str], list[str]]:
    """提示檔裡的絕對路徑，分成 (要讀的, 寫在「不要讀」那一段的)，各自去重、保留出現順序。

    只認第一層目錄真的存在的絕對路徑（/health、/mcp/… 這種網址路徑不算）與 ~/ 開頭的。路徑裡有空白的抓不到。"""
    to_read: list[str] = []
    no_read: list[str] = []
    in_no_read = False
    for line in text.splitlines():
        if _SECTION_HEAD.match(line):
            in_no_read = bool(_NO_READ_HEAD.search(line))
        elif not line.strip():
            in_no_read = False
        for found in _PATH.findall(line):
            raw = found.rstrip(".,")
            if raw.startswith("~/"):
                pass
            else:
                parts = raw.split("/")
                if len(parts) < 3 or not parts[1] or not os.path.exists("/" + parts[1]):
                    continue
            bucket = no_read if in_no_read else to_read
            if raw not in bucket:
                bucket.append(raw)
    return to_read, [p for p in no_read if p not in to_read]


def escaping_link(path: Path) -> Path | None:
    """path 本身或它的上層目錄裡，第一個「實際位置不在自己所在目錄底下」的符號連結；沒有回 None。
    /tmp → /private/tmp 這類系統別名指的地方還在 / 底下，不算；工作區裡指到工作區外面的才算。"""
    for part in (path, *path.parents):
        try:
            if not part.is_symlink():
                continue
            target = Path(os.path.realpath(part))
            home = Path(os.path.realpath(part.parent))
        except OSError:
            continue
        if target != home and home not in target.parents:
            return part
    return None


def looks_binary(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return b"\0" in fh.read(4096)
    except OSError:
        return False


def load_settings(env_path: Path):
    """讀 .env，回 (設定, 是不是唯讀, 工作區, 根, 被忽略的項目)；讀不了回字串（原因）。"""
    import fork_layer
    import safety

    problem = fork_layer.env_file_problem(env_path)
    if problem:
        return problem
    env = fork_layer.parse_env_file(env_path)
    read_only = fork_layer._resolve_read_only(env)
    raw_ws = env.get("LOCAL_MCP_WORKSPACE", "").strip() or env.get("GEMINI_MCP_WORKSPACE", "").strip()
    # start.sh 的那一行：.env 沒寫工作區就用家目錄
    workspace = Path(os.path.expanduser(raw_ws)).resolve() if raw_ws else Path.home().resolve()
    roots, ignored = safety._build_read_roots(env, workspace)
    return env, read_only, workspace, roots, ignored, bool(raw_ws)


def live_state(port: int, timeout: float) -> tuple[dict | None, dict | None, str]:
    """本機服務的 (/health, /activity/events 裡 fork 給的那一段, 連不上時的原因)。不經代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(path: str) -> dict | None:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", "replace"))
        return body if isinstance(body, dict) else None

    try:
        health = get("/health")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, None, str(getattr(exc, "reason", exc))
    try:
        events = get("/activity/events?only_mutations=1")
        fork = events.get("fork") if events else None
    except (urllib.error.URLError, OSError, ValueError):
        fork = None
    return health, fork if isinstance(fork, dict) else None, ""


def cmd_check(args: argparse.Namespace) -> int:
    import safety
    import secrets_guard

    prompt = Path(os.path.expanduser(args.prompt))
    if not prompt.is_file():
        _err(f"找不到提示檔：{prompt}")
        return 2
    env_path = Path(os.path.expanduser(args.env)) if args.env else REPO / ".env"
    if not env_path.is_file():
        _err(f"找不到設定檔：{env_path}")
        return 2
    loaded = load_settings(env_path)
    if isinstance(loaded, str):
        _err(f"{env_path} 不能用：{loaded}")
        return 2
    env, read_only, workspace, roots, ignored, ws_in_env = loaded
    report = Report()

    print(f"[1] 設定（{env_path}）")
    print(f"    存取模式：{'唯讀' if read_only else '可寫'}　工作區：{workspace}")
    if not read_only:
        report.bad("可寫模式：讀取範圍不套用，網頁 AI 還拿得到寫檔與執行命令的工具。送審請用唯讀（MCP_READ_ONLY 不設或設 1）。")
    if not ws_in_env:
        report.warn("LOCAL_MCP_WORKSPACE 沒寫在這份設定裡：照 start.sh 會用家目錄當工作區。")
    if roots is None:
        report.bad("MCP_READ_ROOTS=*：沒有讀取範圍，任何讀得到的檔都會送出去。")
    else:
        print(f"    可讀範圍：{len(roots)} 個根")
        home = Path(os.path.realpath(Path.home()))
        wide = [str(r) for r in roots if r == home or r in home.parents]
        if wide:
            report.bad("範圍涵蓋整個家目錄或更大：" + "、".join(wide))
        if not workspace.is_dir():
            report.bad(f"工作區不是存在的目錄：{workspace}")
    for item in ignored:
        report.warn(f"MCP_READ_ROOTS 這一項不是絕對路徑，被忽略了：{item}")

    def inside(path: object) -> bool:
        # 可寫模式不套用讀取範圍（跟 MCP_READ_ROOTS=* 一樣，什麼都讀得到）
        return safety.path_in_roots(path, roots if read_only else None)

    to_read, no_read = paths_in_prompt(prompt.read_text(encoding="utf-8", errors="replace"))
    prompt_abs = str(prompt.resolve())
    if prompt_abs not in to_read:
        to_read.insert(0, prompt_abs)
    print(f"\n[2] 提示檔點名要讀的路徑（{len(to_read)} 個，含提示檔自己）")
    passed = 0
    for raw in to_read:
        path = Path(os.path.expanduser(raw))
        real = Path(os.path.realpath(path))
        if not path.exists():
            report.bad(f"不存在（路徑打錯？）：{raw}")
        elif not inside(path) and path.is_dir() and (named_below := [
                other for other in to_read
                if other != raw and real in Path(os.path.realpath(os.path.expanduser(other))).parents and inside(os.path.expanduser(other))]):
            # 提示檔第一句常寫「評估 <專案目錄>」：那是在講專案在哪，不是要它讀整個目錄
            report.warn(f"提到的這個目錄不在可讀範圍內：{raw}（它底下有 {len(named_below)} 個被點名的路徑在範圍內。"
                        "只是在講專案位置就沒事；要它讀整個目錄的話得加根）")
        elif not inside(path):
            link = escaping_link(path)
            moved = ("" if link is None else f"（實際位置 {real}，是符號連結指出去的）" if link == path
                     else f"（實際位置 {real}，經過符號連結 {link}）")
            report.bad(f"不在可讀範圍內：{raw}{moved}　→ 要給它讀，MCP_READ_ROOTS 加 {real}")
        elif path.is_file() and secrets_guard.is_protected_secret_file(path):
            report.bad(f"是隔離的密鑰檔，服務不會給讀，也不該送審：{raw}")
        elif path.is_file() and looks_binary(path):
            report.bad(f"是二進位檔，工具當不了文字讀：{raw}")
        else:
            passed += 1
    if passed == len(to_read):
        report.ok(f"{passed} 個都存在、都在範圍內")
    elif passed:
        print(f"    其餘 {passed} 個沒問題")

    if no_read:
        still = [p for p in no_read if inside(os.path.expanduser(p))]
        print(f"\n[3] 提示檔寫「不要讀」的路徑（{len(no_read)} 個）")
        if still:
            report.warn("其中這幾個其實在可讀範圍內，只是請它不要讀（真的不能送出去的，要從範圍拿掉）：" + "、".join(still))
        else:
            report.ok("都不在可讀範圍內")

    bridge_dir = env_path.resolve().parent
    must_deny = [str(bridge_dir / name) for name in ALWAYS_DENY] + [os.path.expanduser(p) for p in args.deny]
    print(f"\n[4] 不該讀得到的路徑（服務自己的 {len(ALWAYS_DENY)} 個檔" + (f"，加上 --deny 給的 {len(args.deny)} 個" if args.deny else "") + "）"
          + ("：可寫模式不套用讀取範圍，全都讀得到" if not read_only else ""))
    leaked = [p for p in must_deny if inside(p)]
    for p in leaked:
        report.bad(f"讀得到：{p}")
    if not leaked:
        report.ok(f"{len(must_deny)} 個都讀不到")

    print("\n[5] 執行中的服務")
    if args.no_live:
        print("    （--no-live：沒有檢查）")
    else:
        try:
            port = int(env.get("MCP_PORT", "").strip() or "8765")
        except ValueError:
            port = 8765
        health, fork, why = live_state(port, args.timeout)
        if health is None:
            report.bad(f"127.0.0.1:{port} 連不上（{why}）。服務要由使用者起（start.sh）；起來之後再跑一次這支。")
        else:
            want_mode = "read-only" if read_only else "read-write"
            want_count: object = "unrestricted" if (roots is None or not read_only) else len(roots)
            same = True
            if health.get("mode") != want_mode:
                same = False
                report.bad(f"服務的存取模式是 {health.get('mode')}，這份設定是 {want_mode}")
            if fork is not None and fork.get("read_roots_unrestricted") is True and roots is not None and read_only:
                if same:   # 模式不同已經報過；可寫的服務本來就不限範圍
                    same = False
                    report.bad(f"服務目前不限讀取範圍（MCP_READ_ROOTS=*），這份設定是 {len(roots)} 個根")
            elif fork is not None and isinstance(fork.get("read_roots"), list) and roots is not None and read_only:
                live_roots = {str(x) for x in fork["read_roots"]}
                want_roots = {str(r) for r in roots}
                if live_roots != want_roots:
                    same = False
                    only_file = sorted(want_roots - live_roots)
                    only_live = sorted(live_roots - want_roots)
                    report.bad(f"服務生效的根跟這份設定不一樣：設定有、服務沒有 {len(only_file)} 個；服務有、設定沒有 {len(only_live)} 個"
                               + ("（" + "、".join((only_file + only_live)[:4]) + ("…" if len(only_file + only_live) > 4 else "") + "）"))
                elif same:
                    report.ok(f"生效的 {len(live_roots)} 個根跟這份設定逐個相同")
            elif health.get("read_roots") != want_count:
                same = False
                report.bad(f"服務回報 {health.get('read_roots')} 個根，這份設定是 {want_count} 個")
            elif same:
                report.ok(f"模式與根的數目（{want_count}）跟這份設定相同")
                report.warn("只比了數目：這個服務沒有回根的清單（版本較舊，或不是唯讀），數目相同但內容不同的情況看不出來")
            if not same:
                print(f"    → 設定改過但服務還沒套用：請使用者開 http://127.0.0.1:{port}/activity 按「重启服务」，對過確認框再按確定。")
            for key, label in (("unreviewed_tools", "個上游新工具還沒審過（唯讀模式沒有開放）"), ("ignored_roots", "項讀取範圍被服務忽略")):
                value = health.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    report.warn(f"服務回報 {value} {label}")

    print()
    if report.failed:
        print(f"結果：{report.failed} 項不通過" + (f"、{report.warned} 項提醒" if report.warned else "") + "。先處理再把提示檔交出去。")
        return 1
    print("結果：通過" + (f"（{report.warned} 項提醒，看過再送）" if report.warned else "") + "。")
    return 0


def expand_inputs(items: list[str]) -> tuple[list[Path], list[str]]:
    """檔照收、目錄展開成裡面的檔（跳過 .git 這類目錄）。回 (檔, 不存在的)。保留給的順序、去重。"""
    files: list[Path] = []
    missing: list[str] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = str(path)
        if key not in seen:
            seen.add(key)
            files.append(path)

    for raw in items:
        path = Path(os.path.expanduser(raw)).resolve()
        if path.is_file():
            add(path)
        elif path.is_dir():
            for root, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for name in sorted(names):
                    add(Path(root) / name)
        else:
            missing.append(raw)
    return files, missing


def estimate(path: Path) -> tuple[int, int, int]:
    """(檔案大小, 行數, 工具回傳時大約幾個位元組)。工具在每行前面加行號，所以回傳比檔案大。"""
    size = path.stat().st_size
    lines = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            lines += chunk.count(b"\n")
    return size, lines, size + lines * LINE_OVERHEAD + BLOCK_OVERHEAD


def pack(entries: list[tuple[Path, int, int, int]]) -> list[list[tuple[Path, int, int, int]]]:
    """把小檔裝成批：每批最多 BATCH_MAX_FILES 個、估計合計不超過 BATCH_MAX_BYTES。先放大的（批數較少），
    每批裡面再由小到大排（服務也會這樣排；提示檔照這個順序寫，回覆的順序就跟清單一致）。"""
    batches: list[list[tuple[Path, int, int, int]]] = []
    for entry in sorted(entries, key=lambda e: e[3], reverse=True):
        for batch in batches:
            if len(batch) < BATCH_MAX_FILES and sum(e[3] for e in batch) + entry[3] <= BATCH_MAX_BYTES:
                batch.append(entry)
                break
        else:
            batches.append([entry])
    return [sorted(batch, key=lambda e: e[3]) for batch in batches]


def _kb(n: int) -> str:
    return f"{n / 1024:.1f} KB"


def cmd_batch(args: argparse.Namespace) -> int:
    import code_outline

    items = list(args.paths)
    if args.from_file:
        listing = Path(os.path.expanduser(args.from_file))
        if not listing.is_file():
            _err(f"找不到清單檔：{listing}")
            return 2
        items += [ln.strip() for ln in listing.read_text(encoding="utf-8", errors="replace").splitlines()
                  if ln.strip() and not ln.lstrip().startswith("#")]
    if not items:
        _err("沒有給檔案或目錄（直接給，或用 --from <清單檔>）。")
        return 2
    files, missing = expand_inputs(items)
    for raw in missing:
        _err(f"不存在：{raw}")
    if missing:
        return 2
    small: list[tuple[Path, int, int, int]] = []
    large: list[tuple[Path, int, int, int]] = []
    skipped: list[Path] = []
    for path in files:
        if looks_binary(path):
            skipped.append(path)
            continue
        size, lines, est = estimate(path)
        (large if size > LARGE_FILE_BYTES else small).append((path, size, lines, est))
    batches = pack(small)

    print(f"# {len(small) + len(large)} 個文字檔：{len(batches)} 批 read_file(files=[...])、{len(large)} 個大檔單獨讀"
          + (f"；另有 {len(skipped)} 個二進位檔沒列" if skipped else ""))
    print("# 下面可以直接貼進提示檔；括號裡是檔案大小，批次那行的數字是工具回傳時的估計（每行多一個行號）。\n")
    for index, batch in enumerate(batches, start=1):
        total = sum(e[3] for e in batch)
        # 一個檔一行：六個絕對路徑用頓號接成一行是八百多個字元，網頁 AI 要從裡面抽成陣列（2026-12-21 兩場都提）
        print(f"第 {index} 批（read_file(files=[...])，{len(batch)} 個，回傳約 {_kb(total)}）：")
        for entry in batch:
            print(f"  - {entry[0]}")
    if large:
        print("大檔（各自讀）：")
        for path, size, lines, est in sorted(large, key=lambda e: e[1]):
            outline = bool(code_outline.detect_language(path))    # 不支援的副檔名回空字串
            how = "先 read_file(mode=\"outline\") 看結構，再用 read_file 的 start_line／end_line 讀需要的段" if outline \
                else "先 search_files 找關鍵段落，再用 read_file 的 start_line／end_line 讀"
            whole = "，可以整份 read_file" if est <= ONE_CALL_BYTES else "，要分段"
            print(f"- {path}（{_kb(size)}、{lines} 行{whole}）：{how}")
    for path in skipped:
        print(f"# 沒列（二進位）：{path}")
    print("\n# 這份只管分批；路徑在不在可讀範圍、服務有沒有套用設定，寫好提示檔之後用 check 檢查。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=PROG, description=__doc__, allow_abbrev=False,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<子命令>")

    p = sub.add_parser("check", allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="送出提示檔之前的檢查（唯讀）",
                       description="""check — 送出提示檔之前的檢查。寫入：唯讀，什麼都不改。

依序看五件事：
  [1] .env 的模式、工作區、幾個根；可寫模式、MCP_READ_ROOTS=*、範圍涵蓋家目錄都算不通過
  [2] 提示檔點名的每個絕對路徑：存在、在可讀範圍內（符號連結解開之後）、不是密鑰檔或二進位檔
  [3] 提示檔寫「不要讀」的那幾個：如果其實在範圍內，提醒一聲
  [4] 不該讀得到的：服務自己的 .env、密鑰、活動紀錄、log，加上 --deny 給的
  [5] 執行中的服務：模式與生效的根是不是跟 .env 一樣（不一樣＝改了設定還沒重啟）

結束碼：0 通過；1 有不通過的；2 提示檔或 .env 讀不了。""")
    p.add_argument("prompt", metavar="<提示檔>", help="要交給網頁 AI 的那份提示檔")
    p.add_argument("--deny", action="append", default=[], metavar="<路徑>",
                   help="這個路徑必須讀不到（可給多次）。例：送件匣旁邊存對話全文的目錄、不想送出去的設定檔")
    p.add_argument("--env", metavar="<.env>", help="設定檔（預設這個 repo 的 .env）")
    p.add_argument("--no-live", action="store_true", help="不連本機的服務，只看 .env 與提示檔")
    p.add_argument("--timeout", type=float, default=2.0, metavar="<秒>", help="連本機服務等多久（預設 2）")

    p = sub.add_parser("batch", allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="把一串檔案排成分批的讀檔清單（唯讀）",
                       description=f"""batch — 把一串檔案排成可以貼進提示檔的讀檔清單。寫入：唯讀，結果印在標準輸出。

規則：{LARGE_FILE_BYTES // 1024} KB 以下的檔裝成批，每批最多 {BATCH_MAX_FILES} 個、工具回傳估計不超過 {BATCH_MAX_BYTES // 1024} KB，批內由小到大；
      超過 {LARGE_FILE_BYTES // 1024} KB 的單獨讀，看得到大綱的（程式檔、Markdown）先 read_file(mode="outline")；
      估計超過 {ONE_CALL_BYTES // 1024} KB 的註明要分段。給目錄會展開成裡面的檔（.git、__pycache__、.venv 不進去），二進位檔不列。

結束碼：0 有產出；2 沒有輸入或有路徑不存在。""")
    p.add_argument("paths", nargs="*", metavar="<檔或目錄>", help="要給網頁 AI 讀的檔或目錄")
    p.add_argument("--from", dest="from_file", metavar="<清單檔>", help="一行一個路徑的清單檔（# 開頭的行不算）")

    p = sub.add_parser("mask", allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="把要當附件的檔做成遮罩副本（只寫 --out 底下）",
                       description="""mask — 把要交給網頁 AI 的附件做成遮罩副本。寫入：只寫 --out 底下，來源檔不動。

遮什麼、怎麼驗：tools/review_mask.py 的檔頭。簡單說：遮形狀（token、email、IP、證號、手機、長數字、長 hex、帳密鍵值…），
寫完讀回來再遮一次必須不變、遮之前抓到的原值在輸出裡必須 0 次；任一道不過，那個檔就刪掉不留。報告不印值。
姓名、地址、主機名、內網網域沒有固定形狀，遮不到：送出前自己看過，或用 check 限制讀取範圍。

來源給法：<來源>=<輸出相對路徑>，或只給 <來源>（輸出用檔名）；--from 清單檔一行「來源<TAB>輸出相對路徑」（# 開頭不算）。
來源要是 UTF-8 文字檔；輸出路徑要在 --out 底下（不收絕對路徑與 ..）。有任何來源讀不了或路徑不對，一個檔都不寫。

結束碼：0 全部寫出且驗證通過；1 有檔沒通過驗證（已刪掉）；2 參數、來源或路徑有錯（什麼都沒寫）。""")
    p.add_argument("items", nargs="*", metavar="<來源>[=<輸出>]", help="要遮的檔；=後面是輸出目錄底下的相對路徑")
    p.add_argument("--out", required=True, metavar="<目錄>", help="遮罩副本寫到這裡（不存在就建）")
    p.add_argument("--from", dest="from_file", metavar="<清單檔>", help="一行「來源<TAB>輸出相對路徑」的清單檔")

    p = sub.add_parser("scope", allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="看／改網頁 AI 讀得到的範圍（預設只印，--apply 才寫 .env）",
                       description="""scope — 看或改 .env 裡決定讀取範圍的兩行（LOCAL_MCP_WORKSPACE、MCP_READ_ROOTS）。
寫入：預設不寫，印現在的範圍與會怎麼變；帶 --apply 才改 .env，而且只動那兩行，其他行逐位元組不變、權限維持 600。

不給任何參數：只印現在的範圍。其他設定的名稱與值一律不印。
會擋的（一個位元組都不寫）：路徑不存在、不是絕對路徑、帶冒號；範圍涵蓋家目錄、放金鑰的目錄、服務自己的設定與密鑰；
收件目錄（MCP_DRAFT_DIR）掉出範圍；要拿掉的不在清單裡。
改完服務不會自己套用：請使用者在監控頁按「重启服务」，再用 check 對一次。

結束碼：0 印完或寫好；1 檢查沒過（沒寫）；2 參數或 .env 有問題（沒寫）。""")
    p.add_argument("--workspace", metavar="<目錄>", help="換工作區（工作區整個都讀得到）")
    p.add_argument("--root", action="append", default=[], metavar="<路徑>", help="讀取根整組換成給的這些（可給多次）")
    p.add_argument("--add", action="append", default=[], metavar="<路徑>", help="加一個讀取根：目錄或單一檔案（可給多次）")
    p.add_argument("--remove", action="append", default=[], metavar="<路徑>", help="拿掉一個讀取根（可給多次）")
    p.add_argument("--apply", action="store_true", help="真的寫進 .env")
    p.add_argument("--env", metavar="<.env>", help="設定檔（預設這個 repo 的 .env）")
    return ap


def cmd_scope(args: argparse.Namespace) -> int:
    import env_scope

    env_path = Path(os.path.expanduser(args.env)) if args.env else REPO / ".env"
    try:
        plan = env_scope.build(env_path, ALWAYS_DENY, args.workspace, args.root, args.add, args.remove)
        print(f"現在（{env_path}，權限 {env_path.stat().st_mode & 0o777:o}）")
        print(f"    工作區：{plan.old_workspace or '（沒設）'}")
        print(f"    讀取根 {len(plan.old_roots)} 個：")
        for path in plan.old_roots:
            print(f"      {path}")
        asked = args.workspace is not None or args.root or args.add or args.remove
        if not asked:
            return 0
        print("\n改成")
        print(f"    工作區：{plan.new_workspace}" + ("（沒變）" if plan.new_workspace == plan.old_workspace else ""))
        for path in plan.new_roots:
            if path not in plan.old_roots:
                print(f"    + {path}")
        for path in plan.old_roots:
            if path not in plan.new_roots:
                print(f"    - {path}")
        print(f"    讀取根共 {len(plan.new_roots)} 個")
        for note in plan.notes:
            print(f"    ⚠ {note}")
        if plan.problems:
            print()
            for problem in plan.problems:
                print(f"    ✗ {problem}")
            print(f"\n結果：{len(plan.problems)} 項不通過，沒有寫。")
            return 1
        if not args.apply:
            print("\n結果：檢查都過，還沒寫。確定要改就加 --apply。" if plan.changed else "\n結果：跟現在一樣，沒有要改的。")
            return 0
        old_mode = env_scope.write(env_path, plan)
        lines = len(plan.new_raw.split(b"\n"))
        print(f"\n結果：寫好了。只動工作區與讀取根那兩行（全檔 {lines} 行），權限 600"
              + ("" if old_mode == env_scope.MODE else f"（原本是 {old_mode:o}，已收緊）") + "。")
        print("服務還沒套用：請使用者在監控頁按「重启服务」，之後用 check 對一次。")
        return 0
    except env_scope.ScopeError as exc:
        _err(str(exc))
        return 2


def cmd_mask(args: argparse.Namespace) -> int:
    import review_mask
    pairs: list[tuple[str, str]] = []
    for item in args.items:
        src, sep, rel = item.partition("=")
        pairs.append((src, rel if sep else Path(src).name))
    if args.from_file:
        try:
            listing = Path(args.from_file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            _err(f"清單檔讀不了：{args.from_file}（{exc.__class__.__name__}）")
            return 2
        for n, line in enumerate(listing.splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            src, tab, rel = line.partition("\t")
            if not tab or not src.strip() or not rel.strip():
                _err(f"清單檔第 {n} 行要是「來源<TAB>輸出相對路徑」")
                return 2
            pairs.append((src.strip(), rel.strip()))
    if not pairs:
        _err("沒有要遮的檔（給 <來源> 或 --from）。")
        return 2
    items: list[tuple[str, str]] = []
    sources: dict[str, Path] = {}
    bad = []
    for src, rel in pairs:
        path = Path(src).expanduser()
        try:
            items.append((rel, path.read_bytes().decode("utf-8")))
            sources[rel] = path
        except OSError as exc:
            bad.append(f"來源讀不了：{src}（{exc.__class__.__name__}）")
        except UnicodeDecodeError:
            bad.append(f"來源不是 UTF-8 文字檔：{src}")
    if bad:
        for b in bad:
            _err(b)
        return 2
    report = review_mask.mask_and_write(Path(args.out).expanduser(), items, sources)
    print("\n".join(report.lines_out()))
    if any(p.suffix.lower() in {".html", ".htm", ".js", ".mjs"} for p in (*sources.values(), *map(Path, sources))):
        print("提醒：遮罩可能改壞程式碼。請開啟副本，確認畫面和功能正常。", file=sys.stderr)
    if report.errors:
        return 2
    return 0 if report.clean else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "check":
        if args.timeout <= 0:
            _err("--timeout 要大於 0。")
            return 2
        return cmd_check(args)
    if args.cmd == "mask":
        return cmd_mask(args)
    if args.cmd == "scope":
        return cmd_scope(args)
    return cmd_batch(args)


if __name__ == "__main__":
    sys.exit(main())
