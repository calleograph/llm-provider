"""Общие части локальной обработки файлов: исключение, структуры результата, нормализация текста, запуск утилит
и OCR. Перенос src/Llm/Files/* версии 1.x: коды ошибок и тексты для пользователя — те же."""

from __future__ import annotations

import fcntl
import math
import os
import re
import selectors
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .settings import FileProcessingSettings

_PHP_WS = " \t\n\r\0\x0b"
# кому сообщать, сколько страниц распознано: (готово, всего); ставит фоновый запрос страницы (llmp/web/jobs.py)
ocr_progress: ContextVar[Callable[[int, int], None] | None] = ContextVar("ocr_progress", default=None)


def php_trim(value: str) -> str:
    """trim() PHP: только пробел, \\t, \\n, \\r, NUL и \\v — не весь Unicode, как str.strip()."""
    return value.strip(_PHP_WS)


def php_int(value: Any) -> int:
    """(int) PHP: число как есть, у строки — ведущее целое, иначе 0."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else 0
    if isinstance(value, str):
        m = re.match(r"[ \t\n\r\v\f]*([+-]?[0-9]+)", value)
        return int(m.group(1)) if m else 0
    return 0


class FileProcessingException(RuntimeError):
    """Код безопасен для журнала: no_file | upload_error | too_large | unsupported_type | signature_mismatch | encrypted |
    empty_content | content_too_large | ocr_required_unavailable | ocr_limit | ocr_failed | tool_unavailable |
    extraction_failed | storage_error."""

    def __init__(self, error_code: str, technical_message: str = ""):
        super().__init__(technical_message or error_code)
        self.error_code = error_code

    def user_message(self) -> str:
        return {
            "too_large": "Файл превышает допустимый размер.",
            "unsupported_type": "Этот тип файла не поддерживается.",
            "signature_mismatch": "Содержимое файла не соответствует его расширению.",
            "empty_content": "В файле нет текста (пустой файл или не удалось распознать содержимое) — запрос не отправлен.",
            "encrypted": "Документ защищён паролем. Снимите пароль, сохраните копию и загрузите её.",
            "content_too_large": "Текст файла слишком большой для отправки. Оставьте нужные страницы или листы либо разделите файл на части.",
            "ocr_limit": "В документе слишком много сканов для распознавания за один раз. Разделите файл на части или обратитесь к администратору.",
            "ocr_required_unavailable": "Файл содержит сканированные страницы, но распознавание текста (OCR) недоступно — запрос не отправлен.",
            "ocr_failed": "Не удалось надёжно распознать текст скана — запрос не отправлен.",
            "tool_unavailable": "Инструмент обработки этого типа файлов не установлен на сервере.",
        }.get(self.error_code, "Не удалось прочитать файл: он повреждён или устроен нестандартно. Откройте его, сохраните новую копию (или PDF) "
                               "и загрузите её — запрос не отправлен.")


@dataclass(frozen=True)
class ExtractionResult:
    text: str
    ocr_used: bool = False
    pages: int | None = None
    ocr_pages: int = 0


@dataclass(frozen=True)
class ExtractedFile:
    """ИСХОДНЫЙ текст файла: живёт только в памяти запроса до AnonymizationGateway; имя файла не сохраняется."""
    extension: str
    text: str
    size: int
    ocr_used: bool
    pages: int | None
    ocr_pages: int


@dataclass(frozen=True)
class StagedFile:
    """Файл, прошедший проверки и лежащий в закрытом временном каталоге запроса (живёт внутри with_staged_file)."""
    path: str
    extension: str
    size: int
    work_dir: str


# частоты русских букв, на тысячу
_LETTERS = dict(zip("оеаинтсрвлкмдпуяыьгзбчйхжшюцщэфёъ", (110, 85, 80, 74, 67, 63, 55, 47, 45, 44, 35, 32, 30, 28, 26, 20, 19, 17, 17, 16, 16, 15, 12, 10, 9, 7, 6,
                                                        5, 4, 3, 3, 1, .4)))


class TextNormalizer:
    @staticmethod
    def to_utf8(raw: bytes) -> str:
        """BOM учитываются; UTF-16 узнаётся и без BOM; остальное — Windows-1251, CP866 или KOI8-R, что больше похоже на русский текст."""
        return TextNormalizer.clean(TextNormalizer.to_utf8_raw(raw))

    @staticmethod
    def to_utf8_raw(raw: bytes) -> str:
        """Только перекодирование, без очистки (сохраняет \\f — разделитель страниц pdftotext)."""
        if raw.startswith(b"\xef\xbb\xbf"):
            try:
                return raw[3:].decode("utf-8")
            except UnicodeDecodeError:
                return ""   # PHP: preg_* с /u на битом UTF-8 даёт пустую строку
        for bom, encoding in ((b"\xff\xfe\0\0", "utf-32"), (b"\0\0\xfe\xff", "utf-32")):
            if raw.startswith(bom):
                return raw.decode(encoding, errors="replace")
        if raw.startswith(b"\xff\xfe"):
            return raw[2:].decode("utf-16-le", errors="replace")
        if raw.startswith(b"\xfe\xff"):
            return raw[2:].decode("utf-16-be", errors="replace")
        sample = raw[:4096]
        for high, encoding in ((sample[1::2], "utf-16-le"), (sample[0::2], "utf-16-be")):
            # старший байт латиницы — 0, кириллицы — 4
            if len(sample) >= 4 and sample.count(0) and high.count(0) + high.count(4) >= len(high) * 0.9:
                return raw.decode(encoding, errors="replace")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            # koi8-r сегодня редкость: выбирается только с запасом
            texts = {e: raw.decode(e, errors="replace") for e in ("cp1251", "cp866", "koi8-r")}
            return texts[max(texts, key=lambda e: TextNormalizer._russian(texts[e]) - 3 * (e == "koi8-r"))]

    @staticmethod
    def _russian(text: str) -> float:
        """Насколько похоже на русский текст: сумма логарифмов частот букв (в чужой кодировке на месте частых букв редкие или
        псевдографика). Регистр решает мало: в cp1251 и koi8-r он взаимно обратный, а документы бывают и целиком прописными."""
        sample = text[:65536]
        score = -3.0 * len(re.findall(r"[а-яё][А-ЯЁ]", sample))
        for char, n in Counter(sample).items():
            if char > "\x7f" and char not in "№«»—–…“”\xa0":
                score += n * (math.log(_LETTERS.get(char.lower(), 0.1)) + 0.05 * char.islower())
        return score

    @staticmethod
    def clean(text: str) -> str:
        """Удаляет управляющие символы (кроме \\t, \\n), нормализует переводы строк."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
        text = re.sub(r"\n{4,}", "\n\n\n", text)
        return php_trim(text)

    @staticmethod
    def meaningful_length(text: str) -> int:
        return len(re.sub(r"\s+", "", text))


