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

## 讀檔允許清單（2026-12-07）

唯讀模式下，工具只讀得到「允許的根」裡的東西：

- 工作區（`LOCAL_MCP_WORKSPACE`）一定在裡面。
- 其他的寫在 `.env` 的 `MCP_READ_ROOTS`，用冒號隔開的絕對路徑，可以是目錄也可以是單一檔。
- 沒設就只有工作區。只有整個值恰好是 `*` 才不限制。
- 相對路徑的項目會被忽略，啟動時印出來。打錯只會變嚴。

比對用的是解開所有 symlink 之後的位置。所以工作區裡的 symlink 指到外面讀不到，外面的 symlink 指進工作區讀得到。

啟動時 `mcp-server.log` 開頭會印出實際生效的根；啟動畫面有一行「可讀範圍：N 個根」。把整個家目錄列進去會有警告。

### 兩層

1. **入口**：模型給路徑的工具先檢查，回一句「不在允許讀取的範圍內」。
2. **咽喉**（`read_guard.py`）：在替遠端請求做事的期間，所有開檔、列目錄、開 sqlite、起子行程都會被檢查，不在範圍內就當成讀不到。skill、記憶、Antigravity 紀錄這些工具自己去掃家目錄的路徑靠這一層。被擋的每一次在 `mcp-server.log` 留一行 `[read-guard] blocked …`（只有路徑，沒有內容）。

子行程只准兩種：`sips`（縮圖，路徑參數都要在範圍內）與 `git` 的兩條固定命令（看狀態、看最近五筆提交）。git 會自己往上找版控庫，所以還要求它找到的那個版控庫整個在範圍內，否則不跑。例如把 `~/.claude` 底下的記憶目錄列為根時，交接工具對那個目錄不會印 git 資訊，因為它所在的版控庫是整個 `~/.claude`。

### 會遇到的情況

- **有些 skill 列不出來**：`~/.claude/skills` 裡指到別處的（不在工作區裡的那幾個）會消失。要用就把它實際所在的目錄加進 `MCP_READ_ROOTS`。
- **規則提醒只列讀得到的檔**：不在範圍內的規則檔不會出現在提醒與索引裡。
- **工作區是 linked worktree 或 submodule 時，交接工具不印 git 資訊**：這種目錄的 `.git` 是一個檔，指到別處的版控庫。現在不分指到哪裡一律不跑 git（指回範圍內的也是），log 會寫 `git repository … is not inside the allowlist`，工具的回覆裡只是少了 git 那一段。工作區用一般的 clone 就不會遇到。
- **版控庫的設定把 git 帶到別處時也不跑 git**：`.git` 裡有 `commondir`，或 `.git/config`、`.git/config.worktree` 裡的 `core.worktree` 指到範圍外（2026-12-07 第二輪審查補的）。
- **家目錄第一層的規則檔（`~/CLAUDE.md`、`~/AGENTS.md` 這類）列為根之後讀得到，但規則索引與規則提醒不會列它**：索引是靠列家目錄找這些檔的，而家目錄本身不在範圍內。`~/.claude/CLAUDE.md` 這種固定位置的不受影響。要讓它出現在索引裡就把它寫進 `LOCAL_MCP_RULE_FILES`。
- **路徑的寫法跟根不一樣時會被拒**：大小寫不同，或中文以外帶重音的字用了另一種 Unicode 組合方式（NFC／NFD），即使檔案系統認得是同一個檔也會回「不在允許讀取的範圍內」。只會變嚴。
- **改了工具呼叫 git 的方式**：不在那兩條固定命令裡就會被擋，log 會寫 `git arguments not in the fixed list`。要改 `read_guard.py` 的 `_GIT_ARGV`。

### 沒有管到的

- 只在唯讀模式有效。可寫模式有 `run_command`，任何清單都繞得過，所以可寫模式不啟用，啟動時會講明。
- 看得到「存不存在、多大、連結指到哪」：工作區裡若有 symlink 指到外面，列目錄時看得到名字與目標的大小。內容讀不到。
- 不防本機上已經能寫檔的人（硬連結、把版控庫的設定指到別處）。版控庫這一項擋了兩種最直接的（`commondir`、寫在版控庫自己設定檔裡的 `core.worktree`），其餘沒擋：借用別處的物件（alternates）、設定檔再引入別的設定檔、`core.fsmonitor` 指定的程式。
- Windows 沒測。

### 從上游合併之後

新的唯讀工具照慣例把檔案工作丟到工作執行緒（`asyncio.to_thread`）就好。就算沒照做，只要是經 MCP 的工具或資源呼叫進來的，咽喉層都管得到。`@mcp.custom_route` 加的 HTTP 端點不在保護範圍內，不要在那裡讀檔。

### 測試

```bash
.venv/bin/python tests/test_read_only.py
.venv/bin/python tests/test_rule_reminder.py
.venv/bin/python tests/test_read_roots.py
```

`test_read_roots.py` 用金絲雀：在範圍外的檔、提交訊息、檔名裡放唯一字串，起真的服務把每個入口打一遍，回傳出現那些字串就是漏了。

會在暫存副本上起真的服務、用 MCP 用戶端連進去試寫檔與跑命令，不碰這裡的密鑰與設定。
`SERVER_DIR=<另一棵原始碼>` 可以拿別的版本跑同一支（改動前的版本 21 格裡只有 7 格過）。
驗不到的：Gemini 網頁端實際顯示的工具清單與權限畫面、Cloudflare 隧道那一段。
