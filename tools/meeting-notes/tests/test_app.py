import re
import subprocess
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import audio
from app.main import create_app
from app.whisper import Whisper, original_time

AUTH = {"Authorization": "Bearer secret"}


class FakeWhisper:
    """每個片段回一句話，不需要真的模型。"""

    def transcribe_window(self, wav, window):
        return [(region.start, "哈囉") for region in window]


def tone(path, *spans, length=12):
    """在指定的秒數區間發出聲音，其餘靜音。"""
    gate = "+".join(f"between(t,{a},{b})" for a, b in spans)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='0.3*sin(440*2*PI*t)*({gate})':d={length}:s=48000", str(path)], check=True)
    return path


def upload(client, *files, chunk=50_000):
    job = client.post("/api/jobs", headers=AUTH, json={
        "files": [{"name": name, "size": len(data)} for name, data in files]}).json()
    for index, (_, data) in enumerate(files):
        for offset in range(0, len(data), chunk):
            response = client.put(f"/api/jobs/{job['id']}/files/{index}?offset={offset}",
                                  headers=AUTH, content=data[offset:offset + chunk])
            assert response.status_code == 200
    assert client.post(f"/api/jobs/{job['id']}/start", headers=AUTH).status_code == 202
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}", headers=AUTH).json()
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("工作沒有結束")


@pytest.fixture
def client():
    return TestClient(create_app(FakeWhisper(), "secret"))


def test_craig_zip_end_to_end(client, tmp_path):
    archive = tmp_path / "craig.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(tone(tmp_path / "a.flac", (1, 2), (6, 7)), "1-amy.flac")
        z.write(tone(tmp_path / "b.flac", (3, 4)), "2-bob_1.flac")
        z.writestr("info.txt", "Recording x\nStart time:\t2026-12-19T17:22:00.000Z\n")
        z.writestr("raw.dat", "ignored")
    job = upload(client, ("craig.zip", archive.read_bytes()))
    assert job["status"] == "done", job["error"]
    lines = re.findall(r"^\[(\d\d):(\d\d)\] (\w+)：", job["transcript"], re.M)
    assert [line[2] for line in lines] == ["amy", "bob_1", "amy"]
    assert [int(line[1]) for line in lines] == [0, 2, 5]  # 片段開頭各留 0.2 秒
    # UTC 換成台灣時間後跨日
    assert job["facts"] == {"date": "2026-12-20", "start": "01:22", "minutes": 1, "speakers": ["amy", "bob_1"]}


def test_single_recording_has_no_speaker_names(client, tmp_path):
    job = upload(client, ("會議.flac", tone(tmp_path / "a.flac", (1, 2)).read_bytes()))
    assert job["transcript"] == "[00:00] 錄音：哈囉"
    assert job["facts"]["speakers"] == []


def test_repeated_chunk_is_ignored(client):
    job = client.post("/api/jobs", headers=AUTH, json={"files": [{"name": "a.wav", "size": 6}]}).json()
    url = f"/api/jobs/{job['id']}/files/0"
    assert client.put(f"{url}?offset=0", headers=AUTH, content=b"abc").json() == {"received": 3}
    assert client.put(f"{url}?offset=0", headers=AUTH, content=b"abc").json() == {"received": 3}
    assert client.post(f"/api/jobs/{job['id']}/start", headers=AUTH).status_code == 409
    assert client.put(f"{url}?offset=3", headers=AUTH, content=b"defg").status_code == 400
    assert client.put(f"{url}?offset=3", headers=AUTH, content=b"def").json() == {"received": 6}


def test_password_required(client):
    assert client.get("/api/session").status_code == 401
    assert client.get("/api/session", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/session", headers=AUTH).status_code == 200


def test_refuses_to_run_without_password(monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    assert TestClient(create_app(FakeWhisper())).get("/api/session").status_code == 503


def test_upload_limits(monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    client = TestClient(create_app(FakeWhisper(), "secret"))

    def create(name, size):
        return client.post("/api/jobs", headers=AUTH, json={"files": [{"name": name, "size": size}]}).status_code
    assert create("a.exe", 1) == 400
    assert create("a.wav", 2_000_000) == 413
    assert create("a.wav", 1_000_000) == 201


def test_broken_audio_reports_reason(client):
    job = upload(client, ("a.wav", b"junk"))
    assert job["status"] == "failed" and "無法讀取" in job["error"]


def test_silence_reports_reason(client, tmp_path):
    job = upload(client, ("a.flac", tone(tmp_path / "a.flac", (90, 91)).read_bytes()))
    assert job["status"] == "failed" and "沒有偵測到" in job["error"]


def test_zip_size_limit(tmp_path):
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("../../a.wav", b"\0" * 5_000_000)
    with pytest.raises(audio.AudioError):
        audio.extract_zip(path, tmp_path, 1_000_000)
    out = tmp_path / "out"
    out.mkdir()
    tracks, _ = audio.extract_zip(path, out, 10_000_000)
    assert [track[1].parent for track in tracks] == [out]


def test_long_speech_is_split_without_gaps(tmp_path):
    wav = tmp_path / "long.wav"
    audio.to_wav(tone(tmp_path / "long.flac", (0, 70), length=80), wav)
    regions = audio.find_regions(wav)
    assert len(regions) >= 3
    assert all(region.duration <= 25.6 for region in regions)
    assert all(a.end == pytest.approx(b.start) for a, b in zip(regions, regions[1:]))


def test_windows_fit_whisper_and_keep_original_times(tmp_path):
    regions = [audio.Region(i * 30, i * 30 + 9) for i in range(10)]
    windows = audio.make_windows(regions)
    assert [region for window in windows for region in window] == regions
    assert all(sum(r.duration + audio.WINDOW_GAP for r in w) <= 28 for w in windows)

    wav = tmp_path / "a.wav"
    audio.to_wav(tone(tmp_path / "a.flac", (0, 90), length=90), wav)
    samples, offsets = audio.read_window(wav, windows[0])
    assert len(samples) / audio.SAMPLE_RATE == pytest.approx(18.8, abs=0.01)
    assert original_time(1.0, windows[0], offsets) == 1.0
    assert original_time(offsets[1], windows[0], offsets) == 30
    assert original_time(offsets[1] + 2, windows[0], offsets) == 32


def test_window_is_split_when_model_loops(monkeypatch):
    whisper = Whisper("unused")
    whisper._model = object()
    sizes = []

    def decode(wav, window):
        sizes.append(len(window))
        return [(window[0].start, "對" * 40 if len(window) > 1 else "好的")]
    monkeypatch.setattr(whisper, "_decode", decode)
    regions = [audio.Region(i, i + 1) for i in range(3)]
    assert whisper.transcribe_window(None, regions) == [(0, "好的"), (1, "好的"), (2, "好的")]
    monkeypatch.setattr(whisper, "_decode", lambda wav, window: [(0, "嗯" + "，對" * 30)])
    assert whisper.transcribe_window(None, regions[:1]) == [(0, "嗯，對")]
