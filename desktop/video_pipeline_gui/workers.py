"""
gui/workers.py

QThread-обёртки над функциями video-pipeline — тот же паттерн, что уже
использован в openai-whisper/gui/workers.py (FixWorker, WhisperWorker),
просто применённый к новому набору модулей: book_to_script, srt_to_scenes,
scenes_to_shots, pexels_matcher, assemble_video.
"""

import os
import re
import sys
import json
import tempfile

import requests
from PyQt5.QtCore import QThread, pyqtSignal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.script import book_to_script
from core.scenes import srt_to_scenes
from core.scenes import scenes_to_shots
from core.video_sources import pexels_matcher
from core.assembly import assemble_video
from services.service_manager import ensure_running as ensure_subtitle_service

SUBTITLE_SERVICE_URL = "http://127.0.0.1:8800"


def combine_narrative_roles(roles):
    """{part_title: role} -> одна строка для write_script_for_story(narrative_role=...).
    Названия томов совпадают с заголовками '--- part_001 ---' в источнике, так что
    модель видит, к какому куску материала относится каждая роль. Пусто -> None."""
    if not roles:
        return None
    parts = "; ".join(f"{title}: {role}" for title, role in roles.items())
    return f"роли томов (названия — как в заголовках источника): {parts}"


class ScriptWorker(QThread):
    """Источник (.txt / .fb2) -> истории (бэклог) + сценарий первой истории.

    Умная загрузка: файл не читается целиком — применяется стратегия
    сэмплирования в зависимости от content_mode и размера файла.
    Стратегии: full / sample / beginning / middle / ending / chapters.
    """
    log_line = pyqtSignal(str)
    finished_ok = pyqtSignal(bool, str)  # success, путь к script.json или сообщение об ошибке

    def __init__(self, book_path, duration_minutes, language, out_dir,
                 content_mode="documentary",
                 visual_mode="stock",
                 strategy=None,        # None = авто по content_mode
                 chapter_index=None,   # для strategy='chapters'
                 parent=None):
        super().__init__(parent)
        self.book_path = book_path
        self.duration_minutes = duration_minutes
        self.language = language
        self.out_dir = out_dir
        self.content_mode = content_mode
        self.visual_mode = visual_mode
        self.strategy = strategy
        self.chapter_index = chapter_index

    def run(self):
        try:
            from core.script.source_loader import load_source
            client = book_to_script.get_client()

            # Умная загрузка — сэмплирование вместо f.read() целиком
            book_text, src_info = load_source(
                self.book_path,
                content_mode=self.content_mode,
                strategy=self.strategy,
                chapter_index=self.chapter_index,
            )
            self.log_line.emit(
                f"Источник: {src_info['file_type'].upper()} | "
                f"{src_info['total_chars']//1000}k символов всего | "
                f"передаю {src_info['returned_chars']//1000}k (стратегия: {src_info['strategy']}) | "
                f"глав найдено: {src_info['chapters_count']}"
            )

            self.log_line.emit("Разбиваю источник на самостоятельные истории...")
            stories = book_to_script.split_book_into_stories(book_text, client, language=self.language)
            if not stories:
                self.finished_ok.emit(False, "Не удалось выделить ни одной истории")
                return

            first, backlog = stories[0], stories[1:]
            os.makedirs(self.out_dir, exist_ok=True)
            with open(os.path.join(self.out_dir, "stories_backlog.json"), "w", encoding="utf-8") as f:
                json.dump(backlog, f, ensure_ascii=False, indent=2)

            if self.content_mode == "visuals":
                # Режим только визуал: text диктора не нужен — отдельная функция
                # чтобы системный промт не заставлял модель писать text.
                # duration_seconds передаётся снаружи через атрибут (как audio_path).
                duration_seconds = getattr(self, "duration_secs", None) or (self.duration_minutes * 60)
                self.log_line.emit(
                    f"Режим visuals — генерирую только визуальные промты "
                    f"({duration_seconds} сек → ~{round(duration_seconds/25)} сцен)"
                )
                script = book_to_script.write_visuals_for_story(
                    source_text=book_text,
                    duration_seconds=duration_seconds,
                    client=client,
                    visual_mode=self.visual_mode,
                )
            else:
                self.log_line.emit(f"Пишу сценарий для: {first['title']}")
                from core.script.calibration import get_calibrated_chars_per_minute
                chars_per_minute = get_calibrated_chars_per_minute(book_to_script.CHARS_PER_MINUTE_DEFAULT)
                script = book_to_script.write_script_for_story(
                    story=first, source_text=book_text, duration_minutes=self.duration_minutes,
                    language=self.language, client=client, content_mode=self.content_mode,
                    visual_mode=self.visual_mode,
                    chars_per_minute=chars_per_minute,
                    narrative_role=combine_narrative_roles(book_to_script.extract_narrative_roles(book_text)),
                )

            script_path = os.path.join(self.out_dir, "script.json")
            with open(script_path, "w", encoding="utf-8") as f:
                json.dump(script, f, ensure_ascii=False, indent=2)

            content_mode = getattr(self, "content_mode", "overview")

            if content_mode == "visuals":
                # Режим «только визуал» — исходный текст главы = эталон для субтитров
                narration_path = os.path.join(self.out_dir, "narration_text.txt")
                with open(narration_path, "w", encoding="utf-8") as f:
                    f.write(book_text)
                # Копируем готовое аудио в проект
                audio_src = getattr(self, "audio_path", "")
                if audio_src and os.path.exists(audio_src):
                    import shutil as _shutil
                    ext = os.path.splitext(audio_src)[1]
                    audio_dst = os.path.join(self.out_dir, f"narration{ext}")
                    if not os.path.exists(audio_dst):
                        _shutil.copy2(audio_src, audio_dst)
            else:
                # Обычные режимы — пишем narration_text.txt из сцен
                narration_path = os.path.join(self.out_dir, "narration_text.txt")
                with open(narration_path, "w", encoding="utf-8") as f:
                    texts = [s["text"] for s in script if s.get("text", "").strip()]
                    f.write("\n\n".join(texts))

            self.finished_ok.emit(True, script_path)
        except Exception as e:
            self.finished_ok.emit(False, f"Ошибка генерации сценария: {e}")


