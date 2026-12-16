"""Извлечение текста по форматам: текст, таблицы и офисные документы (разбор — tables.py), ODT, DOC, PDF (pdftotext + OCR), письма,
изображения (OCR). Новый формат — класс с extensions/matches_signature/extract и регистрация в FileProcessor.with_defaults()."""

from __future__ import annotations

import io
import os
import re
import shutil
import struct
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_fromstring

from .base import ExtractionResult, FileProcessingException, OcrEngine, ProcessRunner, TextNormalizer, php_int, php_trim
from .settings import FileProcessingSettings
from .tables import read_isolated

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
NS_X = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _local(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _text(el: ET.Element) -> str:
    return "".join(el.itertext())


def _ext(name: str) -> str:
    """pathinfo(PATHINFO_EXTENSION) PHP: часть имени после последней точки."""
    base = name.rstrip("/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[1] if "." in base else ""


class ZipPackage:
    """Безопасное чтение OOXML/ODF-пакета: лимиты числа записей и распакованного размера (zip bomb), XML без
    DOCTYPE/ENTITY (XXE / billion laughs) и без сетевых обращений."""

    MAX_ENTRIES = 10000
    MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024
    MAX_ENTRY_BYTES = 64 * 1024 * 1024

    def __init__(self, path: str):
        try:
            self.zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError, ValueError):
            raise FileProcessingException("extraction_failed", "Файл повреждён или не является OOXML-документом.") from None
        infos = self.zip.infolist()
        if len(infos) > self.MAX_ENTRIES:
            self.zip.close()
            raise FileProcessingException("extraction_failed", "Слишком много записей в архиве документа.")
        if sum(i.file_size for i in infos) > self.MAX_TOTAL_UNCOMPRESSED:
            self.zip.close()
            raise FileProcessingException("content_too_large", "Распакованный размер документа превышает лимит.")

    def names(self) -> list[str]:
        return self.zip.namelist()

    def has(self, name: str) -> bool:
        return name in self.zip.NameToInfo

    def read(self, name: str) -> bytes | None:
        info = self.zip.NameToInfo.get(name)
        if info is None:
            return None
        if info.file_size > self.MAX_ENTRY_BYTES:
            raise FileProcessingException("content_too_large", "Часть документа превышает лимит размера.")
        try:
            return self.zip.read(info)
        except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError, EOFError):
            return None

    def xml(self, name: str) -> ET.Element | None:
        data = self.read(name)
        if data is None:
            return None
        low = data.lower()
        if b"<!doctype" in low or b"<!entity" in low:
            raise FileProcessingException("extraction_failed", "XML документа содержит DOCTYPE/ENTITY — отклонён.")
        try:
            return safe_fromstring(data, forbid_dtd=True)
        except (ET.ParseError, DefusedXmlException, ValueError):
            raise FileProcessingException("extraction_failed", "Некорректный XML в документе: " + name) from None

    def close(self) -> None:
        self.zip.close()


class PlainTextExtractor:
    """TXT и прочие текстовые форматы — как есть."""

    def extensions(self) -> list[str]:
        return ["txt", "md", "log", "json", "yaml", "yml", "xml", "ini", "cfg", "conf", "env", "sql"]

    def matches_signature(self, head: bytes) -> bool:
        return _is_text(head)

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            raise FileProcessingException("extraction_failed", "Не удалось прочитать файл.") from None
        return ExtractionResult(TextNormalizer.to_utf8(raw))


