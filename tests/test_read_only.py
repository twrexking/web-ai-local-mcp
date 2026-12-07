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
MUTATING = {"write_file", "edit_file", "run_command", "start_background_command", "stop_background_job", "save_project_memory"}
READING = {"list_files", "read_file", "search_files", "list_skills", "read_skill"}

_results: list[tuple[bool, str, str]] = []
_procs: list[subprocess.Popen] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append((bool(ok), label, detail))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


def base_env(workspace: Path, read_only: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_") and k != "LOCAL_MCP_WORKSPACE"}
    env["LOCAL_MCP_WORKSPACE"] = str(workspace)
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

        # ── 3. 啟動前自檢 ──
        leak = make_copy(base / "leak")
        sp = leak / "server.py"
        text = sp.read_text(encoding="utf-8")
        old, new = "@_mutating_tool(annotations=EDIT_ANNOTATIONS)", "@mcp.tool(annotations=EDIT_ANNOTATIONS)"
        check(old in text, "自檢：副本裡找得到要改回去的註冊寫法（前提）")
        sp.write_text(text.replace(old, new, 1), encoding="utf-8")
        proc, _port, _secret, info = start_server(leak, ws, None)
        try:
            rc = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            rc = None
        out, err = stop(proc)
        check(rc == 3 and info is None and "write_file" in err,
              "自檢：寫入工具被直接註冊時，唯讀模式拒絕啟動（結束碼 3、點名那個工具）", f"rc={rc} health={info} {err[-200:]}")
        proc, _port, _secret, info = start_server(leak, ws, "0")
        check(bool(info), "自檢：同一份程式在可寫模式照常起得來（自檢只管唯讀）", str(info))
        stop(proc)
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
