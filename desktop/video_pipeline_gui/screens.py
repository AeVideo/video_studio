"""
gui/screens.py

Экраны линейного wizard'а. Каждый экран не запускает воркеров сам —
только эмитит сигналы наверх, в MainWindow, который владеет ProjectManifest
и всеми QThread-воркерами. Так экраны остаются простыми и без побочных
эффектов, вся оркестрация — в одном месте.
"""

import json
import re
from pathlib import Path
from PyQt5.QtCore import QTimer
import os

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QComboBox,
    QSpinBox, QPushButton, QTextEdit, QFileDialog, QProgressBar,
    QListWidget, QListWidgetItem, QMessageBox, QApplication, QAbstractItemView,
    QCheckBox, QScrollArea, QFrame, QSizePolicy,
)
from PyQt5.QtCore import pyqtSignal, Qt, QSize, QSettings
from PyQt5.QtGui import QIcon, QPixmap


# ---------- 1. Новый проект ----------

# Пять режимов контента — синхронизировано с book_to_script.py и source_loader.py
CONTENT_MODES = [
    ("overview",   "1. Обзор / Трейлер — всё дело целиком"),
    ("part_one",   "2. Часть 1 — завязка, первая треть"),
    ("part_two",   "3. Часть 2 — развитие, середина"),
    ("part_three", "4. Часть 3 — развязка, финал"),
    ("visuals",    "5. Только визуал — промты для готовой озвучки"),
]

CONTENT_MODE_DESCRIPTIONS = {
    "overview":   (
        "Обзор всего материала: цепляющий хук, ключевые моменты, интрига.\n"
        "Допускаются допущения. Финал: призыв подписаться, лайк, поделиться."
    ),
    "part_one":   (
        "Первая треть: завязка, знакомство с героями, главная интрига.\n"
        "Финал: анонс продолжения вопросами, призыв к действию."
    ),
    "part_two":   (
        "Средняя треть: напряжение нарастает, завеса приоткрывается.\n"
        "Финал: анонс развязки вопросами, призыв подписаться."
    ),
    "part_three": (
        "Финальная треть: неожиданная развязка, итоги.\n"
        "Если есть продолжение — создать интерес. Теории, подтекст.\n"
        "Финал: резюме вопросами, призыв к действию."
    ),
    "visuals":    (
        "DeepSeek анализирует текст и создаёт ТОЛЬКО промты визуального ряда.\n"
        "Текст диктора не генерируется — режим для готовой озвучки.\n"
        "Выберите готовый аудиофайл — длительность определится автоматически."
    ),
}

# Варианты роли тома для выпадающего списка в VolumeRangeScreen
NARRATIVE_ROLE_PRESETS = [
    ("",
     "— не задано —"),
    ("Начало дела: познакомить зрителя с главными участниками и эпохой. "
     "Создать атмосферу тревоги и загадки. Закончить на открытом вопросе — "
     "намёке на то, что будет раскрыто дальше.",
     "Начало — знакомство и интрига"),
    ("Продолжение: зритель уже знает участников. Напомни где остановились "
     "(одна фраза). Туман сгущается — появляются новые факты, но больше "
     "вопросов чем ответов. Интрига нарастает с каждой сценой. "
     "Закончить острее чем предыдущая часть.",
     "Продолжение — туман сгущается"),
    ("Финал, дело раскрыто: все нити сходятся. Дай зрителю удовлетворение "
     "— ответы на вопросы, которые строились на протяжении всей серии. "
     "Последний поворот должен быть самым сильным моментом серии.",
     "Финал — развязка"),
    ("Финал, дело не раскрыто: все улики собраны, но узел не завязан. "
     "Дай ощущение что расследование проделано полностью, но правда скрыта "
     "намеренно или утеряна навсегда. Завершай версиями и осторожными "
     "допущениями — теории заговора уместны если хоть косвенно подкреплены "
     "материалом. Финал: не 'мы не знаем', а 'вот что мы знаем — и именно "
     "поэтому это пугает'.",
     "Финал — нераскрытое дело, теории"),
    ("Трейлер: короткий захватывающий обзор всего дела. Не раскрывай "
     "развязку даже если она есть — это реклама серии, не её пересказ. "
     "Каждое предложение должно усиливать желание узнать продолжение. "
     "Финал: вопрос без ответа или шокирующий факт без объяснения.",
     "Трейлер — обзор с интригой"),
]


