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

預設唯讀。唯讀模式只註冊這十二個工具，其餘的在網頁端的工具清單裡沒有，硬呼叫會回未知工具：

`list_files`、`read_file`、`read_image`、`search_files`、`list_skills`、`read_skill`、`get_recent_handoff`、`list_project_memory`、`read_project_memory`、`get_file_info`、`get_file_outline`、`batch_read_files`（後三個 2026-12-09 加，上游 v1.11–v1.12）

一個工具要同時符合兩件事才會被註冊：上游把它標成唯讀，**而且**名字在 `fork_layer.py` 的 `READ_ONLY_TOOLS` 裡。
名單上每一個都是讀過程式才列的。所以：

- 寫檔、跑命令、存記憶的工具（`write_file`、`edit_file`、`run_command`、`start_background_command`、`stop_background_job`、`save_project_memory`、`run_admin_command`）不註冊，就算開了 `MCP_ALLOW_GUI_SUDO` 也一樣。
- 上游之後新增的工具預設不出現，不管上游把它標成什麼。啟動時會印一行 `NEW tool(s) annotated read-only but not reviewed yet`，點名還沒看過的。
- 讀過、決定不要的寫在 `READ_ONLY_EXCLUDED`，啟動時就不再提它。現在有六個：
  - `get_background_job`、`list_background_jobs`：唯讀模式起不了背景工作，沒有東西可查。2026-12-08 之前這兩個有註冊（工具數從 11 變 9）。
  - `capture_simulator`（上游 v1.7.x）：上游標成唯讀，實際會建目錄、刪舊截圖、起 `xcrun simctl`、寫 PNG。
  - `run_local_subagents`（上游 v1.12.0）：拿第二個 Gemini 帳號的 Chrome cookie 把提示與檔案送出去，還會起 node／Chrome。
  - `batch_search_files`（上游 v1.11）：直接呼叫 `_search_files_body`，不經入口檢查；而且 4 執行緒反而比逐支慢（2026-12-09 實測，見「效率紀錄」小節）。
  - `inspect_project`（上游 v1.11）：跑的 git 命令不在 `read_guard._GIT_ARGV` 裡，唯讀模式下 Git 那段一定空白；其餘就是列目錄＋規則檔＋記憶標題，用既有工具做得到。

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
  - `batch_read_files` 的排序（2026-12-09，同一層 `_wrap_batch_read()`，兩種模式都做）：先取上游會讀的前 6 個（拒絕某一個不會把第 7 個補進來，超過的回一句「其餘 N 個沒讀」），再由小到大排才交給上游。上游的預算照「剩下的 ÷ 剩下的檔數」從前往後分，大檔排前面會被切、後面的小檔把預算剩下來。指定 `start_line`＋`end_line` 的項目用「行數 × 200 位元組」估（上限是檔案大小；200 是猜的，猜大只會排得比較後面、分到比較多）。被切時「从第 N 行继续」那行提示會被切掉的問題沒處理：排好之後只剩單一檔本身超過分到的預算才會發生，等活動紀錄看到再說。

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
- `server.py` 裡找不到 `_perform_hot_restart`（上游改名時；`tools/upstream_check.py` 會提醒）。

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

## 工作區直接指到一個 repo 時也會提醒讀規則（2026-12-07）

上游的設計是 `LOCAL_MCP_WORKSPACE` 指到放很多專案的母目錄，所以判「哪個是專案根」時把工作區自己排除在外。
把它直接指到單一 repo（例如 `LOCAL_MCP_WORKSPACE=/Users/<你>/git/myharness`）時，讀檔永遠不會帶「請先讀 AGENTS.md／CLAUDE.md」與記憶的提醒，也沒有任何訊號。

fork 改成：工作區自己有 `.git` 或規則檔時，它就是專案根。工作區是母目錄時行為不變；工作區既不是 repo 也沒有規則檔時照舊不提醒。
另外，規則檔是 symlink 指到同一份時（`AGENTS.md` → `CLAUDE.md`）提醒只列一次。

提醒只是一句話，模型讀不讀由它決定。`CLAUDE.md` 裡用 `@路徑` 引入的其他檔不會自動展開，要模型自己再去讀。

