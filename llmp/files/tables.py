"""Таблицы и офисные форматы → текст: CSV/TSV, XLS/XLSX/XLSM/XLSB/ODS, XML Spreadsheet 2003, HTML, DOCX (абзацы и таблицы), PPTX, RTF.

Перенос app/privacy/files.py проекта IS Manager. Строка таблицы — строка текста, ячейки — через табуляцию. Значения столбцов «Пароль», «PIN»,
«Токен» скрываются уже здесь: после извлечения у короткого кода в ячейке не остаётся подписи, по которой его узнал бы сервис обезличивания.

Разбор идёт в отдельном процессе с пределами памяти и времени (`read_isolated`): повреждённый или вредоносный файл завершает его, а не приложение."""

from __future__ import annotations

import csv
import datetime
import io
import json
import re
import resource
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from html.parser import HTMLParser
from itertools import islice

from defusedxml.ElementTree import fromstring as safe_fromstring

from .base import FileProcessingException, ProcessRunner, TextNormalizer

MASK = "[секрет удалён]"
MEMORY_LIMIT = 1024 ** 3
MAX_CELLS = 4_000_000
MAX_HTML_CELLS = 500_000
MAX_COLUMNS = 16384
SS = "{urn:schemas-microsoft-com:office:spreadsheet}"

_SECRET_HEADER = re.compile(
    r"парол[ьяией]|токен|секрет(?!ар)|^пин$|пинкод|одноразовыйкод|кодподтверждения|апиключ|ключapi|ключдоступа|ключавторизации|ключаутентификации|"
    r"password|passwd|passphrase|accesstoken|authtoken|refreshtoken|token|secret(?!ar)|apikey|apiключ|accesskey|privatekey|securitycode|"
    r"verificationcode|otp$|pincode|pinкод|кодpin|коддоступа|резервныйкод|код2fa|кодmfa|кодotp|^pin$|^pwd$|^pass$|^credentials?$|^cvv2?$|^cvc2?$|"
    r"^mfacode$|^2facode$")
# «Израсходовано токенов», «Срок действия пароля», «Пароль изменён» — сведения о секрете, а не он сам
_ABOUT_SECRET = re.compile(r"(?i)колич|числ|кол-во|расход|лимит|срок|дат[аы]|длин|измен|смен|политик|статус|count|used|usage|limit|date|expir|length|policy|status|per |"
                           r"токенов|(?<!api )(?<!access )(?<!auth )(?<!refresh )\btokens\b")
_QUALIFIED = re.compile(r"(?i)^(?:новый|старый|временный|служебный|резервный|new|old|temporary|vpn|smtp|ldap|db)[ _-]")
_CAPTIONS = frozenset({"заявка", "номер", "фио", "логин", "пользователь", "описание", "комментарий", "почта",
                       "ticket", "id", "login", "user", "username", "email", "status", "subject"})
# таблица свойств: имя параметра в одном столбце, значение — в другом («Параметр | Значение», строка «Пароль | …»)
_NAME_COLUMN = re.compile(r"(?:data )?(?:type|category|kind|field)|key|name|field name|(?:property|parameter|attribute)(?: name)?|"
                          r"тип(?: данных)?|категория(?: данных)?|ключ|поле|параметр|свойство|атрибут|"
                          r"(?:имя|название|наименование)(?: поля| параметра| свойства| атрибута)?")
_VALUE_COLUMN = re.compile(r"(?:[a-zа-яё]+ ){0,3}(?:value|значение)")


def _is_secret_header(value: str, whole_row_is_header: bool) -> bool:
    """Короткая подпись столбца, а не текст заявки, где пароль упомянут."""
    if len(value) > 60 or _ABOUT_SECRET.search(value):
        return False
    words = "".join(c for c in value.casefold() if c.isalnum())
    rx = _SECRET_HEADER.search if whole_row_is_header or _QUALIFIED.match(value.strip()) else _SECRET_HEADER.fullmatch
    return bool(rx(words))


