"""Распознанные документы: номера пунктов — не IP-адреса, а название организации скрывается и при перепутанных буквах. Все данные вымышленные."""
from __future__ import annotations

import re

import pytest

from app.main import Cfg, _process
from app.privacy.patterns import section_numbers

PROFILES = ("basic", "strict", "full")


def run(text: str, profile: str) -> str:
    return _process([text], profile, Cfg({}), [])["texts"][0]


REGULATION = """4.2.3. Сотрудник склада обязан:
4.2.3.1. проверять накладные;
4.2.3.2. вести журнал приёмки.
8.3.1. Возвраты делятся на группы:
8.3.2.1) возврат по качеству;
4.2.3.3.Закрывать склад.
12.4.7 Осмотр стеллажей
12.4.7.12 Проверка креплений
Порядок описан в п. 4.2.3.1 и пп. 4.2.3.1, 4.2.3.2 настоящего Положения.
"""


@pytest.mark.parametrize("profile", PROFILES)
def test_section_numbers_are_not_ip_addresses(profile):
    out = run(REGULATION, profile)
    assert "IP" not in out and "секрет" not in out, out
    assert re.findall(r"\d+(?:\.\d+){3}", out) == re.findall(r"\d+(?:\.\d+){3}", REGULATION)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("text, ip", [
    ("10.0.0.5. Сервер печати\n10.0.0.6. Сервер почты\n", "10.0.0.5"),                    # список адресов без пунктов уровнем выше
    ("4.2.3. Адреса:\n203.0.113.40. Основной узел\n", "203.0.113.40"),                        # пункт есть, но из другого раздела
    ("4.2.3. Адреса:\n4.2.3.1. Узел 203.0.113.40 отключён\n", "203.0.113.40"),
    ("10.0.0. Сеть\n10.0.0.0/24 выделена\n", "10.0.0.0"),
    ("10.0.0. Сеть\nШлюз 10.0.0.5 недоступен\n", "10.0.0.5"),
    ("192.168.0. Сеть\n192.168.0.7. Принтер\n", "192.168.0.7"),
    ("согласно п. 5, 203.0.113.40 недоступен", "203.0.113.40"),
    ("10.0.0. Сеть\n10.0.0.5\n", "10.0.0.5"),                                               # голое значение без точки и текста
])
def test_real_ip_addresses_stay_hidden(profile, text, ip):
    assert ip not in run(text, profile)


def test_section_number_needs_a_neighbour():
    assert not section_numbers("7.2.1.3. Текст пункта\n")
    assert section_numbers("7.2.4. Раздел\n7.2.1.3. Текст пункта\n") == {14}


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("text", [
    "Договор заключён с OOO «Лютик-М» на год.",                                              # латинские буквы
    "Договор заключён с OОО « Лютик-М » на год.",
    "Договор заключён с 000 «Лютик-М» на год.",
    "Договор заключён с 3АО “Лютик-М” на год.",
    "УТВЕРЖДАЮ\nОбщество с ограниченной ответственностью\n«Лютик-М»\nПРИКАЗ",
    "Работы выполняет публичное акционерное общество «Лютик-М».",
])
def test_organization_is_hidden_in_every_spelling(profile, text):
    out = run(text, profile)
    assert "Лютик" not in out and "Организаци" in out, out


@pytest.mark.parametrize("profile", PROFILES)
def test_one_organization_keeps_one_number(profile):
    out = run("Общество с ограниченной ответственностью\n«Кухта-В»\nПриказ по OOO «Kyxta-B».\nВ ООО «Кухта-В» действует порядок. Филиалы «Кухта-В» открыты.\nПодрядчик АО «Кухта-В» уведомлён.", profile)
    assert "Кухта-В" not in out and "Kyxta" not in out, out
    assert re.findall(r"Организаци\w+ (\d)", out) == ["1", "1", "1", "1", "2"], out


def test_ordinary_quotes_and_numbers_stay():
    text = "Закуплено 5 000 «Стандарт» и журнал «Учёт»."
    assert run(text, "basic") == text
