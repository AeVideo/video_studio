"""
source_loader.py

Умная загрузка источника для ScriptWorker.
Поддерживает: .txt, .fb2
Стратегии сэмплирования:
  - full       — весь текст (только для коротких файлов < MAX_FULL_CHARS)
  - sample     — начало + середина + конец (для сторителлинга/обзора целой книги)
  - beginning  — только начало (первая серия / book_intro)
  - middle     — середина
  - ending     — конец (финальная серия / book_finale)
  - chapters   — по главам: отдаёт список глав, вызывающий выбирает нужную

Логика выбора стратегии по умолчанию (content_mode → strategy):
  series_intro / book_intro / trailer → beginning
  series_finale / series_finale_open / book_finale → ending
  series_part / book_part → middle
  storytelling / documentary / historical → sample
"""

import re
import os
from typing import List, Tuple, Optional

# Максимум символов для одного запроса к DeepSeek (~80k tokens безопасный лимит)
MAX_CHARS_PER_REQUEST = 60_000
# Если файл меньше этого — грузим целиком без сэмплирования
MAX_FULL_CHARS = 40_000

# Сколько символов брать из каждой части при sample-стратегии
SAMPLE_PART_CHARS = 18_000  # начало + середина + конец = ~54k итого

CONTENT_MODE_TO_STRATEGY = {
    "trailer":             "beginning",
    "series_intro":        "beginning",
    "book_intro":          "beginning",
    "series_part":         "middle",
    "book_part":           "middle",
    "series_finale":       "ending",
    "series_finale_open":  "ending",
    "book_finale":         "ending",
    "documentary":         "sample",
    "historical":          "sample",
    "storytelling":        "sample",
}


# ── FB2 парсинг ───────────────────────────────────────────────────────────────

