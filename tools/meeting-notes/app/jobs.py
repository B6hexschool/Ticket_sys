"""工作佇列：一次處理一份會議，結果只暫存在記憶體，瀏覽器會另外保存一份。"""

import logging
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import audio, pipeline
from .gemini import Cancelled, Gemini, GeminiError

log = logging.getLogger("meeting-notes")
KEEP_SECONDS = 24 * 3600


@dataclass
class Job:
    options: pipeline.Options
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "queued"  # queued, running, done, failed, cancelled
    step: str = "排隊中"
    progress: float = 0.0
    error: str = ""
    transcript: str = ""
    minutes: str = ""
    created: float = field(default_factory=time.time)
    cancel: threading.Event = field(default_factory=threading.Event)

    def update(self, step: str, progress: float) -> None:
        self.step, self.progress = step, progress

    def public(self) -> dict:
        return {
            "id": self.id, "status": self.status, "step": self.step,
            "progress": round(self.progress, 3), "error": self.error,
            "transcript": self.transcript, "minutes": self.minutes,
            "title": self.options.title, "date": self.options.date,
        }


class JobQueue:
    def __init__(self, gemini: Gemini, max_unzipped_bytes: int):
        self._gemini = gemini
        self._max_unzipped = max_unzipped_bytes
        self._jobs: dict[str, Job] = {}
        self._executor = ThreadPoolExecutor(max_workers=1)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def submit_audio(self, options: pipeline.Options, files: list[tuple[str, Path]], workdir: Path) -> Job:
        return self._submit(Job(options), lambda job: self._process_audio(job, files, workdir), workdir)

    def submit_minutes(self, options: pipeline.Options, transcript: str) -> Job:
        job = Job(options, transcript=transcript)
        return self._submit(job, lambda job: self._process_minutes(job, self._facts(options)))

    def _submit(self, job: Job, work, workdir: Path | None = None) -> Job:
        cutoff = time.time() - KEEP_SECONDS
        self._jobs = {key: old for key, old in self._jobs.items()
                      if old.created > cutoff or old.status in ("queued", "running")}
        self._jobs[job.id] = job
        self._executor.submit(self._run, job, work, workdir)
        return job

    def _run(self, job: Job, work, workdir: Path | None) -> None:
        try:
            if job.cancel.is_set():
                raise Cancelled
            job.status = "running"
            work(job)
            job.status = "done"
            job.update("完成", 1.0)
        except Cancelled:
            job.status = "cancelled"
            job.step = "已取消"
        except (GeminiError, audio.AudioError) as exc:
            job.status, job.error = "failed", str(exc)
        except Exception:
            log.exception("工作 %s 發生未預期的錯誤", job.id)
            job.status, job.error = "failed", "處理時發生未預期的錯誤，請看伺服器記錄。"
        finally:
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)

    def _process_audio(self, job: Job, files: list[tuple[str, Path]], workdir: Path) -> None:
        named: list[tuple[str, Path]] = []
        info = ""
        for name, path in files:
            if name.lower().endswith(".zip"):
                job.update("解壓縮", 0.0)
                tracks, zip_info = audio.extract_zip(path, workdir, self._max_unzipped)
                path.unlink(missing_ok=True)
                named += tracks
                info = info or zip_info
            elif name.lower() == "info.txt":
                info = path.read_bytes()[:64 * 1024].decode("utf-8", "replace")
            else:
                named.append((name, path))
        if not named:
            raise audio.AudioError("沒有找到音檔。")

        # 多個檔案視為一人一軌；只有一個檔案且不是 Craig 分軌命名時，當作多人混音
        separate = len(named) > 1 or audio.CRAIG_TRACK.match(Path(named[0][0]).stem)
        tracks = [pipeline.Track(audio.speaker_from_filename(name) if separate else None, path)
                  for name, path in sorted(named)]

        start = pipeline.meeting_start(info)
        if start and not job.options.date:
            job.options.date = start.strftime("%Y-%m-%d")
        lines, length = pipeline.transcribe(
            self._gemini, tracks, workdir, job.options, job.cancel, job.update)
        job.transcript = pipeline.format_transcript(lines)

        facts = [self._facts(job.options), f"錄音長度：約 {max(1, round(length / 60))} 分鐘"]
        if start:
            facts.append(f"開始時間：{start:%Y-%m-%d %H:%M}（台灣時間）")
        if separate:
            facts.append("有錄到音軌的帳號：" + "、".join(track.speaker or "" for track in tracks))
        self._process_minutes(job, "\n".join(fact for fact in facts if fact))

    def _process_minutes(self, job: Job, facts: str) -> None:
        job.minutes = pipeline.write_minutes(
            self._gemini, job.transcript, job.options, facts, job.cancel, job.update)

    @staticmethod
    def _facts(options: pipeline.Options) -> str:
        return f"日期：{options.date}" if options.date else ""