class SubtitlesWorker(QThread):
    """Озвучка -> распознавание + вычитка по эталону через subtitle_service.
    Использует асинхронный job + опрос статуса — раньше один блокирующий
    POST на 10+ минут не давал вообще никакой обратной связи, GUI выглядел
    зависшим, хотя CPU был загружен на 100%."""
    log_line = pyqtSignal(str)
    progress = pyqtSignal(int, str)  # percent (0-100), message
    finished_ok = pyqtSignal(bool, str)  # success, srt_path или сообщение об ошибке

    def __init__(self, audio_path, narration_text_path, language="ru", parent=None):
        super().__init__(parent)
        self.audio_path = audio_path
        self.narration_text_path = narration_text_path
        self.language = language

    def run(self):
        self.log_line.emit("Проверяю subtitle_service...")

        # Калибровка симв/мин по РЕАЛЬНОЙ готовой озвучке — не зависит от
        # того, успеет ли дальше subtitle_service (транскрипция может упасть
        # по своим причинам), поэтому делаем это первым делом, а не в конце.
        # См. core/script/calibration.py — раньше вместо этого замера везде
        # использовалась захардкоженная угаданная цифра (900 симв/мин),
        # которая разошлась с реальным темпом речи диктора.
        try:
            from core.script.calibration import record_calibration_sample
            record_calibration_sample(self.narration_text_path, self.audio_path)
        except Exception as e:
            self.log_line.emit(f"Калибровка темпа речи пропущена (не критично): {e}")

        if not ensure_subtitle_service():
            self.finished_ok.emit(False, "Не удалось запустить subtitle_service")
            return

        self.log_line.emit("Распознаю речь и сверяю с эталоном...")
        try:
            resp = requests.post(
                f"{SUBTITLE_SERVICE_URL}/transcribe_and_proofread_async",
                json={
                    "audio_path": self.audio_path,
                    "reference_text_path": self.narration_text_path,
                    "language": self.language,
                    "model": "base",  # large-v3 на CPU без GPU непригодно медленный
                },
                timeout=30,
            )
            if not resp.ok:
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text
                self.finished_ok.emit(False, f"Ошибка subtitle_service ({resp.status_code}): {detail}")
                return
            job_id = resp.json()["job_id"]
        except requests.RequestException as e:
            self.finished_ok.emit(False, f"Ошибка subtitle_service: {e}")
            return

        last_message = None
        while True:
            self.msleep(1000)
            try:
                resp = requests.get(f"{SUBTITLE_SERVICE_URL}/job/{job_id}", timeout=10)
                resp.raise_for_status()
                job = resp.json()
            except requests.RequestException as e:
                self.finished_ok.emit(False, f"Ошибка опроса subtitle_service: {e}")
                return

            self.progress.emit(job.get("progress", 0), job.get("message", ""))
            if job.get("message") != last_message:
                self.log_line.emit(job.get("message", ""))
                last_message = job.get("message")

            if job["status"] == "done":
                self.finished_ok.emit(True, job["result"]["fixed_srt_path"])
                return
            if job["status"] == "error":
                self.finished_ok.emit(False, f"Ошибка subtitle_service: {job.get('message', 'неизвестная ошибка')}")
                return