class NewProjectScreen(QWidget):
    create_requested = pyqtSignal(str, str, int, str, str)      # book_path, language, duration_minutes, content_mode, aspect_ratio
    browse_archive_requested = pyqtSignal(str, int, str, str)   # language, duration_minutes, content_mode, aspect_ratio
    resume_requested = pyqtSignal(str)                          # project_dir
    # flow_requested перенесён в MatchingScreen (задача 0.3)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)

        self.recent_label = QLabel("<b>Недавние проекты</b>")
        self.recent_label.setVisible(False)
        layout.addWidget(self.recent_label)

        self.recent_list = QListWidget()
        self.recent_list.setMaximumHeight(140)
        self.recent_list.setVisible(False)
        self.recent_list.itemDoubleClicked.connect(self._on_resume_clicked)
        layout.addWidget(self.recent_list)

        self.resume_btn = QPushButton("Продолжить выбранный проект")
        self.resume_btn.setVisible(False)
        self.resume_btn.clicked.connect(self._on_resume_clicked)
        layout.addWidget(self.resume_btn)

        layout.addWidget(QLabel("<b>Новый проект</b>"))

        layout.addWidget(QLabel("Тип источника:"))
        self.source_type = QComboBox()
        self.source_type.addItems(["Книга / текстовый файл", "Архив ФБР (FBI Vault)"])
        self.source_type.currentIndexChanged.connect(self._on_source_type_changed)
        layout.addWidget(self.source_type)

        row = QHBoxLayout()
        self.book_path_edit = QLineEdit()
        self.book_path_edit.setPlaceholderText("Путь к .txt или .fb2 файлу источника")
        self.browse_btn = QPushButton("Обзор...")
        self.browse_btn.clicked.connect(self._browse)
        row.addWidget(self.book_path_edit)
        row.addWidget(self.browse_btn)
        self.book_row_widget = QWidget()
        self.book_row_widget.setLayout(row)
        layout.addWidget(self.book_row_widget)

        layout.addWidget(QLabel("Язык сценария и озвучки:"))
        self.language = QComboBox()
        self.language.addItems(["ru", "uk", "en", "de"])
        layout.addWidget(self.language)

        self.duration_label = QLabel("Длительность видео (минут):")
        layout.addWidget(self.duration_label)
        self.duration = QSpinBox()
        self.duration.setRange(1, 60)
        self.duration.setValue(20)
        layout.addWidget(self.duration)

        layout.addWidget(QLabel("Режим контента:"))
        self.content_mode = QComboBox()
        for key, label in CONTENT_MODES:
            self.content_mode.addItem(label, key)
        self.content_mode.setCurrentIndex(0)
        layout.addWidget(self.content_mode)

        # Описание выбранного режима
        self.mode_desc = QLabel(CONTENT_MODE_DESCRIPTIONS.get("overview", ""))
        self.mode_desc.setWordWrap(True)
        self.mode_desc.setStyleSheet("color: #666; font-size: 11px; padding: 2px 4px;")
        layout.addWidget(self.mode_desc)
        self.content_mode.currentIndexChanged.connect(self._on_mode_changed)

        # Блок аудио — только для режима visuals
        self.audio_widget = QWidget()
        audio_layout = QVBoxLayout(self.audio_widget)
        audio_layout.setContentsMargins(0, 0, 0, 0)
        audio_row = QHBoxLayout()
        self.audio_path_edit = QLineEdit()
        self.audio_path_edit.setPlaceholderText("Готовый аудиофайл (.wav / .mp3 / .ogg)")
        self.audio_path_edit.setReadOnly(True)
        self.audio_browse_btn = QPushButton("Обзор...")
        self.audio_browse_btn.clicked.connect(self._browse_audio)
        audio_row.addWidget(self.audio_path_edit)
        audio_row.addWidget(self.audio_browse_btn)
        audio_layout.addLayout(audio_row)
        self.audio_duration_info = QLabel("Аудиофайл не выбран")
        self.audio_duration_info.setStyleSheet("color: #666; font-size: 11px;")
        audio_layout.addWidget(self.audio_duration_info)
        self.audio_widget.setVisible(False)
        layout.addWidget(self.audio_widget)
        self._audio_duration_secs = 0

        layout.addWidget(QLabel("Соотношение сторон:"))
        self.aspect_ratio = QComboBox()
        self.aspect_ratio.addItems(["16:9", "9:16"])
        layout.addWidget(self.aspect_ratio)

        self.create_btn = QPushButton("Создать проект и написать сценарий")
        self.create_btn.clicked.connect(self._on_create)
        layout.addWidget(self.create_btn)

        # Статус генерации — скрыт пока не запущено
        self.script_status_label = QLabel("")
        self.script_status_label.setWordWrap(True)
        self.script_status_label.setVisible(False)
        layout.addWidget(self.script_status_label)

        self.script_progress = QProgressBar()
        self.script_progress.setRange(0, 0)  # бесконечный спиннер
        self.script_progress.setVisible(False)
        layout.addWidget(self.script_progress)

        layout.addStretch()

    def set_recent_projects(self, projects: list):
        self._recent_projects = projects
        self.recent_list.clear()
        for p in projects:
            self.recent_list.addItem(f"{p['label']}  —  {p['stage']} ({p['status']})")
        has_projects = len(projects) > 0
        self.recent_label.setVisible(has_projects)
        self.recent_list.setVisible(has_projects)
        self.resume_btn.setVisible(has_projects)
        if has_projects:
            self.recent_list.setCurrentRow(0)

    def _on_resume_clicked(self):
        row = self.recent_list.currentRow()
        if row < 0 or row >= len(getattr(self, "_recent_projects", [])):
            return
        self.resume_requested.emit(self._recent_projects[row]["project_dir"])

    def _on_source_type_changed(self, index):
        is_archive = index == 1
        self.book_row_widget.setVisible(not is_archive)
        self.create_btn.setText(
            "Выбрать дело из архива" if is_archive else "Создать проект и написать сценарий"
        )

    def _on_mode_changed(self):
        key = self.content_mode.currentData()
        self.mode_desc.setText(CONTENT_MODE_DESCRIPTIONS.get(key, ""))
        is_visuals = key == "visuals"
        self.duration_label.setVisible(not is_visuals)
        self.duration.setVisible(not is_visuals)
        self.audio_widget.setVisible(is_visuals)
        self.create_btn.setText(
            "Создать проект и разбить на сцены" if is_visuals
            else "Создать проект и написать сценарий"
        )

    def _browse_audio(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Выберите аудиофайл", "",
            "Аудио (*.wav *.mp3 *.ogg *.flac *.m4a);;Все файлы (*)"
        )
        if not path:
            return
        self.audio_path_edit.setText(path)
        secs = self._get_audio_duration(path)
        self._audio_duration_secs = secs
        if secs > 0:
            m, s = divmod(int(secs), 60)
            self.audio_duration_info.setText(
                f"✓ Длительность: {m} мин {s:02d} сек ({int(secs)} сек)"
            )
            self.audio_duration_info.setStyleSheet("color: green; font-size: 11px;")
        else:
            self.audio_duration_info.setText("⚠ Не удалось определить длительность")
            self.audio_duration_info.setStyleSheet("color: orange; font-size: 11px;")

    @staticmethod
    def _get_audio_duration(path: str) -> float:
        try:
            from mutagen import File as MutagenFile
            audio = MutagenFile(path)
            if audio and audio.info:
                return float(audio.info.length)
        except Exception:
            pass
        try:
            import subprocess, json as _json
            result = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", path],
                capture_output=True, text=True, timeout=10
            )
            data = _json.loads(result.stdout)
            return float(data["format"]["duration"])
        except Exception:
            pass
        return 0.0

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Выберите источник", "", "Текст и книги (*.txt *.fb2);;Текст (*.txt);;FB2 книга (*.fb2)")
        if path:
            self.book_path_edit.setText(path)

    def _on_create(self):
        if self.source_type.currentIndex() == 1:
            self.browse_archive_requested.emit(
                self.language.currentText(), self.duration.value(),
                self.content_mode.currentData(), self.aspect_ratio.currentText(),
            )
            return
        book_path = self.book_path_edit.text().strip()
        if not book_path or not os.path.exists(book_path):
            QMessageBox.warning(self, "Проверьте путь", "Файл источника не найден.")
            return

        # Показываем что именно пойдёт на генерацию и просим подтверждение
        import os as _os
        fname = _os.path.basename(book_path)
        fsize_kb = _os.path.getsize(book_path) // 1024
        lang = self.language.currentText()
        mode = self.content_mode.currentData()
        aspect = self.aspect_ratio.currentText()

        if mode == "visuals":
            if not self._audio_duration_secs:
                QMessageBox.warning(self, "Нет аудиофайла",
                                    "Выберите готовый аудиофайл чтобы определить длительность.")
                return
            import math
            duration = math.ceil(self._audio_duration_secs / 60)
        else:
            duration = self.duration.value()

        msg = QMessageBox(self)
        msg.setWindowTitle("Подтвердите генерацию сценария")
        msg.setIcon(QMessageBox.Question)
        msg.setText("Запустить генерацию сценария через DeepSeek?")
        msg.setInformativeText(
            f"Файл: {fname} ({fsize_kb} KB)\n"
            f"Язык: {lang} | Длительность: {duration} мин.\n"
            f"Режим: {mode} | Формат: {aspect}\n\n"
            f"Это платный запрос к DeepSeek API."
        )
        msg.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        msg.setDefaultButton(QMessageBox.Cancel)
        if msg.exec_() != QMessageBox.Ok:
            return

        # Блокируем кнопку чтобы исключить повторные нажатия
        self.create_btn.setEnabled(False)
        self.create_btn.setText("Генерация... подождите")

        self._pending_audio_path = self.audio_path_edit.text() if mode == "visuals" else ""
        self._pending_duration_secs = self._audio_duration_secs if mode == "visuals" else 0

        self.create_requested.emit(book_path, lang, duration, mode, aspect)

    def unlock_create_btn(self):
        """Вызывается из main_window когда воркер завершился (успех или ошибка)."""
        self.create_btn.setEnabled(True)
        is_visuals = self.content_mode.currentData() == "visuals"
        self.create_btn.setText(
            "Создать проект и разбить на сцены" if is_visuals
            else "Создать проект и написать сценарий"
        )
        self.resume_btn.setEnabled(True)
        self.script_progress.setVisible(False)

    def show_script_progress(self, message="Генерирую сценарий через DeepSeek..."):
        """Показывает прогресс-бар и статус, блокирует обе кнопки."""
        self.create_btn.setEnabled(False)
        self.create_btn.setText("Генерация... подождите")
        self.resume_btn.setEnabled(False)
        self.script_status_label.setText(message)
        self.script_status_label.setVisible(True)
        self.script_progress.setVisible(True)

    def update_script_status(self, message: str):
        """Обновляет текст статуса во время генерации."""
        self.script_status_label.setText(message)
        self.script_status_label.setVisible(True)


# ---------- 1б. Браузер дел FBI Vault ----------

