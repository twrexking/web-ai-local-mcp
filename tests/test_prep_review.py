#!/usr/bin/env python3
"""tools/prep_review.py：送出提示檔之前的檢查（check）、分批清單（batch）、改讀取範圍（scope）。

全部在系統暫存目錄裡造：一份 .env、工作區、另一個根、範圍外的目錄、提示檔；「執行中的服務」是這支自己起的假服務
（只回 /health 與 /activity/events），所以不碰這個 repo 的 .env、不連真的服務。判準本身（.env 怎麼解析、路徑在不在範圍內）
用的是 repo 裡的 fork_layer 與 safety，跟服務同一份。

驗得到：提示檔的路徑怎麼抽；五段檢查各自會紅；服務與設定不一致（數目不同、數目相同但內容不同、模式不同、不限範圍、沒在跑）；
        經過指到外面的符號連結目錄要點名，系統別名式的連結（/tmp → /private/tmp 那種）不算；可寫模式不照設定的根判範圍；
        分批清單的每一批守不守上限（用跟工具不同的寫法重算）；
        scope 不帶 --apply 不寫、寫了只有那兩行變、其他行逐位元組相同、權限是 600、不該放寬的範圍各自會擋。
驗不到：真的服務在 P1 之後回的 fork 欄位長相（這裡照 fork_layer._fork_ui_meta 的鍵名造）。

寫入：只在系統暫存目錄，跑完刪掉。
"""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
PY = os.environ.get("PYTHON_BIN") or sys.executable
TOOL = SRC / "tools" / "prep_review.py"
sys.path.insert(0, str(SRC / "tools"))
_results: list[bool] = []