def _parse_fb2(path: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Читает FB2, возвращает (full_text, chapters).
    chapters — список (title, text) по секциям <section>.
    """
    try:
        import xml.etree.ElementTree as ET
        tree = ET.parse(path)
        root = tree.getroot()

        # FB2 использует namespace
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"

        def get_text(elem) -> str:
            """Рекурсивно собирает текст из элемента."""
            parts = []
            if elem.text:
                parts.append(elem.text.strip())
            for child in elem:
                tag = child.tag.replace(ns, "")
                if tag in ("binary", "coverpage", "image"):
                    continue
                parts.append(get_text(child))
                if child.tail:
                    parts.append(child.tail.strip())
            return " ".join(p for p in parts if p)

        def get_title(section) -> str:
            title_elem = section.find(f"{ns}title")
            if title_elem is not None:
                return get_text(title_elem).strip()[:100]
            return ""

        # Ищем body → sections
        chapters = []
        body = root.find(f".//{ns}body")
        if body is not None:
            for section in body.findall(f"{ns}section"):
                title = get_title(section)
                text = get_text(section)
                if len(text.strip()) > 100:  # пропускаем пустые секции
                    chapters.append((title or f"Глава {len(chapters)+1}", text))

        full_text = "\n\n".join(text for _, text in chapters) if chapters else get_text(body or root)
        return full_text, chapters

    except Exception as e:
        # Fallback: читаем как текст, убираем XML теги
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        clean = re.sub(r"<[^>]+>", " ", raw)
        clean = re.sub(r"\s+", " ", clean).strip()
        return clean, []


def _parse_txt(path: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Читает TXT, пытается разбить на главы по типичным маркерам."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        full_text = f.read()

    # Пробуем найти главы: "Глава 1", "Chapter 1", "ГЛАВА", "--- часть ---"
    chapter_re = re.compile(
        r"(?m)^(?:Глава|ГЛАВА|Chapter|CHAPTER|Часть|ЧАСТЬ|Part|PART)"
        r"[\s\.\-—]*\d+[^\n]*$"
    )
    splits = list(chapter_re.finditer(full_text))

    if len(splits) >= 2:
        chapters = []
        for i, match in enumerate(splits):
            title = match.group(0).strip()
            start = match.end()
            end = splits[i + 1].start() if i + 1 < len(splits) else len(full_text)
            text = full_text[start:end].strip()
            if len(text) > 100:
                chapters.append((title, text))
        return full_text, chapters

    return full_text, []


# ── Стратегии сэмплирования ───────────────────────────────────────────────────

def _sample_text(full_text: str, part_chars: int = SAMPLE_PART_CHARS) -> str:
    """Начало + середина + конец с метками."""
    total = len(full_text)
    if total <= part_chars * 3:
        return full_text

    beginning = full_text[:part_chars]
    mid_start = total // 2 - part_chars // 2
    middle = full_text[mid_start: mid_start + part_chars]
    ending = full_text[-part_chars:]

    return (
        f"[=== НАЧАЛО КНИГИ ===]\n{beginning}\n\n"
        f"[=== СЕРЕДИНА КНИГИ (пропущено ~{(mid_start - part_chars)//1000}k символов) ===]\n"
        f"{middle}\n\n"
        f"[=== ФИНАЛ КНИГИ (пропущено ~{(total - mid_start - part_chars*2)//1000}k символов) ===]\n"
        f"{ending}"
    )


def _beginning(full_text: str, max_chars: int = MAX_CHARS_PER_REQUEST) -> str:
    text = full_text[:max_chars]
    if len(full_text) > max_chars:
        text += f"\n\n[=== ТЕКСТ ОБРЕЗАН: показаны первые {max_chars//1000}k из {len(full_text)//1000}k символов ===]"
    return text


def _middle(full_text: str, max_chars: int = MAX_CHARS_PER_REQUEST) -> str:
    total = len(full_text)
    start = max(0, total // 2 - max_chars // 2)
    text = full_text[start: start + max_chars]
    return (
        f"[=== СЕРЕДИНА КНИГИ (пропущено ~{start//1000}k символов от начала) ===]\n"
        + text
    )


def _ending(full_text: str, max_chars: int = MAX_CHARS_PER_REQUEST) -> str:
    text = full_text[-max_chars:]
    skipped = max(0, len(full_text) - max_chars)
    if skipped > 0:
        text = f"[=== ФИНАЛ КНИГИ (пропущено ~{skipped//1000}k символов от начала) ===]\n" + text
    return text


# ── Публичный API ─────────────────────────────────────────────────────────────

def load_source(
    path: str,
    content_mode: str = "documentary",
    strategy: Optional[str] = None,
    chapter_index: Optional[int] = None,
) -> Tuple[str, dict]:
    """Загружает и сэмплирует источник.

    Параметры:
        path          — путь к .txt или .fb2
        content_mode  — режим контента (определяет стратегию по умолчанию)
        strategy      — явная стратегия: full/sample/beginning/middle/ending/chapters
                        если None — выбирается по content_mode
        chapter_index — для strategy='chapters': индекс главы (0-based)
                        если None — возвращает первую главу

    Возвращает:
        (text, info) где info = {
            'total_chars': int,       — размер полного текста
            'returned_chars': int,    — размер возвращённого текста
            'strategy': str,          — применённая стратегия
            'chapters_count': int,    — найдено глав (0 если не разбилось)
            'chapter_index': int|None — индекс возвращённой главы
            'file_type': str,         — 'fb2' или 'txt'
        }
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".fb2":
        full_text, chapters = _parse_fb2(path)
        file_type = "fb2"
    else:
        full_text, chapters = _parse_txt(path)
        file_type = "txt"

    total_chars = len(full_text)

    # Определяем стратегию
    if strategy is None:
        strategy = CONTENT_MODE_TO_STRATEGY.get(content_mode, "sample")

    # Если файл короткий — всегда full
    if total_chars <= MAX_FULL_CHARS:
        strategy = "full"

    # Применяем стратегию
    if strategy == "full":
        result_text = full_text

    elif strategy == "chapters":
        if chapters:
            idx = chapter_index if chapter_index is not None else 0
            idx = max(0, min(idx, len(chapters) - 1))
            ch_title, ch_text = chapters[idx]
            result_text = f"[Глава: {ch_title}]\n\n{ch_text}"
            chapter_index = idx
        else:
            # Глав не найдено — fallback на sample
            strategy = "sample"
            result_text = _sample_text(full_text)
            chapter_index = None

    elif strategy == "beginning":
        result_text = _beginning(full_text)

    elif strategy == "middle":
        result_text = _middle(full_text)

    elif strategy == "ending":
        result_text = _ending(full_text)

    else:  # sample — по умолчанию
        result_text = _sample_text(full_text)

    info = {
        "total_chars": total_chars,
        "returned_chars": len(result_text),
        "strategy": strategy,
        "chapters_count": len(chapters),
        "chapter_index": chapter_index,
        "file_type": file_type,
        "chapters": [(t, len(text)) for t, text in chapters],  # заголовки + размеры глав
    }
    return result_text, info


def describe_source(path: str) -> dict:
    """Быстрый анализ файла без сэмплирования — для отображения в GUI.
    Возвращает: total_chars, chapters_count, file_type, chapter_titles.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".fb2":
        full_text, chapters = _parse_fb2(path)
        file_type = "fb2"
    else:
        full_text, chapters = _parse_txt(path)
        file_type = "txt"

    return {
        "total_chars": len(full_text),
        "total_kb": len(full_text) // 1024,
        "file_type": file_type,
        "chapters_count": len(chapters),
        "chapter_titles": [t for t, _ in chapters[:50]],  # первые 50 заголовков
        "needs_sampling": len(full_text) > MAX_FULL_CHARS,
        "recommended_strategy": (
            "full" if len(full_text) <= MAX_FULL_CHARS else "sample"
        ),
    }
