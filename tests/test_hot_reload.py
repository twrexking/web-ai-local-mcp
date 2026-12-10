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
    check(info.get("unreviewed_tools") == 0 and info.get("ignored_roots") == 0,
          "對照：沒有未審的新工具、沒有被忽略的根時，/health 那兩個數目是 0", str(info))
    check("CANARY-A" in b.reads(a / "a.txt") and DENY in b.reads(bb / "b.txt"),
          "前提：列為根的讀得到、沒列的被拒", b.reads(bb / "b.txt")[:80])

    # ── .env 沒變：直接重啟，唯讀模式下也真的換實例 ──
    status, body, swapped = b.restart()
    check(status == 200 and swapped and b.proc.poll() is None,
          "沒改 .env：不用確認，唯讀模式下熱重啟真的換了一個實例", f"{status} {body} swapped={swapped}")
    skills = b.call("skills", {"query": "hidden"})[1]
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

    # ── 確認綁在伺服器端：沒回過 409 的那一份，帶 force 也不套用 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(a))
    status, body, swapped = b.restart(force=True)
    check(status == 409 and not swapped and b.health().get("read_roots") == 1 and str(a) in str(body.get("message", "")),
          "沒看過確認文字就直接帶 force：照樣回 409、不套用", f"{status} {body} swapped={swapped}")
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS="*")
    status, body, swapped = b.restart(force=True)
    check(status == 409 and not swapped and "不限制" in str(body.get("message", "")) and b.health().get("read_roots") == 1,
          "確認框開著時 .env 又被改成別的：帶 force 再回一次 409，文字是新的那一份，沒有套用", f"{status} {body} swapped={swapped}")
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(a))
    status, body, swapped = b.restart(force=True)
    check(status == 409 and not swapped, "改回前一份：伺服器記得的是最後回的那一份，還是要再確認", f"{status} {body}")
    status, body, swapped = b.restart(force=True)
    check(status == 200 and swapped and b.health().get("read_roots") == 2 and "CANARY-A" in b.reads(a / "a.txt"),
          "跟剛剛回 409 的是同一份：帶 force 套用", f"{status} {body} {b.health()}")

    # ── 只改了模式、工作區、讀取範圍以外的設定：一樣要確認，文字列出鍵名 ──
    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(a), MCP_TERMINAL_LOG_ALL="1")
    status, body, swapped = b.restart()
    msg = str(body.get("message", ""))
    check(status == 409 and not swapped and "MCP_TERMINAL_LOG_ALL" in msg and "變寬" not in msg,
          "只改其他設定：回 409，文字列出改了哪個鍵，沒有「變寬」", f"{status} {body}")

    b.write_env(LOCAL_MCP_WORKSPACE=ws, MCP_READ_ROOTS=str(a), MCP_TERMINAL_LOG_ALL="0")
    status, body2, swapped = b.restart(force=True)
    check(status == 409 and not swapped and body2.get("message") == body.get("message"),
          "確認文字一模一樣、但值不同的另一份 .env：帶 force 不套用，再確認一次（確認綁的是整份設定，不是那段文字）", f"{status} {body2}")

    # ── 不能用熱重啟套用的變更 ──
    def blocked(label: str, must: str) -> None:
        status, body, swapped = b.restart(force=True)
        text = str(body.get("message", ""))
        check(status == 400 and not swapped and must in text and "start.sh" in text and b.proc.poll() is None,
              f"{label}：回 400、請重跑 start.sh、服務沒動", f"{status} {body} swapped={swapped}")

    b.env_file.write_bytes(f"LOCAL_MCP_WORKSPACE={ws}\nMCP_READ_ROOTS={a}\nODD=a".encode() + b"\x00b\n")
    blocked(".env 裡有 NUL 位元組", ".env")
    b.env_file.write_bytes(f"LOCAL_MCP_WORKSPACE={ws}\nMCP_READ_ROOTS={a}\nODD=".encode() + b"\xff\xfeZ\n")
    blocked(".env 不是 UTF-8", ".env")
    b.write_env(LOCAL_MCP_WORKSPACE=ws)
    status, body, swapped = b.restart()
    check(status == 409 and not swapped, "把 .env 改正之後：按鈕恢復正常（先確認），沒有卡在「已在重啟中」", f"{status} {body}")
    status, body, swapped = b.restart(force=True)
    check(status == 200 and swapped and b.health().get("read_roots") == 1, "改正後確認：真的換了實例、新設定生效", f"{status} {body} {b.health()}")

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
    skills = b.call("skills", {"query": "hidden"})[1]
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
    skills = b.call("skills", {"query": "hidden"})[1]
    info = b.health()
    check(swapped and info.get("mode") == "read-only" and info.get("read_roots") == 1 and "write_file" not in names
          and set(names) == base.READ_ONLY_EXPECTED and SKILL_CANARY not in skills and DENY in b.reads(a / "a.txt"),
          "切回唯讀：已審的唯讀工具、只剩工作區、咽喉層重新裝上（那個 skill 又讀不到了）", f"{info} {names} {skills[:80]}")

    # ── 唯讀模式下，.env 裡的視覺命令重啟後照樣不執行 ──
    marker = root / "vision-ran.txt"
    script = root / "fake-vision"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\necho VISION-OUT\n", encoding="utf-8")
    script.chmod(0o755)
    (b.ws / "pic.png").write_bytes(lo.png(8, 8))
    b.write_env(LOCAL_MCP_WORKSPACE=ws, LOCAL_MCP_VISION_CMD=f"{script} {{image}}")
    status, body, swapped = b.restart()
    _, text = b.call("read_image", {"path": str(b.ws / "pic.png")})
    check(status == 200 and swapped and not marker.exists() and "VISION-OUT" not in text,
          "唯讀模式：.env 新加的視覺命令不算變更（不必確認），重啟後 read_image 不會執行它", f"{status} {body} ran={marker.exists()} {text[:100]}")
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


