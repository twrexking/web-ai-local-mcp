# 這個 fork 跟上游的差異

上游：`729-chazi/web-ai-local-mcp`。這裡只記 fork 自己加的東西，其餘看上游的 README。

## 唯讀模式（2026-12-07）

預設唯讀。唯讀時下面這些工具不註冊，網頁端的工具清單裡沒有，硬呼叫會回未知工具：

- `write_file`、`edit_file`
- `run_command`、`start_background_command`、`stop_background_job`
- `save_project_memory`
- `run_admin_command`（就算開了 `MCP_ALLOW_GUI_SUDO` 也一樣）

開關是環境變數 `MCP_READ_ONLY`，寫在 `.env`：

| 值 | 模式 |
|---|---|
| 沒設、空值、`1`、`true`、任何看不懂的值 | 唯讀 |
| `0`、`false`、`no`、`off`（不分大小寫） | 可寫 |

打錯字會落在唯讀那一側。判準只有 `server.py` 的 `_resolve_read_only()` 一處，`start.sh` 是從 `/health` 讀回來顯示的。

現在是哪個模式，看三個地方都行：啟動畫面的「存取模式」那一行、`mcp-server.log` 的 `Access mode:`、`curl http://127.0.0.1:8765/health` 的 `mode`。

### 唯讀沒有管到的

- **讀檔沒有範圍限制。** 這個帳號讀得到的檔它都讀得到，內容會送到網頁 AI 的雲端。客戶資料目錄不要透過它讀。
- 遮罩只比對 `.env.secrets` 裡列的值，不認證號、姓名、設定檔裡的帳密。
- 沒有 `run_command` 之後，唯讀的命令（看版本歷史、全文搜尋）也跑不了。

### 從上游合併之後

上游新增會改東西的工具時，註冊要用 `@_mutating_tool(annotations=...)`，不要用 `@mcp.tool`。
忘了換也不會漏：唯讀模式起服務前會列出所有工具，只要有一個沒標 `read_only_hint=True` 就拒絕啟動（結束碼 3，訊息點名是哪個）。看到那個訊息就是該換註冊方式的時候。

## 工作區直接指到一個 repo 時也會提醒讀規則（2026-12-07）

上游的設計是 `LOCAL_MCP_WORKSPACE` 指到放很多專案的母目錄，所以判「哪個是專案根」時把工作區自己排除在外。
把它直接指到單一 repo（例如 `LOCAL_MCP_WORKSPACE=/Users/<你>/git/myharness`）時，讀檔永遠不會帶「請先讀 AGENTS.md／CLAUDE.md」與記憶的提醒，也沒有任何訊號。

fork 改成：工作區自己有 `.git` 或規則檔時，它就是專案根。工作區是母目錄時行為不變；工作區既不是 repo 也沒有規則檔時照舊不提醒。
另外，規則檔是 symlink 指到同一份時（`AGENTS.md` → `CLAUDE.md`）提醒只列一次。

提醒只是一句話，模型讀不讀由它決定。`CLAUDE.md` 裡用 `@路徑` 引入的其他檔不會自動展開，要模型自己再去讀。

測試 `tests/test_rule_reminder.py`（改之前的版本 6 格過 3 格）。

### 測試

```bash
.venv/bin/python tests/test_read_only.py
.venv/bin/python tests/test_rule_reminder.py
```

會在暫存副本上起真的服務、用 MCP 用戶端連進去試寫檔與跑命令，不碰這裡的密鑰與設定。
`SERVER_DIR=<另一棵原始碼>` 可以拿別的版本跑同一支（改動前的版本 21 格裡只有 7 格過）。
驗不到的：Gemini 網頁端實際顯示的工具清單與權限畫面、Cloudflare 隧道那一段。