def _is_text(head: bytes) -> bool:
    """Двоичный файл, переименованный в .txt/.csv, содержит NUL-байты; у UTF-16/32 они законны."""
    if b"\0" not in head or head.startswith((b"\xff\xfe", b"\xfe\xff", b"\0\0\xfe\xff")):
        return True
    return "\0" not in TextNormalizer.to_utf8_raw(head[:len(head) // 2 * 2])


class TableExtractor:
    """CSV, HTML, RTF и книги Excel/ODS — разбор в отдельном процессе (llmp/files/tables.py)."""

    def __init__(self, settings: FileProcessingSettings):
        self.settings = settings

    def extensions(self) -> list[str]:
        return ["csv", "tsv", "html", "htm", "rtf", "xls", "xlsx", "xlsm", "xlsb", "ods"]

    def matches_signature(self, head: bytes) -> bool:
        # текстовые — текст; двоичные — архив, OLE2 или «голый» поток Excel 2–5
        return _is_text(head) or head.startswith((b"PK\x03\x04", OLE, b"\x09\x00", b"\x09\x02", b"\x09\x04", b"\x09\x08"))

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        ext = _ext(path)
        try:
            text = read_isolated(ext, path, max(5, php_int(self.settings.get("tool_timeout"))))
        except FileProcessingException as e:
            if ext == "xlsx" and e.error_code in ("extraction_failed", "content_too_large"):
                return XlsxExtractor().extract(path, work_dir)      # нестандартный пакет или одинокая ячейка в последней строке: свой разбор
            raise
        return ExtractionResult(text, False, text.count("Лист: ") or None if ext.startswith(("xls", "ods")) else None)


def _ocr_images(package: ZipPackage, ocr: OcrEngine | None, images: list[str], text: str, work_dir: str, kind: str) -> ExtractionResult:
    """Встроенные изображения — тоже содержимое: OCR, а без него документ блокируется целиком. Картинка, которую распознать не удалось
    (повреждена, нестандартный формат), документ с текстом не блокирует — о ней сказано в тексте."""
    if not images:
        return ExtractionResult(text)
    if ocr is None or not ocr.is_available():
        raise FileProcessingException("ocr_required_unavailable", f"{kind.upper()} содержит изображения, OCR недоступен — содержимое не проверить.")
    ocr.assert_within_limit(len(images))
    paths = []
    for index, image in enumerate(images):
        data = package.read(image)
        if data is None:
            continue
        paths.append(f"{work_dir}/{kind}-image-{index}.{_ext(image).lower()}")
        with open(paths[-1], "wb") as fh:
            fh.write(data)
    texts, failed = ocr.recognize_many(paths)
    if failed and not (php_trim(text) or any(texts)):
        raise FileProcessingException("ocr_failed", "Ни одно изображение документа не распознано.")
    notes = [f"[Не удалось распознать изображений в документе: {failed}]"] if failed else []
    return ExtractionResult(TextNormalizer.clean("\n\n".join(x for x in [text, *texts, *notes] if x)), True, None, len(paths) - failed)


class OoxmlExtractor:
    """DOCX (основной документ, колонтитулы, сноски, примечания) и PPTX (слайды и заметки): абзацы и таблицы; изображения — через OCR."""

    def __init__(self, settings: FileProcessingSettings, ocr: OcrEngine):
        self.settings = settings
        self.ocr = ocr

    def extensions(self) -> list[str]:
        return ["docx", "pptx", "docm", "dotx", "pptm", "ppsx"]      # по содержимому это те же DOCX и PPTX (actual_extension)

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith(b"PK\x03\x04")

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        ext = _ext(path)
        text = TextNormalizer.clean(read_isolated(ext, path, max(5, php_int(self.settings.get("tool_timeout")))))
        package = ZipPackage(path)
        try:
            folder = {"docx": "word", "pptx": "ppt"}[ext]
            images = [n for n in package.names() if re.fullmatch(folder + r"/media/[^/]+\.(?:png|jpe?g|tiff?|bmp)", n, re.I)]
            if ext == "pptx" and text:
                # в презентациях много фонов и значков: распознаются крупные картинки в пределах лимита, остальные текст не блокируют
                images = [n for n in images if package.zip.getinfo(n).file_size >= 30_000][:max(1, php_int(self.settings.get("ocr_max_pages")))]
                if not self.ocr.is_available():
                    images = []
            return _ocr_images(package, self.ocr, images, text, work_dir, ext)
        finally:
            package.close()


class OdtExtractor:
    """ODT: content.xml (сноски text:note и примечания office:annotation — внутри абзацев) и styles.xml (колонтитулы);
    изображения — через OCR, как DOCX."""

    def __init__(self, ocr: OcrEngine | None = None):
        self.ocr = ocr

    def extensions(self) -> list[str]:
        return ["odt", "odp"]

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith(b"PK\x03\x04") and re.search(rb"application/vnd\.oasis\.opendocument\.(?:text|presentation)", head) is not None

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        package = ZipPackage(path)
        try:
            if not package.has("content.xml"):
                raise FileProcessingException("extraction_failed", "В архиве нет content.xml.")
            sections = []
            for part in ("content.xml", "styles.xml"):
                root = package.xml(part) if package.has(part) else None
                if root is not None:
                    text = self._paragraphs_text(root)
                    if php_trim(text) != "":
                        sections.append(text)
            text = TextNormalizer.clean("\n\n".join(sections))
            images = [n for n in package.names() if re.fullmatch(r"Pictures/[^/]+\.(?:png|jpe?g|tiff?|bmp)", n, re.I)]
            return _ocr_images(package, self.ocr, images, text, work_dir, _ext(path))
        finally:
            package.close()

    @classmethod
    def _paragraphs_text(cls, root: ET.Element) -> str:
        p_tag, h_tag = f"{{{NS_TEXT}}}p", f"{{{NS_TEXT}}}h"
        lines: list[str] = []

        def walk(el: ET.Element, inside_p: bool) -> None:
            # //text:p[not(ancestor::text:p)] | //text:h[not(ancestor::text:p)] в порядке документа
            if el.tag in (p_tag, h_tag) and not inside_p:
                lines.append(cls._node_text(el))
            for child in el:
                walk(child, inside_p or el.tag == p_tag)

        walk(root, False)
        return "\n".join(lines)

    @classmethod
    def _node_text(cls, node: ET.Element) -> str:
        out = node.text or ""
        for child in node:
            name = _local(child)
            if name == "tab":
                out += "\t"
            elif name == "line-break":
                out += "\n"
            elif name == "s":
                out += " " * max(1, php_int(child.get(f"{{{NS_TEXT}}}c", "")))
            elif name in ("p", "h"):
                out += "\n" + cls._node_text(child)
            elif name in ("annotation", "note"):
                out += cls._node_text(child) + "\n"
            else:
                out += cls._node_text(child)
            out += child.tail or ""
        return out


class XlsxExtractor:
    """Запасной разбор XLSX для пакетов, которые не принимает calamine (TableExtractor): листы в порядке книги, строки — переводом строки, ячейки — табуляцией с сохранением позиций столбцов.
    Формулы не вычисляются: берётся сохранённое значение."""

    MAX_COLUMNS = 16384

    def extensions(self) -> list[str]:
        return ["xlsx"]

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith(b"PK\x03\x04")

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        package = ZipPackage(path)
        try:
            if not package.has("xl/workbook.xml"):
                raise FileProcessingException("extraction_failed", "В архиве нет xl/workbook.xml.")
            shared = self._shared_strings(package)
            blocks = []
            for name, sheet_path in self._sheets(package).items():
                root = package.xml(sheet_path)
                if root is None:
                    continue
                rows = self._sheet_rows(root, shared)
                if rows:
                    blocks.append("Лист: " + name + "\n" + "\n".join(rows))
            return ExtractionResult(TextNormalizer.clean("\n\n".join(blocks)), False, len(blocks))
        finally:
            package.close()

    @staticmethod
    def _shared_strings(package: ZipPackage) -> list[str]:
        root = package.xml("xl/sharedStrings.xml")
        if root is None:
            return []
        t_tag, rph_tag = f"{{{NS_X}}}t", f"{{{NS_X}}}rPh"

        def collect(el: ET.Element) -> str:   # .//x:t[not(ancestor::x:rPh)]
            out = ""
            for child in el:
                if child.tag == rph_tag:
                    continue
                out += _text(child) if child.tag == t_tag else collect(child)
            return out

        return [collect(si) for si in root.iter(f"{{{NS_X}}}si")]

    @staticmethod
    def _sheets(package: ZipPackage) -> dict[str, str]:
        targets: dict[str, str] = {}
        rels = package.xml("xl/_rels/workbook.xml.rels")
        if rels is not None:
            for rel in rels.iter(f"{{{NS_PKG_REL}}}Relationship"):
                target = rel.get("Target", "")
                targets[rel.get("Id", "")] = target.lstrip("/") if target.startswith("/") else "xl/" + target
        result: dict[str, str] = {}
        workbook = package.xml("xl/workbook.xml")
        if workbook is not None:
            for sheets in workbook.iter(f"{{{NS_X}}}sheets"):
                for sheet in sheets.findall(f"{{{NS_X}}}sheet"):
                    rid = sheet.get(f"{{{NS_REL}}}id", "")
                    if rid in targets and re.fullmatch(r"xl/worksheets/[^/]+\.xml", targets[rid]):
                        result[sheet.get("name", "")] = targets[rid]
        if not result:
            # Нестандартный пакет без связей — листы по именам файлов.
            names = [n for n in package.names() if re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", n)]
            names.sort(key=lambda n: int(re.search(r"[0-9]+", n.rsplit("/", 1)[-1]).group()))
            for i, name in enumerate(names):
                result[f"Лист{i + 1}"] = name
        return result

    @classmethod
    def _sheet_rows(cls, root: ET.Element, shared: list[str]) -> list[str]:
        rows = []
        for sheet_data in root.iter(f"{{{NS_X}}}sheetData"):
            for row in sheet_data.findall(f"{{{NS_X}}}row"):
                cells: dict[int, str] = {}
                next_column = 0
                for cell in row.findall(f"{{{NS_X}}}c"):
                    column = cls._column_index(cell.get("r", ""))
                    if column is None or column < next_column:
                        column = next_column
                    if column >= cls.MAX_COLUMNS:
                        break
                    cells[column] = cls._cell_value(cell, shared)
                    next_column = column + 1
                cells = {k: v for k, v in cells.items() if v != ""}
                if not cells:
                    continue
                rows.append("\t".join(cells.get(i, "").replace("\t", " ").replace("\n", " ") for i in range(max(cells) + 1)))
        return rows

    @staticmethod
    def _cell_value(cell: ET.Element, shared: list[str]) -> str:
        cell_type = cell.get("t", "")
        if cell_type == "inlineStr":
            return "".join(_text(t) for is_ in cell.findall(f"{{{NS_X}}}is") for t in is_.iter(f"{{{NS_X}}}t") if t is not is_)
        v = cell.find(f"{{{NS_X}}}v")
        raw = _text(v) if v is not None else ""
        if cell_type == "s":
            i = php_int(raw)
            return shared[i] if 0 <= i < len(shared) else ""
        if cell_type == "b":
            return "TRUE" if raw == "1" else "FALSE"
        return raw

    @staticmethod
    def _column_index(reference: str) -> int | None:
        m = re.fullmatch(r"([A-Z]{1,3})[0-9]+", reference)
        if not m:
            return None
        index = 0
        for char in m.group(1):
            index = index * 26 + (ord(char) - 64)
        return index - 1


class PdfExtractor:
    """PDF: текстовый слой через pdftotext. OCR (pdftoppm + tesseract) — для страниц без текста или с нечитаемым слоем (шрифт без таблицы
    символов) и для страниц, где рядом с текстом крупное изображение: таблица или печать картинкой иначе молча потерялись бы.
    Есть сканы, а OCR недоступен — документ блокируется (fail closed), частичный текст не отправляется."""

    SCANNED_PAGE_THRESHOLD = 20   # меньше непробельных символов — страница считается сканом
    IMAGE_SQ_INCHES = 3.0         # меньше — логотип, подпись, значок
    PAGE_SQ_INCHES = 80.0         # изображение почти во весь лист A4
    PAGE_PIXELS = 2600            # ~220 dpi для A4

    def __init__(self, settings: FileProcessingSettings, ocr: OcrEngine):
        self.settings = settings
        self.ocr = ocr

    def extensions(self) -> list[str]:
        return ["pdf"]

    def matches_signature(self, head: bytes) -> bool:
        return b"%PDF-" in head[:1024]

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        pdftotext = self.settings.get("pdftotext_path")
        if not ProcessRunner.is_executable(pdftotext):
            raise FileProcessingException("tool_unavailable", "pdftotext не найден: " + pdftotext)
        timeout = max(5, php_int(self.settings.get("tool_timeout")))
        result = ProcessRunner.run([pdftotext, "-layout", "-enc", "UTF-8", path, "-"], timeout)
        if result["exit"] != 0:
            code = "encrypted" if "password" in result["stderr"].lower() else "extraction_failed"
            raise FileProcessingException(code, f"pdftotext exit={result['exit']}: {result['stderr']}")
        pages = TextNormalizer.to_utf8_raw(result["stdout"]).split("\f")
        if len(pages) > 1 and php_trim(pages[-1]) == "":
            pages.pop()
        pages = ["" if self._unreadable(page) else page for page in pages]
        scanned = [i for i, page in enumerate(pages) if TextNormalizer.meaningful_length(page) < self.SCANNED_PAGE_THRESHOLD]
        limit = max(1, php_int(self.settings.get("ocr_max_pages")))
        pdftoppm = self.settings.get("pdftoppm_path")
        ready = self.ocr.is_available() and ProcessRunner.is_executable(pdftoppm)
        if scanned and not ready:
            raise FileProcessingException("ocr_required_unavailable", "PDF содержит страницы без текста, OCR недоступен.")
        if len(scanned) > limit:
            raise FileProcessingException("ocr_limit", f"Слишком много страниц для OCR: {len(scanned)}")
        mixed = [i for i in self._illustrated(path, pages, timeout) if i not in set(scanned)]
        taken = mixed[:limit - len(scanned)] if ready else []

        def recognize(index: int) -> str | None:
            number = str(index + 1)
            prefix = f"{work_dir}/pdf-page-{number}"
            # длинная сторона PAGE_PIXELS — чертёж A0 не превращается в картинку на сотни мегабайт; PGM, а не PNG: сжатие занимало треть времени
            render = ProcessRunner.run([pdftoppm, "-scale-to", str(self.PAGE_PIXELS), "-gray", "-f", number, "-l", number, "-singlefile", path, prefix], timeout)
            try:
                if render["exit"] != 0 or not os.path.isfile(prefix + ".pgm"):
                    raise FileProcessingException("ocr_failed", f"pdftoppm exit={render['exit']} для страницы {number}")
                return self.ocr.recognize(prefix + ".pgm")
            except FileProcessingException:
                if index in taken:
                    return None
                raise
            finally:
                if os.path.exists(prefix + ".pgm"):
                    os.unlink(prefix + ".pgm")

        todo = sorted([*scanned, *taken])
        skipped = len(mixed) - len(taken)
        for index, text in zip(todo, self.ocr.parallel(recognize, todo)):
            if text is None:
                skipped += 1
            else:       # слой сохраняется, OCR добавляет только то, чего в нём нет
                pages[index] = php_trim(pages[index] + "\n" + self._new_lines(pages[index], text))
        if skipped:
            pages.append(f"[Страниц с изображениями, текст на которых не распознан: {skipped}]")
            return ExtractionResult(TextNormalizer.clean("\n\n".join(pages)), bool(todo), len(pages) - 1, len(todo))
        return ExtractionResult(TextNormalizer.clean("\n\n".join(pages)), bool(todo), len(pages), len(todo))

    @staticmethod
    def _unreadable(page: str) -> bool:
        """Слой есть, но это не текст: символы из частной области Unicode или кириллица, выданная латиницей с диакритикой («Äîãîâîð»)."""
        letters = [c for c in page if not c.isspace()]
        broken = sum(c == "\ufffd" or "\ue000" <= c <= "\uf8ff" or c < " " for c in letters)
        accented = sum("\xc0" <= c <= "\xff" for c in letters)
        return broken > len(letters) * 0.2 or accented > len(letters) * 0.4

    def _illustrated(self, path: str, pages: list[str], timeout: int) -> list[int]:
        """Страницы, где часть содержимого, вероятно, не попала в слой: крупные изображения или почти нет букв (шрифт без таблицы символов)."""
        found = {i for i, page in enumerate(pages) if sum(map(str.isalpha, page)) < TextNormalizer.meaningful_length(page) * 0.2}
        tool = self.settings.get("pdfimages_path")
        result = ProcessRunner.run([tool, "-list", path], timeout) if ProcessRunner.is_executable(tool) else {"exit": 1}
        if result["exit"] == 0:
            rows = [r for r in (line.split() for line in result["stdout"].decode("utf-8", "replace").splitlines()[2:])
                    if len(r) >= 14 and r[2] in ("image", "stencil") and r[0].isdigit() and r[12].isdigit() and r[13].isdigit()]
            uses = Counter(r[10] for r in rows)
            area: Counter = Counter()
            for r in rows:
                if uses[r[10]] <= 3 and int(r[12]) and int(r[13]):       # повторяется на многих страницах — фон или бланк
                    area[int(r[0]) - 1] += int(r[3]) / int(r[12]) * int(r[4]) / int(r[13])
            # скан во весь лист, который сканер уже распознал (полный русский слой), второй раз не распознаётся; штамп подписи поверх скана короче
            found |= {i for i, inches in area.items() if inches >= self.IMAGE_SQ_INCHES and i < len(pages)
                      and not (inches >= self.PAGE_SQ_INCHES and len(re.findall(r"[а-яё]", pages[i], re.I)) >= 1000)}
        return sorted(found)

    @staticmethod
    def _new_lines(native: str, scanned: str) -> str:
        """Строки OCR, которых нет в текстовом слое: сравнение по словам, потому что OCR повторяет слой с мелкими отличиями."""
        known = set(re.findall(r"\w{3,}", native.casefold()))
        lines = []
        for line in scanned.split("\n"):
            words = re.findall(r"\w{3,}", line.casefold())
            if not known or words and sum(w in known for w in words) < len(words) * 0.6:
                lines.append(line)
        return "\n".join(lines)


class DocExtractor:
    """Старый формат Word (.doc, Word 97–2003): текст через antiword (таблицы ровнее), при его отказе — catdoc. Встроенные картинки
    не распознаются — как и колонтитулы."""

    def __init__(self, settings: FileProcessingSettings):
        self.settings = settings

    def extensions(self) -> list[str]:
        return ["doc"]

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith(OLE)

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        timeout = max(5, php_int(self.settings.get("tool_timeout")))
        antiword, catdoc = self.settings.get("antiword_path"), self.settings.get("catdoc_path")
        error = FileProcessingException("tool_unavailable", "catdoc не найден: " + catdoc)
        for command in ([antiword, "-m", "UTF-8.txt", "-w", "0", path], [catdoc, "-d", "utf-8", "-w", path]):
            if not ProcessRunner.is_executable(command[0]):
                continue
            result = ProcessRunner.run(command, timeout)
            text = TextNormalizer.clean(TextNormalizer.to_utf8_raw(result["stdout"])).replace("[pic]", "")
            if result["exit"] == 0 and text.strip():
                return ExtractionResult(text, False, 1, 0)
            locked = re.search(r"encrypt|password", result["stderr"], re.I)
            error = FileProcessingException("encrypted" if locked else "extraction_failed", f"{command[0]} exit={result['exit']}")
        raise error


class PptExtractor:
    """Старый формат PowerPoint (.ppt): текст слайдов и заметок — записи TextCharsAtom и TextBytesAtom потока документа; картинки не
    распознаются."""

    def extensions(self) -> list[str]:
        return ["ppt"]

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith(OLE)

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        import olefile

        try:
            with olefile.OleFileIO(path) as ole:
                data = ole.openstream("PowerPoint Document").read()
        except Exception as e:  # noqa: BLE001 — файл повреждён: olefile сообщает об этом по-разному
            raise FileProcessingException("extraction_failed", f"PPT: {type(e).__name__}") from None
        texts, position = [], 0
        while position + 8 <= len(data):
            flags, kind, size = struct.unpack_from("<HHI", data, position)
            position += 8
            if flags & 0xF == 0xF and kind != 0x03F8:      # контейнер: его записи идут следом; образец слайда («Click to edit…») пропускается
                continue
            if kind in (0x0FA0, 0x0FA8):
                texts.append(data[position:position + size].decode("utf-16-le" if kind == 0x0FA0 else "cp1252", "replace").replace("\x0b", "\n"))
            position += size
        return ExtractionResult("\n\n".join(texts))


class MailExtractor:
    """Письма Outlook (.msg) и .eml: тема, адресаты, текст и вложения поддерживаемых форматов — каждое обычным путём своего формата."""

    MAX_ATTACHMENTS = 64
    IMAGES = ("png", "jpg", "jpeg", "gif", "bmp", "webp", "tif", "tiff")
    HEADERS = (("0037", "Тема"), ("0C1A", "От"), ("0E04", "Кому"), ("0E03", "Копия"))

    def __init__(self, processor):
        self.processor = processor

    def extensions(self) -> list[str]:
        return ["msg", "eml"]

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith(OLE) or _is_text(head)

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        with open(path, "rb") as fh:
            raw = fh.read()
        try:
            headers, body, html, files = self._msg(raw) if _ext(path) == "msg" else self._eml(raw)
        except Exception as e:  # noqa: BLE001 — разборщики писем сообщают об ошибках по-разному; в текст ошибки значения не попадают
            raise FileProcessingException("extraction_failed", f"Письмо: {type(e).__name__}") from None
        if not body.strip() and html:
            try:
                body = self._part("html", html, work_dir).text
            except FileProcessingException as e:
                body = "" if e.error_code == "empty_content" else "[Текст письма не прочитан]"
        parts = [f"{title}: {value}" for title, value in headers if value.strip()]
        parts = ["\n".join(parts), body]
        ocr_pages = 0
        # пределы — на письмо целиком: вложений много, а запрос один
        settings = self.processor.settings
        deadline = time.monotonic() + 2 * max(5, php_int(settings.get("tool_timeout")))
        max_pages = max(1, php_int(settings.get("ocr_max_pages")))
        for number, (name, data, inline) in enumerate(files[:self.MAX_ATTACHMENTS], 1):
            ext = _ext(name).lower()
            try:
                if time.monotonic() > deadline or ocr_pages >= max_pages and ext in ("pdf", *self.IMAGES):
                    raise FileProcessingException("ocr_limit", "Предел обработки письма.")
                result = self._part(ext, data, work_dir)
            except FileProcessingException as e:
                if not (inline and ext in self.IMAGES):      # картинка подписи без текста — не потеря
                    parts.append(f"[Вложение {number} ({ext or 'без расширения'}) не прочитано: {e.user_message().split('.')[0].split(' — ')[0]}]")
                continue
            ocr_pages += result.ocr_pages
            parts.append(f"Вложение {number} ({ext}):\n{result.text}")
        if len(files) > self.MAX_ATTACHMENTS:
            parts.append(f"[Вложений в письме: {len(files)}, прочитаны первые {self.MAX_ATTACHMENTS}]")
        return ExtractionResult(TextNormalizer.clean("\n\n".join(p for p in parts if p.strip())), ocr_pages > 0, None, ocr_pages)

    def _part(self, ext: str, data: bytes, work_dir: str) -> ExtractionResult:
        """Вложение — таким же путём, как отдельный файл: проверка содержимого, извлечение, пределы."""
        folder = tempfile.mkdtemp(dir=work_dir)
        try:
            path = f"{folder}/input.{re.sub(r'[^a-z0-9]', '', ext)[:10] or 'bin'}"
            with open(path, "wb") as fh:
                fh.write(data)
            path, ext = self.processor.checked(path, ext)
            if ext in self.extensions():        # по содержимому, а не по имени: иначе письма вкладывались бы друг в друга без конца
                raise FileProcessingException("unsupported_type", "Вложенное письмо.")
            return self.processor.extract_text(path, ext, folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _msg(self, raw: bytes):
        import olefile

        with olefile.OleFileIO(io.BytesIO(raw)) as mail:
            def binary(folder: list[str], prop: str) -> bytes:
                name = [*folder, "__substg1.0_" + prop]
                return mail.openstream(name).read() if mail.exists(name) else b""

            def string(folder: list[str], prop: str) -> str:
                wide = binary(folder, prop + "001F")
                return (wide.decode("utf-16-le", "replace") if wide else TextNormalizer.to_utf8_raw(binary(folder, prop + "001E"))).rstrip("\0")

            if not mail.exists("__properties_version1.0"):
                raise ValueError("msg")
            headers = [(title, string([], prop)) for prop, title in self.HEADERS]
            folders = sorted(p for p in mail.listdir(streams=False, storages=True) if len(p) == 1 and p[0].startswith("__attach_version1.0_#"))
            files = [(string(f, "3707") or string(f, "3704"), binary(f, "37010102"), bool(string(f, "3712"))) for f in folders[:self.MAX_ATTACHMENTS]]
            if sum(len(data) for _, data, _ in files) > len(raw):
                raise ValueError("msg")          # потоки ссылаются на одни и те же секторы — файл собран, чтобы занять память
            files += [("", b"", False)] * (len(folders) - len(files))
            return headers, string([], "1000"), binary([], "10130102") or string([], "1013").encode(), files

    @staticmethod
    def _eml(raw: bytes):
        from email import message_from_bytes, policy

        mail = message_from_bytes(raw, policy=policy.default)
        headers = [(title, str(mail[name] or "")) for name, title in (("Subject", "Тема"), ("From", "От"), ("To", "Кому"), ("Cc", "Копия"))]
        plain, html = mail.get_body(("plain",)), mail.get_body(("html",))

        def text(part) -> str:
            try:
                return part.get_content()
            except LookupError:                  # неизвестное имя кодировки («cp-1251», «unknown-8bit»)
                return TextNormalizer.to_utf8_raw(part.get_payload(decode=True) or b"")

        def leaves(part, alternative: bool = False):
            if part.is_multipart() and part.get_content_maintype() != "message":
                for sub in part.get_payload():
                    yield from leaves(sub, alternative or part.get_content_subtype() == "alternative")
            elif part is not plain and part is not html:
                yield part, alternative

        body, files = text(plain) if plain else "", []
        for part, alternative in leaves(mail):
            name = part.get_filename() or ""
            if name or part.get_content_maintype() != "text":
                if part.get_content_maintype() == "message":
                    name = "letter.eml"
                elif not _ext(name):
                    name += "." + part.get_content_subtype()
                files.append((name, part.get_payload(decode=True) or b"", part.get_content_disposition() == "inline"))
            elif not alternative and part.get_content_subtype() == "plain":
                body += "\n\n" + text(part)       # текст после вложения (Apple Mail)
        return headers, body, text(html).encode() if html else b"", files


class ImageOcrExtractor:
    """Изображения (фото/скан документа) — только локальный OCR; во внешний API изображение не передаётся."""

    def __init__(self, ocr: OcrEngine):
        self.ocr = ocr

    def extensions(self) -> list[str]:
        return ["png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp", "gif"]

    def matches_signature(self, head: bytes) -> bool:
        return head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"II*\0", b"MM\0*", b"BM", b"GIF8")) or head[:4] == b"RIFF" and head[8:12] == b"WEBP"

    def extract(self, path: str, work_dir: str) -> ExtractionResult:
        pages = _tiff_pages(path)
        self.ocr.assert_within_limit(pages)
        texts = self.ocr.parallel(lambda page: self.ocr.recognize(path, page if pages > 1 else None), list(range(pages)))
        return ExtractionResult("\n\n".join(texts), True, pages, pages)


def _tiff_pages(path: str) -> int:
    """Страниц в TIFF (цепочка каталогов IFD); у остальных форматов и у BigTIFF — одна."""
    with open(path, "rb") as fh:
        head = fh.read(8)
        order = {b"II*\0": "<", b"MM\0*": ">"}.get(head[:4])
        if order is None:
            return 1
        offset, seen = struct.unpack(order + "I", head[4:])[0], set()
        while offset and offset not in seen:
            seen.add(offset)
            fh.seek(offset)
            count = fh.read(2)
            if len(count) < 2:
                break
            fh.seek(offset + 2 + 12 * struct.unpack(order + "H", count)[0])
            following = fh.read(4)
            offset = struct.unpack(order + "I", following)[0] if len(following) == 4 else 0
    return max(1, len(seen))
