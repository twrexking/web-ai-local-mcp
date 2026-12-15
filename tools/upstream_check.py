#!/usr/bin/env python3
"""上游檢查：合併上游之前，先看上游多了什麼、哪些地方要人讀過。只讀，不合併。

用法：
  .venv/bin/python tools/upstream_check.py              先 git fetch upstream，再比對
  .venv/bin/python tools/upstream_check.py --no-fetch   不連網路，用手上已有的 upstream/main
  .venv/bin/python tools/upstream_check.py --ref <ref>  跟別的 ref 比（預設 upstream/main）

寫入：只有 git fetch 會更新 .git 裡的遠端分支紀錄；不動工作樹、不合併、不提交。
結束碼：0＝跑完了（有沒有新提交看輸出第一段）；2＝跑不起來（不是 git 版控庫、沒有那個 ref、git 失敗）。

印什麼（每一段都對應「合併之後唯讀模式會不會出事」的一個來源）：
  1. 上游多了幾筆提交、各是什麼。
  2. 試合併（git merge-tree，不動工作樹）會不會衝突、衝突在哪些檔。
  3. server.py 裡 fork 的兩個接點還在不在。
  4. 上游新增的工具：標成唯讀、但不在 fork_layer.py 已審或已排除名單裡的，合併後唯讀模式不會註冊它，
     啟動時會點名；要用就讀過它再加進名單。
  5. 上游新增的 HTTP 路由（custom_route）：這些不經過讀檔允許清單，只靠上游自己的本機限定檢查。
  6. 上游新增的行裡有起子行程的：唯讀模式的咽喉層只准 sips 與兩條固定的 git 命令，其餘會被擋。
  7. 給模型的指示文字上游有沒有改：唯讀模式用的是 fork_layer.py 自己那份，上游加了對唯讀也有用的話要手動補。
  8. fork 包裝或依賴的函式上游有沒有改：改了就要重讀 fork_layer.py 裡對應的包裝還對不對。

零第三方相依（只用標準函式庫與 git）。
"""
from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK_A = "MCPServer = fork_layer.guarded(MCPServer)"
HOOK_B = "fork_layer.install(globals())"
# fork_layer.py 包裝或直接依賴的上游函式：(檔名, 函式名)。上游改了其中一個，就要回頭看對應的包裝。
WATCHED = (
    ("server.py", "_resolve_path"),
    ("server.py", "_list_files_sync"),
    ("server.py", "_read_file_sync"),
    ("server.py", "_read_image_sync"),
    ("server.py", "_search_files_sync"),
    ("server.py", "_list_skills_sync"),
    ("server.py", "_read_skill_sync"),
    ("server.py", "_get_recent_handoff_sync"),
    ("server.py", "_list_project_memory_sync"),
    ("server.py", "_read_project_memory_sync"),
    ("server.py", "_get_file_info_sync"),
    ("server.py", "_get_file_outline_sync"),
    ("server.py", "_read_file_body"),
    ("server.py", "_batch_read_files_sync"),
    ("server.py", "_batch_search_files_sync"),   # search_files(queries=)：fork 在清單層先擋範圍外的資料夾
    ("server.py", "_search_and_read_sync"),      # search_files(mode='symbols')
    ("server.py", "_search_files_only_body"),    # search_files(mode='files')：工具裡的閉包直接呼叫它
    ("server.py", "session_handoff"),            # read_handoff(load/list)：交接資料夾不在可讀範圍就不讀、不建目錄
    ("server.py", "_find_project_root_for_rules"),
    ("server.py", "_build_rule_reminder_if_needed"),
    ("server.py", "health_check"),
    ("server.py", "activity_page"),               # /activity：fork 在回 200 的頁面裡加唯讀狀態列
    ("server.py", "activity_events"),             # /activity/events：fork 多帶一個 fork 欄位
    ("activity_monitor.py", "render_activity_html"),   # 狀態列靠這一頁的 </head>、</body>、<main> 與幾個元素 ID
    ("server.py", "activity_restart_server"),    # /activity/restart：fork 在它前面先做本機檢查、預覽與語法檢查
    ("server.py", "_perform_hot_restart"),       # fork 包住它，在 exec 前換上新的環境變數
    ("activity_monitor.py", "is_local_only_request"),
    ("activity_monitor.py", "record_activity"),
    ("skills_scanner.py", "discover_all"),
    ("skills_scanner.py", "discover_global_rule_files"),
    ("skills_scanner.py", "find_project_rule_files"),
)
# fork_layer.py 直接讀的上游模組層級名稱（不是函式）：(檔名, 名稱)。沒了的話對應的功能會退回或拒絕啟動。
WATCHED_NAMES = (
    ("server.py", "READ_ONLY_ANNOTATIONS"),   # fork_stats 的兩支工具用它註冊（2026-12-11）
    ("server.py", "_START_SCRIPT"),              # 熱重啟要 exec 的那支；沒有它熱重啟接不上（回「請重跑 start.sh」）
    ("server.py", "_MAX_BATCH_READ_FILES"),      # read_file(files=) 一次幾個
    ("server.py", "_MAX_BATCH_SEARCH_QUERIES"),  # search_files(queries=) 一次幾組
    ("interactive_handoff.py", "STATE_DIR"),     # read_handoff(load/list) 讀的資料夾
    ("server.py", "_RESTART_LOCK"),              # 重啟沒成功時要把「正在重啟」的旗標放掉
    ("server.py", "_RESTART_PENDING"),
)
SPAWN_WORDS = ("subprocess.", "create_subprocess", "os.exec", "os.system", "os.posix_spawn", "os.spawn", "Popen(")