def fork_modules_checked_and_health_counts(root: Path) -> None:
    """上游重啟前的語法檢查只列它自己的模組。fork 的兩支改壞了也要擋下來：不擋的話新行程一匯入就死，隧道還指著它。
    同一個服務順便驗 /health 的兩個數目（start.sh 啟動畫面靠它提醒）。"""
    b = Bridge(root, "code-extra")
    sp = b.code / "server.py"
    text = sp.read_text(encoding="utf-8")
    hook_b = "fork_layer.install(globals())"
    check(text.count(hook_b) == 1 and "READ_ONLY_ANNOTATIONS" in text, "新工具：副本裡找得到接點與唯讀標註（前提）")
    sp.write_text(text.replace(hook_b, "@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)\nasync def brand_new_reader() -> str:\n"
                               '    """A tool upstream added later."""\n    return "x"\n\n\n' + hook_b), encoding="utf-8")
    b.start(LOCAL_MCP_WORKSPACE=str(b.ws), MCP_READ_ROOTS=f"relative/dir:{b.out_a}:another/relative")
    info = b.health()
    check(info.get("mode") == "read-only" and info.get("read_roots") == 2, "新工具：服務起得來（前提）", str(info) + b.log()[-300:])
    check(info.get("unreviewed_tools") == 1 and "brand_new_reader" in b.log(),
          "/health：還沒審過的唯讀新工具有 1 個（名字只印在服務紀錄）", str(info))
    check(info.get("ignored_roots") == 2, "/health：被忽略的相對路徑有 2 項", str(info))
    check("brand_new_reader" not in json.dumps(info) and "relative" not in json.dumps(info), "/health：只回數目，不回工具名與路徑", str(info))

    for name in ("read_guard.py", "fork_layer.py"):
        target = b.code / name
        good = target.read_bytes()
        target.write_bytes(good + b"\n\ndef broken(:\n    pass\n")
        status, body, swapped = b.restart(force=True)
        msg = str(body.get("message", ""))
        check(status == 400 and body.get("error") == "syntax_error" and name in msg and "行" in msg and not swapped
              and b.proc.poll() is None and b.health().get("read_roots") == 2,
              f"語法檢查：{name} 改壞了，按重啟回 400 並點名檔案與行號，服務沒動", f"{status} {body} swapped={swapped}")
        target.write_bytes(good)
    status, body, swapped = b.restart(force=True)
    check(status == 200 and swapped and b.health().get("read_roots") == 2, "語法檢查：改回來之後重啟得了（擋的是壞掉的檔，不是之後都不能重啟）",
          f"{status} {body} swapped={swapped}")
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

    # 咽喉層的放行只在「重啟函式正在呼叫上游那一段、而且是那一條執行緒」打開
    prog = (
        "import json, os, sys, threading, server, fork_layer\n"
        "seen = {'before': fork_layer._restart_exec_allowed()}\n"
        "def fake(path, argv):\n"
        "    seen['inside'] = fork_layer._restart_exec_allowed()\n"
        "    t = threading.Thread(target=lambda: seen.__setitem__('other_thread', fork_layer._restart_exec_allowed())); t.start(); t.join()\n"
        "    raise OSError('exec refused for the test')\n"
        "os.execv = fake\n"
        "server._perform_hot_restart()\n"
        "seen['after'] = fork_layer._restart_exec_allowed()\n"
        "print(json.dumps(seen))\n"
    )
    r = subprocess.run([PY, "-B", "-c", prog], cwd=code, env=base.base_env(ws, None), capture_output=True, text=True, timeout=60)
    try:
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        got = {"error": r.stderr[-300:]}
    check(got == {"before": False, "inside": True, "other_thread": False, "after": False},
          "重啟函式：咽喉層的放行只在呼叫上游重啟的那一段、那一條執行緒打開，前後與別的執行緒都是關的", str(got))

    # 換環境這一步自己失敗（值裡有 NUL）：環境還原、上游的「重啟中」旗標放掉、不往外拋
    prog = (
        "import json, os, sys, server, fork_layer\n"
        "called = []\n"
        "os.execv = lambda path, argv: called.append(1)\n"
        "os.environ['OLD_ONLY'] = 'x'\n"
        "before = dict(os.environ)\n"
        "new = dict(os.environ); new.pop('OLD_ONLY'); new['AAA_FIRST'] = 'ok'; new['ZZZ_BAD'] = 'a' + chr(0) + 'b'\n"
        "fork_layer._pending_env = new\n"
        "server._RESTART_PENDING = True\n"
        "err = None\n"
        "try:\n"
        "    server._perform_hot_restart()\n"
        "except BaseException as exc:\n"
        "    err = type(exc).__name__\n"
        "print(json.dumps({'raised': err, 'same_env': dict(os.environ) == before, 'pending_flag': server._RESTART_PENDING,\n"
        "  'exec_called': bool(called), 'pending': fork_layer._pending_env}))\n"
    )
    r = subprocess.run([PY, "-B", "-c", prog], cwd=code, env=base.base_env(ws, None), capture_output=True, text=True, timeout=60)
    try:
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        got = {"error": r.stderr[-300:]}
    check(got == {"raised": None, "same_env": True, "pending_flag": False, "exec_called": False, "pending": None},
          "重啟函式：換環境那一步自己失敗時，環境原樣還原、上游的「重啟中」旗標放掉（下一次按得動）、沒有 exec", str(got))

    # 確認的有效期：同一份、十分鐘內才算確認過
    prog = (
        "import json, fork_layer as F\n"
        "out = {}\n"
        "out['force_first'] = F._confirm_gate('fp-A', True, 100.0)\n"
        "out['same_in_time'] = F._confirm_gate('fp-A', True, 100.0 + F.CONFIRM_TTL_SECONDS - 1)\n"
        "out['used_once'] = F._confirm_gate('fp-A', True, 100.0 + F.CONFIRM_TTL_SECONDS - 1)\n"
        "F._confirm_gate('fp-A', False, 5000.0)\n"
        "out['expired'] = F._confirm_gate('fp-A', True, 5000.0 + F.CONFIRM_TTL_SECONDS + 1)\n"
        "F._confirm_gate('fp-A', False, 9000.0)\n"
        "out['other_plan'] = F._confirm_gate('fp-B', True, 9001.0)\n"
        "F._confirm_gate('fp-A', False, 9500.0)\n"
        "out['no_force'] = F._confirm_gate('fp-A', False, 9501.0)\n"
        "out['ttl'] = F.CONFIRM_TTL_SECONDS\n"
        "print(json.dumps(out))\n"
    )
    r = subprocess.run([PY, "-B", "-c", prog], cwd=code, env=base.base_env(ws, None), capture_output=True, text=True, timeout=60)
    try:
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        got = {"error": r.stderr[-300:]}
    check(got == {"force_first": False, "same_in_time": True, "used_once": False, "expired": False, "other_plan": False,
                  "no_force": False, "ttl": 600},
          "確認的判準：沒回過 409 不算、同一份在期限內算一次、用過就失效、過期不算、別份不算、不帶 force 不算", str(got))