測試 `tests/test_rule_reminder.py`（上游的版本 6 格過 3 格）。

## 讀檔允許清單（2026-12-07）

唯讀模式下，工具只讀得到「允許的根」裡的東西：

- 工作區（`LOCAL_MCP_WORKSPACE`）一定在裡面。
- 其他的寫在 `.env` 的 `MCP_READ_ROOTS`，用冒號隔開的絕對路徑，可以是目錄也可以是單一檔。
- 沒設就只有工作區。只有整個值恰好是 `*` 才不限制。
- 相對路徑的項目會被忽略，啟動時印出來。打錯只會變嚴。

比對用的是解開所有 symlink 之後的位置。所以工作區裡的 symlink 指到外面讀不到，外面的 symlink 指進工作區讀得到。

啟動時 `mcp-server.log` 開頭會印出實際生效的根；啟動畫面有一行「可讀範圍：N 個根」。把整個家目錄列進去會有警告。

### 兩層

1. **入口**：模型給路徑的十二個函式（`fork_layer.ENTRY_POINTS`，另加 `batch_read_files` 的批次層）外面包一層檢查，不在範圍內就回一句「不在允許讀取的範圍內」，上游的程式不會被執行，活動紀錄記成 denied 並印在終端機上。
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

`/health` 不帶密鑰就讀得到，所以它只回數目，不回路徑。`@mcp.custom_route` 加的路由不在讀檔允許清單的保護範圍內，上游新增時要逐條讀（`tools/upstream_check.py` 會列出來）。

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

什麼時候合：要讓網頁 AI 審東西之前，或上游出了想要的功能；平常不用追，但間隔不要超過兩週，差太多時第 4 步要讀的東西會變多。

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

同日的活動紀錄（2026-12-07～09，43 場、310 次讀取）：本機每次 2 ms（中位數）；同一場連續兩次呼叫的間隔中位數 1.0 秒、p75 10 秒、p90 42 秒。批次省的是模型那邊的來回，不是本機時間。

## 測試

```bash
tests/run-all.sh                                  # 五支一起跑，約三分鐘
PYTHON_BIN=<別處的 python> tests/run-all.sh        # 在沒有 .venv 的 worktree 裡跑
```

| 檔 | 驗什麼 |
|---|---|
| `test_read_only.py` | 唯讀開關各種值、工具恰好十二個、指示與描述、啟動自檢（沒審過的工具、繞過註冊的工具、入口函式改名或少參數、兩個接點各自不見） |
| `test_rule_reminder.py` | 工作區就是 repo 時的規則提醒、symlink 去重 |
| `test_read_roots.py` | 允許清單：判準單元、咽喉層單元、金絲雀（起真的服務把每個入口打一遍，回傳出現範圍外的唯一字串就是漏了）、故意不照慣例寫的工具 |
| `test_local_only.py` | 監控頁路由的本機限定、唯讀模式下的 rollback、`LOCAL_MCP_VISION_CMD` 不被執行 |
| `test_hot_reload.py` | 熱重啟重讀 `.env`：解析規則與工作區那一行跟 `start.sh` 實跑對帳、預覽的判準（不起服務）、咽喉層的放行條件、重啟函式失敗時還原、起真的服務一路改 `.env` 按重啟。`HOT_RELOAD_ONLY=unit`／`service` 只跑不起服務／起服務的部分 |
| `test_batch_read.py` | `batch_read_files` 的 fork 包裝：由小到大排序後不被切（對照組用上游原版跑同一組會切）、兩種模式都排、超過 6 個只讀原清單前 6 個並講明、唯讀拒掉一個不會把第 7 個補進來、行範圍照估的量排、同大小照原順序。突變六刀各自會紅 |

都在暫存副本上起真的服務、用 MCP 用戶端連進去，不碰這裡的密鑰與設定。
`SERVER_DIR=<另一棵原始碼>` 可以拿別的版本跑同一支。
驗不到的：Gemini 網頁端實際顯示的工具清單與權限畫面、Cloudflare 隧道那一段（見上面「本機監控頁的路由」）、`start.sh` 整支（只單獨跑過讀 `/health` 決定要不要中止的那一段）。
