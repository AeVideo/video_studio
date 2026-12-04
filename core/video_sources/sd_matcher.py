"""
sd_matcher.py

Клиент к Kaggle SD/Ken Burns серверу (img2img loop + Ken Burns FFmpeg).
Вызывается из MatchWorker как fallback когда footage.status == low_confidence
или no_candidates — вместо Pixabay.

API сервера:
  POST /generate  {prompt, duration, fps, seed, steps, strength, zoom, force_mode}
  GET  /download/{video_id} -> mp4

Результат совместим со структурой footage в shots_footage.json:
  source: "sd_generated"
  video_link: http://...
  duration, score, mode (static|dynamic)
"""

import os
import requests
from typing import Optional


SD_DEFAULT_FPS      = 24
SD_DEFAULT_STEPS    = 12
SD_DEFAULT_STRENGTH = 0.35
SD_DEFAULT_ZOOM     = 1.001
SD_TIMEOUT_GENERATE = 900   # 15 минут — динамические сцены могут долго генерить
SD_TIMEOUT_DOWNLOAD = 120


def generate_sd_video(
    prompt: str,
    duration: float,
    server_url: str,
    server_token: str = "",
    force_mode: Optional[str] = None,   # 'static' | 'dynamic' | None (авто)
    fps: int = SD_DEFAULT_FPS,
    steps: int = SD_DEFAULT_STEPS,
    strength: float = SD_DEFAULT_STRENGTH,
    zoom: float = SD_DEFAULT_ZOOM,
    seed: int = 42,
    negative_prompt: str = (
        "ugly, blurry, deformed, low quality, disfigured, bad anatomy, "
        "extra limbs, fused fingers, cartoon, anime, watermark, text"
    ),
) -> Optional[dict]:
    """
    Генерирует одно видео через SD сервер на Kaggle.
    Возвращает dict совместимый с footage или None при ошибке.
    """
    # Обогащаем промпт для SD — Pexels-промпты слишком короткие для генерации
    prompt = prompt + ", cinematic, photorealistic, dramatic lighting, early 20th century, film grain"

    url = server_url.rstrip("/")
    headers = {"Authorization": f"Bearer {server_token}"} if server_token else {}

    payload = {
        "prompt": prompt,
        "negative_prompt": negative_prompt,
        "duration": duration,
        "fps": fps,
        "steps": steps,
        "strength": strength,
        "zoom": zoom,
        "seed": seed,
    }
    if force_mode:
        payload["force_mode"] = force_mode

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

    video_id = result.get("video_id")
    if not video_id:
        print(f"    SD: нет video_id в ответе: {result}")
        return None

    return {
        "source":       "sd_generated",
        "video_link":   f"{url}/download/{video_id}",
        "video_id":     video_id,
        "duration":     result.get("duration", duration),
        "score":        0.5,       # условный score — видео сгенерировано под промпт
        "mode":         result.get("mode", "dynamic"),
        "size_mb":      result.get("size_mb", 0),
        "best_offset":  0.0,
        "source_query": prompt[:80],
    }


def download_sd_video(video_link: str, out_path: str, token: str = "") -> bool:
    """Скачивает готовое видео с SD сервера на диск."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = requests.get(video_link, headers=headers, timeout=SD_TIMEOUT_DOWNLOAD, stream=True)
        resp.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        return True
    except Exception as e:
        print(f"    SD download ошибка: {e}")
        return False