class GitError(RuntimeError):
    pass


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", str(REPO), "-c", "core.quotepath=off", *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} 失敗（{proc.returncode}）：{proc.stderr.strip()[:300]}")
    return proc


def show(ref: str, path: str) -> str | None:
    proc = git("show", f"{ref}:{path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def parse(source: str | None) -> ast.Module | None:
    if source is None:
        return None
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def tools_in(tree: ast.Module | None) -> dict[str, bool]:
    """{工具名: 是不是標成唯讀}。取自 @mcp.tool(...) 裝飾的函式。"""
    found: dict[str, bool] = {}
    if tree is None:
        return found
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            decorators = [ast.unparse(d) for d in node.decorator_list]
            marks = [d for d in decorators if d.startswith("mcp.tool(")]
            if marks:
                found[node.name] = any("READ_ONLY_ANNOTATIONS" in d for d in marks)
    return found


def routes_in(tree: ast.Module | None) -> set[str]:
    found: set[str] = set()
    if tree is None:
        return found
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            for dec in node.decorator_list:
                if (isinstance(dec, ast.Call) and ast.unparse(dec.func) == "mcp.custom_route" and dec.args
                        and isinstance(dec.args[0], ast.Constant)):
                    found.add(str(dec.args[0].value))
    return found


def function_source(source: str | None, tree: ast.Module | None, name: str) -> str | None:
    if source is None or tree is None:
        return None
    for node in tree.body:
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node)
    return None


def assigned_source(source: str | None, tree: ast.Module | None, name: str) -> str | None:
    if source is None or tree is None:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.get_source_segment(source, node)
        # 帶型別標註的寫法（`_X: bool = False`）：上游哪天加了標註，不能報成「已經沒有」
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return ast.get_source_segment(source, node)
    return None