class CaseBrowserScreen(QWidget):
    case_selected = pyqtSignal(str, str)  # title, url
    back_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Архив ФБР (FBI Vault)</b> — поиск по названию дела"))

        self.status_label = QLabel("Загружаю индекс дел...")
        layout.addWidget(self.status_label)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Поиск (на английском, например: cooper, zodiac, ufo)")
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.search_edit.setEnabled(False)
        layout.addWidget(self.search_edit)

        self.results_list = QListWidget()
        layout.addWidget(self.results_list)

        row = QHBoxLayout()
        back_btn = QPushButton("Назад")
        back_btn.clicked.connect(self.back_requested.emit)
        use_btn = QPushButton("Использовать это дело")
        use_btn.clicked.connect(self._on_use_clicked)
        row.addWidget(back_btn)
        row.addWidget(use_btn)
        layout.addLayout(row)

        self._index = []
        self._current_matches = []

    def set_index(self, index):
        self._index = index
        self.status_label.setText(f"Дел в индексе: {len(index)}")
        self.search_edit.setEnabled(True)
        self._refresh_list("")

    def set_error(self, message: str):
        self.status_label.setText(f"Ошибка загрузки индекса: {message}")

    def _on_search_changed(self, text):
        self._refresh_list(text)

    def _refresh_list(self, query: str):
        q = query.lower().strip()
        self.results_list.clear()
        if not q:
            matches = self._index[:50]
        else:
            words = q.split()
            matches = [c for c in self._index
                       if all(w in c["title"].lower() for w in words)][:50]
        for c in matches:
            self.results_list.addItem(c["title"])
        self._current_matches = matches

    def _on_use_clicked(self):
        row = self.results_list.currentRow()
        if row < 0 or row >= len(self._current_matches):
            QMessageBox.warning(self, "Выберите дело", "Сначала выберите дело из списка.")
            return
        case = self._current_matches[row]
        self.case_selected.emit(case["title"], case["url"])


# ---------- 1в. Выбор томов дела перед скачиванием ----------

class VolumeSelectionScreen(QWidget):
    """Экран 1 из 2 для FBI Vault: только выбор томов и кнопка скачать.
    Никаких настроек OCR здесь нет — они появятся на VolumeRangeScreen
    ПОСЛЕ того как PDF скачаны и посчитаны страницы."""
    download_requested = pyqtSignal(list)   # selected_indices (1-based)
    back_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        self.title_label = QLabel("<b>Тома дела</b>")
        layout.addWidget(self.title_label)

        self.status_label = QLabel("Загружаю список томов...")
        layout.addWidget(self.status_label)

        self.volumes_list = QListWidget()
        self.volumes_list.setSelectionMode(QAbstractItemView.NoSelection)
        layout.addWidget(self.volumes_list)

        select_row = QHBoxLayout()
        select_all_btn = QPushButton("Выбрать все")
        select_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        select_none_btn = QPushButton("Снять все")
        select_none_btn.clicked.connect(lambda: self._set_all_checked(False))
        select_row.addWidget(select_all_btn)
        select_row.addWidget(select_none_btn)
        select_row.addStretch()
        layout.addLayout(select_row)

        btn_row = QHBoxLayout()
        back_btn = QPushButton("Назад")
        back_btn.clicked.connect(self.back_requested.emit)
        self.download_btn = QPushButton("Скачать выбранное")
        self.download_btn.clicked.connect(self._on_download_clicked)
        self.download_btn.setEnabled(False)
        btn_row.addWidget(back_btn)
        btn_row.addWidget(self.download_btn)
        layout.addLayout(btn_row)

        self._volumes = []

    def set_loading(self):
        self.status_label.setText("Загружаю список томов...")
        self.volumes_list.clear()
        self.download_btn.setEnabled(False)

    def set_volumes(self, volumes: list):
        self._volumes = volumes
        self.status_label.setText(f"Всего томов: {len(volumes)}")
        self.volumes_list.clear()
        for v in volumes:
            item = QListWidgetItem(v["title"])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.volumes_list.addItem(item)
        self.download_btn.setEnabled(len(volumes) > 0)

    def set_error(self, message: str):
        self.status_label.setText(f"Ошибка загрузки списка томов: {message}")
        self.download_btn.setEnabled(False)

    def _set_all_checked(self, checked: bool):
        state = Qt.Checked if checked else Qt.Unchecked
        for i in range(self.volumes_list.count()):
            self.volumes_list.item(i).setCheckState(state)

    def _on_download_clicked(self):
        selected_indices = [
            i + 1 for i in range(self.volumes_list.count())
            if self.volumes_list.item(i).checkState() == Qt.Checked
        ]
        if not selected_indices:
            QMessageBox.warning(self, "Выберите тома", "Отметьте хотя бы один том.")
            return
        self.download_btn.setEnabled(False)
        self.status_label.setText("Скачиваю материалы дела — это может занять несколько минут...")
        self.download_requested.emit(selected_indices)


# ---------- 1г. Выбор диапазона OCR и роли тома (новый экран) ----------