def read_only_tools() -> set[str]:
    import ast
    tree = ast.parse((SRC / "fork_layer.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "READ_ONLY_TOOLS" for t in node.targets):
            return {e.value for e in node.value.args[0].elts}
    return set()


def check(ok: bool, label: str, detail: str = "") -> None:
    _results.append(bool(ok))
    print(("OK  " if ok else "FAIL") + " " + label + (f"  〔{detail}〕" if detail and not ok else ""), flush=True)


class FakeService:
    """假的本機服務：/health 與 /activity/events 回什麼由測試隨時換。"""

    def __init__(self) -> None:
        self.health: dict | None = {}
        self.fork: dict | None = None
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/health") and owner.health is not None:
                    body = owner.health
                elif self.path.startswith("/activity/events"):
                    body = {"events": [{"target": "SHOULD-NOT-BE-PRINTED"}], "permission_mode": "full"}
                    if owner.fork is not None:
                        body["fork"] = owner.fork
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run(home: Path, *args: str) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "LOCAL_MCP_", "GEMINI_MCP_"))
           and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env.update(HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([PY, "-B", str(TOOL), *args], env=env, capture_output=True, text=True, timeout=60, cwd=str(home))
    return r.returncode, r.stdout + r.stderr


def line_with(out: str, needle: str) -> str:
    """輸出裡含 needle 的那一行（斷言要看的是那一條訊息自己，不是全文）；沒有回空字串。"""
    return next((ln for ln in out.splitlines() if needle in ln), "")


def fill(path: Path, n_bytes: int) -> Path:
    line = (path.stem + "-" + "x" * 64)[:63] + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(line * max(1, n_bytes // len(line)), encoding="utf-8")
    return path


def prompt_paths() -> None:
    import prep_review as pr

    existing = "/" + sorted(p for p in os.listdir("/") if os.path.isdir("/" + p) and not p.startswith("."))[0]
    text = (
        f"請讀 {existing}/a/prompt.md，照裡面的指示做。\n"
        f"第 1 批（batch_read_files）：{existing}/a/one.md、{existing}/a/two.py（說明）\n"
        f"大檔：\n- {existing}/a/big.py（53 KB）：重點是…\n"
        f"其他可讀：{existing}/a/tests/、~/notes/x.md。再看 {existing}/a/one.md\n"
        f"【不要讀】{existing}/a/skills/、{existing}/a/local.py（沒開放）。根目錄的 .env 不用試。\n"
        f"還有 {existing}/a/scripts/\n"
        "\n"
        f"【限制】監控頁 http://127.0.0.1:8765/activity、/health、/mcp/abc/def 與 start_line／end_line 不是路徑；{existing}/a/after.md 才是。\n"
        "/沒有這個根目錄/x/y.md 也不算。\n"
    )
    to_read, no_read = pr.paths_in_prompt(text)
    want_read = [f"{existing}/a/prompt.md", f"{existing}/a/one.md", f"{existing}/a/two.py", f"{existing}/a/big.py",
                 f"{existing}/a/tests/", "~/notes/x.md", f"{existing}/a/after.md"]
    want_no = [f"{existing}/a/skills/", f"{existing}/a/local.py", f"{existing}/a/scripts/"]
    check(to_read == want_read, "抽路徑：全形標點與括號當邊界、句尾的句點不算、重複的只留一個、網址與不存在的根不算", str(to_read))
    check(no_read == want_no, "抽路徑：「不要讀」那一段到空行或下一個【】為止，裡面的路徑另外歸一組", str(no_read))


def checks(root: Path) -> None:
    home = root / "home"
    bridge, ws, extra, outside = root / "bridge", root / "ws", root / "extra", root / "outside"
    for d in (home, bridge, ws / "sub", extra, outside):
        d.mkdir(parents=True, exist_ok=True)
    fill(ws / "a.md", 1000)
    fill(ws / "b.py", 2000)
    fill(ws / "sub" / "deep.md", 500)
    fill(extra / "c.txt", 800)
    fill(outside / "secret.txt", 600)
    (ws / "link-out.txt").symlink_to(outside / "secret.txt")
    (ws / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    env_file = bridge / ".env"
    service = FakeService()

    def write_env(**values: str) -> None:
        values.setdefault("MCP_PORT", str(service.port))
        env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")

    def write_prompt(body: str) -> Path:
        prompt = ws / "prompt.md"
        prompt.write_text(body, encoding="utf-8")
        return prompt

    def in_sync() -> None:
        roots = [str(Path(os.path.realpath(ws))), str(Path(os.path.realpath(extra)))]
        service.health = {"status": "ok", "mode": "read-only", "read_roots": 2, "unreviewed_tools": 0, "ignored_roots": 0}
        service.fork = {"mode": "read-only", "workspace": roots[0], "read_roots": roots}

    good_prompt = (f"請讀 {ws}/a.md、{ws}/b.py，照裡面的指示做。\n第 1 批：{extra}/c.txt（說明）\n其他可讀：{ws}/sub/\n"
                   f"【不要讀】{outside}/secret.txt、{outside}/deep/。\n\n【限制】監控頁 http://127.0.0.1:8765/activity 不是路徑。\n")
    try:
        # ── 全部對得上 ──
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=str(extra))
        prompt = write_prompt(good_prompt)
        in_sync()
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--deny", str(outside))
        check(rc == 0 and "結果：通過" in out and "5 個都存在、都在範圍內" in out and "逐個相同" in out and "8 個都讀不到" in out,
              "都對得上：exit 0，五段都報通過（要讀 5 個、不該讀 8 個、服務的根逐個相同）", out[-700:])
        check("SHOULD-NOT-BE-PRINTED" not in out, "/activity/events 的活動內容不會被印出來", out[-300:])

        # ── [2] 要讀的路徑 ──
        prompt = write_prompt(good_prompt + f"再讀 {outside}/secret.txt 與 {ws}/沒有這個檔.md、{ws}/link-out.txt、{ws}/blob.bin\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 1 and f"✗ 不在可讀範圍內：{outside}/secret.txt" in out and "MCP_READ_ROOTS 加" in out,
              "要讀的在範圍外：exit 1、點名路徑、寫出要加哪個根", out[-900:])
        check(f"不存在（路徑打錯？）：{ws}/沒有這個檔.md" in out, "要讀的不存在：點名", out[-900:])
        check(f"不在可讀範圍內：{ws}/link-out.txt" in out and "符號連結" in out and str(Path(os.path.realpath(outside / 'secret.txt'))) in out,
              "要讀的是指到外面的符號連結：算範圍外，並寫出實際位置", out[-900:])
        check(f"是二進位檔，工具當不了文字讀：{ws}/blob.bin" in out, "要讀的是二進位檔：點名", out[-900:])
        check("其餘 5 個沒問題" in out and "4 項不通過" in out, "其餘沒問題的有計數，結尾寫幾項不通過", out[-300:])
        prompt = write_prompt(good_prompt)

        # ── [2] 補：提到專案目錄本身（不在範圍內，但底下被點名的都在）只提醒；底下沒有被點名的路徑就照樣不通過 ──
        project = root / "proj"
        (project / "docs").mkdir(parents=True)
        fill(project / "docs" / "notes.md", 300)
        fill(project / "README.md", 300)
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=f"{extra}:{project / 'docs'}:{project / 'README.md'}")
        prompt = write_prompt(f"請評估 {project} 這個專案。\n第 1 批：{project}/README.md、{project}/docs/notes.md\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 0 and f"提到的這個目錄不在可讀範圍內：{project}" in out and "底下有 2 個被點名的路徑在範圍內" in out
              and "不在可讀範圍內：" + str(project) + "　" not in out,
              "提到專案目錄本身：不在範圍內但底下被點名的都在 → 只提醒", out[-600:])
        prompt = write_prompt(f"請評估 {project} 這個專案，也看 {outside}。\n第 1 批：{project}/README.md\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 1 and f"不在可讀範圍內：{outside}" in out, "對照：不在範圍內的目錄底下沒有任何被點名的路徑 → 照樣不通過", out[-600:])
        prompt = write_prompt(f"請評估 {outside}。\n第 1 批：{outside}/secret.txt\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 1 and f"✗ 不在可讀範圍內：{outside}　" in out and f"✗ 不在可讀範圍內：{outside}/secret.txt" in out,
              "對照：目錄底下被點名的路徑自己也不在範圍內 → 目錄照樣不通過（例外只給「底下的都讀得到」的情況）", out[-600:])
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=str(extra))
        prompt = write_prompt(good_prompt)

        # ── [2] 補：經過指到外面的符號連結「目錄」；系統別名式的連結（/tmp → /private/tmp）不算 ──
        (ws / "linkdir").symlink_to(outside)
        alias_parent = root / "sys"
        (alias_parent / "private" / "tmp").mkdir(parents=True)
        fill(alias_parent / "private" / "tmp" / "out.txt", 200)
        (alias_parent / "tmp").symlink_to(alias_parent / "private" / "tmp")
        prompt = write_prompt(f"請讀 {ws}/linkdir/secret.txt、{outside}/secret.txt、{alias_parent}/tmp/out.txt\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        through = line_with(out, f"不在可讀範圍內：{ws}/linkdir/secret.txt")
        check(rc == 1 and f"經過符號連結 {ws}/linkdir" in through and str(Path(os.path.realpath(outside / "secret.txt"))) in through,
              "要讀的路徑經過指到外面的符號連結目錄：點名那個連結與實際位置", out[-900:])
        plain = line_with(out, f"不在可讀範圍內：{outside}/secret.txt")
        check(plain != "" and "符號連結" not in plain, "對照：範圍外的普通路徑不寫符號連結", plain or out[-600:])
        alias = line_with(out, f"不在可讀範圍內：{alias_parent}/tmp/out.txt")
        check(alias != "" and "符號連結" not in alias,
              "對照：經過的連結指在自己所在目錄底下（像 /tmp → /private/tmp）不算指出去", alias or out[-600:])
        (ws / "linkdir").unlink()
        prompt = write_prompt(good_prompt)

        # ── [3] 寫了不要讀、其實在範圍內 ──
        prompt = write_prompt(good_prompt.replace(f"{outside}/deep/", f"{ws}/sub/deep.md"))
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 0 and "其實在可讀範圍內" in out and f"{ws}/sub/deep.md" in out and "1 項提醒" in out,
              "「不要讀」的其實在範圍內：只提醒、不算不通過", out[-600:])
        prompt = write_prompt(good_prompt)

        # ── [4] 不該讀得到的 ──
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--deny", str(extra / "c.txt"), "--deny", str(outside))
        check(rc == 1 and f"讀得到：{extra}/c.txt" in out and f"讀得到：{outside}" not in out,
              "--deny 的路徑在範圍內：exit 1、只點名讀得到的那個", out[-500:])
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=f"{extra}:{bridge}")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 1 and f"讀得到：{bridge}/.env" in out and f"讀得到：{bridge}/activity.jsonl" in out and "7 項不通過" in out,
              "服務自己的目錄被開成根：.env、密鑰、活動紀錄、log 七個都點名", out[-900:])

        # ── [1] 設定本身 ──
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=str(extra), MCP_READ_ONLY="0")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 1 and "可寫模式" in out, "可寫模式：exit 1", out[:400])
        prompt = write_prompt(good_prompt + f"再讀 {outside}/secret.txt\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--deny", str(outside), "--no-live")
        check(rc == 1 and "不在可讀範圍內" not in out and "可寫模式不套用讀取範圍" in out and f"讀得到：{outside}" in out
              and f"讀得到：{bridge}/.env" in out and "都讀不到" not in out,
              "可寫模式：第 2 段不照設定的根判範圍外、第 4 段講明不套用並逐個列出讀得到", out[-900:])
        prompt = write_prompt(good_prompt)
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS="*")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 1 and "✗ MCP_READ_ROOTS=*" in out, "MCP_READ_ROOTS=*：exit 1，這一條本身標成不通過（不是靠後面「該擋的都讀得到」才紅）", out[:400])
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=f"{extra}:{home}")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 1 and "範圍涵蓋整個家目錄或更大" in out, "根涵蓋家目錄：exit 1", out[:500])
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=f"relative/dir:{extra}")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 0 and "不是絕對路徑，被忽略了：relative/dir" in out and "2 個根" in out, "相對路徑的根：提醒並點名，其餘照算", out[:500])
        write_env(MCP_READ_ROOTS=f"{ws}:{extra}")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check("LOCAL_MCP_WORKSPACE 沒寫在這份設定裡" in out and f"工作區：{Path(os.path.realpath(home))}" in out and rc == 1,
              "沒寫工作區：照 start.sh 用家目錄（於是範圍涵蓋家目錄、不通過）", out[:500])
        env_file.write_bytes(b"LOCAL_MCP_WORKSPACE=" + str(ws).encode() + b"\x00\n")
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 2 and "NUL" in out, ".env 有 NUL 位元組：exit 2", out[:300])
        rc, out = run(home, "check", str(ws / "沒有提示檔.md"), "--env", str(env_file))
        check(rc == 2 and "找不到提示檔" in out, "提示檔不存在：exit 2", out[:200])

        # ── [5] 執行中的服務 ──
        write_env(LOCAL_MCP_WORKSPACE=str(ws), MCP_READ_ROOTS=str(extra))
        in_sync()
        service.health["read_roots"] = 3
        service.fork = None
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 1 and "服務回報 3 個根，這份設定是 2 個" in out and "重启服务" in out, "服務的根數不同（舊版服務，只有數目）：exit 1、請使用者重啟", out[-500:])
        in_sync()
        service.fork = None
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 0 and "只比了數目" in out, "舊版服務、數目相同：通過，但講明只比了數目", out[-500:])
        in_sync()
        service.fork["read_roots"] = [str(Path(os.path.realpath(ws))), str(Path(os.path.realpath(outside)))]
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 1 and "服務生效的根跟這份設定不一樣" in out and str(Path(os.path.realpath(outside))) in out and "重启服务" in out,
              "數目相同但內容不同（換了評估對象還沒重啟）：exit 1、點名差在哪", out[-600:])
        in_sync()
        service.health["read_roots"] = "unrestricted"
        service.fork.update(read_roots_unrestricted=True, read_roots=[])
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 1 and "服務目前不限讀取範圍（MCP_READ_ROOTS=*），這份設定是 2 個根" in out and "設定有、服務沒有" not in out
              and "重启服务" in out, "服務不限範圍、設定有根：講明服務不限，不寫成「服務沒有 N 個根」；請使用者重啟", out[-600:])
        in_sync()
        service.health["mode"] = "read-write"
        service.fork.update(read_roots_unrestricted=True, read_roots=[])
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 1 and "服務的存取模式是 read-write" in out and "服務目前不限讀取範圍" not in out,
              "服務是可寫模式（本來就不限範圍）：只報模式不同，不重複報範圍", out[-600:])
        in_sync()
        service.health["mode"] = "read-write"
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 1 and "服務的存取模式是 read-write" in out, "服務是可寫模式、設定是唯讀：exit 1", out[-500:])
        in_sync()
        service.health.update(unreviewed_tools=2, ignored_roots=1)
        rc, out = run(home, "check", str(prompt), "--env", str(env_file))
        check(rc == 0 and "2 個上游新工具還沒審過" in out and "1 項讀取範圍被服務忽略" in out, "服務回報有未審工具、被忽略的根：提醒", out[-500:])
        in_sync()
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--no-live")
        check(rc == 0 and "沒有檢查" in out and "逐個相同" not in out, "--no-live：不連服務、講明沒檢查", out[-300:])
        service.stop()
        rc, out = run(home, "check", str(prompt), "--env", str(env_file), "--timeout", "1")
        check(rc == 1 and "連不上" in out and "start.sh" in out, "服務沒在跑：exit 1、說要由使用者起", out[-400:])
    finally:
        try:
            service.stop()
        except Exception:  # noqa: BLE001
            pass


