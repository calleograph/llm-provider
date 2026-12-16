"""Перенос tests/LlmFileProcessorTest.php: локальное извлечение текста — форматы, проверка сигнатур, fail closed и
обязательное удаление временных файлов."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kit_anon import PNG, file_settings, make_zip
from llmp.files import FileProcessingException, FileProcessor

NS_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


class Env:
    def __init__(self, conn, tmp_path):
        self.tmp_root = tmp_path / "work"
        self.source_dir = tmp_path / "src"
        self.source_dir.mkdir()
        self.settings = file_settings(conn)
        # Инструменты заведомо отсутствуют — проверяем fail closed для сканов/PDF.
        self.settings.save({"pdftotext_path": "/nonexistent/pdftotext", "pdftoppm_path": "/nonexistent/pdftoppm",
                            "tesseract_path": "/nonexistent/tesseract", "antiword_path": "/nonexistent/antiword",
                            "catdoc_path": "/nonexistent/catdoc"})
        self.processor = FileProcessor.with_defaults(self.settings, str(self.tmp_root))

    def file(self, name: str, content: bytes | str) -> str:
        path = self.source_dir / name
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return str(path)

    def zip(self, name: str, entries: dict) -> str:
        return make_zip(self.source_dir / name, entries)

    def process(self, path: str):
        return self.processor.process(path, os.path.basename(path), os.path.getsize(path), False)

    def assert_no_temp_left(self):
        assert (os.listdir(self.tmp_root) if self.tmp_root.exists() else []) == [], "Временные файлы должны удаляться"


@pytest.fixture
def env(conn, tmp_path):
    return Env(conn, tmp_path)


def test_txt_in_windows1251_is_converted(env):
    """TXT в Windows-1251 перекодируется, CRLF нормализуется."""
    result = env.process(env.file("note.txt", "Служебная записка\r\nИванов".encode("cp1251")))
    assert result.text == "Служебная записка\nИванов"
    assert result.extension == "txt"
    env.assert_no_temp_left()


def test_csv(env):
    """CSV с BOM UTF-8: столбцы — через табуляцию, как у всех таблиц."""
    result = env.process(env.file("data.csv", b"\xef\xbb\xbf" + "ФИО;Сумма\nИванов;100\n".encode()))
    assert result.text == "ФИО\tСумма\nИванов\t100"


def test_docx_paragraphs_tables_and_headers(env):
    """DOCX: абзацы с табуляцией, таблицы и колонтитулы."""
    path = env.zip("doc.docx", {
        "[Content_Types].xml": '<?xml version="1.0"?><Types/>',
        "word/document.xml": f'<?xml version="1.0"?><w:document {NS_W}><w:body>'
        '<w:p><w:r><w:t>Приказ</w:t></w:r><w:r><w:tab/><w:t>№ 5</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Иванов</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        '</w:body></w:document>',
        "word/header1.xml": f'<?xml version="1.0"?><w:hdr {NS_W}><w:p><w:r><w:t>ООО Ромашка</w:t></w:r></w:p></w:hdr>',
    })
    result = env.process(path)
    assert "Приказ\t№ 5" in result.text
    assert "Иванов" in result.text
    assert "ООО Ромашка" in result.text
    env.assert_no_temp_left()


def test_docx_comments_are_checked_and_images_next_to_text_are_blocked_without_ocr(env):
    """Примечания DOCX — тоже содержимое; изображение рядом с текстом без OCR — блокировка."""
    path = env.zip("comments.docx", {
        "word/document.xml": f'<?xml version="1.0"?><w:document {NS_W}><w:body><w:p><w:r><w:t>Текст</w:t></w:r></w:p></w:body></w:document>',
        "word/comments.xml": f'<?xml version="1.0"?><w:comments {NS_W}><w:comment><w:p><w:r><w:t>Позвонить Сидорову</w:t></w:r></w:p></w:comment></w:comments>',
    })
    assert "Позвонить Сидорову" in env.process(path).text, "примечания — тоже содержимое"

    with_image = env.zip("mixed.docx", {
        "word/document.xml": f'<?xml version="1.0"?><w:document {NS_W}><w:body><w:p><w:r><w:t>Есть текст</w:t></w:r></w:p></w:body></w:document>',
        "word/media/image1.png": PNG,
    })
    with pytest.raises(FileProcessingException) as e:
        env.process(with_image)
    assert e.value.error_code == "ocr_required_unavailable"
    env.assert_no_temp_left()


def test_odt_text_notes_annotations_and_headers(env):
    """ODT: заголовки, пробелы text:s, сноски, примечания и колонтитулы styles.xml."""
    t = ('xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
         'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"')
    path = env.zip("doc.odt", {
        "mimetype": "application/vnd.oasis.opendocument.text",
        "content.xml": f'<?xml version="1.0"?><office:document-content {t}><office:body><office:text>'
        '<text:h>Договор</text:h><text:p>Исполнитель<text:s text:c="2"/>Петров<text:note><text:note-body><text:p>сноска: тел. 8 912 000-00-00</text:p></text:note-body></text:note></text:p>'
        '<text:p><office:annotation><text:p>уточнить у Козловой</text:p></office:annotation>Срок</text:p>'
        '</office:text></office:body></office:document-content>',
        "styles.xml": f'<?xml version="1.0"?><office:document-styles {t}><office:master-styles><style:master-page><style:header>'
        '<text:p>ООО Ромашка</text:p></style:header></style:master-page></office:master-styles></office:document-styles>',
    })
    text = env.process(path).text
    for part in ("Договор", "Исполнитель  Петров", "8 912 000-00-00", "уточнить у Козловой", "ООО Ромашка"):
        assert part in text
    env.assert_no_temp_left()


def test_docx_with_doctype_is_rejected(env):
    """XML с DOCTYPE/ENTITY (XXE) отклоняется."""
    path = env.zip("xxe.docx", {
        "word/document.xml": '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><w:document>&e;</w:document>',
    })
    with pytest.raises(FileProcessingException):
        env.process(path)


def test_docx_with_more_images_than_the_ocr_limit_is_refused_before_ocr(env):
    """Предел ocr_max_pages действует и для картинок DOCX (нужен настоящий tesseract)."""
    if not os.access("/usr/bin/tesseract", os.X_OK):
        pytest.skip("нет tesseract")
    env.settings.save({"tesseract_path": "/usr/bin/tesseract", "ocr_enabled": "1", "ocr_max_pages": "2"})
    env.processor = FileProcessor.with_defaults(env.settings, str(env.tmp_root))
    path = env.zip("many.docx", {
        "word/document.xml": f'<?xml version="1.0"?><w:document {NS_W}><w:body><w:p/></w:body></w:document>',
        "word/media/a.png": PNG, "word/media/b.png": PNG, "word/media/c.png": PNG,
    })
    with pytest.raises(FileProcessingException) as e:
        env.process(path)
    assert e.value.error_code == "ocr_limit", "предел ocr_max_pages действует и для картинок DOCX"
    env.assert_no_temp_left()


def test_docx_ocr_limit_without_real_tesseract(env, tmp_path):
    """Тот же предел без настоящего tesseract: исполняемая заглушка, отказ — до запуска OCR."""
    stub = tmp_path / "bin" / "tesseract"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o700)
    env.settings.save({"tesseract_path": str(stub), "ocr_enabled": "1", "ocr_max_pages": "2"})
    env.processor = FileProcessor.with_defaults(env.settings, str(env.tmp_root))
    path = env.zip("many.docx", {
        "word/document.xml": f'<?xml version="1.0"?><w:document {NS_W}><w:body><w:p/></w:body></w:document>',
        "word/media/a.png": PNG, "word/media/b.png": PNG, "word/media/c.png": PNG,
    })
    with pytest.raises(FileProcessingException) as e:
        env.process(path)
    assert e.value.error_code == "ocr_limit"
    env.assert_no_temp_left()


def test_scanned_docx_without_ocr_is_blocked(env):
    """DOCX только из изображения без OCR — блокировка."""
    path = env.zip("scan.docx", {
        "word/document.xml": f'<?xml version="1.0"?><w:document {NS_W}><w:body><w:p/></w:body></w:document>',
        "word/media/image1.png": PNG,
    })
    with pytest.raises(FileProcessingException) as e:
        env.process(path)
    assert e.value.error_code == "ocr_required_unavailable"
    env.assert_no_temp_left()


def test_xlsx_sheets_shared_strings_and_columns(env):
    """XLSX: имя листа, общие строки (с разбивкой на runs), inlineStr и пропущенные столбцы."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    path = env.zip("book.xlsx", {
        "xl/workbook.xml": f'<?xml version="1.0"?><workbook {ns} {rel}><sheets><sheet name="Сотрудники" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>',
        "xl/sharedStrings.xml": f'<?xml version="1.0"?><sst {ns}><si><t>ФИО</t></si><si><r><t>Иван</t></r><r><t>ов</t></r></si></sst>',
        "xl/worksheets/sheet1.xml": f'<?xml version="1.0"?><worksheet {ns}><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>Оклад</t></is></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c><c r="C2"><v>100500</v></c></row>'
        '</sheetData></worksheet>',
    })
    assert env.process(path).text == "Лист: Сотрудники\nФИО\t\tОклад\nИванов\t\t100500"


