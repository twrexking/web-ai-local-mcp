# 這個 fork 跟上游的差異

上游：`729-chazi/web-ai-local-mcp`。這裡只記 fork 自己加的東西，其餘看上游的 README。

## 程式放在哪（2026-12-08 起）

fork 加的邏輯集中在三個自己的檔，上游的檔盡量不動：

| 檔 | 內容 |
|---|---|
| `fork_layer.py` | 唯讀模式、已審工具名單、入口檢查、規則提醒的修正、啟動自檢、對上游幾條路由的處置 |
| `read_guard.py` | 讀檔允許清單的咽喉層（audit hook） |
| `safety.py` 檔尾 | 允許清單的判準 `is_within_read_roots()`（附加在上游檔的最後） |

`server.py` 裡只有兩行是 fork 的（搜尋 `fork_layer`）：

- **接點 A**，import 區之後：`MCPServer = fork_layer.guarded(MCPServer)`
- **接點 B**，`def main()` 之前：`fork_layer.install(globals())`

上游的 `mcp = MCPServer(...)`、每個 `@mcp.tool(...)`、每個 `@mcp.custom_route(...)` 都是上游原樣。
`start.sh` 多了一段：從 `/health` 讀回存取模式來顯示，讀不到就不開隧道。`.env.example` 多了兩個設定的說明。

搬之前 `server.py` 對上游的差異是 221 行、28 個區塊，試合併 14 筆上游提交有 3 處衝突；搬之後是 9 行，衝突 0。

## 唯讀模式（2026-12-07；2026-12-08 改成名單制）

預設唯讀。唯讀模式只註冊這七個工具，其餘的在網頁端的工具清單裡沒有，硬呼叫會回未知工具（另有 fork 自己的三支讀取工具，以及設了 `MCP_DRAFT_DIR` 才有的 `submit_draft`，見後面各節）：

`list_files`、`read_file`、`read_image`、`search_files`、`skills`、`read_project_memory`、`read_handoff`

上游 v2.0（2026-12-11 合併）把工具從 35 支併成 20 支，原本的十二個唯讀工具變成上面七個，功能沒少：

| v2.0 之前 | 現在 |
|---|---|
| `get_file_info`、`get_file_outline`、`batch_read_files` | `read_file(mode="info")`、`read_file(mode="outline")`、`read_file(files=[...])` |
| `batch_search_files`（之前排除） | `search_files(queries=[...])`；另有新的 `mode="files"`、`mode="symbols"` |
| `list_skills`、`read_skill` | `skills(query=...)`、`skills(name=...)` |
| `list_project_memory` | `read_project_memory`（不帶 `memory_id`） |
| `get_recent_handoff` | `read_handoff(action="recent")`；`load`／`list` 讀跨帳號接力快照（見下面） |

一個工具要同時符合兩件事才會被註冊：上游把它標成唯讀，**而且**名字在 `fork_layer.py` 的 `READ_ONLY_TOOLS` 裡。
名單上每一個都是讀過程式才列的。所以：

- 寫檔、跑命令、存記憶的工具（`write_file`、`edit_file`、`run_command`、`control_background_job`、`save_project_memory`、`write_handoff`、`worktree_manage`、`swarm_board`、`run_admin_command`）不註冊，就算開了 `MCP_ALLOW_GUI_SUDO` 也一樣。
- 上游之後新增的工具預設不出現，不管上游把它標成什麼。啟動時會印一行 `NEW tool(s) annotated read-only but not reviewed yet`，點名還沒看過的。
- 讀過、決定不要的寫在 `READ_ONLY_EXCLUDED`，啟動時就不再提它。現在有五個：
  - `wait_background_job`（v2.0，原 `get_background_job`、`list_background_jobs`）：唯讀模式起不了背景工作，沒有東西可等。
  - `capture_simulator`（上游 v1.7.x）：上游標成唯讀，實際會建目錄、刪舊截圖、起 `xcrun simctl`、寫 PNG。
  - `capture_web_page`（v2.0）：用 node 起無頭 Chrome 打開一個網址截圖。不是讀本機檔，咽喉層也會擋那個子行程。
  - `ask_local_ai`（原 `run_local_subagents`，v1.15 改名）：把提示與檔案送到另一個 AI 帳號（AI Studio 網頁或第二個 Gemini 帳號），還會起 node／Chrome。
  - `inspect_project`（上游 v1.11）：跑的 git 命令不在 `read_guard._GIT_ARGV` 裡，唯讀模式下 Git 那段一定空白；其餘就是列目錄＋規則檔＋記憶標題，用既有工具做得到。
- 2026-12-09 排除的 `batch_search_files` 在 v2.0 併進 `search_files(queries=)`，沒辦法只排除那個用法，所以改成在清單層擋範圍外的資料夾（見下面 v2.0 那段）。當時另一個排除理由「4 執行緒比逐支慢」上游沒改，只是慢、不是安全問題。

開關是環境變數 `MCP_READ_ONLY`，寫在 `.env`：

| 值 | 模式 |
|---|---|
| 沒設、空值、`1`、`true`、任何看不懂的值 | 唯讀 |
| `0`、`false`、`no`、`off`（不分大小寫） | 可寫 |

打錯字會落在唯讀那一側。判準只有 `fork_layer.py` 的 `_resolve_read_only()` 一處，`start.sh` 是從 `/health` 讀回來顯示的。

現在是哪個模式，看三個地方都行：啟動畫面的「存取模式」那一行、`mcp-server.log` 的 `Access mode:`、`curl http://127.0.0.1:8765/health` 的 `mode`。

### 唯讀模式對上游其他功能的處置

- **呼叫時再看一次名單**：啟動自檢只在起服務前跑一次，所以每次工具呼叫進來時還會再比對名單，不在名單上的一律當成未知工具（2026-12-08 審查：啟動之後才被塞進去的工具原本呼叫得到）。
- **工具自己的描述與回覆**也是給模型看的文字：`read_image` 的描述在唯讀模式換成不提視覺命令的版本（`READ_ONLY_TOOL_DESCRIPTIONS`）；專案一筆記憶都沒有時，上游的回覆最後一句會叫模型用 `save_project_memory`，唯讀模式拿掉那一句（只動那個三行的空回覆，有記憶條目時原樣回）。
- **給模型的指示與服務描述**：唯讀模式用 `fork_layer.read_only_instructions()` 自己的一份。上游的文字會叫模型主動存記憶、起背景命令、截模擬器畫面，那些工具唯讀模式都沒有。上游改指示時這一份不會自動跟上，`tools/upstream_check.py` 會提醒。
- **`LOCAL_MCP_VISION_CMD`**（上游 v1.7.0：`read_image` 把圖交給一支本機命令去看）：唯讀模式忽略這個設定，啟動時印一行說明。那支命令通常是另一個雲端模型的命令列工具，等於把圖再送到別處。
- **`/activity/rollback`**（監控頁的「撤銷改動」）：唯讀模式一律回 403。它能還原的只有 `write_file`、`edit_file` 留下的快照，唯讀模式本來就沒有。
- **`/activity/restart`**（監控頁的「熱重啟」）：可用，而且會套用目前的 `.env`，見下一節。
- **上游 v1.12.0 合併（2026-12-09）**：
  - 新路由 `/activity/permission`、`/activity/confirm-mode`、`/activity/approval`、`/scripts/gemini-mcp-auto-resume.user.js` 都先過 `is_local_only_request`（POST 另要同源）。前三條改的是權限檔位、高危確認開關與待批准佇列，唯讀模式本來就沒有寫入工具，不會因此變寬，不進 `route_refusal()`。
  - 新工具的決定：開 `get_file_info`、`get_file_outline`、`batch_read_files`，排除 `run_local_subagents`、`batch_search_files`、`inspect_project`（理由在上面排除清單）。
  - `batch_read_files` 的入口檢查分兩層：`_wrap_batch_read()` 先把範圍外的檔挑出來各回一句拒絕、只把範圍內的交給上游（全在範圍外就不呼叫上游）；`_read_file_body` 也在 `ENTRY_POINTS` 裡，當第二層。要先挑的原因：上游整批只記一筆活動紀錄，目標是第一個檔、狀態固定 ok，第一個檔在範圍外時監控頁會出現一筆「範圍外、成功」（2026-12-09 測試抓到）。突變：只拿掉第一層，只有活動紀錄那格紅、拒絕訊息照樣出現；兩層都拿掉，三格紅。
  - `batch_read_files` 的排序（2026-12-09，同一層 `_wrap_batch_read()`，兩種模式都做；**2026-12-11 拿掉排序**，見下面 v2.0 那段，其餘照舊）：先取上游會讀的前 6 個（拒絕某一個不會把第 7 個補進來，超過的回一句「其餘 N 個沒讀」），再由小到大排才交給上游。上游的預算照「剩下的 ÷ 剩下的檔數」從前往後分，大檔排前面會被切、後面的小檔把預算剩下來。指定 `start_line`＋`end_line` 的項目用「行數 × 200 位元組」估（上限是檔案大小；200 是猜的，猜大只會排得比較後面、分到比較多）。被切時「从第 N 行继续」那行提示會被上游照位元組一起切掉：包裝層看到切斷的記號就補一行「用 read_file 從 start_line=N 接著讀」（2026-12-09，`_with_resume_hints()`），N 是那一段最後顯示的行號——那一行可能只有一半，所以指它本身、不是下一行。
  - `batch_read_files` 有檔被擋時（2026-12-09）：回覆第一行寫「本批幾個：讀取幾個、攔截幾個」（上游那句「共 1 个文件」讀起來像全部讀完了），拒絕說明只寫一次、被擋的路徑列在最後（`_denied_note()`）。之前是每個被擋的檔各貼一遍同樣的說明。活動紀錄照舊每個被擋的檔一筆。