GUARD_EXEC = r'''
import os, sys, threading
import read_guard
# 啟動時的命令列（第一項就是執行檔），跟 fork_layer 傳給咽喉層的形狀一樣
allowed = ("/bin/echo", "ALLOWED-EXEC")
window = {"open": sys.argv[1] != "window-closed"}
read_guard.install(lambda p: False, os.getcwd(), restart_argv=allowed, restart_allowed=lambda: window["open"])
mode = sys.argv[1]
def attempt():
    try:
        if mode in ("same", "window-closed"):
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
if mode == "no-window-fn":
    # 沒給「現在准不准」的函式（舊的呼叫方式）：一律不放行
    import subprocess
    prog = ("import os, sys, threading, read_guard\n"
            "a = ('/bin/echo', 'ALLOWED-EXEC')\n"
            "read_guard.install(lambda p: False, os.getcwd(), restart_argv=a)\n"
            "def go():\n"
            "    try: os.execv(a[0], list(a))\n"
            "    except PermissionError: print('DENIED', flush=True)\n"
            "t = threading.Thread(target=go); t.start(); t.join()\n")
    print(subprocess.run([sys.executable, "-B", "-c", prog], capture_output=True, text=True).stdout.strip(), flush=True)
else:
    t = threading.Thread(target=attempt); t.start(); t.join()
'''


