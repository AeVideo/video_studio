"""
sd_matcher.py

Клиент к Kaggle SD/Ken Burns серверу (img2img loop + Ken Burns FFmpeg).
Вызывается из MatchWorker как fallback когда footage.status == low_confidence
или no_candidates — вместо Pixabay.

API сервера:
  POST /generate  {prompt, duration, fps, width, height, mode, kb_move, prev_move}
  GET  /download/{shot_id} -> mp4

Результат совместим со структурой footage в shots_footage.json:
  source: "sd_generated"
  video_link: http://...
  duration, score, mode (static|dynamic), kb_move
"""

import os
import requests
from typing import Optional


SD_DEFAULT_FPS      = 24
SD_TIMEOUT_GENERATE = 900   # 15 минут — динамические сцены могут долго генерить
SD_TIMEOUT_DOWNLOAD = 120

# Глобальное состояние: последнее KB-движение для инверсии следующего шота.
# Сохраняется между вызовами generate_sd_video внутри одной сессии подбора.
_last_kb_move: str = ""


def reset_kb_state():
    """Сбросить состояние KB-движения в начале новой сессии подбора."""
    global _last_kb_move
    _last_kb_move = ""


def generate_sd_video(
    prompt: str,
    duration: float,
    server_url: str,
    server_token: str = "",
    force_mode: Optional[str] = None,   # 'static' | 'dynamic' | None (авто)
    fps: int = SD_DEFAULT_FPS,
    width: int = 768,
    height: int = 448,
) -> Optional[dict]:
    """
    Генерирует одно видео через SD сервер на Kaggle.
    Автоматически передаёт prev_move для инверсии Ken Burns между шотами.
    Возвращает dict совместимый с footage или None при ошибке.
    """
    global _last_kb_move

    url = server_url.rstrip("/")
    headers = {"Authorization": f"Bearer {server_token}"} if server_token else {}

    payload = {
        "prompt":    prompt,
        "duration":  duration,
        "width":     width,
        "height":    height,
        "fps":       fps,
        "mode":      force_mode or "auto",
        "kb_move":   "auto",          # сервер выберет с учётом prev_move
        "prev_move": _last_kb_move,   # движение предыдущего шота
    }

    try:
        resp = requests.post(
            f"{url}/generate",
            json=payload,
            headers=headers,
            timeout=SD_TIMEOUT_GENERATE,
        )
        resp.raise_for_status()
        result = resp.json()
    except Exception as e:
        print(f"    SD генерация ошибка: {e}")
        return None

    shot_id = result.get("shot_id")
    if not shot_id:
        print(f"    SD: нет shot_id в ответе: {result}")
        return None

    # Запоминаем KB-движение этого шота — следующий вызов получит его как prev_move
    _last_kb_move = result.get("kb_move", "")

    return {
        "source":       "sd_generated",
        "video_link":   f"{url}/download/{shot_id}",
        "video_id":     shot_id,          # совместимость с download_sd_video
        "duration":     result.get("duration", duration),
        "score":        0.5,
        "mode":         result.get("mode", "dynamic"),
        "kb_move":      result.get("kb_move", ""),
        "size_mb":      result.get("size_mb", 0),
        "best_offset":  0.0,
        "source_query": prompt[:80],
    }


def download_sd_video(video_link: str, out_path: str, token: str = "") -> bool:
    """Скачивает готовое видео с SD сервера на диск."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = requests.get(
            video_link, headers=headers,
            timeout=SD_TIMEOUT_DOWNLOAD, stream=True
        )
        resp.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        return True
    except Exception as e:
        print(f"    SD download ошибка: {e}")
        return False