- **上游 v2.0.1 合併（2026-12-11，上游 40 筆）**：
  - **啟動方式變了，fork 的啟動掛載點整段沒跑**：v2.0 的 `main()` 不再呼叫 `mcp.run()`，改成自己組 `mcp.streamable_http_app()` 交給 uvicorn。fork 原本只掛在 `run()` 上，於是啟動自檢、印存取模式、**裝咽喉層**全部沒發生，唯讀模式只剩入口檢查那一層，測試裡 `search_files`、`read_project_memory`、skill 資源都讀到了範圍外的金絲雀。自檢本身也沒跑，所以沒有拒絕啟動。修法兩道：`guarded()` 另外掛 `streamable_http_app()` 與 `sse_app()`（`run()` 最後也會走到這兩個，只跑一次）；唯讀模式在 `before_serving()` 跑完之前，每個工具／資源／prompt 呼叫一律拒絕（`_refuse_if_not_checked()`）。上游下次再換啟動方式，結果是「不服務」而不是「沒有咽喉層照樣服務」；`test_read_only.py` 的 3h 用一個繞過所有掛載點的變體驗這件事。
  - **工具名單**：照上面的對照表換成七個。入口檢查的函式都還在、路徑參數名沒變；活動紀錄的工具名改成模型實際呼叫的那個（`skills`、`read_handoff`、`read_file`…）。
  - **`search_files` 的三條新路**：`queries=` 每組可以帶自己的 `path`，上游用執行緒直接跑搜尋本體；`mode="symbols"` 走 `_search_and_read_sync`；`mode="files"` 從工具本體裡定義的閉包直接呼叫 `_search_files_only_body`。咽喉層會把範圍外的變成「查無」，讀起來像答案，所以三條都在入口擋：`_wrap_batch_search()` 跟 `_wrap_batch_read()` 一樣在清單層挑掉範圍外的組（每組的資料夾＝自己的 `path`，沒有就用外層的，跟上游取法相同）；另外兩個進 `ENTRY_POINTS`。閉包換不掉，它在被擋之後還會自己記一筆 ok 的活動紀錄，所以 `_search_files_only_body` 被擋時設一個旗標，`install()` 包過的 `record_activity` 看到就略過下一筆。
  - **`read_file(files=)` 的 info／outline 項目**走 `_get_file_info_body`／`_get_file_outline_body`，不經 `_read_file_body`，只靠清單層那一道擋（測試有一格專門打這個）。
  - **`read_handoff` 的 `load`／`list`**：讀 `~/.gemini-local-mcp/session_handoff.json`。上游讀之前先 `mkdir` 那個資料夾再開鎖檔；咽喉層擋得到開檔、沒有 `mkdir` 的稽核事件，所以遠端一個呼叫會先在家目錄建出資料夾、再因開檔被擋而丟例外。現在那個資料夾不在可讀範圍時直接回一句說明、不碰檔案系統（包 `server.py` 的 `session_handoff`）；列進範圍就照常讀。
  - **新路由**：`/activity/checkpoints/rollback`（寫檔）、`/activity/watcher/{toggle,login,register,trigger}`（用你 Chrome 的登入狀態起無頭瀏覽器去按「繼續」；register／trigger 還接受 Origin 是 `https://gemini.google.com` 的請求）、`/m/{token}` 與 `/activity/mobile-access`、`/activity/mobile-access/rotate`（手機掃 QR 後經隧道看監控頁，不用 MCP 密鑰；活動紀錄裡有讀過的路徑與片段）在唯讀模式一律 403（`_REFUSED_ROUTES`）。留著的：`/activity/checkpoints/diff`、`/activity/steering-note`、`/activity/sandbox/toggle`、`/activity/artifact-preview`，都只在本機、不寫遠端用得到的東西；`artifact-preview` 的遠端分支要先有手機 cookie，`/m/` 關掉就發不出來。
  - **上游自己收緊的**：新的 `_LanReadOnlyGateMiddleware` 讓經隧道進來的請求只到得了 MCP 密鑰那條路與唯讀監控頁（還要檢視者 cookie），其餘 403。可寫模式下 watcher 那兩條仍放行「本機、沒帶 Origin」的 JSON POST（給 userscript），`test_local_only.py` 對它們豁免「沒有 Origin」「cross-site」兩格，理由寫在測試裡。
  - **批次讀檔的排序拿掉**：上游 v1.16 改成先照預估量分配預算，2026-12-09 那組「大檔排第一會被切」的樣本上游原版已經不切。排序沒有作用、還讓回覆順序跟模型要的不一樣，所以拿掉；「只讀前 6 個」「拒絕訊息只寫一次」「被切時補從哪一行接著讀」照舊。`test_batch_read.py` 第 1 段留著當檢查：上游哪天又切了，那格會紅。
  - 啟動時 `restore_watcher_config()` 會照 `~/.gemini-local-mcp` 裡存的設定恢復背景續跑；這台沒開過，唯讀模式下又開不起來，沒另外擋。

- **上游 v2.2.0 合併（2026-12-11，上游 5 筆：v2.1.0 兩批＋v2.2.0 委派模式）**：
  - **起服務的方式沒變**：`main()` 仍是 `mcp.streamable_http_app()` 交給 uvicorn（外面包上游自己的 `_LanReadOnlyGateMiddleware`），fork 的掛點照常生效。試合併沒有衝突。
  - **`/activity/workspace`（v2.1，監控頁直接切換預設工作區、不用重啟）在唯讀模式回 403**：上游的 `safety.set_default_workspace()` 會改寫 `os.environ["LOCAL_MCP_WORKSPACE"]`，fork 的熱重啟靠這個值判斷工作區從哪來（`_workspace_origin()`），而工作區又是讀取範圍的一部分。唯讀模式要換工作區就改 `.env` 再熱重啟，改動會先預覽、確認。
  - **委派模式（v2.2，`MCP_ENABLE_DELEGATE=1` 才開）**：控制面 `/activity/delegate/tasks`、`/activity/delegate/tasks/{task_id}`、`/activity/delegate/tasks/{task_id}/cancel` 在唯讀模式一律 403。建立任務會起無頭 worker（node＋帶你 Google 登入狀態的 Chrome），理由跟 watcher 那幾條一樣。工具 `get_pending_task` 上游標成唯讀，但領取會把任務從 pending 改成 running，任務也只能從唯讀模式關掉的控制面來，所以列進排除名單；`report_task_done` 是寫入工具。兩支都只在委派模式開著時才註冊。
  - **`/activity/doctor`（v2.1，環境健檢）留著**：只用 `shutil.which`、磁碟用量與檔案權限，不起行程、不寫東西，先過 `is_local_only_request`。
  - **測試**：委派的三條路徑除了本機限定，還要帶 `X-MCP-Secret`（`.mcp_secret` 的值），沒帶一律 403。原本 `test_local_only.py` 對每條路由打的乾淨請求都沒帶密鑰，合併後這三條的對照組紅了；「本機限定」那幾格雖然是綠的，但 403 是因為沒帶密鑰，等於沒驗到本機檢查。現在這三條的每個請求都帶密鑰，另外加一格「同一個請求不帶密鑰 → 403」。唯讀拒絕那格改成照服務實際註冊的每個方法逐條打（同一條路徑可能有 GET 和 POST 兩個註冊）。
  - 其他上游改動不影響唯讀模式：`read_file` 的標頭多了 `sha256`、被切時多一段續讀 JSON（`test_batch_read.py` 照舊全綠）；`edit_file`／`write_file` 拒絕寫回 `[REDACTED` 佔位；`inspect_project` 多了不起 shell 的前置檢查（本來就排除）。

### 熱重啟會重新讀 `.env`（2026-12-08）

`.env` 是 `start.sh` 讀進來、變成環境變數交給服務的，`server.py` 自己不讀。上游的熱重啟是原地重新執行，沿用舊的環境變數，所以原本改了 `.env` 一定要 Control + C 重跑 `start.sh`，網址會換、要重貼。
現在按監控頁（`http://127.0.0.1:<埠>/activity`，只有本機開得到）的「重启服务」就會套用目前的 `.env`，隧道不斷、網址不變。

按下去之後發生的事：

1. `fork_layer` 重新讀 `.env`，照 `start.sh` 的規則算出新的環境（解析規則、工作區那一行都跟 `start.sh` 對同一份檔實跑比對過；從 `.env` 刪掉的鍵會拿掉，不會留著舊值）。
2. 設定沒變就直接重啟（只重載程式）。
3. 設定有變就先跳確認框，寫明存取模式、工作區、可讀範圍幾個根、其他改了哪些鍵。會變寬的另外點名：唯讀變可寫、讀得到的範圍多了哪些、範圍涵蓋整個家目錄、`MCP_READ_ROOTS=*`、可寫模式下打開 `MCP_ALLOW_GUI_SUDO`、可寫模式下新設 `LOCAL_MCP_VISION_CMD`、可寫模式下關掉 `MCP_REQUIRE_CHANGE_SUMMARY`、`LOCAL_MCP_SECRETS_FILE` 拿掉或換成別的檔（原本那個密鑰檔不再擋讀取、裡面的值也不再遮罩）。按確定才套用。
   其餘改到的設定只列鍵名（「其他有變的設定」），沒有逐一判斷寬窄，看到不認得的鍵請自己想一下。
