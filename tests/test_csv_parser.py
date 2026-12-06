from pathlib import Path

import pytest

from stocksync.csv_parser import FileFormatError, decode, parse_stocks

SAMPLE = Path(__file__).parent / "stocks_sample.csv"


def p(*rows: str):
    return parse_stocks("\n".join(["баркод;остаток", *rows]) + "\n")


def test_last_line_without_newline_is_treated_as_truncated():
    """Склад пишет файл поверх: «...;152» мог быть прочитан как «...;1»."""
    r = parse_stocks("баркод;остаток\n111;5\n222;1")
    assert r.stocks == {"111": 5}
    assert [(b.line, b.reason) for b in r.bad_rows] == [(3, "нет перевода строки в конце файла — строка могла оборваться")]


def test_real_export():
    r = parse_stocks(decode(SAMPLE.read_bytes()))
    assert r.data_rows == 3038
    reasons = {b.line: b.reason for b in r.bad_rows}
    assert reasons[440] == "остаток не целое число"  # н/д
    assert reasons[1048] == "пустой остаток"
    assert reasons[1860] == "остаток не целое число"  # 12,5
    assert "разными остатками" in reasons[955] and "разными остатками" in reasons[1948]
    assert len(r.bad_rows) == 5
    # -3 и -1: ошибка учёта, товара нет — уходят как 0 и показываются отдельно
    assert [(z.line, z.barcode, z.value) for z in r.zeroed] == [(745, "2016451280692", "-3"), (1309, "2092366999706", "-1")]
    assert r.stocks["2016451280692"] == 0 and r.stocks["2092366999706"] == 0
    assert "2098694118888" not in r.stocks  # конфликт 164/124 не отправляем
    assert r.stocks["2084660154165"] == 125  # одинаковый дубль схлопнут
    # 3038 строк - 3 битых - 2 конфликтных - 2 одинаковых повтора
    assert len(r.stocks) == 3031
    assert r.stocks["2070384698672"] == 152


def test_bom_and_mixed_line_endings():
    r = parse_stocks(decode("﻿баркод;остаток\r\n111;1\n222;2\r\n".encode()))
    assert r.stocks == {"111": 1, "222": 2}


def test_zero_is_valid():
    assert p("111;0").stocks == {"111": 0}


@pytest.mark.parametrize(
    "row,reason",
    [
        ("111;", "пустой остаток"),
        (";5", "пустой баркод"),
        ("111;12,5", "остаток не целое число"),
        ("111;1.0", "остаток не целое число"),
        ("111;н/д", "остаток не целое число"),
        ("111;100001", "остаток больше 100000"),
        ("11 1;5", "пробел в баркоде"),
        ("111;5;7", "ожидается 2 колонки"),
        ("111", "ожидается 2 колонки"),
    ],
)
def test_bad_rows(row, reason):
    r = p("999;1", row)
    assert r.stocks == {"999": 1}
    assert [(b.line, b.reason) for b in r.bad_rows] == [(3, reason)]


def test_conflict_with_three_occurrences_rejects_all():
    r = p("111;1", "111;2", "111;1")
    assert r.stocks == {}
    assert [b.line for b in r.bad_rows] == [2, 3, 4]


def test_header_only_and_empty():
    assert p().data_rows == 0
    assert parse_stocks("").data_rows == 0
    assert p("", "   ").data_rows == 0


def test_wrong_header_rejected():
    with pytest.raises(FileFormatError):
        parse_stocks("111;5\n222;6")


def test_non_utf8_rejected():
    with pytest.raises(FileFormatError):
        decode("баркод;остаток".encode("cp1251"))


def test_negative_sent_as_zero_and_listed():
    r = p("111;-5", "222;3")
    assert r.stocks == {"111": 0, "222": 3} and r.bad_rows == []
    assert [(z.line, z.value) for z in r.zeroed] == [(2, "-5")]


def test_negative_in_conflicting_duplicate_is_rejected_not_zeroed():
    r = p("111;-1", "111;4")
    assert r.stocks == {} and r.zeroed == [] and len(r.bad_rows) == 2


def test_negative_equal_to_zero_duplicate_collapses():
    r = p("111;-1", "111;0")
    assert r.stocks == {"111": 0} and r.bad_rows == []
