"""
fbi_vault_scraper.py

Скачивает материалы конкретного дела из FBI Vault (vault.fbi.gov) и
склеивает их в один .txt, готовый к скармливанию в book_to_script.py.

Vault защищён Cloudflare Managed Challenge — обычный requests/curl не
проходит его без исполнения JS. Все запросы (HTML и PDF) идут через
одну постоянную сессию Camoufox (см. cloudflare_session.py), а не через
requests напрямую.

Часть документов — сканы бумажных архивов без текстового слоя в PDF,
для них автоматически включается OCR (pytesseract). Качество OCR на
старых сканах с редакциями (чёрными плашками цензуры) может быть не
идеальным — это нормально, book_to_script.py умеет работать с не вполне
чистым исходным текстом.

Установка:
    pip install beautifulsoup4 pdfplumber pdf2image pytesseract
    pip install "camoufox[geoip]"
    python3 -m camoufox fetch
    # + системно: poppler-utils, tesseract-ocr и зависимости Camoufox
    sudo apt install poppler-utils tesseract-ocr

Использование:
    python fbi_vault_scraper.py \
        --case-url "https://vault.fbi.gov/D-B-Cooper%20" \
        --out-dir ./sources/db_cooper \
        --max-parts 3
"""

import argparse
import os
import re
import time
from typing import List, Dict, Optional, Callable, Tuple

from bs4 import BeautifulSoup
from scraping.cloudflare_session import CamoufoxSession


# ---------- 1. Список частей дела ----------

def list_case_parts(case_url: str, cf: CamoufoxSession, max_pages: int = 20) -> List[Dict]:
    """Собирает все ссылки на страницы частей дела (.../view), включая пагинацию."""
    parts = []
    seen_urls = set()
    base_prefix = case_url.split("?")[0].rstrip("/")
    next_url = case_url

    pages_visited = 0
    while next_url and pages_visited < max_pages:
        pages_visited += 1
        html = cf.get_html(next_url, wait_seconds=5.0)
        soup = BeautifulSoup(html, "html.parser")

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith(base_prefix) and href.rstrip("/").endswith("/view"):
                if href not in seen_urls:
                    seen_urls.add(href)
                    parts.append({"title": a.get_text(strip=True), "url": href})

        next_link = soup.find("a", string=lambda s: s and "Next" in s)
        candidate_next = next_link["href"] if next_link and next_link.get("href") else None
        next_url = candidate_next if candidate_next and candidate_next not in (next_url,) else None

    return parts


# ---------- 2. Скачивание PDF ----------

PDF_LINK_SELECTOR = "a[href$='/at_download/file']"


def is_valid_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


def fetch_part_pdf(part_view_url: str, dest_path: str, cf: CamoufoxSession,
                    max_attempts: int = 3) -> bool:
    """Открывает страницу части дела и кликает по реальной ссылке на PDF (а не
    качает URL отдельным HTTP-клиентом) — так запрос неотличим от настоящего
    пользователя и не заворачивается Cloudflare на страницу challenge'а.
    После скачивания проверяет magic-байты: если вместо PDF пришла HTML-
    заглушка ('Just a moment...'), считает попытку неудачной и повторяет."""
    for attempt in range(1, max_attempts + 1):
        try:
            cf.get_html(part_view_url, wait_seconds=4.0)
            data = cf.download_via_click(PDF_LINK_SELECTOR)
        except Exception as e:
            print(f"    Попытка {attempt}/{max_attempts}: ошибка скачивания — {e}")
            time.sleep(3 * attempt)
            continue

        if is_valid_pdf(data):
            with open(dest_path, "wb") as f:
                f.write(data)
            return True

        print(f"    Попытка {attempt}/{max_attempts}: получен не-PDF ответ "
              f"({len(data)} байт) — похоже на Cloudflare-заглушку, повторяю")
        time.sleep(3 * attempt)

    return False