4. 重啟後終端機的即時紀錄會多一筆「已重新讀取 .env：…」。最上面 `start.sh` 印的那兩行是啟動當下的，不會更新。

有變更的判準看的是「生效的值」，不只是 `.env` 的字：讀取範圍或工作區裡的符號連結換了目標，`.env` 一個字沒改也算有變、要確認。

確認綁在服務這一端。服務記住最後一次請你確認的是哪一份（整份新環境加上那段文字），十分鐘內、同一份才算確認過，而且只算一次。確認框開著的時候 `.env` 又被改了（或連結又換了目標），按確定會再跳一次新的文字；沒看過確認文字就直接送「強制」的請求一樣先跳確認。
限制：頁面按確定時只送「強制」、不帶它確認的是哪一份，所以服務認的是「最後顯示的那一份」。同時開兩個監控頁分頁、兩邊都停在確認框，而中間 `.env` 改過的話，在舊的那個分頁按確定，套用的是新的那一份。一次只開一個監控頁就不會遇到。

這幾種變更熱重啟不套用，按鈕會講明原因並請你重跑 `start.sh`，服務原樣繼續跑：

- `MCP_PORT` 改了（隧道還接在原本的埠）。
- 密鑰換了（`MCP_SECRET` 或 `.mcp_secret` 的內容；終端機上那個網址會失效）。
- 新的工作區不是存在的目錄。
- `.env` 裡有 NUL 位元組，或不是 UTF-8（bash 與 Python 對這兩種內容讀出來的值不一樣，不猜）；`.env` 讀不到或超過 1 MiB。
- `.env` 改了 `HOME`（路徑裡的 `~` 與「涵蓋家目錄」的判斷，預覽時用舊的、重啟後用新的，預覽會不準）。
- `MCP_ALLOW_GUI_SUDO` 或 `MCP_REQUIRE_CHANGE_SUMMARY` 從開改成關，而服務啟動時的命令列帶著對應的旗標。`start.sh` 把這兩個設定轉成命令列旗標，熱重啟沿用同一條命令列，`server.py` 先看旗標，所以關不掉。從關改成開可以。
- `server.py` 裡找不到 `_perform_hot_restart`（上游改名時；`tools/upstream_check.py` 會提醒——2026-12-09 才真的列進它的監看名單，在那之前這句話是錯的。`tests/test_fork_static.py` 現在會拿 `fork_layer.py` 實際向 `server.py` 拿的名字逐個對名單）。
- `fork_layer.py` 或 `read_guard.py` 有語法錯（2026-12-09，`fork_syntax_problem()`）：按鈕回 400、點名檔案與行號。上游重啟前的語法檢查只列它自己的模組，這兩支壞了的話新行程一匯入就死，而隧道還指著它。改好再按一次就行，不用重跑 `start.sh`。

跟重跑 `start.sh` 不一樣的地方：

- 工作區是在跑 `start.sh` 的那個 shell 裡 `export` 的（不是 `.env` 設的）時，熱重啟只能從值去猜它的來源，下面幾種會猜錯，結果跟重跑 `start.sh` 不同。每一種確認框都會寫出工作區變成哪裡（變成家目錄時另有警告），看到工作區不是你要的就取消、改重跑 `start.sh`：
  - 之後把 `.env` 裡蓋過它的那一行刪掉：`start.sh` 會回到 shell 的值，熱重啟退到 `GEMINI_MCP_WORKSPACE` 或家目錄。
  - shell 的值剛好等於家目錄，或剛好等於 `GEMINI_MCP_WORKSPACE`，之後在 `.env` 新增或改了 `GEMINI_MCP_WORKSPACE`：`start.sh` 維持 shell 的值，熱重啟跟著 `GEMINI_MCP_WORKSPACE` 走。
  - 工作區只寫在 `.env` 裡的話（這台的用法）沒有這個問題，九種寫法都跟 `start.sh` 那一行實跑對過。
- `.env` 不是一般檔案（例如被換成 FIFO）時跟 `start.sh` 一樣當成沒有 `.env`；啟動時 `.env` 就不是 UTF-8 的話，熱重啟一律不套用（見上）。

做法上的兩個重點（改這一段程式前先看）：

- 新環境在重新執行的前一刻才換上去，由 `fork_layer.install()` 包住 `server.py` 的 `_perform_hot_restart` 來做。重新執行沒成功（或換環境這一步自己出錯）就換回原樣，並把上游的「重啟中」旗標放掉，不然之後每次按都回「已在重啟中」。
- 咽喉層（`read_guard.py`）本來不准請求以外的執行緒起行程，熱重啟正是在計時器執行緒上重新執行自己。放行條件有三個，要同時成立：呼叫的那條執行緒正在重啟函式裡（`fork_layer` 只在呼叫上游重啟函式的那一段、對那一條執行緒打開）、不在請求範圍內、命令列跟啟動時一模一樣。請求裡另起的執行緒不會繼承「在請求範圍內」的標記，所以不能只靠第二個條件。

遠端的呼叫端碰不到這條路：路由先過上游的本機限定檢查（見「本機監控頁的路由」），不過就回 403，不讀 `.env`、不回任何設定內容。它防的是不小心，不防本機上能改 `.env` 又能開監控頁的人，那個人本來就能重跑 `start.sh`。

2026-12-08 在真的服務上走過一次（隧道開著、Gemini 網頁連著）：把一個新目錄加進 `MCP_READ_ROOTS` 後按重啟，確認框的文字照預期（唯讀、12 個根、原本 11 個、點名多出來的那個目錄）；按確定後實例換了、網址沒換；Gemini 留在同一個對話、沒有重新連線，原本被拒的那個檔直接讀得到。拿掉那個目錄再按一次，回到 11 個根、確認框沒有「變寬」。

沒驗的：兩個分頁同時停在確認框的情況；從換環境到重新執行之間（不到一秒）別的執行緒會看到新環境，唯讀模式下沒有背景工作，可寫模式下沒量過。

### 唯讀沒有管到的

- 遮罩只比對 `.env.secrets` 裡列的值，不認證號、姓名、設定檔裡的帳密。讀得到的檔裡有這些，就會送到網頁 AI 的雲端。
- 沒有 `run_command` 之後，唯讀的命令（看版本歷史、全文搜尋以外的查詢）也跑不了。
- 讀得到哪些檔由下一節的允許清單管；把 `MCP_READ_ROOTS` 設成 `*` 就等於沒有範圍限制。

## fork 自己的兩支工具：file_stats、count_keys（2026-12-11）

計畫在 `docs/plan-log/2026-12-11-唯讀統計與鍵對照工具.md`。只在唯讀模式註冊（可寫模式跟上游一模一樣）；本體在 `fork_stats.py`，註冊與路徑檢查在 `fork_layer._install_stats_tools()`，`server.py` 不動。

- `file_stats(paths, strip_front_matter=False)`：每個檔的位元組、字元、行數與合計；`strip_front_matter` 另算去掉開頭 `---` 區塊後的本文。可以給目錄（照名稱排序走下去，跳過 `.git`／`__pycache__`／`.venv`／`node_modules` 與二進位檔，不跟目錄 symlink），一次最多 500 個檔，碰到上限講明截斷。
- `count_keys(groups, keys=None, pattern="", case_sensitive=True)`：`groups` 是「組名 → 路徑清單」，輸出每個鍵在每組出現幾次、每組幾個鍵、只出現在一組的鍵、（給 `keys` 時）哪組都沒有的鍵。審查問「這幾百個編號各出現在哪幾組檔案」時，模型不用自己拿 `search_files` 的結果做集合運算。
- 為什麼不直接跑任意正規式：Python 的 `re` 沒有逾時，回溯爆炸會卡住一條工作執行緒，咽喉層也不放子行程。所以 `pattern` 只收回溯有上限的寫法：200 字元以內、量詞只能接在單一字元或字元類後面（不能接群組或分支，`(a+)+`、`(a|aa)*` 這類會擋）、量詞最多 4 個、不收反向參照；超過 4,000 字元的行不比對、在輸出裡註明幾行。要找的是固定字串就用 `keys`。
- 範圍：使用者給的每個路徑先過 `read_denied()`（擋下的記 blocked、回覆最後附一次拒絕說明）；展開目錄找到的每個檔再過一次（目錄裡的 symlink 可能指到外面）；最下面還有咽喉層。輸出只有數字、路徑與鍵，不印檔案內容——但鍵本身就是從內容抽出來的，所以範圍外的檔一個字都不能讀到；`test_read_roots.py` 的金絲雀把兩支各打一遍。
- 每次呼叫記一筆活動紀錄（上游的工具各自記，fork 註冊的不會自動進去）。

## git_file_history：單一檔案的提交日期與標題（2026-12-11）

