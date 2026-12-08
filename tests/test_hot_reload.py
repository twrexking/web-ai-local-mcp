#!/usr/bin/env python3
"""熱重啟時重新讀取 .env。fork 新增，2026-12-08。

跑法：.venv/bin/python tests/test_hot_reload.py        結束碼 0＝全過、1＝有紅
A/B ：SERVER_DIR=<另一棵原始碼目錄> 拿別的版本跑（沒有這個功能的版本，「重啟後新設定生效」那幾格要紅）。

上游的熱重啟（監控頁按鈕，POST /activity/restart）原地重新執行服務、隧道不斷，但 .env 是 start.sh 讀進來
變成環境變數的，重新執行的行程只會沿用舊的。fork 讓它套用目前的 .env。這支驗：

  1. 起一個真的服務（唯讀、有讀取範圍），一路改 .env、按重啟，每一步看：要不要先確認、實例有沒有換、
     新設定是不是真的生效（讀得到新的、讀不到舊的）、從 .env 刪掉的設定有沒有收回。
  2. 重啟之後咽喉層還在：放一個只有咽喉層擋得住的金絲雀（家目錄裡的 skill，入口檢查管不到），
     不限範圍時讀得到（對照組），有範圍時讀不到。
  3. 不能用熱重啟套用的變更（埠、密鑰、工作區不存在）回 400、服務不動。
  4. 不是直接來自本機的請求回 403，而且回應裡沒有任何設定內容。
  5. 重啟失敗時環境變數還原；咽喉層只放行「一模一樣的命令列重新執行自己」。
  6. fork_layer 解析 .env 的方式跟 start.sh 的載入段一致（同一份刁鑽的檔，兩邊實跑比對）。

驗不到的：監控頁在瀏覽器裡跳確認框的樣子（前端是上游的，這裡只對它讀的回應欄位）；Gemini 連接器在
服務重啟之後的行為；start.sh 起的服務（這裡直接起 server.py，用環境變數模擬 start.sh 載入的結果）。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_local_only as lo  # noqa: E402  共用：直接開 socket 的請求、乾淨的 POST 標頭、/health
import test_read_only as base  # noqa: E402

PY = sys.executable
check = base.check
SRC = base.SRC
DENY = "安全攔截"
SKILL_CANARY = "SKILL-CANARY-7f3a"


class Bridge:
    """一個受測服務，連同它的 .env。起服務時把 .env 的內容也放進環境變數，模擬 start.sh 載入之後的樣子。"""

    def __init__(self, root: Path, name: str = "code") -> None:
        self.code = base.make_copy(root / name)
        self.home = root / "home"
        self.ws = root / "ws"
        self.out_a = root / "outA"
        self.out_b = root / "outB"
        for d in (self.home, self.ws, self.out_a, self.out_b):
            d.mkdir(parents=True, exist_ok=True)
        (self.ws / "in.txt").write_text("INSIDE\n", encoding="utf-8")
        (self.out_a / "a.txt").write_text("CANARY-A\n", encoding="utf-8")
        (self.out_b / "b.txt").write_text("CANARY-B\n", encoding="utf-8")
        skill = self.home / ".claude" / "skills" / "hidden"
        skill.mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").write_text(f"---\nname: hidden\ndescription: {SKILL_CANARY}\n---\nbody\n", encoding="utf-8")
        self.env_file = self.code / ".env"
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.secret = ""

    def write_env(self, **values: str) -> None:
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")

    def start(self, **values: str) -> None:
        self.write_env(**values)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("MCP_", "LOCAL_MCP_", "GEMINI_MCP_", "WEB_AI_LOCAL_MCP_"))}
        env.update(HOME=str(self.home), NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
                   PYTHONDONTWRITEBYTECODE="1")
        env.update(values)
        self.secret = subprocess.run([PY, "-B", "server.py", "--print-secret"], cwd=self.code, env=env,
                                     capture_output=True, text=True, timeout=60).stdout.strip()
        self.port = base.free_port()
        with open(self.code / "server.out", "w", encoding="utf-8") as fh:
            self.proc = subprocess.Popen([PY, "-B", "server.py", "--host", "127.0.0.1", "--port", str(self.port)],
                                         cwd=self.code, env=env, stdout=fh, stderr=subprocess.STDOUT)
        base._procs.append(self.proc)
        for _ in range(80):
            if self.proc.poll() is not None or self.health():
                break
            time.sleep(0.25)

    def health(self) -> dict:
        return lo.health(self.port)

    def log(self) -> str:
        return (self.code / "server.out").read_text(encoding="utf-8", errors="replace")

    def restart(self, force: bool = False, headers: dict[str, str] | None = None) -> tuple[int, dict, bool]:
        """按一次重啟。回 (狀態碼, 回應, 實例有沒有換)。回 200 時等到新實例起來。"""
        before = self.health().get("boot_id")
        status, text = lo.request(self.port, "POST", "/activity/restart",
                                  lo.clean_post_headers(self.port) | (headers or {}), json.dumps({"force": force}))
        try:
            body = json.loads(text)
        except ValueError:
            body = {"raw": text}
        after = before
        deadline = time.time() + (20 if status == 200 else 1.5)
        while time.time() < deadline:
            time.sleep(0.25)
            after = self.health().get("boot_id", after)
            if status == 200 and after != before:
                break
        return status, body if isinstance(body, dict) else {"raw": text}, after != before

    def call(self, tool: str, args: dict) -> tuple[list[str], str]:
        """回 (工具名清單, 回覆全文)。每次開新連線：服務重啟之後舊連線不能用。"""
        from mcp import Client

        async def go() -> tuple[list[str], str]:
            async with Client(f"http://127.0.0.1:{self.port}/mcp/{self.secret}") as client:
                names = sorted(t.name for t in (await client.list_tools()).tools)
                try:
                    res = await asyncio.wait_for(client.call_tool(tool, args), timeout=40)
                    return names, " ".join(getattr(c, "text", "") or "" for c in (res.content or []))
                except Exception as exc:  # noqa: BLE001
                    return names, f"<例外 {type(exc).__name__}: {str(exc)[:160]}>"

        try:
            return asyncio.run(asyncio.wait_for(go(), timeout=60))
        except Exception as exc:  # noqa: BLE001
            return [], f"<連不上 {type(exc).__name__}: {str(exc)[:160]}>"

    def reads(self, path: Path) -> str:
        return self.call("read_file", {"path": str(path)})[1]

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                pass


def journey(root: Path) -> None:
    b = Bridge(root)
    ws, a, bb = str(b.ws), b.out_a, b.out_b
    b.start(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(a))
    info = b.health()
    check(info.get("mode") == "read-only" and info.get("read_roots") == 2, "前提：唯讀、兩個根的服務起得來", str(info))
    check("CANARY-A" in b.reads(a / "a.txt") and DENY in b.reads(bb / "b.txt"),
          "前提：列為根的讀得到、沒列的被拒", b.reads(bb / "b.txt")[:80])

    # ── .env 沒變：直接重啟，唯讀模式下也真的換實例 ──
    status, body, swapped = b.restart()
    check(status == 200 and swapped and b.proc.poll() is None,
          "沒改 .env：不用確認，唯讀模式下熱重啟真的換了一個實例", f"{status} {body} swapped={swapped}")
    skills = b.call("list_skills", {"query": "hidden"})[1]
    check(DENY in b.reads(bb / "b.txt") and SKILL_CANARY not in skills and b.log().count("Read allowlist (2 roots)") == 2,
          "重啟之後讀取範圍與咽喉層都還在（家目錄的 skill 讀不到、啟動訊息印了第二次）", skills[:120])

    # ── 改讀取範圍：先確認，確認後生效 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(bb))
    status, body, swapped = b.restart()
    msg = str(body.get("message", ""))
    check(status == 409 and body.get("has_running_jobs") is True and not swapped,
          "改了 .env：不帶 force 回 409（監控頁會跳確認框），服務沒有重啟", f"{status} {body} swapped={swapped}")
    check("可讀範圍" in msg and "2 個根" in msg and "變寬" in msg and str(bb) in msg,
          "確認文字講明會變成什麼，新增的範圍有點名", msg)
    check(DENY in b.reads(bb / "b.txt") and "CANARY-A" in b.reads(a / "a.txt"), "還沒確認之前，舊設定原樣生效")
    status, body, swapped = b.restart(force=True)
    info = b.health()
    check(status == 200 and swapped and info.get("mode") == "read-only" and info.get("read_roots") == 2,
          "確認之後重啟：實例換了、仍是唯讀、兩個根", f"{status} {body} {info}")
    check("CANARY-B" in b.reads(bb / "b.txt") and DENY in b.reads(a / "a.txt"),
          "新的根讀得到、換掉的舊根被拒（.env 的新值真的生效）", b.reads(a / "a.txt")[:80])
    events = (b.code / "activity.jsonl").read_text(encoding="utf-8", errors="replace") if (b.code / "activity.jsonl").exists() else ""
    check("已重新讀取 .env" in events and "唯讀" in events, "重啟後留一筆活動紀錄，寫明新的模式與範圍（終端機看得到）", events[-200:])

    # ── 從 .env 刪掉一行：範圍收回 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws)
    status, body, _ = b.restart()
    check(status == 409 and "變寬" not in str(body.get("message", "")) and "1 個根" in str(body.get("message", "")),
          "刪掉 MCP_READ_ROOTS 那一行：要確認，文字沒有「變寬」", str(body))
    status, body, swapped = b.restart(force=True)
    info = b.health()
    check(swapped and info.get("read_roots") == 1 and DENY in b.reads(bb / "b.txt"),
          "刪掉的設定真的收回：只剩工作區，原本的根讀不到了", f"{info} {b.reads(bb / 'b.txt')[:80]}")

    # ── 不能用熱重啟套用的變更 ──
    def blocked(label: str, must: str) -> None:
        status, body, swapped = b.restart(force=True)
        text = str(body.get("message", ""))
        check(status == 400 and not swapped and must in text and "start.sh" in text and b.proc.poll() is None,
              f"{label}：回 400、請重跑 start.sh、服務沒動", f"{status} {body} swapped={swapped}")

    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_PORT="1")
    blocked("改了 MCP_PORT", "MCP_PORT")
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_SECRET="A" * 32)
    blocked("改了 MCP_SECRET", "密鑰")
    b.write_env(LOCAL_MCP_WORKSPACE=str(root / "no-such-dir"))
    blocked("工作區指到不存在的目錄", "工作區")
    b.write_env(LOCAL_MCP_WORKSPACE=ws)
    secret_file = b.code / ".mcp_secret"
    kept = secret_file.read_bytes()
    secret_file.write_bytes(b"B" * 32)
    blocked("密鑰檔被換過", "密鑰")
    secret_file.write_bytes(kept)
    status, body, swapped = b.restart()
    check(status == 200 and swapped, "把那些都改回來之後：沒有變更，直接重啟得了（擋的是變更，不是之後永遠不能用）", f"{status} {body}")

    # ── 不是直接來自本機的請求：403，什麼都問不到 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(a))
    status, text = lo.request(b.port, "POST", "/activity/restart",
                              lo.clean_post_headers(b.port) | {"Cf-Ray": "abc"}, json.dumps({"force": True}))
    boot = b.health().get("boot_id")
    time.sleep(1.0)
    check(status == 403 and "MCP_" not in text and str(a) not in text and ws not in text and "可讀範圍" not in text
          and b.health().get("boot_id") == boot,
          "帶代理標頭的重啟請求：403，回應裡沒有任何設定內容，服務沒動", f"{status} {text[:120]}")

    status, text = lo.request(b.port, "POST", "/activity/restart",
                              lo.clean_post_headers(b.port) | {"X-Real-Ip": "203.0.113.9"}, json.dumps({"force": False}))
    check(status == 403 and "MCP_" not in text and str(a) not in text and ws not in text and "可讀範圍" not in text,
          "帶代理標頭、不帶 force（本機請求在這裡會拿到設定摘要）：一樣 403、沒有摘要", f"{status} {text[:120]}")

    # ── .env 連工作區那一行都拿掉：照 start.sh 的規則退回家目錄，要警告（只看確認文字，不真的套用）──
    b.write_env()
    status, body, swapped = b.restart()
    msg = str(body.get("message", ""))
    check(status == 409 and not swapped and str(Path(os.path.realpath(b.home))) in msg and "家目錄" in msg,
          ".env 沒有工作區那一行：確認文字講明工作區變成家目錄，並警告範圍涵蓋整個家目錄", msg)

    # ── 讀取範圍改成不限制：有警告；也是咽喉層那個金絲雀的對照組 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS="*")
    status, body, _ = b.restart()
    check(status == 409 and "不限制" in str(body.get("message", "")) and "變寬" in str(body.get("message", "")),
          "改成 MCP_READ_ROOTS=*：確認文字警告範圍變成不限制", str(body))
    status, body, swapped = b.restart(force=True)
    skills = b.call("list_skills", {"query": "hidden"})[1]
    check(swapped and b.health().get("read_roots") == "unrestricted" and SKILL_CANARY in skills,
          "對照組：不限制之後，家目錄那個 skill 讀得到（金絲雀是活的）", f"{b.health()} {skills[:120]}")

    # ── 唯讀切可寫、再切回來 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ONLY="0")
    status, body, _ = b.restart()
    check(status == 409 and "可寫" in str(body.get("message", "")) and "變寬" in str(body.get("message", "")),
          "唯讀改可寫：要確認，文字講明會多出寫入類工具", str(body))
    status, body, swapped = b.restart(force=True)
    names, _ = b.call("read_file", {"path": str(b.ws / "in.txt")})
    check(swapped and b.health().get("mode") == "read-write" and "write_file" in names,
          "確認之後：可寫模式，寫入類工具出現了", f"{b.health()} {names}")
    b.write_env(LOCAL_MCP_WORKSPACE=ws)
    status, body, _ = b.restart()
    check(status == 409 and "唯讀" in str(body.get("message", "")), "可寫改回唯讀：一樣先確認", str(body))
    status, body, swapped = b.restart(force=True)
    names, _ = b.call("read_file", {"path": str(b.ws / "in.txt")})
    skills = b.call("list_skills", {"query": "hidden"})[1]
    info = b.health()
    check(swapped and info.get("mode") == "read-only" and info.get("read_roots") == 1 and "write_file" not in names
          and len(names) == 9 and SKILL_CANARY not in skills and DENY in b.reads(a / "a.txt"),
          "切回唯讀：九個工具、只剩工作區、咽喉層重新裝上（那個 skill 又讀不到了）", f"{info} {names} {skills[:80]}")

    # ── 唯讀模式下，.env 裡的視覺命令重啟後照樣不執行 ──
    marker = root / "vision-ran.txt"
    script = root / "fake-vision"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\necho VISION-OUT\n", encoding="utf-8")
    script.chmod(0o755)
    (b.ws / "pic.png").write_bytes(lo.png(8, 8))
    b.write_env(LOCAL_MCP_WORKSPACE=ws, LOCAL_MCP_VISION_CMD=f"{script} {{image}}")
    status, body, swapped = b.restart(force=True)
    _, text = b.call("read_image", {"path": str(b.ws / "pic.png")})
    check(swapped and not marker.exists() and "VISION-OUT" not in text,
          "唯讀模式：.env 新加的視覺命令，重啟後 read_image 不會執行它", f"{status} ran={marker.exists()} {text[:100]}")
    b.stop()


def restart_function_renamed(root: Path) -> None:
    """上游把重啟函式改名時 fork 包不到它：按鈕要講明接不上，不能回「正在重啟」卻沿用舊設定。"""
    b = Bridge(root, "code-renamed")
    sp = b.code / "server.py"
    text = sp.read_text(encoding="utf-8")
    check(text.count("_perform_hot_restart") >= 2, "函式改名：副本裡找得到那個函式（前提）")
    sp.write_text(text.replace("_perform_hot_restart", "_perform_hot_restart_v2"), encoding="utf-8")
    b.start(LOCAL_MCP_WORKSPACE=str(b.ws))
    b.write_env(LOCAL_MCP_WORKSPACE=str(b.ws), MCP_READ_ROOTS=str(b.out_a))
    status, body, swapped = b.restart(force=True)
    check(status == 400 and not swapped and "start.sh" in str(body.get("message", "")) and b.health().get("read_roots") == 1,
          "函式改名：按重啟回 400、請重跑 start.sh，服務沒動、設定沒被偷換", f"{status} {body} {b.health()}")
    b.stop()


def env_restored_when_exec_fails(root: Path) -> None:
    """重啟函式在執行前一刻換上新環境；exec 沒成功就換回來。這裡把 os.execv 換成會失敗的，直接呼叫它。"""
    code = base.make_copy(root / "code-unit")
    ws = root / "ws-unit"
    ws.mkdir()
    prog = (
        "import json, os, sys, server, fork_layer\n"
        "seen = {}\n"
        "def fake(path, argv):\n"
        "    seen['at_exec'] = os.environ.get('PROBE_KEY'); seen['gone'] = 'OLD_ONLY' not in os.environ\n"
        "    raise OSError('exec refused for the test')\n"
        "os.execv = fake\n"
        "os.environ['OLD_ONLY'] = 'x'\n"
        "new = dict(os.environ); new.pop('OLD_ONLY'); new['PROBE_KEY'] = 'new-value'\n"
        "fork_layer._pending_env = new\n"
        "server._perform_hot_restart()\n"
        "print(json.dumps({'at_exec': seen.get('at_exec'), 'gone_at_exec': seen.get('gone'),\n"
        "  'after': os.environ.get('PROBE_KEY'), 'old_back': os.environ.get('OLD_ONLY'), 'pending': fork_layer._pending_env}))\n"
    )
    r = subprocess.run([PY, "-B", "-c", prog], cwd=code, env=base.base_env(ws, None), capture_output=True, text=True, timeout=60)
    try:
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        got = {"error": r.stderr[-300:]}
    check(got.get("at_exec") == "new-value" and got.get("gone_at_exec") is True,
          "重啟函式：執行的那一刻環境是新的（新增的鍵在、拿掉的鍵不在）", str(got))
    check(got.get("after") is None and got.get("old_back") == "x" and got.get("pending") is None,
          "重啟函式：exec 沒成功時環境換回原樣，待套用的那份也清掉", str(got))


GUARD_EXEC = r'''
import os, sys, threading
import read_guard
# 啟動時的命令列（第一項就是執行檔），跟 fork_layer 傳給咽喉層的形狀一樣
allowed = ("/bin/echo", "ALLOWED-EXEC")
read_guard.install(lambda p: False, os.getcwd(), restart_argv=allowed)
mode = sys.argv[1]
def attempt():
    try:
        if mode == "same":
            os.execv(allowed[0], list(allowed))
        elif mode == "other-arg":
            os.execv("/bin/echo", ["/bin/echo", "SOMETHING-ELSE"])
        elif mode == "other-exe":
            os.execv("/bin/cat", list(allowed))
        elif mode == "in-request":
            with read_guard.request_scope():
                os.execv(allowed[0], list(allowed))
    except PermissionError:
        print("DENIED", flush=True)
t = threading.Thread(target=attempt); t.start(); t.join()
'''


def guard_exec_unit(root: Path) -> None:
    code = base.make_copy(root / "code-guard")
    want = {"same": "ALLOWED-EXEC", "other-arg": "DENIED", "other-exe": "DENIED", "in-request": "DENIED"}
    labels = {"same": "一模一樣的命令列 → 放行", "other-arg": "參數不同 → 擋", "other-exe": "執行檔不同（參數照抄）→ 擋",
              "in-request": "一模一樣、但在請求範圍內 → 擋"}
    for mode, expected in want.items():
        r = subprocess.run([PY, "-B", "-c", GUARD_EXEC, mode], cwd=code, capture_output=True, text=True, timeout=30)
        check(r.stdout.strip() == expected, f"咽喉單元：非主執行緒 exec，{labels[mode]}", f"{r.stdout.strip()!r} {r.stderr[-160:]}")


TRICKY_ENV = (
    b"# comment\n"
    b"A=1\n"
    b'B="quoted value"\n'
    b"C='single'\n"
    b"D=has=equals\n"
    b"E=\n"
    b'F="unbalanced\n'
    b"G='mixed\"\n"
    b" H=leading_space\n"
    b"export I=1\n"
    b"J=trailing space \n"
    b"K=\xe4\xb8\xad\xe6\x96\x87\xe5\x80\xbc\n"
    b"A=2\n"
    b'L="a"b"\n'
    b'M=""\n'
    b"N='\n"
    b"9BAD=1\n"
    b"O=x  # not a comment\n"
    b"P=crlf\r\n"
    b"#Q=commented\n"
    b"\n"
    b"S_T=under_score\n"
    b"R=last"
)


def parser_matches_start_sh(root: Path) -> None:
    env_file = root / "tricky.env"
    env_file.write_bytes(TRICKY_ENV)
    lines = (SRC / "start.sh").read_text(encoding="utf-8").splitlines()
    try:
        first = next(i for i, l in enumerate(lines) if l.startswith('if [ -f "$ENV_FILE" ]; then'))
        last = next(i for i in range(first, len(lines)) if lines[i] == "fi")
    except StopIteration:
        check(False, "解析器對帳：start.sh 裡找得到載入 .env 的那一段（前提）")
        return
    segment = "\n".join(lines[first:last + 1])
    # 載入前後各倒一次環境，只比載入這一段造成的差（bash 自己帶的 PATH、SHLVL 這些兩邊都有，不算）
    script = f'ENV_FILE="$1"\n/usr/bin/env -0\nprintf "\\0==SPLIT==\\0"\n{segment}\n/usr/bin/env -0\n'
    r = subprocess.run(["/usr/bin/env", "-i", "/bin/bash", "-c", script, "bash", str(env_file)], capture_output=True, timeout=30)

    def as_env(blob: bytes) -> dict[str, str]:
        out = {}
        for item in blob.split(b"\0"):
            if b"=" in item:
                k, v = item.split(b"=", 1)
                out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
        return out

    before_blob, _, after_blob = r.stdout.partition(b"\0==SPLIT==\0")
    before_env, after_env = as_env(before_blob), as_env(after_blob)
    shell_env = {k: v for k, v in after_env.items() if before_env.get(k) != v and k != "_"}
    prog = "import json, sys, fork_layer; print(json.dumps(fork_layer.parse_env_file(sys.argv[1])))"
    p = subprocess.run([PY, "-B", "-c", prog, str(env_file)], cwd=SRC, env=base.base_env(root, None), capture_output=True, text=True, timeout=60)
    try:
        py_env = json.loads(p.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        py_env = {"error": p.stderr[-300:]}
    check(len(shell_env) >= 14 and shell_env.get("A") == "2" and shell_env.get("L") == 'a"b' and "I" not in shell_env,
          "解析器對帳：start.sh 那一段實跑有結果，幾個已知答案對（前提）", str(shell_env))
    diff = {k: (shell_env.get(k), py_env.get(k)) for k in set(shell_env) | set(py_env) if shell_env.get(k) != py_env.get(k)}
    check(not diff, "解析器對帳：fork_layer 解析 .env 的結果跟 start.sh 的載入段逐鍵相同", str(diff))


def main() -> int:
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-hotreload-")))
    print(f"受測原始碼：{SRC}", flush=True)
    try:
        parser_matches_start_sh(root)
        guard_exec_unit(root)
        env_restored_when_exec_fails(root)
        journey(root)
        restart_function_renamed(root)
    finally:
        for p in base._procs:
            if p.poll() is None:
                p.kill()
        shutil.rmtree(root, ignore_errors=True)
    bad = [r for r in base._results if not r[0]]
    print(f"\ntest_hot_reload.py: {len(base._results) - len(bad)}/{len(base._results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