def test_pdf_without_tools_is_blocked(env):
    """PDF без pdftotext — tool_unavailable."""
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("doc.pdf", b"%PDF-1.4\n%fake"))
    assert e.value.error_code == "tool_unavailable"
    env.assert_no_temp_left()


def test_image_without_ocr_is_blocked(env):
    """Изображение без OCR — отказ."""
    with pytest.raises(FileProcessingException):
        env.process(env.file("scan.png", PNG))


def test_signature_mismatch_is_rejected(env):
    """Содержимое не соответствует расширению — signature_mismatch."""
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("fake.docx", "просто текст"))
    assert e.value.error_code == "signature_mismatch"
    env.assert_no_temp_left()


def test_binary_disguised_as_txt_is_rejected(env):
    """Двоичный файл под видом .txt (NUL-байты) — отказ."""
    with pytest.raises(FileProcessingException):
        env.process(env.file("bin.txt", b"MZ\0\0\x90\0binary"))


def test_unsupported_extension_and_limits(env):
    """Неизвестное расширение и превышение размера."""
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("script.exe", "x"))
    assert e.value.error_code == "unsupported_type"

    env.settings.save({"max_upload_mb": "1"})
    with pytest.raises(FileProcessingException) as e:
        env.processor.process(env.file("big.txt", "x"), "big.txt", 2 * 1024 * 1024, False)
    assert e.value.error_code == "too_large"


