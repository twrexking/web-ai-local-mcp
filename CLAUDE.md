# web-ai-local-mcp（fork）

這是 `729-chazi/web-ai-local-mcp` 的 fork。跟上游的差異、唯讀模式、讀檔允許清單、合併上游的做法都在
`docs/FORK-NOTES.md`，動工前先讀那份。

## 硬規則

1. **本 repo 遠端公開。** 進版控的檔不寫本機路徑、帳號、客戶或工作流程細節。
   工作層（`WIP.md`、`.todo.tsv`、`docs/dev-log/`、`docs/todo-archive.md`、`inbox/`）都在 `.gitignore`，只留本機。
   `docs/plan-log/` 會進版控，只放不含本機路徑的計畫。
2. **dev-log**：工作完成後更新當日 `docs/dev-log/YYYY-MM-DD.md`（當日一檔、節次編號接續，
   四欄位不可省：做了什麼／為什麼／驗證結果／待辦）。
   **一律用 `todo devlog --title '<標題>'`（內容從 stdin）附加，不要手寫附加**——
   工具在附加當下用檔案鎖配號；寫完會順手 harvest，把內容裡的 `- [ ]` 收進活清單 `WIP.md`。
3. **fork 加的邏輯放 `fork_layer.py`（及 `read_guard.py`；fork 自己的工具本體放 `fork_stats.py`、`fork_git.py`、`fork_draft.py`）**，`server.py` 只留兩個接點，合併上游才便宜。
4. **合併上游**：先跑 `tools/upstream_check.py`（只讀），照 FORK-NOTES「從上游合併」節合，合完 `tests/run-all.sh` 全綠。
5. **提交**：個人 repo，改完可以直接 commit。推送只推 `origin`；`upstream` 的 push 停用，不送 PR 回上游。
6. **plan-log 門檻**：會改唯讀名單、讀檔允許清單、咽喉層（`read_guard.py`）或新增工具的，先寫 `docs/plan-log/`。
7. **唯讀模式裡會寫檔的只有 `submit_draft`**（`fork_draft.py`，設了 `MCP_DRAFT_DIR` 才有）。要再加任何會寫檔的東西，先讀 FORK-NOTES「草稿收件」與「最底層的寫入限制」兩節，並照那裡的先例做兩輪對抗審查。
