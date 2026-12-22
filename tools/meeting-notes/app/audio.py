"""音檔處理：解壓縮 Craig 的 zip、轉成 16 kHz 單聲道、切出有人說話的片段。"""

import re
import subprocess
import wave
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
FRAME_SECONDS = 0.03
WINDOW_SECONDS = 28.0
WINDOW_GAP = 0.4
AUDIO_EXTENSIONS = {
    ".flac", ".wav", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus",
    ".webm", ".mp4", ".wma", ".mka",
}
# Craig 分軌檔名是「1-使用者名稱.flac」
CRAIG_TRACK = re.compile(r"^\d+-(.+)$")


class AudioError(Exception):
    """可以直接顯示給使用者看的音檔錯誤。"""


@dataclass
class Region:
    """一段連續的說話聲，時間是相對於整份錄音的秒數。"""

    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


def is_audio(name: str) -> bool:
    return Path(name).suffix.lower() in AUDIO_EXTENSIONS


def speaker_from_filename(name: str) -> str:
    stem = Path(name).stem
    match = CRAIG_TRACK.match(stem)
    return match.group(1) if match else stem


def extract_zip(path: Path, dest: Path, max_bytes: int) -> tuple[list[tuple[str, Path]], str]:
    """只取出音檔與 info.txt。回傳 ([(原始檔名, 路徑)], info.txt 內容)。

    一律用自己產生的檔名寫入，zip 裡的路徑不會影響寫入位置；
    用實際解壓的位元組數計算上限，不相信 zip 標頭。
    """
    tracks: list[tuple[str, Path]] = []
    info = ""
    written = 0
    try:
        with zipfile.ZipFile(path) as archive:
            for index, item in enumerate(archive.infolist()):
                name = Path(item.filename.replace("\\", "/")).name
                if item.is_dir() or name.startswith("."):
                    continue
                if name.lower() == "info.txt":
                    with archive.open(item) as source:
                        info = source.read(64 * 1024).decode("utf-8", "replace")
                    continue
                if not is_audio(name):
                    continue
                target = dest / f"zip-{index}{Path(name).suffix.lower()}"
                with archive.open(item) as source, target.open("wb") as out:
                    while block := source.read(1024 * 1024):
                        written += len(block)
                        if written > max_bytes:
                            raise AudioError("zip 解壓縮後的檔案太大。")
                        out.write(block)
                tracks.append((name, target))
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise AudioError("zip 檔無法解開，檔案可能損壞或有密碼。") from exc
    return tracks, info


def to_wav(source: Path, target: Path) -> None:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe",
         "-i", str(source), "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-c:a", "pcm_s16le", str(target)],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not target.exists():
        raise AudioError("無法讀取這個音檔，請確認檔案沒有損壞。")


def _levels(path: Path) -> np.ndarray:
    """每 30 毫秒的音量（dBFS）。分塊讀取，長錄音也不會吃光記憶體。"""
    frame = int(SAMPLE_RATE * FRAME_SECONDS)
    levels = []
    with wave.open(str(path), "rb") as wav:
        while data := wav.readframes(frame * 2000):
            samples = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768
            usable = len(samples) // frame * frame
            if usable:
                power = (samples[:usable].reshape(-1, frame) ** 2).mean(axis=1)
                levels.append(10 * np.log10(power + 1e-12))
    return np.concatenate(levels) if levels else np.empty(0, dtype=np.float32)


def find_regions(path: Path, threshold_db: float = -45, max_gap: float = 0.8,
                 min_length: float = 0.25, max_length: float = 25.0) -> list[Region]:
    """找出有聲音的片段；太長的片段從最安靜的地方切開，避免切在字中間。"""
    levels = _levels(path)
    active = np.flatnonzero(levels > threshold_db)
    if not len(active):
        return []

    gap_frames = int(max_gap / FRAME_SECONDS)
    breaks = np.flatnonzero(np.diff(active) > gap_frames)
    starts = np.concatenate(([active[0]], active[breaks + 1]))
    ends = np.concatenate((active[breaks], [active[-1]])) + 1

    max_frames = int(max_length / FRAME_SECONDS)
    search_from = int(max_length * 0.6 / FRAME_SECONDS)
    total = len(levels) * FRAME_SECONDS
    regions = []
    for start, end in zip(starts.tolist(), ends.tolist()):
        if (end - start) * FRAME_SECONDS < min_length:
            continue
        pieces = []
        while end - start > max_frames:
            cut = start + search_from + int(np.argmin(levels[start + search_from:start + max_frames]))
            pieces.append((start, cut))
            start = cut
        pieces.append((start, end))
        for index, (a, b) in enumerate(pieces):
            # 只在整段的頭尾留一點餘裕，內部切點不重疊，才不會重複轉錄
            lead = 0.2 if index == 0 else 0
            tail = 0.3 if index == len(pieces) - 1 else 0
            regions.append(Region(max(0.0, a * FRAME_SECONDS - lead),
                                  min(total, b * FRAME_SECONDS + tail)))
    return regions


def make_windows(regions: list[Region]) -> list[list[Region]]:
    """把相鄰片段併成接近 30 秒的視窗。

    Whisper 不論音檔多短都要算滿 30 秒，一次多塞幾段可以省下大量運算。
    """
    windows: list[list[Region]] = []
    seconds = 0.0
    for region in regions:
        needed = region.duration + WINDOW_GAP
        if not windows or seconds + needed > WINDOW_SECONDS:
            windows.append([])
            seconds = 0.0
        windows[-1].append(region)
        seconds += needed
    return windows