def mask_values(text: str, values: set[str]) -> str:
    """Значения из секретных столбцов — и в остальном тексте файла. Поиск по префиксам: тысячи значений не замедляют разбор."""
    values = {v for v in values if len(v) >= 4}
    if not values:
        return text
    size = min(4, min(map(len, values)))
    buckets: dict[str, list[str]] = {}
    for v in sorted(values, key=len, reverse=True):
        buckets.setdefault(v[:size], []).append(v)
    out, pos = [], 0
    for m in re.finditer(r"(?<!\w)\S", text):
        start = m.start()
        if start < pos:
            continue
        for v in buckets.get(text[start:start + size], ()):
            end = start + len(v)
            if text.startswith(v, start) and not (end < len(text) and (text[end].isalnum() or text[end] == "_")):
                out += [text[pos:start], MASK]
                pos = end
                break
    out.append(text[pos:])
    return "".join(out)


class Output:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.secrets: set[str] = set()

    def text(self) -> str:
        return mask_values("\n".join(self.lines), self.secrets)


class Table:
    def __init__(self, out: Output):
        self.out = out
        self.secrets: set[int] = set()
        self.started = False
        self.names: set[int] = set()
        self.values: set[int] = set()

    def row(self, cells, merged: dict[int, int] | None = None) -> None:
        cells = ["" if v is None else str(v) for v in cells]
        labels = [re.sub(r"[ _-]+", " ", v.strip().casefold()) for v in cells]
        names = {i for i, v in enumerate(labels) if _NAME_COLUMN.fullmatch(v)}
        values = {i for i, v in enumerate(labels) if _VALUE_COLUMN.fullmatch(v)}
        schema = bool(names and values)
        if schema:
            self.names, self.values = names, values
        header_row = not self.started or bool(set(labels) & _CAPTIONS)
        secret_row = any(_is_secret_header(cells[i], True) for i in self.names if i < len(cells)) and not schema
        line = []
        for i, value in enumerate(cells):
            flat = re.sub(r"\r\n|[\r\n\t]", " ", value)
            if i in self.secrets or secret_row and i in self.values:
                if value.strip() and value.strip() != MASK:
                    self.out.secrets.update((value.strip(), flat.strip()))
                    flat = MASK
            elif (schema or not self.values) and _is_secret_header(value, header_row):
                self.secrets.update(range(i, (merged or {}).get(i, i) + 1))
            line.append(flat)
        if any(line):
            self.started = True
            self.out.lines.append("\t".join(line).rstrip("\t"))


# ---- CSV ----
_SEPARATORS = ";,\t|"
_SEP_HINT = re.compile(r'(?i)\s*("?)sep *= *([,;\t|^:])\1 *(?:\r\n|[\r\n]|\Z)')


def _separator(sample: str) -> str:
    def score(delimiter: str):
        widths: Counter = Counter()
        captions = 0
        try:
            for row in islice(csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter), 48):
                if len(row) > 1 and any(f.strip() for f in row):
                    widths[len(row)] += 1
                    captions = max(captions, sum(f.strip().casefold() in _CAPTIONS or _is_secret_header(f, False) for f in row))
        except csv.Error:
            pass
        return captions, max(widths.values(), default=0), max(widths, default=0)
    return max(_SEPARATORS, key=score)


def read_csv(raw: bytes, out: Output, ext: str) -> None:
    text = TextNormalizer.to_utf8_raw(raw)
    hint = _SEP_HINT.match(text[:256])
    if hint:
        delimiter, text = hint[2], text[hint.end():]
    else:
        delimiter = "\t" if ext == "tsv" else _separator(text[:65536])
    csv.field_size_limit(sys.maxsize)
    table = Table(out)
    for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, skipinitialspace=True):
        table.row(row)


