"""逐字稿工作：分段收檔，再依序一次處理一場會議。結果只暫存在記憶體。"""

import logging
import shutil
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import audio, transcript
from .whisper import Whisper

log = logging.getLogger("meeting-notes")
KEEP_SECONDS = 24 * 3600
ABANDONED_UPLOAD_SECONDS = 3600
FINISHED = ("done", "failed", "cancelled")


@dataclass
class Upload:
    name: str
    size: int
    path: Path
    received: int = 0


@dataclass
class Job:
    uploads: list[Upload]
    workdir: Path
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "uploading"  # uploading, queued, running, done, failed, cancelled
    step: str = "上傳中"
    progress: float = 0.0
    error: str = ""
    transcript: str = ""
    facts: dict = field(default_factory=dict)  # 日期、開始時間、長度、與會帳號
    created: float = field(default_factory=time.time)
    cancel: threading.Event = field(default_factory=threading.Event)

    def update(self, step: str, progress: float) -> None:
        self.step, self.progress = step, progress

    def public(self) -> dict:
        return {"id": self.id, "status": self.status, "step": self.step,
                "progress": round(self.progress, 3), "error": self.error,
                "transcript": self.transcript, "facts": self.facts}


class JobQueue:
    def __init__(self, whisper: Whisper, max_unzipped_bytes: int):
        self._whisper = whisper
        self._max_unzipped = max_unzipped_bytes
        self._jobs: dict[str, Job] = {}
        self._executor = ThreadPoolExecutor(max_workers=1)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def create(self, files: list[tuple[str, int]]) -> Job:
        self._forget_old()
        workdir = Path(tempfile.mkdtemp(prefix="meeting-"))
        uploads = []
        for index, (name, size) in enumerate(files):
            path = workdir / f"upload-{index}{Path(name).suffix.lower()}"
            path.touch()
            uploads.append(Upload(name, size, path))
        job = Job(uploads, workdir)
        self._jobs[job.id] = job
        return job

    def start(self, job: Job) -> None:
        job.status = "queued"
        job.update("排隊中", 0.0)
        self._executor.submit(self._run, job)

    def stop(self, job: Job) -> None:
        job.cancel.set()
        if job.status == "uploading":
            job.status = "cancelled"
            shutil.rmtree(job.workdir, ignore_errors=True)

    def _forget_old(self) -> None:
        now = time.time()
        for job in list(self._jobs.values()):
            if job.status == "uploading" and now - job.created > ABANDONED_UPLOAD_SECONDS:
                self.stop(job)
            if job.status in FINISHED and now - job.created > KEEP_SECONDS:
                del self._jobs[job.id]

    def _run(self, job: Job) -> None:
        try:
            job.status = "running"
            self._process(job)
            job.update("逐字稿完成", 1.0)
            job.status = "done"
        except transcript.Cancelled:
            job.status = "cancelled"
        except audio.AudioError as exc:
            job.error = str(exc)
            job.status = "failed"
        except Exception:
            log.exception("工作 %s 發生未預期的錯誤", job.id)
            job.error = "處理時發生未預期的錯誤，請看伺服器記錄。"
            job.status = "failed"
        finally:
            shutil.rmtree(job.workdir, ignore_errors=True)

    def _process(self, job: Job) -> None:
        named: list[tuple[str, Path]] = []
        info = ""
        for upload in job.uploads:
            lower = upload.name.lower()
            if lower.endswith(".zip"):
                job.update("解壓縮", 0.0)
                found, zip_info = audio.extract_zip(upload.path, job.workdir, self._max_unzipped)
                upload.path.unlink(missing_ok=True)
                named += found
                info = info or zip_info
            elif lower == "info.txt":
                info = upload.path.read_bytes()[:64 * 1024].decode("utf-8", "replace")
            else:
                named.append((upload.name, upload.path))
        if not named:
            raise audio.AudioError("沒有找到音檔。")

        # 多個檔案視為一人一軌。Whisper 不會分辨講者，單一混音檔統一標成「錄音」
        separate = len(named) > 1 or audio.CRAIG_TRACK.match(Path(named[0][0]).stem)
        tracks = [transcript.Track(audio.speaker_from_filename(name) if separate else "錄音", path)
                  for name, path in sorted(named)]
        lines, length = transcript.transcribe(self._whisper, tracks, job.workdir, job.cancel, job.update)

        start = transcript.meeting_start(info)
        job.facts = {
            "date": start.strftime("%Y-%m-%d") if start else "",
            "start": start.strftime("%H:%M") if start else "",
            "minutes": max(1, round(length / 60)),
            "speakers": [track.speaker for track in tracks] if separate else [],
        }
        job.transcript = transcript.format_lines(lines)