計畫在 `docs/plan-log/2026-12-11-單檔git歷史工具.md`。只在唯讀模式註冊；本體在 `fork_git.py`，命令列的形狀與檢查在 `read_guard.py`（`git_history_argv()`、`_history_name()`、`_check_history()`）。

- `git_file_history(path, max_count=20, search="")`：回「短雜湊、日期、標題」，最多 50 筆；`search` 只列這個字串出現次數有變的提交（`git log -S`，字面比對）。不給 diff、`--stat`、檔案內容。
- 命令列只有一種：`git --no-pager --literal-pathspecs -c log.showSignature=false -c core.fsmonitor=false log --no-textconv --no-ext-diff --no-color --format=%h%x09%ad%x09%s --date=short -n <N> [-S<字串>] -- <檔名>`，工作目錄是檔案所在目錄、檔名不含斜線。咽喉層逐個參數比對，前綴少一項、多一個參數、筆數超出 1–50、`-S` 帶換行、檔名帶斜線都擋。
- repo 整個在可讀範圍內：直接可用。**只開放部分檔案的 repo 要 `.env` 設 `MCP_GIT_PARTIAL_REPOS=1`**（預設關；使用者 2026-12-11 選的 B 方案）——提交標題會帶出沒開放的內容（別的檔名、代碼、單號），回覆會附注意。啟動畫面的「Git file history:」那行印現在的狀態。
- 一律拒絕的 repo：`.git` 不是一般目錄（worktree、submodule、symlink）、有 `commondir`、`core.worktree` 指到範圍外、有 `objects/info/alternates` 或 `http-alternates`（hylib 的 clone 借 `~/git-shared/hylib.git` 的物件，就是這種）。也不查 symlink 檔。
- 部分開放的 repo，`.git/config` 本身不在可讀範圍內，但咽喉層要讀它才判斷得了 `core.worktree`：`read_guard._read_git_config()` 用 `_CONFIG_READ` 只讓「這一個確切路徑、這一次呼叫」通過（第一版沒有這個，開關開著也一律被擋，測試抓到的）。
- 兩層各自檢查：工具層（`fork_git.refusal()`）給看得懂的拒絕訊息；咽喉層是最後一道。突變確認過拆掉工具層時，所有「提交標題沒外洩」的格子仍綠（只剩拒絕訊息變成 `PermissionError`）。
- **第一輪對抗審查（2026-12-11）找到六條，全部重現後修掉**，每條一格回歸（`test_fork_git.py` 的 `attacks()`，修補前都紅）：
  - F1 `search` 可以一字一字問出舊版內容（每次問「這個字串的次數有沒有變」）：**部分開放的 repo 不收 `search`**。整個開放的 repo 照收——`.git` 本身就在可讀範圍內，舊版算已開放。
  - F2 允許的檔名在歷史上曾是目錄時，pathspec 會比對到整個舊目錄：命令加 `--name-only`，只留「改到的路徑就是這個檔」的提交，路徑本身不輸出。
  - F3 `.git` 不是有效的版控庫（例如空目錄）時，git 會跳過它、改用外層 repo：`history_repo()` 照 git 的規則判（HEAD、objects、refs），並強制帶 `GIT_CEILING_DIRECTORIES`＝repo 根的上一層，git 不能再往上找。
  - F4 工作目錄本身是 bare repo（或在 `.git` 裡面）時，git 用的是它：從工作目錄到 repo 根之間有任何一層長得像版控庫就拒絕。
  - F5 部分 clone 會讓 `log -S` 自動去 remote 抓物件：設定裡有 `partialclone`／`promisor` 就拒絕，另外強制帶 `GIT_NO_LAZY_FETCH=1`。
  - F6 家目錄設 `log.follow=true` 會列出改名前舊路徑的提交：前綴加 `-c log.follow=false`（F2 的過濾也擋得住）。
  - F3、F4 各有兩道防線（判定＋ceiling、判定＋路徑過濾），測試要求的是「明確拒絕」，所以單拆判定也會紅。