# ---- HTML ----
class Html(HTMLParser):
    """Видимый текст страницы; таблицы — строками. Вложенная таблица (вёрстка писем) — текст внутри ячейки."""

    def __init__(self, out: Output):
        super().__init__()
        self.out = out
        self.table: Table | None = None
        self.depth = self.skip = self.col = self.total = 0
        self.head = False
        self.row: dict[int, str] | None = None
        self.cell: list[str] | None = None
        self.carry: dict[int, tuple[int, str]] = {}
        self.span = (1, 1)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self.head = True
        elif tag not in ("title", "meta", "link", "base", "script", "style", "noscript", "template"):
            self.head = False                                  # </head> необязателен: заголовок кончается на первом теге страницы
        if tag in ("script", "style", "template"):
            self.skip += 1
        if self.skip or self.head:
            return
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self._flush()
                self.table = Table(self.out)
        elif self.depth == 1 and tag == "tr":
            self._end_row()
            self.col = 0
            self.row = {c: v for c, (_, v) in self.carry.items()}
            self.carry = {c: (n - 1, v) for c, (n, v) in self.carry.items() if n > 1}
        elif self.depth == 1 and tag in ("td", "th"):
            self._end_cell()
            if self.row is None:
                self.row, self.col = {}, 0
            a = dict(attrs)
            self.span = tuple(min(1000, int(a.get(k) or 1)) if (a.get(k) or "1").isdigit() else 1 for k in ("colspan", "rowspan"))
            self.cell = []
        elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.handle_data("\n")

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "head":
            self.head = False
        elif tag in ("script", "style", "template"):
            self.skip = max(0, self.skip - 1)
        elif self.skip or self.head:
            return
        elif tag == "table" and self.depth:
            self.depth -= 1
            if self.depth == 0:
                self._end_row()
                self.table, self.carry = None, {}
        elif self.depth == 1 and tag in ("td", "th"):
            self._end_cell()
        elif self.depth == 1 and tag == "tr":
            self._end_row()

    def handle_data(self, data):
        if not self.skip and not self.head:
            (self.parts if self.cell is None else self.cell).append(data)

    def _end_cell(self):
        if self.cell is None:
            return
        value = re.sub(r"\s+", " ", "".join(self.cell)).strip()
        while self.col in self.row:
            self.col += 1
        col = self.col
        for c in range(col, col + max(1, self.span[0])):
            self.row[c] = value if c == col else ""
            if self.span[1] > 1:
                self.carry[c] = (self.span[1] - 1, self.row[c])
        self.cell = None

    def _end_row(self):
        self._end_cell()
        if self.row:
            self.total += max(self.row) + 1
            if self.total > MAX_HTML_CELLS:
                raise FileProcessingException("content_too_large", "Слишком большая таблица.")
            self.table.row([self.row.get(i, "") for i in range(max(self.row) + 1)])
        self.row = None

    def _flush(self):
        lines = (re.sub(r"[ \t\xa0]+", " ", x).strip() for x in "".join(self.parts).split("\n"))
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        if text:
            self.out.lines.append(text)
        self.parts = []

    def finish(self):
        self.close()
        self._end_row()
        self.cell = None
        self._flush()


def read_html(text: str, out: Output) -> None:
    parser = Html(out)
    parser.feed(text)
    parser.finish()


# ---- Excel и ODS ----
def _cell(value) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    if isinstance(value, datetime.datetime):
        return value.isoformat(" ", "minutes")
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


def read_workbook(path: str, out: Output) -> None:
    from python_calamine import CalamineWorkbook, SheetTypeEnum

    with CalamineWorkbook.from_path(path) as book:
        for meta in book.sheets_metadata:
            if meta.typ != SheetTypeEnum.WorkSheet:
                continue
            sheet = book.get_sheet_by_name(meta.name)
            if sheet.width * sheet.height > MAX_CELLS or not sheet.start:
                if sheet.start:
                    raise FileProcessingException("content_too_large", "Слишком большой диапазон ячеек.")
                continue
            before = len(out.lines)
            table, merged = Table(out), {}
            for (first, col), (_, end) in sheet.merged_cell_ranges or ():
                merged.setdefault(first - sheet.start[0], {})[col - sheet.start[1]] = end - sheet.start[1]
            for number, row in enumerate(sheet.iter_rows()):
                table.row([_cell(v) for v in row], merged.get(number))
            if len(out.lines) > before:
                out.lines.insert(before, ("\n" if before else "") + "Лист: " + meta.name)


