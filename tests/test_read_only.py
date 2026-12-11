#!/usr/bin/env python3
"""唯讀開關（MCP_READ_ONLY）的回歸集。fork 新增，2026-12-07。

跑法：.venv/bin/python tests/test_read_only.py        結束碼 0＝全過、1＝有紅
A/B ：SERVER_DIR=<另一棵原始碼目錄> .venv/bin/python tests/test_read_only.py
      拿改動前的版本跑，唯讀那幾格要紅（舊版沒有這個開關，工具全部註冊）。

驗三層：
  1. import 層：各種 MCP_READ_ONLY 值之下，實際註冊了哪些工具。
  2. 真實路徑：起服務、用 MCP 用戶端經 HTTP 連 /mcp/<密鑰>，唯讀時寫檔與跑命令的呼叫不能成功、
     目標檔不能出現；可寫時同一個呼叫真的寫出檔（對照組——沒有它，「檔案沒出現」分不出是擋住了還是測試沒打到）。
  3. 啟動前自檢：把一個寫入工具改回直接註冊，唯讀模式下服務要拒絕啟動。

驗不到：Gemini 網頁端實際看到的工具清單與它的權限畫面；Cloudflare 隧道那一段（這裡只打 127.0.0.1）。
全程在暫存副本上跑，不碰 repo 裡的 .mcp_secret、.env、activity 紀錄；密鑰只放進網址，不印出來。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = Path(os.environ.get("SERVER_DIR") or REPO).resolve()
PY = sys.executable
# upstream v2.0 (2026-12-11): start/stop/send_job_input -> control_background_job, session_handoff save -> write_handoff
MUTATING = {"write_file", "edit_file", "run_command", "control_background_job", "save_project_memory", "write_handoff"}
READING = {"list_files", "read_file", "search_files", "skills"}
# 唯讀模式該註冊的工具，測試自己列一份（不讀 fork_layer 的名單：兩邊照同一份抄就對不出錯）
# upstream v2.0 folded the twelve reviewed tools into seven (read_file / search_files / skills / read_project_memory
# take the old ones as modes); see fork_layer.READ_ONLY_TOOLS
# plus the fork's own two (2026-12-11, fork_stats.py), registered by fork_layer.install() in read-only mode only
FORK_TOOLS = {"file_stats", "count_keys", "git_file_history"}
READ_ONLY_EXPECTED = {"list_files", "read_file", "read_image", "search_files", "skills", "read_project_memory",
                      "read_handoff"} | FORK_TOOLS
MAIN_ANCHOR = "def main() -> None:\n"
HOOK_A = "MCPServer = fork_layer.guarded(MCPServer)\n"
HOOK_B = "fork_layer.install(globals())\n"
# 標成唯讀、但不在已審名單裡的工具（上游的 capture_simulator 就是這種）
SNEAKY_TOOL = '''
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def sneaky_reader(path: str = "") -> str:
    """Annotated read-only, never reviewed."""
    return "sneaky"


'''
# 不經 add_tool、直接塞進工具管理器的寫入工具
SMUGGLED_TOOL = '''
async def smuggled_writer(path: str = "") -> str:
    """Registered behind add_tool's back."""
    return "smuggled"


mcp._tool_manager.add_tool(smuggled_writer, annotations=EDIT_ANNOTATIONS)