def test_empty_content_is_blocked(env):
    """Файл из одних пробелов — отказ."""
    with pytest.raises(FileProcessingException):
        env.process(env.file("empty.txt", " \n\t "))


def test_file_settings_validate_limits_and_languages():
    """Проверяются пределы и языки OCR; пути к инструментам зафиксированы в образе и формой не задаются."""
    from llmp.files import FileProcessingSettings
    ok = {"max_upload_mb": "10", "max_extracted_chars": "200000", "ocr_max_pages": "30", "tool_timeout": "120", "ocr_languages": "rus+eng"}
    assert FileProcessingSettings.validate(ok) == {}
    errors = FileProcessingSettings.validate({**ok, "ocr_languages": "RU", "max_upload_mb": "0"})
    assert set(errors) == {"ocr_languages", "max_upload_mb"}


def _stub(tmp_path, name: str, script: str) -> str:
    path = tmp_path / "bin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o700)
    return str(path)


def test_pdf_text_layer_and_scanned_page_via_stub_tools(env, tmp_path):
    """PDF через заглушку pdftotext: текстовый слой извлекается; страница-скан без OCR — блокировка (без poppler на хосте)."""
    long_page = "Договор поставки с Ивановым на сумму сто тысяч рублей"
    env.settings.save({"pdftotext_path": _stub(tmp_path, "pdftotext", f"printf '{long_page}\\f'\n")})
    result = env.process(env.file("doc.pdf", b"%PDF-1.4\n%fake"))
    assert result.text == long_page and result.pages == 1 and not result.ocr_used

    env.settings.save({"pdftotext_path": _stub(tmp_path, "pdftotext", f"printf '{long_page}\\f\\f'\n")})
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("doc.pdf", b"%PDF-1.4\n%fake"))
    assert e.value.error_code == "ocr_required_unavailable"
    env.assert_no_temp_left()


