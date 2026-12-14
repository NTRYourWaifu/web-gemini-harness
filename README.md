# Web Gemini Harness（半成品 Starter Kit）

一套讓 **網頁版 Gemini（`gemini.google.com`，特別是任務模式）** 透過自訂 MCP 連接器操作 Windows 本機的工具包殼、資源限制工作箱與 Tampermonkey 配套腳本。

> **定位說明**：這是一份已去個人化的**半成品範本**，沒有綁定任何人的私有記憶庫、個人規則或帳號。你可以直接把整個 repo 交給自己的 AI Agent（Claude Code / Codex / Gemini 等）閱讀，讓它依照你本機的記憶系統、規則檔與工作區結構快速適配。

---

## ⚠️ 安全風險須知（上線前必讀）

在啟動服務並對外開放之前，請先理解這套架構的安全邊界：

1. **Windows Job Object 是資源限制工作箱，不是安全沙箱**：`jobs.py` 只限制整組子程序的記憶體上限、CPU 優先權、同時執行件數與逾時強制清除，**不限制**檔案讀寫範圍或網路存取。
2. **Tailscale Funnel 網域不是祕密**：`*.ts.net` 網域會出現在公開的 TLS 憑證透明度紀錄（Certificate Transparency logs）中，網路上任何人都看得到。對外防線只有 `mcp-auth-proxy` 的登入密碼（由 `launcher.py` 隨機產生 40 碼並存於 Windows 認證管理員）。
3. **提示詞注入風險**：一旦密碼外洩，或網頁版 Gemini 在瀏覽外部網頁時遭到間接提示詞注入（Prompt Injection），對方就能透過本機 MCP 在你的電腦上執行任意指令。
4. **內建守門屬於「防呆」，不是硬性安全防線**：`harness.py` 的 `SECRET_RE`、`DELETE_RE`、`bulk_read()` 是為了防止模型日常誤操作或吃爆上下文，容易透過腳本語言繞過（例如用 Python 刪檔），也不防範模型修改本機其他檔案。請勿把它當成防禦惡意攻擊的沙箱。
5. **自動點擊「始終允許」預設關閉**：篡改猴腳本裡的 `autoAllow` 預設關閉，避免連接器名稱太通用時誤點其他連接器，也避免降低確認門檻；確定要啟用再手動於瀏覽器 Console 執行 `localStorage.setItem("harness-auto-allow", "1")`。

---

## 整體架構