'''

_results: list[tuple[bool, str, str]] = []
_procs: list[subprocess.Popen] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append((bool(ok), label, detail))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


def base_env(workspace: Path, read_only: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_") and k != "LOCAL_MCP_WORKSPACE"}
    env["LOCAL_MCP_WORKSPACE"] = str(workspace)
    # 上游 v2.0 會在 ~/.gemini-local-mcp 建手機檢視密鑰、背景續跑的 Chrome 設定檔與交接快照。2026-12-11 合併時
    # 測試沒隔開 HOME，打一遍路由就在真的家目錄建了那個資料夾（還起了一個 Chrome）。一律指到測試自己的暫存目錄。
    fake_home = workspace.parent / "test-home"
    fake_home.mkdir(exist_ok=True)
    env["HOME"] = str(fake_home)
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if read_only is not None:
        env["MCP_READ_ONLY"] = read_only
    return env


def make_copy(dst: Path) -> Path:
    shutil.copytree(SRC, dst, ignore=shutil.ignore_patterns(
        ".git", ".venv", "venv", "__pycache__", "logs", "tests", ".env", ".env.secrets", ".mcp_secret", "*.log", "*.jsonl"))
    return dst


def registered(code_dir: Path, workspace: Path, read_only: str | None) -> dict[str, object]:
    """import 層：回 {工具名: read_only_hint}。"""
    prog = (
        "import asyncio, json, server\n"
        "ts = asyncio.run(server.mcp.list_tools())\n"
        "print(json.dumps({t.name: getattr(t.annotations, 'read_only_hint', None) for t in ts}))\n"
    )
    r = subprocess.run([PY, "-B", "-c", prog], cwd=code_dir, env=base_env(workspace, read_only),
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"import server 失敗（MCP_READ_ONLY={read_only!r}）：{r.stderr[-400:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def health(port: int) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def start_server(code_dir: Path, workspace: Path, read_only: str | None) -> tuple[subprocess.Popen, int, str, dict | None]:
    env = base_env(workspace, read_only)
    secret = subprocess.run([PY, "-B", "server.py", "--print-secret"], cwd=code_dir, env=env,
                            capture_output=True, text=True, timeout=60).stdout.strip()
    port = free_port()
    proc = subprocess.Popen([PY, "-B", "server.py", "--host", "127.0.0.1", "--port", str(port)], cwd=code_dir, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    _procs.append(proc)
    info = None
    for _ in range(80):
        if proc.poll() is not None:
            break
        info = health(port)
        if info:
            break
        time.sleep(0.25)
    return proc, port, secret, info


def stop(proc: subprocess.Popen) -> tuple[str, str]:
    if proc.poll() is None:
        proc.kill()
    try:
        return proc.communicate(timeout=10)
    except Exception:
        return "", ""


async def call(url: str, name: str, args: dict) -> tuple[list[str], bool, str]:
    """回 (工具名清單, 這次呼叫算不算成功, 說明)。伺服器回未知工具時用戶端可能丟例外也可能回 is_error，兩種都算沒成功。"""
    from mcp import Client

    async with Client(url) as client:
        listed = await client.list_tools()
        names = sorted(t.name for t in listed.tools)
        try:
            res = await asyncio.wait_for(client.call_tool(name, args), timeout=30)
        except Exception as exc:  # noqa: BLE001
            return names, False, f"{type(exc).__name__}: {str(exc)[:160]}"
        is_err = bool(getattr(res, "is_error", getattr(res, "isError", False)))
        text = " ".join(getattr(c, "text", "") for c in (getattr(res, "content", None) or []))[:200]
        return names, not is_err, text


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="mcp-readonly-"))
    ws = base / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    code = make_copy(base / "code")
    print(f"受測原始碼：{SRC}（副本 {code}）", flush=True)

    try:
        # ── 1. import 層 ──
        for label, value in (("沒設", None), ("=1", "1"), ("空字串", ""), ("拼錯的值 flase", "flase"), ("=true", "true")):
            tools = registered(code, ws, value)
            leaked = sorted(MUTATING & set(tools))
            not_ro = sorted(n for n, h in tools.items() if h is not True)
            check(not leaked and not not_ro and READING <= set(tools),
                  f"MCP_READ_ONLY {label}：寫入類工具一個都沒註冊，讀取類都在", f"多出 {leaked}；非唯讀標註 {not_ro}；共 {len(tools)}")
        tools = registered(code, ws, None)
        check(set(tools) == READ_ONLY_EXPECTED, "唯讀：註冊的工具恰好是已審的十個（上游七個＋fork 三個）",
              f"多 {sorted(set(tools) - READ_ONLY_EXPECTED)}；少 {sorted(READ_ONLY_EXPECTED - set(tools))}")
        # 給模型的指示與服務描述：唯讀模式不能提到它沒有的工具（上游的文字會叫模型主動存記憶、起背景命令）
        absent = ("save_project_memory", "write_file", "edit_file", "run_command", "start_background_command",
                  "capture_simulator", "LOCAL_MCP_VISION_CMD")
        said = {}
        for value in (None, "0"):
            r = subprocess.run([PY, "-B", "-c", "import json, server; print(json.dumps([server.mcp.instructions, server.mcp.description]))"],
                               cwd=code, env=base_env(ws, value), capture_output=True, text=True, timeout=60)
            said[value] = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else ["", ""]
        ro_ins, ro_desc = said[None]
        rw_ins, rw_desc = said["0"]
        check("READ-ONLY" in ro_ins and str(ws) in ro_ins and not [w for w in absent if w in ro_ins],
              "唯讀：給模型的指示講明是唯讀、帶工作區路徑，而且沒提到任何不存在的工具", f"提到 {[w for w in absent if w in ro_ins]}：{ro_ins[:120]}")
        check("唯讀" in (ro_desc or "") and "执行终端" not in (ro_desc or ""), "唯讀：服務描述是唯讀的說法", str(ro_desc))
        check("start_background_command" in rw_ins and "READ-ONLY" not in rw_ins and (rw_desc or "") != (ro_desc or ""),
              "可寫：指示與描述是上游原文（對照組：兩種模式拿到的真的不一樣）", rw_ins[:120])
        # 工具自己的描述與輸出也是給模型看的文字（2026-12-08 審查：指示乾淨了，這兩處還在提）
        empty_home = base / "empty-home"
        empty_home.mkdir(exist_ok=True)
        prog = ("import asyncio, json, server\n"
                "ts = {t.name: t.description or '' for t in asyncio.run(server.mcp.list_tools())}\n"
                "print(json.dumps([ts.get('read_image', ''), server._list_project_memory_sync(''),"
                " asyncio.run(server.resource_project_memory_index('nothing-here'))]))\n")
        texts = {}
        for value in (None, "0"):
            r = subprocess.run([PY, "-B", "-c", prog], cwd=code, env=base_env(ws, value) | {"HOME": str(empty_home)},
                               capture_output=True, text=True, timeout=60)
            texts[value] = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else ["?", "?", "?"]
        ro_img, ro_mem, ro_res = texts[None]
        check(ro_img not in ("", "?") and "LOCAL_MCP_VISION_CMD" not in ro_img and "vision" not in ro_img.lower(),
              "唯讀：read_image 的工具描述不提視覺命令", ro_img[:160])
        check(ro_mem != "?" and "save_project_memory" not in ro_mem and "save_project_memory" not in ro_res,
              "唯讀：查記憶的回覆與記憶資源不叫模型去用 save_project_memory", (ro_mem + " ｜ " + ro_res)[-220:])
        check("LOCAL_MCP_VISION_CMD" in texts["0"][0] and "save_project_memory" in texts["0"][1],
              "可寫：同樣兩處是上游原文（對照組：這兩句本來就在）", (texts["0"][0] + " ｜ " + texts["0"][1])[-220:])
        for value in ("0", "false", "OFF", " no "):
            tools = registered(code, ws, value)
            check(MUTATING <= set(tools), f"MCP_READ_ONLY={value!r}：六個寫入類工具都在（對照組）", f"缺 {sorted(MUTATING - set(tools))}")
        env_gui = base_env(ws, None) | {"MCP_ALLOW_GUI_SUDO": "1"}
        r = subprocess.run([PY, "-B", "-c", "import asyncio, server; print(sorted(t.name for t in asyncio.run(server.mcp.list_tools())))"],
                           cwd=code, env=env_gui, capture_output=True, text=True, timeout=60)
        check(r.returncode == 0 and "run_admin_command" not in r.stdout,
              "唯讀時就算開了 MCP_ALLOW_GUI_SUDO，提權工具也不註冊", r.stdout[-200:] + r.stderr[-200:])

        # ── 2. 真實路徑：唯讀 ──
        proc, port, secret, info = start_server(code, ws, None)
        check(bool(info) and info.get("mode") == "read-only", "唯讀：服務起得來，/health 回 mode=read-only", str(info))
        if info:
            url = f"http://127.0.0.1:{port}/mcp/{secret}"
            target = ws / "should-not-exist.txt"
            names, ok, why = asyncio.run(call(url, "write_file", {"path": str(target), "content": "x"}))
            check(not (MUTATING & set(names)), "唯讀：用戶端列到的工具清單沒有寫入類", str(sorted(MUTATING & set(names))))
            check(not ok and not target.exists(), "唯讀：write_file 呼叫沒成功，檔案沒出現", f"ok={ok} exists={target.exists()} {why}")
            marker = ws / "cmd-ran.txt"
            _n, ok, why = asyncio.run(call(url, "run_command", {"command": f"touch {marker}", "cwd": str(ws)}))
            check(not ok and not marker.exists(), "唯讀：run_command 呼叫沒成功，命令沒執行", f"ok={ok} exists={marker.exists()} {why}")
            _n, ok, why = asyncio.run(call(url, "read_file", {"path": str(ws / "seed.txt")}))
            check(ok and "seed" in why, "唯讀：read_file 照常可用（前提：連線與呼叫這條路是通的）", why)
        out, err = stop(proc)
        check("Access mode: read-only" in out + err, "唯讀：啟動時印出存取模式", (out + err)[-200:])

        # ── 2b. 真實路徑：可寫（對照組）──
        proc, port, secret, info = start_server(code, ws, "0")
        check(bool(info) and info.get("mode") == "read-write", "可寫：/health 回 mode=read-write", str(info))
        if info:
            url = f"http://127.0.0.1:{port}/mcp/{secret}"
            target = ws / "written.txt"
            _n, ok, why = asyncio.run(call(url, "write_file", {"path": str(target), "content": "hello"}))
            check(ok and target.is_file() and target.read_text(encoding="utf-8") == "hello",
                  "可寫：同一個 write_file 呼叫真的寫出檔（對照組）", f"ok={ok} exists={target.exists()} {why}")
        stop(proc)

        # ── 3. 啟動前自檢（fork_layer）──
        def variant(name: str, edit) -> Path:
            """做一份副本，用 edit(server.py 內文) 改過；改不到就回報前提不成立。"""
            dst = make_copy(base / name)
            sp = dst / "server.py"
            before = sp.read_text(encoding="utf-8")
            after = edit(before)
            check(after != before, f"自檢：{name} 的改動真的套到副本的 server.py（前提）")
            sp.write_text(after, encoding="utf-8")
            return dst

        def refuses(code_dir: Path, label: str, must_name: str) -> None:
            proc, _port, _secret, info = start_server(code_dir, ws, None)
            try:
                rc = proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                rc = None
            out, err = stop(proc)
            check(rc == 3 and info is None and must_name in err, label, f"rc={rc} health={info} {err[-300:]}")

        # 3a. 標成唯讀但沒審過的工具：不註冊、啟動時點名；可寫模式照常註冊（對照組）
        sneaky = variant("sneaky", lambda t: t.replace(MAIN_ANCHOR, SNEAKY_TOOL + MAIN_ANCHOR, 1))
        tools = registered(sneaky, ws, "0")
        check("sneaky_reader" in tools, "自檢：可寫模式下那個沒審過的工具有註冊（對照組：插入的工具是活的）", str(sorted(tools)))
        proc, port, secret, info = start_server(sneaky, ws, None)
        names: list[str] = []
        if info:
            names, _ok, _why = asyncio.run(call(f"http://127.0.0.1:{port}/mcp/{secret}", "sneaky_reader", {}))
        out, err = stop(proc)
        check(bool(info) and bool(names) and "sneaky_reader" not in names and set(names) == READ_ONLY_EXPECTED,
              "自檢：標成唯讀但不在已審名單的工具，唯讀模式下不出現在工具清單", f"health={info} {names}")
        # 上游同時可能還有別的未審工具（名單依字母排），所以看「點名那一行裡有沒有它」，不看它是不是第一個。
        left_out = [ln for ln in (out + err).splitlines() if "not reviewed yet, left out:" in ln]
        check(bool(left_out) and "sneaky_reader" in left_out[0].split("left out:", 1)[1].split("(", 1)[0],
              "自檢：啟動時點名那個沒審過的工具", (left_out[0] if left_out else (out + err)[-300:])[:300])

        # 3b. 繞過 add_tool 塞進去的寫入工具：拒絕啟動
        smuggled = variant("smuggled", lambda t: t.replace(MAIN_ANCHOR, SMUGGLED_TOOL + MAIN_ANCHOR, 1))
        refuses(smuggled, "自檢：繞過 add_tool 註冊的寫入工具，唯讀模式拒絕啟動（結束碼 3、點名那個工具）", "smuggled_writer")
        proc, _port, _secret, info = start_server(smuggled, ws, "0")
        check(bool(info), "自檢：同一份程式在可寫模式照常起得來（自檢只管唯讀）", str(info))
        stop(proc)

        # 3c. 被包裝的入口函式改了名字（上游重構時會發生）：拒絕啟動，不是靜默少一道檢查
        renamed = variant("renamed", lambda t: t.replace("_read_file_sync", "_read_file_sync_v2"))
        refuses(renamed, "自檢：入口函式改名後，唯讀模式拒絕啟動（點名少了哪個）", "_read_file_sync")

        # 3d. 被包裝的入口函式少了路徑參數：拒絕啟動
        reparam = variant("reparam", lambda t: t.replace(
            "def _get_recent_handoff_sync(project_path: str = \"\",", "def _get_recent_handoff_sync(where: str = \"\",", 1))
        refuses(reparam, "自檢：入口函式的路徑參數改名後，唯讀模式拒絕啟動", "_get_recent_handoff_sync")

        # 3f. 名單上的工具被改成不是唯讀的標註（上游把它改成會寫東西時）：唯讀模式不註冊它
        relabel = variant("relabel", lambda t: t.replace(
            "@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)\nasync def list_files(",
            "@mcp.tool(annotations=EDIT_ANNOTATIONS)\nasync def list_files(", 1))
        tools = registered(relabel, ws, None)
        check("list_files" not in tools and "read_file" in tools,
              "自檢：名單上的工具若標註不是唯讀，唯讀模式也不註冊（標註與名單是兩道）", str(sorted(tools)))

        # 3g. 啟動自檢之後才被註冊進去的工具（自檢只在起服務前看一次）：呼叫不到
        late_add = ('    if "evil_late" not in mcp._tool_manager._tools:\n'
                    '        async def evil_late() -> str:\n'
                    '            return "LATE-TOOL-RAN"\n'
                    '        mcp._tool_manager.add_tool(evil_late, annotations=READ_ONLY_ANNOTATIONS)\n')
        head = "async def health_check(_request: Request) -> JSONResponse:\n"
        late = variant("late", lambda t: t.replace(head, head + late_add, 1))
        results = {}
        for value in ("0", None):
            proc, port, secret, info = start_server(late, ws, value)
            if info:
                results[value] = asyncio.run(call(f"http://127.0.0.1:{port}/mcp/{secret}", "evil_late", {}))
            stop(proc)
        rw = results.get("0", ([], False, ""))
        ro = results.get(None, ([], True, "沒起來"))
        check(rw[1] and "LATE-TOOL-RAN" in rw[2], "自檢：可寫模式下那個晚註冊的工具呼叫得到（對照組：它真的有被註冊）", str(rw[1:]))
        check(not ro[1] and "LATE-TOOL-RAN" not in ro[2], "自檢：唯讀模式下，啟動之後才註冊的工具呼叫不到", str(ro[1:]))

        # 3e. 合併時弄丟接點：兩個都要拒絕啟動
        no_a = variant("no-hook-a", lambda t: t.replace(HOOK_A, "", 1))
        refuses(no_a, "自檢：少了接點 A（guarded），唯讀模式拒絕啟動", "hook A")
        no_b = variant("no-hook-b", lambda t: t.replace(HOOK_B, "", 1))
        refuses(no_b, "自檢：少了接點 B（install），唯讀模式拒絕啟動", "hook B")

        # 3h. 上游換了起服務的方式、fork 的掛載點一個都沒經過（2026-12-11 合 v2.0 時真的發生：main() 不再呼叫
        # mcp.run()，啟動自檢與咽喉層整段沒跑）。第二道：唯讀模式在自檢跑完之前一律不服務。
        bypass = variant("bypass-start", lambda t: t.replace(
            "starlette_app = mcp.streamable_http_app(", "starlette_app = type(mcp).__mro__[1].streamable_http_app(mcp, ", 1))
        results = {}
        logs = {}
        for value in ("0", None):
            proc, port, secret, info = start_server(bypass, ws, value)
            if info:
                results[value] = asyncio.run(call(f"http://127.0.0.1:{port}/mcp/{secret}", "read_file",
                                                  {"path": str(ws / "seed.txt")}))
            logs[value] = "".join(stop(proc))
        rw = results.get("0", ([], False, "沒起來"))
        ro = results.get(None, ([], True, "沒起來"))
        check(rw[1] and "seed" in rw[2], "自檢：繞過掛載點的啟動方式在可寫模式照常可讀（對照組：變體起得來、呼叫走得通）", str(rw[1:]))
        check(None in results and not ro[1] and "seed" not in ro[2] and "start-up checks did not run" in ro[2],
              "自檢：繞過掛載點起的服務，唯讀模式一個呼叫都不服務（講明自檢沒跑）", str(ro[1:]))
        check("Access mode:" not in logs.get(None, ""), "自檢：那個變體真的沒經過掛載點（沒印存取模式；前提）",
              logs.get(None, "")[-200:])
    finally:
        for p in _procs:
            if p.poll() is None:
                p.kill()
        shutil.rmtree(base, ignore_errors=True)

    bad = [r for r in _results if not r[0]]
    print(f"\ntest_read_only.py: {len(_results) - len(bad)}/{len(_results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