class ShotExpansionWorker(QThread):
    """SRT + script.json -> сцены с реальными таймингами -> развёрнутые шоты."""
    finished_ok = pyqtSignal(bool, str)

    def __init__(self, script_path, srt_path, audio_path, out_dir, visual_mode="stock", parent=None):
        super().__init__(parent)
        self.script_path = script_path
        self.srt_path = srt_path
        self.audio_path = audio_path
        self.out_dir = out_dir
        self.visual_mode = visual_mode

    def run(self):
        try:
            with open(self.script_path, "r", encoding="utf-8") as f:
                script_scenes = json.load(f)

            cues = srt_to_scenes.parse_srt(self.srt_path)
            words = srt_to_scenes.cues_to_word_timings(cues)
            timed = srt_to_scenes.align_scenes_to_words(script_scenes, words)
            timed_dicts = [s.__dict__ for s in timed]

            scenes_timed_path = os.path.join(self.out_dir, "scenes_timed.json")
            with open(scenes_timed_path, "w", encoding="utf-8") as f:
                json.dump({"audio_path": self.audio_path, "srt_path": self.srt_path,
                           "scenes": timed_dicts}, f, ensure_ascii=False, indent=2)

            visuals_by_id = {s["id"]: s.get("visuals", []) for s in script_scenes}
            all_shots = []
            for scene in timed_dicts:
                if scene.get("status") == "missing" or scene.get("start") is None:
                    continue
                visuals = visuals_by_id.get(scene["id"], [])
                all_shots.extend(scenes_to_shots.expand_scene_to_shots(scene, visuals, visual_mode=self.visual_mode))

            shots_path = os.path.join(self.out_dir, "shots_timed.json")
            with open(shots_path, "w", encoding="utf-8") as f:
                json.dump({"audio_path": self.audio_path, "srt_path": self.srt_path,
                           "scenes": all_shots}, f, ensure_ascii=False, indent=2)

            self.finished_ok.emit(True, shots_path)
        except Exception as e:
            self.finished_ok.emit(False, f"Ошибка разбивки на шоты: {e}")