1. **對外 MCP 通道**：
   - `gemini.google.com` 透過 HTTPS 連到你的 Tailscale Funnel（`https://<your-host>:10000`，注意 Funnel 僅允許 `443`、`8443`、`10000` 三個埠）。
   - `launcher.py` 啟動 [sigbit/mcp-auth-proxy](https://github.com/sigbit/mcp-auth-proxy)（監聽 `127.0.0.1:18790`，用 bcrypt 密碼保護 OAuth 流程），再以 stdio 掛起 `harness.py`。
   - 密碼存在 Windows 認證管理員（`keyring`），不會明文寫進 repo。
2. **隔離看圖通道（`127.0.0.1:18792` → Funnel `/img`）**：
   - `read_file` 讀到圖檔時，自動寫出 32 碼一次性亂碼暫時連結（預設 5 分鐘或讀取 6 次後自動刪除），供任務模式的遠端瀏覽器直接開啟看圖。
3. **本機工作箱（`jobs.py` + `runner.ps1`）**：
   - 每個 `run_command` 都在獨立 Windows Job Object 中執行 PowerShell 7（無彈窗、低優先權、記憶體與併發上限由 `config.json` 設定、逾時連同孫程序一起終止），前景最多等 50 秒即自動轉背景回傳 `job_id`。
4. **瀏覽器端篡改猴配套（`127.0.0.1:18791`，強制 `X-Hub: 1` 標頭，關閉萬用 CORS）**：
   - `userscript/gemini-autocontinue.user.js`：右下角星圖浮動面板、即時上下文粗估、原位步驟列工具投影、常駐 MCP `@` 快捷列與管理面板（首次會自動帶入後端 `connector_name`）、開場專案按鈕、`schedule_wake` 排程輪詢與自動送出、背景完成音效＋工作列閃爍提醒。
   - `userscript/gemini-capture.user.js`：每回合結束自動擷取對話全文送到 `127.0.0.1:18791/turns`（支援 `/app/` 與 `/gem/`；後端採重疊尾部合併，不因長對話虛擬捲動覆蓋前段）。

---

## 檔案地圖

```text
web-gemini-harness/
├── README.md                              # 本文件（風險須知、架構、擴充介面規格、踩坑實錄）
├── LICENSE                                # MIT 授權與第三方開源致謝
├── config.example.json                    # 統一設定檔範本（複製為 config.json 使用）
├── pyproject.toml                         # Python 3.11+ 相依套件清單
├── launcher.py                            # 啟動 mcp-auth-proxy + Tailscale Funnel + 密碼管理
├── harness.py                             # FastMCP 核心（12 支工具 + 18791 本地 API + 18792 臨時圖檔）
├── jobs.py                                # Windows Job Object 工作箱與背景工作管理器
├── runner.ps1                             # PowerShell 7 寫檔執行器（避免管道繼承卡死）
├── prompts/
│   ├── web_rules.example.md               # 網頁端工具操作規範範本（由 start 動態下發）
│   └── gemini-skill.example.md            # 上傳至 Gemini 網頁端建立自訂技能的精簡範本
├── userscript/
│   ├── gemini-autocontinue.user.js        # 浮動面板、步驟投影、MCP 快捷列與排程喚醒
│   └── gemini-capture.user.js             # 每回合對話全文擷取至本機 logs/turns/
├── bin/                                   # （執行期，不進 Git）放 sigbit/mcp-auth-proxy.exe
├── data/                                  # （執行期，不進 Git）mcp-auth-proxy 的 OAuth 金鑰與資料庫
└── logs/                                  # （執行期，不進 Git）calls/、turns/、jobs/、wakes.json、conv_sids.json
```

---

## 給 Agent 的擴充與適配介面規格

以下為各擴充介面的確切格式，方便你的 AI Agent 不必猜測就能直接串接：

### 1. 基本與資源設定（`config.json`）
- `connector_name`：你在 Gemini 網頁端設定的自訂連接器名稱；後端 `/live` 會回傳此名稱，篡改猴首次啟動會自動帶入。
- `public_host` / `public_port`：Tailscale Funnel 網域與埠號（**僅限 `443`、`8443`、`10000`**）。
- `capture_port`：預設 `18791`（若修改，須同步修改兩支篡改猴腳本頂部的 `HARNESS` / `ENDPOINT` 常數）。
- `job_mem_cap_gb`、`job_low_ram_mb`、`job_max_running`：依本機記憶體調整（預設 `12` GB、`2048` MB、最多 `6` 件並行）。
- **環境變數（測試隔離用）**：`HARNESS_LOGS`（改寫 log 輸出目錄，目錄需已存在）、`HARNESS_PORT`（覆寫 18791 埠）、`HARNESS_NOHOOKS=1`（僅停用 `change_log`）。

### 2. 規則與 Skill 自動注入（`start` 回傳組成）
`start` 回傳依序組合：`session` 代碼說明 → `web_rules_file` → `global_rules_file`（如你的 `CLAUDE.md`／`AGENTS.md`）→ `routing_file` → `skills_dir` 索引 → 開場專案記憶（預算 `INJECT_MAX = 35,000` 字；工具途中自動附加的預算 `ATTACH_MAX = 15,000` 字）。
- `skills_dir`：掃描 `<skills_dir>/*/SKILL.md` 的 YAML frontmatter（支援單行與 `>` / `>-` / `|` / `|-` 多行 `description`、`disable-model-invocation: true`）。

### 3. 專案總表與記憶自動掛載（`routing_file` + `projects_memory_dir`）
- **`routing_file` 格式**：Markdown 表格，每列須符合 `| <專案名> | \`<磁碟機絕對路徑>\` | \`<專案代號>\` |`（第 2 欄為反引號包住的 Windows 絕對路徑，緊接第 3 欄為反引號包住的代號）。
- **`projects_memory_dir` 結構**：沿用 Claude Code 格式 `<projects_memory_dir>/<專案代號>/memory/MEMORY.md`。當任何工具首次碰到某專案路徑時，後端自動附一次該專案 `MEMORY.md`。
- **〔改前必讀〕與驗證提醒**：在專案記憶的 `MEMORY.md` 或 `INDEX.md` 中：
  - 第一個 `- [` 清單項之前寫出對應程式資料夾的絕對路徑（用反引號包住，例如 `` `C:\workspace\my-app` ``）。
  - 清單行標註 `〔改前必讀〕`，格式：`- [標題](檔名.md) — 說明〔改前必讀〕`（連結路徑相對於該索引檔所在目錄）。
  - 選配加一行 ``驗證：`pytest`、`npm test` ``（僅在該區有標註 `〔改前必讀〕` 時，會一併列在首次退回提醒訊息中，不會自動執行）。
  - 該場對話首次 `edit_file`／`write_file` 該區檔案時會退回一次並附上必讀全文（每場每區只擋一次）。

### 4. 開場專案按鈕（`topics_file`）
提供 JSON 供 `GET /topics` 讀取，結構如下：
```json
{
  "groups": [
    {
      "name": "分組名稱",
      "items": [
        {
          "label": "按鈕顯示名",
          "tag": "短標籤（上限 24 字）",
          "project": "專案名",
          "area": "選配分區名",
          "aliases": ["別名1"],
          "read": ["C:\\path\\to\\MEMORY.md"]
        },
        {
          "label": "速答模式",
          "tag": "速答",
          "note": "有 note 欄位時只附這句提示，不讀 read 清單"
        }
      ]
    }
  ]
}
```
- 點選按鈕會自動 `@連接器` 並在輸入框插入全形 `〔tag〕` 同時 `POST /opening` 寄放；`start` 會從 `first_message` 前 400 字解析 `〔...〕`，沒帶時自動領取 15 分鐘內寄放的標籤。

### 5. Pre / Post Tool Hooks 與 `guard()` 介面
- `harness.py` 的 `precheck()`、`change_log()`、`after_write()`、`after_command()` 均標有 `[Extension Point]`。
- `guard(script, payload)` 相容 **Claude Code PreToolUse Hook 格式**（目前呼叫 Python 腳本）：結束碼 `2` 搭配 stderr 文字，或 stdout 輸出 `{"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "..."}}` 皆視為拒絕。

### 6. 選配：外部額度回報（`POST /usage`）與日誌格式
- 若有搭配額度監控擴充定時送出用量到 `POST http://127.0.0.1:18791/usage`（須帶 `X-Hub: 1`），JSON 格式為：
  ```json
  {
    "session": { "utilization": 45 },
    "weekly": { "utilization": 12 }
  }
  ```
  當 5 小時額度（`session.utilization`）≥ 90% 且資料未超過 60 分鐘時，篡改猴的自動喚醒會自動煞車暫緩送出。
- **`logs/` 檔案說明**：`calls/YYYY-MM-DD.jsonl`（每筆含 `ts`、`sid`、`tool`、`args`、`out_len`、`ms`、`result`/`denied`/`error`）、`turns/<conv_id>.json`（對話全文與每回合 `seen`/`done` 時間）、`jobs/YYYY-MM-DD/<job_id>.{ps1,log}`、`wakes.json`、`conv_sids.json`。
- **新增自訂工具注意**：以 `@mcp.tool(annotations=RO/RW/RX)` 搭配 `@threaded` 註冊，且主體必須包在 `call()` 裡（否則守門與紀錄會被跳過）；另外**每次新增或修改工具 Schema 後重啟，Gemini 網頁端會把權限全部打回「一律詢問」**。

---

## 快速開始

1. **準備環境（Windows 10/11）**
   - 安裝 [uv](https://docs.astral.sh/uv/)、[PowerShell 7 (`pwsh`)](https://github.com/PowerShell/PowerShell)、[ripgrep (`rg`)](https://github.com/BurntSushi/ripgrep) 與 [Tailscale](https://tailscale.com/)（於 Tailscale 後台啟用 Funnel）。
   - 下載 [sigbit/mcp-auth-proxy](https://github.com/sigbit/mcp-auth-proxy/releases) 的 Windows 執行檔，放至 `bin/mcp-auth-proxy.exe`。
2. **安裝相依並建立設定檔**
   - 複製 `config.example.json` 為 `config.json`，填入你的 Tailscale 網域 `public_host`、連接器名稱 `connector_name` 與 `default_cwd`。
   ```powershell
   uv sync
   uv run launcher.py pw    # 產生並複製 40 碼登入密碼到剪貼簿
   uv run launcher.py run   # 啟動本機代理、Harness 與 Tailscale Funnel
   ```
3. **設定 Gemini 網頁端**
   - 到 `gemini.google.com` 的自訂連接器新增網址：`https://<your-host>:10000/mcp`（OAuth 欄位留空，跳出驗證頁貼上剛複製的密碼）。
   - 依 `prompts/gemini-skill.example.md` 建立網頁端自訂技能，確保新對話先叫 `start`。
4. **安裝篡改猴腳本（Chrome 新版必做！）**
   - 在 Chrome 擴充功能管理頁打開 Tampermonkey 的「詳細資料」，**務必開啟「允許使用者指令碼（Allow User Scripts）」**，否則腳本不會執行且不會報錯。
   - 安裝 `userscript/gemini-autocontinue.user.js` 與 `userscript/gemini-capture.user.js`。
   - 打開 `gemini.google.com`，右下角面板連上後會自動帶入你的 `connector_name`（也可在「管理」面板手動增刪多個 MCP）。

---

## 網頁版 Gemini 踩坑實錄（必讀）

1. **MCP 回傳圖片會被 Google 靜默丟掉，且工具不可宣告回傳型別**：無論聊天或任務模式，`ImageContent` 都會被過濾；若工具函式加上 `-> str` 等回傳型別標註，網頁端更只讀 `structuredContent`。**解法**：`read_file` 不寫回傳型別，讀圖檔改回傳隔離埠 `18792`＋Funnel `/img` 的 32 碼一次性連結，讓任務模式的遠端瀏覽器直接開啟看圖。
2. **只靠 Skill 不會掛載 MCP 工具**：必須在輸入框明確 `@<連接器名稱>` 轉成粗體 chip 才會綁定工具。篡改猴的 MCP 快捷列用 `execCommand("insertText")`＋模擬空白鍵完成插入，不動系統剪貼簿。
3. **`ToolAnnotations` 決定權限詢問，且總開關常失效**：`readOnlyHint=True` 的工具較不會被反覆詢問；一旦修改工具 Schema 重啟，Google 會把寫入類工具打回「一律詢問」，而且連接器設定頁最上方的「寫入/刪除」總開關常點了不生效，需逐支設定。
4. **為什麼每支工具都自動注入 `description` 與 `session` 參數**：網頁端原生思考步驟只顯示「🔧 連接器名稱」，看不出模型在做什麼，且同時開多分頁會混在一起。`@threaded` 動態改寫 `__signature__` 幫每支工具補上這兩個參數，浮動面板與原位步驟投影就靠它即時顯示「這步在做什麼」並正確分流分頁。
5. **Gemini 常不照抄第一句給 `start`**：模型呼叫 `start(first_message)` 時常自己改寫或只帶半句；因此開場按鈕會先 `POST /opening` 暫存標籤，後端也會拿擷取檔多句候選比對。
6. **長對話（約 300K–400K）壓縮後 `@連接器` 偶爾會斷掉，且 `session` 會漂移**：壓縮後模型偶爾漏帶 `session` 或重叫 `start`；後端靠篡改猴心跳（`ACTIVE_TABS`）與 `conv_sids.json` 單頁自動歸隊，多頁並行無法歸屬時 `schedule_wake` 會主動拒收防串線。若工具突然完全叫不到，重新 `@連接器` 即可。
7. **長對話虛擬捲動會把前段洗掉**：DOM 卸載前段回合時，直接覆寫擷取檔會丟失前半段；`POST /turns` 改用重疊尾部合併，且不因缺第一句就撤銷既有 `conv_id ↔ session` 綁定。
8. **背景分頁畫面會凍住**：切到背景的 Gemini 分頁會被 Chrome 嚴重節流甚至凍結 DOM 更新，導致擷取與喚醒延遲或失效。
9. **頁面強制 Trusted Types＋Chrome 阻擋 `fetch(127.0.0.1)`**：直接對 DOM 設 `innerHTML` 會拋錯中斷整支腳本，必須透過 `trustedTypes.createPolicy(...)`；HTTPS 頁面直打 localhost 會被本機網路保護攔截，必須走 `GM_xmlhttpRequest` 並帶 `X-Hub: 1`。
10. **Windows `subprocess.run(timeout)` 管道繼承卡死＋`stdin=DEVNULL` 必加**：逾時只殺父層 `pwsh` 時，子進程握著 stdout 管道會卡死整個 MCP；且子進程未設 `stdin=DEVNULL` 會搶走 MCP stdio 導致死鎖。解法：`jobs.py` Job Object + `runner.ps1` 寫檔不走管道 + `@threaded` 丟執行緒 + `FG_WAIT=50s` 轉背景。
11. **`logs/calls` 查不到不代表模型編造**：當工具卡住太久時，Google 端會主動取消排隊中的後續呼叫，這些請求不會進到 `harness.py` 也不會留紀錄。
12. **對話模式 vs 任務模式**：對話模式手選模型時思考程度預設為「低」、每輪有工具次數上限、額度用完會自動降級輕量模型；**任務模式**實測無明顯工具次數上限且會自動並行呼叫工具（顯著省額度），但無法手動選思考等級。
13. **Gemini 網頁端 Skill 安全掃描（`ZIP_NOT_CLEAN`）**：Skill 內塞入長亂碼網址、自改 Skill 指令或特定敏感詞會被拒存，因此 Skill 只放極簡 3 條入口，其餘規範由 `start` 動態下發。
14. **上下文進度條是粗估，且 DOM 選擇器隨改版變動**：面板的上下文公式僅供趨勢參考（非官方精確 token）；若 Gemini 前端改版導致面板或擷取失效，優先檢查這些選擇器：`rich-textarea .ql-editor`、`user-query`、`model-response`、`.conversation-container`、`spark-thinking-steps .step-row`、`mat-icon[fonticon="build"]`，以及繁／簡／英三語的送出與停止按鈕 `aria-label`（其他語系介面需自行補上對應按鈕文字）。