def batch_groups(out: str) -> list[list[str]]:
    """分批清單裡每一批的路徑：標題行「第 N 批（…）：」之後連續的「  - 路徑」行（大檔那段是不縮排的「- 」，不算）。"""
    groups: list[list[str]] = []
    current: list[str] | None = None
    for ln in out.splitlines():
        if re.match(r"^第 \d+ 批", ln):
            current = []
            groups.append(current)
        elif current is not None and ln.startswith("  - "):
            current.append(ln[4:])
        else:
            current = None
    return groups


def batches(root: Path) -> None:
    home = root / "home"
    home.mkdir(exist_ok=True)
    d = root / "pick"
    small = [fill(d / f"s{i}.md", 5000) for i in range(1, 7)]
    mid = fill(d / "mid.txt", 18000)
    code = fill(d / "code.py", 25000)
    notes = fill(d / "notes.md", 30000)
    dump = fill(d / "dump.txt", 70000)
    (d / "image.bin").write_bytes(b"\x00" * 4000)
    fill(d / ".git" / "config", 100)
    fill(d / "__pycache__" / "x.pyc", 100)
    rc, out = run(home, "batch", str(d))
    lines = out.splitlines()
    groups = batch_groups(out)
    listed = [p for g in groups for p in g]
    # 2026-12-21：原本一批的路徑用「、」接成一行，六個絕對路徑就是八百多個字元，網頁 AI 要從一長行裡抽成陣列
    titles = [ln for ln in lines if re.match(r"^第 \d+ 批", ln)]
    check(bool(titles) and all(ln.endswith("：") for ln in titles) and "、/" not in out,
          "分批：一個檔一行（標題行後面不接路徑、路徑之間沒有頓號）", "\n".join(titles)[:400])

    def est(p: str) -> int:        # 跟工具不同的寫法重算：讀成文字數行數
        text = Path(p).read_text(encoding="utf-8")
        return len(text.encode()) + len(text.splitlines()) * 8 + 180

    check(rc == 0 and len(groups) == 2, "分批：6 個 5 KB 加 1 個 18 KB → 手算是 2 批", f"rc={rc} {len(groups)} 批\n{out[:600]}")
    check(sorted(listed) == sorted(str(p.resolve()) for p in small + [mid]), "分批：小檔每個恰好出現一次，大檔與二進位不在批次裡", str(listed))
    check(all(len(g) <= 6 and sum(est(p) for p in g) <= 50 * 1024 for g in groups), "分批：每批不超過 6 個、估計合計不超過 50 KB（獨立重算）",
          str([(len(g), sum(est(p) for p in g)) for g in groups]))
    check(all([est(p) for p in g] == sorted(est(p) for p in g) for g in groups), "分批：每批裡面由小到大", str(groups))
    big = {ln.split("（", 1)[0][2:]: ln for ln in lines if ln.startswith("- ")}
    check(set(big) == {str(p.resolve()) for p in (code, notes, dump)}, "大檔：超過 20 KB 的三個各列一次", str(sorted(big)))
    outline = 'mode="outline"'
    check(outline in big.get(str(code.resolve()), "") and outline in big.get(str(notes.resolve()), "")
          and "search_files" in big.get(str(dump.resolve()), "") and outline not in big.get(str(dump.resolve()), ""),
          "大檔：程式檔與 Markdown 先看大綱，其他格式先搜尋", "\n".join(big.values()))
    # 清單會原樣貼進提示檔給網頁 AI：裡面點名的工具都要是唯讀模式現在真的有的（上游 v2.0 把 batch_read_files／get_file_outline
    # 併進 read_file 之後，這支照舊印舊名字，2026-12-11 才發現）。名單從 fork_layer.py 的原始碼取，不 import（import 有副作用）。
    # 先拿掉暫存目錄的路徑：mkdtemp 的隨機名字有底線，偶爾長得像工具名（2026-12-25 抽到 wwy_wuif 紅過一次）
    named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", out.replace(str(root), ""))) - {"start_line", "end_line"}
    check(bool(named) and named <= read_only_tools(), "清單點名的工具都在唯讀名單裡（上游改名時這格會紅）",
          f"不在名單：{sorted(named - read_only_tools())}")
    check("要分段" in big.get(str(dump.resolve()), "") and "可以整份" in big.get(str(code.resolve()), ""), "大檔：估計超過 64 KB 的註明要分段，沒超過的可以整份讀",
          "\n".join(big.values()))
    check("image.bin" in out and "二進位" in out and ".git" not in out and "__pycache__" not in out,
          "二進位檔另外註明沒列；.git 與 __pycache__ 不展開", out[-400:])
    # 兩個上限各自要有一組「只有它擋得住」的輸入：上面那組兩個上限同時成立，拿掉任何一個結果都不變
    many = [fill(root / "many" / f"m{i}.md", 1000) for i in range(1, 9)]
    rc, out = run(home, "batch", *[str(p) for p in many])
    sizes = [len(g) for g in batch_groups(out)]
    check(rc == 0 and sizes == [6, 2], "分批：8 個 1 KB（合計遠低於位元組上限）→ 只靠「每批 6 個」切成 6＋2", f"{sizes}\n{out[:300]}")
    heavy = [fill(root / "heavy" / f"h{i}.txt", 19000) for i in range(1, 4)]
    rc, out = run(home, "batch", *[str(p) for p in heavy])
    sizes = [len(g) for g in batch_groups(out)]
    check(rc == 0 and sizes == [2, 1], "分批：3 個 19 KB（個數遠低於上限）→ 只靠「每批 50 KB」切成 2＋1", f"{sizes}\n{out[:300]}")
    padded = [fill(root / "padded" / f"p{i}.txt", 16000) for i in range(1, 4)]
    raw_total = sum(p.stat().st_size for p in padded)
    rc, out = run(home, "batch", *[str(p) for p in padded])
    sizes = [len(g) for g in batch_groups(out)]
    check(rc == 0 and raw_total <= 50 * 1024 and sum(est(str(p)) for p in padded) > 50 * 1024 and sizes == [2, 1],
          "分批：3 個 16 KB，檔案合計沒超過 50 KB、加上行號的估計才超過 → 切成 2＋1（算的是回傳的大小，不是檔案大小）",
          f"{sizes} 檔案合計 {raw_total}")
    listing = root / "list.txt"
    listing.write_text(f"# 註解\n{small[0]}\n\n{mid}\n", encoding="utf-8")
    rc, out = run(home, "batch", "--from", str(listing), str(small[1]))
    got = batch_groups(out)
    check(rc == 0 and len(got) == 1 and len(got[0]) == 3, "--from 清單檔：註解與空行不算，跟直接給的合在一起", out[:400])
    rc, out = run(home, "batch", str(d / "沒有.md"))
    check(rc == 2 and "不存在" in out, "給的路徑不存在：exit 2", out[:200])
    rc, out = run(home, "batch")
    check(rc == 2, "沒有給任何輸入：exit 2", out[:200])