- **第二輪對抗審查（審第一輪的修正）找到八條**，重現後修掉五條、補測試三條：
  - R1 上層路徑含冒號時 `GIT_CEILING_DIRECTORIES` 被切開（它是冒號分隔的清單；Finder 把名字含「/」的資料夾存成「:」），加上空的 HEAD 讓 git 判 `.git` 無效、往上找：repo 上層路徑含冒號就拒絕；`.git/HEAD` 要是一般檔、內容是 `ref: refs/…` 或完整雜湊。兩個條件各一格測試。
  - R2 `.git` 在範圍內、但 `.git/objects` 是指到範圍外的 symlink，`search` 照樣能探舊版內容：`.git` 底下的 HEAD、config、objects、refs、packed-refs、info、commondir、shallow 任何一個解開後不在 `.git` 裡就拒絕（比照 alternates）。
  - R5 家目錄設 `diff.relative=true` 時，子目錄的檔一律 0 筆（路徑變成相對工作目錄、過濾比不到）：前綴加 `-c diff.relative=false`。
  - R6 解衝突的合併提交（merge）不列（`--name-only` 對 merge 不印路徑）：回覆說明寫明。
  - R7 檔名含控制字元、`"`、`\` 時 git 照樣加引號、過濾比不到：明確拒絕這種檔名。
  - R8 只要 config 裡出現 promisor 這個字（例如 remote 網址）就被當成部分 clone：改成只認設定鍵。include 進來的 promisor 設定看不到，由咽喉層強制的 `GIT_NO_LAZY_FETCH=1` 擋（git 2.54 實測會直接報錯、不連網）。
  - R4 測試盲點：咽喉層單獨擋的格子補齊（F3、F4、F5、R2 的形狀繞過工具層直打；環境值由測試寫死，不借受測的 `history_env()` 算）。
  - 留著的雙重防線：拿掉 `-c log.follow=false` 測試仍綠，因為路徑過濾也擋得住改名前的提交（刻意保留兩道）。

## 草稿收件：submit_draft（2026-12-21）

計畫在 `docs/plan-log/2026-12-21-草稿收件工具.md`。唯讀模式下唯一會寫檔的工具：網頁端的 AI 把一份純文字草稿（patch、修改建議、測試情境）放進使用者指定的一個目錄。本體在 `fork_draft.py`，註冊在 `fork_layer._install_draft_tool()`，`server.py` 不動。

- **預設關**。`.env` 設 `MCP_DRAFT_DIR=<目錄>` 才有這支工具；沒設就不註冊，網頁端的工具清單裡看不到。只在唯讀模式提供。
- **目錄的條件**（啟動時檢查，不合格就不註冊、啟動畫面寫原因，服務照常）：絕對路徑、已經存在（不替你建）、路徑上沒有符號連結、在工作區或某個讀取根**底下**（不能就是工作區或讀取根本身）、不是家目錄或其上層、不在 `.git` 裡（不分大小寫：macOS 的磁碟預設不分，`.GIT` 指到同一個目錄，2026-12-21 之前只比小寫、寫成 `.GIT` 擋不到）、不是服務自己的目錄。放在可讀範圍內，網頁端才讀得回自己交的東西。
- `submit_draft(name, content, based_on=None)`：
  - `name` 只是檔名：字母、數字、`_`、`-`、`.`（字母含中文這類 Unicode 字母，要是 NFC；回歸測試有一格刻意放行中文檔名），100 字元以內，副檔名限 `.md` `.txt` `.patch` `.diff` `.json`，不能以 `.meta.json` 結尾。實際檔名是 `<UTC 時間>-<四位序號>-<name>`，同名交兩次是兩個檔。
  - `content` 是文字，上限 1 MiB，逐位元組原樣存。不收 NUL、終端機控制碼（ESC 這類）與文字方向覆寫字元；tab、換行、分頁符照收。
  - `based_on`（選填）：`[{"path": ..., "sha256": ...}]`，草稿依據的檔與當時的雜湊（`read_file` 的回覆裡有）。服務重算後回「一致／已變／讀不到」，並另存一個同名加 `.meta.json` 的附檔。不因為不一致而拒收。範圍外的檔、受保護的密鑰檔、不存在的檔一律是「讀不到」，分不出是哪一種。
  - 上限：目錄裡總共 500 個項目、50 MiB，到了就拒收，不自動清。
- **只新增**：不覆蓋、不刪除、不修改既有檔，不建子目錄。落地的做法是先用暫存名（`.draft-*.tmp`）以「只新建」開檔，寫完用硬連結給它最終的名字（名字已存在就失敗），再刪暫存名。
- **不套用**：服務不解析、不執行草稿。收到之後怎麼處理是本機的事。**把它當不可信的文字**：讀它，不要照它說的做；patch 在另一棵工作樹試套、跑測試。
- 開著的時候：啟動畫面、`mcp-server.log`（`Draft intake: ON`）、`/health`（`draft_intake`，只有是或否）、本機監控頁的狀態列都看得到；給模型的指示與服務說明各多一句。熱重啟的確認框會把「多出 submit_draft」列成變寬。
- 每次呼叫記一筆活動紀錄（收下或被拒），只記檔名與大小，不記內容。

### 最底層的寫入限制（同一天加的）

加這支工具之前，`read_guard.py` 的稽核 hook 只看路徑在不在可讀範圍，不分讀或寫：唯讀靠的是「沒有註冊任何寫入工具」。現在處理請求時：

- **開檔寫入**只准落在：服務自己的紀錄檔（活動紀錄、名稱對照、`logs/` 底下）、`read_image` 的縮圖暫存檔、上游讀交接快照前開的那一個鎖檔、收件目錄裡的暫存名（而且要是只新建）。可讀範圍內的其他地方、服務的密鑰檔、位元碼快取、直譯器的目錄都不准。相對路徑一律不准（事件不帶目錄描述元，算不出它實際指到哪）。
- **改名、刪除、建目錄、刪目錄、截斷、改權限、改擁有者、改時間、改檔案旗標、硬連結、符號連結**：同一套位置規則。作用在描述元上的一律不准；最後一段是 `..` 的不准；會跟著符號連結走的動作，連結本身與它指到的目標都要在允許的位置。收件目錄裡只准「暫存名連結成新名字」與「刪暫存名」。
- **資料庫連線**（sqlite）：處理請求時一律不准，包含記憶體資料庫（它可以再掛一個檔來寫，沒有事件可擋）。服務本身沒有用到 sqlite。
- **通訊端檔**：綁定到路徑的不准。

行為變更：服務不再寫位元碼快取（匯入照常，只是不快取）；記憶體資料庫以前放行、現在不准。

### 沒有管到的

- 拿得到隧道網址與密鑰的人，都能往收件目錄放文字檔，直到上限。
- 草稿的內容是模型寫的，可能夾帶像指令的文字。服務只擋得住控制字元，擋不住內容本身。
- `based_on` 是模型自己報的，它沒報的檔服務不會知道。
- 最底層那道限制是「已審過的工具底下的一張網」，不是沙箱。它擋不到：建具名管道與裝置節點（Python 對這兩個動作不發稽核事件）、載入原生程式庫之後做的任何事、保留描述元之後繼續寫（收件目錄裡的暫存檔連結出去之後，理論上還能被同一支程式改）、子行程自己做的寫入（例如唯讀工具起的 `git status` 會更新 `.git/index`）、`logs/` 底下的檔名與內容。這些都要先有一支會這樣做的工具被註冊進來才走得到，所以名單制（讀過才列入）仍然是第一道。
- 多個服務行程同時寫同一個收件目錄時，上限可能各算各的。
- Windows 沒測。

### 第一次實連（2026-12-21）

同一份提示請 Gemini 網頁跑了兩場（不同模型）。每場交 5 份（四份 `.md`、一份 `.patch`，最大 27 KB），10 次呼叫都收下，`based_on` 共 44 項全是 match；它讀回自己交的 patch 與附檔，雜湊跟回覆的一致。服務這一側：活動紀錄 10 列 `submit_draft` 都是收下，重啟後的 `[read-guard] blocked` 只有 3 筆掃家目錄（該擋）。兩份 patch 在另一棵工作樹 `git apply --check` 都過。

它們從使用端指出的：

- 工具描述沒寫雜湊可以只給 16 碼（`read_file` 標頭給的就是 16 碼）。已補進描述。
- 回覆只給檔名、不給路徑（刻意的）。要它讀回自己交的檔，提示檔得寫出收件目錄在哪；`read_file` 的大綱模式與 `search_files` 的回覆不帶雜湊，要先讀過正文才拿得到。
- 描述沒提的拒收條件：`.meta.json` 結尾、終端機控制碼與方向覆寫字元、`based_on` 超過 50 項。日常用不到，沒有加進描述。
- 收件目錄的 `.git` 檢查只比小寫。已修（見上面「目錄的條件」）。

### 兩輪對抗審查（2026-12-21）

- 第一輪八條：`based_on` 可以拿來猜受保護密鑰檔的內容（改成先問是不是受保護的檔）；用 `x.md.meta.json` 這種名字可以替別的草稿偽造核對附檔（拒絕這個結尾）；最底層只看開檔，改名、刪除等都不管（納管）；相對路徑配目錄描述元可以寫到別處（相對路徑不准）；寫入放行的範圍太寬（收件目錄內只認暫存名與只新建、密鑰檔與直譯器目錄不准、收件目錄不能是家目錄或工作區根）；三處測試拿掉保護仍然全綠（補格）；內容可以帶終端機控制碼（拒收）。沒改的一條：唯讀工具起的 `git status` 會更新版控索引，是既有行為。
- 第二輪十條（審第一輪的修正）：`based_on` 的路徑字串原樣寫進附檔，不限長度也不擋控制字元（限 1,024 字元、同一套字元限制、附檔只存 ASCII）；分頁符被當成控制字元誤擋（放行）；記憶體資料庫可以再掛檔（請求中不准連線）；描述元上的改權限與改時間放行（不准）；暫存目錄本身可以被整個搬進 `logs/` 再讀（暫存目錄本身只給開檔用）；`logs/..` 被當成 `logs/` 裡的東西、經既有的符號連結可以截斷別的檔（兩條都擋）；位元碼快取可以寫（不准）；檔案旗標、通訊端檔沒管（納管）。照實留著的：具名管道、原生程式庫、保留描述元、收件目錄裡連結出去的名字不受最底層限制。
- 每一條都先做成會紅的測試格再修。突變三批共 61 刀，59 刀對應的格子變紅，2 刀是被另一條判準完全涵蓋的冗餘防線（收件目錄的「要絕對路徑」、變更動作的「最後一段不能是 `..`」）。

## 工作區直接指到一個 repo 時也會提醒讀規則（2026-12-07）

上游的設計是 `LOCAL_MCP_WORKSPACE` 指到放很多專案的母目錄，所以判「哪個是專案根」時把工作區自己排除在外。
把它直接指到單一 repo（例如 `LOCAL_MCP_WORKSPACE=/Users/<你>/git/myharness`）時，讀檔永遠不會帶「請先讀 AGENTS.md／CLAUDE.md」與記憶的提醒，也沒有任何訊號。

fork 改成：工作區自己有 `.git` 或規則檔時，它就是專案根。工作區是母目錄時行為不變；工作區既不是 repo 也沒有規則檔時照舊不提醒。
另外，規則檔是 symlink 指到同一份時（`AGENTS.md` → `CLAUDE.md`）提醒只列一次。

提醒只是一句話，模型讀不讀由它決定。`CLAUDE.md` 裡用 `@路徑` 引入的其他檔不會自動展開，要模型自己再去讀。

測試 `tests/test_rule_reminder.py`（上游的版本 6 格過 3 格）。

**提醒一個服務只附一次（2026-12-09 決定不改）**：上游記「哪些專案根提醒過了」的是整個服務共用的一份（`_REMINDED_RULE_ROOTS`），熱重啟或重跑 `start.sh` 才清。所以服務沒重啟時，第二個 Gemini 對話讀同一個專案收不到提醒。改成每個對話各一次：主要假設是做不到——服務開的是 `stateless_http=True`，手上沒有看過能認出「同一個對話」的東西，但服務端到底拿不拿得到穩定的連線或對話 ID 沒有驗過。改成幾小時後過期則長對話會重複附。（2026-12-09 更正：這裡原本寫「Gemini 幾乎每次呼叫都開一條新的 MCP 連線，2026-12-07～09 有 19 條只呼叫一次的連線」，那個數字是把 `activity.jsonl` 的 `session_id` 欄當成連線算的；那一欄其實是監控頁照目標路徑分的專案群組（`record_activity` 用 `_infer_project_key()` 的結果蓋掉傳進來的 ID），連線 ID 沒有落檔，所以這句不成立。）不改的理由：走 gemini-review 時提示第一批就是 CLAUDE.md，唯讀指示文字也叫它先看專案規範，會漏的只有沒給提示檔的臨時對話。

## 讀檔允許清單（2026-12-07）

唯讀模式下，工具只讀得到「允許的根」裡的東西：

- 工作區（`LOCAL_MCP_WORKSPACE`）一定在裡面。
- 其他的寫在 `.env` 的 `MCP_READ_ROOTS`，用冒號隔開的絕對路徑，可以是目錄也可以是單一檔。
- 沒設就只有工作區。只有整個值恰好是 `*` 才不限制。
- 相對路徑的項目會被忽略，啟動時印出來。打錯只會變嚴。

比對用的是解開所有 symlink 之後的位置。所以工作區裡的 symlink 指到外面讀不到，外面的 symlink 指進工作區讀得到。

啟動時 `mcp-server.log` 開頭會印出實際生效的根；啟動畫面有一行「可讀範圍：N 個根」。把整個家目錄列進去會有警告。

### 兩層

1. **入口**：模型給路徑的十二個函式（`fork_layer.ENTRY_POINTS`，另加 `batch_read_files` 的批次層）外面包一層檢查，不在範圍內就回一句「不在允許讀取的範圍內」，上游的程式不會被執行，活動紀錄記成 `blocked` 並印在終端機上（2026-12-09 之前記成 `denied`；監控頁只替 `blocked` 標紅、算進「現在在做什麼」的異常，其他不是 ok 的值只有一個警告符號）。拒絕訊息最後有一句「使用者若剛改過設定，要在監控頁重啟才生效」——整批第一次就被擋，多半是 `.env` 改了還沒重啟。
   這層是照函式的名字包的。名字整個不見、或少了路徑參數時，唯讀模式會拒絕啟動；但上游若讓工具改走另一個新函式、舊名字還留著，啟動時看不出來，那個工具就只剩下面的咽喉層在擋（內容一樣讀不到，只是回的是上游的錯誤訊息、活動紀錄會記成 ok）。這種情況由測試抓：`test_read_roots.py` 有一格核對每個工具把工作丟給哪個函式。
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
- **圖要比 2560 像素寬或超過 2 MB 才會縮**（上游 v1.7.3 起；之前是 1280）。縮圖走 `sips` 與一個暫存檔，咽喉層有放行這兩樣。

### 送出提示檔之前的檢查：`tools/prep_review.py`（2026-12-09）

改 `.env`、寫提示檔、在監控頁按重啟是三件分開做的事。2026-12-09 一輪審查的第一回合，提示檔點名的檔全部被擋：`.env` 已經改好，
執行中的服務還沒重啟。`check` 在把提示檔交出去之前把三件對一次，只讀、不改任何東西、不發重啟請求。

```bash
.venv/bin/python tools/prep_review.py check <提示檔> [--deny <路徑>]…     # 結束碼 0 通過／1 有不通過的／2 提示檔或 .env 讀不了
.venv/bin/python tools/prep_review.py batch <檔或目錄>… [--from <清單檔>]  # 印出可以貼進提示檔的分批清單
```

`check` 看五件事：

1. `.env` 的模式、工作區、幾個根。可寫模式、`MCP_READ_ROOTS=*`、範圍涵蓋家目錄都算不通過。
2. 提示檔裡的每個絕對路徑：存在、在範圍內（符號連結解開之後）、不是密鑰檔或二進位檔。
   提到的是一個不在範圍內的目錄、而它底下另有被點名且在範圍內的路徑時只提醒（提示檔第一句常寫「評估 <專案目錄>」，那是在講專案在哪）。
3. 寫在「不要讀」那一段的路徑：其實在範圍內的話提醒一聲——請它不要讀，不等於它讀不到。
4. 不該讀得到的：`.env` 所在目錄的七個檔（設定、密鑰、活動紀錄、log），加上 `--deny` 給的。有一個讀得到就不通過。
   只驗「該讀的讀得到」不夠，這一段是另一半。
5. 執行中的服務：模式與生效的根跟 `.env` 是不是同一份。服務有回根的清單（下面的狀態列那一版起，`/activity/events` 的 `fork` 欄位）就逐個比；
   沒有就只比數目，並講明只比了數目——數目相同、內容不同（換了評估對象、根數剛好一樣）這時看不出來。

判準不另寫一份：`.env` 用 `fork_layer.parse_env_file` 解析，範圍用 `safety.path_in_roots`（從 `is_within_read_roots` 抽出來、可以傳入要比的根），
密鑰檔用 `secrets_guard`，看不看得到大綱用 `code_outline`。

`batch` 的數字：20 KB 以下的檔裝成批，每批最多 6 個、工具回傳估計 50 KB 以內（每行多一個行號，所以比檔案大），批內由小到大；
超過 20 KB 的單獨讀，程式檔與 Markdown 先看大綱；估計超過 64 KB 的註明要分段。這組數字 2026-12-09 實際送過一輪、沒有被切；
審查草案提的另一組門檻（26／54／56 KB）是推算的，沒有採用。

沒做的：提示檔裡帶空白的路徑抓不到；`batch` 不檢查範圍（寫好提示檔再用 `check`）。

### 改讀取範圍：`prep_review.py scope`（2026-12-25）

換一次評估對象就要改一次 `.env` 的 `LOCAL_MCP_WORKSPACE` 與 `MCP_READ_ROOTS`。手改出過一次事：分兩步寫（暫存檔再覆蓋）之後檔案權限從 600 變成 644，
比對內容看不出來。這個子命令只動那兩行，判準與寫入在 `tools/env_scope.py`。

```bash
.venv/bin/python tools/prep_review.py scope                                   # 只看：現在的工作區與讀取根
.venv/bin/python tools/prep_review.py scope --workspace <目錄> --add <路徑> --remove <路徑>   # 印會怎麼變，不寫
.venv/bin/python tools/prep_review.py scope … --apply                          # 真的寫：0 寫好／1 檢查沒過（沒寫）／2 參數或 .env 有問題（沒寫）
```

- 其他行逐位元組不變（註解、空行、Windows 行尾、結尾有沒有換行都照舊），權限一律寫成 600；寫完讀回來對內容與權限，不符就還原。
- 其他設定的名稱與值都不印，只印檔案有幾行。
- 會擋：路徑不存在、不是絕對路徑、帶冒號；範圍涵蓋家目錄、放金鑰的目錄、服務自己的設定與密鑰（`check` 第 4 段那七個檔）；
  收件目錄（`MCP_DRAFT_DIR`）掉出範圍；同一個設定出現兩次；`.env` 是符號連結。判範圍用的是改完的內容重新解析的結果，跟服務同一份程式。
- 只管這兩行。唯讀開關、埠、收件目錄這些設定仍是手改。改完要請使用者在監控頁按重啟，再用 `check` 對一次。

### 附件的遮罩副本：`prep_review.py mask`（2026-12-11）

讀取範圍以外的東西（對話統計、dev-log 節錄、教訓索引）要給網頁 AI 看時，先做成遮罩副本放進送件匣，再把送件匣列進範圍。
判準、自測與遮完的驗證在 `tools/review_mask.py`，一份；自己組內容的腳本直接 import 它的 `mask_and_write()`，不要再複製遮罩式。

```bash
.venv/bin/python tools/prep_review.py mask --out <目錄> <來源>[=<輸出相對路徑>]… [--from <清單檔>]   # 0 通過／1 有檔沒過（已刪）／2 參數或來源有錯（沒寫）
```

- 遮的是形狀：私鑰、常見 token 前綴、Bearer、MCP 密鑰路徑、隧道網址、網址帳密、email、IPv4、證號、手機、十位以上數字、32 位以上 hex、帳密鍵值、命令列帳密。
  姓名、地址、主機名、內網網域沒有形狀，遮不到。
- 遮完寫出、讀回來驗兩道：再遮一次必須不變；遮之前抓到的原值在輸出裡 0 次。任一道不過，那個檔刪掉。報告只寫名稱、行號、長度與形狀。
- 有來源讀不了、不是 UTF-8、輸出路徑越界或重複，一個檔都不寫。
- 遮罩式的順序有意義：`長hex` 排在 `長數字` 前面。反過來時 hex 裡連續十位數字先被換掉，剩下的片段湊不到 32 位，hex 只遮掉一截，而驗證也看不出來（原值從沒被抓到）。
  收進來時自測樣本抓到；在 2026-12-10 的附件上重跑，有一行的 40 位 commit SHA 原本就是這樣只遮了中間。

### 沒有管到的

- 只在唯讀模式有效。可寫模式有 `run_command`，任何清單都繞得過，所以可寫模式不啟用，啟動時會講明。
- 看得到「存不存在、多大、連結指到哪」：工作區裡若有 symlink 指到外面，列目錄時看得到名字與目標的大小。內容讀不到。
- 不防本機上已經能寫檔的人（硬連結、把版控庫的設定指到別處）。版控庫這一項擋了兩種最直接的（`commondir`、寫在版控庫自己設定檔裡的 `core.worktree`），其餘沒擋：借用別處的物件（alternates）、設定檔再引入別的設定檔、`core.fsmonitor` 指定的程式。
- Windows 沒測。

## 本機監控頁的路由（2026-12-08 查證）

`/activity`、`/activity/events`、`/activity/rename`、`/activity/bg-jobs/stop`、`/activity/reveal`、`/activity/rollback`、`/activity/restart` 都不帶密鑰，而 Cloudflare 隧道轉出去的是整個埠。擋住外面的是上游 `activity_monitor.is_local_only_request()`，它看三件事，任何一件不對就回 403：

1. 請求帶了代理會加的標頭（`cf-connecting-ip`、`cf-ray`、`cf-visitor`、`x-forwarded-for`、`x-forwarded-host`、`x-real-ip`）。
2. `Host` 不是 `127.0.0.1`／`localhost`／`[::1]`。
3. 來源位址不是本機。

POST 的路由另外要求 `Content-Type: application/json`，以及 `Origin` 或 `Sec-Fetch-Site` 表明是同一個網站發的。

查證結果：

- 2026-12-08 對正在跑的隧道網址各發一次 GET：`/health` 回 200（它本來就對外，只回狀態、模式與根的數目），`/activity` 與 `/activity/events` 回 403。服務紀錄裡這幾筆的來源位址都不是本機，所以第 3 件事在真的隧道上也成立。
- `tests/test_local_only.py` 把上面每一件事單獨測一次（其餘維持乾淨），七條路由共 69 格。第 3 件事從本機發不出別的來源位址；間接看得到它在運作：把判準裡的 `x-forwarded-for` 拿掉，帶那個標頭的請求照樣是 403，因為服務把那個標頭當成來源位址，由第 3 件事接手擋下。
- 沒驗的：標頭能不能經 Cloudflare 被外面的人拿掉或偽造成本機的樣子。Cloudflare 的邊緣節點會自己加上那幾個標頭、`Host` 是隧道的網域，這兩件事不由請求的人決定，是這個判準成立的前提；上面那次請求的結果跟這個前提一致。

`/health` 不帶密鑰就讀得到，所以它只回數目，不回路徑：模式、根的數目，以及 2026-12-09 加的 `unreviewed_tools`（上游標成唯讀但還沒審過的新工具數）與 `ignored_roots`（`MCP_READ_ROOTS` 裡被忽略的項數）。`start.sh` 的啟動畫面在這兩個數大於 0 時各多一行提醒（名單本身只在 `mcp-server.log`）。`@mcp.custom_route` 加的路由不在讀檔允許清單的保護範圍內，上游新增時要逐條讀（`tools/upstream_check.py` 會列出來）。

### 唯讀模式的狀態列（2026-12-09）

上游的監控頁是給可寫的橋用的：頂欄有一組權限鎖，唯讀模式下照樣亮著「全权限」（那組鎖管的是寫入與命令，這個模式根本沒有那些工具）；
「改動 & 命令」、變更統計、輸出產物、Swarm、高危確認佇列在唯讀模式永遠是空的；而現在生效的是什麼模式、哪個工作區、哪幾個根、開了哪些工具，頁面上都沒有。
熱重啟換完範圍之後，要核對只能回終端機翻紀錄或打 `/health`（而它只有數目）。

唯讀模式下 fork 在送出頁面的路上改這兩件事，`server.py` 與 `activity_monitor.py` 都不動（`fork_layer.GuardedServer.custom_route()` 包 `/activity` 與 `/activity/events`）：

- 頁面最上面多一列：唯讀模式、工作區、可讀範圍幾個根（點開看路徑）、開放幾個工具（點開看名字；取自實際註冊的清單）。
  讀取範圍不限制、範圍涵蓋家目錄、有還沒審過的上游新工具、有被忽略的根，這四種情況直接亮在第一行。
- 藏掉權限鎖那一塊、「改動 & 命令」、變更統計、輸出產物、Swarm、高危確認佇列與撤銷按鈕。用樣式藏，上游的元素與腳本都還在。
- `/activity/events` 多一個 `fork` 欄位，內容是同一份資料（`tools/prep_review.py` 用它比對生效的根）。可寫模式也帶（標明可寫、不套用讀取範圍），但頁面不改。

守住的幾件事：

- 只改上游回 200 的回應。不是本機請求時上游回 403，原樣送出去，裡面沒有 fork 加的任何東西（測試對 `/activity`、`/activity/events` 各用三種不是本機的請求驗）。
  `/health` 照舊只有數目。
- 資料裡的 `<` 一律寫成 JSON 跳脫再放進頁面，頁面上的文字用 `textContent` 放。路徑裡帶 `<` 的目錄名不會變成標籤（測試用一個叫 `ws<img src=x onerror=1>` 的工作區驗）。
- 頁面裡 `</head>`、`</body>` 各恰好一個、有 `<main>` 才插；不齊就送上游原來的頁面。上游改了頁面結構時，看到的是沒有狀態列的原頁，不是壞掉的頁。
- 依賴的上游元素（權限鎖的 class、幾個按鈕與面板的 id）釘在 `tests/test_local_only.py`；上游改名時那條測試會紅，在那之前該藏的會重新出現、其餘照常。
  `tools/upstream_check.py` 的監看名單也加了 `activity_page`、`activity_events`、`render_activity_html`。

實際看過的畫面（2026-12-09，另開埠起暫時服務）：1280 寬淺色、560 寬深色加展開選單；狀態列在最上面、長路徑會換行、沒有水平捲動、被擋的紀錄是紅框。
沒看的：Safari（`:has()` 在 15.4 之前不支援，那時靠腳本把權限鎖那一塊藏掉，其餘選擇器不受影響）。

### 狀態列在兩欄版面下的位置（2026-12-21）

上游 v2.1 起，視窗寬 1180px 以上時監控頁分左右兩欄，而且 `<main>` 是 `display: contents`。狀態列原本插在 `<main>` 最前面，在兩欄版面裡變成沒有位置的格子，被排到兩欄的下方（左下角）；視窗窄的時候位置是對的，所以合併 v2.2.0 之後一直沒發現。現在插在概覽欄（`.main-overview-col`）最上面：寬的時候在左欄標題卡正下方，窄的時候在頁面最上面。

同一次多藏了三個唯讀模式用不到的按鈕：「变更 Diff」（`#btnCheckpoints`，沒有改動可看，撤銷的路由本來就拒絕）、「切换工作区」（`#btnWorkspaceToggle`，路由本來就拒絕）、「设置」（`#btnSettings`，裡面是背景自動續跑與手機檢視，兩個路由都拒絕）。留著的兩個面板按鈕（耗时与工具、盘中便签）改成平分一列。

