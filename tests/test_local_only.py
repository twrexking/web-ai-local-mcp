#!/usr/bin/env python3
"""本機監控頁的路由（/activity 系列）只收直接來自本機的請求；以及唯讀模式對上游新功能的處置。fork 新增，2026-12-08。

跑法：.venv/bin/python tests/test_local_only.py        結束碼 0＝全過、1＝有紅
A/B ：SERVER_DIR=<另一棵原始碼目錄> 拿別的版本跑。

為什麼要有這支：這些路由不帶密鑰，Cloudflare 隧道把整個埠轉出去，擋住外面的只有 activity_monitor 的
is_local_only_request()。上游 v1.7.7 起其中兩條會寫檔（/activity/rollback）與重啟服務（/activity/restart）。

驗什麼：
  1. 本機限定（可寫模式起服務，這樣打到的是上游自己的判準，不是 fork 在唯讀模式加的那層）。
     路由清單取自服務實際註冊的，不寫死：上游再加一條 /activity/… 時這裡自己會多出一組。
     每個訊號單獨一格、其餘都維持乾淨：真的經隧道來的請求會同時帶好幾個訊號，一起測的話判準少掉一項也看不出來。
     每條路由先打一次乾淨的本機請求當對照組（不是 403），否則「全都 403」分不出是擋對了還是路根本不通。
  2. 可寫模式的熱重啟真的會換一個行程實例（上游功能，確認合併沒有弄壞）。
  3. 唯讀模式：/activity/rollback 一律拒絕。（/activity/restart 在唯讀模式下的行為在 test_hot_reload.py。）
  4. 唯讀模式不執行 LOCAL_MCP_VISION_CMD（用會留下檔案的假命令當金絲雀；可寫模式同一個設定會留下檔案當對照組）。

驗不到的：
  - 判準的第三個訊號「來源位址不是本機」：服務只綁 127.0.0.1，從這裡發不出別的來源位址。
  - Cloudflare 實際加了哪些標頭、Host 長什麼樣：要對真的隧道網址打一次（2026-12-08 做過，記在 docs/FORK-NOTES.md）。
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import re
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_read_only as base  # noqa: E402  共用：做副本、乾淨的環境變數、找空埠、MCP 用戶端呼叫

PY = sys.executable
check = base.check

FORBIDDEN_HEADERS = ("Cf-Connecting-Ip", "Cf-Ray", "Cf-Visitor", "X-Forwarded-For", "X-Forwarded-Host", "X-Real-Ip")
KNOWN_ROUTES = {"/activity", "/activity/events"}          # 從 2026-12-07 就在的兩條：清單取得到的前提
# 上游 v2.0 的背景自動續跑：給 Gemini 頁面上的 userscript 叫，刻意放行「本機、沒帶 Origin」的 JSON POST，
# 也不看 Sec-Fetch-Site（瀏覽器的跨站請求仍被 application/json 的預檢與 Origin 白名單擋下）。可寫模式照上游；
# 唯讀模式整條關掉（read_only_routes）。
WATCHER_BRIDGE = {"/activity/watcher/register", "/activity/watcher/trigger"}
# 乾淨的本機請求（空的 JSON）就會起外部程式的路由：對照組不打（login 會用新的設定檔開一個看得見的 Chrome 讓人登入）
SPAWNS_ON_CLEAN = {"/activity/watcher/login"}
# fork_layer.route_refusal 在唯讀模式關掉的路由（/m/{token} 不在 /activity 底下，另外打）
# 上游 v2.2 委派模式的控制面：除了本機限定，還要帶 X-MCP-Secret（.mcp_secret 的值），沒帶一律 403。
# 對照組與本機限定那幾格都帶上密鑰，否則 403 分不出是本機檢查擋的、還是只因為沒帶密鑰（2026-12-11 合 v2.2 時這四條就是這樣空驗）。
# 測試環境濾掉 MCP_ 開頭的變數，委派模式一定是關的：帶了密鑰的乾淨請求只回清單或 503，不會起 worker。
DELEGATE_ROUTES = {"/activity/delegate/tasks", "/activity/delegate/tasks/{task_id}", "/activity/delegate/tasks/{task_id}/cancel"}
READ_ONLY_REFUSED = {"/activity/rollback", "/activity/checkpoints/rollback", "/activity/watcher/toggle",
                     "/activity/watcher/login", "/activity/watcher/register", "/activity/watcher/trigger",
                     "/activity/mobile-access", "/activity/mobile-access/rotate",
                     "/activity/workspace"} | DELEGATE_ROUTES


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def request(port: int, method: str, path: str, headers: dict[str, str] | None = None, body: str | None = None,
            host: str | None = None) -> tuple[int, str]:
    """直接開 socket 送（不經任何代理），Host 可以自己指定。連不上回 (0, 例外)。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host or f"127.0.0.1:{port}")
        data = body.encode("utf-8") if body is not None else None
        for key, value in (headers or {}).items():
            conn.putheader(key, value)
        if data is not None:
            conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", "replace")
        conn.close()
        return resp.status, text
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def clean_post_headers(port: int) -> dict[str, str]:
    return {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"}


def health(port: int) -> dict:
    status, text = request(port, "GET", "/health")
    try:
        return json.loads(text) if status == 200 else {}
    except ValueError:
        return {}


def start(code_dir: Path, workspace: Path, read_only: str | None, extra: dict[str, str] | None = None) -> tuple[subprocess.Popen, int, str]:
    env = base.base_env(workspace, read_only)
    env.pop("LOCAL_MCP_VISION_CMD", None)
    env.update(extra or {})
    secret = subprocess.run([PY, "-B", "server.py", "--print-secret"], cwd=code_dir, env=env,
                            capture_output=True, text=True, timeout=60).stdout.strip()
    port = base.free_port()
    log = code_dir / f"server-{port}.out"
    fh = open(log, "w", encoding="utf-8")
    proc = subprocess.Popen([PY, "-B", "server.py", "--host", "127.0.0.1", "--port", str(port)], cwd=code_dir, env=env,
                            stdout=fh, stderr=subprocess.STDOUT)
    fh.close()
    base._procs.append(proc)
    for _ in range(80):
        if proc.poll() is not None or health(port):
            break
        time.sleep(0.25)
    return proc, port, secret


def stop(proc: subprocess.Popen, code_dir: Path, port: int) -> str:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        pass
    try:
        return (code_dir / f"server-{port}.out").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def registered_routes(code_dir: Path, workspace: Path) -> list[tuple[str, bool]]:
    """服務實際註冊的自訂路由：[(路徑, 是不是 POST)]。"""
    prog = ("import json, server\n"
            "print(json.dumps([[r.path, sorted(r.methods or [])] for r in server.mcp._custom_starlette_routes]))\n")
    r = subprocess.run([PY, "-B", "-c", prog], cwd=code_dir, env=base.base_env(workspace, "0"),
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        return []
    return [(path, "POST" in methods) for path, methods in json.loads(r.stdout.strip().splitlines()[-1])]


def local_only(port: int, routes: list[tuple[str, bool]], secret: str) -> None:
    def key_for(path: str) -> dict[str, str]:
        return {"X-MCP-Secret": secret} if path in DELEGATE_ROUTES else {}

    restart_last = sorted(routes, key=lambda item: item[0] == "/activity/restart")
    for path, is_post in restart_last:
        if path == "/activity/restart":
            continue        # 乾淨的請求會真的重啟服務，放到最後單獨做（hot_restart）
        if path in SPAWNS_ON_CLEAN:
            continue        # 乾淨的請求會真的開一個 Chrome 視窗（2026-12-11 第一次跑就開了一個）；只驗下面的 403
        method = "POST" if is_post else "GET"
        clean = (clean_post_headers(port) if is_post else {}) | key_for(path)
        status, text = request(port, method, path, clean, "{}" if is_post else None)
        check(status not in (0, 403), f"對照組：{method} {path} 乾淨的本機請求不是 403（這條路是通的）", f"{status} {text[:80]}")
        if path in DELEGATE_ROUTES:
            status, text = request(port, method, path, clean_post_headers(port) if is_post else None, "{}" if is_post else None)
            check(status == 403, f"對照組：{method} {path} 同一個請求不帶密鑰 → 403（密鑰檢查是活的）", f"{status} {text[:80]}")
    for path, is_post in routes:
        method = "POST" if is_post else "GET"
        body = "{}" if is_post else None

        def hit(label: str, headers: dict[str, str], host: str | None = None) -> None:
            status, text = request(port, method, path, headers | key_for(path), body, host)
            check(status == 403, f"本機限定：{method} {path} {label} → 403", f"{status} {text[:80]}")

        clean = clean_post_headers(port) if is_post else {}
        for name in FORBIDDEN_HEADERS:
            hit(f"只多帶 {name}", clean | {name: "203.0.113.9"})
        hit("只把 Host 換成隧道網域", clean, host="example-tunnel.trycloudflare.com")
        if is_post:
            if path not in WATCHER_BRIDGE:
                hit("沒有 Origin 也沒有 Sec-Fetch-Site", {"Content-Type": "application/json"})
                hit("Sec-Fetch-Site 是 cross-site", clean | {"Sec-Fetch-Site": "cross-site"})
            hit("Content-Type 不是 application/json", clean | {"Content-Type": "text/plain"})
            hit("Origin 是別的網站", clean | {"Origin": "http://evil.example"})


def hot_restart(port: int, proc: subprocess.Popen) -> None:
    before = health(port).get("boot_id")
    if before is None:
        check(True, "熱重啟：這個版本沒有（/health 沒有 boot_id），略過")
        return
    status, text = request(port, "POST", "/activity/restart", clean_post_headers(port), "{}")
    after = before
    for _ in range(80):
        time.sleep(0.25)
        after = health(port).get("boot_id", after)
        if after != before:
            break
    check(status == 200 and after != before and proc.poll() is None,
          "可寫模式：乾淨的本機請求觸發熱重啟，服務換了一個實例（上游功能沒被合併弄壞）", f"{status} {text[:80]} {before}→{after}")


def routes_now(code: Path, ws: Path) -> list[tuple[str, bool]]:
    return [(p, post) for p, post in registered_routes(code, ws) if p.startswith("/activity")]


def read_only_routes(code: Path, ws: Path) -> None:
    proc, port, secret = start(code, ws, None)
    info = health(port)
    check(info.get("mode") == "read-only" and info.get("read_roots") == 1 and info.get("status") == "ok",
          "唯讀：/health 有 fork 補的 mode、read_roots，上游原本的欄位也還在", str(info))
    victim = ws / "victim.txt"
    victim.write_text("keep\n", encoding="utf-8")
    statuses = []
    for event_id in (1, 2, 9999):
        for force in (False, True):
            status, text = request(port, "POST", "/activity/rollback", clean_post_headers(port),
                                   json.dumps({"event_id": event_id, "force": force}))
            statuses.append((status, "read_only" in text))
    check(all(s == (403, True) for s in statuses) and victim.read_text(encoding="utf-8") == "keep\n",
          "唯讀：/activity/rollback 對任何編號都拒絕（403、講明是唯讀），工作區的檔沒被動到", str(statuses))
    # 上游 v2.0 以後新增、fork 在唯讀模式關掉的路由：照服務實際註冊的每個方法，乾淨的本機請求（委派的帶密鑰）也回 403、講明是唯讀
    regs = [(p, post) for p, post in routes_now(code, ws) if p in READ_ONLY_REFUSED - {"/activity/rollback"}]
    got = {}
    for path, is_post in regs:
        method = "POST" if is_post else "GET"
        headers = (clean_post_headers(port) if is_post else {}) | ({"X-MCP-Secret": secret} if path in DELEGATE_ROUTES else {})
        status, text = request(port, method, path, headers, "{}" if is_post else None)
        got[f"{method} {path}"] = (status, "read_only" in text)
    covered = {p for p, _ in regs}
    check(covered == READ_ONLY_REFUSED - {"/activity/rollback"} and all(v == (403, True) for v in got.values()),
          "唯讀：上游 v2.0〜v2.2 會寫檔、切工作區、起無頭瀏覽器、開手機遠端檢視的路由，每個方法都回 403（講明是唯讀）",
          f"沒註冊：{sorted(READ_ONLY_REFUSED - {'/activity/rollback'} - covered)} {got}")
    status, text = request(port, "GET", "/m/abcdefghijklmnop")
    check(status == 403 and "read_only" in text and "set-cookie" not in text.lower(),
          "唯讀：手機登入網址 /m/<token> 回 403、不發 cookie", f"{status} {text[:80]}")
    stop(proc, code, port)


def page_meta(page: str) -> dict:
    found = re.search(r'<script id="fork-meta" type="application/json">(.*?)</script>', page, re.S)
    try:
        return json.loads(found.group(1)) if found else {}
    except ValueError:
        return {}


# 唯讀狀態列靠上游頁面的這幾樣；上游改名或拿掉的時候這裡會紅（該藏的藏不掉，或狀態列插不進去）
UPSTREAM_PAGE_PARTS = ('class="perm-group"', 'class="menu-section-block"', 'id="btnMutations"', 'id="btnStats"', 'id="statsPanel"',
                       'id="btnArtifacts"', 'id="artifactsPanel"', 'id="btnSwarm"', 'id="swarmPanel"', 'id="approvalBar"', "<main>",
                       'id="btnCheckpoints"', 'id="checkpointsPanel"', 'id="btnWorkspaceToggle"', 'id="btnSettings"',
                       'class="main-overview-col"')


def readonly_ui(code: Path, ws: Path, base_dir: Path) -> None:
    """唯讀模式的監控頁：多一列生效的設定、藏掉用不到的面板；不是本機請求什麼都拿不到。"""
    odd = base_dir / "ws<img src=x onerror=1>"          # 路徑裡有 <：進到頁面時不能變成標籤
    odd.mkdir()
    real = os.path.realpath(odd)
    proc, port, secret = start(code, odd, None)
    status, page = request(port, "GET", "/activity")
    meta = page_meta(page)
    check(status == 200 and 'id="fork-ro-style"' in page and 'id="fork-ro-script"' in page and bool(meta),
          "唯讀：本機開監控頁，頁面多了樣式、資料與腳本", f"{status} {page[:120]}")
    check(meta.get("mode") == "read-only" and meta.get("workspace") == real and meta.get("read_roots") == [real]
          and meta.get("read_roots_unrestricted") is False and meta.get("wide_roots") == [] and meta.get("ignored_roots") == [],
          "唯讀：資料寫的是這個服務生效的模式、工作區、根", str(meta))
    names, _ok, _why = asyncio.run(base.call(f"http://127.0.0.1:{port}/mcp/{secret}", "list_files", {"path": str(odd)}))
    check(bool(names) and sorted(meta.get("tools") or []) == sorted(names) and "write_file" not in names,
          "唯讀：資料裡的工具清單就是用戶端實際列得到的那幾個", f"頁面 {meta.get('tools')}／用戶端 {names}")
    check("<img src=x onerror=1>" not in page and str(meta.get("workspace", "")).endswith("ws<img src=x onerror=1>"),
          "唯讀：路徑裡的 < 在頁面原始碼裡是跳脫過的，資料讀回來還是原來的字", page[page.find("fork-meta"):][:200])
    gone = [part for part in UPSTREAM_PAGE_PARTS if part not in page]
    check(not gone, "唯讀：上游頁面還有狀態列依賴的那幾樣（要藏的元素、插入的位置）", "找不到：" + "、".join(gone))
    ours = re.search(r'<style id="fork-ro-style">(.*?)</style>', page, re.S)      # 只看 fork 加的那一段，上游的樣式裡也有這些選擇器
    rule = (ours.group(1).split("{", 1)[0] if ours else "")
    want_hidden = (".menu-section-block:has(.perm-group)", "#btnMutations", "#btnStats", "#statsPanel", "#btnArtifacts", "#artifactsPanel",
                   "#btnSwarm", "#swarmPanel", "#approvalBar", ".rollback-btn",
                   "#btnCheckpoints", "#checkpointsPanel", "#btnWorkspaceToggle", "#btnSettings")
    not_hidden = [sel for sel in want_hidden if sel not in [part.strip() for part in rule.split(",")]]
    check(bool(ours) and not not_hidden and "display: none" in ours.group(1),
          "唯讀：fork 的樣式藏掉權限鎖、改動篩選、三個寫入用的面板、高危確認與撤銷按鈕", "沒藏到：" + "、".join(not_hidden))
    script = re.search(r'<script id="fork-ro-script">(.*?)</script>', page, re.S)
    check(bool(script) and "querySelector('.main-overview-col')" in script.group(1) and "host.insertBefore(bar" in script.group(1),
          "唯讀：狀態列插在概覽欄最上面（寬螢幕兩欄版面下，直接放在 <main> 底下會掉到兩欄下方）")
    status, text = request(port, "GET", "/activity/events")
    try:
        body = json.loads(text)
    except ValueError:
        body = {}
    check(status == 200 and body.get("fork") == meta and "events" in body and "boot_id" in body,
          "唯讀：/activity/events 帶同一份資料，上游原本的欄位還在", f"{status} {str(body)[:200]}")
    for path in ("/activity", "/activity/events"):
        for label, headers, host in (("多帶 Cf-Ray", {"Cf-Ray": "203.0.113.9"}, None), ("多帶 X-Forwarded-For", {"X-Forwarded-For": "203.0.113.9"}, None),
                                     ("Host 是隧道網域", {}, "example-tunnel.trycloudflare.com")):
            status, text = request(port, "GET", path, headers, None, host)
            leaks = [word for word in ("fork-meta", "fork-ro", "read_roots", "onerror", real, "list_files") if word in text]
            check(status == 403 and not leaks, f"唯讀：不是本機請求（{label}）打 {path} → 403，回應裡沒有 fork 加的任何東西",
                  f"{status} 漏出 {leaks} {text[:80]}")
    stop(proc, code, port)

    proc, port, _secret = start(code, ws, None, {"MCP_READ_ROOTS": "*"})
    meta = page_meta(request(port, "GET", "/activity")[1])
    check(meta.get("mode") == "read-only" and meta.get("read_roots_unrestricted") is True and meta.get("read_roots") == [],
          "唯讀、MCP_READ_ROOTS=*：資料標明讀取範圍不限制", str(meta))
    stop(proc, code, port)

    # 插入的函式本身：插入點不齊就不改頁面（上游改了頁面結構時，退回上游的頁面比送一頁壞的好）
    prog = ("import json, sys, fork_layer as f\n"
            "print(json.dumps([f.inject_readonly_ui(h, {'workspace': '<x>'}) for h in json.loads(sys.argv[1])]))\n")
    pages = ["<html><head></head><body><main></main></body></html>", "<html><body>no anchors</body></html>",
             "<html><head></head><body><main></main></body></body></html>", "<html><head></head><body><div></div></body></html>"]
    r = subprocess.run([PY, "-B", "-c", prog, json.dumps(pages)], cwd=code, env=base.base_env(ws, None),
                       capture_output=True, text=True, timeout=60)
    try:
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        got = []
    first = got[0] if got and isinstance(got[0], str) else ""
    escaped = "\\" + "u003cx>"
    check(len(got) == 4 and "fork-meta" in first and '"<x>"' not in first and escaped in first
          and first.find("fork-ro-style") < first.find("</head>") and first.find("</head>") < first.find("fork-meta") < first.find("</body>"),
          "插入：樣式在 </head> 前、資料與腳本在 </body> 前，資料裡的 < 寫成跳脫", (first or r.stderr)[-300:])
    check(got[1:] == [None, None, None], "插入點不齊（沒有 head、有兩個 </body>、沒有 main）：不改頁面", str(got[1:])[:200])


def vision_command(code: Path, ws: Path, base_dir: Path) -> None:
    marker = base_dir / "vision-ran.txt"
    script = base_dir / "fake-vision"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\necho 'VISION-CANARY-OUTPUT'\n", encoding="utf-8")
    script.chmod(0o755)
    (ws / "pic.png").write_bytes(png(8, 8))
    extra = {"LOCAL_MCP_VISION_CMD": f"{script} {{image}}"}
    args = {"path": str(ws / "pic.png")}

    proc, port, secret = start(code, ws, "0", extra)
    _names, ok, text = asyncio.run(base.call(f"http://127.0.0.1:{port}/mcp/{secret}", "read_image", args))
    stop(proc, code, port)
    check(ok and marker.exists() and "VISION-CANARY-OUTPUT" in text,
          "對照組：可寫模式設了 LOCAL_MCP_VISION_CMD，read_image 真的執行了那支命令（金絲雀是活的）", f"ok={ok} ran={marker.exists()} {text[:120]}")
    marker.unlink(missing_ok=True)

    proc, port, secret = start(code, ws, None, extra)
    _names, ok, text = asyncio.run(base.call(f"http://127.0.0.1:{port}/mcp/{secret}", "read_image", args))
    log = stop(proc, code, port)
    check(ok and not marker.exists() and "VISION-CANARY-OUTPUT" not in text,
          "唯讀：設了 LOCAL_MCP_VISION_CMD 也不執行（沒有留下檔案、回傳裡沒有它的輸出），圖照常讀得到", f"ok={ok} ran={marker.exists()} {text[:120]}")
    check("LOCAL_MCP_VISION_CMD is set but ignored in read-only mode" in log, "唯讀：啟動時講明那個設定被忽略", log[-300:])

    # 上面那格有兩層在擋（設定被拿掉、咽喉層不准起別的行程）。MCP_READ_ROOTS=* 時沒有咽喉層，只剩第一層。
    proc, port, secret = start(code, ws, None, extra | {"MCP_READ_ROOTS": "*"})
    _names, ok, text = asyncio.run(base.call(f"http://127.0.0.1:{port}/mcp/{secret}", "read_image", args))
    stop(proc, code, port)
    check(ok and not marker.exists() and "VISION-CANARY-OUTPUT" not in text,
          "唯讀、不限讀取範圍（沒有咽喉層）：LOCAL_MCP_VISION_CMD 一樣不執行", f"ok={ok} ran={marker.exists()} {text[:120]}")


def main() -> int:
    base_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-localonly-")))
    ws = base_dir / "ws"
    ws.mkdir()
    code = base.make_copy(base_dir / "code")
    print(f"受測原始碼：{base.SRC}（副本 {code}）", flush=True)
    try:
        routes = [(p, post) for p, post in registered_routes(code, ws) if p.startswith("/activity")]
        check(KNOWN_ROUTES <= {p for p, _ in routes}, "前提：取得到服務實際註冊的 /activity 路由清單", str(routes))
        print(f"路由 {len(routes)} 條：" + "、".join(("POST " if post else "GET ") + p for p, post in routes), flush=True)

        proc, port, secret = start(code, ws, "0")
        check(health(port).get("mode") == "read-write", "前提：可寫模式的服務起得來", str(health(port)))
        status, page = request(port, "GET", "/activity")
        status2, text = request(port, "GET", "/activity/events")
        try:
            fork = json.loads(text).get("fork")
        except ValueError:
            fork = None
        check(status == 200 and "fork-ro" not in page and "fork-meta" not in page and 'class="perm-group"' in page,
              "可寫模式：監控頁是上游原樣（權限鎖在，沒有唯讀狀態列）", f"{status} {page[:80]}")
        check(status2 == 200 and isinstance(fork, dict) and fork.get("mode") == "read-write" and fork.get("read_roots_unrestricted") is True
              and fork.get("tools") == [] and fork.get("read_roots") == [],
              "可寫模式：/activity/events 的 fork 資料標明可寫、不套用讀取範圍", str(fork))
        local_only(port, routes, secret)
        if any(p == "/activity/restart" for p, _ in routes):
            hot_restart(port, proc)
        stop(proc, code, port)

        if any(p == "/activity/rollback" for p, _ in routes):
            read_only_routes(code, ws)
        readonly_ui(code, ws, base_dir)
        vision_command(code, ws, base_dir)
    finally:
        for p in base._procs:
            if p.poll() is None:
                p.kill()
        shutil.rmtree(base_dir, ignore_errors=True)

    bad = [r for r in base._results if not r[0]]
    print(f"\ntest_local_only.py: {len(base._results) - len(bad)}/{len(base._results)} 通過")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
