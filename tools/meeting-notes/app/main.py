"""網頁與 API 入口。

伺服器只負責語音轉文字，不經手 Gemini 金鑰：會議記錄由瀏覽器直接呼叫 Google。
"""

import asyncio
import hmac
import os
from pathlib import Path
from urllib.parse import unquote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import audio
from .jobs import Job, JobQueue, Upload
from .whisper import Whisper

STATIC = Path(__file__).resolve().parent.parent / "static"
MAX_FILES = 30
MAX_CHUNK_BYTES = 16 * 1024 * 1024  # Cloud Run 單次請求上限是 32 MiB，所以檔案要分段上傳


class FileInfo(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)


class JobRequest(BaseModel):
    files: list[FileInfo] = Field(min_length=1, max_length=MAX_FILES)


def create_app(whisper=None, password: str | None = None) -> FastAPI:
    password = (password or os.environ.get("APP_PASSWORD", "")).strip()
    max_bytes = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024
    queue = JobQueue(whisper or Whisper(os.environ.get("WHISPER_MODEL", "models/ggml-small-q5_1.bin")),
                     max_unzipped_bytes=max_bytes * 2)

    app = FastAPI(title="會議記錄工具", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        response = await _reject(request) if request.url.path.startswith("/api/") else None
        response = response or await call_next(request)
        # 瀏覽器只能連回本站與 Gemini，就算頁面被插入內容，也無法把金鑰送到別處
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self' https://generativelanguage.googleapis.com; "
            "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def _reject(request: Request) -> JSONResponse | None:
        if not password:
            return JSONResponse({"detail": "伺服器還沒設定 APP_PASSWORD。"}, 503)
        given = unquote(request.headers.get("authorization", "").removeprefix("Bearer "))
        if not hmac.compare_digest(given.encode(), password.encode()):
            await asyncio.sleep(1)  # 拖慢猜密碼的速度
            return JSONResponse({"detail": "密碼不正確。"}, 401)
        return None

    def find_job(job_id: str) -> Job:
        job = queue.get(job_id)
        if not job:
            raise HTTPException(404, "找不到這份工作，伺服器可能重新啟動過，請重新上傳。")
        return job

    def find_upload(index: int, job: Job = Depends(find_job)) -> Upload:
        if job.status != "uploading" or not 0 <= index < len(job.uploads):
            raise HTTPException(409, "這份工作目前不能上傳檔案。")
        return job.uploads[index]

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/session")
    def session():
        return {"ok": True}

    @app.post("/api/jobs", status_code=201)
    def create_job(body: JobRequest):
        files = [(Path(file.name.replace("\\", "/")).name, file.size) for file in body.files]
        for name, _ in files:
            if not (audio.is_audio(name) or name.lower().endswith(".zip") or name.lower() == "info.txt"):
                raise HTTPException(400, f"不支援的檔案：{name}")
        if sum(size for _, size in files) > max_bytes:
            raise HTTPException(413, f"檔案總共不能超過 {max_bytes // 1024 // 1024} MB。")
        return queue.create(files).public()

    @app.put("/api/jobs/{job_id}/files/{index}")
    async def upload_chunk(offset: int, request: Request, upload: Upload = Depends(find_upload)):
        chunk = bytearray()
        async for data in request.stream():
            chunk += data
            if len(chunk) > MAX_CHUNK_BYTES:
                raise HTTPException(413, "單次上傳的分段太大。")
        # 重送已收過的分段時直接回報目前進度，讓瀏覽器可以安全重試
        if offset == upload.received:
            if upload.received + len(chunk) > upload.size:
                raise HTTPException(400, "檔案比宣告的大。")
            with upload.path.open("ab") as out:
                out.write(chunk)
            upload.received += len(chunk)
        return {"received": upload.received}

    @app.post("/api/jobs/{job_id}/start", status_code=202)
    def start_job(job: Job = Depends(find_job)):
        if job.status != "uploading":
            return job.public()
        if any(upload.received != upload.size for upload in job.uploads):
            raise HTTPException(409, "檔案還沒有上傳完整。")
        queue.start(job)
        return job.public()

    @app.get("/api/jobs/{job_id}")
    def read_job(job: Job = Depends(find_job)):
        return job.public()

    @app.delete("/api/jobs/{job_id}")
    def cancel_job(job: Job = Depends(find_job)):
        queue.stop(job)
        return job.public()

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()