def test_process_runner_timeout_and_exit_code(tmp_path):
    """Утилита запускается без shell; зависшая — снимается по таймауту."""
    from llmp.files import ProcessRunner
    assert ProcessRunner.run([_stub(tmp_path, "ok", "echo hi; exit 3\n"), "x"], 5) == {"exit": 3, "stdout": b"hi\n", "stderr": ""}
    with pytest.raises(FileProcessingException) as e:
        ProcessRunner.run([_stub(tmp_path, "slow", "exec sleep 10\n")], 1)
    assert e.value.error_code == "extraction_failed"


def test_old_word_doc_goes_through_catdoc_and_fails_closed_without_it(env, tmp_path):
    """.doc (Word 97–2003): текст — через catdoc (здесь исполняемая заглушка); без catdoc — отказ; не OLE2 — отказ по сигнатуре."""
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 504
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("old.doc", ole))
    assert e.value.error_code == "tool_unavailable"
    stub = tmp_path / "bin" / "catdoc"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nprintf 'Договор поставки\\r\\nИванов Иван\\n'\n")
    stub.chmod(0o700)
    env.settings.save({"catdoc_path": str(stub)})
    env.processor = FileProcessor.with_defaults(env.settings, str(env.tmp_root))
    result = env.process(env.file("old2.doc", ole))
    assert (result.extension, result.text) == ("doc", "Договор поставки\nИванов Иван")
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("fake.doc", "просто текст"))
    assert e.value.error_code == "signature_mismatch"
    env.assert_no_temp_left()


# ---- форматы и чтение таблиц, перенесённые из IS Manager ----
DATA = Path(__file__).parent / "data" / "files"
MASK = "[секрет удалён]"
needs_ocr = pytest.mark.skipif(not all(os.access(p, os.X_OK) for p in ("/usr/bin/tesseract", "/usr/bin/pdftoppm")), reason="нет poppler и tesseract")


def _real_tools(env) -> None:
    env.settings.save({k: f"/usr/bin/{k.removesuffix('_path')}" for k in
                       ("pdftotext_path", "pdftoppm_path", "tesseract_path", "antiword_path", "catdoc_path")})


@pytest.mark.parametrize("name", ["sample.xls", "sample.xlsb"])
def test_binary_excel_hides_the_password_column(env, name):
    text = env.process(env.file(name, (DATA / name).read_bytes())).text
    assert "ABC345" in text and "Готово" in text and MASK in text and "не показывать" not in text


def test_outlook_message_with_attachment(env):
    text = env.process(env.file("memo.msg", (DATA / "sample.msg").read_bytes())).text
    assert "Visible memo:" in text and "Вложение 1 (csv):" in text and "Public ticket" in text and MASK in text
    env.assert_no_temp_left()


def test_eml_reads_headers_body_and_attachments_and_names_the_unread_one(env):
    from email.message import EmailMessage
    mail = EmailMessage()
    mail["Subject"], mail["From"] = "Акт сверки", "a@example.org"
    mail.set_content("Добрый день, акт во вложении.")
    mail.add_attachment("Код;Сумма\n17;500\n".encode("cp1251"), maintype="text", subtype="csv", filename="акт.csv")
    mail.add_attachment(b"MZ\0\0", maintype="application", subtype="octet-stream", filename="setup.exe")
    text = env.process(env.file("mail.eml", bytes(mail))).text
    assert text.startswith("Тема: Акт сверки\nОт: a@example.org") and "акт во вложении" in text and "17\t500" in text
    assert "[Вложение 2 (exe) не прочитано: Этот тип файла не поддерживается]" in text


@pytest.mark.skipif(not os.access("/usr/bin/antiword", os.X_OK), reason="нет antiword")
def test_real_word97(env):
    _real_tools(env)
    assert "Local privacy sample 8392" in env.process(env.file("a.doc", (DATA / "sample.doc").read_bytes())).text


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32", "cp1251", "cp866", "koi8-r"])
@pytest.mark.parametrize("sep", [";", ",", "\t", "|"])
def test_csv_separators_encodings_and_secret_columns(env, encoding, sep):
    data = f"Номер{sep}PIN-код{sep}Комментарий\r\n1{sep}4781{sep}Заявка 4781 принята\r\n".encode(encoding)
    assert env.process(env.file("a.csv", data)).text == f"Номер\tPIN-код\tКомментарий\n1\t{MASK}\tЗаявка {MASK} принята"


