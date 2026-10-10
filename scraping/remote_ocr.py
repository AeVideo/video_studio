"""Клиент удалённого OCR (HunyuanOCR на Colab/Kaggle/любой GPU-машине).

Сервер — блокнот colab_ocr_server.ipynb: принимает картинку страницы, отдаёт текст.
Сигнатура __call__(PIL.Image) -> str совпадает с hunyuan_fallback в
fbi_vault_scraper.extract_text_ocr, так что клиент можно передавать туда напрямую.

Адрес и токен: аргументы конструктора или переменные окружения
OCR_SERVER_URL / OCR_SERVER_TOKEN (удобно держать в .env)."""
import io
import os
import time
from typing import Optional, Tuple

import requests

DEFAULT_MAX_SIDE = (2000, 2600)   # при 1375x1800 на мелком шрифте встречались ошибки в именах


class RemoteOcrError(RuntimeError):
    pass


class RemoteOcr:
    def __init__(self, url: str, token: str = "", max_side: Tuple[int, int] = DEFAULT_MAX_SIDE,
                 timeout: float = 300.0, retries: int = 3, backoff: float = 5.0):
        self.url = url.rstrip("/")
        self.token = token
        self.max_side = max_side
        self.timeout = timeout       # одна страница на T4: до ~2 мин, запас x2
        self.retries = retries
        self.backoff = backoff
        self.last_stats: dict = {}

    @classmethod
    def from_env(cls, **kw) -> Optional["RemoteOcr"]:
        url = os.environ.get("OCR_SERVER_URL", "").strip()
        if not url:
            return None
        return cls(url, os.environ.get("OCR_SERVER_TOKEN", "").strip(), **kw)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def health(self, timeout: float = 15.0) -> dict:
        """Бросает RemoteOcrError, если сервер недоступен или токен не подошёл."""
        try:
            r = requests.get(f"{self.url}/health", headers=self._headers(), timeout=timeout)
        except requests.RequestException as e:
            raise RemoteOcrError(f"сервер недоступен: {e}") from e
        if r.status_code == 401:
            raise RemoteOcrError("сервер отклонил токен (401)")
        if r.status_code != 200:
            raise RemoteOcrError(f"сервер ответил {r.status_code}")
        return r.json()

    def _encode(self, img) -> bytes:
        im = img.convert("L") if img.mode not in ("L", "RGB") else img
        im = im.copy()
        im.thumbnail(self.max_side)               # уменьшаем у себя: меньше трафика
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=False)
        return buf.getvalue()

    def __call__(self, img) -> str:
        data = self._encode(img)
        last_err = None
        for attempt in range(1, self.retries + 1):
            try:
                r = requests.post(
                    f"{self.url}/ocr", headers=self._headers(),
                    files={"image": ("page.png", data, "image/png")},
                    data={"max_w": self.max_side[0], "max_h": self.max_side[1]},
                    timeout=self.timeout,
                )
                if r.status_code == 401:
                    raise RemoteOcrError("сервер отклонил токен (401)")   # повторять бессмысленно
                if r.status_code in (413, 422):
                    raise RemoteOcrError(f"сервер не смог обработать страницу: {r.text[:200]}")
                if r.status_code == 200:
                    j = r.json()
                    self.last_stats = {k: j.get(k) for k in ("seconds", "out_tokens", "in_tokens", "truncated")}
                    return j["text"]
                last_err = RemoteOcrError(f"HTTP {r.status_code}: {r.text[:200]}")
            except RemoteOcrError:
                raise
            except requests.RequestException as e:
                last_err = RemoteOcrError(f"сеть: {e}")
            if attempt < self.retries:
                time.sleep(self.backoff * attempt)
        raise last_err