def guard_exec_unit(root: Path) -> None:
    code = base.make_copy(root / "code-guard")
    want = {"same": "ALLOWED-EXEC", "other-arg": "DENIED", "other-exe": "DENIED", "in-request": "DENIED",
            "window-closed": "DENIED", "no-window-fn": "DENIED"}
    labels = {"same": "一模一樣的命令列、重啟函式正在執行 → 放行", "other-arg": "參數不同 → 擋", "other-exe": "執行檔不同（參數照抄）→ 擋",
              "in-request": "一模一樣、但在請求範圍內 → 擋",
              "window-closed": "一模一樣、但不是重啟函式在執行（例如請求裡另起的執行緒）→ 擋",
              "no-window-fn": "一模一樣、但安裝時沒給「現在准不准」的函式 → 擋"}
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


PLAN_PROG = r'''
import json, os, sys
spec = json.loads(sys.stdin.read())
import fork_layer
for path, target in spec.get("relink", []):
    os.unlink(path); os.symlink(target, path)
if spec.get("fifo"):
    os.unlink(fork_layer.ENV_FILE); os.mkfifo(fork_layer.ENV_FILE)
if spec.get("env_after_hex") is not None:
    with open(fork_layer.ENV_FILE, "wb") as fh:
        fh.write(bytes.fromhex(spec["env_after_hex"]))
try:
    p = fork_layer.plan_reload()
    out = {"changed": p.changed, "blockers": p.blockers, "summary": p.summary,
           "workspace": p.new_env.get("LOCAL_MCP_WORKSPACE"), "fingerprint": p.fingerprint}
    if spec.get("relink2"):
        for path, target in spec["relink2"]:
            os.unlink(path); os.symlink(target, path)
        p2 = fork_layer.plan_reload()
        out["summary2"], out["fingerprint2"] = p2.summary, p2.fingerprint
    print(json.dumps(out))
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__ + ": " + str(exc)[:200]}))
'''


