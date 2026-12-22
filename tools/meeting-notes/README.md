# 會議記錄工具

在瀏覽器上傳會議音檔，得到逐字稿與會議記錄。

- **逐字稿**：伺服器用 whisper.cpp 跑 `ggml-small-q5_1.bin`，再用 OpenCC 轉成台灣繁體。錄音不會傳給第三方 AI。
- **會議記錄**：瀏覽器把逐字稿文字直接傳給 Gemini 整理。

## 金鑰放在哪裡

Gemini 金鑰由使用者在網頁的「設定」輸入，只存在自己瀏覽器的 localStorage，直接傳給 Google。伺服器、部署平台的環境變數、映像檔與記錄裡都沒有這把金鑰。頁面的 Content-Security-Policy 只允許連回本站與 Gemini。

伺服器上唯一的機密是 `APP_PASSWORD`，用來擋住陌生人使用主機的運算資源。

## 使用方式

1. 上傳 Craig 下載的 zip（多軌 FLAC），或一次選多個分軌檔，也可以放單一錄音檔。
2. 需要的話填會議名稱、名稱對照和要逐項對照的議題，瀏覽器會記住。
3. 完成後可以編輯、複製、下載。改過逐字稿後可以按「重寫會議記錄」。

分軌錄音會用檔名（`1-使用者.flac`）當講者。Whisper 不會分辨講者，單一混音檔的每一行都標成「錄音」。

## 在自己的電腦執行（Windows）

需要 Python 3.13 以上與 ffmpeg，並把 `ggml-small-q5_1.bin` 放在這個資料夾或上一層資料夾。

雙擊 `start.bat`。第一次會安裝套件，之後會直接打開瀏覽器。用完關掉黑色視窗就會停止。

- 只有這台電腦連得到（綁定 127.0.0.1）。密碼自動產生並存在 `.local-password`，不必輸入。
- 網址固定是 `http://127.0.0.1:8765`，換瀏覽器會看不到之前的會議與金鑰。

開發時：

```sh
pip install -r requirements-dev.txt
APP_PASSWORD=... WHISPER_MODEL=路徑/ggml-small-q5_1.bin uvicorn app.main:app
python -m pytest
```

## 部署到 Google Cloud Run（選用）

用和 Gemini 金鑰**不同**的 Google Cloud 專案。Cloud Run 需要綁定計費帳戶。

1. 先設費用上限：Billing 的 Budgets & alerts，建立 budget 時選 Spend cap enforcement，範圍選這個專案與 Cloud Run。上限會有延遲，不是絕對的保證。
2. Cloud Run 建立服務，選擇從 GitHub repo 持續部署，建置方式選 Dockerfile。
3. 設定：

| 項目 | 值 | 原因 |
| --- | --- | --- |
| Region | us-central1 | 免費額度以這一區的價格計算 |
| Authentication | 允許公開存取 | 由網站自己的密碼把關 |
| Billing | Instance-based | 聽打在背景執行，請求結束後仍需要 CPU |
| CPU／記憶體 | 4 vCPU／4 GiB | 檔案系統也佔用記憶體 |
| 最少／最多執行個體 | 0／1 | 工作狀態在記憶體，也限制最高用量 |
| 環境變數 | `APP_PASSWORD` | 用不容易猜的長密碼，不要和其他網站共用 |

選填的環境變數：`MAX_UPLOAD_MB`（單次上傳上限，預設 500）。

## 限制

- 25 分鐘、三人分軌的會議實測約需 2,500 vCPU 秒，4 核心約 11 分鐘，記憶體約 500 MB。
- Gemini 免費方案的內容會被 Google 用來改進產品。
- 音檔處理完就刪除。結果只存在瀏覽器，換裝置看不到，重要的會議請下載。
- 伺服器重新啟動時，進行中的工作會中斷，要重新上傳。
