"""
sd_service_manager.py

Гарантирует, что локальный SD-сервер (infra/local_server/server.py,
Ken Burns + img2img-loop на RealisticVision, 127.0.0.1:8766) запущен —
если нет, поднимает его сам через subprocess.

ОТЛИЧИЕ от service_manager.py (subtitle_api): тот сервис живёт в едином
пакете video_studio и запускается через sys.executable. SD-сервер требует
отдельное окружение с torch+diffusers (см. требования infra/local_server/
server.py) — на машине oasis это venv /home/oasis/oasis-gen. Путь к
интерпретатору настраивается переменной окружения SD_SERVICE_PYTHON,
дефолт — путь на машине oasis (другая машина/venv — переопределить env).

Использование:
    from services.sd_service_manager import ensure_running

    if not ensure_running():
        raise RuntimeError("SD-сервер не поднялся")
    # дальше можно requests.post("http://127.0.0.1:8766/generate", ...)
"""

import os
import signal
import subprocess
import sys
import time
import requests

from config.paths import sd_service_log_path, sd_service_pid_path

SD_SERVICE_URL = "http://127.0.0.1:8766"
SD_SERVICE_LOG = sd_service_log_path()
SD_SERVICE_PID_FILE = sd_service_pid_path()

# Другое окружение, не sys.executable — см. докстринг модуля.
SD_SERVICE_PYTHON = os.environ.get("SD_SERVICE_PYTHON", "/home/oasis/oasis-gen/bin/python")
SD_SERVER_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "infra", "local_server", "server.py",
)

_process = None


def _write_pid_file(pid: int):
    os.makedirs(os.path.dirname(SD_SERVICE_PID_FILE), exist_ok=True)
    with open(SD_SERVICE_PID_FILE, "w") as f:
        f.write(str(pid))


def _read_pid_file():
    try:
        with open(SD_SERVICE_PID_FILE) as f:
            return int(f.read().strip())
    except (FileNotFoundError, ValueError):
        return None


def is_running() -> bool:
    try:
        r = requests.get(f"{SD_SERVICE_URL}/", timeout=2)
        return r.status_code == 200
    except requests.RequestException:
        return False


def ensure_running(timeout: float = 120.0) -> bool:
    """Возвращает True, если сервер уже был доступен или успешно поднялся
    за timeout секунд. Таймаут большой (не как у subtitle_api) — холодный
    старт включает загрузку SD-модели в VRAM."""
    global _process

    if is_running():
        return True

    if not os.path.exists(SD_SERVICE_PYTHON):
        print(f"SD_SERVICE_PYTHON не найден: {SD_SERVICE_PYTHON} "
              f"(переопределите переменной окружения SD_SERVICE_PYTHON)")
        return False

    print(f"sd_service не отвечает — запускаю ({SD_SERVICE_PYTHON})...")
    os.makedirs(os.path.dirname(SD_SERVICE_LOG), exist_ok=True)
    log_file = open(SD_SERVICE_LOG, "a", encoding="utf-8")
    log_file.write(f"\n--- запуск {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    log_file.flush()
    _process = subprocess.Popen(
        [SD_SERVICE_PYTHON, SD_SERVER_SCRIPT],
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    _write_pid_file(_process.pid)

    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_running():
            print("sd_service поднялся и отвечает.")
            return True
        time.sleep(1.0)

    print(f"Не удалось дождаться запуска sd_service за {timeout} сек. "
          f"Смотрите лог: {SD_SERVICE_LOG}")
    return False


def stop():
    """Останавливает sd_service — независимо от того, эта ли сессия его
    подняла (через PID-файл, как в service_manager.stop())."""
    global _process
    pid = _process.pid if (_process and _process.poll() is None) else _read_pid_file()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.time() + 10.0  # дольше чем у subtitle_api — выгрузка VRAM
            while is_running() and time.time() < deadline:
                time.sleep(0.3)
            if is_running():
                os.kill(pid, signal.SIGKILL)
                print(f"sd_service (PID {pid}) не остановился за 10 сек — добит SIGKILL.")
            else:
                print(f"sd_service (PID {pid}) остановлен.")
        except ProcessLookupError:
            pass
    _process = None
    try:
        os.remove(SD_SERVICE_PID_FILE)
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    if ensure_running():
        print("OK — сервис доступен на", SD_SERVICE_URL)
    else:
        print("Не удалось поднять сервис.")
