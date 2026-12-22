"""把一場會議的音軌轉成依時間排序的逐字稿。"""

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import audio
from .whisper import Whisper

TAIPEI = timezone(timedelta(hours=8))


class Cancelled(Exception):
    pass


@dataclass
class Track:
    speaker: str
    source: Path


@dataclass
class Line:
    start: float
    speaker: str
    text: str


def meeting_start(info: str) -> datetime | None:
    """從 Craig 的 info.txt 讀開始時間（UTC），換成台灣時間。"""
    match = re.search(r"Start time:\s*(\S+)", info)
    if not match:
        return None
    try:
        start = datetime.fromisoformat(match.group(1))
    except ValueError:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return start.astimezone(TAIPEI)


def timestamp(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def format_lines(lines: list[Line]) -> str:
    return "\n".join(f"[{timestamp(line.start)}] {line.speaker}：{line.text}" for line in lines)


def transcribe(whisper: Whisper, tracks: list[Track], workdir: Path, cancel: threading.Event,
               progress: Callable[[str, float], None]) -> tuple[list[Line], float]:
    """回傳逐字稿與錄音總長（秒）。"""
    prepared = []
    length = 0.0
    for index, track in enumerate(tracks):
        if cancel.is_set():
            raise Cancelled
        progress(f"整理音檔 {index + 1}／{len(tracks)}", 0.05 * index / len(tracks))
        wav = workdir / f"track-{index}.wav"
        audio.to_wav(track.source, wav)
        track.source.unlink(missing_ok=True)
        length = max(length, audio.duration(wav))
        prepared.append((track, wav, audio.make_windows(audio.find_regions(wav))))

    total = sum(len(windows) for _, _, windows in prepared)
    if not total:
        raise audio.AudioError("錄音裡沒有偵測到說話聲。")

    lines: list[Line] = []
    done = 0
    for track, wav, windows in prepared:
        for window in windows:
            if cancel.is_set():
                raise Cancelled
            progress(f"聽打逐字稿 {done + 1}／{total}", 0.05 + 0.95 * done / total)
            lines += [Line(start, track.speaker, text)
                      for start, text in whisper.transcribe_window(wav, window)]
            done += 1
        wav.unlink(missing_ok=True)
    if not lines:
        raise audio.AudioError("錄音裡沒有聽到可以辨識的內容。")
    lines.sort(key=lambda line: line.start)
    return lines, length