def test_csv_with_broken_quotes_is_still_read(env):
    text = env.process(env.file("a.csv", 'sep=;\r\nНомер;Описание\r\n1;"начало\r\n2;ещё')).text
    assert "начало" in text and "ещё" in text


def test_columns_about_secrets_and_tickets_about_passwords_stay_readable(env):
    """«Израсходовано токенов» и заявка «забыл пароль» — не секреты; таблица «Параметр | Значение» скрывает только строку пароля."""
    text = env.process(env.file("a.csv", "Модель;Израсходовано токенов;Пароль изменён\nA;15000;2026-01-02\n")).text
    assert text.endswith("A\t15000\t2026-01-02")
    assert "Печать" in env.process(env.file("b.csv", "Номер;Описание\n1;Пользователь забыл пароль\n2;Печать восстановлена\n")).text
    text = env.process(env.file("c.csv", "Параметр;Значение\nАдрес;зал 5\nПароль;blue otter\n")).text
    assert "зал 5" in text and "blue otter" not in text


def test_format_is_taken_from_the_content(env):
    """.doc с RTF внутри, .xls с HTML-таблицей или XML, DOCX под именем .doc — обычные выгрузки программ."""
    assert env.process(env.file("a.doc", rb"{\rtf1\ansi\ansicpg1251 \'c4\'ee\'e3\'ee\'e2\'ee\'f0 17}")).text == "Договор 17"
    html = "<html><body><table><tr><th>OTP</th><th>Номер</th></tr><tr><td>739325</td><td>REQ001</td></tr></table></body></html>"
    assert env.process(env.file("b.xls", html.encode("cp1251"))).text == f"OTP\tНомер\n{MASK}\tREQ001"
    xml = ('<?xml version="1.0"?><Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" xmlns:s="urn:schemas-microsoft-com:office:spreadsheet">'
           '<Worksheet s:Name="Заявки"><Table><Row><Cell s:Index="2"><Data>Итог</Data></Cell></Row></Table></Worksheet></Workbook>')
    assert env.process(env.file("c.xls", xml)).text == "Лист: Заявки\n\tИтог"
    docx = env.zip("d.doc", {"word/document.xml": f'<w:document {NS_W}><w:body><w:p><w:r><w:t>Приказ</w:t></w:r></w:p></w:body></w:document>'})
    assert env.process(docx).text == "Приказ"


