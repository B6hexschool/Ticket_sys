import json
import re
import subprocess
import threading
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app import audio, gemini as gemini_module, pipeline
from app.gemini import Gemini, GeminiError
from app.main import create_app

AUTH = {"Authorization": "Bearer secret"}


def reply(text, finish="STOP"):
    return httpx.Response(200, json={"candidates": [
        {"content": {"parts": [{"text": "想一下", "thought": True}, {"text": text}]}, "finishReason": finish}]})


def fake_gemini(handler, models=("m1",)):
    return Gemini("key", list(models), httpx.MockTransport(handler))


def answer(request):
    """模擬 Gemini：每個音檔片段回一句話，沒有音檔時回會議記錄。"""
    parts = json.loads(request.content)["contents"][0]["parts"]
    count = sum("inlineData" in part for part in parts)
    if count:
        return reply(json.dumps([{"id": i, "text": f"第{i}句"} for i in range(count)]))
    return reply("```markdown\n# 週會\n\n## 決議事項\n無\n```")


def tone(path, *spans, length=12):
    """在指定的秒數區間發出聲音，其餘靜音。"""
    gate = "+".join(f"between(t,{a},{b})" for a, b in spans)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='0.3*sin(440*2*PI*t)*({gate})':d={length}:s=48000", str(path)], check=True)
    return path


def wait(client, job):
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}", headers=AUTH).json()
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("工作沒有結束")


@pytest.fixture
def client():
    return TestClient(create_app(fake_gemini(answer), "secret"))


def test_craig_zip_end_to_end(client, tmp_path):
    archive = tmp_path / "craig.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(tone(tmp_path / "a.flac", (1, 2), (6, 7)), "1-amy.flac")
        z.write(tone(tmp_path / "b.flac", (3, 4)), "2-bob_1.flac")
        z.writestr("info.txt", "Recording x\nStart time:\t2026-12-19T17:22:00.000Z\n")
        z.writestr("raw.dat", "ignored")
    with archive.open("rb") as f:
        response = client.post("/api/jobs", headers=AUTH, files={"files": ("craig.zip", f)}, data={"title": "週會"})
    assert response.status_code == 202
    job = wait(client, response.json())
    assert job["status"] == "done", job["error"]
    speakers = re.findall(r"^\[(\d\d):(\d\d)\] (\w+)：", job["transcript"], re.M)
    assert [s[2] for s in speakers] == ["amy", "bob_1", "amy"]
    assert [int(s[1]) for s in speakers] == [0, 2, 5]  # 開頭各留 0.2 秒
    assert job["minutes"].startswith("# 週會")
    assert job["date"] == "2026-12-20"  # UTC 換成台灣時間後跨日


def test_password_required(client):
    assert client.get("/api/session").status_code == 401
    assert client.get("/api/session", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/session", headers=AUTH).status_code == 200


def test_refuses_to_run_without_password(monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    assert TestClient(create_app(fake_gemini(answer))).get("/api/session").status_code == 503


def test_upload_limits(monkeypatch, client):
    assert client.post("/api/jobs", headers=AUTH, files={"files": ("a.exe", b"x")}).status_code == 400
    monkeypatch.setenv("MAX_UPLOAD_MB", "0")
    small = TestClient(create_app(fake_gemini(answer), "secret"))
    assert small.post("/api/jobs", headers=AUTH, files={"files": ("a.wav", b"x")}).status_code == 413


def test_broken_audio_reports_reason(client):
    job = wait(client, client.post("/api/jobs", headers=AUTH, files={"files": ("a.wav", b"junk")}).json())
    assert job["status"] == "failed" and "無法讀取" in job["error"]


def test_transcript_survives_minutes_failure(tmp_path):
    def handler(request):
        return answer(request) if b"inlineData" in request.content else httpx.Response(400, json={"error": {"message": "no"}})
    client = TestClient(create_app(fake_gemini(handler), "secret"))
    with tone(tmp_path / "1-amy.wav", (1, 2)).open("rb") as f:
        job = wait(client, client.post("/api/jobs", headers=AUTH, files={"files": ("1-amy.wav", f)}).json())
    assert job["status"] == "failed" and "amy：第0句" in job["transcript"]


def test_minutes_can_be_rewritten(client):
    job = wait(client, client.post("/api/minutes", headers=AUTH, json={"transcript": "[00:00] amy：嗨"}).json())
    assert job["status"] == "done" and job["minutes"].startswith("# 週會")


def test_zip_size_limit(tmp_path):
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("../../a.wav", b"\0" * 5_000_000)
    with pytest.raises(audio.AudioError):
        audio.extract_zip(path, tmp_path, 1_000_000)
    out = tmp_path / "out"
    out.mkdir()
    tracks, _ = audio.extract_zip(path, out, 10_000_000)
    assert [t[1].parent for t in tracks] == [out]


def test_long_speech_is_split_without_gaps(tmp_path):
    wav = tmp_path / "long.wav"
    audio.to_wav(tone(tmp_path / "long.flac", (0, 70), length=80), wav)
    regions = audio.find_regions(wav)
    assert len(regions) >= 3
    assert all(r.duration <= 25.6 for r in regions)
    assert all(a.end == pytest.approx(b.start) for a, b in zip(regions, regions[1:]))


def test_batches_stay_under_request_limit():
    regions = [audio.Region(i * 30, i * 30 + 25) for i in range(100)]
    batches = pipeline.make_batches(regions)
    assert [r for b in batches for r in b] == regions
    bytes_per_second = audio.SAMPLE_RATE * 2 * 4 / 3
    assert all(sum(r.duration for r in b) * bytes_per_second < 19_000_000 for b in batches)


def test_missing_segments_are_retried_in_smaller_batches(tmp_path):
    def handler(request):
        parts = json.loads(request.content)["contents"][0]["parts"]
        count = sum("inlineData" in part for part in parts)
        return reply(json.dumps([{"id": 0, "text": "好"}])) if count == 1 else reply("[]")
    wav = tmp_path / "a.wav"
    audio.to_wav(tone(tmp_path / "a.flac", (0, 10)), wav)
    regions = [audio.Region(i, i + 1) for i in range(5)]
    lines = pipeline._transcribe_batch(fake_gemini(handler), pipeline.Track("amy", wav), wav, regions,
                                       pipeline.Options(), threading.Event(), lambda s: None)
    assert [line.start for line in lines] == [0, 1, 2, 3, 4]


def test_rate_limit_waits_then_succeeds(monkeypatch):
    monkeypatch.setattr(gemini_module, "_retry_delay", lambda error, attempt: 0.01)
    calls, waits = [], []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"error": {"message": "slow"}}) if len(calls) < 3 else reply("好")
    assert fake_gemini(handler).generate([], threading.Event(), on_wait=waits.append) == "好"
    assert len(waits) == 2


def test_daily_quota_moves_to_next_model():
    def handler(request):
        if "m1" in request.url.path:
            return httpx.Response(429, json={"error": {"details": [{"violations": [
                {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})
        return reply("備援")
    assert fake_gemini(handler, ("m1", "m2")).generate([], threading.Event()) == "備援"
    with pytest.raises(GeminiError, match="免費額度"):
        fake_gemini(handler, ("m1",)).generate([], threading.Event())