class ProcessRunner:
    """Запуск локальных утилит без shell: аргументы списком, таймаут и предел объёма вывода."""

    @staticmethod
    def run(command: list[str], timeout_seconds: int, max_output_bytes: int = 32 * 1024 * 1024, cwd: str | None = None) -> dict:
        binary = command[0] if command else ""
        if not ProcessRunner.is_executable(binary):
            raise FileProcessingException("tool_unavailable", "Инструмент недоступен: " + binary)
        name = os.path.basename(binary)
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env={"LC_ALL": "C.UTF-8", "OMP_THREAD_LIMIT": "1"}, close_fds=True, cwd=cwd)
        except OSError:
            raise FileProcessingException("extraction_failed", "Не удалось запустить " + name) from None
        with suppress(OSError):
            os.setpriority(os.PRIO_PROCESS, proc.pid, 10)      # разбор файлов уступает процессор самому сайту
        stdout, stderr = bytearray(), bytearray()
        deadline = time.monotonic() + timeout_seconds
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)
        sel.register(proc.stderr, selectors.EVENT_READ)
        try:
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    raise FileProcessingException("extraction_failed", f"{name}: превышен таймаут {timeout_seconds} с.")
                for key, _ in sel.select(min(remaining, 1.0)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                    elif key.fileobj is proc.stdout:
                        stdout += chunk
                    elif len(stderr) < 8192:
                        stderr += chunk[:8192]
                if len(stdout) > max_output_bytes:
                    proc.kill()
                    proc.wait()
                    raise FileProcessingException("content_too_large", f"{name}: превышен объём вывода.")
            exit_code = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise FileProcessingException("extraction_failed", f"{name}: превышен таймаут {timeout_seconds} с.") from None
        finally:
            sel.close()
            proc.stdout.close()
            proc.stderr.close()
        return {"exit": exit_code, "stdout": bytes(stdout), "stderr": stderr.decode("utf-8", errors="replace")[:1000]}

    @staticmethod
    def is_executable(path: str) -> bool:
        return path != "" and os.path.isfile(path) and os.access(path, os.X_OK)


def ocr_places() -> int:
    """Сколько страниц распознавать сразу: ядра без одного (сайт отвечает и под нагрузкой), но не больше двух третей памяти контейнера."""
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    with suppress(OSError, ValueError):          # «max» — предела нет
        memory = min(memory, int(open("/sys/fs/cgroup/memory.max").read()))
    return max(1, min(max(2, len(os.sched_getaffinity(0)) - 1), memory * 2 // 3 // (110 * 1024 * 1024)))   # tesseract — до 105 МБ на страницу A4


@contextmanager
def _ocr_place(places: int):
    """Предел общий для всех процессов приложения и всех пользователей (flock), а не свой у каждого документа."""
    folder = f"{tempfile.gettempdir()}/llmp-ocr-{os.getuid()}"
    os.makedirs(folder, mode=0o700, exist_ok=True)
    while True:
        for number in range(places):
            with open(f"{folder}/{number}", "wb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        time.sleep(0.05)


class OcrEngine:
    """Локальный OCR через tesseract. Изображение не покидает сервер."""

    def __init__(self, settings: "FileProcessingSettings"):
        self.settings = settings

    def is_available(self) -> bool:
        return self.settings.ocr_enabled() and ProcessRunner.is_executable(self.settings.get("tesseract_path"))

    def assert_within_limit(self, images: int) -> None:
        """Тот же предел, что для страниц PDF: тысячи мелких картинок иначе заняли бы воркер на минуты."""
        if images > max(1, php_int(self.settings.get("ocr_max_pages"))):
            raise FileProcessingException("ocr_limit", f"Слишком много изображений для OCR: {images}")

    @staticmethod
    def parallel(function, items: list) -> list:
        """Страницы независимы, tesseract однопоточный: столько сразу, сколько позволяет сервер."""
        places, report = ocr_places(), ocr_progress.get()

        def one(item):
            with _ocr_place(places):
                return function(item)

        with ThreadPoolExecutor(places) as pool:
            futures = [pool.submit(one, item) for item in items]
            try:
                for done, future in enumerate(as_completed(futures), 1):
                    future.result()
                    if report:
                        report(done, len(items))
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)      # одна страница не прочитана — остальные не ждём
                raise
            return [f.result() for f in futures]

    def recognize_many(self, image_paths: list[str]) -> tuple[list[str], int]:
        """(непустые тексты по порядку, сколько изображений распознать не удалось)."""
        def one(path: str) -> str | None:
            try:
                return self.recognize(path)
            except FileProcessingException:
                return None

        texts = self.parallel(one, image_paths)
        return [t for t in texts if t], texts.count(None)

    def recognize(self, image_path: str, page: int | None = None) -> str:
        """page — одна страница многостраничного TIFF (с нуля)."""
        if not self.is_available():
            raise FileProcessingException("ocr_required_unavailable", "OCR отключён или tesseract не найден.")
        result = ProcessRunner.run(
            [self.settings.get("tesseract_path"), image_path, "stdout", "-l", self.settings.get("ocr_languages"),
             "--psm", "1",   # с определением ориентации: сканы и фото бывают повёрнуты
             *(["-c", f"tessedit_page_number={page}"] if page is not None else [])],
            max(5, php_int(self.settings.get("tool_timeout"))),
        )
        if result["exit"] != 0:
            raise FileProcessingException("ocr_failed", f"tesseract exit={result['exit']}: {result['stderr']}")
        return TextNormalizer.to_utf8(result["stdout"])