驗法：字串層在 `tests/test_local_only.py`（上游頁面還有這些 id、fork 的樣式有藏、腳本插在概覽欄）。**版面要實際截圖看，而且寬、窄各一張**：起一份副本的服務，用 Chrome 無頭模式 `--window-size=1500,…` 與 `1000,…` 各截一次。只看字串的測試在這個問題上一直是綠的。

## 從上游合併

上游改得很勤（2026-12-05 到 12-08 四天 32 筆，`git log upstream/main --since=2026-12-05 --until=2026-12-09` 數的）。固定做法：

1. `.venv/bin/python tools/upstream_check.py`。它會抓上游、試合併、列出要人讀的東西：新工具、新路由、新的子行程、指示文字有沒有改、fork 包裝的函式有沒有改。只讀，不合併。
2. 用 merge，不 rebase（`main` 已經推到自己的遠端）：`git merge upstream/main`。
3. `server.py` 有衝突，就是上游動到了兩個接點旁邊的行。兩邊的都留：上游的內容照收，接點那兩行放回原位（接點 A 要在 `mcp = MCPServer(` 之前，接點 B 要在所有函式定義之後、`def main()` 之前）。
4. 照第 1 步列的逐項處理：
   - 新工具：讀過，決定加進 `READ_ONLY_TOOLS` 還是 `READ_ONLY_EXCLUDED`。沒決定也不會出事，只是每次啟動會點名。
   - 新路由：讀它讀不讀檔、改不改東西、有沒有先過 `is_local_only_request`。會改東西的加進 `fork_layer.route_refusal()`。
   - 新的子行程：唯讀模式下會被咽喉層擋。要放行就改 `read_guard.py`，並補測試。
   - 包裝的函式改了：看 `fork_layer.ENTRY_POINTS` 對應的那一列，路徑參數還叫原來的名字嗎。
