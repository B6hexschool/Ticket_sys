# 會議記錄工具

在瀏覽器上傳會議音檔，得到逐字稿與會議記錄。用 Gemini API 聽打與整理，部署在雲端，不需要開自己的電腦跑模型。

## 使用方式

1. 上傳 Craig 下載的 zip（多軌 FLAC），或一次選多個分軌檔，也可以放單一錄音檔。
2. 需要的話填會議名稱、名稱對照和要逐項對照的議題，瀏覽器會記住。
3. 完成後可以編輯、複製、下載。改過逐字稿後可以按「重寫會議記錄」。

分軌錄音會用檔名（`1-使用者.flac`）當講者。單一混音檔由模型分辨講者，長會議前後的「講者A」可能不是同一人。

## 部署到 Render

`render.yaml` 要放在 repo 根目錄。在 Render 建立 Blueprint 並選這個 repo，填入兩個環境變數：

| 變數 | 說明 |
| --- | --- |
| `GEMINI_API_KEY` | 在 [Google AI Studio](https://aistudio.google.com/apikey) 申請 |
| `APP_PASSWORD` | 自己訂，進網站時輸入。請用不容易猜的長密碼 |
| `GEMINI_MODELS` | 選填，依序嘗試的模型，預設 `gemini-3.8-flash,gemini-3.6-flash` |
| `MAX_UPLOAD_MB` | 選填，單次上傳上限，預設 500 |

## 本機執行

需要 Python 3.13 與 ffmpeg。

```sh
pip install -r requirements-dev.txt
GEMINI_API_KEY=... APP_PASSWORD=... uvicorn app.main:app --reload
python -m pytest
```

## 限制

- Gemini 免費方案的內容會被 Google 用來改進產品，付費方案不會。不適合公開的會議請用付費方案。
- 免費額度有速度與每日上限，程式會自動等待，或換用下一個模型。
- 音檔處理完就刪除。結果只存在瀏覽器的 localStorage，換裝置看不到，重要的會議請下載。
- 工作狀態放在記憶體，伺服器重新啟動時，進行中的工作會中斷，要重新上傳。
- Render 免費方案閒置 15 分鐘會休眠，下次開啟約需一分鐘。
