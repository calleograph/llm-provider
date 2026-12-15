"""Сервис обезличивания LLM-провайдера: совместная обработка нескольких текстов, независимая проверка, fail closed."""
from __future__ import annotations

import time

import pytest

from app import main
from app.privacy.engine import Policy
from app.privacy.secrets import Found, find_secrets
from app.privacy.verify import OMITTED, clean_residuals, independent_check


def test_message_instruction_and_file_share_one_session_of_replacements(client):
    texts = ["Подготовь письмо для Петрова Сергея Ивановича, его почта petrov@corp.local.",
             "Инструкция: обращайся к Сергею Ивановичу Петрову по имени-отчеству.",
             "Вложение: договор подписал Петров С. И., телефон +7 912 345-67-89."]
    r = client.post("/v1/anonymize", json={"texts": texts, "profile": "basic"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(out["texts"]) == 3 and out["verified"] is True
    joined = " ".join(out["texts"])
    assert "Петров" not in joined and "petrov@" not in joined and "345-67-89" not in joined
    alias = [t for t in ("Сергей П.", "Сергея П.", "Сергею П.", "Сергеем П.") if t in joined]
    assert alias, joined
    assert out["stats"].get("person", 0) >= 3 and out["replaced"] >= 5
    assert "replacements" not in out, "исходные значения — только по запросу лаборатории"


def test_secret_is_masked_under_any_profile_and_settings(client):
    for profile in ("basic", "strict", "full", "custom"):
        r = client.post("/v1/anonymize", json={"texts": ["api_key = sk-proj-AbCdEf0123456789AbCdEf0123456789"], "profile": profile,
                                               "settings": {"custom_actions": {k: "keep" for k in ("person", "email", "phone")}}})
        assert r.status_code == 200 and "AbCdEf0123456789" not in r.json()["texts"][0]


def test_independent_check_blocks_leftovers():
    pol = Policy.from_profile("basic")
    assert independent_check("Позвоните +7 912 345-67-89 или на ivanov@example.org", pol)
    assert set(independent_check("ИНН 7707083893", pol)) == {"id_number"}
    assert independent_check("[телефон], [почта 1], Иван И.", pol) == []
    keep = Policy(actions={k: "keep" for k in ("email", "phone", "ip", "id_number", "bank")})
    assert independent_check("ivanov@example.org", keep) == []
    assert set(independent_check("password=S3cr3t-Value-77-XYZ", keep)) == {"secret"}, "секрет — при любых настройках"


def test_verification_failure_blocks_the_whole_request(client, monkeypatch):
    """Находка, которую не удаётся скрыть ничем, — отказ без текста: «весь текст скрыт» в модель не отправляется."""
    monkeypatch.setattr(main, "independent_findings", lambda text, policy: [Found(0, 1, "phone", "x")])
    r = client.post("/v1/anonymize", json={"texts": ["Привет"], "profile": "basic"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "verification_failed"
    assert "Привет" not in r.text


def test_not_ready_and_engine_errors_fail_closed(client, monkeypatch):
    monkeypatch.setitem(main._state, "ready", False)
    r = client.post("/v1/anonymize", json={"texts": ["Иван Петров"]})
    assert r.status_code == 503 and "Петров" not in r.text
    assert client.get("/readyz").status_code == 503
    monkeypatch.setitem(main._state, "ready", True)

    def boom(*a, **k):
        raise RuntimeError("Иван Петров")
    monkeypatch.setattr(main, "_process", boom)
    r = client.post("/v1/anonymize", json={"texts": ["Иван Петров"]})
    assert r.status_code == 500 and "Петров" not in r.text


def test_long_text_and_parallel_requests(client):
    import concurrent.futures as cf
    text = ("Иван Петров звонил в ООО «Ромашка» по номеру +7 912 345-67-89, ИНН 7707083893. " * 400)
    with cf.ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda _: client.post("/v1/anonymize", json={"texts": [text], "profile": "strict"}), range(4)))
    assert all(r.status_code == 200 for r in res)
    assert all("Петров" not in r.json()["texts"][0] and "7707083893" not in r.json()["texts"][0] for r in res)


def test_ready_only_after_warm_up_and_fail_closed_on_warm_up_error(monkeypatch):
    """/readyz становится 200 только после пробной обработки: первый запрос пользователя не платит за загрузку моделей."""
    calls = []
    monkeypatch.setattr(main.Anonymizer, "process", lambda self, text: calls.append(text) or (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setitem(main._state, "ready", False)
    main._warm()
    assert calls and main._state["ready"] is False and main._state["error"]
    monkeypatch.undo()
    main._warm()
    assert main._state["ready"] is True and main._state["error"] is None


def test_morph_parse_cache_returns_same_immutable_result():
    from app.privacy import names
    m = names.morph()
    a, b = m.parse("Петрову"), m.parse("Петрову")
    assert a is b and isinstance(a, tuple), "разбор слова кэшируется на процесс и не может быть изменён вызывающим"
    assert [p.normal_form for p in a] == [p.normal_form for p in m.parse.__wrapped__("Петрову")]


def _texts(client, texts, profile="basic"):
    r = client.post("/v1/anonymize", json={"texts": texts, "profile": profile})
    assert r.status_code == 200, r.text
    return r.json()


def test_residual_value_is_hidden_instead_of_blocking_the_message(client, monkeypatch):
    """Значение, которое движок пропустил, скрывает независимая проверка: сообщение уходит, остальной текст цел."""
    from app.privacy.engine import Result
    monkeypatch.setattr(main.Anonymizer, "process", lambda self, text: Result(text, []))
    out = _texts(client, ["Начало отчёта.\nСвязь: alice@example.org.\nКонец отчёта."])
    assert "alice" not in out["texts"][0] and "Начало отчёта." in out["texts"][0] and out["texts"][0].endswith("Конец отчёта.")
    assert out["warnings"] and out["stats"] == {"email": 1}


def test_password_from_the_file_is_hidden_in_the_message_too(client):
    out = _texts(client, ["Почему не подходит синийЛис42?", "Карточка сервера\nПароль: синийЛис42\nСтатус: работает"])
    assert "синийЛис42" not in "".join(out["texts"]) and "Статус: работает" in out["texts"][1]
    assert out["stats"]["secret"] == 2 == out["replaced"]


def test_persistent_finding_hides_only_its_line():
    def detect(text):
        start = text.find("Поле: ")
        return [] if start < 0 else [Found(start + 6, text.index("\n", start), "secret", "fixture")]

    text, changes, omitted = clean_residuals("Начало.\nПоле: значение\nКонец.", detect)
    assert text == f"Начало.\n{OMITTED}\nКонец." and omitted and changes


@pytest.mark.parametrize("text, secret", [
    ("Новый PIN для терминала — 7730", "7730"), ("ПИН-код 0372", "0372"), ("код подтверждения 552901", "552901"),
    ("Вход: ivanov_a : Qwerty2024!", "Qwerty2024!"), ("доступ petrov / Spring#2025", "Spring#2025"), ("admin:P@ssw0rd123", "P@ssw0rd123"),
    ("db:\n  password: |\n    first-line\n    second-line\n  port: 5432", "second-line"), ("Пароль: corrected horse", "corrected horse"),
    ("OTP: 1834", "1834"),
])
def test_short_codes_pairs_and_blocks_are_secrets(client, text, secret):
    assert secret not in _texts(client, [text])["texts"][0]


@pytest.mark.parametrize("text", [
    "Доступ к сайту http://intranet.example.org:8080/app2 открыт.", "Доступ: отдел / бухгалтерия, вход: 3 этаж / кабинет 305.",
    "PIN-диод BAT54 в схеме, 12 штук.", "Код подтверждения придёт в 2025 году, PIN нужен для 500 карт.",
    "Пароль: 12 символов минимум, буквы и цифры, менять раз в 90 дней, затем обсудим график отпусков на лето.",
    "interface Form { password: string; confirmPassword: string }", "const key = event.key; if (key === 'Enter') send();",
    "Ключ: решение должно быть простым и понятным всем.",
])
def test_ordinary_text_and_code_are_left_alone(client, text):
    assert _texts(client, [text])["texts"][0] == text


def test_domain_account_after_label_is_a_login_not_a_password():
    assert find_secrets("Учётная запись домена: CORP\\petrov.") == []


def test_full_profile_adds_catalog_rules_and_every_key_field(client):
    out = _texts(client, ["Ключ: зелёный забор\nМедкарта пациента: диагноз астма"], "full")
    assert "зелёный забор" not in out["texts"][0] and out["verified"] is True


def test_ticket_number_is_replaced_only_by_the_full_profile(client):
    text = "Номер заявки: SKY-2099-0234."
    assert _texts(client, [text])["texts"][0] == text
    assert "SKY-2099-0234" not in _texts(client, [text], "full")["texts"][0]


@pytest.mark.parametrize("text, tail", [
    ("'ПарольБД' = 'root:Abc123; w0rd9tail'", "w0rd9tail"), ('apiToken: "service/abc123 w0rd9tail"', "w0rd9tail"),
    ('MY_TOKEN="Service: abc123def, w0rd9tail"', "w0rd9tail"), ("secretKey='user:Pa55word w0rd9tail'", "w0rd9tail"),
    ('{"credentials": "user:Pa55word,w0rd9tail"}', "w0rd9tail"), ('DB_PASS="guest|Abc123,w0rd9tail"', "w0rd9tail"),
])
def test_quoted_secret_is_hidden_whole_even_with_a_login_pair_inside(client, text, tail):
    assert tail not in _texts(client, [text])["texts"][0]


@pytest.mark.parametrize("text", [
    "image: postgres:16-alpine", "service: payments-api2", "Service: https://github.com/org/repo", "admin/settings/users",
    "root/app-image2:latest", "root:x:0:0:root:/root:/bin/bash", "postgres:5432/main", "user: ivanov2", "user: CORP\\Ivanov",
])
def test_paths_links_and_image_tags_are_not_passwords(client, text):
    assert "секрет" not in _texts(client, [text])["texts"][0]


def test_empty_field_does_not_swallow_the_next_line_and_plain_words_do_not_spread(client):
    out = _texts(client, ["PIN:\nОтдел кадров\nОтдел кадров просит ответить"])["texts"][0]
    assert out.startswith("PIN:\n") and out.endswith(" кадров\nОтдел кадров просит ответить")
    assert "4821" not in _texts(client, ["PIN:\n4821\nдалее"])["texts"][0]
    assert _texts(client, ["Акт получен в срок.", "Код подтверждения: получен"])["texts"][0] == "Акт получен в срок."


@pytest.mark.parametrize("piece", ["вход.", "PIN ", "token ", "token.", "slack-", "curl ", "otpauth://", "пароль (", "admin:", "a|", "пароль;", "key=", "{", "\"", "<a "])
def test_adversarial_text_is_searched_in_linear_time(piece):
    from app.privacy.secrets import field_secrets, find_secrets
    for text in (piece * (60000 // len(piece)), piece + " " * 20000):
        t0 = time.monotonic()
        find_secrets(text)
        field_secrets(text, False)
        assert time.monotonic() - t0 < 5, piece
