"""在自己的電腦啟動會議記錄工具：準備環境、開伺服器、打開瀏覽器。只用標準函式庫。"""

import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import venv
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
INSTALLED = VENV / "installed.txt"
PORT = 8765
URL = f"http://127.0.0.1:{PORT}"
MODEL = "ggml-small-q5_1.bin"


def find_model() -> Path:
    for folder in (HERE, HERE / "models", HERE.parent):
        if (folder / MODEL).is_file():
            return folder / MODEL
    sys.exit(f"找不到 {MODEL}，請把它放在 {HERE.parent}")


def install() -> None:
    wanted = (HERE / "requirements.txt").read_text(encoding="utf-8")
    if PYTHON.exists() and INSTALLED.exists() and INSTALLED.read_text(encoding="utf-8") == wanted:
        return
    print("第一次使用，正在安裝套件，大約需要一兩分鐘…", flush=True)
    venv.create(VENV, with_pip=True)
    subprocess.run([PYTHON, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                    "--only-binary", ":all:", "-r", HERE / "requirements.txt"], check=True)
    INSTALLED.write_text(wanted, encoding="utf-8")


def local_password() -> str:
    path = HERE / ".local-password"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(24), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def is_running() -> bool:
    try:
        with urllib.request.urlopen(f"{URL}/healthz", timeout=2) as response:
            return response.read() == b'{"ok":true}'
    except (urllib.error.URLError, OSError):
        return False


def open_when_ready(address: str) -> None:
    for _ in range(120):
        if is_running():
            webbrowser.open(address)
            return
        time.sleep(0.5)


def main() -> None:
    if sys.version_info < (3, 13):
        sys.exit(f"需要 Python 3.13 以上，目前是 {sys.version.split()[0]}。")
    address = f"{URL}/#local={local_password()}"
    if is_running():
        print("會議記錄工具已經在執行，直接打開瀏覽器。")
        webbrowser.open(address)
        return
    if not shutil.which("ffmpeg"):
        sys.exit("找不到 ffmpeg。請在 PowerShell 執行：winget install Gyan.FFmpeg，裝好後重新啟動。")
    model = find_model()
    install()
    if "--no-browser" not in sys.argv:
        threading.Thread(target=open_when_ready, args=(address,), daemon=True).start()
    print(f"會議記錄工具執行中：{URL}\n用完關掉這個視窗就會停止。", flush=True)
    env = os.environ | {
        "APP_PASSWORD": local_password(),
        "WHISPER_MODEL": str(model),
        # 邏輯核心數的一半接近實體核心數，跑滿反而比較慢
        "WHISPER_THREADS": str(max(1, (os.cpu_count() or 2) // 2)),
        "PYTHONUTF8": "1",
    }
    try:
        code = subprocess.run([PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                               "--port", str(PORT), "--log-level", "warning"], cwd=HERE, env=env).returncode
    except KeyboardInterrupt:
        return
    if code:
        sys.exit(f"程式無法啟動。如果上面寫著 address already in use，代表 {PORT} 埠被其他程式占用。")


if __name__ == "__main__":
    main()