def reviewed_names() -> tuple[set[str], set[str], bool]:
    """fork_layer.py 裡的已審名單與已排除名單（讀字面值，不 import：import 會讀環境變數、載入整個服務）。"""
    path = REPO / "fork_layer.py"
    listed: set[str] = set()
    excluded: set[str] = set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return listed, excluded, False
    seen = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
            if target in ("READ_ONLY_TOOLS", "READ_ONLY_EXCLUDED"):
                names = {c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
                (listed if target == "READ_ONLY_TOOLS" else excluded).update(names)
                seen.add(target)
    return listed, excluded, seen == {"READ_ONLY_TOOLS", "READ_ONLY_EXCLUDED"}


def main() -> int:
    ap = argparse.ArgumentParser(description="合併上游之前的檢查（只讀，不合併）。", add_help=True)
    ap.add_argument("--no-fetch", action="store_true", help="不連網路，用手上已有的遠端分支紀錄")
    ap.add_argument("--ref", default="upstream/main", help="跟哪個 ref 比（預設 upstream/main）")
    args = ap.parse_args()

    try:
        if not args.no_fetch:
            remote = args.ref.split("/", 1)[0]
            git("fetch", remote)
        git("rev-parse", "--verify", "--quiet", f"{args.ref}^{{commit}}")
        result = git("merge-base", "HEAD", args.ref, check=False)
        if result.returncode == 1:
            shallow = git("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
            advice = ("這是淺層儲存庫，請補齊歷史後再檢查。" if shallow else
                      "本機不是淺層儲存庫。請用 git reflog show 檢查上游是否改寫歷史，並核對遠端來源。")
            print(f"HEAD 與 {args.ref} 找不到共同祖先，未比對上游變更。{advice}", file=sys.stderr)
            return 2
        if result.returncode:
            raise GitError(f"merge-base 失敗（{result.returncode}）{result.stderr.strip()[:300]}")
        base = result.stdout.strip()
        ahead = git("log", "--format=%h %ad %s", "--date=short", f"HEAD..{args.ref}").stdout.splitlines()
        ours = git("rev-list", "--count", f"{args.ref}..HEAD").stdout.strip()
    except GitError as exc:
        print(f"跑不起來：{exc}", file=sys.stderr)
        return 2

    print(f"比對對象：{args.ref}（分岔點 {base[:7]}；這邊多 {ours} 筆、上游多 {len(ahead)} 筆）"
          + ("" if not args.no_fetch else "　※ 沒有 fetch，用的是手上的紀錄"))
    if not ahead:
        print("上游沒有新的提交，不用合併。")
        return 0

    print(f"\n[1] 上游多的 {len(ahead)} 筆")
    for line in ahead:
        print(f"    {line}")

    merge = git("merge-tree", "--write-tree", "--name-only", "HEAD", args.ref, check=False)
    lines = merge.stdout.splitlines()
    conflicted = []
    for line in lines[1:]:
        if not line.strip():
            break
        conflicted.append(line.strip())
    print("\n[2] 試合併")
    if merge.returncode == 0:
        print("    沒有衝突。")
    elif merge.returncode == 1:
        print(f"    會衝突，{len(conflicted)} 個檔：{'、'.join(conflicted) or '（清單取不到）'}")
        if "server.py" in conflicted:
            print("    server.py 衝突＝上游動到了兩個接點附近。接點只有兩行，照 docs/FORK-NOTES.md「從上游合併」節處理。")
    else:
        print(f"    git merge-tree 沒跑成功（{merge.returncode}）：{merge.stderr.strip()[:200]}")

    head_src = show("HEAD", "server.py")
    print("\n[3] server.py 裡的兩個接點（這邊的版本）")
    for label, needle in (("A", HOOK_A), ("B", HOOK_B)):
        count = (head_src or "").count(needle)
        print(f"    接點 {label}：{'在' if count == 1 else f'出現 {count} 次，應該恰好 1 次'}")

    up_src = show(args.ref, "server.py")
    base_src = show(base, "server.py")
    up_tree, base_tree = parse(up_src), parse(base_src)
    if up_tree is None or base_tree is None:
        print("\n上游或分岔點的 server.py 讀不到或解析不了，下面幾段做不了。", file=sys.stderr)
        return 2

    listed, excluded, names_ok = reviewed_names()
    up_tools, base_tools = tools_in(up_tree), tools_in(base_tree)
    print("\n[4] 工具")
    if not names_ok:
        print("    ⚠ 讀不到 fork_layer.py 的 READ_ONLY_TOOLS／READ_ONLY_EXCLUDED，下面的「沒審過」不可靠。")
    new_tools = sorted(set(up_tools) - set(base_tools))
    gone_tools = sorted(set(base_tools) - set(up_tools))
    unreviewed = sorted(n for n, read_only in up_tools.items() if read_only and n not in listed and n not in excluded)
    relabelled = sorted(n for n in listed if n in up_tools and not up_tools[n])
    missing = sorted(n for n in listed if n not in up_tools)
    print(f"    上游新增：{'、'.join(new_tools) or '沒有'}")
    if gone_tools:
        print(f"    上游拿掉：{'、'.join(gone_tools)}")
    print(f"    標成唯讀但還沒審過（合併後唯讀模式不會有它）：{'、'.join(unreviewed) or '沒有'}")
    if relabelled:
        print(f"    ⚠ 名單上的工具上游改成不是唯讀了（合併後唯讀模式會少這幾個）：{'、'.join(relabelled)}")
    if missing:
        print(f"    ⚠ 名單上的工具上游已經沒有：{'、'.join(missing)}")

    new_routes = sorted(routes_in(up_tree) - routes_in(base_tree))
    print("\n[5] HTTP 路由（不經讀檔允許清單）")
    print(f"    上游新增：{'、'.join(new_routes) or '沒有'}")
    if new_routes:
        print("    每一條都要讀：它讀不讀檔、改不改東西、有沒有先過 is_local_only_request。"
              "會改東西的照 fork_layer.route_refusal 的做法在唯讀模式關掉。")

    diff = git("diff", "--unified=0", base, args.ref, "--", "*.py").stdout.splitlines()
    spawn_lines = []
    current = ""
    for index, line in enumerate(diff):
        if line.startswith("+++ b/"):
            current = line[6:]
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        code = line[1:].strip()
        if code.startswith(("except ", "#")) or not any(word in code for word in SPAWN_WORDS):
            continue
        # 呼叫常常跨行，命令本身在下一行：把緊接著的那一行新增行一起印出來
        after = diff[index + 1][1:].strip() if index + 1 < len(diff) and diff[index + 1].startswith("+") else ""
        spawn_lines.append(f"{current}: {code[:90]}" + (f"  ⏎ {after[:70]}" if after and code.endswith("(") else ""))
    print("\n[6] 上游新增的行裡起子行程的")
    if spawn_lines:
        for line in spawn_lines:
            print(f"    {line}")
        print("    唯讀模式的咽喉層只准 sips 與兩條固定的 git 命令（read_guard.py）；"
              "別的會被擋，功能會悄悄少一塊，要決定是放行還是讓那個工具留在名單外。")
    else:
        print("    沒有。")

    print("\n[7] 給模型的指示文字（SERVER_INSTRUCTIONS）")
    same = assigned_source(up_src, up_tree, "SERVER_INSTRUCTIONS") == assigned_source(base_src, base_tree, "SERVER_INSTRUCTIONS")
    print("    上游沒改。" if same else
          "    上游改了。唯讀模式用的是 fork_layer.read_only_instructions()，不會自動跟上：讀上游的新文字，對唯讀也有用的手動補。")

    print("\n[8] fork 包裝或依賴的函式")
    sources: dict[tuple[str, str], tuple[str | None, ast.Module | None]] = {}
    changed, vanished = [], []
    for filename, func in WATCHED:
        for ref in (base, args.ref):
            if (ref, filename) not in sources:
                text = show(ref, filename)
                sources[(ref, filename)] = (text, parse(text))
        before = function_source(*sources[(base, filename)], func)
        after = function_source(*sources[(args.ref, filename)], func)
        if after is None:
            vanished.append(f"{filename}:{func}")
        elif before != after:
            changed.append(f"{filename}:{func}")
    for filename, name in WATCHED_NAMES:
        for ref in (base, args.ref):
            if (ref, filename) not in sources:
                text = show(ref, filename)
                sources[(ref, filename)] = (text, parse(text))
        before = assigned_source(*sources[(base, filename)], name)
        after = assigned_source(*sources[(args.ref, filename)], name)
        if after is None:
            vanished.append(f"{filename}:{name}")
        elif before != after:
            changed.append(f"{filename}:{name}")
    print(f"    上游改過：{'、'.join(changed) or '沒有'}")
    if vanished:
        print(f"    ⚠ 上游已經沒有（改名或刪掉；唯讀模式會拒絕啟動並點名）：{'、'.join(vanished)}")
    if changed:
        print("    改過的逐個看：路徑參數還叫原來的名字嗎、檢查還包得住它嗎（fork_layer.ENTRY_POINTS 與 install()）。")

    print("\n接下來：照 docs/FORK-NOTES.md「從上游合併」節合併，合完跑 tests/run-all.sh。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
