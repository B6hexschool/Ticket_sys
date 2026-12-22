"""Gemini API 用戶端：處理限流重試、備援模型與回應解析。"""

import json
import re
import threading

import httpx

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_ATTEMPTS = 6


class GeminiError(Exception):
    """可以直接顯示給使用者看的錯誤。"""


class IncompleteResponse(GeminiError):
    """模型的回覆被截斷或格式不對；把工作切小再試通常會成功。"""


class Cancelled(Exception):
    pass


def _retry_delay(error: dict, attempt: int) -> float:
    for detail in error.get("details", []):
        match = re.fullmatch(r"([\d.]+)s", str(detail.get("retryDelay", "")))
        if match:
            return min(float(match.group(1)) + 1, 90)
    return min(5 * 2 ** attempt, 60)


def _is_daily_quota(error: dict) -> bool:
    return any("PerDay" in str(violation.get("quotaId", ""))
               for detail in error.get("details", [])
               for violation in detail.get("violations", []))


class Gemini:
    def __init__(self, api_key: str, models: list[str], transport: httpx.BaseTransport | None = None):
        self.models = models
        self._client = httpx.Client(
            headers={"x-goog-api-key": api_key},
            timeout=httpx.Timeout(300, connect=20),
            transport=transport,
        )

    def generate(self, parts: list[dict], cancel: threading.Event, schema: dict | None = None,
                 on_wait=lambda seconds: None) -> str:
        """依序嘗試每個模型；當日額度用完、忙碌或型號下架時換下一個。"""
        config: dict = {"temperature": 0.2, "maxOutputTokens": 32768}
        if schema:
            config |= {"responseMimeType": "application/json", "responseSchema": schema}
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}

        failure = GeminiError("沒有設定可用的 Gemini 模型。")
        for model in self.models:
            try:
                return self._generate_with(model, body, cancel, on_wait)
            except IncompleteResponse:
                raise
            except _TryNextModel as exc:
                failure = GeminiError(str(exc))
        raise failure

    def _generate_with(self, model: str, body: dict, cancel: threading.Event, on_wait) -> str:
        reason = ""
        for attempt in range(MAX_ATTEMPTS):
            if cancel.is_set():
                raise Cancelled
            error: dict = {}
            try:
                response = self._client.post(f"{BASE_URL}/{model}:generateContent", json=body)
            except httpx.HTTPError:
                reason = "連不上 Gemini，請稍後再試。"
            else:
                if response.status_code == 200:
                    return _text(response.json())
                error = _error(response)
                status = response.status_code
                message = str(error.get("message", ""))[:300]
                if status in (401, 403) or "API key" in message:
                    raise GeminiError("Gemini API 金鑰無效或沒有權限，請檢查 GEMINI_API_KEY。")
                if status == 404:
                    raise _TryNextModel(f"找不到模型 {model}，請更新 GEMINI_MODELS。")
                if status == 429 and _is_daily_quota(error):
                    raise _TryNextModel("今天的 Gemini 免費額度用完了，請明天再試，或在 Google AI Studio 開啟付費。")
                if status != 429 and status < 500:
                    raise GeminiError(f"Gemini 拒絕了這個要求（{status}）：{message}")
                reason = ("Gemini 免費額度暫時用完，請過幾分鐘再試。" if status == 429
                          else "Gemini 目前太忙，請稍後再試。")
            if attempt < MAX_ATTEMPTS - 1:
                delay = _retry_delay(error, attempt)
                on_wait(delay)
                if cancel.wait(delay):
                    raise Cancelled
        raise _TryNextModel(reason)


class _TryNextModel(Exception):
    pass


def _error(response: httpx.Response) -> dict:
    try:
        error = response.json().get("error", {})
    except (json.JSONDecodeError, AttributeError):
        return {}
    return error if isinstance(error, dict) else {}


def _text(payload: dict) -> str:
    candidates = payload.get("candidates") or []
    if not candidates:
        raise IncompleteResponse("Gemini 沒有回傳內容。")
    candidate = candidates[0]
    text = "".join(part.get("text", "") for part in candidate.get("content", {}).get("parts", [])
                   if not part.get("thought"))
    if candidate.get("finishReason") not in (None, "STOP") or not text.strip():
        raise IncompleteResponse(f"Gemini 的回覆不完整（{candidate.get('finishReason')}）。")
    return text