class _VolumeRangeRow(QWidget):
    """Одна строка для одного тома: заголовок, всего страниц,
    откуда сканировать, сколько страниц, роль в нарративе + текстовое поле."""

    def __init__(self, pdf_path: str, title: str, total_pages: int, parent=None):
        super().__init__(parent)
        self.pdf_path = pdf_path
        self.total_pages = total_pages

        # Рамка вокруг каждого тома
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 8)

        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        frame_layout = QVBoxLayout(frame)
        frame_layout.setContentsMargins(8, 6, 8, 6)
        frame_layout.setSpacing(4)

        # Заголовок + счётчик страниц
        header_row = QHBoxLayout()
        title_lbl = QLabel(f"<b>{title}</b>")
        title_lbl.setWordWrap(True)
        pages_lbl = QLabel(f"Всего страниц: {total_pages}")
        pages_lbl.setStyleSheet("color: #555;")
        header_row.addWidget(title_lbl, stretch=3)
        header_row.addWidget(pages_lbl, stretch=1, alignment=Qt.AlignRight)
        frame_layout.addLayout(header_row)

        # Сегмент + количество страниц
        range_row = QHBoxLayout()
        range_row.addWidget(QLabel("Сканировать:"))

        self.segment_combo = QComboBox()
        self.segment_combo.addItem("Начало", "start")
        self.segment_combo.addItem("Середина", "middle")
        self.segment_combo.addItem("Конец", "end")
        self.segment_combo.addItem("Равномерно (нач/сер/кон)", "mixed")
        range_row.addWidget(self.segment_combo)

        range_row.addWidget(QLabel("страниц:"))
        self.pages_spin = QSpinBox()
        self.pages_spin.setRange(1, total_pages)
        default = min(15, total_pages)
        self.pages_spin.setValue(default)
        range_row.addWidget(self.pages_spin)

        self.selected_lbl = QLabel()
        self._update_selected_label()
        self.pages_spin.valueChanged.connect(self._update_selected_label)
        self.segment_combo.currentIndexChanged.connect(self._update_selected_label)
        range_row.addWidget(self.selected_lbl)
        range_row.addStretch()
        frame_layout.addLayout(range_row)

        # Роль тома: выпадающий список + редактируемое текстовое поле
        frame_layout.addWidget(QLabel("Роль этого тома в серии:"))

        self.role_preset = QComboBox()
        for role_text, label in NARRATIVE_ROLE_PRESETS:
            self.role_preset.addItem(label, role_text)
        self.role_preset.currentIndexChanged.connect(self._on_preset_changed)
        frame_layout.addWidget(self.role_preset)

        self.role_edit = QTextEdit()
        self.role_edit.setPlaceholderText(
            "Опишите роль этого тома в серии для ДипСика (что акцентировать, "
            "какой тон, что раскрывать, а что оставить в тумане)..."
        )
        self.role_edit.setMaximumHeight(80)
        frame_layout.addWidget(self.role_edit)

        outer.addWidget(frame)

    def _update_selected_label(self):
        n = self.pages_spin.value()
        seg = self.segment_combo.currentData()
        if seg == "mixed":
            chunk = max(1, n // 3)
            self.selected_lbl.setText(
                f"≈{chunk}+{n - chunk*2}+{chunk} стр."
            )
        else:
            self.selected_lbl.setText(f"выбрано: {n} стр.")

    def _on_preset_changed(self, index):
        role_text = self.role_preset.currentData()
        # Предзаполняем поле текстом пресета — пользователь может дописать
        self.role_edit.setPlainText(role_text)

    def get_segment(self) -> str:
        return self.segment_combo.currentData()

    def get_page_count(self) -> int:
        return self.pages_spin.value()

    def get_narrative_role(self) -> str:
        return self.role_edit.toPlainText().strip()


class VolumeRangeScreen(QWidget):
    """Экран 2 из 2 для FBI Vault: появляется ПОСЛЕ скачивания PDF.
    Показывает реальное число страниц каждого тома (посчитано через pdfplumber)
    и даёт выбрать откуда и сколько сканировать + роль тома в нарративе."""

    # pdf_paths, page_ranges_per_pdf, narrative_role_per_pdf
    ocr_requested = pyqtSignal(list, dict, dict)
    back_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Настройка OCR — диапазоны страниц и роль томов</b>"))

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)

        # Прокручиваемая область для строк томов
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._rows_widget = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_widget)
        self._rows_layout.setAlignment(Qt.AlignTop)
        scroll.setWidget(self._rows_widget)
        layout.addWidget(scroll, stretch=1)

        # Удалённый OCR (блокнот colab_ocr_server.ipynb): адрес и токен печатаются в конце его
        # второй ячейки. Пустой адрес = локальный tesseract, как раньше.
        self._qs = QSettings("biblioteka", "video_studio")
        server_row = QHBoxLayout()
        server_row.addWidget(QLabel("OCR-сервер:"))
        self.ocr_url_edit = QLineEdit(self._qs.value("ocr_server_url", ""))
        self.ocr_url_edit.setPlaceholderText("https://….trycloudflare.com  (пусто = локальный tesseract)")
        self.ocr_token_edit = QLineEdit(self._qs.value("ocr_server_token", ""))
        self.ocr_token_edit.setPlaceholderText("токен")
        self.ocr_token_edit.setEchoMode(QLineEdit.Password)
        self.ocr_check_btn = QPushButton("Проверить")
        self.ocr_check_btn.clicked.connect(self._on_check_server)
        server_row.addWidget(self.ocr_url_edit, stretch=3)
        server_row.addWidget(self.ocr_token_edit, stretch=1)
        server_row.addWidget(self.ocr_check_btn)
        layout.addLayout(server_row)
        self.ocr_server_label = QLabel("")
        layout.addWidget(self.ocr_server_label)

        # Качество OCR — общая оценка перед запуском
        self.quality_label = QLabel("")
        self.quality_label.setWordWrap(True)
        layout.addWidget(self.quality_label)

        btn_row = QHBoxLayout()
        back_btn = QPushButton("Назад")
        back_btn.clicked.connect(self.back_requested.emit)
        self.start_btn = QPushButton("Начать OCR и собрать текст")
        self.start_btn.clicked.connect(self._on_start_clicked)
        self.start_btn.setEnabled(False)
        btn_row.addWidget(back_btn)
        btn_row.addWidget(self.start_btn)
        layout.addLayout(btn_row)

        self._rows: list[_VolumeRangeRow] = []
        self._pdf_paths: list[str] = []

    def set_volumes(self, pdf_paths: list, page_counts: dict):
        """Вызывается из MainWindow после скачивания PDF и подсчёта страниц.
        pdf_paths — список путей к скачанным PDF (в порядке томов).
        page_counts — {pdf_path: int}."""
        self._pdf_paths = pdf_paths

        # Очищаем предыдущие строки
        for row in self._rows:
            row.deleteLater()
        self._rows = []

        if not pdf_paths:
            self.status_label.setText("Нет скачанных PDF.")
            self.start_btn.setEnabled(False)
            return

        for pdf_path in pdf_paths:
            title = os.path.splitext(os.path.basename(pdf_path))[0]
            total = page_counts.get(pdf_path, 1)
            row = _VolumeRangeRow(pdf_path, title, total)
            self._rows_layout.addWidget(row)
            self._rows.append(row)

        self.status_label.setText(
            f"Скачано томов: {len(pdf_paths)}. "
            f"Выберите диапазон страниц и роль каждого тома."
        )
        self.start_btn.setEnabled(True)

    def get_ocr_server(self):
        """(url, token); url == '' -> удалённый OCR не используется."""
        return self.ocr_url_edit.text().strip(), self.ocr_token_edit.text().strip()

    def _on_check_server(self):
        url, token = self.get_ocr_server()
        if not url:
            self.ocr_server_label.setText("Адрес пуст — будет использован локальный tesseract.")
            return
        from scraping.remote_ocr import RemoteOcr, RemoteOcrError
        self.ocr_server_label.setText("Проверяю…")
        QApplication.processEvents()
        try:
            info = RemoteOcr(url, token).health(timeout=8)
            self.ocr_server_label.setText(f"✓ Сервер доступен: {info.get('gpu', '')} {info.get('model', '')}")
        except RemoteOcrError as e:
            self.ocr_server_label.setText(f"✗ {e}")

    def set_quality_warning(self, message: str):
        """Вызывается из MainWindow если автопроверка качества обнаружила
        высокую долю маркеров пропусков в уже собранном combined_source.txt."""
        self.quality_label.setText(f"⚠ {message}")
        self.quality_label.setStyleSheet("color: #856404; background: #fff3cd; padding: 4px;")

    def _on_start_clicked(self):
        if not self._rows:
            return

        # Строим page_ranges_per_pdf и narrative_role_per_pdf
        from scraping.fbi_vault_scraper import _build_page_ranges
        page_ranges_per_pdf = {}
        narrative_role_per_pdf = {}

        for row in self._rows:
            ranges = _build_page_ranges(
                total_pages=row.total_pages,
                segment=row.get_segment(),
                page_count=row.get_page_count(),
            )
            page_ranges_per_pdf[row.pdf_path] = ranges
            role = row.get_narrative_role()
            if role:
                narrative_role_per_pdf[row.pdf_path] = role

        url, token = self.get_ocr_server()
        self._qs.setValue("ocr_server_url", url)
        self._qs.setValue("ocr_server_token", token)

        self.start_btn.setEnabled(False)
        self.status_label.setText("Запускаю OCR...")
        self.ocr_requested.emit(self._pdf_paths, page_ranges_per_pdf, narrative_role_per_pdf)


# ---------- 2. Сценарий ----------

class _SceneBlock(QWidget):
    """Один блок сцены: метка ID (нередактируемая) + поле текста + поле визуального ряда."""

    def __init__(self, scene: dict, parent=None):
        super().__init__(parent)
        self.scene_id = scene["id"]

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 10)

        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(8, 6, 8, 6)
        fl.setSpacing(4)

        # Нередактируемая метка сцены
        lbl = QLabel(f"<b>— {scene['id']} —</b>")
        lbl.setStyleSheet("color: #555; font-size: 11px;")
        fl.addWidget(lbl)

        # Текст диктора
        self.text_edit = QTextEdit()
        self.text_edit.setPlainText(scene.get("text", ""))
        self.text_edit.setMinimumHeight(80)
        self.text_edit.setMaximumHeight(180)
        fl.addWidget(self.text_edit)

        # Нередактируемая метка визуального ряда
        vis_lbl = QLabel("Визуальный ряд:")
        vis_lbl.setStyleSheet("color: #555; font-size: 11px; margin-top: 4px;")
        fl.addWidget(vis_lbl)

        # Визуальный ряд — одна строка на описание
        visuals = scene.get("visuals", [])
        self.vis_edit = QTextEdit()
        self.vis_edit.setPlainText("\n".join(visuals))
        self.vis_edit.setMinimumHeight(60)
        self.vis_edit.setMaximumHeight(120)
        fl.addWidget(self.vis_edit)

        outer.addWidget(frame)

    def get_data(self) -> dict:
        """Возвращает обновлённые данные сцены."""
        visuals = [v.strip() for v in self.vis_edit.toPlainText().splitlines() if v.strip()]
        return {
            "id": self.scene_id,
            "text": self.text_edit.toPlainText().strip(),
            "visuals": visuals,
        }