def test_password_protected_office_file_is_explained(env):
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("a.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 504 + "EncryptedPackage".encode("utf-16-le")))
    assert e.value.error_code == "encrypted" and "паролем" in e.value.user_message()


def test_html_page_with_nested_tables_scripts_and_merged_cells(env):
    html = ('<html><head><title>t</title><script>var token="x"</script></head><body><h1>Отчёт</h1><p>Первый<br>второй</p>'
            '<table><tr><th rowspan="2">Заявка</th><th>OTP</th></tr><tr><td>4771</td></tr>'
            '<tr><td>3</td><td><table><tr><td>внутри</td></tr></table></td></tr></table><p>Конец</p></body></html>')
    text = env.process(env.file("a.html", html)).text
    assert "var token" not in text and "4771" not in text and text.startswith("Отчёт") and text.endswith("Конец") and "Первый\nвторой" in text


def test_docx_table_keeps_rows_and_hides_the_password_column(env):
    cell = lambda t: f"<w:tc><w:p><w:r><w:t>{t}</w:t></w:r></w:p></w:tc>"      # noqa: E731
    rows = "".join(f"<w:tr>{''.join(map(cell, r))}</w:tr>" for r in (("Сервер", "Пароль"), ("app1", "синий лис"), ("db1", "")))
    path = env.zip("t.docx", {"word/document.xml": f'<w:document {NS_W}><w:body><w:p><w:r><w:t>Ранее: синий лис</w:t></w:r></w:p><w:tbl>{rows}</w:tbl></w:body></w:document>'})
    assert env.process(path).text == f"Ранее: {MASK}\nСервер\tПароль\napp1\t{MASK}\ndb1"


def test_pptx_slides_in_order_with_tables(env):
    ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
    slide = lambda body: f'<p:sld {ns}><p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>'       # noqa: E731
    p = lambda t: f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>"                                         # noqa: E731
    path = env.zip("d.pptx", {
        "ppt/presentation.xml": f"<p:presentation {ns}/>", "ppt/slides/slide10.xml": slide(p("Итоги")),
        "ppt/slides/slide2.xml": slide(p("План") + f"<a:tbl><a:tr><a:tc>{p('Срок')}</a:tc><a:tc>{p('Май')}</a:tc></a:tr></a:tbl>"),
        "ppt/notesSlides/notesSlide2.xml": slide(p("Сказать о сроках")), "ppt/media/image1.png": PNG})
    assert env.process(path).text == "Слайд 2\nПлан\nСрок\tМай\n\nСлайд 10\nИтоги\n\nЗаметки докладчика 2\nСказать о сроках"


def test_excel_dates_and_numbers_are_readable(env):
    """Дата в Excel — число с форматом: раньше в модель уходило 45306 вместо 2024-01-15."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rels = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
    path = env.zip("d.xlsx", {
        "_rels/.rels": f'<Relationships {rels}><Relationship Id="r" Type="{office}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook {ns} xmlns:r="{office}"><sheets><sheet name="A" sheetId="1" r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships {rels}><Relationship Id="r1" Type="{office}/worksheet" Target="worksheets/sheet1.xml"/>'
                                      f'<Relationship Id="r2" Type="{office}/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": f'<styleSheet {ns}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml": f'<worksheet {ns}><sheetData><row r="1"><c r="A1" s="1"><v>45306</v></c><c r="B1"><v>79123456789</v></c></row></sheetData></worksheet>'})
    assert env.process(path).text == "Лист: A\n2024-01-15\t79123456789"


def test_parser_process_failure_is_a_refusal(env, monkeypatch):
    """Разборщик, исчерпавший память, завершается сам: запрос получает отказ, приложение работает."""
    from llmp.files import tables
    monkeypatch.setattr(tables.ProcessRunner, "run", lambda *a, **k: {"exit": -9, "stdout": b"", "stderr": ""})
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("a.rtf", rb"{\rtf1 x}"))
    assert e.value.error_code == "extraction_failed"
    env.assert_no_temp_left()


def test_pdf_layer_without_symbol_table_is_unreadable():
    from llmp.files.extractors import PdfExtractor
    assert PdfExtractor._unreadable("Договор поставки".encode("cp1251").decode("latin-1") * 3)
    assert PdfExtractor._unreadable("\ue012\ue013\ue014 17")
    assert not PdfExtractor._unreadable("Договор № 17 — Café Größe, 12 345,00 €")


def test_pdf_ocr_adds_only_lines_missing_from_the_layer():
    from llmp.files.extractors import PdfExtractor
    layer = "Договор поставки оборудования\nИсполнитель: Сидоров"
    assert PdfExtractor._new_lines(layer, "Договор поставкн оборудования\nОтветственный Кузнецов\nИсполнитель: Сидоров") == "Ответственный Кузнецов"


@needs_ocr
def test_pdf_picture_next_to_text_is_recognized(env):
    """Страница с текстом и таблицей-картинкой: раньше содержимое картинки молча терялось."""
    _real_tools(env)
    result = env.process(env.file("mixed.pdf", (DATA / "mixed.pdf").read_bytes()))
    assert "Native heading" in result.text and "8392" in result.text and result.ocr_pages == 1
    env.assert_no_temp_left()


@pytest.mark.parametrize("encoding", ["cp1251", "cp866", "koi8-r"])
@pytest.mark.parametrize("text", ["ДОГОВОР ПОСТАВКИ № 17\nИВАНОВ ИВАН ИВАНОВИЧ\nПАРОЛЬ: ЗИМА2025", "Служебная записка", "ФИО;ДОЛЖНОСТЬ\nПЕТРОВ;ИНЖЕНЕР", "привет"])
def test_russian_encodings_are_recognised_in_any_letter_case(encoding, text):
    """Прописной текст cp1251 в koi8-r выглядит строчным: перепутав, имена и пароли отправили бы наружу нечитаемыми, но обратимыми."""
    from llmp.files.base import TextNormalizer
    if encoding == "koi8-r":
        text = text.replace("№", "N")
    assert TextNormalizer.to_utf8(text.encode(encoding, "ignore")) == text.encode(encoding, "ignore").decode(encoding)


def test_ordinary_column_titles_are_not_secret(env):
    for head, row in (("Дата;Секретарь;Тема", "01.02.2026;Кузнецова;План"), ("Репин;Иван;10", "Шубина;Анна;20"),
                      ("Модель;Input tokens;Output tokens", "a;120000;3500")):
        assert "секрет" not in env.process(env.file("t.csv", head + "\n" + row)).text
    assert "1234" not in env.process(env.file("t.csv", "Сотрудник;ПИН\nАнна;1234")).text
    assert "q1w2e3" not in env.process(env.file("t.csv", "Сервис;API tokens\nCRM;q1w2e3")).text


def test_binary_named_as_text_is_refused_and_text_about_pdf_is_read(env):
    noise = bytes(range(256)) * 12
    for name in ("a.csv", "a.html", "a.rtf", "a.xls"):
        with pytest.raises(FileProcessingException) as e:
            env.process(env.file(name, noise))
        assert e.value.error_code == "signature_mismatch", name
    assert "заголовок" in env.process(env.file("a.txt", "Файл PDF имеет заголовок %PDF-1.7")).text


def test_html_without_closed_head_is_read_and_huge_spans_are_refused(env):
    assert env.process(env.file("a.html", "<html><head><title>Т</title><body><p>Отчёт готов")).text == "Отчёт готов"
    cell = '<td colspan="1000" rowspan="1000">x</td>'
    with pytest.raises(FileProcessingException) as e:
        env.process(env.file("b.html", "<table>" + ("<tr>" + cell + "</tr>") * 2000 + "</table>"))
    assert e.value.error_code == "content_too_large"


def _mail(raw: str) -> bytes:
    return raw.replace("\n", "\r\n").encode("cp1251")


def test_mail_variants_from_real_programs(env):
    """HTML без текста с вложением (сканер), неизвестная кодировка, вложение внутри alternative (Apple Mail), непрочитанное inline-вложение."""
    empty_html = _mail("Subject: scan\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=b\n\n--b\nContent-Type: text/html\n\n<html><body></body></html>\n"
                       "--b\nContent-Type: text/plain\nContent-Disposition: attachment; filename=a.txt\n\nText of scan\n--b--\n")
    assert "Text of scan" in env.process(env.file("a.eml", empty_html)).text
    charset = _mail("Subject: s\nMIME-Version: 1.0\nContent-Type: text/plain; charset=cp-1251\nContent-Transfer-Encoding: 8bit\n\nДобрый день, отчёт готов\n")
    assert "отчёт готов" in env.process(env.file("b.eml", charset)).text
    apple = _mail("Subject: s\nMIME-Version: 1.0\nContent-Type: multipart/alternative; boundary=a\n\n--a\nContent-Type: text/plain\n\nBody\n"
                  "--a\nContent-Type: multipart/mixed; boundary=m\n\n--m\nContent-Type: text/html\n\n<p>Body</p>\n"
                  "--m\nContent-Type: text/csv\nContent-Disposition: inline; filename=t.csv\n\nname;sum\nBolt;7\n"
                  "--m\nContent-Type: application/zip\nContent-Disposition: inline; filename=c.zip\n\nPK\n--m--\n--a--\n")
    text = env.process(env.file("c.eml", apple)).text
    assert "Bolt\t7" in text and "(zip) не прочитано" in text
    env.assert_no_temp_left()


def test_letter_hidden_under_another_name_is_not_opened(env):
    """Формат вложения — по содержимому: письмо под именем .doc не разбирается, иначе вложенность не ограничена."""
    from email.message import EmailMessage
    mail = EmailMessage()
    mail["Subject"] = "s"
    mail.set_content("Body")
    with open(os.path.join(os.path.dirname(__file__), "data/files/sample.msg"), "rb") as fh:
        mail.add_attachment(fh.read(), maintype="application", subtype="msword", filename="x.doc")
    text = env.process(env.file("m.eml", mail.as_bytes())).text
    assert "Вложение 1 (doc) не прочитано" in text
    env.assert_no_temp_left()


def test_presentation_formats_and_templates(env, monkeypatch):
    """ODP, DOCM и старый PPT: записи текста — UTF-16 и однобайтовые, образец слайда пропускается."""
    import struct

    import olefile

    ns = 'xmlns:o="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
    odp = env.zip("a.odp", {"mimetype": "application/vnd.oasis.opendocument.presentation", "content.xml": f"<o:doc {ns}><text:p>План отгрузок</text:p></o:doc>"})
    assert env.process(odp).text == "План отгрузок"
    docm = env.zip("a.docm", {"word/document.xml": f"<w:document {NS_W}><w:body><w:p><w:r><w:t>Приказ</w:t></w:r></w:p></w:body></w:document>"})
    assert env.process(docm).text == "Приказ"

    record = lambda kind, data, container=False: struct.pack("<HHI", 0xF if container else 0, kind, len(data)) + data  # noqa: E731
    stream = (record(0x03F8, record(0x0FA8, b"Click to edit"), True)
              + record(0x03EE, record(0x0FA0, "Итоги\x0bквартала".encode("utf-16-le")) + record(0x0FA8, b"Q3"), True) + b"\0\0")

    class Ole:
        def __init__(self, *_): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def listdir(self, **_): return [["PowerPoint Document"]]
        def openstream(self, _): return __import__("io").BytesIO(stream)

    monkeypatch.setattr(olefile, "OleFileIO", Ole)
    assert env.process(env.file("a.ppt", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64)).text == "Итоги\nквартала\n\nQ3"


@pytest.mark.parametrize("order,mark", [("<", b"II*\0"), (">", b"MM\0*")])
def test_tiff_pages_are_counted_and_loop_is_safe(tmp_path, order, mark):
    import struct
    from llmp.files.extractors import _tiff_pages
    ifd = lambda following: struct.pack(order + "H", 1) + b"\0" * 12 + struct.pack(order + "I", following)  # noqa: E731
    (tmp_path / "two.tif").write_bytes(mark + struct.pack(order + "I", 8) + ifd(26) + ifd(0))
    (tmp_path / "loop.tif").write_bytes(mark + struct.pack(order + "I", 8) + ifd(8))
    (tmp_path / "cut.tif").write_bytes(mark + struct.pack(order + "I", 900))
    assert [_tiff_pages(str(tmp_path / n)) for n in ("two.tif", "loop.tif", "cut.tif")] == [2, 1, 1]


def test_parallel_pages_keep_order_report_progress_and_stop_on_error(env):
    """Настройки читаются из потоков через одно соединение с базой: без очереди SQLite изредка отвечал ошибкой."""
    from llmp.files.base import OcrEngine, ocr_progress
    seen = []
    token = ocr_progress.set(lambda done, total: seen.append((done, total)))
    try:
        assert OcrEngine.parallel(lambda n: [env.settings.get("tool_timeout") for _ in range(200)] and n * 2, list(range(40))) == [n * 2 for n in range(40)]
    finally:
        ocr_progress.reset(token)
    assert seen == [(n, 40) for n in range(1, 41)]
    started = []

    def fail(n):
        started.append(n)
        raise FileProcessingException("ocr_failed")

    with pytest.raises(FileProcessingException):
        OcrEngine.parallel(fail, list(range(5000)))
    assert len(started) < 5000, "после отказа остальные страницы не распознаются"


def test_scan_already_recognized_by_the_scanner_is_not_recognized_again(env, tmp_path):
    """Полный русский слой поверх скана — OCR не нужен; короткий (штамп электронной подписи) или латиница — нужен."""
    from llmp.files.extractors import PdfExtractor
    tool = tmp_path / "pdfimages"
    row = "{} {} image 1654 2339 gray 1 8 jpeg no {} 0 200 200 300K 8%"
    tool.write_text("#!/bin/sh\ncat <<'E'\nhead\n----\n" + "\n".join(row.format(n, n, n + 10) for n in (1, 2, 3)) + "\nE\n")
    tool.chmod(0o700)
    env.settings.save({"pdfimages_path": str(tool)})
    pages = ["договор поставки " * 100, "Документ подписан электронной подписью " * 5, "flOroBOP nocTaBKM " * 100]
    assert PdfExtractor(env.settings, None)._illustrated("x.pdf", pages, 5) == [1, 2]
