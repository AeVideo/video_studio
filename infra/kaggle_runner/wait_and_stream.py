import subprocess
import time
import sys

KERNEL = "oasisapplications/sd-wan"
POLL_INTERVAL = 60  # секунд

def get_status():
    r = subprocess.run(
        ["kaggle", "kernels", "status", KERNEL],
        capture_output=True, text=True
    )
    out = r.stdout.strip()
    if "RUNNING" in out:
        return "RUNNING"
    if "QUEUED" in out:
        return "QUEUED"
    if "CANCEL" in out:
        return "CANCELLED"
    if "COMPLETE" in out:
        return "COMPLETE"
    if "ERROR" in out:
        return "ERROR"
    return out

print(f"Жду перехода {KERNEL} в RUNNING...", flush=True)
while True:
    status = get_status()
    print(f"[{time.strftime('%H:%M:%S')}] статус: {status}", flush=True)
    if status == "RUNNING":
        print("RUNNING! Подключаюсь к живому логу...", flush=True)
        break
    if status in ("CANCELLED", "COMPLETE", "ERROR"):
        print(f"Кернел завершился со статусом {status}, выхожу.", flush=True)
        sys.exit(1)
    time.sleep(POLL_INTERVAL)

subprocess.run(["kaggle", "kernels", "logs", "-f", KERNEL])
