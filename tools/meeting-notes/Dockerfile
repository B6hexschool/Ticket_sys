FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

# 和小組原本使用的 ggml-small-q5_1.bin 是同一個檔案，用雜湊值確認內容一致
RUN mkdir models \
    && python -c "import urllib.request as r; r.urlretrieve('https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin', 'models/ggml-small-q5_1.bin')" \
    && echo "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb  models/ggml-small-q5_1.bin" | sha256sum -c -

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY static static

RUN useradd --system app
USER app
ENV PORT=8080
# 工作狀態放在記憶體，所以只能跑一個 worker
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1"]
