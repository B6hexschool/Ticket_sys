"""用 whisper.cpp 在本機把語音轉成台灣繁體中文。"""

import os
import re
from pathlib import Path

from opencc import OpenCC

from . import audio

PROMPT = "以下是繁體中文的會議逐字稿，內容是活動票務系統的後端專題討論，包含 API、資料庫、訂單、金流、使用者故事。"

# 28 秒的中文大約 150 個 token；設上限，避免雜音讓模型一直重複同一句
MAX_TOKENS = 200

# 同一小段文字連續出現六次以上，代表模型卡在迴圈，後面的話會漏掉
LOOP = re.compile(r"(.{1,12}?)\1{5,}")
PUNCTUATION = str.maketrans({"﹐": "，", ",": "，", "﹑": "、", "﹔": "；", "?": "？", "!": "！",
                             "\ufffd": None})  # 最後一個是輸出被截斷時留下的半個字


class Whisper:
    def __init__(self, model_path: str, threads: int | None = None):
        self._model_path = model_path
        self._threads = threads or int(os.environ.get("WHISPER_THREADS", 0)) or os.cpu_count() or 1
        self._model = None
        self._opencc = OpenCC("s2twp")

    def transcribe_window(self, wav: Path, window: list[audio.Region]) -> list[tuple[float, str]]:
        """回傳 [(在整份錄音中的秒數, 文字)]。"""
        if self._model is None:
            from pywhispercpp.model import Model
            self._model = Model(self._model_path, n_threads=self._threads,
                                print_progress=False, print_realtime=False)
        lines = self._decode(wav, window)
        if len(window) > 1 and any(LOOP.search(text) for _, text in lines):
            middle = len(window) // 2
            return self.transcribe_window(wav, window[:middle]) + self.transcribe_window(wav, window[middle:])
        return [(start, LOOP.sub(r"\1", text)) for start, text in lines]

    def _decode(self, wav: Path, window: list[audio.Region]) -> list[tuple[float, str]]:
        samples, offsets = audio.read_window(wav, window)
        segments = self._model.transcribe(
            samples, language="zh", initial_prompt=PROMPT, no_context=True, suppress_nst=True,
            # 不做升溫重試：雜音片段會因此慢上好幾倍。卡住時改由 transcribe_window 切小重做
            temperature_inc=0.0, max_tokens=MAX_TOKENS)
        return [(original_time(segment.t0 / 100, window, offsets),
                 self._opencc.convert(text).translate(PUNCTUATION))
                for segment in segments if (text := segment.text.strip())]


def original_time(seconds: float, window: list[audio.Region], offsets: list[float]) -> float:
    """把視窗內的時間換回原錄音的時間；落在間隔的算下一個片段。"""
    index = max(i for i, offset in enumerate(offsets) if i == 0 or offset <= seconds + audio.WINDOW_GAP)
    region = window[index]
    return min(region.end, region.start + max(0.0, seconds - offsets[index]))