def start_sh_env(shell_env: dict[str, str], env_file: Path) -> dict[str, str]:
    """實跑 start.sh 的「載入 .env」那一段與算工作區的那一行，回它會交給 server.py 的環境。"""
    lines = (SRC / "start.sh").read_text(encoding="utf-8").splitlines()
    first = next(i for i, l in enumerate(lines) if l.startswith('if [ -f "$ENV_FILE" ]; then'))
    last = next(i for i in range(first, len(lines)) if lines[i] == "fi")
    ws_line = next(l for l in lines if l.startswith("WORKSPACE_DIR="))
    script = (f'ENV_FILE="$1"\n' + "\n".join(lines[first:last + 1]) + f'\n{ws_line}\n'
              'export LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR"\n/usr/bin/env -0\n')
    r = subprocess.run(["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in shell_env.items()], "/bin/bash", "-c", script, "bash", str(env_file)],
                       capture_output=True, timeout=30)
    out = {}
    for item in r.stdout.split(b"\0"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            out[k.decode("utf-8", "surrogateescape")] = v.decode("utf-8", "surrogateescape")
    return {k: v for k, v in out.items() if k not in ("_", "SHLVL", "PWD", "OLDPWD")}


def plan_cases(root: Path) -> None:
    """不起服務：照 start.sh 會給的環境 import fork_layer，改 .env（或換連結），看預覽怎麼判。"""
    code = base.make_copy(root / "code-plan")
    home, ws, other, dir_a = root / "p-home", root / "p-ws", root / "p-other", root / "p-dirA"
    for d in (home, ws, other, dir_a):
        d.mkdir()
    env_file = code / ".env"

    def plan(before: str, after: bytes | None, shell: dict[str, str] | None = None, argv: tuple[str, ...] = (),
             relink: tuple[tuple[str, str], ...] = (), relink2: tuple[tuple[str, str], ...] = (),
             fifo: bool = False) -> tuple[dict, str]:
        """回 (預覽結果, start.sh 對改過之後的 .env 會用的工作區)。"""
        shell_env = {"HOME": str(home), "PATH": "/usr/bin:/bin"} | (shell or {})
        if env_file.exists() and not env_file.is_file():
            env_file.unlink()       # 上一個案例留下的 FIFO：對它寫檔會卡住
        env_file.write_text(before, encoding="utf-8")
        env = start_sh_env(shell_env, env_file) | {"PYTHONDONTWRITEBYTECODE": "1"}
        spec = {"env_after_hex": None if after is None else after.hex(), "relink": [list(x) for x in relink],
                "relink2": [list(x) for x in relink2], "fifo": fifo}
        try:
            r = subprocess.run([PY, "-B", "-c", PLAN_PROG, *argv], cwd=code, env=env, input=json.dumps(spec),
                               capture_output=True, text=True, timeout=20)
            got = json.loads(r.stdout.strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            got = {"error": "卡住了（20 秒沒回來）"}
        except (IndexError, ValueError):
            got = {"error": r.stderr[-300:]}
        expected_ws = ""
        if fifo:
            expected_ws = start_sh_env(shell_env, env_file).get("LOCAL_MCP_WORKSPACE", "")
        elif after is not None and len(after) < 100_000 and b"\0" not in after:
            try:
                after.decode("utf-8")
                expected_ws = start_sh_env(shell_env, env_file).get("LOCAL_MCP_WORKSPACE", "")
            except UnicodeDecodeError:
                pass
        return got, expected_ws

    base_line = f"LOCAL_MCP_WORKSPACE={ws}\n"

    got, _ = plan(base_line, None)
    check(got.get("changed") is False and got.get("blockers") == [], "預覽：.env 沒動 → 沒有變更、沒有擋（前提）", str(got))

    got, _ = plan(base_line, base_line.encode() + b"ODD=a\x00b\n")
    check(bool(got.get("blockers")) and ".env" in " ".join(got.get("blockers", [])), "預覽：.env 有 NUL 位元組 → 不能用熱重啟套用", str(got))
    got, _ = plan(base_line, base_line.encode() + b"ODD=\xff\xfeZ\n")
    check(bool(got.get("blockers")) and ".env" in " ".join(got.get("blockers", [])), "預覽：.env 不是 UTF-8 → 不能用熱重啟套用", str(got))

    got, from_start_sh = plan(base_line, None, fifo=True)
    check(got.get("blockers") == [] and got.get("workspace") == from_start_sh == str(home),
          "預覽：.env 換成一個 FIFO（不是一般檔案）→ 不會卡住，跟 start.sh 一樣當成沒有 .env", f"{got} start.sh={from_start_sh!r}")
    got, _ = plan(base_line, base_line.encode() + b"BIG=" + b"x" * (2 * 1024 * 1024) + b"\n")
    check(bool(got.get("blockers")) and ".env" in " ".join(got.get("blockers", [])), "預覽：.env 大得不像設定檔（2 MiB）→ 不能用熱重啟套用", str(got)[:300])

    # HOME 被 .env 改掉：~ 的展開、家目錄的判斷都會跟著變，預覽算不準，不套用
    got, _ = plan(base_line + "MCP_READ_ROOTS=~/Users\n", (base_line + "MCP_READ_ROOTS=~/Users\nHOME=/\n").encode())
    check(any("HOME" in x for x in got.get("blockers", [])), "預覽：.env 新加 HOME=/（~ 會指到別處）→ 不能用熱重啟套用", str(got))

    got, _ = plan(base_line, (base_line + "MCP_READ_ROOTS=/\n").encode())
    check("涵蓋整個家目錄或更大" in str(got.get("summary")), "預覽：讀取範圍加了 /（家目錄的上層）→ 警告涵蓋整個家目錄或更大", str(got))

    # 保護變弱也算變寬
    sec = root / "p-secrets.env"
    sec.write_text("API_TOKEN=abcdef0123456789abcdef\n", encoding="utf-8")
    with_sec = base_line + f"LOCAL_MCP_SECRETS_FILE={sec}\n"
    got, _ = plan(with_sec, base_line.encode())
    check("變寬" in str(got.get("summary")) and "LOCAL_MCP_SECRETS_FILE" in str(got.get("summary")),
          "預覽：LOCAL_MCP_SECRETS_FILE 那一行刪掉（那個檔不再受保護、內容不再遮罩）→ 確認文字警告", str(got))
    got, _ = plan(with_sec, (base_line + f"LOCAL_MCP_SECRETS_FILE={root / 'p-other.env'}\n").encode())
    check("變寬" in str(got.get("summary")) and "LOCAL_MCP_SECRETS_FILE" in str(got.get("summary")),
          "預覽：LOCAL_MCP_SECRETS_FILE 換成別的檔 → 一樣警告", str(got))
    got, _ = plan(base_line, with_sec.encode())
    check(got.get("changed") is True and "變寬" not in str(got.get("summary")),
          "預覽：新設 LOCAL_MCP_SECRETS_FILE（多一層保護）→ 要確認，沒有「變寬」（對照組）", str(got))
    got, _ = plan(base_line + "MCP_READ_ONLY=0\nMCP_REQUIRE_CHANGE_SUMMARY=yes\n", (base_line + "MCP_READ_ONLY=0\n").encode())
    check(got.get("blockers") == [] and "變寬" in str(got.get("summary")) and "MCP_REQUIRE_CHANGE_SUMMARY" in str(got.get("summary")),
          "預覽：可寫模式關掉 MCP_REQUIRE_CHANGE_SUMMARY（命令列沒帶旗標，關得掉）→ 確認文字警告寫檔不再要求附摘要", str(got))

    # 確認的指紋涵蓋生效的範圍：文字一樣、連結指到的地方不同，是兩份
    link3 = root / "p-link3"
    link3.symlink_to(home)
    (home / "sub1").mkdir()
    (home / "sub2").mkdir()
    got, _ = plan(base_line + f"MCP_READ_ROOTS={link3}\n", None, relink=((str(link3), str(home / "sub1")),),
                  relink2=((str(link3), str(home / "sub2")),))
    check(got.get("summary") == got.get("summary2") and bool(got.get("fingerprint")) and got.get("fingerprint") != got.get("fingerprint2"),
          "預覽：確認之後連結又換了目標、確認文字一模一樣 → 指紋不同（要再確認一次）", str(got))

    # 讀取範圍裡的連結換了目標：.env 一個字沒改，生效的範圍變了
    link = root / "p-link"
    link.symlink_to(dir_a)
    got, _ = plan(base_line + f"MCP_READ_ROOTS={link}\n", None, relink=((str(link), str(home)),))
    check(got.get("changed") is True and "變寬" in str(got.get("summary")) and "家目錄" in str(got.get("summary")),
          "預覽：讀取範圍裡的連結改指到家目錄（.env 沒改）→ 算有變更、要確認，文字有變寬的警告", str(got))
    link.unlink()
    link.symlink_to(dir_a)
    ws_link = root / "p-wslink"
    ws_link.symlink_to(ws)
    got, _ = plan(f"LOCAL_MCP_WORKSPACE={ws_link}\n", None, relink=((str(ws_link), str(other)),))
    check(got.get("changed") is True and str(other) in str(got.get("summary")),
          "預覽：工作區本身是連結、換了目標 → 算有變更，文字寫出新的位置", str(got))

    ws_link.unlink()
    ws_link.symlink_to(ws)
    got, _ = plan(f"LOCAL_MCP_WORKSPACE={ws_link}\nMCP_READ_ONLY=0\n", None, relink=((str(ws_link), str(other)),))
    check(got.get("changed") is True and str(other) in str(got.get("summary")),
          "預覽：可寫模式（不套用讀取範圍）下工作區連結換了目標 → 一樣算有變更", str(got))

    # 命令列旗標：start.sh 把這兩個設定轉成旗標，熱重啟沿用舊的命令列，關不掉
    for key, flag in (("MCP_ALLOW_GUI_SUDO", "--allow-gui-sudo"), ("MCP_REQUIRE_CHANGE_SUMMARY", "--require-change-summary")):
        got, _ = plan(base_line + f"MCP_READ_ONLY=0\n{key}=1\n", (base_line + f"MCP_READ_ONLY=0\n{key}=0\n").encode(), argv=(flag,))
        check(any(key in x for x in got.get("blockers", [])), f"預覽：{key} 從開改成關、而命令列帶著 {flag} → 不能用熱重啟套用", str(got))
        got, _ = plan(base_line + f"MCP_READ_ONLY=0\n{key}=1\n", (base_line + "MCP_READ_ONLY=0\n").encode(), argv=(flag,))
        check(any(key in x for x in got.get("blockers", [])), f"預覽：{key} 那一行刪掉、而命令列帶著 {flag} → 一樣擋", str(got))
        got, _ = plan(base_line + f"MCP_READ_ONLY=0\n{key}=1\n", (base_line + f"MCP_READ_ONLY=0\n{key}=1\nMCP_TERMINAL_LOG_ALL=1\n").encode(), argv=(flag,))
        check(got.get("blockers") == [] and got.get("changed") is True, f"預覽：{key} 沒動、改的是別的 → 不擋（擋的是關掉它，不是帶著旗標就不能用）", str(got))

    got, _ = plan(base_line + "MCP_READ_ONLY=0\n", (base_line + "MCP_READ_ONLY=0\nMCP_TERMINAL_LOG_ALL=1\n").encode(), argv=("--allow-gui-sudo",))
    check(got.get("blockers") == [] and got.get("changed") is True,
          "預覽：手動帶旗標起的服務（.env 從來沒設那個鍵）→ 不擋，改別的設定照樣能熱重啟", str(got))

    # 可寫模式下的兩種變寬
    rw = base_line + "MCP_READ_ONLY=0\n"
    got, _ = plan(rw, (rw + "MCP_ALLOW_GUI_SUDO=1\n").encode())
    check(got.get("blockers") == [] and "變寬" in str(got.get("summary")) and "管理員" in str(got.get("summary")),
          "預覽：可寫模式打開 MCP_ALLOW_GUI_SUDO → 確認文字警告會多出以管理員權限執行命令的工具", str(got))
    got, _ = plan(rw, (rw + "LOCAL_MCP_VISION_CMD=/bin/echo {image}\n").encode())
    check("變寬" in str(got.get("summary")) and "LOCAL_MCP_VISION_CMD" in str(got.get("summary")),
          "預覽：可寫模式新加 LOCAL_MCP_VISION_CMD → 確認文字警告圖片會交給外部命令", str(got))
    got, _ = plan(rw, (rw + "MCP_REQUIRE_CHANGE_SUMMARY=1\n").encode())
    check(got.get("changed") is True and "變寬" not in str(got.get("summary")),
          "預覽：可寫模式打開 MCP_REQUIRE_CHANGE_SUMMARY（變嚴）→ 要確認，但沒有「變寬」（對照組）", str(got))
    got, _ = plan(base_line, (base_line + "MCP_ALLOW_GUI_SUDO=1\nLOCAL_MCP_VISION_CMD=/bin/echo {image}\n").encode())
    check("變寬" not in str(got.get("summary")), "預覽：唯讀模式下加這兩個設定（都不生效）→ 沒有「變寬」（對照組）", str(got))

    # 工作區：每一種寫法都跟 start.sh 對同一份 .env 算出來的一樣（答案是實跑 start.sh 那幾行得到的）
    ws_cases = [
        ("只設 GEMINI_MCP_WORKSPACE、改它的值", f"GEMINI_MCP_WORKSPACE={other}\n", f"GEMINI_MCP_WORKSPACE={ws}\n", {}, str(ws)),
        ("都沒設（用的是家目錄）、.env 新加 GEMINI", "X=1\n", f"X=1\nGEMINI_MCP_WORKSPACE={other}\n", {}, str(other)),
        ("LOCAL_MCP_WORKSPACE= 空值", base_line, "LOCAL_MCP_WORKSPACE=\n", {}, str(home)),
        ("LOCAL_MCP_WORKSPACE 那一行刪掉", base_line, "X=1\n", {}, str(home)),
        ("刪掉 LOCAL、留 GEMINI", base_line + f"GEMINI_MCP_WORKSPACE={other}\n", f"GEMINI_MCP_WORKSPACE={other}\n", {}, str(other)),
        ("只設 GEMINI、後來刪掉", f"GEMINI_MCP_WORKSPACE={ws}\n", "X=1\n", {}, str(home)),
        ("LOCAL 換一個值", base_line, f"LOCAL_MCP_WORKSPACE={other}\n", {}, str(other)),
        ("工作區來自 shell（.env 沒設）、.env 新加 GEMINI", "X=1\n", f"X=1\nGEMINI_MCP_WORKSPACE={other}\n", {"LOCAL_MCP_WORKSPACE": str(ws)}, str(ws)),
        ("工作區來自 shell、.env 新加 LOCAL", "X=1\n", f"LOCAL_MCP_WORKSPACE={other}\n", {"LOCAL_MCP_WORKSPACE": str(ws)}, str(other)),
    ]
    for label, before, after, shell, hand in ws_cases:
        got, from_start_sh = plan(before, after.encode(), shell=shell)
        check(from_start_sh == hand, f"工作區對帳（前提）：{label} → start.sh 那幾行實跑的結果跟手算的一樣", f"{from_start_sh!r} vs {hand!r}")
        check(got.get("workspace") == from_start_sh and got.get("blockers") == [],
              f"工作區對帳：{label} → 熱重啟用的工作區跟重跑 start.sh 一樣", f"{got.get('workspace')!r} vs {from_start_sh!r}  {got}")


def main() -> int:
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-hotreload-")))
    print(f"受測原始碼：{SRC}", flush=True)
    try:
        # HOT_RELOAD_ONLY=unit／service：只跑不起服務的部分／只跑起服務的部分（突變測試用；平常不設，全跑）
        only = os.environ.get("HOT_RELOAD_ONLY", "")
        if only:
            print(f"只跑：{only}", flush=True)
        if only != "service":
            parser_matches_start_sh(root)
            guard_exec_unit(root)
            env_restored_when_exec_fails(root)
            plan_cases(root)
        if only != "unit":
            journey(root)
            restart_function_renamed(root)
            fork_modules_checked_and_health_counts(root)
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
