"""網頁與 API 入口。"""

import asyncio
import hmac
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import audio
from .gemini import Gemini
from .jobs import Job, JobQueue
from .pipeline import Options

STATIC = Path(__file__).resolve().parent.parent / "static"
MAX_FILES = 30


def create_app(gemini: Gemini | None = None, password: str | None = None) -> FastAPI:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    password = (password or os.environ.get("APP_PASSWORD", "")).strip()
    max_bytes = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024
    models = [name.strip() for name in
              os.environ.get("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.6-flash").split(",") if name.strip()]
    configured = bool(password and (gemini or api_key))
    queue = JobQueue(gemini or Gemini(api_key, models), max_unzipped_bytes=max_bytes * 2)

    app = FastAPI(title="會議記錄工具", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # 在讀取上傳內容之前就先檢查密碼與大小
        response = None
        if request.url.path.startswith("/api/"):
            response = await _reject(request)
        response = response or await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def _reject(request: Request):
        if not configured:
            return JSONResponse({"detail": "伺服器還沒設定 GEMINI_API_KEY 或 APP_PASSWORD。"}, 503)
        given = unquote(request.headers.get("authorization", "").removeprefix("Bearer "))
        if not hmac.compare_digest(given.encode(), password.encode()):
            await asyncio.sleep(1)  # 拖慢猜密碼的速度
            return JSONResponse({"detail": "密碼不正確。"}, 401)
        if request.method == "POST":
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                return JSONResponse({"detail": "缺少檔案大小資訊。"}, 411)
            if int(length) > max_bytes:
                return JSONResponse({"detail": f"檔案總共不能超過 {max_bytes // 1024 // 1024} MB。"}, 413)
        return None

    def find_job(job_id: str) -> Job:
        job = queue.get(job_id)
        if not job:
            raise HTTPException(404, "找不到這份工作，伺服器可能重新啟動過，請重新上傳。")
        return job

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/session")
    def session():
        return {"ok": True}

    @app.post("/api/jobs", status_code=202)
    def create_job(files: list[UploadFile] = File(...), title: str = Form("", max_length=100),
                   date: str = Form("", pattern=r"^(\d{4}-\d{2}-\d{2})?$"),
                   names: str = Form("", max_length=5000), agenda: str = Form("", max_length=10000)):
        if len(files) > MAX_FILES:
            raise HTTPException(400, f"一次最多 {MAX_FILES} 個檔案。")
        workdir = Path(tempfile.mkdtemp(prefix="meeting-"))
        saved = []
        try:
            for index, upload in enumerate(files):
                name = Path((upload.filename or "").replace("\\", "/")).name
                if not (audio.is_audio(name) or name.lower().endswith(".zip") or name.lower() == "info.txt"):
                    raise HTTPException(400, f"不支援的檔案：{name}")
                target = workdir / f"upload-{index}{Path(name).suffix.lower()}"
                with target.open("wb") as out:
                    shutil.copyfileobj(upload.file, out, 1024 * 1024)
                saved.append((name, target))
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        options = Options(title.strip(), date, names.strip(), agenda.strip())
        return queue.submit_audio(options, saved, workdir).public()

    class MinutesRequest(BaseModel):
        transcript: str = Field(min_length=1, max_length=1_000_000)
        title: str = Field("", max_length=100)
        date: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
        names: str = Field("", max_length=5000)
        agenda: str = Field("", max_length=10000)

    @app.post("/api/minutes", status_code=202)
    def create_minutes(body: MinutesRequest):
        options = Options(body.title.strip(), body.date, body.names.strip(), body.agenda.strip())
        return queue.submit_minutes(options, body.transcript).public()

    @app.get("/api/jobs/{job_id}")
    def read_job(job: Job = Depends(find_job)):
        return job.public()

    @app.delete("/api/jobs/{job_id}")
    def cancel_job(job: Job = Depends(find_job)):
        job.cancel.set()
        return job.public()

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()