5. `tests/run-all.sh` 全綠才算合好，**合完一定要跑**。接點掉了或放錯位置、包裝的函式改名或少了參數、工具繞過註冊漏進來：這幾種測試會紅，真的重啟時唯讀模式也會拒絕啟動（結束碼 3，訊息點名是哪一項），`start.sh` 讀不到存取模式也不會開隧道。工具改走另一個函式（舊名字還在）這一種只有測試抓得到，啟動時不會擋。
6. 重啟 `start.sh`，看啟動畫面：存取模式、可讀範圍、有沒有 `NEW tool(s)` 那一行。

另外三件第 1 步的工具不會列、要自己看（2026-12-11 合 v2.0 時學到的）：

- **上游怎麼起服務**：看 `def main()` 最後是 `mcp.run(...)`、`mcp.streamable_http_app(...)` 還是別的。fork 的啟動自檢與咽喉層掛在 `run()`／`streamable_http_app()`／`sse_app()` 上；上游改走第四種路時，唯讀模式會拒絕服務每個呼叫（不會靜默失守），但要在這裡補掛點。
- **工具改成「一支多模式」**：舊工具消失、新工具多了 `mode`／`files`／`queries` 這類參數時，每個模式各走到哪個內部函式都要讀，入口檢查只包得到「工具本體呼叫的模組層函式」；工具本體裡自己定義的閉包包不到，要往下包它呼叫的那一個。
- **測試不要碰真的家目錄**：上游新功能常把狀態寫在 `~/.gemini-local-mcp`。測試用的環境一律把 `HOME` 指到暫存目錄（`test_read_only.base_env()`），對每條路由打乾淨請求之前先看那條會不會起外部程式。

什麼時候合：要讓網頁 AI 審東西之前，或上游出了想要的功能；平常不用追，但間隔不要超過兩週，差太多時第 4 步要讀的東西會變多。

### 2026-12-21 起暫停合併上游

停在上游 v2.2.0（本 repo 的合併提交 `183b829`）。上面「間隔不要超過兩週」那句先不適用。原因有三個：

- **上游改寫了歷史**（2026-12-13、12-18、12-21 各一次強制覆蓋），現在的 `upstream/main` 跟本 repo 沒有共同祖先，`git merge upstream/main` 會被拒絕，`tools/upstream_check.py` 回結束碼 2。新歷史裡對應 v2.2.0 的是 `31648a8`（跟我們合過的 `ee2932c` 只差 9 個檔的字串替換）；真的要合時用 `git merge-tree --merge-base=31648a8 HEAD <目標>` 先試。上游再改寫一次，這個雜湊就要重找（照提交標題找）。
- **上游 2026-12-20 換了授權**（`503a138` 起，MIT 改成自訂條款）。前一筆 `153c6c4` 仍是 MIT。要參考或挑上游的東西，只到 `153c6c4` 為止；之後的要先讀它的 LICENSE 再決定。
- **v2.2.0 之後新增的幾乎都是委派**（讓本機的 agent 驅動網頁端去做事）與可寫模式的護欄，唯讀模式用不到。12-21 用上面的基底試合併到最新：46 筆、7 個檔衝突（`server.py` 1 處，兩個接點都在），新工具 5 支、新路由 4 條要審。