def read_window(path: Path, window: list[Region]) -> tuple[np.ndarray, list[float]]:
    """回傳併好的取樣，以及每個片段在視窗裡的起點秒數。"""
    pieces, offsets = [], []
    position = 0
    gap = np.zeros(int(WINDOW_GAP * SAMPLE_RATE), dtype=np.float32)
    with wave.open(str(path), "rb") as wav:
        for region in window:
            wav.setpos(min(wav.getnframes(), int(region.start * SAMPLE_RATE)))
            data = wav.readframes(int(region.duration * SAMPLE_RATE))
            samples = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768
            offsets.append(position / SAMPLE_RATE)
            pieces += [samples, gap]
            position += len(samples) + len(gap)
    return np.concatenate(pieces), offsets


def duration(self) -> float:
        return self.end - self.start


def is_audio(name: str) -> bool:
    return Path(name).suffix.lower() in AUDIO_EXTENSIONS


def speaker_from_filename(name: str) -> str:
    stem = Path(name).stem
    match = CRAIG_TRACK.match(stem)
    return match.group(1) if match else stem


def extract_zip(path: Path, dest: Path, max_bytes: int) -> tuple[list[tuple[str, Path]], str]:
    """只取出音檔與 info.txt。回傳 ([(原始檔名, 路徑)], info.txt 內容)。

    一律用自己產生的檔名寫入，zip 裡的路徑不會影響寫入位置；
    用實際解壓的位元組數計算上限，不相信 zip 標頭。
    """
    tracks: list[tuple[str, Path]] = []
    info = ""
    written = 0
    try:
        with zipfile.ZipFile(path) as archive:
            for index, item in enumerate(archive.infolist()):
                name = Path(item.filename.replace("\\", "/")).name
                if item.is_dir() or name.startswith("."):
                    continue
                if name.lower() == "info.txt":
                    with archive.open(item) as source:
                        info = source.read(64 * 1024).decode("utf-8", "replace")
                    continue
                if not is_audio(name):
                    continue
                target = dest / f"zip-{index}{Path(name).suffix.lower()}"
                with archive.open(item) as source, target.open("wb") as out:
                    while block := source.read(1024 * 1024):
                        written += len(block)
                        if written > max_bytes:
                            raise AudioError("zip 解壓縮後的檔案太大。")
                        out.write(block)
                tracks.append((name, target))
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise AudioError("zip 檔無法解開，檔案可能損壞或有密碼。") from exc
    return tracks, info


def to_wav(source: Path, target: Path) -> None:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe",
         "-i", str(source), "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-c:a", "pcm_s16le", str(target)],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not target.exists():
        raise AudioError("無法讀取這個音檔，請確認檔案沒有損壞。")


def _levels(path: Path) -> np.ndarray:
    """每 30 毫秒的音量（dBFS）。分塊讀取，長錄音也不會吃光記憶體。"""
    frame = int(SAMPLE_RATE * FRAME_SECONDS)
    levels = []
    with wave.open(str(path), "rb") as wav:
        while data := wav.readframes(frame * 2000):
            samples = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768
            usable = len(samples) // frame * frame
            if usable:
                power = (samples[:usable].reshape(-1, frame) ** 2).mean(axis=1)
                levels.append(10 * np.log10(power + 1e-12))
    return np.concatenate(levels) if levels else np.empty(0, dtype=np.float32)


def find_regions(path: Path, threshold_db: float = -45, max_gap: float = 0.8,
                 min_length: float = 0.25, max_length: float = 25.0) -> list[Region]:
    """找出有聲音的片段；太長的片段從最安靜的地方切開，避免切在字中間。"""
    levels = _levels(path)
    active = np.flatnonzero(levels > threshold_db)
    if not len(active):
        return []

    gap_frames = int(max_gap / FRAME_SECONDS)
    breaks = np.flatnonzero(np.diff(active) > gap_frames)
    starts = np.concatenate(([active[0]], active[breaks + 1]))
    ends = np.concatenate((active[breaks], [active[-1]])) + 1

    max_frames = int(max_length / FRAME_SECONDS)
    search_from = int(max_length * 0.6 / FRAME_SECONDS)
    total = len(levels) * FRAME_SECONDS
    regions = []
    for start, end in zip(starts.tolist(), ends.tolist()):
        if (end - start) * FRAME_SECONDS < min_length:
            continue
        pieces = []
        while end - start > max_frames:
            cut = start + search_from + int(np.argmin(levels[start + search_from:start + max_frames]))
            pieces.append((start, cut))
            start = cut
        pieces.append((start, end))
        for index, (a, b) in enumerate(pieces):
            # 只在整段的頭尾留一點餘裕，內部切點不重疊，才不會重複轉錄
            lead = 0.2 if index == 0 else 0
            tail = 0.3 if index == len(pieces) - 1 else 0
            regions.append(Region(max(0.0, a * FRAME_SECONDS - lead),
                                  min(total, b * FRAME_SECONDS + tail)))
    return regions


def clip(path: Path, region: Region) -> bytes:
    """把一個片段取成獨立的 WAV。"""
    with wave.open(str(path), "rb") as wav:
        wav.setpos(min(wav.getnframes(), int(region.start * SAMPLE_RATE)))
        data = wav.readframes(int(region.duration * SAMPLE_RATE))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(data)
    return buffer.getvalue()


def duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / SAMPLE_RATE