class ScriptScreen(QWidget):
    continue_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Сценарий</b> — текст озвучки и визуальные описания по сценам"))

        # Прокручиваемая область с блоками сцен
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._blocks_widget = QWidget()
        self._blocks_layout = QVBoxLayout(self._blocks_widget)
        self._blocks_layout.setAlignment(Qt.AlignTop)
        scroll.setWidget(self._blocks_widget)
        layout.addWidget(scroll, stretch=1)

        btn_row = QHBoxLayout()
        self.save_btn = QPushButton("💾  Сохранить правки")
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self._on_save)
        continue_btn = QPushButton("Дальше — озвучка")
        continue_btn.clicked.connect(self.continue_requested.emit)
        btn_row.addWidget(self.save_btn)
        btn_row.addWidget(continue_btn)
        layout.addLayout(btn_row)

        self._script_path = None
        self._blocks: list[_SceneBlock] = []

    def load_script(self, script_path: str):
        self._script_path = script_path
        with open(script_path, "r", encoding="utf-8") as f:
            scenes = json.load(f)

        # Очищаем старые блоки
        for b in self._blocks:
            b.deleteLater()
        self._blocks = []

        for scene in scenes:
            block = _SceneBlock(scene)
            # Любое изменение в блоке активирует кнопку сохранения
            block.text_edit.textChanged.connect(lambda: self.save_btn.setEnabled(True))
            block.vis_edit.textChanged.connect(lambda: self.save_btn.setEnabled(True))
            self._blocks_layout.addWidget(block)
            self._blocks.append(block)

        self.save_btn.setEnabled(False)

    def _on_save(self):
        if not self._script_path or not self._blocks:
            return
        updated = [b.get_data() for b in self._blocks]
        with open(self._script_path, "w", encoding="utf-8") as f:
            json.dump(updated, f, ensure_ascii=False, indent=2)
        # Перегенерируем narration_text.txt — только текст диктора
        narration_path = Path(self._script_path).parent / "narration_text.txt"
        narration_path.write_text(
            "\n\n".join(s["text"] for s in updated if s.get("text")),
            encoding="utf-8"
        )
        self.save_btn.setEnabled(False)
        self.save_btn.setText("✓ Сохранено")
        QTimer.singleShot(2000, lambda: self.save_btn.setText("💾  Сохранить правки"))


# ---------- 3. Озвучка ----------

class NarrationScreen(QWidget):
    audio_selected = pyqtSignal(str)          # audio_path (ручной режим — файл уже готов)
    auto_narration_requested = pyqtSignal(str)  # voice_id (ElevenLabs)
    colab_tts_requested = pyqtSignal(str, str)  # server_url, token

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Озвучка</b>"))

        layout.addWidget(QLabel("Режим:"))
        self.mode_switch = QComboBox()
        self.mode_switch.addItems([
            "Вручную (скопировать текст, начитать снаружи, загрузить файл)",
            "Автоматически (ElevenLabs API)",
            "Colab TTS (VoxCPM2 / CosyVoice через туннель)",
        ])
        self.mode_switch.currentIndexChanged.connect(self._on_mode_changed)
        layout.addWidget(self.mode_switch)

        self.text_view = QTextEdit()
        self.text_view.setReadOnly(True)
        layout.addWidget(self.text_view)

        # --- ручной режим ---
        self.manual_widget = QWidget()
        manual_layout = QVBoxLayout(self.manual_widget)
        manual_layout.setContentsMargins(0, 0, 0, 0)

        copy_btn = QPushButton("Скопировать текст в буфер обмена")
        copy_btn.clicked.connect(self._copy)
        manual_layout.addWidget(copy_btn)

        row = QHBoxLayout()
        self.audio_path_edit = QLineEdit()
        self.audio_path_edit.setPlaceholderText("Путь к готовому файлу озвучки (.wav/.mp3)")
        browse_btn = QPushButton("Обзор...")
        browse_btn.clicked.connect(self._browse)
        row.addWidget(self.audio_path_edit)
        row.addWidget(browse_btn)
        manual_layout.addLayout(row)
        layout.addWidget(self.manual_widget)

        # --- автоматический режим ---
        self.auto_widget = QWidget()
        auto_layout = QVBoxLayout(self.auto_widget)
        auto_layout.setContentsMargins(0, 0, 0, 0)
        auto_layout.addWidget(QLabel("voice_id (в т.ч. вашего клонированного голоса):"))
        self.voice_id_edit = QLineEdit()
        self.voice_id_edit.setPlaceholderText("voice_id из ElevenLabs")
        auto_layout.addWidget(self.voice_id_edit)
        layout.addWidget(self.auto_widget)
        self.auto_widget.setVisible(False)

        # --- Colab TTS режим ---
        self.colab_widget = QWidget()
        colab_layout = QVBoxLayout(self.colab_widget)
        colab_layout.setContentsMargins(0, 0, 0, 0)

        self._qs_narration = QSettings("biblioteka", "video_studio")
        colab_layout.addWidget(QLabel("URL Colab TTS-сервера (cloudflare / ngrok):"))
        self.colab_url_edit = QLineEdit(
            self._qs_narration.value("colab_tts_url", "")
        )
        self.colab_url_edit.setPlaceholderText("https://xxxx.trycloudflare.com")
        colab_layout.addWidget(self.colab_url_edit)

        colab_layout.addWidget(QLabel("Токен доступа (если настроен):"))
        self.colab_token_edit = QLineEdit(
            self._qs_narration.value("colab_tts_token", "")
        )
        self.colab_token_edit.setPlaceholderText("оставьте пустым если токен не настроен")
        self.colab_token_edit.setEchoMode(QLineEdit.Password)
        colab_layout.addWidget(self.colab_token_edit)

        colab_check_btn = QPushButton("Проверить соединение")
        colab_check_btn.clicked.connect(self._on_check_colab_server)
        colab_layout.addWidget(colab_check_btn)
        self.colab_server_label = QLabel("")
        colab_layout.addWidget(self.colab_server_label)

        layout.addWidget(self.colab_widget)
        self.colab_widget.setVisible(False)

        continue_btn = QPushButton("Дальше — субтитры")
        continue_btn.clicked.connect(self._on_continue)
        layout.addWidget(continue_btn)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)

    def _on_mode_changed(self, index):
        self.manual_widget.setVisible(index == 0)
        self.auto_widget.setVisible(index == 1)
        self.colab_widget.setVisible(index == 2)

    def load_narration_text(self, path: str):
        with open(path, "r", encoding="utf-8") as f:
            self.text_view.setPlainText(f.read())

    def _copy(self):
        QApplication.clipboard().setText(self.text_view.toPlainText())

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Выберите файл озвучки", "", "Аудио (*.wav *.mp3)")
        if path:
            self.audio_path_edit.setText(path)

    def _on_check_colab_server(self):
        url = self.colab_url_edit.text().strip()
        token = self.colab_token_edit.text().strip()
        if not url:
            self.colab_server_label.setText("URL не задан.")
            return
        self.colab_server_label.setText("Проверяю…")
        QApplication.processEvents()
        try:
            import urllib.request
            req = urllib.request.Request(
                url.rstrip("/") + "/",
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                info = resp.read().decode()
            self.colab_server_label.setText(f"✓ Сервер доступен: {info[:80]}")
        except Exception as e:
            self.colab_server_label.setText(f"✗ {e}")

    def _on_continue(self):
        if self.mode_switch.currentIndex() == 1:
            voice_id = self.voice_id_edit.text().strip()
            if not voice_id:
                QMessageBox.warning(self, "Укажите voice_id", "Без voice_id автоматическая озвучка невозможна.")
                return
            self.status_label.setText("Запускаю озвучку через ElevenLabs API...")
            self.auto_narration_requested.emit(voice_id)
            return

        if self.mode_switch.currentIndex() == 2:
            url = self.colab_url_edit.text().strip()
            token = self.colab_token_edit.text().strip()
            if not url:
                QMessageBox.warning(self, "Укажите URL", "Введите адрес Colab TTS-сервера.")
                return
            self._qs_narration.setValue("colab_tts_url", url)
            self._qs_narration.setValue("colab_tts_token", token)
            self.status_label.setText("Отправляю текст на Colab TTS...")
            self.colab_tts_requested.emit(url, token)
            return

        path = self.audio_path_edit.text().strip()
        if not path or not os.path.exists(path):
            QMessageBox.warning(self, "Проверьте путь", "Файл озвучки не найден.")
            return
        self.audio_selected.emit(path)


# ---------- 4. Субтитры ----------

class SubtitlesScreen(QWidget):
    start_requested = pyqtSignal()
    continue_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Субтитры</b> — распознавание речи + вычитка по эталонному тексту"))

        self.status_label = QLabel("Не запущено")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        layout.addWidget(self.progress_bar)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view)

        start_btn = QPushButton("Распознать и вычитать")
        start_btn.clicked.connect(self._on_start_clicked)
        self._start_btn = start_btn
        layout.addWidget(start_btn)

        self.continue_btn = QPushButton("Дальше — подбор видео")
        self.continue_btn.setEnabled(False)
        self.continue_btn.clicked.connect(self.continue_requested.emit)
        layout.addWidget(self.continue_btn)

    def _on_start_clicked(self):
        self.progress_bar.setValue(0)
        self.start_requested.emit()

    def append_log(self, line: str):
        self.log_view.append(line)

    def set_progress(self, percent: int, message: str):
        self.progress_bar.setValue(max(0, min(100, percent)))
        if message:
            self.status_label.setText(message)

    def set_done(self, srt_path: str):
        self.progress_bar.setValue(100)
        self.status_label.setText(f"Готово: {srt_path}")
        self.continue_btn.setEnabled(True)

    def set_error(self, message: str):
        self.log_view.append(message)
        first_line = message.split("\n", 1)[0]
        short = first_line if len(first_line) <= 120 else first_line[:120] + "…"
        self.status_label.setText(f"Ошибка: {short} (полный текст — в логе выше)")