class MatchWorker(QThread):
    """Подбор видео с Pexels/Pixabay по каждому шоту — самый долгий этап."""
    progress = pyqtSignal(int, int, str)  # текущий, всего, id шота
    finished_ok = pyqtSignal(bool, str)

    def __init__(self, shots_path, out_path, pexels_key, pixabay_key=None, aspect_ratio="16:9", parent=None):
        super().__init__(parent)
        self.shots_path = shots_path
        self.out_path = out_path
        self.pexels_key = pexels_key
        self.pixabay_key = pixabay_key
        self.orientation = "portrait" if aspect_ratio == "9:16" else "landscape"
        self._cancelled = False
        self.clip_server_url = ""
        self.clip_server_token = ""
        self.sd_server_url = ""
        self.sd_server_token = ""
        self.sd_width = 768
        self.sd_height = 448

    def cancel(self):
        self._cancelled = True

    def _save_partial(self, data, results):
        """Атомарно сохраняет текущий прогресс подбора в self.out_path."""
        payload = {
            "audio_path": data.get("audio_path"),
            "srt_path": data.get("srt_path"),
            "scenes": results,
        }
        tmp_path = self.out_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.out_path)

    def run(self):
        try:
            with open(self.shots_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            scenes = data["scenes"]

            deepseek_client = pexels_matcher.get_deepseek_client()
            clip_scorer = pexels_matcher.RemoteClipScorer(self.clip_server_url, self.clip_server_token) if self.clip_server_url else pexels_matcher.ClipScorer()
            used_ids = set()
            thumbnails_dir = os.path.join(os.path.dirname(os.path.abspath(self.out_path)),
                                           pexels_matcher.THUMBNAILS_DIR_NAME)

            # --- Resume: загружаем уже готовые сцены если файл существует ---
            done_ids: set = set()
            results = []
            if os.path.exists(self.out_path):
                try:
                    with open(self.out_path, "r", encoding="utf-8") as f:
                        saved = json.load(f)
                    for s in saved.get("scenes", []):
                        if s.get("footage"):
                            results.append(s)
                            done_ids.add(s["id"])
                            # pexels_id есть только у source="stock" (Pexels/Pixabay);
                            # у source="generate" (SD) в footage лежит video_id, не
                            # pexels_id — .get() вместо [...] чтобы не падать и не
                            # обнулять ВЕСЬ прогресс из-за одного generate-шота.
                            pid = s["footage"].get("pexels_id")
                            if pid:
                                used_ids.add(pid)
                    if done_ids:
                        print(f"    Resume: пропускаем {len(done_ids)} уже обработанных сцен")
                except Exception as e:
                    print(f"    Resume: не удалось загрузить прогресс ({e}), начинаем заново")
                    results = []
                    done_ids = set()
                    used_ids = set()

            sources = getattr(self, "sources_enabled", {"pexels": True, "pixabay": True, "archive": True})
            pexels_key = self.pexels_key if sources.get("pexels", True) else None
            pixabay_key = self.pixabay_key if sources.get("pixabay", True) else None

            # Сбрасываем KB-движение в начале новой сессии подбора —
            # чтобы инверсия zoom не тянулась из предыдущего запуска.
            if self.sd_server_url:
                from core.video_sources import sd_matcher as _sd_matcher
                _sd_matcher.reset_kb_state()
                # Автозапуск SD-сервера — только если адрес локальный (127.0.0.1/
                # localhost). Удалённый адрес (Colab/Oracle-туннель) поднимать
                # отсюда нельзя и не нужно — за него отвечает другая машина.
                _sd_host = self.sd_server_url.lower()
                if "127.0.0.1" in _sd_host or "localhost" in _sd_host:
                    from services.sd_service_manager import ensure_running as _ensure_sd_service
                    if not _ensure_sd_service():
                        print("    SD-сервер не поднялся — генерация будет пропущена, "
                              "подбор пойдёт через Pexels/archive.")

            archive_pool = []
            archive_dead_ids = set()
            if pexels_matcher.archive_org_search is not None and sources.get("archive", True):
                archive_dead_ids = pexels_matcher.archive_org_search.load_dead_ids_cache()
                story_summary = " ".join(s["text"] for s in scenes)[:2000]
                theme_queries = pexels_matcher.generate_archive_theme_queries(story_summary, deepseek_client)
                if theme_queries:
                    archive_pool = pexels_matcher.archive_org_search.find_theme_pool(theme_queries)

            for i, scene in enumerate(scenes, 1):
                if scene["id"] in done_ids:
                    self.progress.emit(i, len(scenes), scene["id"])
                    continue
                if self._cancelled:
                    self._save_partial(data, results)
                    self.finished_ok.emit(False, "Отменено пользователем")
                    return
                self.progress.emit(i, len(scenes), scene["id"])

                # ---- generate-путь: шот размечен как source="generate" (visual_mode
                # проекта), минуем Pexels/archive полностью, идём сразу на SD-сервер
                # с заранее известным render ("static"/"dynamic") от DeepSeek — не auto. ----
                if scene.get("source") == "generate" and self.sd_server_url:
                    from core.video_sources import sd_matcher
                    duration = round(scene.get("end", 4.0) - scene.get("start", 0.0), 2) or 4.0
                    sd_footage = sd_matcher.generate_sd_video(
                        prompt=scene.get("text", ""),
                        duration=duration,
                        server_url=self.sd_server_url,
                        server_token=self.sd_server_token,
                        force_mode=scene.get("render"),
                        width=self.sd_width,
                        height=self.sd_height,
                    )
                    matched = dict(scene)
                    if sd_footage:
                        sd_local_path = os.path.join(
                            os.path.dirname(os.path.abspath(self.out_path)),
                            "sd_clips",
                            f"{sd_footage['video_id']}.mp4"
                        )
                        os.makedirs(os.path.dirname(sd_local_path), exist_ok=True)
                        ok = sd_matcher.download_sd_video(
                            sd_footage["video_link"], sd_local_path, self.sd_server_token
                        )
                        if ok:
                            sd_footage["video_link"] = sd_local_path
                            sd_footage["local"] = True
                        matched["footage"] = sd_footage
                        matched["status"] = "sd_generated"
                    else:
                        matched["status"] = "sd_failed"
                    results.append(matched)
                    self._save_partial(data, results)
                    continue

                matched = pexels_matcher.match_scene(
                    scene, deepseek_client, clip_scorer, pexels_key, used_ids,
                    pixabay_key=pixabay_key, thumbnails_dir=thumbnails_dir,
                    orientation=self.orientation, archive_pool=archive_pool,
                    archive_dead_ids=archive_dead_ids,
                )
                # SD fallback — если Pexels/archive не нашли ничего достойного
                # (нет заранее заданного render — сервер классифицирует сам, mode='auto')
                if (self.sd_server_url and
                        matched.get("status") in ("low_confidence", "no_candidates", "scoring_failed")):
                    from core.video_sources import sd_matcher
                    prompt = scene.get("text", "")[:120]
                    duration = round(scene.get("end", 4.0) - scene.get("start", 0.0), 2) or 4.0
                    sd_footage = sd_matcher.generate_sd_video(
                        prompt=prompt,
                        duration=duration,
                        server_url=self.sd_server_url,
                        server_token=self.sd_server_token,
                        width=self.sd_width,
                        height=self.sd_height,
                    )
                    if sd_footage:
                        sd_local_path = os.path.join(
                            os.path.dirname(os.path.abspath(self.out_path)),
                            "sd_clips",
                            f"{sd_footage['video_id']}.mp4"
                        )
                        os.makedirs(os.path.dirname(sd_local_path), exist_ok=True)
                        ok = sd_matcher.download_sd_video(
                            sd_footage["video_link"], sd_local_path, self.sd_server_token
                        )
                        if ok:
                            sd_footage["video_link"] = sd_local_path
                            sd_footage["local"] = True
                        matched["footage"] = sd_footage
                        matched["status"] = "sd_generated"
                results.append(matched)
                self._save_partial(data, results)
                if pexels_matcher.archive_org_search is not None:
                    pexels_matcher.archive_org_search.save_dead_ids_cache(archive_dead_ids)

            # Если сцен не было — всё равно создаём файл с пустым списком.
            if not scenes:
                self._save_partial(data, results)

            self.finished_ok.emit(True, self.out_path)
        except Exception as e:
            self.finished_ok.emit(False, f"Ошибка подбора видео: {e}")


class RegenerateShotWorker(QThread):
    """Перегенерирует подбор видео для ОДНОГО шота, не трогая остальные —
    точечная перегенерация, а не пересчёт всей цепочки заново."""
    finished_ok = pyqtSignal(bool, str)  # success, shot_id или сообщение об ошибке

    def __init__(self, footage_path, shot_id, pexels_key, pixabay_key=None, aspect_ratio="16:9", parent=None):
        super().__init__(parent)
        self.footage_path = footage_path
        self.shot_id = shot_id
        self.pexels_key = pexels_key
        self.pixabay_key = pixabay_key
        self.orientation = "portrait" if aspect_ratio == "9:16" else "landscape"
        self.clip_server_url = ""
        self.clip_server_token = ""
        self.sd_server_url = ""
        self.sd_server_token = ""
        self.sd_width = 768
        self.sd_height = 448

    def run(self):
        try:
            with open(self.footage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            scenes = data["scenes"]

            target_index = next((i for i, s in enumerate(scenes) if s["id"] == self.shot_id), None)
            if target_index is None:
                self.finished_ok.emit(False, f"Шот {self.shot_id} не найден")
                return

            # Исключаем клипы, уже занятые ДРУГИМИ шотами — не хотим дублировать
            # тот же ролик в двух местах ролика при ручной перегенерации.
            used_ids = {
                s["footage"]["pexels_id"]
                for i, s in enumerate(scenes)
                if i != target_index and s.get("footage")
            }

            deepseek_client = pexels_matcher.get_deepseek_client()
            clip_scorer = pexels_matcher.ClipScorer()
            thumbnails_dir = os.path.join(os.path.dirname(os.path.abspath(self.footage_path)),
                                           pexels_matcher.THUMBNAILS_DIR_NAME)

            shot = {k: v for k, v in scenes[target_index].items()
                     if k not in ("footage", "status", "tried_queries")}
            matched = pexels_matcher.match_scene(
                shot, deepseek_client, clip_scorer, self.pexels_key, used_ids,
                pixabay_key=self.pixabay_key, thumbnails_dir=thumbnails_dir,
                orientation=self.orientation,
            )
            scenes[target_index] = matched

            with open(self.footage_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)

            self.finished_ok.emit(True, self.shot_id)
        except Exception as e:
            self.finished_ok.emit(False, f"Ошибка перегенерации: {e}")


class ColabTtsWorker(QThread):
    """Озвучка через удалённый Colab-сервер + FastAPI.

    Поддерживаемые бэкенды (определяются автоматически по GET /):
      • voxcpm2   — VoxCPM2, поле mode=clone/ultimate/design
      • cosyvoice — CosyVoice 2, поле model=cosyvoice
      • edge      — Edge-TTS (резерв)

    Читает script.json и шлёт каждую сцену отдельным POST /generate_tts,
    затем склеивает WAV-файлы через ffmpeg.

    Прогресс сохраняется: готовые чанки кешируются в <project>/tts_cache/.
    При повторном запуске уже готовые сцены пропускаются.
    Для сброса кеша и старта заново — удалить папку tts_cache/.

    POST /generate_tts  { text, language, mode/model, instruct }
    Headers: Authorization: Bearer <token>
    Ответ: audio/wav
    """
    log_line = pyqtSignal(str)
    finished_ok = pyqtSignal(bool, str)  # success, путь к .wav или сообщение об ошибке

    RATE_LIMIT_DELAY = 1.5  # секунд между запросами

    def __init__(self, script_path: str, server_url: str, token: str,
                 out_path: str, lang: str = "ru",
                 instruct: str = "Говори серьёзно, документальный стиль, чёткая дикция",
                 voxcpm_mode: str = "clone",
                 parent=None):
        super().__init__(parent)
        self.script_path = script_path
        self.server_url = server_url.rstrip("/")
        self.token = token
        self.out_path = out_path
        self.lang = lang
        self.instruct = instruct
        self.voxcpm_mode = voxcpm_mode  # clone | ultimate | design
        self._backend = None  # определяется в run() через GET /

    def _detect_backend(self) -> str:
        """GET / → определяем бэкенд по полю models в ответе сервера.
        Возвращает: 'voxcpm2' | 'cosyvoice' | 'edge' | 'unknown'.
        """
        import urllib.request, json
        try:
            req = urllib.request.Request(
                self.server_url + "/",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            models = data.get("models", [])
            if "voxcpm2" in models:
                return "voxcpm2"
            if "cosyvoice" in models:
                return "cosyvoice"
            if "edge" in models:
                return "edge"
            return "unknown"
        except Exception as e:
            self.log_line.emit(f"Не удалось определить бэкенд: {e} — используем cosyvoice")
            return "cosyvoice"

    def _post_tts(self, text: str, out_wav: str) -> None:
        """Шлёт один запрос, сохраняет WAV. Бросает исключение при ошибке."""
        import urllib.request, json

        # Формируем payload под конкретный бэкенд
        if self._backend == "voxcpm2":
            payload_dict = {
                "text": text,
                "language": self.lang,
                "mode": self.voxcpm_mode,
                "instruct": self.instruct,
            }
        else:
            # cosyvoice / edge / unknown — старый формат
            payload_dict = {
                "text": text,
                "language": self.lang,
                "model": "cosyvoice",
                "instruct": self.instruct,
            }

        payload = json.dumps(payload_dict).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        req = urllib.request.Request(
            self.server_url + "/generate_tts",
            data=payload, headers=headers, method="POST",
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            wav_bytes = resp.read()
        if not wav_bytes:
            raise RuntimeError("Сервер вернул пустой ответ")
        with open(out_wav, "wb") as f:
            f.write(wav_bytes)

    def run(self):
        import json, subprocess, time, os
        from pathlib import Path as _Path

        try:
            # ── Определяем бэкенд по ответу сервера ──────────────
            self._backend = self._detect_backend()
            self.log_line.emit(f"Бэкенд TTS: {self._backend}")

            # ── Читаем сцены ──────────────────────────────────────
            with open(self.script_path, "r", encoding="utf-8") as f:
                scenes = json.load(f)
            scenes = [s for s in scenes if s.get("text", "").strip()]
            if not scenes:
                self.finished_ok.emit(False, "script.json не содержит текста сцен.")
                return

            # ── Папка кеша рядом с narration.wav ─────────────────
            cache_dir = _Path(self.out_path).parent / "tts_cache"
            cache_dir.mkdir(exist_ok=True)

            total = len(scenes)
            cached = sum(1 for i in range(total)
                        if (cache_dir / f"chunk_{i:03d}.wav").exists())
            self.log_line.emit(
                f"Сцен: {total} | уже готово: {cached} | осталось: {total - cached}"
            )

            # ── Озвучиваем сцены (пропускаем кешированные) ───────
            for i, scene in enumerate(scenes):
                chunk_path = cache_dir / f"chunk_{i:03d}.wav"

                if chunk_path.exists():
                    self.log_line.emit(
                        f"[{i+1}/{total}] пропуск (кеш): {chunk_path.name}"
                    )
                    continue

                text = scene["text"].strip()
                scene_id = scene.get("id", f"scene_{i+1}")
                self.log_line.emit(
                    f"[{i+1}/{total}] {scene_id} ({len(text)} символов)…"
                )

                # 3 попытки с паузой
                last_error = None
                for attempt in range(3):
                    try:
                        self._post_tts(text, str(chunk_path))
                        last_error = None
                        break
                    except Exception as e:
                        last_error = e
                        self.log_line.emit(
                            f"  попытка {attempt+1}/3 ошибка: {e}"
                        )
                        if attempt < 2:
                            time.sleep(5)

                if last_error:
                    self.finished_ok.emit(
                        False,
                        f"Ошибка на сцене {scene_id} после 3 попыток: {last_error}\n"
                        f"Прогресс сохранён — при повторном запуске продолжит с этой сцены."
                    )
                    return

                # Пауза между запросами — защита от rate limit
                if i < total - 1:
                    time.sleep(self.RATE_LIMIT_DELAY)

            # ── Склеиваем все чанки ───────────────────────────────
            self.log_line.emit("Склеиваю чанки через ffmpeg…")
            chunk_files = [str(cache_dir / f"chunk_{i:03d}.wav") for i in range(total)]

            list_file = str(cache_dir / "chunks.txt")
            with open(list_file, "w") as f:
                for cf in chunk_files:
                    f.write(f"file '{os.path.abspath(cf)}'\n")

            result = subprocess.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                 "-i", list_file, "-ar", "44100", "-ac", "1", self.out_path],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                self.finished_ok.emit(False, f"ffmpeg error: {result.stderr[-500:]}")
                return

            size_kb = os.path.getsize(self.out_path) // 1024
            self.log_line.emit(f"Готово: {self.out_path} ({size_kb} KB)")
            self.finished_ok.emit(True, self.out_path)

        except Exception as e:
            self.finished_ok.emit(False, f"Ошибка Colab TTS: {e}")

class AssembleWorker(QThread):
    """Финальная сборка ролика — повторяет логику assemble_video.main(),
    но вызывает функции напрямую вместо парсинга argv, и шлёт прогресс в GUI."""
    log_line = pyqtSignal(str)
    finished_ok = pyqtSignal(bool, str)

    def __init__(self, footage_path, audio_path, out_path, aspect_ratio="16:9",
                 subtitles_path=None, style_slug=None, parent=None):
        super().__init__(parent)
        self.footage_path = footage_path
        self.audio_path = audio_path
        self.out_path = out_path
        self.aspect_ratio = aspect_ratio
        self.subtitles_path = subtitles_path
        self.style_slug = style_slug

    def run(self):
        try:
            target_width, target_height = assemble_video.ASPECT_RATIOS[self.aspect_ratio]

            with open(self.footage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            scenes = data["scenes"]

            work_dir = tempfile.mkdtemp(prefix="video_assembly_")
            clip_paths, durations = [], []
            placeholder_count, placeholder_seconds = 0, 0.0

            for i, scene in enumerate(scenes):
                footage = scene.get("footage")
                duration = round(scene["end"] - scene["start"], 2)
                if duration <= 0:
                    continue

                self.log_line.emit(f"[{i+1}/{len(scenes)}] {scene['id']}: обрабатываю...")
                raw_path = os.path.join(work_dir, f"raw_{i}.mp4")
                norm_path = os.path.join(work_dir, f"norm_{i}.mp4")
                padded = round(duration + assemble_video.CROSSFADE_SEC, 2)

                if footage:
                    if footage.get("local") and os.path.exists(footage["video_link"]):
                        import shutil
                        shutil.copy2(footage["video_link"], raw_path)
                    else:
                        assemble_video.download_clip(footage["video_link"], raw_path)
                    assemble_video.normalize_clip(
                        raw_path, norm_path, padded,
                        offset=footage.get("best_offset", 0.0),
                        source_duration=footage.get("duration", 0.0),
                        target_width=target_width, target_height=target_height,
                    )
                else:
                    # Раньше здесь было continue — молча пропускало шот, отчего
                    # видео отставало от полной озвучки НАЧИНАЯ с этого места
                    # (не только в конце), а mux_audio() с -shortest потом тихо
                    # обрезал звук по итоговой укороченной длительности видео.
                    # См. assemble_video.generate_placeholder_clip.
                    self.log_line.emit(f"    нет footage для {scene['id']} — вставляю плейсхолдер {padded}с")
                    assemble_video.generate_placeholder_clip(norm_path, padded,
                                                              target_width=target_width, target_height=target_height)
                    placeholder_count += 1
                    placeholder_seconds += duration
                clip_paths.append(norm_path)
                durations.append(padded)

            if not clip_paths:
                self.finished_ok.emit(False, "Нет ни одного клипа для сборки")
                return

            if placeholder_count:
                self.log_line.emit(
                    f"ВНИМАНИЕ: {placeholder_count} шот(ов) без видео заменены заглушкой "
                    f"({placeholder_seconds:.1f} сек суммарно) — проверьте footage.json"
                )

            self.log_line.emit("Склеиваю клипы с кроссфейдом...")
            concat_path = os.path.join(work_dir, "concat.mp4")
            assemble_video.build_crossfade_chain(clip_paths, durations, concat_path)

            self.log_line.emit("Накладываю озвучку...")
            if self.subtitles_path and os.path.exists(self.subtitles_path):
                muxed_path = os.path.join(work_dir, "muxed.mp4")
                assemble_video.mux_audio(concat_path, self.audio_path, muxed_path)
                self.log_line.emit("Прожигаю субтитры (движок OasisSubtitleStudio)...")
                assemble_video.burn_subtitles(muxed_path, self.subtitles_path, self.out_path,
                                               style_slug=self.style_slug)
            else:
                assemble_video.mux_audio(concat_path, self.audio_path, self.out_path)

            self.finished_ok.emit(True, self.out_path)
        except Exception as e:
            self.finished_ok.emit(False, f"Ошибка сборки: {e}")
