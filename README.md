# Shinsekai Antigravity Bridge

讓 [Shinsekai](https://github.com/RachelForster/Shinsekai) 直接使用本地已認證登入的 **Google Antigravity CLI (`agy`)** 作為大模型推理後端，實現 **完全免 API Key** 的本地化無縫對接。

---

## 這是什麼

本專案提供一個輕量級的本機 OpenAI 兼容橋接伺服器（Local OpenAI-Compatible Bridge），將 Shinsekai 的對話請求即時轉換為本地 `agy` CLI 命令調用：
- **免 API Key**：直接複用本機已登入的 Google 帳號授權與模型配額。
- **結構化對齊**：自動注入台詞 Schema，確保角色對話與動作表情格式 100% 吻合 Shinsekai 解析器。
- **偽流式傳輸**：相容 Shinsekai 的即時 TTS 語音朗讀與 Live2D 口型動畫。
- **安全沙箱隔離**：於獨立空目錄中執行並開啟終端受限沙箱，杜絕 Agent 誤改檔案或執行命令。

---

## 一、 需要複製的文件清單

只需將本專案的以下檔案複製進你的 Shinsekai 專案資料夾即可：

```text
Shinsekai/
├── start_bridge.bat             <-- [放此] 啟動腳本
└── tools/
    ├── antigravity_bridge.py    <-- [放此] 橋接核心服務
    └── test_antigravity_bridge.py (可選) 驗證測試套件
```

---

## 二、 前置需求：已安裝 Antigravity CLI 並登入認證

在新電腦或環境部署前，請確保：

1. **安裝 Antigravity CLI**：確保 `agy` 命令已加入系統環境變數 `PATH`。
2. **完成登入認證**：在終端機中至少執行過一次 `agy` 完成 Google 帳號授權登入。
3. **驗證方式**：在終端機輸入以下指令，確認能正常顯示版本號：
   ```bash
   agy --version
   ```

---

## 三、 操作流程

### 1. 文件放置
- 將 `start_bridge.bat` 放到 Shinsekai 根目錄。
- 將 `antigravity_bridge.py` 放到 Shinsekai 的 `tools/` 目錄下。

### 2. 啟動橋接
雙擊運行 `start_bridge.bat`，終端機顯示以下內容即代表就緒：
```text
========================================================
   Antigravity CLI OpenAI-Compatible Local Bridge
========================================================

[INFO] Starting bridge with embedded Python runtime...
[INFO] [AntigravityBridge] Starting Antigravity Bridge on http://127.0.0.1:8000 (Default Model: gemini-3.8-flash-low)
```

### 3. 設定 Shinsekai
進入 Shinsekai 的設定面板，調整以下 API 參數：

| 設定項目 | 填寫值 |
| :--- | :--- |
| **LLM 提供商** | 選擇 `ChatGPT` 或 `Ollama` |
| **Base URL** | 填寫 `http://127.0.0.1:8000/v1` |
| **API Key** | 填寫 `none`（或任意字元） |
| **模型名稱** | 依清單自行選擇（預設 `gemini-3.8-flash-low`） |

#### 可用模型清單：
- `antigravity-local`（預設別名）
- `gemini-3.8-flash-low`（推薦、預設）
- `gemini-3.8-flash-medium`
- `gemini-3.8-flash-high`
- `gemini-3.7-flash-medium`
- `gemini-3.7-flash-low`
- `gemini-3.7-flash-high`
- `gemini-3.6-flash-medium`
- `gemini-3.1-pro-high`
- `claude-sonnet-4-6`
- `claude-opus-4-6-thinking`

---

## 四、 注意事項

1. **關閉內建工具組**：
   接入 Antigravity 橋接時，請在 Shinsekai 設定中**關閉全部工具組與外部插件**。橋接服務已抑制 Agent 的程式編寫與工具調用，專注於虛擬角色台詞生成。
2. **延遲與 Token 說明**：
   `agy` 呼叫包含約 20k token 的 Agent 底座提示詞（快取命中時約 16k），每次對話生成時間約為 10–20 秒，屬正常現象。
3. **進程守護與釋放**：
   若中途關閉對話或中斷連線，橋接服務會透過 Windows 樹狀強制清理程序自動銷毀底層 `agy` 子進程，防止後台殘留。

---

## 授權

MIT License