# ---------- 5. Подбор видео ----------

class MatchingScreen(QWidget):
    start_requested = pyqtSignal()
    continue_requested = pyqtSignal()
    regenerate_requested = pyqtSignal(str)  # shot_id выбранной строки
    flow_requested = pyqtSignal()           # открыть Flow/Veo (перенесён из NewProjectScreen)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Подбор видео</b> — Pexels/Pixabay + CLIP, самый долгий этап"))

        self.stale_banner = QLabel("")
        self.stale_banner.setWordWrap(True)
        self.stale_banner.setStyleSheet(
            "background-color: #fff3cd; color: #856404; padding: 8px; border-radius: 4px;"
        )
        self.stale_banner.hide()
        layout.addWidget(self.stale_banner)

        # ── CLIP сервер (опционально) ──────────────────────────────
        from PyQt5.QtWidgets import QGroupBox, QFormLayout
        clip_group = QGroupBox("CLIP сервер (Colab / удалённый)")
        clip_form = QFormLayout(clip_group)
        self._qs_clip = QSettings("biblioteka", "video_studio")
        self.clip_url_edit = QLineEdit(self._qs_clip.value("clip_server_url", ""))
        self.clip_url_edit.setPlaceholderText("https://xxxx.ngrok-free.app")
        self.clip_url_edit.textChanged.connect(
            lambda v: self._qs_clip.setValue("clip_server_url", v))
        self.clip_token_edit = QLineEdit(self._qs_clip.value("clip_server_token", ""))
        self.clip_token_edit.setPlaceholderText("токен доступа")
        self.clip_token_edit.setEchoMode(QLineEdit.Password)
        self.clip_token_edit.textChanged.connect(
            lambda v: self._qs_clip.setValue("clip_server_token", v))
        clip_check_btn = QPushButton("Проверить")
        self.clip_server_label = QLabel("")
        clip_check_btn.clicked.connect(self._on_check_clip_server)
        clip_form.addRow("URL:", self.clip_url_edit)
        clip_form.addRow("Токен:", self.clip_token_edit)
        clip_form.addRow("", clip_check_btn)
        clip_form.addRow("", self.clip_server_label)
        layout.addWidget(clip_group)
        # ──────────────────────────────────────────────────────────

        # ── SD Automatic1111 сервер (опционально) ─────────────────
        sd_group = QGroupBox("SD Automatic1111 (Colab / удалённый)")
        sd_form = QFormLayout(sd_group)
        self._qs_sd = QSettings("biblioteka", "video_studio")
        self.sd_url_edit = QLineEdit(self._qs_sd.value("sd_server_url", ""))
        self.sd_url_edit.setPlaceholderText("https://xxxx.ngrok-free.app")
        self.sd_url_edit.textChanged.connect(
            lambda v: self._qs_sd.setValue("sd_server_url", v))
        self.sd_token_edit = QLineEdit(self._qs_sd.value("sd_server_token", ""))
        self.sd_token_edit.setPlaceholderText("токен доступа")
        self.sd_token_edit.setEchoMode(QLineEdit.Password)
        self.sd_token_edit.textChanged.connect(
            lambda v: self._qs_sd.setValue("sd_server_token", v))
        sd_check_btn = QPushButton("Проверить")
        self.sd_server_label = QLabel("")
        sd_check_btn.clicked.connect(self._on_check_sd_server)
        sd_form.addRow("URL:", self.sd_url_edit)
        sd_form.addRow("Токен:", self.sd_token_edit)
        sd_form.addRow("", sd_check_btn)
        sd_form.addRow("", self.sd_server_label)
        layout.addWidget(sd_group)
        # ──────────────────────────────────────────────────────────

        # Переключатели источников
        from PyQt5.QtWidgets import QGroupBox, QHBoxLayout
        sources_group = QGroupBox("Источники")
        sources_layout = QHBoxLayout(sources_group)
        self.src_pexels_cb = QCheckBox("Pexels")
        self.src_pixabay_cb = QCheckBox("Pixabay")
        self.src_archive_cb = QCheckBox("Archive.org")
        self.src_pexels_cb.setChecked(True)
        self.src_pixabay_cb.setChecked(True)
        self.src_archive_cb.setChecked(True)
        sources_layout.addWidget(self.src_pexels_cb)
        sources_layout.addWidget(self.src_pixabay_cb)
        sources_layout.addWidget(self.src_archive_cb)
        layout.addWidget(sources_group)

        self.progress_bar = QProgressBar()
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("Не запущено")
        layout.addWidget(self.status_label)

        self.results_list = QListWidget()
        self.results_list.setIconSize(QSize(96, 54))  # 16:9 миниатюра, читаемо, не раздувает список
        layout.addWidget(self.results_list)

        self.start_btn = QPushButton("Начать подбор")
        self.start_btn.clicked.connect(self._on_start_clicked)
        layout.addWidget(self.start_btn)

        self.flow_btn = QPushButton("🎬  Flow / Veo 3.1 — генерация видео")
        self.flow_btn.setToolTip("Для шотов, не найденных в стоке или архиве")
        self.flow_btn.clicked.connect(self.flow_requested.emit)
        layout.addWidget(self.flow_btn)

        regen_btn = QPushButton("Перегенерировать выбранный шот")
        regen_btn.clicked.connect(self._on_regenerate_clicked)
        layout.addWidget(regen_btn)

        self.continue_btn = QPushButton("Дальше — сборка")
        self.continue_btn.setEnabled(False)
        self.continue_btn.clicked.connect(self.continue_requested.emit)
        layout.addWidget(self.continue_btn)

        self._shot_ids = []  # индекс строки списка -> id шота, для точечной перегенерации

    def set_progress(self, current: int, total: int, shot_id: str):
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(current)
        self.status_label.setText(f"[{current}/{total}] {shot_id}")

    def set_done(self, footage_path: str, stale: bool = False):
        """stale=True — эти результаты НЕ из только что завершённого в этой
        сессии подбора, а подхвачены с диска при открытии/резюмировании
        проекта (могли быть посчитаны хоть месяц назад, другими промптами,
        без превью-кадров и т.д.). Явно предупреждаем, а не молча
        подсовываем как свежие — раньше это и увело в сборку по старому
        видеоряду без единого сигнала, что данные не пересчитаны."""
        self.status_label.setText(f"Готово: {footage_path}")
        self._shot_ids = []

        if stale:
            mtime_str = ""
            try:
                mtime = os.path.getmtime(footage_path)
                import datetime
                mtime_str = f" (файл от {datetime.datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M')})"
            except OSError:
                pass
            self.stale_banner.setText(
                f"⚠ Показаны результаты ПРЕДЫДУЩЕГО прогона{mtime_str} — не пересчитаны в этой сессии. "
                f"Если менялись промпты/пороги/эпоха проекта — нажмите «Начать подбор» ниже, чтобы "
                f"пересобрать заново. Если результат устраивает как есть — можно сразу «Дальше — сборка»."
            )
            self.stale_banner.show()
        else:
            self.stale_banner.hide()

        try:
            with open(footage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.results_list.clear()
            for scene in data["scenes"]:
                footage = scene.get("footage")
                score = footage["score"] if footage else "—"
                item = QListWidgetItem(f"{scene['id']}  [{scene['status']}]  score={score}")
                thumb_path = footage.get("thumbnail_path") if footage else None
                if thumb_path and os.path.exists(thumb_path):
                    pixmap = QPixmap(thumb_path)
                    if not pixmap.isNull():
                        item.setIcon(QIcon(pixmap))
                self.results_list.addItem(item)
                self._shot_ids.append(scene["id"])
        except Exception:
            pass
        self.continue_btn.setEnabled(True)

    def set_error(self, message: str):
        """AttributeError при ошибке подбора — баг 0.5. Теперь исправлен."""
        first = message.split("\n", 1)[0]
        short = first if len(first) <= 120 else first[:120] + "…"
        self.status_label.setText(f"Ошибка: {short}")
        self.continue_btn.setEnabled(False)

    def _on_start_clicked(self):
        import os, json
        footage_path = None
        parent = self.parent()
        while parent and not hasattr(parent, "manifest"):
            parent = parent.parent()
        if parent and hasattr(parent, "manifest"):
            footage_path = parent.manifest.path_for("shots_footage.json")
        if footage_path and os.path.exists(footage_path):
            try:
                with open(footage_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                n = len(data.get("scenes", []))
            except Exception:
                n = 0
            if n > 0:
                from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLabel, QHBoxLayout
                dlg = QDialog(self)
                dlg.setWindowTitle("Подбор уже запущен")
                vbox = QVBoxLayout(dlg)
                vbox.addWidget(QLabel(f"Уже подобрано {n} шотов.\n\nЧто делаем?"))
                hbox = QHBoxLayout()
                btn_resume = QPushButton("▶  Продолжить с места")
                btn_restart = QPushButton("🗑  Начать заново")
                btn_cancel = QPushButton("Отмена")
                hbox.addWidget(btn_resume)
                hbox.addWidget(btn_restart)
                hbox.addWidget(btn_cancel)
                vbox.addLayout(hbox)
                choice = ["cancel"]
                btn_resume.clicked.connect(lambda: [choice.__setitem__(0, "resume"), dlg.accept()])
                btn_restart.clicked.connect(lambda: [choice.__setitem__(0, "restart"), dlg.accept()])
                btn_cancel.clicked.connect(dlg.reject)
                dlg.exec_()
                if choice[0] == "cancel":
                    return
                if choice[0] == "restart":
                    try:
                        import os as _os
                        _os.remove(footage_path)
                    except Exception:
                        pass
        self.start_requested.emit()

    def set_matching_running(self, running: bool):
        self.start_btn.setEnabled(not running)
        self.start_btn.setText("Подбор идёт…" if running else "Начать подбор")

    def _on_check_clip_server(self):
        url = self.clip_url_edit.text().strip()
        token = self.clip_token_edit.text().strip()
        if not url:
            self.clip_server_label.setText("URL не задан.")
            return
        self.clip_server_label.setText("Проверяю…")
        QApplication.processEvents()
        try:
            import urllib.request
            req = urllib.request.Request(
                url.rstrip("/") + "/",
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                info = resp.read().decode()
            self.clip_server_label.setText(f"✓ Сервер доступен: {info[:80]}")
        except Exception as e:
            self.clip_server_label.setText(f"✗ {e}")

    def get_clip_server_url(self) -> str:
        return self.clip_url_edit.text().strip()

    def get_clip_server_token(self) -> str:
        return self.clip_token_edit.text().strip()

    def _on_check_sd_server(self):
        url = self.sd_url_edit.text().strip()
        token = self.sd_token_edit.text().strip()
        if not url:
            self.sd_server_label.setText("URL не задан.")
            return
        self.sd_server_label.setText("Проверяю…")
        QApplication.processEvents()
        try:
            import urllib.request
            req = urllib.request.Request(
                url.rstrip("/") + "/",
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                info = resp.read().decode()
            self.sd_server_label.setText(f"✓ Сервер доступен: {info[:80]}")
        except Exception as e:
            self.sd_server_label.setText(f"✗ {e}")

    def get_sd_server_url(self) -> str:
        return self.sd_url_edit.text().strip()

    def get_sd_server_token(self) -> str:
        return self.sd_token_edit.text().strip()

    def get_sd_aspect(self) -> tuple:
        """Возвращает (width, height) под текущий aspect_ratio проекта."""
        # Берём из manifest через parent chain — так же как делают другие методы
        parent = self.parent()
        while parent and not hasattr(parent, "manifest"):
            parent = parent.parent()
        if parent and hasattr(parent, "manifest"):
            ar = parent.manifest.data.get("config", {}).get("aspect_ratio", "16:9")
        else:
            ar = "16:9"
        return (448, 768) if ar == "9:16" else (768, 448)

    def get_sources_enabled(self) -> dict:
        return {
            "pexels": self.src_pexels_cb.isChecked(),
            "pixabay": self.src_pixabay_cb.isChecked(),
            "archive": self.src_archive_cb.isChecked(),
        }

    def _on_regenerate_clicked(self):
        row = self.results_list.currentRow()
        if row < 0 or row >= len(self._shot_ids):
            QMessageBox.warning(self, "Выберите шот", "Сначала выберите строку из списка.")
            return
        self.regenerate_requested.emit(self._shot_ids[row])


# ---------- 6. Сборка ----------

class AssemblyScreen(QWidget):
    start_requested = pyqtSignal(str, bool, str, str)  # aspect_ratio, burn_subtitles, style_slug, subtitles_path
    back_to_matching_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        back_btn = QPushButton("← Назад к подбору видео (проверить/пересобрать видеоряд)")
        back_btn.clicked.connect(self.back_to_matching_requested.emit)
        layout.addWidget(back_btn)
        layout.addWidget(QLabel("<b>Сборка</b> — скачивание клипов, кроссфейд, наложение озвучки"))

        params_label = QLabel(
            "<b>Фиксированные параметры монтажа</b><br>"
            "FPS: 25 &nbsp;·&nbsp; Переход: fade 0.5с &nbsp;·&nbsp; Кодек: H.264 + AAC"
        )
        params_label.setStyleSheet("background-color: #f2f2f2; padding: 8px; border-radius: 4px;")
        layout.addWidget(params_label)

        row = QHBoxLayout()
        row.addWidget(QLabel("Соотношение сторон:"))
        self.aspect_ratio = QComboBox()
        self.aspect_ratio.addItems(["16:9", "9:16"])
        self.aspect_ratio.currentTextChanged.connect(self._on_aspect_ratio_changed)
        row.addWidget(self.aspect_ratio)
        row_widget = QWidget()
        row_widget.setLayout(row)
        layout.addWidget(row_widget)

        self.burn_subtitles_checkbox = QCheckBox("Прожечь субтитры в видео")
        self.burn_subtitles_checkbox.setChecked(True)
        layout.addWidget(self.burn_subtitles_checkbox)

        subs_path_row = QHBoxLayout()
        subs_path_row.addWidget(QLabel("Файл субтитров (.srt):"))
        self.subtitles_path_edit = QLineEdit()
        self.subtitles_path_edit.setPlaceholderText("не задан")
        self.subtitles_path_edit.textChanged.connect(self._on_subtitles_path_changed)
        subs_path_row.addWidget(self.subtitles_path_edit)
        browse_subs_btn = QPushButton("Обзор…")
        browse_subs_btn.clicked.connect(self._on_browse_subtitles)
        subs_path_row.addWidget(browse_subs_btn)
        subs_path_row_widget = QWidget()
        subs_path_row_widget.setLayout(subs_path_row)
        layout.addWidget(subs_path_row_widget)

        self.subtitles_status_label = QLabel("")
        self.subtitles_status_label.setStyleSheet("color: #856404;")
        layout.addWidget(self.subtitles_status_label)

        style_row = QHBoxLayout()
        style_row.addWidget(QLabel("Стиль субтитров:"))
        self.style_combo = QComboBox()
        self.style_combo.addItem("Авто (без пресета)", "")
        style_row.addWidget(self.style_combo)
        style_row_widget = QWidget()
        style_row_widget.setLayout(style_row)
        layout.addWidget(style_row_widget)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view)

        self.status_label = QLabel("Не запущено")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.stats_label = QLabel("")
        layout.addWidget(self.stats_label)

        start_btn = QPushButton("Собрать видео")
        start_btn.clicked.connect(
            lambda: self.start_requested.emit(
                self.aspect_ratio.currentText(),
                self.burn_subtitles_checkbox.isChecked(),
                self.style_combo.currentData() or "",
                self.subtitles_path_edit.text().strip(),
            )
        )
        layout.addWidget(start_btn)

        self.open_btn = QPushButton("Открыть видео")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_video)
        layout.addWidget(self.open_btn)

        self._output_path = None

    def set_aspect_ratio(self, aspect_ratio: str):
        """Подставляет соотношение сторон из manifest.json проекта (например
        при резюмировании) — не заставляем выбирать заново то, что уже
        выбрали при создании проекта."""
        idx = self.aspect_ratio.findText(aspect_ratio)
        if idx >= 0:
            self.aspect_ratio.setCurrentIndex(idx)

    def set_style_options(self, presets):
        """presets — [(slug, display_name), ...] из
        oasis_studio_bridge.list_style_presets(), вызывается снаружи
        (main_window), сам экран в style_manager не лезет. Пустой список —
        не ошибка, просто остаётся только пункт «Авто»."""
        self._presets = list(presets)
        current = self.style_combo.currentData()
        self.style_combo.clear()
        self.style_combo.addItem("Авто (без пресета)", "")
        for slug, name in self._presets:
            self.style_combo.addItem(name, slug)
        if current:
            idx = self.style_combo.findData(current)
            if idx >= 0:
                self.style_combo.setCurrentIndex(idx)
        else:
            self._suggest_style_for_aspect_ratio(self.aspect_ratio.currentText())

    def _suggest_style_for_aspect_ratio(self, aspect_ratio: str):
        """Пресеты называются по ориентации (default_horizontal/vertical/
        square и их вариации) — при выборе 9:16 логично сразу подставить
        default_vertical, а не молча оставить «Авто» и рисковать прожечь
        вертикальное видео горизонтальной плашкой/отступами. Ищем ЛУЧШЕЕ
        совпадение по подстроке в slug — не только "default_*", чтобы не
        сломаться на пользовательских пресетах с похожим именем."""
        if not getattr(self, "_presets", None):
            return
        marker = {"16:9": "horizontal", "9:16": "vertical"}.get(aspect_ratio)
        if not marker:
            return
        for slug, _name in self._presets:
            if slug == f"default_{marker}":
                idx = self.style_combo.findData(slug)
                if idx >= 0:
                    self.style_combo.setCurrentIndex(idx)
                return
        for slug, _name in self._presets:
            if marker in slug.lower():
                idx = self.style_combo.findData(slug)
                if idx >= 0:
                    self.style_combo.setCurrentIndex(idx)
                return

    def _on_aspect_ratio_changed(self, aspect_ratio: str):
        self._suggest_style_for_aspect_ratio(aspect_ratio)

    def set_subtitles_path(self, path: str):
        """Подставляет путь к .srt из manifest.json — но НЕ как непроверяемую
        истину: путь остаётся видимым и редактируемым полем, потому что этот
        путь в манифесте реально расходился с фактическим расположением файла
        (файлы переносили вручную, манифест не обновлялся) — молчаливое
        отключение чекбокса без объяснения увело в тупик."""
        self.subtitles_path_edit.blockSignals(True)
        self.subtitles_path_edit.setText(path or "")
        self.subtitles_path_edit.blockSignals(False)
        self._validate_subtitles_path()

    def _validate_subtitles_path(self):
        path = self.subtitles_path_edit.text().strip()
        exists = bool(path) and os.path.exists(path)
        self.burn_subtitles_checkbox.setEnabled(exists)
        if not exists:
            self.burn_subtitles_checkbox.setChecked(False)
            if path:
                self.subtitles_status_label.setText(f"⚠ Файл не найден по этому пути: {path}")
            else:
                self.subtitles_status_label.setText("⚠ Путь к субтитрам не задан — прожиг недоступен")
        else:
            self.burn_subtitles_checkbox.setChecked(True)
            self.subtitles_status_label.setText("")

    def _on_subtitles_path_changed(self, _text: str):
        self._validate_subtitles_path()

    def _on_browse_subtitles(self):
        path, _ = QFileDialog.getOpenFileName(self, "Выберите файл субтитров", "", "Субтитры (*.srt)")
        if path:
            self.subtitles_path_edit.setText(path)  # textChanged сам вызовет валидацию

    def append_log(self, line: str):
        self.log_view.append(line)

    def set_done(self, output_path: str):
        self.status_label.setText(f"Готово: {output_path}")
        self._output_path = output_path
        self.open_btn.setEnabled(True)

        try:
            import subprocess
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", output_path],
                capture_output=True, text=True,
            )
            duration = float(result.stdout.strip())
            minutes, seconds = divmod(int(duration), 60)
            self.stats_label.setText(f"Длительность: {minutes}:{seconds:02d}")
        except Exception:
            pass

    def _open_video(self):
        if not self._output_path:
            return
        import subprocess
        try:
            subprocess.Popen(["xdg-open", self._output_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            QMessageBox.warning(self, "Не удалось открыть", str(e))

    def set_error(self, message: str):
        # Полная ошибка (может быть длинной ffmpeg-командой без пробельных
        # точек разрыва — QLabel без переноса на такой строке растягивал
        # окно на всю ширину нескольких мониторов) идёт в log_view, который
        # переносит строки штатно. В status_label — только короткая сводка.
        self.log_view.append(message)
        first_line = message.split("\n", 1)[0]
        short = first_line if len(first_line) <= 120 else first_line[:120] + "…"
        self.status_label.setText(f"Ошибка: {short} (полный текст — в логе выше)")