def read_xls_text(raw: bytes, out: Output) -> None:
    """Файл .xls, который на самом деле XML Spreadsheet 2003, HTML-таблица или текст с разделителями — так выгружают многие программы."""
    text = TextNormalizer.to_utf8_raw(raw)
    if SS[1:-1] not in text[:32768]:
        if re.search(r"<(?:html|table)(?:\s|>)", text[:16384], re.I):
            return read_html(text, out)
        return read_csv(raw, out, "csv")
    for sheet in safe_fromstring(raw, forbid_dtd=True).iter(SS + "Worksheet"):
        table = Table(out)
        out.lines.append("Лист: " + sheet.get(SS + "Name", ""))
        for row in sheet.iter(SS + "Row"):
            cells: list[str] = []
            for c in row.findall(SS + "Cell"):
                col = min(MAX_COLUMNS, int(c.get(SS + "Index", len(cells) + 1)))
                cells += [""] * (col - len(cells) - 1)
                data = c.find(SS + "Data")
                cells += ["".join(data.itertext()) if data is not None else ""] + [""] * min(MAX_COLUMNS, int(c.get(SS + "MergeAcross", 0)))
            table.row(cells)


# ---- Word и PowerPoint ----
def _name(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _paragraph(el: ET.Element) -> str:
    out = ""
    for child in el:
        name = _name(child)
        if name == "t":
            out += child.text or ""
        elif name == "tab":
            out += "\t"
        elif name in ("br", "cr"):
            out += "\n"
        elif name == "p":                                  # абзац надписи внутри абзаца
            out += "\n" + _paragraph(child)
        elif name not in ("Fallback", "pPr", "rPr"):       # Fallback — второй экземпляр той же надписи для старых версий Word
            out += _paragraph(child)
    return out


def _children(el: ET.Element, tag: str):
    """Строки и ячейки, в том числе внутри элементов управления содержимым (w:sdt)."""
    for child in el:
        if _name(child) == tag:
            yield child
        elif _name(child) in ("sdt", "sdtContent"):
            yield from _children(child, tag)


def read_blocks(node: ET.Element, out: Output) -> None:
    """Абзацы и таблицы DOCX и PPTX в порядке документа (w:p/w:tbl и a:p/a:tbl устроены одинаково)."""
    name = _name(node)
    if name == "p":
        out.lines.append(_paragraph(node))
        return
    if name != "tbl":
        for child in node:
            if _name(child) != "Fallback":
                read_blocks(child, out)
        return
    table = Table(out)
    for tr in _children(node, "tr"):
        cells = list(_children(tr, "tc"))
        if len(cells) == 1:                                # рамка вокруг текста или листинг: строки сохраняются
            for child in cells[0]:
                read_blocks(child, out)
            continue
        values: list[str] = []
        merged = {}
        for cell in cells:
            local = Output()
            for child in cell:
                read_blocks(child, local)
            out.secrets |= local.secrets
            span = next((g for g in cell.iter() if _name(g) == "gridSpan"), None)
            width = next((int(v) for k, v in span.attrib.items() if k.endswith("val") and v.isdigit()), 1) if span is not None else int(cell.get("gridSpan") or 1)
            width = max(1, min(width, MAX_COLUMNS))
            if width > 1:
                merged[len(values)] = len(values) + width - 1
            values += ["\n".join(local.lines)] + [""] * (width - 1)
        table.row(values, merged)


def read_ooxml(path: str, out: Output, main: str, parts: str) -> None:
    from .extractors import ZipPackage

    package = ZipPackage(path)
    try:
        if not package.has(main):
            raise FileProcessingException("extraction_failed", "В архиве нет " + main)
        names = [n for n in package.names() if re.fullmatch(parts, n)]
        names.sort(key=lambda n: ("notesSlide" in n, int((re.findall(r"\d+", n) or ["0"])[-1])))
        for name in ([main] if main.startswith("word/") else []) + names:
            root = package.xml(name)
            if root is None:
                continue
            local = Output()
            read_blocks(root, local)
            out.secrets |= local.secrets
            if any(x.strip() for x in local.lines):
                number = re.fullmatch(r"ppt/\w+/(slide|notesSlide)(\d+)\.xml", name)
                title = [("Слайд " if number[1] == "slide" else "Заметки докладчика ") + number[2]] if number else []
                out.lines += ([""] if out.lines else []) + title + local.lines
    finally:
        package.close()


def read_rtf(raw: bytes) -> str:
    from striprtf.striprtf import rtf_to_text

    codepage = re.search(rb"\\ansicpg(\d{1,5})\b", raw[:4096])
    encoding = "cp" + codepage[1].decode() if codepage and codepage[1] != b"0" else "cp1251"
    return rtf_to_text(raw.decode(encoding, "replace"), encoding=encoding, errors="replace")


def read(ext: str, path: str, out: Output) -> None:
    if ext == "docx":
        return read_ooxml(path, out, "word/document.xml", r"word/(?:header[0-9]*|footer[0-9]*|footnotes|endnotes|comments)\.xml")
    if ext == "pptx":
        return read_ooxml(path, out, "ppt/presentation.xml", r"ppt/(?:slides/slide|notesSlides/notesSlide)[0-9]+\.xml")
    if ext in ("xlsx", "xlsm", "xlsb", "ods"):
        return read_workbook(path, out)
    with open(path, "rb") as fh:
        raw = fh.read()
    if ext == "xls":
        # BIFF: контейнер OLE2 или «голый» поток Excel 2–5
        if raw.startswith(b"\xd0\xcf\x11\xe0") or raw[:2] in (b"\x09\x00", b"\x09\x02", b"\x09\x04", b"\x09\x08"):
            return read_workbook(path, out)
        return read_xls_text(raw, out)
    if ext in ("csv", "tsv"):
        return read_csv(raw, out, ext)
    if ext in ("html", "htm"):
        return read_html(TextNormalizer.to_utf8_raw(raw), out)
    if ext == "rtf":
        out.lines.append(read_rtf(raw))
        return
    raise FileProcessingException("unsupported_type", ext)


def read_isolated(ext: str, path: str, timeout: int) -> str:
    from ..paths import ROOT

    # -m из каталога приложения: рабочий каталог вызывающего процесса может быть любым
    result = ProcessRunner.run([sys.executable, "-m", "llmp.files.tables", ext, path], timeout, 256 * 1024 * 1024, cwd=str(ROOT))
    if result["exit"] != 0:
        raise FileProcessingException("extraction_failed", f"Разбор {ext}: процесс завершён с кодом {result['exit']}.")
    answer = json.loads(result["stdout"])
    if "error" in answer:
        raise FileProcessingException(answer["error"], answer["message"])
    return answer["text"]


def main() -> int:
    ext, path = sys.argv[1:3]
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    out = Output()
    try:
        read(ext, path, out)
        answer = {"text": out.text()}
    except FileProcessingException as e:
        answer = {"error": e.error_code, "message": str(e)}
    except MemoryError:
        answer = {"error": "content_too_large", "message": "Превышен предел памяти разбора."}
    except Exception as e:  # noqa: BLE001 — сообщения библиотек могут содержать значения из файла, поэтому только тип
        answer = {"error": "extraction_failed", "message": f"{ext}: {type(e).__name__}"}
    sys.stdout.write(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