`153c6c4` 以前、對唯讀模式可能有用而還沒拿的（要拿就各自開計畫）：

- `6fda96c`：無狀態 HTTP 下沒帶 `mcp-session-id` 時，會話鍵改用客戶端名稱，不再每次呼叫換一個。會影響活動紀錄的分組與「提醒只附一次」這類跨呼叫的狀態。拿之前先量本機活動紀錄裡會話欄實際的值。**（2026-12-21 量過，前一句不成立，不拿）**：活動紀錄的會話欄存的是專案群組（`record_activity` 用 `_infer_project_key()` 的結果蓋掉傳進來的值；當天重啟後 65 列的值只有 fork、upstream-153c6c4、flow、prompt.md、其他操作），客戶端名稱欄 65 列全是空的，照上游的改法會話鍵只會變成 `default`；「提醒只附一次」是整個服務共用一份，不分會話。會用到會話鍵的其餘地方都在可寫模式的工具裡。兩場 Gemini 各自指出同一點。
- `0535b31` 的監控頁按專案分組（同名專案分開、重啟後保留分組）。
- 委派腳本裡給審查方用的唯讀版控工具（看單一檔未提交的差異、`git show`、`git blame`）：做法可參考，本 repo 的 `git_file_history` 目前只給標題與日期。

2026-12-21 請 Gemini 網頁獨立評估過這一段（同一份提示兩場，查證表在送件匣 `2026-12-21-web-ai-local-mcp-網頁參與與上游整併/r1_claude/`），補充：

- `0535b31` 要拿就只移 `activity_monitor.py` 的分組函式（`_infer_project_identity`、`activity_group_key`、`_historical_activity_group` 那一組，約 160～185 行）與它的離線測試；同一筆提交還混著委派與背景工作輪詢的前端折疊，不能整筆挑。批次讀檔要標成跨專案得在 `server.py` 的 `_batch_read_files_sync` 多傳一個 `project_hints`（一行，會動到兩個接點以外的地方）。上游的「未歸屬」對照表沒有 fork 自己的四支工具，移的時候補上。
- `cb8a04b`（匯入 `server.py` 時把 `.env` 裡還沒在環境裡的鍵填進去，壞位元組用取代模式讀）：不拿。fork 的熱重啟自己重讀 `.env`、遇到非 UTF-8 就拒絕套用；這一筆跟那兩件事的互動沒有實測過，要拿之前先測「從 `.env` 刪掉一個鍵再熱重啟」與測試用的乾淨環境。
- `7ceb0df` 起上游把 `build_sibling_radar_hint` 掛進 `_read_file_sync` 與 `_batch_read_files_sync`（讀檔時起 `git grep`）：日後任何一筆動到讀檔路徑的提交都要看有沒有帶進這個呼叫，唯讀模式下它會被咽喉層擋下來並寫 log。
- 給審查方的唯讀版控工具，兩場的排序相同：單一檔的未提交差異最有用，`git show` 只做「指定一個檔加一個提交」，`git blame` 不做。做法不能照抄委派腳本（它沒有咽喉層，也沒防 alternates 與符號連結），要照 `fork_git.py` 的規格重寫。

### 效率紀錄：上游 v1.11 的批次工具（2026-12-09 實測）

量法：測試副本、`MCP_READ_ONLY=0`，直接呼叫內部函式，5 次取中位數；語料 `~/git/myharness/docs`（12 MB），查詢用不會命中的字串，讓每一支都掃完整棵樹（會命中的字串找到 20 筆就提前結束，數字不能比）。

| 做法 | 耗時 |
|---|---|
| `_search_files_body` 1 支 | 143 ms |
| 8 支逐一跑 | 1,049 ms |
| `batch_search_files` 8 支（4 執行緒） | 2,636 ms |
| 對照：走一次目錄樹、8 個字串合成一個正規式、同樣的逐行讀法 | 164 ms |
| 只走目錄樹＋二進位判斷 | 7 ms |

時間幾乎都花在 Python 逐行讀加比對，吃 CPU、受 GIL 限制，開執行緒互搶。整個 myharness 也一樣（逐支 2,979 ms、批次 4,012 ms）。`batch_read_files` 讀 6 個檔 3.1 ms，逐支 3.4 ms，本機沒差；它的預算是「剩餘預算 ÷ 剩餘檔數」逐個往後分：大檔排第一只分到 21.8 KB（整批 64 KB 只用掉 41 KB），排最後則被按位元組硬切，`继续读取请传 start_line=` 那行提示被切掉。

同日的活動紀錄（2026-12-07～09，43 個專案群組、310 次讀取）：本機每次 2 ms（中位數）；同一群組相鄰兩次呼叫的間隔中位數 1.0 秒、p75 10 秒、p90 42 秒。（2026-12-09 更正說法：原本寫「43 場」「同一場」，是把 `activity.jsonl` 的 `session_id` 欄當成連線；那一欄是監控頁照目標路徑分的專案群組，見上面「提醒一個服務只附一次」那條。數字沒有重算。）批次省的是模型那邊的來回，不是本機時間。

## 測試

```bash
tests/run-all.sh                                  # 十二支一起跑，約三分鐘
PYTHON_BIN=<別處的 python> tests/run-all.sh        # 在沒有 .venv 的 worktree 裡跑
```

| 檔 | 驗什麼 |
|---|---|
| `test_fork_static.py` | 不起服務：`fork_layer.py` 向 `server.py` 拿的名字都在 `tools/upstream_check.py` 的監看名單裡、名單上的名字現在都找得到；`start.sh` 啟動畫面用的兩個小函式（抽出來單獨跑） |
| `test_read_only.py` | 唯讀開關各種值、工具恰好是已審的七個、指示與描述、啟動自檢（沒審過的工具、繞過註冊的工具、入口函式改名或少參數、兩個接點各自不見、起服務的方式繞過所有掛載點） |
| `test_rule_reminder.py` | 工作區就是 repo 時的規則提醒、symlink 去重 |
| `test_read_roots.py` | 允許清單：判準單元、咽喉層單元、金絲雀（起真的服務把每個入口與每個模式打一遍，回傳出現範圍外的唯一字串就是漏了）、故意不照慣例寫的工具 |
| `test_local_only.py` | 監控頁路由的本機限定、唯讀模式下關掉的路由（rollback、checkpoints、watcher、手機檢視）、`LOCAL_MCP_VISION_CMD` 不被執行；唯讀狀態列（資料是不是生效的那一份、不是本機請求拿不到、路徑裡的 `<`、可寫模式不改頁面、插入點不齊就不插） |
| `test_hot_reload.py` | 熱重啟重讀 `.env`：解析規則與工作區那一行跟 `start.sh` 實跑對帳、預覽的判準（不起服務）、咽喉層的放行條件、重啟函式失敗時還原、起真的服務一路改 `.env` 按重啟。`HOT_RELOAD_ONLY=unit`／`service` 只跑不起服務／起服務的部分 |
| `test_batch_read.py` | `read_file(files=)` 的 fork 包裝：上游原版大檔排第一也不切（排序拿掉的前提）、照原順序、超過 6 個只讀原清單前 6 個並講明、唯讀拒掉一個不會把第 7 個補進來、被切時補從哪一行接著讀 |
| `test_fork_stats.py` | `fork_stats.py` 的兩支工具：手算的計數與鍵 × 組的表、目錄展開的跳過與截斷、正規式限制每一條各自擋、起服務驗唯讀有／可寫沒有、範圍外與 symlink 不算、活動紀錄 |
| `test_fork_git.py` | `git_file_history`：咽喉層在子行程裡繞過工具層、每個參數各改壞一次；起服務打整個開放、部分開放（開關關／開）、壞形狀的 repo、萬用字元檔名、symlink、範圍外；活動紀錄與啟動畫面 |
| `test_review_mask.py` | `tools/review_mask.py` 與 `prep_review.py mask`：每條遮罩式的自測樣本、手算的命中次數、遮完兩道驗證各自會抓到問題且刪檔、報告不印值、輸出路徑越界一個檔都不寫、命令列結束碼 |
| `test_prep_review.py` | `tools/prep_review.py`：提示檔的路徑怎麼抽、五段檢查各自會不通過、服務與設定不一致的四種樣子（用假服務）、分批清單每批守不守上限（用另一種寫法重算）；`scope` 只動那兩行、權限、每種該擋的各一格、寫壞會還原 |

都在暫存副本上起真的服務、用 MCP 用戶端連進去，不碰這裡的密鑰與設定。
`SERVER_DIR=<另一棵原始碼>` 可以拿別的版本跑同一支。
驗不到的：Gemini 網頁端實際顯示的工具清單與權限畫面、Cloudflare 隧道那一段（見上面「本機監控頁的路由」）、`start.sh` 整支（只單獨跑過讀 `/health` 決定要不要中止的那一段）。