def scopes(root: Path) -> None:
    """scope：設定檔裡放一行「不該印出來」的值、註解、空行、CRLF 行，改完拿原檔逐行比。"""
    home, bridge, ws, box, other, more = (root / f"s-{n}" for n in ("home", "bridge", "ws", "box", "other", "more"))
    drafts = box / "_drafts"
    for d in (home / ".ssh", bridge, ws, drafts, other, more):
        d.mkdir(parents=True, exist_ok=True)
    env_file = bridge / ".env"
    single = other / "one.md"
    single.write_text("x", encoding="utf-8")
    body = ("# 說明：第一行是註解\n\nMCP_PORT=8765\r\n"
            f"LOCAL_MCP_WORKSPACE={ws}\n#MCP_READ_ROOTS=/old/example\nMCP_READ_ROOTS={box}:{single}\n"
            f"MCP_API_KEY='SHOULD-NOT-BE-PRINTED = x'\nMCP_DRAFT_DIR={drafts}\n# 最後一行沒有換行").encode()

    def reset(raw: bytes = body, mode: int = 0o600) -> None:
        if env_file.is_symlink() or env_file.exists():
            env_file.unlink()
        env_file.write_bytes(raw)
        env_file.chmod(mode)

    def state() -> tuple[bytes, int]:
        return env_file.read_bytes(), env_file.stat().st_mode & 0o777

    def scope(*args: str) -> tuple[int, str]:
        return run(home, "scope", "--env", str(env_file), *args)

    def refused(label: str, args: list[str], needle: str, raw: bytes = body, code: int = 1) -> None:
        reset(raw)
        before = state()
        rc, out = scope(*args, "--apply")
        check(rc == code and needle in out and state() == before, f"擋下、設定檔一個位元組都沒變：{label}", f"rc={rc} {out[-400:]}")

    reset()
    rc, out = scope()
    check(rc == 0 and str(ws) in out and str(box) in out and str(single) in out and state() == (body, 0o600), "不給參數：只印現在的工作區與讀取根", out)
    check("SHOULD-NOT-BE-PRINTED" not in out and "MCP_API_KEY" not in out, "其他設定的值與名稱都不印", out)
    rc, out = scope("--add", str(more))
    check(rc == 0 and "還沒寫" in out and str(more) in out and state() == (body, 0o600), "沒帶 --apply：印差別、不寫", out)

    rc, out = scope("--workspace", str(other), "--add", str(more), "--remove", str(single), "--apply")
    raw, mode = state()
    old, new = body.split(b"\n"), raw.split(b"\n")
    changed = [i for i, (a, b) in enumerate(zip(old, new)) if a != b]
    check(rc == 0 and len(old) == len(new) and changed == [3, 5], "--apply：只有工作區與讀取根那兩行變，其他行逐位元組相同（含 CRLF、註解、結尾沒有換行）", f"rc={rc} {changed} {out[-300:]}")
    check(new[3] == f"LOCAL_MCP_WORKSPACE={other}".encode() and new[5] == f"MCP_READ_ROOTS={box}:{more}".encode(), "--apply：兩行的內容是加減之後的結果、順序保留", str(new[3:6]))
    check(mode == 0o600 and not [p for p in bridge.iterdir() if p.name != ".env"], "--apply：權限還是 600、沒有留下暫存檔", str(sorted(p.name for p in bridge.iterdir())))
    check("SHOULD-NOT-BE-PRINTED" not in out, "--apply 的輸出也不印其他設定的值", out)

    reset(mode=0o644)
    rc, out = scope("--add", str(more), "--apply")
    check(rc == 0 and state()[1] == 0o600 and "644" in out, "原本權限是 644：寫完變 600，並講出來", out[-300:])
    reset()
    rc, out = scope("--root", str(box), "--root", str(more), "--apply")
    check(rc == 0 and f"MCP_READ_ROOTS={box}:{more}\n".encode() in state()[0], "--root：整組換掉", out[-300:])
    reset()
    rc, out = scope("--add", str(box) + "/", "--apply")
    check(rc == 0 and state() == (body, 0o600) and "已經有" in out, "加一個已經有的（多一條斜線）：不重複加、內容不變", out[-300:])
    reset(b"MCP_PORT=1\n" + f"LOCAL_MCP_WORKSPACE={ws}\n".encode())
    rc, out = scope("--add", str(more), "--apply")
    check(rc == 0 and state()[0] == b"MCP_PORT=1\n" + f"LOCAL_MCP_WORKSPACE={ws}\nMCP_READ_ROOTS={more}\n".encode(), "原本沒有讀取根那一行：加在檔尾", str(state()[0]))

    crlf = body.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    reset(crlf)
    rc, out = scope("--workspace", str(other), "--add", str(more), "--apply")
    check(rc == 0 and state()[0].count(b"\n") == state()[0].count(b"\r\n") == crlf.count(b"\r\n"), "整份是 Windows 行尾：改過的那兩行也保留行尾", str(state()[0])[-200:])

    refused("範圍會涵蓋服務自己的設定與密鑰", ["--add", str(bridge)], "讀得到服務自己的")
    refused("範圍會涵蓋上一層（連帶涵蓋服務目錄）", ["--workspace", str(root)], "讀得到服務自己的")
    refused("範圍涵蓋整個家目錄", ["--add", str(home)], "家目錄")
    refused("範圍指到放金鑰的目錄", ["--add", str(home / ".ssh")], ".ssh")
    refused("收件目錄掉出範圍", ["--remove", str(box)], "收件目錄")
    refused("路徑不存在", ["--add", str(root / "nope")], "不存在")
    refused("相對路徑", ["--add", "some/dir"], "絕對路徑")
    refused("路徑裡有冒號（清單的分隔）", ["--add", str(more) + ":" + str(other)], "冒號")
    refused("要拿掉的不在清單裡", ["--remove", str(more)], "不在")
    refused("工作區是檔案不是目錄", ["--workspace", str(single)], "不是目錄")
    refused("同一個設定出現兩次", ["--add", str(more)], "2 次", raw=body.replace(b"#MCP_READ_ROOTS=/old/example", b"MCP_READ_ROOTS=/old/example"), code=2)
    refused("設定檔不是 UTF-8", ["--add", str(more)], "UTF-8", raw=body + b"\xff\xfe", code=2)
    refused("--root 跟 --add 一起給", ["--root", str(box), "--add", str(more)], "--root", code=2)
    real = bridge / "real.env"
    real.write_bytes(body)
    env_file.unlink()
    env_file.symlink_to(real)
    rc, out = scope("--add", str(more), "--apply")
    check(rc == 2 and "連結" in out and env_file.is_symlink() and real.read_bytes() == body, "設定檔是符號連結：不寫（換名會把連結換成實體檔）", out[-300:])
    real.unlink()

    # 命令列碰不到的兩格：看過之後、寫之前檔案又被改；寫完讀回來跟預期不同要還原
    import env_scope
    env_file.unlink()
    reset()
    plan = env_scope.build(env_file, (), add=[str(more)])
    env_file.write_bytes(body + b"\nMCP_NEW=1")
    try:
        env_scope.write(env_file, plan)
        refused_late = False
    except env_scope.ScopeError as exc:
        refused_late = "又被改了" in str(exc)
    check(refused_late and env_file.read_bytes() == body + b"\nMCP_NEW=1", "看過之後檔案又被改：不寫，不蓋掉別人剛加的那行")
    reset()
    plan = env_scope.build(env_file, (), add=[str(more)])
    real_replace, calls = env_scope._replace, []

    def flaky(path: Path, raw: bytes) -> None:
        calls.append(raw)
        real_replace(path, raw + b"garbage" if len(calls) == 1 else raw)

    env_scope._replace = flaky
    try:
        env_scope.write(env_file, plan)
        restored = False
    except env_scope.ScopeError as exc:
        restored = "還原" in str(exc)
    finally:
        env_scope._replace = real_replace
    check(restored and state() == (body, 0o600), "寫完讀回來跟預期不同：還原成原本的內容與權限", str(len(calls)))