# ---------- 3. Подсчёт страниц PDF (быстро, без рендеринга) ----------

def count_pdf_pages(pdf_path: str) -> int:
    """Дёшево узнаёт число страниц PDF — pdfplumber читает только структуру
    файла, ни одной страницы не растеризует. Используется GUI после скачивания
    PDF чтобы показать 'Всего страниц: N' перед выбором диапазона OCR."""
    import pdfplumber
    with pdfplumber.open(pdf_path) as pdf:
        return len(pdf.pages)


def _build_page_ranges(total_pages: int,
                        segment: str,
                        page_count: int) -> List[Tuple[int, int]]:
    """Преобразует выбор пользователя (сегмент + количество страниц) в список
    блоков (start, end) 1-based включительно.

    segment — одно из: 'start' | 'middle' | 'end' | 'mixed'
    page_count — сколько страниц всего взять

    'mixed' делит page_count на три равные части и берёт блоки с начала,
    из середины и с конца — подряд внутри каждого блока, не вразнобой.
    Так DeepSeek получает три связных куска с явными маркерами разрывов
    между ними, а не россыпь одиночных страниц."""
    n = min(page_count, total_pages)

    if segment == "start":
        return [(1, min(n, total_pages))]

    if segment == "end":
        start = max(1, total_pages - n + 1)
        return [(start, total_pages)]

    if segment == "middle":
        mid = total_pages // 2
        half = n // 2
        start = max(1, mid - half)
        end = min(total_pages, start + n - 1)
        return [(start, end)]

    # mixed: по трети page_count с начала, середины и конца
    chunk = max(1, n // 3)
    remainder = n - chunk * 2  # остаток отдаём середине

    start_block = (1, min(chunk, total_pages))

    mid = total_pages // 2
    mid_start = max(chunk + 1, mid - remainder // 2)
    mid_end = min(total_pages - chunk, mid_start + remainder - 1)
    mid_block = (mid_start, mid_end)

    end_start = max(mid_end + 1, total_pages - chunk + 1)
    end_block = (end_start, total_pages)

    # убираем пересечения если том слишком маленький
    blocks = []
    prev_end = 0
    for s, e in [start_block, mid_block, end_block]:
        s = max(s, prev_end + 1)
        if s <= e and s <= total_pages:
            blocks.append((s, min(e, total_pages)))
            prev_end = e
    return blocks if blocks else [(1, min(n, total_pages))]


# ---------- 4. Извлечение текста: сначала текстовый слой, иначе OCR ----------

def extract_text_pdfplumber(pdf_path: str) -> str:
    import pdfplumber
    text_parts = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            t = page.extract_text()
            if t:
                text_parts.append(t)
    return "\n".join(text_parts).strip()


MIN_TEXT_QUALITY = 0.6  # порог «читаемости» распознанной страницы, см. _text_quality_score
# откалибровано на реальном деле: страница с убитым сканом (пример из чата,
# "tesporstblé Washihiton.quettérs") дала 0.5058, а нормально читаемые
# газетные страницы того же дела — 0.77-0.88; порог 0.6 разводит их с запасом

_WORD_RE = re.compile(r"[a-zA-Z]+")
_EN_WORDSET: Optional[set] = None


def _load_en_wordset() -> set:
    """Ленивая загрузка словаря (scraping/data/en_wordlist.txt, ~64 тыс. слов
    из wamerican) — только один раз за процесс."""
    global _EN_WORDSET
    if _EN_WORDSET is None:
        path = os.path.join(os.path.dirname(__file__), "data", "en_wordlist.txt")
        with open(path, encoding="utf-8") as f:
            _EN_WORDSET = set(f.read().split())
    return _EN_WORDSET


def _text_quality_score(text: str) -> float:
    """Дешёвая, без ИИ, оценка «читаемости» распознанного текста (0..1) —
    без неё убитые газетные вырезки (например, 'tesporstblé Washihiton.
    quettérs') идут в промпт ДипСику наравне с чистыми машинописными
    документами дела, разбавляя реальный материал шумом. Комбинация:
    (1) доля букв/пробелов среди всех символов — мусорный OCR обычно
    сыплет посторонними символами; (2) доля слов, которые реально есть
    в словаре английского языка — куда надёжнее любых эвристик по
    структуре слова, отличает 'salslalive'/'execati' от настоящих слов."""
    if not text or not text.strip():
        return 0.0
    total = len(text)
    letters_and_spaces = sum(1 for c in text if c.isalpha() or c.isspace())
    alpha_ratio = letters_and_spaces / total

    words = [w for w in _WORD_RE.findall(text) if len(w) >= 2]
    if not words:
        return 0.0

    wordset = _load_en_wordset()
    known = sum(1 for w in words if w.lower() in wordset)
    dict_ratio = known / len(words)

    return round(alpha_ratio * dict_ratio, 4)


def _page_is_mostly_blank(img, blank_ratio: float = 0.995) -> bool:
    """Быстрая эвристика без OCR по гистограмме яркости: почти полностью белая
    или полностью зачернённая (цензура) страница пропускается — экономит
    реальное время, таких страниц в FOIA-релизах ФБР много (обложки,
    маршрутные листы, полностью отредактированные развороты)."""
    gray = img.convert("L")
    hist = gray.histogram()
    total = sum(hist) or 1
    white = sum(hist[250:256])
    black = sum(hist[0:6])
    return (white / total) >= blank_ratio or (black / total) >= blank_ratio


def extract_text_ocr(
    pdf_path: str,
    dpi: int = 150,
    lang: str = "eng",
    skip_blank_pages: bool = True,
    min_quality: float = MIN_TEXT_QUALITY,
    # Старый параметр — оставлен для совместимости с CLI и Colab-кодом.
    # Если задан без page_ranges — превращается в [(1, max_pages)].
    max_pages: Optional[int] = None,
    # Новый параметр: явные блоки страниц (start, end) 1-based включительно.
    # Пример: [(1, 10), (95, 105), (190, 200)] — три блока подряд.
    # Между несмежными блоками вставляется маркер разрыва, чтобы DeepSeek
    # не домысливал связь между кусками. None = весь документ.
    page_ranges: Optional[List[Tuple[int, int]]] = None,
    # Опциональный fallback: функция (PIL.Image) -> str вызывается вторым
    # проходом для страниц, не прошедших min_quality после tesseract.
    # Заглушка для HunyuanOCR — подключается снаружи когда будет готов
    # клиент. Если None — плохие страницы помечаются маркером и пропускаются.
    hunyuan_fallback: Optional[Callable] = None,
    # Удалённый OCR как ОСНОВНОЙ проход (remote_ocr.RemoteOcr или любая функция
    # PIL.Image -> str). tesseract тогда только запасной: при сбое сервера или
    # если удалённый текст нечитаем. Результаты кэшируются постранично в
    # <папка PDF>/.ocr_cache — повторный запуск после обрыва сессии продолжает
    # с того места, где остановился, а не начинает том заново.
    remote_ocr: Optional[Callable] = None,
    cache_dir: Optional[str] = None,
    # True: после 3 сбоев подряд остановиться с ошибкой (распознанное уже в кэше,
    # после перезапуска сервера прогон продолжится). False: молча дойти до конца
    # на tesseract — но тогда в тексте смешаются два OCR разного качества.
    remote_strict: bool = True,
) -> str:
    from pdf2image import convert_from_path
    import pytesseract
    import tempfile
    from PIL import Image

    # Определяем итоговые диапазоны страниц
    if page_ranges is None:
        if max_pages is not None:
            page_ranges = [(1, max_pages)]
        else:
            total = count_pdf_pages(pdf_path)
            page_ranges = [(1, total)]

    text_parts = []
    skipped_blank = 0
    skipped_low_quality = 0
    rendered_total = 0

    remote = remote_ocr
    remote_fail_streak = 0
    from_cache = from_remote = 0
    if remote is not None:
        # Размер страницы для удалённой модели ~2000x2600: при 150 dpi (1275x1650)
        # мелкий газетный шрифт читается хуже (были ошибки в именах), поэтому 300.
        dpi = max(dpi, 300)
        cache_dir = cache_dir or os.path.join(os.path.dirname(os.path.abspath(pdf_path)), ".ocr_cache")
        os.makedirs(cache_dir, exist_ok=True)
        size_tag = "x".join(map(str, getattr(remote, "max_side", ()))) or "na"
        pdf_stem = os.path.splitext(os.path.basename(pdf_path))[0]

    with tempfile.TemporaryDirectory() as tmp_dir:
        prev_end = None

        for block_start, block_end in page_ranges:
            # Маркер разрыва между несмежными блоками
            if prev_end is not None and block_start > prev_end + 1:
                text_parts.append(
                    f"\n[[--- пропуск: страницы {prev_end + 1}–{block_start - 1} "
                    f"не входили в выбранный диапазон ---]]\n"
                )

            paths = convert_from_path(
                pdf_path, dpi=dpi, output_folder=tmp_dir,
                paths_only=True, thread_count=2, fmt="png",
                first_page=block_start, last_page=block_end,
            )
            rendered_total += len(paths)

            for local_i, img_path in enumerate(paths):
                abs_page = block_start + local_i
                img = Image.open(img_path)

                if skip_blank_pages and _page_is_mostly_blank(img):
                    print(f"        стр.{abs_page}: почти пустая, пропускаю", flush=True)
                    skipped_blank += 1
                    img.close()
                    os.remove(img_path)
                    continue

                remote_text, remote_score = None, 0.0
                if remote is not None:
                    cpath = os.path.join(cache_dir, f"{pdf_stem}_p{abs_page:04d}_hy{size_tag}.txt")
                    if os.path.exists(cpath):
                        with open(cpath, encoding="utf-8") as cf:
                            remote_text = cf.read()
                        from_cache += 1
                    else:
                        try:
                            remote_text = remote(img)
                            with open(cpath, "w", encoding="utf-8") as cf:
                                cf.write(remote_text)
                            remote_fail_streak = 0
                            from_remote += 1
                        except Exception as e:
                            remote_fail_streak += 1
                            print(f"        стр.{abs_page}: удалённый OCR недоступен ({e}) — tesseract", flush=True)
                            if remote_fail_streak >= 3:
                                if remote_strict:
                                    raise RuntimeError(
                                        f"Удалённый OCR недоступен (3 сбоя подряд, последняя ошибка: {e}). "
                                        f"Распознанные страницы сохранены в {cache_dir} — запустите сервер "
                                        f"заново, вставьте новый адрес и повторите: прогон продолжится.")
                                print("        удалённый OCR отключён до конца запуска (3 сбоя подряд)", flush=True)
                                remote = None
                    if remote_text is not None:
                        remote_score = _text_quality_score(remote_text)
                        if not min_quality or remote_score >= min_quality:
                            print(f"        стр.{abs_page}: удалённый OCR score={remote_score:.2f} ✓", flush=True)
                            text_parts.append(remote_text)
                            img.close()
                            os.remove(img_path)
                            continue

                # Первый проход — tesseract (быстрый и бесплатный); если удалённый
                # текст был, но нечитаем — берём лучший из двух
                page_text = pytesseract.image_to_string(img, lang=lang)
                score = _text_quality_score(page_text)
                if remote_text is not None and remote_score >= score:
                    page_text, score = remote_text, remote_score

                if min_quality and score < min_quality:
                    # Второй проход — HunyuanOCR (если подключён)
                    recovered = False
                    if hunyuan_fallback is not None:
                        try:
                            hq_text = hunyuan_fallback(img)
                            hq_score = _text_quality_score(hq_text)
                            if hq_score >= min_quality:
                                print(
                                    f"        стр.{abs_page}: tesseract={score:.2f} → "
                                    f"HunyuanOCR={hq_score:.2f} ✓",
                                    flush=True,
                                )
                                text_parts.append(hq_text)
                                recovered = True
                            else:
                                print(
                                    f"        стр.{abs_page}: оба OCR не справились "
                                    f"(tesseract={score:.2f}, hunyuan={hq_score:.2f})",
                                    flush=True,
                                )
                        except Exception as e:
                            print(f"        стр.{abs_page}: HunyuanOCR упал: {e}", flush=True)

                    if not recovered:
                        # Явный маркер вместо тихого удаления страницы —
                        # DeepSeek видит разрыв и не домысливает переход
                        text_parts.append(f"[[пропуск: страница {abs_page} нечитаема]]")
                        skipped_low_quality += 1
                else:
                    print(f"        стр.{abs_page}: score={score:.2f} ✓", flush=True)
                    text_parts.append(page_text)

                img.close()
                os.remove(img_path)

            prev_end = block_end

    if remote_ocr is not None:
        print(f"        удалённый OCR: новых {from_remote}, из кэша {from_cache}", flush=True)
    if skipped_low_quality:
        print(
            f"        итого нечитаемых: {skipped_low_quality}/{rendered_total} стр.",
            flush=True,
        )

    # Защита от ситуации когда blank-эвристика срабатывает на всех страницах
    # сразу (расхождение рендеринга PDF между окружениями — не пустой документ)
    if rendered_total > 0 and skipped_blank == rendered_total:
        raise RuntimeError(
            f"OCR: все {rendered_total} страниц {pdf_path} распознаны эвристикой "
            f"_page_is_mostly_blank как 'почти пустые' — итоговый текст был бы "
            f"пустым молча. Скорее всего расхождение рендеринга PDF→изображение "
            f"между окружениями (другая версия poppler/dpi), а не пустой документ. "
            f"Проверьте вручную или понизьте blank_ratio в _page_is_mostly_blank."
        )

    return "\n".join(text_parts).strip()


def extract_text(pdf_path: str, min_chars_for_text_layer: int = 200,
                  max_ocr_pages: Optional[int] = None,
                  page_ranges: Optional[List[Tuple[int, int]]] = None,
                  remote_ocr: Optional[Callable] = None) -> tuple:
    """Возвращает (текст, метод) — метод 'text_layer' или 'ocr'.
    page_ranges передаётся только в OCR-путь (текстовый слой всегда читается
    целиком — это дёшево, без рендеринга)."""
    text = extract_text_pdfplumber(pdf_path)
    if len(text) >= min_chars_for_text_layer:
        return text, "text_layer"
    ocr_text = extract_text_ocr(pdf_path, max_pages=max_ocr_pages, page_ranges=page_ranges,
                                remote_ocr=remote_ocr)
    return ocr_text, "ocr"


def list_case_parts_only(case_url: str) -> List[Dict]:
    """Только собирает список частей дела (быстро, без скачивания PDF и без
    OCR) — чтобы можно было посмотреть объём дела и выбрать, что качать,
    прежде чем тратить время на реальную обработку."""
    with CamoufoxSession() as cf:
        return list_case_parts(case_url, cf)


# ---------- 5. Оркестрация: дело -> единый текстовый файл ----------

def download_case_pdfs(case_url: str, out_dir: str, max_parts: Optional[int] = None,
                        selected_indices: Optional[List[int]] = None,
                        delay: float = 1.0,
                        on_progress: Optional[Callable[[int, str], None]] = None) -> List[str]:
    """ТОЛЬКО скачивание PDF-частей дела — единственная часть всего процесса,
    которой реально нужен Camoufox (обход Cloudflare). Работает ТОЛЬКО
    локально (см. COLAB_MIGRATION_PLAN.md, раздел 2.4).

    Возвращает список путей к скачанным .pdf. Извлечение текста из них —
    отдельный шаг, extract_corpus_from_pdfs() ниже, который браузер уже не
    трогает и одинаково работает что локально, что на Colab."""
    def _report(percent, message):
        print(message)
        if on_progress:
            on_progress(percent, message)

    os.makedirs(out_dir, exist_ok=True)
    pdf_paths = []

    with CamoufoxSession() as cf:
        _report(0, f"Собираю список частей дела: {case_url}")
        all_parts = list_case_parts(case_url, cf)

        if selected_indices:
            parts = [(i, all_parts[i - 1]) for i in selected_indices if 1 <= i <= len(all_parts)]
        elif max_parts:
            parts = list(enumerate(all_parts[:max_parts], 1))
        else:
            parts = list(enumerate(all_parts, 1))
        _report(2, f"Всего частей в деле: {len(all_parts)}, к скачиванию выбрано: {len(parts)}")

        for n, (i, part) in enumerate(parts, 1):
            percent = 2 + int(96 * n / max(len(parts), 1))
            _report(percent, f"[{i}/{len(all_parts)}] {part['title']}")
            pdf_path = os.path.join(out_dir, f"part_{i:03d}.pdf")
            ok = fetch_part_pdf(part["url"], pdf_path, cf)
            if ok:
                pdf_paths.append(pdf_path)
            else:
                _report(percent, "    Не удалось скачать валидный PDF после нескольких попыток, пропускаю")
            time.sleep(delay)

    _report(100, f"Готово: скачано {len(pdf_paths)}/{len(parts)} PDF в {out_dir}")
    return pdf_paths


def extract_corpus_from_pdfs(
    pdf_paths: List[str],
    out_txt: str,
    # Старый параметр — если page_ranges_per_pdf не задан, используется как
    # [(1, max_ocr_pages)] для каждого PDF. Оставлен для совместимости с CLI.
    max_ocr_pages: Optional[int] = None,
    # Новый параметр: словарь pdf_path -> page_ranges для каждого тома отдельно.
    # Если для тома нет записи — используется max_ocr_pages (старое поведение).
    # Формируется GUI на экране выбора диапазона после подсчёта страниц.
    page_ranges_per_pdf: Optional[Dict[str, List[Tuple[int, int]]]] = None,
    # Роль каждого тома в нарративе: pdf_path -> текст роли для DeepSeek.
    # Сохраняется как метаданные в combined_source.txt чтобы book_to_script.py
    # мог передать их в промпт генерации сценария.
    narrative_role_per_pdf: Optional[Dict[str, str]] = None,
    on_progress: Optional[Callable[[int, str], None]] = None,
    # Удалённый OCR (remote_ocr.RemoteOcr) — основной проход для сканов; None = как раньше.
    remote_ocr: Optional[Callable] = None,
) -> str:
    """Извлечение текста из УЖЕ СКАЧАННЫХ PDF (pdfplumber/OCR) — обычный
    Python, никакого браузера. Работает где угодно, включая Colab."""
    def _report(percent, message):
        print(message)
        if on_progress:
            on_progress(percent, message)

    os.makedirs(os.path.dirname(out_txt) or ".", exist_ok=True)
    open(out_txt, "w", encoding="utf-8").close()

    done = 0
    for n, pdf_path in enumerate(pdf_paths, 1):
        percent = int(100 * n / max(len(pdf_paths), 1))
        title = os.path.splitext(os.path.basename(pdf_path))[0]
        _report(percent, f"[{n}/{len(pdf_paths)}] {title}")

        # Роль тома в нарративе (если задана GUI)
        role = (narrative_role_per_pdf or {}).get(pdf_path)
        if role:
            # Маркер [NARRATIVE_ROLE: ...] однострочный: перенос внутри роли
            # ломает его разбор (extract_narrative_roles читает по строкам)
            role = " ".join(role.split())

        # Диапазон страниц для этого тома (если задан GUI)
        ranges = (page_ranges_per_pdf or {}).get(pdf_path)

        try:
            text, method = extract_text(
                pdf_path,
                max_ocr_pages=max_ocr_pages if ranges is None else None,
                page_ranges=ranges,
                remote_ocr=remote_ocr,
            )
        except Exception as e:
            _report(percent, f"    Ошибка извлечения текста: {e}")
            continue

        _report(percent, f"    извлечено {len(text)} символов ({method})")
        with open(out_txt, "a", encoding="utf-8") as f:
            f.write(f"--- {title} ---\n")
            # Роль тома пишем как метаданные — book_to_script.py читает их
            # и передаёт в промпт DeepSeek как инструкцию по тону/интриге
            if role:
                f.write(f"[NARRATIVE_ROLE: {role}]\n")
            f.write(f"{text}\n\n")
        done += 1

    _report(100, f"Готово: {out_txt} ({done}/{len(pdf_paths)} PDF обработано)")
    return out_txt


def build_case_corpus(case_url: str, out_dir: str, max_parts: Optional[int] = None,
                       selected_indices: Optional[List[int]] = None,
                       max_ocr_pages: Optional[int] = None,
                       delay: float = 1.0,
                       on_progress: Optional[Callable[[int, str], None]] = None) -> str:
    """Удобная обёртка «скачать и сразу извлечь текст» одним вызовом —
    для CLI и Colab без GUI. Диапазоны страниц и роли томов здесь не задаются
    (используется старое поведение max_ocr_pages). Для полного контроля
    используйте download_case_pdfs() + extract_corpus_from_pdfs() по отдельности."""
    pdf_paths = download_case_pdfs(case_url, out_dir, max_parts=max_parts,
                                    selected_indices=selected_indices, delay=delay,
                                    on_progress=on_progress)
    out_txt = os.path.join(out_dir, "combined_source.txt")
    return extract_corpus_from_pdfs(pdf_paths, out_txt, max_ocr_pages=max_ocr_pages,
                                     on_progress=on_progress)


# ---------- 6. CLI ----------

def main():
    parser = argparse.ArgumentParser(description="Скачать дело из FBI Vault и собрать единый текстовый источник")
    parser.add_argument("--case-url", required=True, help='Например: "https://vault.fbi.gov/D-B-Cooper%%20"')
    parser.add_argument("--out-dir", required=False, help="Не нужен с --list-only")
    parser.add_argument("--list-only", action="store_true",
                         help="Только показать список томов дела (без скачивания и OCR) и выйти")
    parser.add_argument("--parts", type=str, default=None,
                         help="Конкретные номера томов через запятую, напр. '1,3,5' (перекрывает --max-parts)")
    parser.add_argument("--max-parts", type=int, default=None, help="Ограничить число частей (полезно для теста)")
    parser.add_argument("--max-ocr-pages", type=int, default=None,
                         help="Ограничить число страниц OCR на том (старый параметр, для совместимости)")
    parser.add_argument("--delay", type=float, default=1.0)
    args = parser.parse_args()

    if args.list_only:
        parts = list_case_parts_only(args.case_url)
        print(f"Всего томов в деле: {len(parts)}")
        for i, p in enumerate(parts, 1):
            print(f"  [{i}] {p['title']}")
        return

    if not args.out_dir:
        parser.error("--out-dir обязателен, если не указан --list-only")

    selected_indices = None
    if args.parts:
        selected_indices = [int(x.strip()) for x in args.parts.split(",") if x.strip()]

    build_case_corpus(args.case_url, args.out_dir, max_parts=args.max_parts,
                       selected_indices=selected_indices, max_ocr_pages=args.max_ocr_pages,
                       delay=args.delay)


if __name__ == "__main__":
    main()