def cli_contract(root: Path) -> None:
    home = root / "home"
    home.mkdir(exist_ok=True)
    rc, out = run(home, "--help")
    check(rc == 0 and "不寫任何檔" in out and all(w in out for w in ("check", "batch", "mask", "scope")), "--help：第一段寫明誰會寫檔，列出四個子命令", out[:300])
    rc, out = run(home, "check", "--help")
    check(rc == 0 and "結束碼" in out and "--deny" in out and "分批" not in out.split("結束碼")[0][-200:], "check --help：只印這個子命令的說明", out[:300])
    rc, out = run(home, "batch", "--help")
    check(rc == 0 and "--from" in out and "--deny" not in out, "batch --help：只印這個子命令的說明", out[:300])
    rc, out = run(home, "scope", "--help")
    check(rc == 0 and "--apply" in out and "結束碼" in out and "--deny" not in out, "scope --help：只印這個子命令的說明", out[:300])
    rc, out = run(home, "check", "x.md", "--nope")
    check(rc == 2 and "--nope" in out, "不認得的參數：exit 2 並點名", out[-200:])
    rc, out = run(home, "check", "x.md", "--no-liv")
    check(rc == 2, "參數縮寫不接受（--no-liv 不會被當成 --no-live）", out[-200:])


def main() -> int:
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="mcp-prep-")))
    try:
        prompt_paths()
        cli_contract(root)
        checks(root)
        batches(root)
        scopes(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    passed = sum(_results)
    print(f"\ntest_prep_review.py: {passed}/{len(_results)} 通過")
    return 0 if _results and all(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
